"""claunch-5qb5u: a run waiting on a driver nothing can reach leaves a trace.

The s7458 stall (7h25m at a choose, the run showing ``running``) had two
invisible facts. ``_deliver`` swallowed a delivery error into the log and
returned nothing, so the wait's one re-nudge could miss its driver with no
record anywhere. And a typed notice arriving proves the terminal took the
text, not that the driver can answer: the harness's MCP connection was broken
while the notices landed.

This file pins the three records that close those holes:

* every failed delivery is a ``delivery_failed`` journal event with a ``why``
  (``no_session`` / ``exited`` / ``held`` / ``queue``) -- a value, not prose;
* a run waited on by a driver with no ``/mcp`` call past ``MCP_LIVENESS_AFTER``
  gets one person card and one ``driver_mcp_stale`` record, never a second
  card for the same wait;
* the re-nudge text carries the direct-endpoint fallback line.
"""

from __future__ import annotations

import textwrap
import time
from types import SimpleNamespace

import pytest

from claude_launcher.cflow2 import executors, frontend, runtime
from claude_launcher.daemon import cflow2_clock

#: Wall-clock now: the store drops records older than its TTL against the
#: real clock when it is read, so a fixed epoch-1970 stamp would read as stale.
T0 = float(int(time.time()))

CHOOSE_RUN = """
    nodes:
      a: {prompt: A}
      b: {prompt: B}
    body:
      choose:
        prompt: pick
        options:
          go: {then: a}
          stay: {then: b}
"""


class Driver:
    def __init__(self, name, cwd, status="idle"):
        self.sdef = SimpleNamespace(name=name, cwd=cwd)
        self.exited = False
        self.held_at = None
        self.delivered = []
        self.notified = []
        self._status = status

    def queue_delivery(self, text):
        self.delivered.append(text)
        return True

    def notify(self, text, ttl=None, level=None):
        self.notified.append(text)
        return 1

    def status(self, threshold=None):
        return self._status


class Manager:
    def __init__(self, *sessions):
        self.sessions = {s.sdef.name: s for s in sessions}

    def list(self):
        return list(self.sessions.values())

    def get(self, name):
        if name not in self.sessions:
            raise KeyError(name)
        return self.sessions[name]


@pytest.fixture(autouse=True)
def _no_dispatcher(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    executors.register(None)
    yield
    executors.register(None)


def _start(cwd, src, scope="own", now=T0):
    chart = frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(src))
    return runtime.start(chart, cwd=str(cwd), scope=scope, caps={}, now=now)


def _clock(cwd, manager=None, **kw):
    kw.setdefault("probe_runner", None)
    kw.setdefault("threaded", False)
    kw.setdefault("renudge_interval", 600.0)
    return cflow2_clock.Cflow2Clock(manager or Manager(Driver("own", str(cwd))),
                                    poll=5, **kw)


def _journal(cwd, scope="own"):
    return runtime.RunStore(str(cwd), scope).journal()


def test_each_way_a_notice_fails_is_journalled_with_its_why(tmp_path):
    """The four ways ``_deliver`` does not type a notice, each with a field a
    reader can count on -- the distinction the issue asks for instead of one
    swallowed exception. The record is written by the scan thread, so the
    test drains the queue the way a pass does."""
    _start(tmp_path, CHOOSE_RUN)
    mgr = Manager()
    clock = _clock(tmp_path, mgr)

    refused = Driver("own", str(tmp_path))

    def refuse(text):
        raise RuntimeError("composer is gone")

    refused.queue_delivery = refuse
    mgr.sessions["own"] = refused
    assert clock._deliver(str(tmp_path), "own", "hello") is False

    exited = Driver("own", str(tmp_path))
    exited.exited = True
    mgr.sessions["own"] = exited
    assert clock._deliver(str(tmp_path), "own", "hello") is False

    held = Driver("own", str(tmp_path))
    held.exited, held.held_at = True, 1.0
    # The fake manager has no wake_soon: the wake is refused.
    mgr.sessions["own"] = held
    assert clock._deliver(str(tmp_path), "own", "hello") is False

    # The manager does not hold the slot's session at all.
    del mgr.sessions["own"]
    assert clock._deliver(str(tmp_path), "own", "hello") is False

    clock._drain_delivery_failures()
    events = [e for e in _journal(tmp_path) if e.get("event") == "delivery_failed"]
    assert [e["why"] for e in events] == ["queue", "exited", "held", "no_session"]
    assert "composer is gone" in events[0]["detail"]


def test_a_delivered_notice_journals_nothing(tmp_path):
    _start(tmp_path, CHOOSE_RUN)
    drv = Driver("own", str(tmp_path))
    clock = _clock(tmp_path, Manager(drv))
    assert clock._deliver(str(tmp_path), "own", "hi") is True
    assert drv.delivered == ["hi"]
    clock._drain_delivery_failures()
    assert not [e for e in _journal(tmp_path) if e.get("event") == "delivery_failed"]


