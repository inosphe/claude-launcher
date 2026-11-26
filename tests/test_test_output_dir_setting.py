"""GET /api/test-output-dir: daemon.test_output_dir from the Settings page,
read-only (claunch-pyv3d.1).

A1 GET answers the saved setting ("" when unset) and the root it resolves
   to now -- the built-in per-platform default when empty
A2 a set value shows up in ``configured`` and ``resolved``; a relative
   value anchors at the launcher home
A3 the route is read-only: PUT is a 405 and the config file is untouched
"""

from __future__ import annotations

import asyncio
import time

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


def test_put_is_refused_and_leaves_the_file(home):
    async def body(client):
        resp = await client.put(
            "/api/test-output-dir", json={"configured": "/elsewhere"}, headers=BEARER
        )
        assert resp.status == 405
        assert store.daemon_config().get("test_output_dir") in (None, "")

    _with_client(body)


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
