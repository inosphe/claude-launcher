"""``mcp_rpc.Server.serve`` answers a call while another is still running, and
a cancelled call stops (claunch-368ef). A call may also send
``notifications/progress`` while it runs (claunch-2ybw3.4)."""

from __future__ import annotations

import json
import os
import queue
import threading
import time
import types

from claude_launcher import mcp_rpc


class _Boom(Exception):
    pass


def _slow(name: str, args: dict) -> dict:
    if name == "slow":
        cancelled = mcp_rpc.cancel_event().wait(30)
        return {"cancelled": cancelled}
    if name == "tick":
        sent = [mcp_rpc.progress(1, 3, "one"), mcp_rpc.progress(2)]
        mcp_rpc.cancel_event().wait(float(args.get("hold", 0)))
        return {"sent": sent, "late": mcp_rpc.progress(3, 3)}
    return {"tool": name}


SERVER = mcp_rpc.Server(
    name="test",
    tools=({"name": "slow"}, {"name": "fast"}, {"name": "tick"}),
    dispatch=_slow,
    errors=(_Boom,),
)


class _Wire:
    """``serve`` on a thread, speaking to it over two pipes."""

    def __init__(self, monkeypatch):
        in_r, self._in_w = os.pipe()
        self._out_r, out_w = os.pipe()
        monkeypatch.setattr(
            mcp_rpc.sys, "stdin", types.SimpleNamespace(buffer=os.fdopen(in_r, "rb")))
        monkeypatch.setattr(
            mcp_rpc.sys, "stdout", types.SimpleNamespace(buffer=os.fdopen(out_w, "wb")))
        self._writer = os.fdopen(self._in_w, "wb")
        self._lines: queue.Queue = queue.Queue()
        reader = os.fdopen(self._out_r, "rb")
        threading.Thread(
            target=lambda: [self._lines.put(line) for line in iter(reader.readline, b"")],
            daemon=True,
        ).start()
        self.thread = threading.Thread(target=SERVER.serve, daemon=True)
        self.thread.start()

    def send(self, msg: dict) -> None:
        self._writer.write(json.dumps(msg).encode() + b"\n")
        self._writer.flush()

    def call(self, msg_id, tool: str) -> None:
        self.send({"jsonrpc": "2.0", "id": msg_id, "method": "tools/call",
                   "params": {"name": tool, "arguments": {}}})

    def cancel(self, msg_id) -> None:
        self.send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                   "params": {"requestId": msg_id}})

    def read(self) -> dict:
        # A loop that answers one line at a time never answers here; fail
        # instead of hanging the run.
        return json.loads(self._lines.get(timeout=10))

    def close(self) -> None:
        self._writer.close()
        self.thread.join(10)


def test_a_call_is_answered_while_an_earlier_one_still_runs(monkeypatch):
    wire = _Wire(monkeypatch)
    started = time.monotonic()
    wire.call(1, "slow")
    wire.call(2, "fast")

    response = wire.read()

    assert response["id"] == 2
    assert time.monotonic() - started < 5
    wire.cancel(1)
    wire.close()
    assert not wire.thread.is_alive()


def test_a_cancelled_call_stops_and_sends_no_answer(monkeypatch):
    wire = _Wire(monkeypatch)
    started = time.monotonic()
    wire.call(1, "slow")
    wire.cancel(1)
    wire.call(2, "fast")

    # The next line on the wire is call 2's answer: call 1 sent none.
    assert wire.read()["id"] == 2
    wire.close()
    assert not wire.thread.is_alive()
    assert time.monotonic() - started < 5


def test_closing_stdin_ends_the_calls_in_flight(monkeypatch):
    wire = _Wire(monkeypatch)
    started = time.monotonic()
    wire.call(1, "slow")
    wire.close()

    assert not wire.thread.is_alive()
    assert time.monotonic() - started < 5


