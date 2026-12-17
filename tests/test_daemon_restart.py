"""The web UI's daemon restart: one POST, and the daemon succeeds itself.

Two halves, tested separately because they run in different lifetimes.
``POST /api/daemon/restart`` happens while the daemon serves: it must mark
the intent and trip the ordinary shutdown path — nothing more, so every
teardown guarantee shutdown already has (client notice, session drain,
daemon.json removal) is inherited rather than re-implemented. The spawn
happens after the loop is gone: ``main`` reads the intent off ``_serve``'s
return value and starts the successor only once the singleton lock is
released, so the new daemon finds it free instead of waiting out the grace
window.
"""

from __future__ import annotations

import asyncio
import os
import time

import pytest

from claude_launcher.daemon import __main__ as daemon_main
from claude_launcher.daemon import paths
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


# --------------------------------------------------------------------------- #
# the endpoint: mark intent, trip the ordinary shutdown
# --------------------------------------------------------------------------- #
@pytest.mark.usefixtures("daemon_config")
def test_restart_marks_intent_and_trips_the_shutdown_event(home):
    from aiohttp.test_utils import TestClient, TestServer

    async def run():
        mgr = _manager()
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post(
                "/api/daemon/restart", headers={"Authorization": "Bearer sekrit"}
            )
            assert resp.status == 200
            assert (await resp.json())["restarting"] is True
            assert app["restart_requested"] is True
            # The event trips a beat later (the reply must get out first).
            await asyncio.wait_for(app["shutdown_event"].wait(), timeout=2.0)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_restart_needs_a_credential(home):
    """State-changing like every other endpoint: no token, no restart."""
    from aiohttp.test_utils import TestClient, TestServer

    async def run():
        mgr = _manager()
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post("/api/daemon/restart")
            assert resp.status == 401
            assert app["restart_requested"] is False
            assert not app["shutdown_event"].is_set()
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_a_plain_shutdown_carries_no_restart_intent(home):
    """The two endpoints share the event; only one of them means 'come back'."""
    from aiohttp.test_utils import TestClient, TestServer

    async def run():
        mgr = _manager()
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post(
                "/api/daemon/shutdown", headers={"Authorization": "Bearer sekrit"}
            )
            assert resp.status == 200
            await asyncio.wait_for(app["shutdown_event"].wait(), timeout=2.0)
            assert app["restart_requested"] is False
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the handoff: main() spawns the successor, and only for a restart
# --------------------------------------------------------------------------- #
def _drive_main(monkeypatch, code: int, *, bound_port: int = 0) -> list:
    """Run ``main`` over a stubbed serve loop, recording successor spawns.

    Logging is stubbed out along with it: ``main`` would otherwise attach a
    root-logger FileHandler to this test's temp home and leave it open for
    the rest of the session — a handle into a directory pytest is about to
    delete, and one every later test would keep writing into.
    """
    spawned = []

    async def fake_serve(host, port, cfg, bound=None, plan=None):
        if bound is not None and bound_port:
            bound["port"] = bound_port
        return code

    monkeypatch.setattr(daemon_main, "_setup_logging", lambda foreground: None)
    monkeypatch.setattr(daemon_main, "_serve", fake_serve)
    monkeypatch.setattr(
        daemon_main.daemon_client, "spawn_daemon", lambda env=None, **_: spawned.append(env)
    )
    assert daemon_main.main([]) == 0
    return spawned


@pytest.mark.usefixtures("daemon_config")
@pytest.mark.usefixtures("environ_restore")
def test_a_restart_exit_spawns_the_successor(home, monkeypatch):
    assert len(_drive_main(monkeypatch, daemon_main.RESTART_CODE)) == 1


@pytest.mark.usefixtures("daemon_config")
@pytest.mark.usefixtures("environ_restore")
def test_a_plain_exit_spawns_nothing(home, monkeypatch):
    assert _drive_main(monkeypatch, 0) == []


