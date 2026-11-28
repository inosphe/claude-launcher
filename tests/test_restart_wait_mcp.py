"""The ``await_daemon_restart`` MCP tool (claunch-2ybw3.4).

The tool registers with the daemon, then watches ``/api/health`` for a
different ``boot_id``. Nothing here restarts anything: the daemon is a script
of health answers and the clock is the test's, so a 3600-second wait takes no
time. What the daemon does with the registration is in
tests/test_restart_wait.py.
"""

from __future__ import annotations

import pytest

from claude_launcher import daemon_client, mcp_rpc, mcp_server
from claude_launcher import restart_wait_mcp as tool


class _Clock:
    """Monotonic time that only the cancel event's ``wait`` moves."""

    def __init__(self):
        self.now = 100.0
        self.cancel_at = None

    def monotonic(self):
        return self.now

    # the cancel event, as the tool uses it
    def wait(self, seconds):
        self.now += seconds
        return self.cancel_at is not None and self.now >= self.cancel_at

    def is_set(self):
        return False


class _Daemon:
    """What registration and the health probe answer, by elapsed seconds."""

    def __init__(self, clock):
        self.clock = clock
        self.t0 = clock.now
        self.registered = []
        self.cleared = []
        self.register_answer = "default"
        #: (from elapsed second, health or None), in order.
        self.script = [(0, _health("boot-a"))]

    def health(self):
        elapsed = self.clock.now - self.t0
        current = None
        for start, answer in self.script:
            if elapsed >= start:
                current = answer
        return current

    def register(self, session, timeout):
        self.registered.append((session, timeout))
        if self.register_answer == "default":
            return {"session": session, "boot_id": "boot-a", "supported": True,
                    "timeout": 1800.0 if timeout is None else timeout}
        return self.register_answer


def _health(boot_id, phase="ready"):
    return {"status": "ok", "boot_id": boot_id, "started_at": "2026-11-19T00:00:00Z",
            "boot": {"phase": phase}}


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(tool.time, "monotonic", c.monotonic)
    monkeypatch.setattr(tool.mcp_rpc, "cancel_event", lambda: c)
    return c


@pytest.fixture
def daemon(monkeypatch, clock):
    d = _Daemon(clock)
    monkeypatch.setattr(tool, "_probe", d.health)
    monkeypatch.setattr(tool, "_register", d.register)
    monkeypatch.setattr(tool, "_clear", d.cleared.append)
    monkeypatch.setenv("CLAUNCH_SESSION", "s9")
    return d


@pytest.fixture
def progress(monkeypatch, clock):
    sent = []

    def record(done, total=None, message=""):
        sent.append((clock.now - 100.0, done, total, message))
        return True

    monkeypatch.setattr(tool.mcp_rpc, "progress", record)
    return sent


# -- the tool as offered -------------------------------------------------------------------

def test_the_tool_is_offered_by_the_merged_server():
    assert [t["name"] for t in tool.TOOLS] == ["await_daemon_restart"]
    assert tool.SERVER in mcp_server.SERVERS
    schema = tool.TOOLS[0]["inputSchema"]
    assert "required" not in schema
    assert schema["properties"]["timeout"]["minimum"] == 30


def test_the_description_says_it_does_not_restart_anything():
    text = tool.TOOLS[0]["description"]
    assert "only waits" in text and "starts neither" in text


def test_daemon_mode_alone_is_not_a_call_the_restart_would_end(monkeypatch, daemon, progress):
    """The HTTP early return needs the call scope, not just daemon mode.

    ``request_context.mode()`` is process-wide, and a test that boots
    ``daemon.__main__.main`` in-process leaves it ``daemon`` for everything
    that follows on the same worker. Only a call the MCP endpoint serves is
    inside ``request_context.call_scope``, and only that call ends with the
    daemon; a direct call in a daemon-mode process still registers and waits
    (claunch-trh9f.16.2 -- this is the sweep's eleven failures).
    """
    from claude_launcher import request_context

    monkeypatch.setattr(request_context, "_mode", request_context.DAEMON)
    daemon.script += [(40, None), (55, _health("boot-b"))]
    got = tool.call_tool("await_daemon_restart", {})
    assert daemon.registered == [("s9", None)]
    assert got["restarted"] is True and got["boot_id"] == "boot-b"


# -- it returns when a different daemon answers --------------------------------------------

