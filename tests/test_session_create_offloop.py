"""The session-create path keeps its git and prompt-pack reads off the loop
(claunch-0ephi.2).

``POST /api/sessions`` with a worktree cut ``git worktree add`` through
``worktree.resolve`` and reads the prompt packs from the workspace
(``prompt_packs.detected_for`` and ``prompt_packs.choose``). On the loop
thread both stall every other request for as long as the git process runs
(2.7 s in one stall, 92% of it the checkout). These tests fix three things:

* the worktree step and the pack reads run on a worker thread, not the loop;
* the worktree step and the name reservation are one unit (a daemon-wide
  lock), so two creates in one daemon never take the same candidate name or
  the same checkout;
* two creates in two repositories that both ask for an automatic name leave
  each session named the same as its checkout.

The spies here stand in for ``tests/_loop_io_guard.forbid_loop_io``: that
guard also wraps ``open``, ``os.replace`` and the store writers, and the
daemon writes its store on the loop in many other requests, so a guard over
the whole request would fail on unrelated writes.
"""

from __future__ import annotations

import asyncio
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import prompt_packs, worktree
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager

BEARER = {"Authorization": "Bearer sekrit"}

_CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip())\n"
)

STAMP = r"\d{8}-\d{6}"


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _build(root: Path) -> None:
    _git("init", "-q", cwd=root)
    _git("config", "user.email", "t@example.com", cwd=root)
    _git("config", "user.name", "t", cwd=root)
    (root / "a.txt").write_text("hi\n", encoding="utf-8")
    _git("add", "-A", cwd=root)
    _git("commit", "-qm", "init", cwd=root)


