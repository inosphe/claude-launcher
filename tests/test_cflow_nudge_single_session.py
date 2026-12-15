"""``responders.nudge`` reads one session by name, never the roster.

``flow_answer`` wakes the asking run's driver through :func:`responders.nudge`
after the answer is committed. That nudge used to fetch ``/api/sessions`` --
every record the daemon holds, exited ones included -- to find one row, which
was most of the tool's response time (claunch-pxir7.3). It now asks
``GET /api/sessions/{name}``, and stays best-effort: no failure of the nudge
reaches the caller.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import logging
import textwrap

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import daemon_client
from claude_launcher.cflow import responders
from claude_launcher.daemon import api as api_mod
from claude_launcher.daemon import work_checkout
from claude_launcher.daemon.manager import ManagerError


class _Client:
    """A daemon that answers single-session reads and records every call."""

    def __init__(self, records=None, *, get_error=None, post_error=None,
                 post_result=None):
        self.records = {r["name"]: r for r in (records or [])}
        self.get_error = get_error
        self.post_error = post_error
        self.post_result = post_result if post_result is not None else {
            "ok": True, "queued": True}
        self.gets = []
        self.posts = []

    def get(self, path, timeout=None, **_kw):
        self.gets.append((path, timeout))
        if self.get_error is not None:
            raise self.get_error
        prefix = "/api/sessions/"
        assert path.startswith(prefix), path
        name = path[len(prefix):]
        if name not in self.records:
            # what the API's error middleware makes of ManagerError
            raise daemon_client.DaemonClientError(
                f"GET {path}: no session named {name!r}", status=400)
        return dict(self.records[name])

    def post(self, path, body, timeout=None, **_kw):
        self.posts.append((path, body, timeout))
        if self.post_error is not None:
            raise self.post_error
        return self.post_result


def _use(monkeypatch, client):
    monkeypatch.setattr(responders.daemon_client, "connect", lambda: client)
    return client


def test_the_nudge_reads_one_session_and_never_the_roster(tmp_path, monkeypatch):
    cwd = str(tmp_path)
    client = _use(monkeypatch, _Client([{"name": "drv", "status": "idle", "cwd": cwd}]))

    assert responders.nudge("drv", "go on", cwd=cwd) == ["drv"]

    assert [p for p, _ in client.gets] == ["/api/sessions/drv"]
    assert not any(p == "/api/sessions" or p.startswith("/api/sessions?")
                   for p, _ in client.gets)
    assert [(p, b) for p, b, _ in client.posts] == [
        ("/api/sessions/drv/deliver", {"text": "go on", "defer": True})]
    # both calls carry the short nudge ceiling, not the generic one
    assert {t for _, t in client.gets} == {responders.NUDGE_TIMEOUT}
    assert {t for _, _, t in client.posts} == {responders.NUDGE_TIMEOUT}
    assert responders.NUDGE_TIMEOUT < responders.CALL_TIMEOUT


@pytest.mark.parametrize("status", [400, 404])
def test_a_session_the_daemon_does_not_hold_is_nobody(tmp_path, monkeypatch, caplog, status):
    client = _use(monkeypatch, _Client(get_error=daemon_client.DaemonClientError(
        "GET /api/sessions/gone: no session", status=status)))
    with caplog.at_level(logging.INFO, logger=responders.__name__):
        assert responders.nudge("gone", "go on", cwd=str(tmp_path)) == []
    assert client.posts == []
    assert "holds no session 'gone'" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize("error", [
    daemon_client.DaemonClientError("GET /api/sessions/drv: unauthorized", status=401),
    daemon_client.DaemonClientError("GET /api/sessions/drv: forbidden", status=403),
    daemon_client.DaemonClientError("cannot reach daemon: timed out"),
])
def test_other_read_failures_are_logged_apart_from_no_such_session(
        tmp_path, monkeypatch, caplog, error):
    """Same empty result, different record: an auth failure or a timeout is
    not 「the session is gone」."""
    client = _use(monkeypatch, _Client(get_error=error))
    with caplog.at_level(logging.INFO, logger=responders.__name__):
        assert responders.nudge("drv", "go on", cwd=str(tmp_path)) == []
    assert client.posts == []
    assert "holds no session" not in caplog.text
    assert [r for r in caplog.records if r.levelno == logging.WARNING]


def test_the_run_directory_is_matched_against_cwd_not_work_cwd(tmp_path, monkeypatch):
    """The recorded ``cwd`` decides, as it did in the roster scan. The single
    read also carries ``work_cwd`` (the checkout a session moved to); matching
    on it would change which runs reach a session that moved into a worktree.

    This is deliberately not ``checkout.inspect``'s rule, which places a
    session by ``work_cwd or cwd`` (``checkout._stands_in``): that one asks
    where a session stands now, the nudge asks whether this run is the
    session's own."""
    run_dir = tmp_path / "run"
    moved = tmp_path / "worktree"
    run_dir.mkdir()
    moved.mkdir()
    client = _use(monkeypatch, _Client([
        {"name": "home", "status": "idle", "cwd": str(run_dir), "work_cwd": str(moved)},
        {"name": "moved", "status": "idle", "cwd": str(moved), "work_cwd": str(run_dir)},
    ]))
    assert responders.nudge("home", "go", cwd=str(run_dir)) == ["home"]
    assert responders.nudge("moved", "go", cwd=str(run_dir)) == []
    assert [p for p, _, _ in client.posts] == ["/api/sessions/home/deliver"]


