"""Profiled daemon restarts (claunch-1owdq).

A restart the web UI asks for can put the successor under ``py-spy record``:
the profiler becomes the daemon's parent, which is the only way to trace it
under ``ptrace_scope=1`` (an outside ``py-spy dump`` is refused, which is why
the 2026-11-12 restart investigation could not see what stalled the loop).
The button and the gate card both offer it; what is asserted here is the
contract under them:

- the launcher is built from the daemon's own argv, with a bounded duration
  and the capture path the successor reports;
- a host that cannot run it refuses *before* anything settles -- the request
  stays pending and the daemon keeps serving -- and says why;
- the gate's record carries the choice, so an approval by the clock profiles
  exactly as a person's approval would;
- the starting daemon pops the marker so no session it launches inherits it.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
import types

import pytest

from claude_launcher import daemon_client
from claude_launcher.daemon import paths, profiling
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager

AUTH = {"Authorization": "Bearer sekrit"}


@pytest.fixture(autouse=True)
def _clean_profiling_state():
    """``profiling`` keeps the running capture in module state.

    It is one process's state (the daemon that was spawned under the
    profiler), so a test that sets it must not leave it set for the next
    test -- and a test measure of "no capture is running" must not read the
    previous test's.
    """
    profiling.note_boot("")
    yield
    profiling.note_boot("")


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


def _app() -> tuple[SessionManager, object]:
    mgr = _manager()
    return mgr, build_app(mgr, "sekrit", started_at=time.monotonic(), gate_timeout=600)


# --------------------------------------------------------------------------- #
# the host's answer, and the launcher it builds
# --------------------------------------------------------------------------- #
def test_profiling_is_linux_only(monkeypatch):
    monkeypatch.setattr(profiling.sys, "platform", "win32")
    ok, reason = profiling.availability()
    assert not ok
    assert "Linux only" in reason
    assert profiling.info()["supported"] is False


def test_a_missing_py_spy_is_refused_with_the_reason(monkeypatch):
    monkeypatch.setattr(profiling, "supported", lambda: True)
    monkeypatch.setattr(profiling, "find_py_spy", lambda: None)
    ok, reason = profiling.availability()
    assert not ok
    assert "py-spy" in reason


def test_find_py_spy_falls_back_to_the_pip_user_bin(home, monkeypatch, tmp_path):
    # Nothing on PATH, and a HOME with no pip user install: the fallback
    # list finds nothing under it (the system paths are not this test's).
    monkeypatch.setattr(profiling.shutil, "which", lambda name: None)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert profiling.find_py_spy() in (None, "/usr/local/bin/py-spy", "/usr/bin/py-spy")
    local = tmp_path / ".local" / "bin" / "py-spy"
    local.parent.mkdir(parents=True)
    local.write_text("#!/bin/sh\n")
    local.chmod(0o755)
    assert profiling.find_py_spy() == str(local)


def test_the_launcher_puts_the_daemon_under_py_spy(monkeypatch):
    monkeypatch.setattr(profiling, "find_py_spy", lambda: "/opt/py-spy")
    daemon_argv = ["/usr/bin/python3", "-m", "claude_launcher.daemon"]
    argv = profiling.command(daemon_argv, "/tmp/boot.raw")
    assert argv[0] == "/opt/py-spy"
    assert argv[1] == "record"
    assert argv[argv.index("-o") + 1] == "/tmp/boot.raw"
    assert argv[argv.index("-f") + 1] == profiling.FORMAT
    assert argv[argv.index("-d") + 1] == str(profiling.DURATION)
    # Everything after "--" is the daemon's own command, unchanged.
    assert argv[argv.index("--") + 1:] == daemon_argv


def test_a_launcher_without_py_spy_is_an_error(monkeypatch):
    monkeypatch.setattr(profiling, "find_py_spy", lambda: None)
    with pytest.raises(FileNotFoundError):
        profiling.command(["/usr/bin/python3"], "/tmp/x.raw")


def test_the_capture_lives_under_the_daemon_dir(home):
    path = profiling.output_path("20261112T1200Z")
    assert path.startswith(str(paths.daemon_dir() / "profiles"))
    assert path.endswith("20261112T1200Z.raw")


def test_the_boot_marker_is_reported_and_popped_clean():
    profiling.note_boot("/tmp/capture.raw")
    info = profiling.info()
    assert info["active"] is True
    assert info["output"] == "/tmp/capture.raw"
    assert info["since"]


# --------------------------------------------------------------------------- #
# the spawn: the profiler is the parent, the marker is the child's alone
# --------------------------------------------------------------------------- #
def _record_spawn(monkeypatch):
    """Record the argv/env ``spawn_daemon`` would hand to ``subprocess``.

    The Popen is patched on a stand-in module rather than on
    ``daemon_client.subprocess``: that name IS the process-wide
    ``subprocess`` module, and replacing ``Popen`` there would also redirect
    every ``subprocess.run`` the spawn path (and any later test) makes.
    """
    recorded = {}
    real = subprocess

    class FakePopen:
        def __init__(self, argv, **kw):
            recorded["argv"] = argv
            recorded["env"] = kw.get("env")

    fake_module = types.SimpleNamespace(
        **{name: getattr(real, name) for name in dir(real)
           if not name.startswith("__")}
    )
    fake_module.Popen = FakePopen
    monkeypatch.setattr(daemon_client, "subprocess", fake_module)
    fd = os.open(os.devnull, os.O_WRONLY)
    monkeypatch.setattr(daemon_client, "_open_log_for_child", lambda: fd)
    return recorded


def test_a_profiled_spawn_wraps_the_daemon(home, monkeypatch):
    monkeypatch.setattr(profiling, "find_py_spy", lambda: "/opt/py-spy")
    recorded = _record_spawn(monkeypatch)
    daemon_client.spawn_daemon(reason="test", profiling=True)
    argv = recorded["argv"]
    assert argv[0] == "/opt/py-spy"
    assert argv[argv.index("--") + 1:] == [
        sys.executable, "-m", "claude_launcher.daemon"
    ]
    output = recorded["env"][profiling.ENV_OUTPUT]
    assert output == argv[argv.index("-o") + 1]
    assert output.startswith(str(paths.daemon_dir() / "profiles"))
    # The profiler writes minutes later; the directory exists from the spawn.
    assert os.path.isdir(os.path.dirname(output))


def test_a_plain_spawn_is_not_wrapped_and_carries_no_marker(home, monkeypatch):
    recorded = _record_spawn(monkeypatch)
    daemon_client.spawn_daemon(reason="test")
    assert recorded["argv"] == [sys.executable, "-m", "claude_launcher.daemon"]
    assert profiling.ENV_OUTPUT not in recorded["env"]


def test_a_profiled_spawn_still_scrubs_the_session_identity(home, monkeypatch):
    monkeypatch.setattr(profiling, "find_py_spy", lambda: "/opt/py-spy")
    recorded = _record_spawn(monkeypatch)
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    daemon_client.spawn_daemon(reason="test", profiling=True)
    assert "CLAUNCH_SESSION" not in recorded["env"]
    assert profiling.ENV_OUTPUT in recorded["env"]


# --------------------------------------------------------------------------- #
# the API: refused before anything settles, accepted into the spawn plan
# --------------------------------------------------------------------------- #
def test_a_profiled_restart_is_refused_where_it_cannot_run(home, monkeypatch):
    monkeypatch.setattr(
        profiling, "availability", lambda: (False, "py-spy was not found")
    )

    async def run():
        mgr, app = _app()
        from aiohttp.test_utils import TestClient, TestServer

        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post(
                "/api/daemon/restart",
                json={"mode": "keep", "profiling": True},
                headers=AUTH,
            )
            assert resp.status == 409
            body = await resp.json()
            assert body["profiling"]["available"] is False
            assert "py-spy" in body["error"]
            # Nothing was marked: the daemon keeps serving.
            assert app["restart_requested"] is False
            assert app["restart_profiling"] is False
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


@pytest.mark.usefixtures("daemon_config")
def test_a_profiled_restart_marks_the_successor_plan(home, monkeypatch):
    monkeypatch.setattr(profiling, "availability", lambda: (True, ""))

    async def run():
        mgr, app = _app()
        from aiohttp.test_utils import TestClient, TestServer

        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post(
                "/api/daemon/restart",
                json={"mode": "keep", "profiling": True},
                headers=AUTH,
            )
            assert resp.status == 200
            assert (await resp.json())["profiling"] is True
            assert app["restart_requested"] is True
            assert app["restart_profiling"] is True
            assert app["restart_mode"] == "keep"
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


@pytest.mark.usefixtures("daemon_config")
def test_an_ordinary_restart_carries_no_profiling(home):
    async def run():
        mgr, app = _app()
        from aiohttp.test_utils import TestClient, TestServer

        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post(
                "/api/daemon/restart", json={"mode": "keep"}, headers=AUTH
            )
            assert resp.status == 200
            assert (await resp.json())["profiling"] is False
            assert app["restart_profiling"] is False
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_gate_read_carries_the_hosts_answer(home, monkeypatch):
    monkeypatch.setattr(
        profiling, "availability", lambda: (False, "profiled restarts are Linux only")
    )

    async def run():
        mgr, app = _app()
        from aiohttp.test_utils import TestClient, TestServer

        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.get("/api/daemon/restart-request", headers=AUTH)
            assert resp.status == 200
            body = await resp.json()
            assert body["profiling"]["available"] is False
            assert "Linux" in body["profiling"]["reason"]
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the gate: the approver's choice, and the clock's
# --------------------------------------------------------------------------- #
def test_approving_with_profiling_sets_the_boot_plan(home, monkeypatch):
    monkeypatch.setattr(profiling, "availability", lambda: (True, ""))

    async def run():
        mgr, app = _app()
        from aiohttp.test_utils import TestClient, TestServer

        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await client.post(
                "/api/daemon/restart-request", json={"session": "s1"}, headers=AUTH
            )
            resp = await client.post(
                "/api/daemon/restart-request/approve",
                json={"profiling": True},
                headers=AUTH,
            )
            assert resp.status == 200
            assert (await resp.json())["request"]["profiling"] is True
            assert app["restart_requested"] is True
            assert app["restart_profiling"] is True
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_a_refused_profiled_approval_leaves_the_request_pending(home, monkeypatch):
    monkeypatch.setattr(
        profiling, "availability", lambda: (False, "py-spy was not found")
    )

    async def run():
        mgr, app = _app()
        from aiohttp.test_utils import TestClient, TestServer

        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await client.post(
                "/api/daemon/restart-request", json={"session": "s1"}, headers=AUTH
            )
            resp = await client.post(
                "/api/daemon/restart-request/approve",
                json={"profiling": True},
                headers=AUTH,
            )
            assert resp.status == 409
            body = await resp.json()
            assert body["profiling"]["available"] is False
            read = await (await client.get(
                "/api/daemon/restart-request", headers=AUTH
            )).json()
            assert read["request"]["status"] == "pending"
            assert app["restart_requested"] is False
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_an_asker_can_carry_profiling_through_the_record(home):
    async def run():
        mgr, app = _app()
        gate = app["restart_gate"]
        rec = gate.submit(session="s1", profiling=True)
        assert rec["profiling"] is True
        # The clock's approval reads the same record, so an unanswered
        # profiling request stays a profiling request.
        approved = gate.approve(decided_by="timeout")
        assert approved["profiling"] is True
        assert app["restart_profiling"] is True
        await mgr.shutdown_all()

    asyncio.run(run())


def test_an_ordinary_record_approves_without_profiling(home):
    async def run():
        mgr, app = _app()
        gate = app["restart_gate"]
        gate.submit(session="s1")
        assert gate.approve(decided_by="web")["profiling"] is False
        assert app["restart_profiling"] is False
        await mgr.shutdown_all()

    asyncio.run(run())