def test_requests_other_than_tools_call_are_answered_in_order(monkeypatch):
    wire = _Wire(monkeypatch)
    wire.call(1, "slow")
    wire.send({"jsonrpc": "2.0", "id": 2, "method": "ping"})
    wire.send({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})

    assert [wire.read()["id"], wire.read()["id"]] == [2, 3]
    wire.cancel(1)
    wire.close()


# -- progress (claunch-2ybw3.4) --------------------------------------------------------------

def _tick(wire, msg_id, *, meta=None, hold=0):
    params = {"name": "tick", "arguments": {"hold": hold}}
    if meta is not None:
        params["_meta"] = meta
    wire.send({"jsonrpc": "2.0", "id": msg_id, "method": "tools/call", "params": params})


def _result(response) -> dict:
    return json.loads(response["result"]["content"][0]["text"])


def test_a_call_sends_progress_under_the_token_the_host_gave(monkeypatch):
    wire = _Wire(monkeypatch)
    _tick(wire, 1, meta={"progressToken": "tok-7"})

    first, second, third, response = wire.read(), wire.read(), wire.read(), wire.read()

    assert first == {
        "jsonrpc": "2.0", "method": "notifications/progress",
        "params": {"progressToken": "tok-7", "progress": 1, "total": 3, "message": "one"},
    }
    # no total and no message: neither key is sent
    assert second["params"] == {"progressToken": "tok-7", "progress": 2}
    assert third["params"] == {"progressToken": "tok-7", "progress": 3, "total": 3}
    assert "id" not in first, "a notification carries no id"
    assert response["id"] == 1
    assert _result(response) == {"sent": [True, True], "late": True}
    wire.close()


def test_an_integer_token_is_echoed_as_an_integer(monkeypatch):
    wire = _Wire(monkeypatch)
    _tick(wire, 1, meta={"progressToken": 42})
    assert wire.read()["params"]["progressToken"] == 42
    wire.close()


def test_a_call_without_a_token_sends_no_progress(monkeypatch):
    wire = _Wire(monkeypatch)
    _tick(wire, 1)
    _tick(wire, 2, meta={})
    _tick(wire, 3, meta={"progressToken": True})

    # The only lines on the wire are the three answers.
    answers = sorted((wire.read() for _ in range(3)), key=lambda r: r["id"])
    assert [r["id"] for r in answers] == [1, 2, 3]
    for response in answers:
        assert _result(response) == {"sent": [False, False], "late": False}
    wire.close()


def test_progress_belongs_to_the_call_that_sent_it(monkeypatch):
    wire = _Wire(monkeypatch)
    _tick(wire, 1, meta={"progressToken": "a"})
    assert [wire.read()["params"]["progressToken"] for _ in range(3)] == ["a"] * 3
    assert wire.read()["id"] == 1
    # The next call on the wire has no token: the first one's does not leak
    # into it, whichever worker thread runs it.
    _tick(wire, 2)
    response = wire.read()
    assert response["id"] == 2 and _result(response)["sent"] == [False, False]
    wire.close()


def test_a_cancelled_call_sends_no_further_progress(monkeypatch):
    wire = _Wire(monkeypatch)
    _tick(wire, 1, meta={"progressToken": "a"}, hold=30)
    assert [wire.read()["params"]["progress"] for _ in range(2)] == [1, 2]
    wire.cancel(1)
    wire.call(2, "fast")

    # Call 1 was cancelled while it held: neither its last progress nor an
    # answer follows.
    assert wire.read()["id"] == 2
    wire.close()
    assert not wire.thread.is_alive()


def test_progress_outside_serve_sends_nothing():
    assert mcp_rpc.progress(1, 2, "x") is False
    # ...and a direct handle() is such a call: it has no wire to write to.
    response = SERVER.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "tick", "arguments": {}, "_meta": {"progressToken": "t"}},
    })
    assert _result(response) == {"sent": [False, False], "late": False}