def test_a_killed_record_is_skipped_and_a_held_one_is_woken(tmp_path, monkeypatch):
    cwd = str(tmp_path)
    client = _use(monkeypatch, _Client([
        {"name": "held", "status": "exited", "held_at": "2026-11-21T00:00:00Z", "cwd": cwd},
        {"name": "killed", "status": "exited", "held_at": None, "cwd": cwd},
    ]))
    assert responders.nudge("held", "go", cwd=cwd) == ["held"]
    assert responders.nudge("killed", "go", cwd=cwd) == []
    assert len(client.posts) == 1


@pytest.mark.parametrize("client", [
    _Client(get_error=RuntimeError("unexpected")),
    _Client([{"name": "drv", "status": "idle", "cwd": "."}],
            post_error=daemon_client.DaemonClientError("POST: timed out")),
    _Client([{"name": "drv", "status": "idle", "cwd": "."}],
            post_error=ValueError("bad json")),
], ids=["read-raises", "deliver-times-out", "deliver-raises"])
def test_no_failure_of_the_nudge_reaches_the_caller(monkeypatch, client):
    _use(monkeypatch, client)
    assert responders.nudge("drv", "go", cwd=".") == []


def test_no_daemon_and_no_session_name_cost_nothing(monkeypatch):
    calls = []
    monkeypatch.setattr(responders.daemon_client, "connect",
                        lambda: calls.append(1) or None)
    assert responders.nudge("drv", "go", cwd=".") == []
    assert responders.nudge("", "go", cwd=".") == []
    assert calls == [1]


# --------------------------------------------------------------------------- #
# the daemon side: what a 400 from GET /api/sessions/{name} can mean
# --------------------------------------------------------------------------- #
# The nudge reads 400 as 「the daemon holds no such session」. That is only
# true while the handler's one 400-mapped failure is the name lookup
# (``manager.get`` -> ``ManagerError`` -> ``error_middleware``). A second
# 400 source added to ``h_session_get`` later would be swallowed by the nudge
# as a missing session; these two tests are there to make that change visible.

class _Session:
    sdef = None

    def info(self):
        return {"name": "drv", "status": "idle", "cwd": "/x"}


class _Manager:
    def get(self, name):
        if name != "drv":
            raise ManagerError(f"no session named {name!r}")
        return _Session()


def test_an_unknown_name_is_the_400_the_nudge_reads_as_no_session(monkeypatch):
    monkeypatch.setattr(work_checkout, "attach", lambda info, sdef: info)

    async def run():
        app = web.Application(middlewares=[api_mod.error_middleware])
        app["manager"] = _Manager()
        app.router.add_get("/api/sessions/{name}", api_mod.h_session_get)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            missing = await client.get("/api/sessions/gone")
            assert missing.status == 400
            assert "no session named 'gone'" in (await missing.json())["error"]
            found = await client.get("/api/sessions/drv")
            assert found.status == 200
            assert (await found.json())["name"] == "drv"
        finally:
            await client.close()

    asyncio.run(run())


def test_h_session_get_has_no_400_source_but_the_name_lookup():
    """Pin the handler's shape: the name lookup, the record, the work-checkout
    attach (which turns its own failure into ``work_cwd_error`` rather than
    raising), the waking lookup, and the response. A new call here needs a
    look at whether it can raise one of ``error_middleware``'s 400 classes --
    if it can, the nudge's 「400 = no such session」 reading
    (``responders._NO_SUCH_SESSION``) is no longer true.

    ``_waking_of`` raises no such class (claunch-fo7xk): it only reads
    request.app/session.sdef and calls ``_row_waking``, which calls the
    manager's ``waking_now`` (or older ``is_waking``) -- dict-membership
    lookups (``_waking``, ``_wake_message_tasks``, ``_wake_delivering.get``)
    with no ManagerError in that chain."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(api_mod.h_session_get)))
    called = sorted({
        ast.unparse(node.func)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
    })
    assert called == [
        "_session",
        "_waking_of",
        "asyncio.to_thread",
        "json_response",
        "session.info",
    ], called
    # the attach is the one call handed to the thread, by name
    assert "work_checkout.attach" in ast.unparse(tree)


def test_waking_of_guards_a_missing_manager_or_session_definition():
    """The manager check runs before _row_waking: _row_waking(None, ...) would
    raise AttributeError. A stub record with sdef None reads False too."""
    class _Named:
        class sdef:
            name = "drv"

    class _NoSdef:
        sdef = None

    class _Manager:
        def waking_now(self, name):
            return name == "drv"

    request = type("_Request", (), {"app": {"manager": _Manager()}})()
    assert api_mod._waking_of(request, _Named()) is True
    assert api_mod._waking_of(request, _NoSdef()) is False
    assert api_mod._waking_of(object(), _Named()) is False