# --------------------------------------------------------------------------- #
# the address: a restart the browser can follow
# --------------------------------------------------------------------------- #
@pytest.mark.usefixtures("daemon_config")
@pytest.mark.usefixtures("environ_restore")
def test_a_named_instance_hands_its_port_to_the_successor(home, monkeypatch):
    """An instance binds an ephemeral port, so nothing but this would put the
    successor back on the address the page that asked for the restart is on.

    Asserted on the environment handed to the spawn, never on this process's
    own: the pin belongs to the child, and a daemon that set it on itself on
    the way out would leave it behind for whatever shares that environment.
    """
    monkeypatch.setenv(paths.INSTANCE_ENV, "inst")
    monkeypatch.delenv("CLAUNCH_DAEMON_PORT", raising=False)

    spawned = _drive_main(monkeypatch, daemon_main.RESTART_CODE, bound_port=45671)
    assert spawned[0][daemon_main.SUCCESSOR_PORT_ENV] == "45671"
    assert "CLAUNCH_DAEMON_PORT" not in spawned[0]
    assert "CLAUNCH_DAEMON_PORT" not in os.environ


@pytest.mark.usefixtures("daemon_config")
@pytest.mark.usefixtures("environ_restore")
def test_the_successor_binds_the_handed_port_and_keeps_it_from_its_sessions(
    home, monkeypatch
):
    """The other half of the handoff: the successor binds the port it was
    handed and removes the variable before serving, so a session it launches
    (whose environment starts from the daemon's own) carries no port.

    A port left in a session's environment reached any daemon that session
    auto-started with ``claunch -L other``, and that instance then tried to
    bind this one's port (claunch-d55af).
    """
    monkeypatch.setenv(paths.INSTANCE_ENV, "inst")
    monkeypatch.delenv("CLAUNCH_DAEMON_PORT", raising=False)
    monkeypatch.setenv(daemon_main.SUCCESSOR_PORT_ENV, "45671")
    seen = {}

    async def fake_serve(host, port, cfg, bound=None, plan=None):
        seen["port"] = port
        seen["env"] = dict(os.environ)
        return 0

    monkeypatch.setattr(daemon_main, "_setup_logging", lambda foreground: None)
    monkeypatch.setattr(daemon_main, "_serve", fake_serve)
    assert daemon_main.main([]) == 0

    assert seen["port"] == 45671
    assert daemon_main.SUCCESSOR_PORT_ENV not in seen["env"]
    assert "CLAUNCH_DAEMON_PORT" not in seen["env"]


@pytest.mark.usefixtures("daemon_config")
@pytest.mark.usefixtures("environ_restore")
def test_a_pinned_port_is_left_alone(home, monkeypatch):
    """Already pinned: the successor inherits that pin as-is, so there is
    nothing for this to override — it hands over no environment at all."""
    monkeypatch.setenv(paths.INSTANCE_ENV, "inst")
    monkeypatch.setenv("CLAUNCH_DAEMON_PORT", "9999")

    spawned = _drive_main(monkeypatch, daemon_main.RESTART_CODE, bound_port=45671)
    assert spawned == [None]
    assert os.environ["CLAUNCH_DAEMON_PORT"] == "9999"


@pytest.mark.usefixtures("daemon_config")
@pytest.mark.usefixtures("environ_restore")
def test_the_default_daemon_pins_nothing(home, monkeypatch):
    """Its port is fixed in the config; the successor rebinds it by itself,
    and an env pin would outlive a later config edit."""
    monkeypatch.delenv(paths.INSTANCE_ENV, raising=False)
    monkeypatch.delenv("CLAUNCH_DAEMON_PORT", raising=False)

    assert _drive_main(monkeypatch, daemon_main.RESTART_CODE, bound_port=45671) == [None]
    assert "CLAUNCH_DAEMON_PORT" not in os.environ


