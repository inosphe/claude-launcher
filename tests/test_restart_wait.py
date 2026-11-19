"""The daemon's half of ``await_daemon_restart`` (claunch-2ybw3.4).

Covers ``daemon/restart_wait.py`` -- the configured timeout, whether a
session's call can outlive a restart (``kept``), the marker a registration
leaves and what the next daemon makes of it (``consume``) -- and the
``/api/sessions/<name>/restart-wait`` route. Who the resume nudge then leaves
out is in tests/test_resume_nudge.py; the tool is in
tests/test_restart_wait_mcp.py.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from claude_launcher import store
from claude_launcher.daemon import paths
from claude_launcher.daemon import restart_wait as rw


def _hosted(name="a", *, exited=False, cwd=""):
    """A session whose PTY the host holds: it has something to detach."""
    return SimpleNamespace(
        sdef=SimpleNamespace(name=name, cwd=cwd), exited=exited,
        pty=SimpleNamespace(detach=lambda: None),
    )


def _in_daemon(name="a", *, cwd=""):
    """A session whose PTY the daemon holds: nothing to hand to a host."""
    return SimpleNamespace(
        sdef=SimpleNamespace(name=name, cwd=cwd), exited=False, pty=SimpleNamespace(),
    )


@pytest.fixture
def host_on(monkeypatch):
    real = store.daemon_config
    monkeypatch.setattr(store, "daemon_config", lambda: {**real(), "pty_host": True})


def _configured(monkeypatch, value):
    real = store.daemon_config
    monkeypatch.setattr(
        store, "daemon_config", lambda: {**real(), "restart_wait_timeout": value})


# -- the timeout ---------------------------------------------------------------------------

def test_the_default_timeout_is_the_setting_and_it_ships_as_1800(home):
    assert store.DAEMON_DEFAULTS["restart_wait_timeout"] == 1800.0
    assert rw.default_timeout() == 1800.0
    assert rw.timeout_from(None) == 1800.0


def test_the_setting_moves_the_default(home, monkeypatch):
    _configured(monkeypatch, 600)
    assert rw.default_timeout() == 600.0
    assert rw.timeout_from(None) == 600.0
    assert rw.timeout_from(45) == 45.0  # a call's own value still wins


@pytest.mark.parametrize("value", [0, -5, 10, 10 ** 9, "soon", None, True, float("nan")])
def test_an_unusable_setting_reads_as_the_default(home, monkeypatch, value):
    _configured(monkeypatch, value)
    assert rw.default_timeout() == rw.DEFAULT_TIMEOUT


@pytest.mark.parametrize("value", [29, 86401, "60", True, float("inf")])
def test_a_request_outside_the_bounds_is_refused(home, value):
    with pytest.raises(ValueError, match="timeout"):
        rw.timeout_from(value)


def test_a_request_may_ask_for_more_than_the_default(home):
    assert rw.timeout_from(3600) == 3600.0
    assert rw.timeout_from(30) == 30.0
    assert rw.timeout_from(86400) == 86400.0


# -- can the call outlive a restart --------------------------------------------------------

def test_a_session_the_pty_host_holds_is_kept(home, host_on):
    assert rw.kept(_hosted()) == (True, "")


def test_a_session_the_daemon_holds_is_not_kept(home, host_on):
    ok, reason = rw.kept(_in_daemon())
    assert ok is False
    assert "pty_host" in reason and "relaunched" in reason


def test_a_hosted_session_is_not_kept_once_the_setting_is_off(home):
    # The isolated home's setting is the shipped default: off.
    ok, reason = rw.kept(_hosted())
    assert ok is False
    assert "turned off" in reason


def test_an_exited_session_is_not_kept(home, host_on):
    ok, reason = rw.kept(_hosted(exited=True))
    assert ok is False and "exited" in reason


# -- the marker ----------------------------------------------------------------------------

def test_register_leaves_a_marker_in_the_sessions_directory(home):
    record = rw.register("w1", timeout=1800.0, boot_id="boot-a", now=1000.0)
    assert record == {
        "session": "w1", "boot_id": "boot-a", "registered_at": 1000.0,
        "timeout": 1800.0, "deadline": 2800.0,
    }
    assert (paths.session_dir("w1") / rw.MARKER).is_file()
    assert rw.read("w1") == record


def test_clear_says_whether_there_was_one(home):
    rw.register("w1", timeout=60.0, boot_id="b")
    assert rw.clear("w1") is True
    assert rw.clear("w1") is False
    assert rw.read("w1") is None


def test_an_adopted_session_inside_its_wait_is_left_off_the_nudge(home):
    rw.register("w1", timeout=1800.0, boot_id="b", now=1000.0)
    assert rw.consume(["w1", "w2"], ["w1", "w2"], now=1500.0) == {"w1"}


def test_a_relaunched_session_is_nudged_whatever_its_marker_says(home):
    rw.register("w1", timeout=1800.0, boot_id="b", now=1000.0)
    assert rw.consume(["w1"], [], now=1500.0) == set()


def test_a_wait_that_ran_out_while_the_daemon_was_down_is_nudged(home):
    rw.register("w1", timeout=60.0, boot_id="b", now=1000.0)
    assert rw.consume(["w1"], ["w1"], now=1060.0) == set()
    rw.register("w1", timeout=60.0, boot_id="b", now=1000.0)
    assert rw.consume(["w1"], ["w1"], now=5000.0) == set()


@pytest.mark.parametrize("adopted", [["w1"], []])
def test_a_marker_is_read_once(home, adopted):
    rw.register("w1", timeout=1800.0, boot_id="b", now=1000.0)
    rw.consume(["w1"], adopted, now=1500.0)
    assert rw.read("w1") is None
    # ...so the restart after this one does not find it again.
    assert rw.consume(["w1"], ["w1"], now=1600.0) == set()


def test_an_unreadable_marker_excuses_nobody_and_is_removed(home):
    path = paths.session_dir("w1") / rw.MARKER
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert rw.consume(["w1"], ["w1"], now=1.0) == set()
    assert not path.exists()


def test_a_marker_without_a_usable_deadline_excuses_nobody(home):
    path = paths.session_dir("w1") / rw.MARKER
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"session": "w1", "deadline": "later"}', encoding="utf-8")
    assert rw.consume(["w1"], ["w1"], now=1.0) == set()


# -- the route -----------------------------------------------------------------------------

def _serve(tmp_path, known, body):
    """Run ``body(client, headers, app)`` against an app that knows ``known``."""
    import asyncio

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100,
                                 restore_default=False)
        real_get = manager.get
        manager.get = lambda name: known[name] if name in known else real_get(name)
        app = build_app(manager, "secret", started_at=0.0)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await body(client, {"Authorization": "Bearer secret"}, app)
        finally:
            await client.close()
            await manager.shutdown_all()

    asyncio.run(run())


def test_post_registers_a_kept_session_and_names_this_daemon(home, tmp_path, host_on):
    known = {"a": _hosted("a", cwd=str(tmp_path))}

    async def body(client, headers, app):
        url = "/api/sessions/a/restart-wait"
        assert (await client.post(url, json={})).status == 401

        resp = await client.post(url, json={}, headers=headers)
        assert resp.status == 201
        got = await resp.json()
        assert got["supported"] is True
        assert got["boot_id"] == app["boot_id"]
        assert got["timeout"] == 1800.0
        marker = rw.read("a")
        assert marker["boot_id"] == app["boot_id"]
        assert marker["deadline"] == got["deadline"]

        resp = await client.post(url, json={"timeout": 3600}, headers=headers)
        assert (await resp.json())["timeout"] == 3600.0
        assert rw.read("a")["timeout"] == 3600.0

        bad = await client.post(url, json={"timeout": 5}, headers=headers)
        assert bad.status == 400
        assert "timeout" in (await bad.json())["error"]

        assert (await client.post(
            "/api/sessions/zz/restart-wait", json={}, headers=headers)).status == 400

        gone = await client.delete(url, headers=headers)
        assert await gone.json() == {"session": "a", "cleared": True}
        assert rw.read("a") is None
        again = await client.delete(url, headers=headers)
        assert (await again.json())["cleared"] is False

    _serve(tmp_path, known, body)


def test_post_tells_an_unkept_session_so_and_records_nothing(home, tmp_path, host_on):
    known = {"a": _in_daemon("a", cwd=str(tmp_path))}

    async def body(client, headers, app):
        resp = await client.post(
            "/api/sessions/a/restart-wait", json={}, headers=headers)
        assert resp.status == 200
        got = await resp.json()
        assert got["supported"] is False
        assert "pty_host" in got["reason"]
        assert got["boot_id"] == app["boot_id"]
        assert rw.read("a") is None

    _serve(tmp_path, known, body)