@pytest.fixture
def repo(tmp_path, repo_template, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    return repo_template("session-create-offloop", _build, tmp_path / "repo")


@pytest.fixture
def repo_b(tmp_path, repo_template, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    return repo_template("session-create-offloop-b", _build, tmp_path / "repo-b")


@pytest.fixture
def daemon_env(monkeypatch):
    """A daemon started from a pane: the generated names must not depend on it."""
    monkeypatch.setenv("HERDR_ENV", "1")
    monkeypatch.setenv(worktree.herdr.PANE_ID_ENV, "w3:p1")
    monkeypatch.setenv(worktree.SESSION_ENV, "s609")


class _OnLoop:
    """Records each call of one function and whether it ran on the loop thread."""

    def __init__(self):
        self.calls = 0
        self.on_loop = 0

    def wrap(self, real):
        def spy(*args, **kwargs):
            self.calls += 1
            if asyncio._get_running_loop() is not None:
                self.on_loop += 1
            return real(*args, **kwargs)

        return spy


@pytest.fixture
def spies(monkeypatch):
    resolve, detected = _OnLoop(), _OnLoop()
    monkeypatch.setattr(worktree, "resolve", resolve.wrap(worktree.resolve))
    monkeypatch.setattr(prompt_packs, "detected_for", detected.wrap(prompt_packs.detected_for))
    return {"resolve": resolve, "detected": detected}


def _launching(scenario):
    from claude_launcher import lineage, profile, store

    store.update(lambda doc: doc.update(
        {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", _CHILD]}}}))
    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await scenario(client, mgr)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def _post(client, **body):
    body.setdefault("profile", "py")
    body.setdefault("beads", False)
    body.setdefault("worktree", "")
    return client.post("/api/sessions", headers=BEARER, json=body)


def test_the_worktree_cut_and_the_pack_read_run_off_the_loop(home, repo, spies):
    async def scenario(client, mgr):
        resp = await _post(client, cwd=str(repo))
        assert resp.status == 201, await resp.text()

    _launching(scenario)
    assert spies["resolve"].calls == 1
    assert spies["resolve"].on_loop == 0
    assert spies["detected"].calls >= 1
    assert spies["detected"].on_loop == 0


def test_two_named_creates_in_one_repository_get_their_own_checkouts(home, repo, daemon_env):
    async def scenario(client, mgr):
        one, two = await asyncio.gather(
            _post(client, name="alpha", cwd=str(repo)),
            _post(client, name="beta", cwd=str(repo)),
        )
        assert one.status == 201, await one.text()
        assert two.status == 201, await two.text()
        a = Path(mgr.get("alpha").sdef.cwd)
        b = Path(mgr.get("beta").sdef.cwd)
        assert a != b
        assert re.fullmatch(rf"alpha-{STAMP}", a.name), a.name
        assert re.fullmatch(rf"beta-{STAMP}", b.name), b.name
        assert a.is_dir() and b.is_dir()

    _launching(scenario)


def test_a_name_taken_by_a_concurrent_create_is_refused_once(home, repo, daemon_env):
    async def scenario(client, mgr):
        first, second = await asyncio.gather(
            _post(client, name="same", cwd=str(repo)),
            _post(client, name="same", cwd=str(repo)),
        )
        assert sorted([first.status, second.status]) == [201, 409]
        trees = worktree.worktrees_dir(repo)
        names = [p.name for p in trees.iterdir()]
        assert len(names) == 1 and re.fullmatch(rf"same-{STAMP}", names[0]), names

    _launching(scenario)


@pytest.fixture
def held_resolve(monkeypatch):
    """Holds the first ``worktree.resolve`` on its worker thread until released,
    so a create is in flight between its settle and its stage."""
    real = worktree.resolve
    started, release = threading.Event(), threading.Event()
    first = [True]

    def held(*args, **kwargs):
        if first[0]:
            first[0] = False
            started.set()
            release.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(worktree, "resolve", held)
    return started, release


def test_a_create_without_a_worktree_waits_for_a_worktree_create_in_flight(
        home, repo, daemon_env, held_resolve):
    """The review of 6daf6f923: a worktree create settles its name, then waits
    on git. A create with no worktree must not settle and reserve that same
    name in the meantime; both must get their own sessions and checkouts."""
    started, release = held_resolve

    async def scenario(client, mgr):
        first = asyncio.ensure_future(_post(client, cwd=str(repo)))
        await asyncio.to_thread(started.wait, 10)
        second = asyncio.ensure_future(client.post("/api/sessions", headers=BEARER, json={
            "profile": "py", "cwd": str(repo), "beads": False,
        }))
        await asyncio.sleep(0.3)
        assert not second.done(), "the no-worktree create ran while a create held the name"
        release.set()
        one, two = await asyncio.gather(first, second)
        assert one.status == 201, await one.text()
        assert two.status == 201, await two.text()
        names = [(await one.json())["name"], (await two.json())["name"]]
        assert names[0] != names[1]
        cwd = Path(mgr.get(names[0]).sdef.cwd)
        assert re.fullmatch(rf"{names[0]}-{STAMP}", cwd.name), cwd.name
        # Only the worktree create cut a checkout: the no-worktree create left
        # none behind, and the name was not refused after a checkout existed.
        checkouts = list(worktree.worktrees_dir(repo).iterdir())
        assert checkouts == [cwd], checkouts

    _launching(scenario)


def test_two_auto_named_creates_in_two_repositories_match_their_checkouts(
        home, repo, repo_b, daemon_env):
    async def scenario(client, mgr):
        one, two = await asyncio.gather(
            _post(client, cwd=str(repo)),
            _post(client, cwd=str(repo_b)),
        )
        assert one.status == 201, await one.text()
        assert two.status == 201, await two.text()
        names = [(await one.json())["name"], (await two.json())["name"]]
        assert names[0] != names[1]
        for name, root in zip(names, (repo, repo_b)):
            cwd = Path(mgr.get(name).sdef.cwd)
            assert cwd.parent == worktree.worktrees_dir(root)
            assert re.fullmatch(rf"{name}-{STAMP}", cwd.name), (name, cwd.name)

    _launching(scenario)
