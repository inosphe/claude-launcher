"""``POST /api/sessions/check`` reads the directory a ``workspace`` names.

The Spawn child form sends its Directory pick as a registered workspace
*name* (``body.workspace``), and an agent's ``spawn`` tool does the same. The
create resolves that name to the child's directory (``spawn.resolve_workspace``
inside ``spawn.check``); the check route used to ignore it and grade the
landing receiver in the **parent's** directory instead. A parent standing
outside any git repository then got an ``error`` grade ("no git repository is
readable in <parent cwd>"), and the form, which blocks on errors, refused a
create that would have started in a perfectly good repository
(claunch-d3m9i).

What these tests pin:

* a registered workspace is the directory the precheck reads, ahead of the
  parent's directory — the create's order;
* a name the registry does not hold is the create's own refusal, in the
  create's words, and the precheck does not fall back to the parent's
  directory to grade a repository the session would never be in.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys

_PY_CHILD = (
    "import sys\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip())\n"
)
_BEARER = {"Authorization": "Bearer sekrit"}


def _register_py_harness():
    from claude_launcher import lineage, profile, store

    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", _PY_CHILD]}}}
        )
    )
    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")


async def _serve(mgr, mm):
    import time

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app

    app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


def _check(tmp_path, monkeypatch, body_extra: dict, *, register: bool = True):
    """Post one check for a child of ``lead`` (whose cwd is NOT a git
    repository) and return the answer plus the directories the landing
    precheck was asked to read."""
    from claude_launcher import workspaces
    from claude_launcher.daemon import onboard
    from claude_launcher.daemon.harness import SessionDef
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    _register_py_harness()
    plain = tmp_path / "parent-home"
    plain.mkdir()
    repo = tmp_path / "EcsSample"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    if register:
        workspaces.add(str(repo), name="EcsSample")

    seen: list = []
    real = onboard.landing_precheck

    def spy(*args, **kwargs):
        seen.append(kwargs.get("cwd"))
        return real(*args, **kwargs)

    monkeypatch.setattr(onboard, "landing_precheck", spy)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(plain)))
            body = {
                "name": "kid", "parent": "lead", "beads": False,
                # A run that files a landing request, so the precheck applies.
                "cflow_inputs": {"relation": "independent"},
                **body_extra,
            }
            resp = await client.post("/api/sessions/check", headers=_BEARER, json=body)
            assert resp.status == 200, await resp.text()
            return await resp.json()
        finally:
            await mgr.shutdown_all()
            await client.close()

    return asyncio.run(run()), seen, plain, repo


def test_a_workspace_pick_is_the_directory_the_precheck_reads(home, tmp_path, monkeypatch):
    doc, seen, plain, repo = _check(tmp_path, monkeypatch, {"workspace": "EcsSample"})
    # The precheck read the workspace's repository, not the parent's home.
    assert seen, doc
    assert all(cwd and cwd != str(plain) for cwd in seen), seen
    from pathlib import Path

    assert Path(seen[-1]).resolve() == repo.resolve(), seen
    # ...so the parent standing outside git is no error of this create's.
    assert not any("no git repository" in e for e in doc["errors"]), doc
    assert doc.get("landing", {}).get("why", "").find(str(plain)) == -1, doc


def test_an_unregistered_workspace_is_refused_in_the_creates_words(
        home, tmp_path, monkeypatch):
    doc, seen, plain, _repo = _check(
        tmp_path, monkeypatch, {"workspace": "nope"}, register=False)
    assert doc["ok"] is False
    assert any("no workspace named 'nope'" in e for e in doc["errors"]), doc
    # No silent fall-back to the parent's directory: nothing was graded.
    assert seen == []
    assert "landing" not in doc
    assert not any(str(plain) in e for e in doc["errors"]), doc


def test_workspace_and_cwd_together_are_refused_like_the_create(
        home, tmp_path, monkeypatch):
    from claude_launcher import spawn as spawn_mod

    doc, seen, _plain, repo = _check(
        tmp_path, monkeypatch, {"workspace": "EcsSample", "cwd": str(tmp_path)})
    assert doc["ok"] is False
    assert spawn_mod.BOTH_DIRS in doc["errors"], doc
    assert seen == []
