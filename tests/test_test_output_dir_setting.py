"""GET/PUT /api/test-output-dir: daemon.test_output_dir from the Settings page
(claunch-pyv3d.1 read it; claunch-gb7db.1 made it editable).

A1 GET answers the saved setting ("" when unset) and the root it resolves
   to now -- the built-in per-platform default when empty
A2 a set value shows up in ``configured`` and ``resolved``; a relative
   value anchors at the launcher home
A3 PUT saves from the dashboard cookie only; a token request is a 403 and
   the config file is untouched
A4 PUT validates: "" restores the default, control characters / a long
   value / a root inside a git checkout or worktree / an uncreatable or
   non-directory root are 400 and nothing is
   saved; a directory created only to be refused is removed again
A5 PUT neither moves nor deletes the old root's contents
"""

from __future__ import annotations

import asyncio
import time

import pytest

from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import config, pytest_basetemp, store
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

BEARER = {"Authorization": "Bearer sekrit"}


def _with_client(body):
    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr))
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await body(client)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_get_answers_the_default_when_unset(home):
    async def body(client):
        resp = await client.get("/api/test-output-dir", headers=BEARER)
        assert resp.status == 200
        data = await resp.json()
        assert data["configured"] == ""
        assert data["resolved"] == str(pytest_basetemp.root())

    _with_client(body)


def test_get_answers_a_set_absolute_value(home, tmp_path):
    value = str(tmp_path / "claunch-test-output-dir")  # absolute on every host
    store.set_daemon_field("test_output_dir", value)

    async def body(client):
        resp = await client.get("/api/test-output-dir", headers=BEARER)
        assert resp.status == 200
        data = await resp.json()
        assert data["configured"] == value
        assert data["resolved"] == value

    _with_client(body)


def test_get_resolves_a_relative_value_at_the_launcher_home(home):
    store.set_daemon_field("test_output_dir", "my-test-output")

    async def body(client):
        resp = await client.get("/api/test-output-dir", headers=BEARER)
        assert resp.status == 200
        data = await resp.json()
        assert data["configured"] == "my-test-output"
        assert data["resolved"] == str(config.launcher_home() / "my-test-output")

    _with_client(body)


def _with_dashboard(body):
    """Like ``_with_client`` but ``body(client, cookie)`` gets the headers of a
    signed-in dashboard browser (tests/test_planner_token.py does the same)."""
    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr))
        app["cookie_sessions"].add("dash-cookie")
        cookie = {"Cookie": f"{app['cookie_name']}=dash-cookie"}
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await body(client, cookie)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def _put(client, headers, value):
    return client.put("/api/test-output-dir", json={"configured": value}, headers=headers)


def test_put_with_a_token_is_403_and_leaves_the_file(home, tmp_path):
    async def body(client, _cookie):
        resp = await _put(client, BEARER, str(tmp_path / "elsewhere"))
        assert resp.status == 403
        assert store.daemon_config().get("test_output_dir") in (None, "")
        assert not (tmp_path / "elsewhere").exists()

    _with_dashboard(body)


def test_put_from_the_dashboard_saves_creates_and_answers_the_get_shape(home, tmp_path):
    target = tmp_path / "new" / "root"

    async def body(client, cookie):
        resp = await _put(client, cookie, f"  {target}  ")
        assert resp.status == 200
        data = await resp.json()
        assert data["configured"] == str(target)
        assert data["resolved"] == str(target)
        assert "platform" in data and "windows" in data
        assert store.daemon_config()["test_output_dir"] == str(target)
        assert target.is_dir()
        # Read live: the next test run's root is the new one.
        assert pytest_basetemp.root() == target

    _with_dashboard(body)


def test_put_a_relative_value_anchors_at_the_launcher_home(home):
    async def body(client, cookie):
        resp = await _put(client, cookie, "rel-out")
        assert resp.status == 200
        assert (await resp.json())["resolved"] == str(config.launcher_home() / "rel-out")

    _with_dashboard(body)


def test_put_empty_restores_the_default(home, tmp_path):
    store.set_daemon_field("test_output_dir", str(tmp_path / "old"))

    async def body(client, cookie):
        resp = await _put(client, cookie, "   ")
        assert resp.status == 200
        data = await resp.json()
        assert data["configured"] == ""
        assert data["resolved"] == str(pytest_basetemp.root())
        assert store.daemon_config().get("test_output_dir") in (None, "")

    _with_dashboard(body)


@pytest.mark.parametrize(
    "value",
    ["/a\nb", "/a\tb", "/a\x7fb", "/" + "x" * 240],
    ids=["newline", "tab", "del", "241-chars"],
)
def test_put_refuses_control_characters_and_a_long_value(home, value):
    async def body(client, cookie):
        resp = await _put(client, cookie, value)
        assert resp.status == 400
        assert store.daemon_config().get("test_output_dir") in (None, "")

    _with_dashboard(body)