# --------------------------------------------------------------------------- #
# the lock is free before the loop's teardown joins the executor
# --------------------------------------------------------------------------- #
@pytest.mark.usefixtures("daemon_config")
@pytest.mark.usefixtures("environ_restore")
def test_the_lock_is_released_while_an_executor_thread_is_still_blocked(
    home, monkeypatch
):
    """A worker stuck in the default executor must not keep the lock held.

    The cflow RestartClock runs the project's restart command (here,
    ``tools/restart_live.ps1`` -> ``claunch daemon restart``) in the default
    executor. That subprocess cannot finish until a successor daemon
    answers, and the successor cannot start while this process holds the
    singleton lock — so releasing only after asyncio's executor join (the
    ``asyncio.run`` teardown) is a deadlock of three parties, seen live on
    2026-09-11 and broken only by the 300s THREAD_JOIN_TIMEOUT. ``main``
    must release the lock, and spawn the successor, with that thread still
    blocked.
    """
    import threading

    from claude_launcher.daemon import runtime_state

    unblock = threading.Event()
    spawned: list = []

    async def fake_serve(host, port, cfg, bound=None, plan=None):
        loop = asyncio.get_running_loop()
        # Fire-and-forget into the default executor, exactly like a clock
        # tick that asyncio.to_thread()'d a subprocess.run() and was then
        # cancelled by shutdown: the future is dropped, the thread lives on.
        loop.run_in_executor(None, unblock.wait)
        await asyncio.sleep(0.05)
        return daemon_main.RESTART_CODE

    monkeypatch.setattr(daemon_main, "_setup_logging", lambda foreground: None)
    monkeypatch.setattr(daemon_main, "_serve", fake_serve)
    monkeypatch.setattr(
        daemon_main.daemon_client, "spawn_daemon", lambda env=None, **_: spawned.append(env)
    )

    worker = threading.Thread(target=lambda: daemon_main.main([]), daemon=True)
    worker.start()
    try:
        deadline = time.monotonic() + 5.0
        probe = runtime_state.SingletonLock()
        while time.monotonic() < deadline:
            if spawned and probe.acquire():
                break
            time.sleep(0.05)
        else:
            raise AssertionError(
                "main() kept the singleton lock (or withheld the successor) "
                "while the executor thread was blocked"
            )
        probe.release()
        assert not unblock.is_set()
    finally:
        unblock.set()
        worker.join(timeout=5.0)


# --------------------------------------------------------------------------- #
# the listening socket comes back when asyncio closes it
# --------------------------------------------------------------------------- #
def test_the_listener_is_reopened_after_asyncio_closes_it(monkeypatch):
    """Windows' proactor closes the *listening* socket when one accept fails
    (WinError 64 from a client that gave up mid-handshake). The process and
    its sessions live on, nothing listens -- 2026-09-11 14:27. The watchdog
    must notice and start a new site on the same port."""
    from aiohttp import web, ClientSession

    monkeypatch.setattr(daemon_main, "LISTENER_POLL", 0.05)

    async def run():
        app = web.Application()
        app.router.add_get("/ping", lambda r: web.Response(text="pong"))
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        box = {"site": site}
        watchdog = asyncio.ensure_future(
            daemon_main._listener_watchdog(box, runner, "127.0.0.1", port)
        )
        try:
            site._server.close()                    # what the proactor does
            await asyncio.sleep(0)
            assert not daemon_main._listener_alive(site)
            for _ in range(100):                    # up to ~5 s
                await asyncio.sleep(0.05)
                if box["site"] is not site and daemon_main._listener_alive(box["site"]):
                    break
            else:
                raise AssertionError("watchdog did not re-open the listener")
            async with ClientSession() as http:
                async with http.get(f"http://127.0.0.1:{port}/ping") as resp:
                    assert await resp.text() == "pong"
        finally:
            watchdog.cancel()
            try:
                await watchdog
            except asyncio.CancelledError:
                pass
            await runner.cleanup()

    asyncio.run(run())


def test_health_answers_503_once_a_stop_is_requested(home):
    """The listener outlives the shutdown request by the whole session drain;
    a 200 in that window let the restart CLI mistake the dying daemon for
    the successor (2026-09-11 22:18). Health says 'stopping' instead."""
    from aiohttp.test_utils import TestClient, TestServer

    async def run():
        mgr = _manager()
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.get("/api/health")
            assert resp.status == 200 and (await resp.json())["status"] == "ok"
            app["shutdown_event"].set()
            resp = await client.get("/api/health")
            assert resp.status == 503
            body = await resp.json()
            assert body["status"] == "stopping" and body["boot_id"] == app["boot_id"]
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_daemon_json_removal_retries_a_windows_share_violation(home, monkeypatch):
    from claude_launcher.daemon import runtime_state
    import pathlib

    path = paths.daemon_json()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")
    real_unlink = pathlib.Path.unlink
    failures = {"left": 2}

    def flaky(self, *a, **kw):
        if self == path and failures["left"] > 0:
            failures["left"] -= 1
            raise PermissionError(32, "another process has the file open")
        return real_unlink(self, *a, **kw)

    monkeypatch.setattr(pathlib.Path, "unlink", flaky)
    monkeypatch.setattr(runtime_state, "REMOVE_RETRY_DELAY", 0.0)
    runtime_state.remove_daemon_json()
    assert not path.exists()
    assert failures["left"] == 0