def test_the_person_is_told_once_when_the_driver_has_no_mcp_call(tmp_path, monkeypatch):
    monkeypatch.setattr(cflow2_clock, "MCP_LIVENESS_AFTER", 60.0)
    _start(tmp_path, CHOOSE_RUN)
    drv = Driver("own", str(tmp_path))
    clock = _clock(tmp_path, Manager(drv), mcp_idle=lambda name: 3600.0)

    assert clock.scan(now=T0) == []
    assert drv.notified == []          # the wait has not stood the threshold yet
    clock.scan(now=T0 + 61)
    assert len(drv.notified) == 1
    assert "CLAUNCH_MCP_TOKEN" in drv.notified[0]
    events = [e for e in _journal(tmp_path) if e.get("event") == "driver_mcp_stale"]
    assert len(events) == 1
    assert events[0]["idle_seconds"] == 3600.0 and events[0]["threshold"] == 60.0
    # The same wait never gets a second card, however long it stands.
    clock.scan(now=T0 + 5000)
    assert len(drv.notified) == 1
    assert len([e for e in _journal(tmp_path) if e.get("event") == "driver_mcp_stale"]) == 1


def test_a_driver_with_a_recent_mcp_call_is_not_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(cflow2_clock, "MCP_LIVENESS_AFTER", 60.0)
    _start(tmp_path, CHOOSE_RUN)
    drv = Driver("own", str(tmp_path))
    clock = _clock(tmp_path, Manager(drv), mcp_idle=lambda name: 5.0)
    clock.scan(now=T0)
    clock.scan(now=T0 + 61)
    assert drv.notified == []
    assert not [e for e in _journal(tmp_path) if e.get("event") == "driver_mcp_stale"]


def test_a_driver_stopped_by_a_session_fault_is_not_reported(tmp_path, monkeypatch):
    """A fault (usage limit, rejected login) is a known reason the driver
    cannot answer; the fault label already says so, and a card blaming the
    MCP connection would point the person at the wrong thing."""
    monkeypatch.setattr(cflow2_clock, "MCP_LIVENESS_AFTER", 60.0)
    _start(tmp_path, CHOOSE_RUN)
    drv = Driver("own", str(tmp_path))
    drv.fault = lambda: {"active": True}
    clock = _clock(tmp_path, Manager(drv), mcp_idle=lambda name: 3600.0)
    clock.scan(now=T0)
    clock.scan(now=T0 + 61)
    assert drv.notified == []
    assert not [e for e in _journal(tmp_path) if e.get("event") == "driver_mcp_stale"]


def test_no_mcp_session_at_all_counts_as_stale_after_the_wait_stands(
        tmp_path, monkeypatch):
    """A restarted daemon holds no MCP session for a harness that never comes
    back. The absence is the signal -- but only once the wait itself has
    stood the threshold, so a freshly spawned session is not reported."""
    monkeypatch.setattr(cflow2_clock, "MCP_LIVENESS_AFTER", 60.0)
    _start(tmp_path, CHOOSE_RUN)
    drv = Driver("own", str(tmp_path))
    clock = _clock(tmp_path, Manager(drv), mcp_idle=lambda name: None)
    clock.scan(now=T0)
    clock.scan(now=T0 + 61)
    assert len(drv.notified) == 1
    events = [e for e in _journal(tmp_path) if e.get("event") == "driver_mcp_stale"]
    assert len(events) == 1
    assert events[0]["mcp_session"] is False and "idle_seconds" not in events[0]


def test_without_an_endpoint_the_liveness_signal_is_off(tmp_path):
    """A clock built without ``mcp_idle`` (tests, a daemon without the
    endpoint) checks nothing and notifies nobody."""
    _start(tmp_path, CHOOSE_RUN)
    drv = Driver("own", str(tmp_path))
    clock = _clock(tmp_path, Manager(drv))
    clock.scan(now=T0)
    clock.scan(now=T0 + 5000)
    assert drv.notified == []


def test_the_renudge_carries_the_direct_endpoint_fallback():
    payload = {"workflow": "w", "run": "r",
               "tasks": [{"label": "t", "instance": "t@1"}]}
    nudge = cflow2_clock.moved_block("own", payload, why=cflow2_clock.WHY_NUDGE)
    assert "CLAUNCH_MCP_TOKEN" in nudge and "$CLAUNCH_MCP_URL" in nudge
    # Other notices keep their length: only the re-nudge carries it.
    moved = cflow2_clock.moved_block("own", payload)
    assert "CLAUNCH_MCP_TOKEN" not in moved