def test_put_refuses_a_non_string(home):
    async def body(client, cookie):
        resp = await client.put("/api/test-output-dir", json={"configured": 3}, headers=cookie)
        assert resp.status == 400

    _with_dashboard(body)


def test_put_refuses_a_file_and_saves_nothing(home, tmp_path):
    a_file = tmp_path / "plain"
    a_file.write_text("x")

    async def body(client, cookie):
        resp = await _put(client, cookie, str(a_file))
        assert resp.status == 400
        assert "not a directory" in (await resp.json())["error"]
        assert store.daemon_config().get("test_output_dir") in (None, "")

    _with_dashboard(body)


@pytest.mark.parametrize("git_entry", ["dir", "file"], ids=["checkout", "worktree"])
def test_put_refuses_a_root_inside_a_git_checkout(home, tmp_path, git_entry):
    # A checkout holds .git as a directory, a linked worktree as a file.
    repo = tmp_path / "repo"
    repo.mkdir()
    if git_entry == "dir":
        (repo / ".git").mkdir()
    else:
        (repo / ".git").write_text("gitdir: /elsewhere/.git/worktrees/repo\n")
    target = repo / "not" / "yet" / "there"

    async def body(client, cookie):
        resp = await _put(client, cookie, str(target))
        assert resp.status == 400
        assert "git checkout" in (await resp.json())["error"]
        assert not (repo / "not").exists()
        assert store.daemon_config().get("test_output_dir") in (None, "")

    _with_dashboard(body)


def test_put_that_cannot_create_leaves_no_empty_directory(home, tmp_path, monkeypatch):
    # The deepest level fails; the levels created above it must be removed.
    target = tmp_path / "made" / "also" / "fails"
    real_mkdir = pytest_basetemp.Path.mkdir

    def mkdir(self, mode=0o777, parents=False, exist_ok=False):
        if self == target:  # the levels above are made, then the last one fails
            real_mkdir(self.parent, parents=True, exist_ok=True)
            raise PermissionError(13, "Permission denied")
        return real_mkdir(self, mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(pytest_basetemp.Path, "mkdir", mkdir)

    async def body(client, cookie):
        resp = await _put(client, cookie, str(target))
        assert resp.status == 400
        assert "cannot create" in (await resp.json())["error"]
        assert not (tmp_path / "made").exists()
        assert store.daemon_config().get("test_output_dir") in (None, "")

    _with_dashboard(body)


def test_put_never_moves_or_deletes_the_old_root(home, tmp_path):
    old = tmp_path / "old-root"
    (old / "s1-run").mkdir(parents=True)
    (old / "s1-run" / "out.txt").write_text("kept")
    store.set_daemon_field("test_output_dir", str(old))

    async def body(client, cookie):
        resp = await _put(client, cookie, str(tmp_path / "new-root"))
        assert resp.status == 200
        assert (old / "s1-run" / "out.txt").read_text() == "kept"
        assert list((tmp_path / "new-root").iterdir()) == []

    _with_dashboard(body)


def test_get_on_posix_answers_platform_and_no_windows_block(home, monkeypatch):
    from claude_launcher import testout_guide

    monkeypatch.setattr(testout_guide, "windows", lambda: False)

    async def body(client):
        data = await (await client.get("/api/test-output-dir", headers=BEARER)).json()
        assert data["platform"] == "posix"
        assert data["windows"] is None

    _with_client(body)


def test_get_on_windows_answers_the_guidance_for_the_resolved_root(home, monkeypatch):
    """claunch-gb7db: on a Windows daemon the answer carries the commands
    with the root filled in and the Dev Drive state from a read-only query."""
    import subprocess

    from claude_launcher import testout_guide

    store.set_daemon_field("test_output_dir", "F:/t")
    monkeypatch.setattr(testout_guide, "windows", lambda: True)
    # The relative-path anchoring is platform-specific; pin the root itself.
    monkeypatch.setattr(pytest_basetemp, "root", lambda: __import__("pathlib").PurePosixPath("F:/t"))
    seen = []
    real_run = subprocess.run

    def fake_run(argv, *a, **kw):
        # The module is shared: other code in the request path runs git.
        if not (isinstance(argv, list) and argv[:1] == ["fsutil"]):
            return real_run(argv, *a, **kw)
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="신뢰할 수 있는 개발자 볼륨입니다.", stderr="")

    monkeypatch.setattr(testout_guide.subprocess, "run", fake_run)

    async def body(client):
        data = await (await client.get("/api/test-output-dir", headers=BEARER)).json()
        assert data["platform"] == "windows"
        win = data["windows"]
        assert win["drive"] == "F:"
        assert win["path"] == "F:\\t"
        assert win["dev_drive"]["state"] == "trusted"
        assert win["commands"]["devdrv_query"] == "fsutil devdrv query F:"
        assert win["commands"]["exclusion_add"] == "Add-MpPreference -ExclusionPath 'F:\\t'"
        assert seen == [["fsutil", "devdrv", "query", "F:"]]

    _with_client(body)