def test_a_restart_is_returned_as_the_result(daemon, progress):
    daemon.script += [(40, None), (55, _health("boot-b"))]
    got = tool.call_tool("await_daemon_restart", {})
    assert daemon.registered == [("s9", None)]
    assert got["restarted"] is True
    assert got["boot_id_before"] == "boot-a" and got["boot_id"] == "boot-b"
    assert got["started_at"] == "2026-11-19T00:00:00Z"
    assert got["timeout_seconds"] == 1800.0
    assert 55 <= got["waited_seconds"] < 55 + tool.POLL
    # the wait ended with a restart: the next daemon consumed the marker
    assert daemon.cleared == []
    assert "note" not in got


def test_it_waits_for_the_new_daemon_to_finish_restoring(daemon, progress):
    daemon.script += [(20, _health("boot-b", "restoring")), (200, _health("boot-b"))]
    got = tool.call_tool("await_daemon_restart", {})
    assert got["restarted"] is True and got["boot"] == {"phase": "ready"}
    assert got["waited_seconds"] >= 200
    assert any("restoring" in message for _, _, _, message in progress)


def test_a_daemon_still_restoring_at_the_timeout_is_still_a_restart(daemon, progress):
    daemon.script += [(20, _health("boot-b", "restoring"))]
    got = tool.call_tool("await_daemon_restart", {"timeout": 60})
    assert got["restarted"] is True and got["boot"] == {"phase": "restoring"}
    assert daemon.cleared == []


def test_a_daemon_that_is_going_down_is_not_the_new_one(daemon, progress):
    # _probe reads a 503 "stopping" answer as None; the same boot_id answering
    # again afterwards is no restart either.
    daemon.script += [(10, None), (20, _health("boot-a"))]
    got = tool.call_tool("await_daemon_restart", {"timeout": 60})
    assert got["restarted"] is False


# -- it says "not restarted" at the timeout ------------------------------------------------

def test_no_restart_by_the_timeout_is_returned_as_not_restarted(daemon, progress):
    got = tool.call_tool("await_daemon_restart", {"timeout": 90})
    assert daemon.registered == [("s9", 90.0)]
    assert got == {
        "restarted": False, "reason": "timeout", "boot_id": "boot-a",
        "daemon": "serving", "waited_seconds": 90.0, "timeout_seconds": 90.0,
    }
    # ...and the daemon is told, so its marker excuses nobody later.
    assert daemon.cleared == ["s9"]


def test_the_default_timeout_is_what_the_daemon_answered(daemon, progress):
    got = tool.call_tool("await_daemon_restart", {})
    assert got["restarted"] is False and got["reason"] == "timeout"
    assert got["timeout_seconds"] == 1800.0 and got["waited_seconds"] == 1800.0


def test_a_daemon_that_went_down_and_stayed_down_is_reported_so(daemon, progress):
    daemon.script += [(10, None)]
    got = tool.call_tool("await_daemon_restart", {"timeout": 60})
    assert got["restarted"] is False and got["daemon"] == "not answering"


def test_a_cancelled_call_stops_and_clears(daemon, progress, clock):
    clock.cancel_at = clock.now + 12
    got = tool.call_tool("await_daemon_restart", {"timeout": 600})
    assert got["restarted"] is False
    assert got["reason"] == "cancelled" and got["cancelled"] is True
    assert got["waited_seconds"] < 20
    assert daemon.cleared == ["s9"]


# -- progress keeps a long wait inside the host's idle limit -------------------------------

HOST_IDLE_LIMIT = 1800.0  # Claude Code, CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT for stdio


def test_a_wait_longer_than_the_hosts_idle_limit_keeps_sending_progress(daemon, progress):
    daemon.script += [(3000, None), (3020, _health("boot-b"))]
    got = tool.call_tool("await_daemon_restart", {"timeout": 3600})
    assert got["restarted"] is True and got["waited_seconds"] >= 3020

    times = [at for at, *_ in progress]
    assert times, "no progress was sent at all"
    gaps = [b - a for a, b in zip([0.0, *times], [*times, got["waited_seconds"]])]
    assert max(gaps) <= tool.PROGRESS_EVERY + tool.POLL
    assert max(gaps) < HOST_IDLE_LIMIT / 10
    assert any(at > HOST_IDLE_LIMIT for at in times), "nothing was sent past 1800 s"
    # each one says how far along the wait is
    at, done, total, message = progress[0]
    assert total == 3600.0 and done == round(at) and "waiting" in message


def test_the_progress_interval_is_far_inside_the_idle_limit():
    assert tool.PROGRESS_EVERY * 10 <= HOST_IDLE_LIMIT
    assert tool.POLL < tool.PROGRESS_EVERY