def test_the_static_fingerprint_moves_with_the_dashboard_files(tmp_path):
    """claunch-ijzb9: /api/health's ``assets`` is how an open page learns its
    scripts are not the ones the daemon now serves. It changes when a file
    under web/static changes and stays put otherwise."""
    from claude_launcher.daemon.api import static_fingerprint

    (tmp_path / "app.js").write_text("one", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "x.css").write_text("a", encoding="utf-8")
    first = static_fingerprint(tmp_path)
    assert first and static_fingerprint(tmp_path) == first
    (tmp_path / "app.js").write_text("one plus", encoding="utf-8")
    assert static_fingerprint(tmp_path) != first
    assert static_fingerprint(tmp_path / "missing") == static_fingerprint(tmp_path / "gone")


def test_health_names_the_dashboard_files_it_serves(home):
    from aiohttp.test_utils import TestClient, TestServer
    from claude_launcher.daemon.api import static_fingerprint

    async def run():
        mgr = _manager()
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            body = await (await client.get("/api/health")).json()
            assert body["assets"] == static_fingerprint() != ""
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


@pytest.mark.usefixtures("daemon_config")
def test_a_boot_in_process_leaves_the_real_environment_as_it_found_it(home, monkeypatch):
    """claunch-08dgt: ``main()`` rewrites the real ``os.environ`` (session
    scrub, successor port); after the restore block it equals the snapshot."""
    from conftest import restored_environ

    monkeypatch.setenv("CLAUNCH_WINDOW_GRANT_ID", "g-08dgt")
    with restored_environ() as before:
        _drive_main(monkeypatch, 0)
        assert "CLAUNCH_WINDOW_GRANT_ID" not in os.environ
    assert dict(os.environ) == before


# --------------------------------------------------------------------------- #
# who asked (claunch-uvm1o.1): six restarts on 2026-12-17 left only "via: api"
# --------------------------------------------------------------------------- #
@pytest.mark.usefixtures("daemon_config")
def test_restart_keeps_who_sent_it_and_never_the_credential(home):
    from aiohttp.test_utils import TestClient, TestServer

    async def run():
        mgr = _manager()
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post(
                "/api/daemon/restart",
                headers={
                    "Authorization": "Bearer sekrit",
                    "User-Agent": "some-tool/1.0",
                    "Referer": "http://127.0.0.1:8378/?token=sekrit#x",
                    "X-Claunch-Session": "s42",
                },
            )
            assert resp.status == 200
            caller = app["shutdown_caller"]
            assert caller["via"] == "api"
            assert caller["auth"] == "bearer"
            assert caller["user_agent"] == "some-tool/1.0"
            assert caller["referer"] == "http://127.0.0.1:8378/"
            assert caller["session"] == "s42"
            assert caller["remote"]
            assert "sekrit" not in repr(caller)
            await asyncio.wait_for(app["shutdown_event"].wait(), timeout=2.0)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_shutdown_line_names_the_caller_and_the_hold_that_stood():
    from claude_launcher.daemon.restart_notice import describe_shutdown

    caller = {"via": "api", "remote": "127.0.0.1", "auth": "cookie",
              "user_agent": "Mozilla/5.0", "session": "", "origin": ""}
    hold = {"active": True, "until": "2026-12-17T07:35:00Z",
            "session": "sched", "reason": "integrate 1z8"}
    line = describe_shutdown(caller, hold)
    assert 'via="api"' in line and 'remote="127.0.0.1"' in line
    assert 'auth="cookie"' in line and 'user_agent="Mozilla/5.0"' in line
    assert "session=" not in line and "origin=" not in line  # empty fields left out
    assert 'hold=2026-12-17T07:35:00Z by=sched reason="integrate 1z8"' in line
    assert describe_shutdown(None, {"active": False}) == "via=unknown hold=none"


def test_a_boot_carries_the_caller_of_the_request_it_answers(home):
    from claude_launcher.daemon import restart_notice

    restart_notice.record_request(
        via="api", daemon={"pid": 1, "started_at": "t"},
        caller={"via": "api", "remote": "127.0.0.1", "auth": "cookie"})
    assert restart_notice.read_requests()[-1]["caller"]["auth"] == "cookie"
    restart_notice.note_boot(pid=2, started_at="t2", version="v", port=1)
    assert restart_notice.read_ledger()["boots"][-1]["requested_caller"]["remote"] == "127.0.0.1"