# -- a session a restart would end is told at once -----------------------------------------

def test_an_unsupported_session_is_answered_without_waiting(daemon, progress, clock):
    daemon.register_answer = {
        "session": "s9", "boot_id": "boot-a", "timeout": 1800.0,
        "supported": False, "reason": "daemon.pty_host is off",
    }
    before = clock.now
    got = tool.call_tool("await_daemon_restart", {})
    assert got == {
        "restarted": False, "supported": False, "reason": "daemon.pty_host is off",
        "boot_id": "boot-a", "waited_seconds": 0.0,
    }
    assert clock.now == before and progress == []
    assert daemon.cleared == []  # nothing was registered


# -- no daemon when the call begins --------------------------------------------------------

def test_with_no_daemon_at_the_start_it_waits_for_one(daemon, progress, home):
    daemon.register_answer = None
    daemon.script = [(0, None), (30, _health("boot-b"))]
    got = tool.call_tool("await_daemon_restart", {"timeout": 120})
    assert got["restarted"] is True and got["boot_id_before"] is None
    assert "no daemon was answering" in got["note"]


def test_with_no_daemon_ever_it_times_out_and_has_nothing_to_clear(daemon, progress, home):
    daemon.register_answer = None
    daemon.script = [(0, None)]
    got = tool.call_tool("await_daemon_restart", {"timeout": 60})
    assert got["restarted"] is False and got["daemon"] == "not answering"
    assert daemon.cleared == []


# -- refusals ------------------------------------------------------------------------------

@pytest.mark.parametrize("value", [29, 86401, "60", True, float("nan")])
def test_a_timeout_outside_the_bounds_is_refused_before_anything_is_asked(daemon, value):
    with pytest.raises(tool.RestartWaitMcpError, match="timeout"):
        tool.call_tool("await_daemon_restart", {"timeout": value})
    assert daemon.registered == []


def test_it_refuses_without_a_session(daemon, monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    with pytest.raises(tool.RestartWaitMcpError, match="CLAUNCH_SESSION"):
        tool.call_tool("await_daemon_restart", {})


# -- the two doors to the daemon -----------------------------------------------------------

class _Client:
    def __init__(self, error=None):
        self.error = error
        self.calls = []

    def post(self, path, body=None, **kwargs):
        self.calls.append(("POST", path, body))
        if self.error:
            raise self.error
        return {"supported": True, "boot_id": "boot-a", "timeout": 1800.0}

    def delete(self, path, **kwargs):
        self.calls.append(("DELETE", path, None))
        if self.error:
            raise self.error
        return {"cleared": True}


def test_register_posts_to_the_sessions_own_route(monkeypatch):
    client = _Client()
    monkeypatch.setattr(tool.daemon_client, "connect", lambda: client)
    assert tool._register("s9", None)["boot_id"] == "boot-a"
    tool._register("s9", 90.0)
    tool._clear("s9")
    assert client.calls == [
        ("POST", "/api/sessions/s9/restart-wait", {}),
        ("POST", "/api/sessions/s9/restart-wait", {"timeout": 90.0}),
        ("DELETE", "/api/sessions/s9/restart-wait", None),
    ]


def test_register_reads_no_daemon_as_none(monkeypatch):
    monkeypatch.setattr(tool.daemon_client, "connect", lambda: None)
    assert tool._register("s9", None) is None
    tool._clear("s9")  # and clearing is then nothing to do


def test_a_daemon_that_stops_answering_mid_register_is_no_daemon(monkeypatch):
    lost = daemon_client.DaemonClientError("connection refused")
    assert getattr(lost, "status", None) is None
    monkeypatch.setattr(tool.daemon_client, "connect", lambda: _Client(lost))
    assert tool._register("s9", None) is None
    tool._clear("s9")  # best effort: does not raise


def test_a_refusal_from_the_daemon_is_the_tools_error(monkeypatch):
    refused = daemon_client.DaemonClientError("unknown session", status=400)
    monkeypatch.setattr(tool.daemon_client, "connect", lambda: _Client(refused))
    with pytest.raises(daemon_client.DaemonClientError):
        tool._register("zz", None)
    assert daemon_client.DaemonClientError in tool.SERVER.errors


def test_the_probe_reads_no_announcement_as_no_daemon(home):
    assert tool._probe() is None


def test_progress_outside_a_served_call_sends_nothing():
    assert mcp_rpc.progress(1, 2, "x") is False
