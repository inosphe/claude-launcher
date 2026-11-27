"""The daemon's cflow v2 clock: waits, monitors, budgets, dispatch and the
session executor (docs/cflow-v2.md 4, 6.4, 7, 8). In-process: a fake
session manager, stub spawn and a fake harness script."""

from __future__ import annotations

import json
import os
import sys
import textwrap
import time
from types import SimpleNamespace

import pytest

import _wallclock

from claude_launcher.cflow2 import executors, frontend, mcp, runtime
from claude_launcher.cflow2.store import RunStore, StoreError
from claude_launcher.daemon import cflow2_clock, cflow2_exec


T0 = 1_000_000.0


class FakeSession:
    def __init__(self, name, cwd):
        self.sdef = SimpleNamespace(name=name, cwd=cwd)
        self.exited = False
        self.delivered = []

    def queue_delivery(self, text):
        self.delivered.append(text)
        return True


class FakeManager:
    def __init__(self, *sessions):
        self.sessions = {s.sdef.name: s for s in sessions}

    def list(self):
        return list(self.sessions.values())

    def get(self, name):
        if name not in self.sessions:
            raise KeyError(name)
        return self.sessions[name]


@pytest.fixture(autouse=True)
def _no_dispatcher():
    executors.register(None)
    yield
    executors.register(None)


def _start(cwd, src, caps=None, scope="own", now=T0, driver=None):
    chart = frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(src))
    return runtime.start(chart, cwd=str(cwd), scope=scope, caps=caps or {}, now=now,
                         driver=driver)


def _events(cwd, name, scope="own"):
    return [e for e in runtime.journal(cwd=str(cwd), scope=scope) if e["event"] == name]


def _clock(manager, **kw):
    kw.setdefault("probe_runner", None)
    kw.setdefault("threaded", False)
    return cflow2_clock.Cflow2Clock(manager, poll=5, **kw)


# -- waits ---------------------------------------------------------------------


def test_wait_probe_runs_without_the_run_lock(tmp_path):
    _start(tmp_path, """
        nodes:
          a: {prompt: A}
        body:
          seq:
            - wait: {probe: "check", poll: 10}
            - a
    """)
    held = []

    def probe(cmd, cwd):
        # Would time out if the clock held the slot's lock around the probe.
        try:
            with RunStore(str(tmp_path), "own").lock(timeout=0.2):
                held.append(False)
        except StoreError:
            held.append(True)
        return (0, "ok")

    mgr = FakeManager(FakeSession("own", str(tmp_path)))
    clock = _clock(mgr, probe_runner=probe)
    clock.scan(now=T0 + 1)
    assert held == [False]
    st = runtime.status(cwd=str(tmp_path), scope="own", tick=False)
    assert [t["label"] for t in st["tasks"]] == ["a"]


def test_heartbeat_names_scanned_dirs_and_makes_dispatch_available(tmp_path):
    mgr = FakeManager(FakeSession("own", str(tmp_path)))
    clock = _clock(mgr)
    assert not executors.available(str(tmp_path))
    clock.scan()
    assert executors.available(str(tmp_path))
    assert not executors.available(str(tmp_path / "elsewhere"))
    assert not executors.available(str(tmp_path), now=time.time() + 3600)
    # a run started from "another process" now queues instead of falling back
    st = _start(tmp_path, """
        nodes:
          t: {prompt: T, executor: [session, inline]}
        body: t
    """, caps={"session.spawn": True})
    assert st["delegations"][0]["status"] == "queued"
    assert not [e for e in _events(tmp_path, "fallback") if "dispatcher" in e["cause"]]


# -- monitors --------------------------------------------------------------------

MON = """
    nodes:
      a: {prompt: A}
      b: {prompt: B}
    data: {tip: abc}
    body: [a, b]
    spec:
      monitors:
        tip-unmoved:
          always: "$probe.tip == $data.tip"
          probe: {tip: "git rev-parse HEAD"}
          every: 60
          on_violation: %s
"""


def test_monitor_always_halts_and_notifies(tmp_path):
    _start(tmp_path, MON % "halt")
    value = {"v": "abc"}
    mgr = FakeManager(FakeSession("own", str(tmp_path)))
    clock = _clock(mgr, probe_runner=lambda cmd, cwd: (0, value["v"] + "\n"))
    assert clock.scan(now=T0 + 1) == []
    value["v"] = "zzz"
    assert clock.scan(now=T0 + 30) == []  # every: 60 not elapsed
    notices = clock.scan(now=T0 + 62)
    assert len(notices) == 1 and "tip-unmoved" in notices[0][2]
    st = runtime.status(cwd=str(tmp_path), scope="own", tick=False)
    assert st["status"] == "waiting_approval" and st["reason"] == "monitor_violation"
    ev = _events(tmp_path, "monitor_violation")
    assert len(ev) == 1 and ev[0]["action"] == "halt"
    # still violated: not reported again
    assert clock.scan(now=T0 + 130) == []
    st = runtime.release_halt(cwd=str(tmp_path), scope="own")
    assert st["status"] == "running"


def test_monitor_always_record_does_not_stop(tmp_path):
    _start(tmp_path, MON % "record")
    clock = _clock(FakeManager(FakeSession("own", str(tmp_path))),
                   probe_runner=lambda cmd, cwd: (1, "fatal"))
    assert clock.scan(now=T0 + 1) == []
    assert _events(tmp_path, "monitor_violation")[0]["action"] == "record"
    assert runtime.status(cwd=str(tmp_path), scope="own", tick=False)["status"] == "running"


WITHIN = """
    nodes:
      a: {prompt: A}
      b: {prompt: B}
    body: [a, b]
    spec:
      monitors:
        b-follows:
          when: {left: a}
          within: 60
          expect: {left: b}
          on_violation: notify
"""


def test_monitor_within_violated_once(tmp_path):
    _start(tmp_path, WITHIN)
    runtime.report("a", cwd=str(tmp_path), scope="own", now=T0)
    kw = {"cwd": str(tmp_path), "scope": "own"}
    assert runtime.monitors_tick(T0, None, journal_now=time.time() + 10, **kw) == []
    found = runtime.monitors_tick(T0, None, journal_now=time.time() + 120, **kw)
    assert [v["monitor"] for v in found] == ["b-follows"] and found[0]["action"] == "notify"
    assert runtime.monitors_tick(T0, None, journal_now=time.time() + 240, **kw) == []


def test_monitor_within_satisfied(tmp_path):
    _start(tmp_path, WITHIN)
    kw = {"cwd": str(tmp_path), "scope": "own"}
    runtime.report("a", now=T0, **kw)
    runtime.report("b", now=T0, **kw)
    assert runtime.monitors_tick(T0, None, journal_now=time.time() + 999, **kw) == []


# -- budgets -----------------------------------------------------------------------


def test_subagent_budget_timeout_notifies_driver(tmp_path):
    # The recipient is the run's driver, not the slot's name: when the two
    # differ (a child session driving a run whose scope names the parent's
    # slot) the notice would otherwise be dropped by _deliver (claunch-uvjrw).
    _start(tmp_path, """
        nodes:
          t: {prompt: T, returns: {ok: {}, timeout: {}}, executor: [subagent], budget: {seconds: 5}}
          after: {prompt: after}
        body:
          try: t
          catch: {timeout: after}
    """, caps={"subagent.spawn": True, "mcp.claunch": True}, driver="driver-x")
    sess = FakeSession("own", str(tmp_path))
    clock = _clock(FakeManager(sess))
    assert clock.scan(now=T0 + 3) == []
    notices = clock.scan(now=T0 + 6)
    assert len(notices) == 1 and "budget" in notices[0][2]
    assert notices[0][1] == "driver-x"
    st = runtime.status(cwd=str(tmp_path), scope="own", tick=False)
    assert st["delegations"][0]["status"] == "timeout"
    assert [t["label"] for t in st["tasks"]] == ["after"]


# -- session executor ------------------------------------------------------------------

SESSION = """
    nodes:
      t: {prompt: "review ${params.x}", returns: {ok: {verdict: str}}, executor: [session, subagent]}
      after: {prompt: after}
    params: {x: {default: thing}}
    body: [t, after]
"""
SESSION_CAPS = {"session.spawn": True, "subagent.spawn": True, "mcp.claunch": True}


def test_session_executor_spawns_child_and_child_submits(tmp_path, monkeypatch):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    parent = FakeSession("own", str(run_dir))
    mgr = FakeManager(parent)
    calls = []

    def spawn(parent_name, body):
        calls.append((parent_name, body))
        mgr.sessions["kid"] = FakeSession("kid", str(tmp_path / "kid"))
        return "kid"

    clock = _clock(mgr, spawn=spawn)
    clock.scan()
    st = _start(run_dir, SESSION, caps=SESSION_CAPS)
    did = st["delegations"][0]["id"]
    assert st["delegations"][0]["executor"] == "session"
    clock.scan()
    assert calls and calls[0][0] == "own"
    body = calls[0][1]
    assert body["workflow"] == "-" and body["beads"] is False
    assert "review thing" in body["task"] and 'scope="own@main"' in body["task"]
    assert str(run_dir.resolve()) in body["task"]
    rec = RunStore(str(run_dir), "own").load_state()["delegations"][did]
    assert rec["status"] == "running" and rec["child"] == "kid"

    # the child, in its own directory under its own name, submits by scope+cwd
    kid_dir = tmp_path / "kid"
    kid_dir.mkdir()
    monkeypatch.chdir(kid_dir)
    monkeypatch.setenv("CLAUNCH_SESSION", "kid")
    mcp.call_tool("flow_delegate", {"delegation": did, "scope": "own",
                                    "cwd": str(run_dir), "outcome": "ok",
                                    "value": {"verdict": "fine"}})
    st = runtime.status(cwd=str(run_dir), scope="own", tick=False)
    assert [t["label"] for t in st["tasks"]] == ["after"]


def _kid_submits(tmp_path, monkeypatch, run_dir, did):
    kid_dir = tmp_path / "kid"
    kid_dir.mkdir(exist_ok=True)
    monkeypatch.chdir(kid_dir)
    monkeypatch.setenv("CLAUNCH_SESSION", "kid")
    mcp.call_tool("flow_delegate", {"delegation": did, "scope": "own",
                                    "cwd": str(run_dir), "outcome": "ok",
                                    "value": {"verdict": "fine"}})
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)


def _session_run(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    mgr = FakeManager(FakeSession("own", str(run_dir)))

    def spawn(parent_name, body):
        mgr.sessions["kid"] = FakeSession("kid", str(tmp_path / "kid"))
        return "kid"

    clock = _clock(mgr, spawn=spawn)
    clock.scan()
    st = _start(run_dir, SESSION, caps=SESSION_CAPS)
    assert clock.scan() == []  # spawns the child
    return clock, run_dir, st["delegations"][0]["id"]


def test_a_child_session_result_wakes_the_driver_once(tmp_path, monkeypatch):
    """claunch-feve0: a delegation that another process closes (a child
    session's flow_delegate) opens the driver's next task while the driver
    may be idle; the clock tells it once."""
    clock, run_dir, did = _session_run(tmp_path, monkeypatch)
    _kid_submits(tmp_path, monkeypatch, run_dir, did)
    notices = clock.scan()
    assert len(notices) == 1
    cwd, name, text = notices[0]
    assert name == "own" and "waiting on you: after" in text
    assert cflow2_clock.WHY_DELEGATION in text
    assert clock.scan() == []  # once per closing, not every pass


def test_a_pass_that_fails_later_does_not_repeat_the_notice(tmp_path, monkeypatch):
    """A step after the notice raising (caught per slot by scan) must not
    leave the old open set behind, or every pass announces it again."""
    clock, run_dir, did = _session_run(tmp_path, monkeypatch)
    _kid_submits(tmp_path, monkeypatch, run_dir, did)

    def boom(*a, **kw):
        raise runtime.FlowError("restart record unreadable")

    monkeypatch.setattr(clock, "_claim_restarts", boom)
    assert len(clock.scan()) == 1
    assert clock.scan() == []


def test_a_closed_subagent_delegation_is_not_announced(tmp_path, monkeypatch):
    """The driver submits a subagent's result itself, so it is awake."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    _start(tmp_path, """
        nodes:
          t: {prompt: T, returns: {ok: {}}, executor: [subagent]}
          after: {prompt: after}
        body: [t, after]
    """, caps={"subagent.spawn": True, "mcp.claunch": True})
    clock = _clock(FakeManager(FakeSession("own", str(tmp_path))))
    assert clock.scan(now=T0 + 1) == []
    st = runtime.status(cwd=str(tmp_path), scope="own", tick=False)
    did = st["delegations"][0]["id"]
    runtime.delegate_submit(did, "ok", {}, cwd=str(tmp_path), scope="own", now=T0 + 2)
    assert [t["label"] for t in runtime.status(cwd=str(tmp_path), scope="own",
                                               tick=False)["tasks"]] == ["after"]
    assert clock.scan(now=T0 + 3) == []


# -- driver re-nudge (claunch-slia4.1) ---------------------------------------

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


class StatusSession(FakeSession):
    """A fake driver whose status() the re-nudge gate reads (busy -> no nudge)."""

    def __init__(self, name, cwd, status="idle"):
        super().__init__(name, cwd)
        self._status = status

    def status(self, threshold=None):
        return self._status


def test_a_choose_waiting_driver_is_nudged_once(tmp_path, monkeypatch):
    """claunch-slia4.1: a run left at an agent choose -- no wait to fire, so
    the ticked-based notice never resends -- is told again after an interval,
    and claunch-3sen5: that is the only time. The same wait is never repeated
    (s1249 got one every ten minutes for six hours, and each one reset the
    idle hold's quiet clock)."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    _start(tmp_path, CHOOSE_RUN)
    clock = _clock(FakeManager(StatusSession("own", str(tmp_path))),
                   renudge_interval=600.0)
    assert clock.scan(now=T0) == []            # the wait begins: baseline only
    assert clock.scan(now=T0 + 599) == []      # inside the interval
    notices = clock.scan(now=T0 + 601)
    assert len(notices) == 1
    cwd, name, text = notices[0]
    assert cwd == str(tmp_path) and name == "own"
    assert "waiting on you" in text
    assert cflow2_clock.WHY_NUDGE in text
    assert clock.scan(now=T0 + 602) == []      # the one nudge is spent
    assert clock.scan(now=T0 + 1202) == []     # and the same wait is not
    assert clock.scan(now=T0 + 7200) == []     # repeated, however long it lasts


def test_a_busy_driver_is_not_renudged(tmp_path, monkeypatch):
    """A driver mid-turn reaches the run itself; the interval is not spent."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    _start(tmp_path, CHOOSE_RUN)
    session = StatusSession("own", str(tmp_path), status="busy")
    clock = _clock(FakeManager(session), renudge_interval=600.0)
    clock.scan(now=T0)
    assert clock.scan(now=T0 + 601) == []
    session._status = "idle"
    notices = clock.scan(now=T0 + 602)
    assert len(notices) == 1 and cflow2_clock.WHY_NUDGE in notices[0][2]


class FaultSession(StatusSession):
    """A fake idle driver whose fault() reading the re-nudge gate reads."""

    def __init__(self, name, cwd, fault=None):
        super().__init__(name, cwd)
        self._fault = fault

    def fault(self):
        return self._fault


def test_a_driver_in_a_session_fault_is_not_renudged(tmp_path, monkeypatch):
    """claunch-ijot0: a harness under a usage limit (any active session fault)
    answers each notice with the fault message, so it is not re-nudged; the
    first pass after the fault clears tells it once."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    _start(tmp_path, CHOOSE_RUN)
    session = FaultSession("own", str(tmp_path),
                           fault={"kind": "usage_limit", "active": True})
    clock = _clock(FakeManager(session), renudge_interval=600.0)
    clock.scan(now=T0)
    assert clock.scan(now=T0 + 601) == []
    assert clock.scan(now=T0 + 1300) == []
    session._fault = {"kind": "usage_limit", "active": False}
    notices = clock.scan(now=T0 + 1301)
    assert len(notices) == 1 and cflow2_clock.WHY_NUDGE in notices[0][2]


def test_an_expired_fault_does_not_hold_back_the_renudge(tmp_path, monkeypatch):
    """The last fault is kept after its window for the rail's tooltip; only
    an active one holds the re-nudge."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    _start(tmp_path, CHOOSE_RUN)
    session = FaultSession("own", str(tmp_path),
                           fault={"kind": "network", "active": False})
    clock = _clock(FakeManager(session), renudge_interval=600.0)
    clock.scan(now=T0)
    notices = clock.scan(now=T0 + 601)
    assert len(notices) == 1 and cflow2_clock.WHY_NUDGE in notices[0][2]


def test_a_held_fault_past_its_window_still_holds_the_renudge(tmp_path, monkeypatch):
    """claunch-16j5v: a fault that came straight back after its last hold is
    ``held`` past its window; the re-nudge waits until the hold ends too."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    _start(tmp_path, CHOOSE_RUN)
    session = FaultSession("own", str(tmp_path),
                           fault={"kind": "rate_limit", "active": False, "held": True})
    clock = _clock(FakeManager(session), renudge_interval=600.0)
    clock.scan(now=T0)
    assert clock.scan(now=T0 + 601) == []
    session._fault = {"kind": "rate_limit", "active": False, "held": False}
    notices = clock.scan(now=T0 + 602)
    assert len(notices) == 1 and cflow2_clock.WHY_NUDGE in notices[0][2]


def test_resolving_the_choice_stops_its_renudge(tmp_path, monkeypatch):
    """After flow_select the run's wait on the driver is a new one: no second
    nudge about the resolved choose, and the next interval names what now
    waits (task a), not the choose."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    _start(tmp_path, CHOOSE_RUN)
    clock = _clock(FakeManager(StatusSession("own", str(tmp_path))),
                   renudge_interval=600.0)
    clock.scan(now=T0)
    notices = clock.scan(now=T0 + 601)
    assert len(notices) == 1 and cflow2_clock.WHY_NUDGE in notices[0][2]
    monkeypatch.setenv("CLAUNCH_SESSION", "own")
    st = runtime.status(cwd=str(tmp_path), scope="own", tick=False)
    mcp.call_tool("flow_select", {"node": st["choices"][0]["instance"],
                                  "option": "go", "cwd": str(tmp_path),
                                  "scope": "own"})
    assert [t["label"] for t in runtime.status(cwd=str(tmp_path), scope="own",
                                               tick=False)["tasks"]] == ["a"]
    assert clock.scan(now=T0 + 602) == []      # no immediate second nudge
    notices = clock.scan(now=T0 + 1202)
    assert len(notices) == 1
    assert "waiting on you: a" in notices[0][2]
    # the new wait got its one nudge; it does not get a third (claunch-3sen5)
    assert clock.scan(now=T0 + 1803) == []
    assert clock.scan(now=T0 + 3603) == []


def test_a_finished_run_drops_its_renudge_baseline(tmp_path, monkeypatch):
    """Once the run stops waiting on its driver the stamp is forgotten, so a
    later run in the same slot starts its own interval from its own entry."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    _start(tmp_path, CHOOSE_RUN)
    clock = _clock(FakeManager(StatusSession("own", str(tmp_path))),
                   renudge_interval=600.0)
    clock.scan(now=T0)
    assert clock.scan(now=T0 + 601)            # nudged once
    monkeypatch.setenv("CLAUNCH_SESSION", "own")
    st = runtime.status(cwd=str(tmp_path), scope="own", tick=False)
    mcp.call_tool("flow_select", {"node": st["choices"][0]["instance"],
                                  "option": "go", "cwd": str(tmp_path),
                                  "scope": "own"})
    st = runtime.status(cwd=str(tmp_path), scope="own", tick=False)
    mcp.call_tool("flow_report", {"node": st["tasks"][0]["instance"],
                                  "outcome": "ok", "value": {},
                                  "cwd": str(tmp_path), "scope": "own"})
    assert runtime.status(cwd=str(tmp_path), scope="own",
                          tick=False)["status"] == "done"
    assert clock.scan(now=T0 + 602) == []      # done: no wait, no nudge
    # a fresh run in the same slot earns its own baseline at first sight.
    # (Without the pop, the old stamp T0+601 would have fired at T0+1203,
    # 602s later -- the [] above is the pop's proof.)
    _start(tmp_path, CHOOSE_RUN, now=T0 + 700)
    assert clock.scan(now=T0 + 1203) == []        # first sight: new baseline
    assert clock.scan(now=T0 + 1203 + 599) == []  # inside the new interval
    notices = clock.scan(now=T0 + 1203 + 601)
    assert len(notices) == 1 and cflow2_clock.WHY_NUDGE in notices[0][2]


# -- a sub-agent delegation is the driver's own work (claunch-7u8as) ---------

SUBAGENT_RUN = """
    nodes:
      t: {prompt: T, returns: {ok: {}}, executor: [subagent]}
    body: t
"""

SUBAGENT_CAPS = {"subagent.spawn": True, "mcp.claunch": True}


def moved_waiting_line(payload):
    return [line for line in cflow2_clock.moved_block("own", payload).splitlines()
            if line.startswith("waiting on you:")][0]


def test_a_pending_subagent_delegation_waits_on_its_driver():
    """A sub-agent delegation is neither a task nor a choice, but it is work
    only the driver can do: it sits at ``pending`` until ``flow_delegate``."""
    pending = {"delegations": [{"id": "d1", "label": "report",
                                "executor": "subagent", "status": "pending"}]}
    assert cflow2_clock._waits_on_driver(pending) is True
    assert moved_waiting_line(pending) == "waiting on you: report"


@pytest.mark.parametrize("row", [
    {"executor": "subagent", "status": "returned"},       # the driver submitted it
    {"executor": "session", "status": "running"},         # a child is working on it
    {"executor": "session", "status": "queued"},          # about to be spawned
    {"executor": "subagent", "status": "pending", "held": True},  # a person must resume
])
def test_a_delegation_that_is_not_the_drivers_wait_is_not_counted(row):
    assert cflow2_clock._waits_on_driver({"delegations": [row]}) is False


def test_an_idle_driver_is_renudged_while_a_subagent_delegation_waits(tmp_path, monkeypatch):
    """s1599 sat five hours at a report delegation that had fallen back to a
    sub-agent: no task, no choice, and so no clock ever counted it."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    _start(tmp_path, SUBAGENT_RUN, caps=SUBAGENT_CAPS)
    clock = _clock(FakeManager(StatusSession("own", str(tmp_path))),
                   renudge_interval=600.0)
    assert clock.scan(now=T0) == []            # the delegation begins: baseline only
    notices = clock.scan(now=T0 + 601)
    assert len(notices) == 1
    cwd, name, text = notices[0]
    assert cwd == str(tmp_path) and name == "own"
    assert "waiting on you: t" in text
    assert cflow2_clock.WHY_NUDGE in text


def test_a_busy_driver_is_not_renudged_for_a_subagent_delegation(tmp_path, monkeypatch):
    """The busy rule is the one the choose path already had: a driver mid-turn
    reaches the run itself, and the interval is not spent."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    _start(tmp_path, SUBAGENT_RUN, caps=SUBAGENT_CAPS)
    session = StatusSession("own", str(tmp_path), status="busy")
    clock = _clock(FakeManager(session), renudge_interval=600.0)
    clock.scan(now=T0)
    assert clock.scan(now=T0 + 601) == []
    session._status = "idle"
    notices = clock.scan(now=T0 + 602)
    assert len(notices) == 1 and cflow2_clock.WHY_NUDGE in notices[0][2]


def test_a_submitted_subagent_delegation_stops_its_renudge(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    _start(tmp_path, SUBAGENT_RUN, caps=SUBAGENT_CAPS)
    clock = _clock(FakeManager(StatusSession("own", str(tmp_path))),
                   renudge_interval=600.0)
    clock.scan(now=T0)
    assert len(clock.scan(now=T0 + 601)) == 1
    st = runtime.status(cwd=str(tmp_path), scope="own", tick=False)
    runtime.delegate_submit(st["delegations"][0]["id"], "ok", {},
                            cwd=str(tmp_path), scope="own", now=T0 + 602)
    assert runtime.status(cwd=str(tmp_path), scope="own",
                          tick=False)["status"] == "done"
    assert clock.scan(now=T0 + 1203) == []


def test_a_spawn_refusal_tells_the_driver_it_runs_the_brief_itself(tmp_path, monkeypatch):
    """The fallback is in the journal, and a journal is not a wake-up: the
    notice is the line that makes the driver pick the brief up (claunch-7u8as)."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)

    def spawn(parent_name, body):
        raise cflow2_exec.SpawnRefused("the daemon API is not reachable")

    clock = _clock(FakeManager(FakeSession("own", str(tmp_path))), spawn=spawn)
    clock.scan()
    _start(tmp_path, SESSION, caps=SESSION_CAPS)
    own = [n for n in clock.scan() if n[1] == "own"]
    assert len(own) == 1
    text = own[0][2]
    assert "child session -> sub-agent" in text
    assert "the daemon API is not reachable" in text
    assert "flow_delegate" in text
    assert not [n for n in clock.scan() if n[1] == "own"]   # once per fallback


def test_the_fallback_notice_goes_to_the_driver_not_the_scope_name(tmp_path, monkeypatch):
    """The run's driver is who carries the brief; the scope is only the daemon
    slot the run sits in, and a child session driving a run whose scope names
    the parent's slot is a different name (claunch-emft6)."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)

    def spawn(parent_name, body):
        raise cflow2_exec.SpawnRefused("the daemon API is not reachable")

    clock = _clock(FakeManager(FakeSession("own", str(tmp_path))), spawn=spawn)
    clock.scan()
    _start(tmp_path, SESSION, caps=SESSION_CAPS, driver="driver-x")
    notices = clock.scan()
    assert [n[1] for n in notices] == ["driver-x"]
    assert "child session -> sub-agent" in notices[0][2]


def test_the_ask_notice_goes_to_the_driver_not_the_scope_name(tmp_path, monkeypatch):
    """An ask that fell back to the run's own session is typed into its
    driver. A notice addressed to the scope slot is dropped by ``_deliver``
    when the two names differ (claunch-uvjrw)."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    clock = _clock(FakeManager(FakeSession("own", str(tmp_path))))
    clock.scan()
    _start(tmp_path, SESSION, caps=SESSION_CAPS, driver="driver-x")
    monkeypatch.setattr(cflow2_clock.asks, "tick",
                        lambda **kw: ["[cflow2] ask ask2-1 fell back to you"])
    notices = clock.scan()
    fell = [n for n in notices if "ask2-1" in n[2]]
    assert [n[1] for n in fell] == ["driver-x"]


def test_the_monitor_notice_goes_to_the_driver_not_the_scope_name(tmp_path):
    """A monitor violation notice has the same recipient as every other
    notice of the pass: the driver, not the slot (claunch-uvjrw)."""
    _start(tmp_path, MON % "halt", driver="driver-x")
    value = {"v": "abc"}
    clock = _clock(FakeManager(FakeSession("own", str(tmp_path))),
                   probe_runner=lambda cmd, cwd: (0, value["v"] + "\n"))
    assert clock.scan(now=T0 + 1) == []
    value["v"] = "zzz"
    notices = clock.scan(now=T0 + 62)
    assert len(notices) == 1 and "tip-unmoved" in notices[0][2]
    assert notices[0][1] == "driver-x"


def test_session_spawn_refused_falls_back_to_next_executor(tmp_path):
    def spawn(parent_name, body):
        raise cflow2_exec.SpawnRefused("spawn policy: max_children reached")

    clock = _clock(FakeManager(FakeSession("own", str(tmp_path))), spawn=spawn)
    clock.scan()
    st = _start(tmp_path, SESSION, caps=SESSION_CAPS)
    did = st["delegations"][0]["id"]
    clock.scan()
    rec = RunStore(str(tmp_path), "own").load_state()["delegations"][did]
    assert rec["executor"] == "subagent" and rec["status"] == "pending"
    fb = [e for e in _events(tmp_path, "fallback") if e.get("delegation") == did]
    assert fb and fb[-1]["route"] == "session -> subagent" and "max_children" in fb[-1]["cause"]


def test_session_refused_with_no_other_executor_goes_inline(tmp_path):
    def spawn(parent_name, body):
        raise cflow2_exec.SpawnRefused("denied")

    clock = _clock(FakeManager(FakeSession("own", str(tmp_path))), spawn=spawn)
    clock.scan()
    _start(tmp_path, """
        nodes:
          t: {prompt: T, executor: [session]}
        body: t
    """, caps={"session.spawn": True})
    clock.scan()
    st = runtime.status(cwd=str(tmp_path), scope="own", tick=False)
    assert [t["label"] for t in st["tasks"]] == ["t"]


def test_child_exit_without_result_fails_delegation(tmp_path):
    mgr = FakeManager(FakeSession("own", str(tmp_path)))

    def spawn(parent_name, body):
        mgr.sessions["kid"] = FakeSession("kid", str(tmp_path))
        return "kid"

    clock = _clock(mgr, spawn=spawn)
    clock.scan()
    st = _start(tmp_path, SESSION, caps=SESSION_CAPS)
    did = st["delegations"][0]["id"]
    clock.scan()
    mgr.sessions["kid"].exited = True
    clock.scan()
    rec = RunStore(str(tmp_path), "own").load_state()["delegations"][did]
    assert rec["status"] == "failed"
    assert any("ended without" in (e.get("reason") or "")
               for e in _events(tmp_path, "delegate_failed"))


def _running_child_delegation(tmp_path):
    """A session delegation whose child ``kid`` is recorded and live."""
    mgr = FakeManager(FakeSession("own", str(tmp_path)))

    def spawn(parent_name, body):
        mgr.sessions["kid"] = FakeSession("kid", str(tmp_path))
        return "kid"

    clock = _clock(mgr, spawn=spawn)
    clock.scan()
    st = _start(tmp_path, SESSION, caps=SESSION_CAPS)
    did = st["delegations"][0]["id"]
    clock.scan()
    assert _deleg(tmp_path, did)["status"] == "running"
    return mgr, clock, did


def _deleg(tmp_path, did):
    return RunStore(str(tmp_path), "own").load_state()["delegations"][did]


def _restart_delay(kid):
    """What a daemon restart leaves for a child the restore queue owes a
    relaunch (manager._defer_restore): an exited record with held_at and
    delayed_at set."""
    kid.exited = True
    kid.held_at = "2026-11-27T01:11:30+00:00"
    kid.delayed_at = "2026-11-27T01:11:30+00:00"


def test_child_waiting_in_restore_queue_does_not_fail_delegation(tmp_path):
    # claunch-r8chk: the restore queue takes 1-9 minutes to start a delayed
    # child; the delegation check ran in that window and failed the child.
    mgr, clock, did = _running_child_delegation(tmp_path)
    _restart_delay(mgr.sessions["kid"])
    for _ in range(3):
        clock.scan()
    assert _deleg(tmp_path, did)["status"] == "running"
    assert not _events(tmp_path, "delegate_failed")


def test_child_restored_from_queue_keeps_delegation_running(tmp_path):
    mgr, clock, did = _running_child_delegation(tmp_path)
    _restart_delay(mgr.sessions["kid"])
    clock.scan()
    # the queue relaunches it: a live session replaces the record
    mgr.sessions["kid"] = FakeSession("kid", str(tmp_path))
    clock.scan()
    assert _deleg(tmp_path, did)["status"] == "running"
    assert not _events(tmp_path, "delegate_failed")


def test_child_whose_restore_failed_fails_delegation(tmp_path):
    mgr, clock, did = _running_child_delegation(tmp_path)
    kid = mgr.sessions["kid"]
    _restart_delay(kid)
    clock.scan()
    assert _deleg(tmp_path, did)["status"] == "running"
    # manager.fail_delayed: held_at and delayed_at cleared, failed_at set
    kid.held_at = None
    kid.delayed_at = None
    kid.failed_at = "2026-11-27T01:20:00+00:00"
    clock.scan()
    assert _deleg(tmp_path, did)["status"] == "failed"
    assert any("ended without" in (e.get("reason") or "")
               for e in _events(tmp_path, "delegate_failed"))


def test_child_on_a_persons_hold_still_fails_delegation(tmp_path):
    # a hold without delayed_at (a person's, or a pinned one) is not a
    # relaunch anybody owes: it reads as ended, as before
    mgr, clock, did = _running_child_delegation(tmp_path)
    kid = mgr.sessions["kid"]
    kid.exited = True
    kid.held_at = "2026-11-27T01:11:30+00:00"
    kid.delayed_at = None
    clock.scan()
    assert _deleg(tmp_path, did)["status"] == "failed"


def test_child_receipt_file_is_submitted(tmp_path):
    keys = []
    clock, did, receipt = _receipt_setup(tmp_path, keys)  # no mcp.claunch
    assert keys and keys[0]
    receipt.write_text(_keyed(keys, {"outcome": "ok", "value": {"verdict": "v"}}))
    clock.scan()
    st = runtime.status(cwd=str(tmp_path), scope="own", tick=False)
    assert [t["label"] for t in st["tasks"]] == ["after"]


def test_a_receipt_without_the_childs_key_is_set_aside(tmp_path):
    """G1: the parent driver can write into receipts/, but not with the key
    that only the child's task text carries."""
    keys = []
    clock, did, receipt = _receipt_setup(tmp_path, keys)
    for doc in ({"outcome": "ok", "value": {"verdict": "forged"}},
                {"outcome": "ok", "value": {"verdict": "forged"}, "key": "0" * 32}):
        receipt.write_text(json.dumps(doc))
        notices = clock.scan()
        assert not receipt.exists()
        assert _rec(tmp_path, did)["status"] == "running"
        assert any(n[1] == "kid" and "refused" in n[2] for n in notices)
    assert len(_events(tmp_path, "receipt_refused")) == 2


def test_session_budget_timeout_tells_child(tmp_path):
    mgr = FakeManager(FakeSession("own", str(tmp_path)))

    def spawn(parent_name, body):
        mgr.sessions["kid"] = FakeSession("kid", str(tmp_path))
        return "kid"

    clock = _clock(mgr, spawn=spawn)
    clock.scan(now=T0)
    _start(tmp_path, """
        nodes:
          t: {prompt: T, executor: [session], budget: {seconds: 10}}
        body: t
    """, caps={"session.spawn": True, "mcp.claunch": True}, driver="driver-x")
    clock.scan(now=T0)
    notices = clock.scan(now=T0 + 20)
    # The driver hears about the budget it ran out of; the child hears that
    # it is not to submit. Neither is addressed to the scope slot (claunch-uvjrw).
    assert {n[1] for n in notices} == {"driver-x", "kid"}


def test_in_process_dispatcher_leaves_it_queued(tmp_path):
    clock = _clock(FakeManager())
    executors.register(clock._dispatch_hook)
    st = _start(tmp_path, SESSION, caps=SESSION_CAPS)
    assert st["delegations"][0]["status"] == "queued"
    assert str(tmp_path.resolve()) in clock.cwds()


def test_a_delegation_left_on_the_removed_headless_executor_is_rerouted(tmp_path):
    """An old run's record still says ``headless`` (claunch-xjbrh): nothing
    runs it any more, so the clock moves it to the node's next executor."""
    clock = _clock(FakeManager(FakeSession("own", str(tmp_path))),
                   spawn=lambda parent, body: pytest.fail("spawned in the rerouting pass"))
    clock.scan()
    st = _start(tmp_path, SESSION, caps=SESSION_CAPS)
    did = st["delegations"][0]["id"]
    runtime.delegate_update(did, cwd=str(tmp_path), scope="own", executor="headless")
    clock.scan()
    rec = RunStore(str(tmp_path), "own").load_state()["delegations"][did]
    assert rec["executor"] == "session" and rec["status"] == "queued"
    assert any(e["route"] == "headless -> session" for e in _events(tmp_path, "fallback"))


def _wait_for(pred, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return False


def _rec(cwd, did, scope="own"):
    return RunStore(str(cwd), scope).load_state()["delegations"][did]


def test_stopped_clock_claims_nothing(tmp_path):
    clock = _clock(FakeManager(FakeSession("own", str(tmp_path))),
                   spawn=lambda parent, body: pytest.fail("spawned after stop"))
    clock.scan()
    st = _start(tmp_path, SESSION, caps=SESSION_CAPS)
    clock.stop.set()
    assert clock.scan() == []
    assert _rec(tmp_path, st["delegations"][0]["id"])["status"] == "queued"


# -- B6: session spawn bookkeeping ----------------------------------------------------


class KidManager(FakeManager):
    def __init__(self, *sessions):
        super().__init__(*sessions)
        self.kids = {}
        self.killed = []

    def children(self, name):
        return [k for k, p in self.kids.items() if p == name]

    def add_kid(self, name, parent, task, cwd):
        s = FakeSession(name, cwd)
        s.sdef.task = task
        self.sessions[name] = s
        self.kids[name] = parent
        return s


def test_spawning_persisted_before_post_and_assignee_written(tmp_path):
    mgr = KidManager(FakeSession("own", str(tmp_path)))
    seen = {}

    def spawn(parent, body):
        st = RunStore(str(tmp_path), "own").load_state()
        rec = list(st["delegations"].values())[0]
        seen.update(status=rec["status"], runner=rec["runner"])
        mgr.add_kid("kid", parent, body["task"], str(tmp_path))
        return "kid"

    clock = _clock(mgr, spawn=spawn)
    clock.scan()
    st = _start(tmp_path, SESSION, caps=SESSION_CAPS)
    did = st["delegations"][0]["id"]
    clock.scan()
    assert seen["status"] == "running" and seen["runner"]["phase"] == "spawning"
    assert seen["runner"]["marker"] in mgr.sessions["kid"].sdef.task
    rec = _rec(tmp_path, did)
    assert rec["child"] == "kid" and rec["assignee"] == "kid"
    assert rec["runner"]["phase"] == "spawned"


def test_spawn_timeout_adopts_existing_child(tmp_path):
    mgr = KidManager(FakeSession("own", str(tmp_path)))

    def spawn(parent, body):
        mgr.add_kid("kid", parent, body["task"], str(tmp_path))  # created, answer lost
        raise cflow2_exec.SpawnRefused("timed out")

    clock = _clock(mgr, spawn=spawn)
    clock.scan()
    st = _start(tmp_path, SESSION, caps=SESSION_CAPS)
    did = st["delegations"][0]["id"]
    clock.scan()
    rec = _rec(tmp_path, did)
    assert rec["executor"] == "session" and rec["child"] == "kid" and rec["assignee"] == "kid"
    assert clock.results[0]["result"] == "adopted"


def test_orphan_child_appearing_after_reroute_is_killed(tmp_path):
    mgr = KidManager(FakeSession("own", str(tmp_path)))
    bodies = []
    killed = []

    def spawn(parent, body):
        bodies.append(body)
        raise cflow2_exec.SpawnRefused("timed out")

    clock = _clock(mgr, spawn=spawn, kill_child=lambda p, c: killed.append((p, c)))
    clock.scan()
    st = _start(tmp_path, SESSION, caps=SESSION_CAPS)
    did = st["delegations"][0]["id"]
    clock.scan()
    assert _rec(tmp_path, did)["executor"] == "subagent"
    mgr.add_kid("late", "own", bodies[0]["task"], str(tmp_path))  # the daemon finished later
    clock.scan()
    assert killed == [("own", "late")]
    ev = _events(tmp_path, "orphan_child")
    assert ev and ev[0]["child"] == "late" and ev[0]["outcome"] == "killed"
    clock.scan()
    assert killed == [("own", "late")]  # once


def _running_child(tmp_path, killed):
    mgr = KidManager(FakeSession("own", str(tmp_path)))

    def spawn(parent, body):
        mgr.add_kid("kid", parent, body["task"], str(tmp_path))
        return "kid"

    clock = _clock(mgr, spawn=spawn, kill_child=lambda p, c: killed.append((p, c)))
    clock.scan()
    st = _start(tmp_path, SESSION, caps=SESSION_CAPS)
    did = st["delegations"][0]["id"]
    clock.scan()
    assert _rec(tmp_path, did)["child"] == "kid"
    return mgr, clock, did


def test_cancelled_session_delegation_ends_its_child_once(tmp_path):
    killed = []
    mgr, clock, did = _running_child(tmp_path, killed)
    clock.scan()
    assert killed == []  # an open delegation's child is left alone
    runtime.abort("stop", cwd=str(tmp_path), scope="own")
    assert _rec(tmp_path, did)["status"] == "cancelled"
    clock.scan()
    assert killed == [("own", "kid")]
    ev = _events(tmp_path, "cancelled_child")
    assert len(ev) == 1 and ev[0]["child"] == "kid" and ev[0]["outcome"] == "killed"
    assert _rec(tmp_path, did)["child_ended"]
    clock.scan()
    assert killed == [("own", "kid")]  # once


def test_cancelled_delegation_kill_failure_is_journaled_not_repeated(tmp_path):
    mgr, clock, did = _running_child(tmp_path, [])
    calls = []

    def refuse(parent, child):
        calls.append(child)
        raise RuntimeError("refused")

    clock.kill_child = refuse
    runtime.abort("stop", cwd=str(tmp_path), scope="own")
    clock.scan()
    clock.scan()
    assert calls == ["kid"]
    ev = _events(tmp_path, "cancelled_child")
    assert len(ev) == 1 and ev[0]["outcome"] == "kill failed: refused"


def test_cancelled_delegation_whose_child_exited_is_not_killed(tmp_path):
    killed = []
    mgr, clock, did = _running_child(tmp_path, killed)
    mgr.sessions["kid"].exited = True
    runtime.abort("stop", cwd=str(tmp_path), scope="own")
    clock.scan()
    assert killed == []
    assert not _events(tmp_path, "cancelled_child")
    rec = _rec(tmp_path, did)
    assert rec["child_ended"] and rec["child_end"] == "already exited"


def test_cancelled_delegation_without_child_or_session_executor_is_skipped(tmp_path):
    killed = []
    mgr = KidManager(FakeSession("own", str(tmp_path)))
    clock = _clock(mgr, spawn=lambda p, b: (_ for _ in ()).throw(
        cflow2_exec.SpawnRefused("no")), kill_child=lambda p, c: killed.append(c))
    clock.scan()
    st = _start(tmp_path, SESSION, caps=SESSION_CAPS)
    did = st["delegations"][0]["id"]
    clock.scan()
    assert _rec(tmp_path, did)["executor"] == "subagent"
    runtime.abort("stop", cwd=str(tmp_path), scope="own")
    clock.scan()
    assert killed == [] and not _events(tmp_path, "cancelled_child")


def test_child_ended_mark_is_taken_once(tmp_path):
    # the compare-and-set that keeps two passes from both killing the child
    mgr, clock, did = _running_child(tmp_path, [])
    runtime.abort("stop", cwd=str(tmp_path), scope="own")
    assert runtime.delegate_child_ended(did, cwd=str(tmp_path), scope="own")
    assert not runtime.delegate_child_ended(did, cwd=str(tmp_path), scope="own")


def test_boot_requeues_spawning_without_child_once_then_reroutes(tmp_path):
    mgr = KidManager(FakeSession("own", str(tmp_path)))
    clock = _clock(mgr, spawn=lambda p, b: (_ for _ in ()).throw(AssertionError("no spawn")))
    clock.scan()
    st = _start(tmp_path, SESSION, caps=SESSION_CAPS)
    did = st["delegations"][0]["id"]
    spawning = {"boot": "old", "phase": "spawning", "marker": "[cflow2-delegation own/x/d1]"}
    runtime.delegate_update(did, cwd=str(tmp_path), scope="own", status="running",
                            runner=spawning)
    clock._session(str(tmp_path), "own", did, _rec(tmp_path, did), time.time(), [])
    rec = _rec(tmp_path, did)
    assert rec["status"] == "queued" and rec["respawns"] == 1
    runtime.delegate_update(did, cwd=str(tmp_path), scope="own", status="running",
                            runner=spawning)
    clock._session(str(tmp_path), "own", did, _rec(tmp_path, did), time.time(), [])
    rec = _rec(tmp_path, did)
    assert rec["executor"] == "subagent" and rec["status"] == "pending"


def test_boot_adopts_child_of_interrupted_spawn(tmp_path):
    mgr = KidManager(FakeSession("own", str(tmp_path)))
    clock = _clock(mgr)
    clock.scan()
    st = _start(tmp_path, SESSION, caps=SESSION_CAPS)
    did = st["delegations"][0]["id"]
    marker = "[cflow2-delegation own/x/d1]"
    runtime.delegate_update(did, cwd=str(tmp_path), scope="own", status="running",
                            runner={"boot": "old", "phase": "spawning", "marker": marker})
    mgr.add_kid("kid", "own", "task\n" + marker, str(tmp_path))
    clock.scan()
    rec = _rec(tmp_path, did)
    assert rec["status"] == "running" and rec["child"] == "kid" and rec["assignee"] == "kid"


# -- D: child receipt and heartbeat --------------------------------------------------


def _key_of(body):
    import re

    m = re.search(r'"key": "([0-9a-f]{32})"', body["task"])
    return m.group(1) if m else None


def _receipt_setup(tmp_path, keys=None):
    mgr = FakeManager(FakeSession("own", str(tmp_path)))
    keys = [] if keys is None else keys

    def spawn(parent_name, body):
        keys.append(_key_of(body))
        mgr.sessions["kid"] = FakeSession("kid", str(tmp_path))
        return "kid"

    clock = _clock(mgr, spawn=spawn)
    clock.scan()
    st = _start(tmp_path, SESSION, caps={"session.spawn": True})
    did = st["delegations"][0]["id"]
    clock.scan()
    return clock, did, RunStore(str(tmp_path), "own").receipt_path(did, ".child.json")


def _keyed(keys, doc):
    return json.dumps(dict(doc, key=keys[0]))


def test_partial_child_receipt_waits(tmp_path):
    keys = []
    clock, did, receipt = _receipt_setup(tmp_path, keys)
    receipt.write_text('{"outcome": "ok", "val')
    clock.scan()
    assert receipt.exists() and _rec(tmp_path, did)["status"] == "running"
    receipt.write_text(_keyed(keys, {"outcome": "ok", "value": {"verdict": "v"}}))
    clock.scan()
    assert _rec(tmp_path, did)["status"] == "returned"


def test_stale_partial_receipt_is_submitted_and_refused(tmp_path):
    clock, did, receipt = _receipt_setup(tmp_path)
    receipt.write_text('{"outcome": "ok", "val')
    old = time.time() - cflow2_clock.RECEIPT_SETTLE - 5
    os.utime(receipt, (old, old))
    notices = clock.scan()
    assert any(n[1] == "kid" and "refused" in n[2] for n in notices)


def test_receipt_rename_failure_submits_nothing(tmp_path, monkeypatch):
    keys = []
    clock, did, receipt = _receipt_setup(tmp_path, keys)
    receipt.write_text(_keyed(keys, {"outcome": "ok", "value": {"verdict": "v"}}))
    submitted = []
    monkeypatch.setattr(runtime, "delegate_submit", lambda *a, **k: submitted.append(k))
    from pathlib import Path

    def boom(self, target):
        raise OSError("busy")
    monkeypatch.setattr(Path, "rename", boom)
    clock.scan()
    assert submitted == [] and receipt.exists()


def test_heartbeat_refreshed_between_probes(tmp_path, monkeypatch):
    monkeypatch.setattr(cflow2_clock, "HEARTBEAT_EVERY", 0.0)
    # The throttle and the stamp both read ``time.time()``. On this host it
    # steps back 0.55-0.61 s about every 32 s (claunch-gkdp7); a step between
    # the two probes made ``now - _last_beat`` negative, the second beat was
    # skipped and both stamps read the same value (claunch-7df73). One second
    # per reading, set by the test.
    wall = _wallclock.set_wall_clock(monkeypatch, cflow2_clock, executors,
                                     start=T0, step=1.0)
    _start(tmp_path, """
        nodes:
          a: {prompt: A}
        body:
          seq:
            - wait: {probe: "p1", poll: 10}
            - a
    """)
    _start(tmp_path, """
        nodes:
          b: {prompt: B}
        body:
          seq:
            - wait: {probe: "p2", poll: 10}
            - b
    """, scope="two")
    stamps = []

    def probe(cmd, cwd):
        stamps.append(executors.read_heartbeat()["ts"])
        time.sleep(0.05)
        return (1, "")

    # each slot's driver is a session of this daemon (claunch-7iub9)
    clock = _clock(FakeManager(FakeSession("own", str(tmp_path)),
                               FakeSession("two", str(tmp_path))),
                   probe_runner=probe, heartbeat=True)
    clock.scan(now=T0 + 1)
    assert len(stamps) == 2 and stamps[1] > stamps[0]
    assert stamps[1] < wall.now     # both stamps came from the set clock


def test_stuck_pass_lets_heartbeat_go_stale(tmp_path, monkeypatch):
    monkeypatch.setattr(cflow2_clock, "HEARTBEAT_EVERY", 0.0)
    clock = _clock(FakeManager(), heartbeat=True)
    clock._beat(force=True)
    first = executors.read_heartbeat()["ts"]
    clock._scanning = True
    clock._progress = time.time() - cflow2_clock.PROGRESS_MAX - 1
    time.sleep(0.01)
    clock._beat()
    assert executors.read_heartbeat()["ts"] == first


# -- E1: probes get run values through the environment only ---------------------------


def test_run_probe_env_and_timeout_kills_group(tmp_path):
    # A probe is written for a POSIX shell on every platform (claunch-2kz0r:
    # cmd.exe does not read $VAR, so Windows runs a bash where one exists).
    # Only a machine with no POSIX shell at all still gets cmd.exe.
    if os.name == "nt" and runtime.shell_command("true")[1]:
        pytest.skip("no POSIX shell here: the probe would run in cmd.exe")
    code, out = cflow2_clock.run_probe('printf %s "$CFLOW_IN_TARGET"', str(tmp_path),
                                       env={"CFLOW_IN_TARGET": "x || true; false"})
    assert code == 0 and out.strip() == "x || true; false"
    code, _ = cflow2_clock.run_probe("exit 3", str(tmp_path))
    assert code == 3
    t0 = time.monotonic()
    code, out = cflow2_clock.run_probe("sleep 30 & sleep 30",
                                       str(tmp_path), timeout=0.5)
    assert code == 124 and time.monotonic() - t0 < 10


def test_an_argv_probe_reads_cflow_variables_without_a_shell(tmp_path):
    """An argv runs with no shell, so the engine fills each ``$CFLOW_<NAME>``
    from the probe's env: the value stays one argument (never a command), an
    unset one is empty, and other names are left alone (claunch-yq80p.14)."""
    code, out = cflow2_clock.run_probe(
        [sys.executable, "-c", "import json, sys; print(json.dumps(sys.argv[1:]))",
         "$CFLOW_ITEM_TIP", "x=$CFLOW_GONE.", "$HOME"],
        str(tmp_path), env={"CFLOW_ITEM_TIP": "a b; false"})
    assert code == 0, out
    assert json.loads(out) == ["a b; false", "x=.", "$HOME"]
    assert runtime.expand_argv("echo $CFLOW_X", {"CFLOW_X": "1"}) == "echo $CFLOW_X"


def test_the_landing_queue_watch_probe_sees_a_landed_tip(tmp_path):
    """improv-common's landing-queue watch probe is an argv; with the tip
    and the target filled in it answers 0 once the tip is on the target
    (claunch-yq80p.14: it used to get the literal text and exit 128)."""
    import subprocess
    import yaml
    from pathlib import Path

    common = Path(runtime.__file__).parent.parent / "workflows" / "v2" / "improv-common.yaml"
    probe = yaml.safe_load(common.read_text(encoding="utf-8"))[
        "collection_types"]["landing-queue"]["watch"]["probe"]
    repo = tmp_path / "r"
    repo.mkdir()

    def git(*a):
        return subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True,
                              text=True).stdout.strip()
    git("init", "-q", "-b", "master")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "a")
    tip = git("rev-parse", "HEAD")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "b")
    env = {"CFLOW_ITEM_TIP": tip, "CFLOW_TARGET": "master"}
    assert cflow2_clock.run_probe(probe, str(repo), env=env)[0] == 0
    git("checkout", "-q", "-b", "side", tip)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "c")
    env["CFLOW_ITEM_TIP"] = git("rev-parse", "HEAD")
    assert cflow2_clock.run_probe(probe, str(repo), env=env)[0] == 1


# -- the owning daemon (claunch-7iub9) ---------------------------------------------

OWNED = """
    nodes:
      reflect:
        prompt: R
        restart: {linux: "bash tools/restart_live.sh", windows: "pwsh -File tools/restart_live.ps1", timeout: 30}
    body:
      seq:
        - wait: {probe: "check", poll: 10}
        - reflect
"""


def _counting_probe(calls):
    def probe(cmd, cwd, *a, **k):
        calls.append(cmd)
        return (1, "")
    return probe


def test_a_daemon_does_not_tick_another_daemons_run_in_the_same_directory(tmp_path):
    """The gds6 incident: a named instance with a live session in the same
    directory as the default daemon's driver ticked its run and ran its
    restart. Only the daemon whose session drives the slot touches it."""
    _start(tmp_path, OWNED, scope="s15")
    other_calls, own_calls = [], []
    # the named instance: a live session of its own in the same directory
    other = _clock(FakeManager(FakeSession("k1", str(tmp_path))),
                   probe_runner=_counting_probe(other_calls), platform="Linux")
    other.scan(now=T0 + 1)
    assert other_calls == [] and other.restarts == []
    # the driver's daemon ticks it
    own = _clock(FakeManager(FakeSession("s15", str(tmp_path))),
                 probe_runner=_counting_probe(own_calls), platform="Linux")
    own.scan(now=T0 + 1)
    assert own_calls == ["check"]


def test_an_old_exited_record_with_the_drivers_name_does_not_own_the_run(tmp_path):
    """Session names are per daemon: the named instance had an exited ``s15``
    from 10-01 while the default daemon's ``s15`` drove the run."""
    _start(tmp_path, OWNED, scope="s15")
    old = FakeSession("s15", str(tmp_path))
    old.exited = True
    calls = []
    other = _clock(FakeManager(old, FakeSession("k1", str(tmp_path))),
                   probe_runner=_counting_probe(calls))
    other.scan(now=T0 + 1)
    assert calls == []


@pytest.mark.parametrize("mark", ["held_at", "paused_at"])
def test_a_held_or_paused_driver_still_owns_its_run(tmp_path, mark):
    _start(tmp_path, OWNED, scope="s15")
    driver = FakeSession("s15", str(tmp_path))
    driver.exited = True
    setattr(driver, mark, "2026-10-14T00:00:00Z")
    calls = []
    clock = _clock(FakeManager(driver, FakeSession("k1", str(tmp_path))),
                   probe_runner=_counting_probe(calls))
    clock.scan(now=T0 + 1)
    assert calls == ["check"]


def test_owner_reads_side_and_nested_slots_as_their_main_session(tmp_path):
    clock = _clock(FakeManager(FakeSession("s15", str(tmp_path))))
    assert clock.owns("s15") and clock.owns("s15+stack") and clock.owns("s15~d2")
    assert clock.owns("s15+stack~d2")
    assert not clock.owns("s16") and not clock.owns("s16+stack")
    assert not clock.owns("default") and not clock.owns("")


def test_a_directory_added_by_dispatch_follows_the_same_rule(tmp_path):
    """``extra_cwds`` (the in-process dispatcher) makes a directory scanned;
    it does not make the runs there this daemon's."""
    _start(tmp_path / "w", OWNED, scope="s15")
    calls = []
    clock = _clock(FakeManager(FakeSession("k1", str(tmp_path / "elsewhere"))),
                   probe_runner=_counting_probe(calls))
    clock.extra_cwds.add(str((tmp_path / "w").resolve()))
    assert str((tmp_path / "w").resolve()) in clock.cwds()
    clock.scan(now=T0 + 1)
    assert calls == []


def test_the_owner_claims_the_restart_the_other_daemon_left(tmp_path):
    _start(tmp_path, """
        nodes:
          reflect:
            prompt: R
            restart: {linux: "bash tools/restart_live.sh", windows: "pwsh -File tools/restart_live.ps1", timeout: 30}
        body: reflect
    """, scope="s15")
    other = _clock(FakeManager(FakeSession("k1", str(tmp_path))), platform="Linux")
    other.scan(now=T0 + 1)
    assert other.restarts == []
    st = runtime.status(cwd=str(tmp_path), scope="s15", tick=False)
    assert st["tasks"][0]["restart"]["status"] == "pending"
    own = _clock(FakeManager(FakeSession("s15", str(tmp_path))), platform="Linux")
    own.scan(now=T0 + 1)
    assert [a["command"] for _, _, a in own.restarts] == ["bash tools/restart_live.sh"]


# -- engine env: the daemon's instance identity (claunch-7iub9) ----------------------

def _instance_env(monkeypatch, tmp_path):
    from claude_launcher.daemon import instance_manifest

    monkeypatch.setenv("CLAUNCH_DAEMON", "kimyori")
    monkeypatch.setenv("CLAUNCH_DAEMON_PORT", "8379")
    monkeypatch.setenv("CLAUNCH_INSTANCE_APPLIED", "kimyori")
    monkeypatch.setenv("CLAUNCH_INSTANCE_BASE", str(tmp_path / "base"))
    monkeypatch.setenv("CLAUNCH_INSTANCE_PREV", json.dumps(
        {"CLAUDE_LAUNCHER_HOME": str(tmp_path / "base"), "CLAUNCH_DAEMON_PORT": None}))
    monkeypatch.setenv("CLAUDE_LAUNCHER_HOME", str(tmp_path / "team"))
    return instance_manifest


def test_engine_env_drops_the_daemons_identity_and_restores_what_its_manifest_moved(
        monkeypatch, tmp_path):
    im = _instance_env(monkeypatch, tmp_path)
    env = im.engine_env(dict(os.environ), "")
    for var in im.IDENTITY_ENV:
        assert var not in env
    assert env["CLAUDE_LAUNCHER_HOME"] == str(tmp_path / "base")
    named = im.engine_env(dict(os.environ), "kimyori")
    assert named["CLAUNCH_DAEMON"] == "kimyori"
    assert not {"CLAUNCH_DAEMON_PORT", "CLAUNCH_INSTANCE_APPLIED", "CLAUNCH_INSTANCE_PREV",
                "CLAUNCH_INSTANCE_BASE"} & set(named)


def test_a_probe_gets_no_daemon_port_or_manifest_bookkeeping(monkeypatch, tmp_path):
    _instance_env(monkeypatch, tmp_path)
    code, out = cflow2_clock.run_probe(
        [sys.executable, "-c",
         "import os; print(sorted(k for k in os.environ if k.startswith('CLAUNCH_')))"],
        str(tmp_path))
    assert code == 0
    # the session's instance (this daemon's), and nothing else of the daemon's
    assert "CLAUNCH_DAEMON'" in out
    for var in ("CLAUNCH_DAEMON_PORT", "CLAUNCH_INSTANCE_APPLIED", "CLAUNCH_INSTANCE_PREV",
                "CLAUNCH_INSTANCE_BASE"):
        assert var not in out


# -- session_workflow: the child gets a run of its own (claunch-pbh7k) ------------

SESSION_JOB = """
    nodes:
      t: {prompt: "review ${params.x}", returns: {ok: {verdict: str}},
          executor: [session, subagent], session_workflow: oneshot-job-v2}
      after: {prompt: after}
    params: {x: {default: thing}}
    body: [t, after]
"""


def test_a_session_workflow_child_is_started_on_that_run(tmp_path, monkeypatch):
    """A child spawned with no run is never ended by the v2 kill-on-end, so
    it stayed alive after submitting; with ``session_workflow`` it is spawned
    on that v2 workflow and told what finishing it does."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    mgr = FakeManager(FakeSession("own", str(run_dir)))
    calls = []

    def spawn(parent_name, body):
        calls.append(body)
        mgr.sessions["kid"] = FakeSession("kid", str(run_dir))
        return "kid"

    clock = _clock(mgr, spawn=spawn)
    clock.scan()
    st = _start(run_dir, SESSION_JOB, caps=SESSION_CAPS)
    did = st["delegations"][0]["id"]
    clock.scan()
    [body] = calls
    assert body["workflow"] == "oneshot-job-v2" and body["workflow_version"] == 2
    assert body["beads"] is False
    assert body["cflow_inputs"] == {"delegation": did, "delegation_scope": "own@main",
                                    "delegation_cwd": str(run_dir.resolve())}
    # The workflow's ``default_role``, read by ``spawn_session`` -- this child's
    # handle is an ``sN``, so without it the join falls back to ``free-role``
    # (claunch-imo9c). ``spawn_body``'s unit test hands the argument in itself,
    # so only this end-to-end test can catch the wiring being dropped.
    assert body["role"] == "oneshot"
    assert "review thing" in body["task"]
    assert "'oneshot-job-v2'" in body["task"] and "daemon ends this session" in body["task"]


def test_without_session_workflow_the_child_has_no_run():
    body = cflow2_exec.spawn_body({"delegation": "d1", "node": "n", "tasks": [],
                                   "returns": {"ok": {}}},
                                  cwd="/w", scope="s1", receipt_path="/w/r.json")
    assert body["workflow"] == "-" and "cflow_inputs" not in body
    assert "workflow_version" not in body and "daemon ends this session" not in body["task"]
    # No declaration to read a role off, so none is sent -- the join infers.
    assert "role" not in body


def test_session_workflow_inputs_are_narrowed_to_what_the_chart_declares(tmp_path):
    values = {"delegation": "d1", "delegation_scope": "s1", "delegation_cwd": "/w"}
    assert cflow2_exec.session_workflow_inputs("oneshot-job-v2", str(tmp_path), values) == values
    assert cflow2_exec.session_workflow_inputs("sample-v2", str(tmp_path), values) == {}
    assert cflow2_exec.session_workflow_inputs("no-such-v2", str(tmp_path), values) == {}


def _job_layer(tmp_path, extra: str = ""):
    """A project layer with ``job-v2`` carrying ``extra`` top-level keys."""
    layer = tmp_path / ".claunch" / "workflows" / "v2"
    layer.mkdir(parents=True)
    (layer / "job-v2.yaml").write_text(
        "cflow: 2\nname: job-v2\n" + extra + "nodes:\n  t: {prompt: work}\nbody: [t]\n",
        encoding="utf-8")
    return tmp_path


def test_the_session_workflow_names_the_role_its_child_joins_under(tmp_path):
    """A delegation child's handle is an ``sN``, which infers the vocabulary's
    *default* role -- so a run that knows what its driver is for has to say
    so, or the child arrives holding a role nobody chose for it."""
    cwd = _job_layer(tmp_path, "default_role: scribe\n")
    assert cflow2_exec.session_workflow_role("job-v2", str(cwd)) == "scribe"

    # ...and it travels into the spawn body.
    body = cflow2_exec.spawn_body({"delegation": "d1", "node": "n", "tasks": [],
                                   "returns": {"ok": {}}},
                                  cwd=str(cwd), scope="s1", receipt_path="/w/r.json",
                                  workflow="job-v2", role="scribe")
    assert body["role"] == "scribe"

    # A workflow that volunteers no role and one that does not exist both
    # yield None; the spawn body then carries no role at all.
    plain = _job_layer(tmp_path / "plain")
    assert cflow2_exec.session_workflow_role("job-v2", str(plain)) is None
    assert cflow2_exec.session_workflow_role("no-such-v2", str(plain)) is None
    bare = cflow2_exec.spawn_body({"delegation": "d1", "node": "n", "tasks": [],
                                   "returns": {"ok": {}}},
                                  cwd=str(plain), scope="s1", receipt_path="/w/r.json",
                                  workflow="job-v2")
    assert "role" not in bare


def test_the_oneshot_job_declares_a_role_its_children_join_under(tmp_path):
    """The packaged one-shot job is the workflow this exists for: a report
    delegation's child must not fall to the vocabulary's default role."""
    from claude_launcher.daemon import mesh_roles

    role = cflow2_exec.session_workflow_role("oneshot-job-v2", str(tmp_path))
    assert role, "oneshot-job-v2 declares no default_role"
    assert role != mesh_roles.resolve().default
    assert mesh_roles.resolve().get(role) is not None, (
        f"{role!r} is not in the packaged vocabulary -- the join would refuse it")


def test_every_role_a_packaged_workflow_declares_has_a_pack():
    """``default_role`` on a packaged workflow names a role whose prompt pack
    the daemon ships: a child that joins under a role with no pack gets a
    stance and none of the guidance the stance defers to.

    Checked against :data:`DEFAULT_ROLE_PACKS` (the package's rows), not
    against the live mapping: a saved ``prompt_packs.role_packs`` block in the
    config file overrides the rows it names, so what an operator sees there is
    a setting. Since claunch-imo9c.3 it overrides only those rows, so a role
    packaged here is still reachable on a machine whose config was written
    before that role existed — but the invariant being pinned is the package's
    own, not any one machine's setting.
    """
    from claude_launcher import prompt_packs
    from claude_launcher.cflow2 import layers

    mapping = prompt_packs.DEFAULT_ROLE_PACKS
    declared = {
        d.name: (layers.load(d.name, None).meta or {}).get("default_role")
        for d in layers.list_definitions(None) if d.layer == "package" and not d.error
    }
    assert declared.get("oneshot-job-v2")
    for name, role in declared.items():
        if role:
            assert mapping.get(role), f"{name} declares {role!r}, which has no prompt pack"


# -- an ending that answers the end gate (claunch-q4cqy) ------------------------


def _end_gate_run(tmp_path, scope="own"):
    _start(tmp_path, """
        nodes:
          end-decision:
            ask:
              prompt: end?
              otherwise: human
        body: [end-decision]
    """, scope=scope)


def test_an_ending_session_finishes_a_run_standing_at_an_end_gate(tmp_path):
    """A person may answer the round's last question by ending the session.
    The exit pass then leaves what answering ``end`` would have left: the ask
    closed and the run done, not a run stranded at waiting_approval."""
    _end_gate_run(tmp_path)
    assert runtime.status(cwd=str(tmp_path), scope="own")["status"] == "waiting_approval"
    session = FakeSession("own", str(tmp_path))
    session.exited = True
    clock = _clock(FakeManager(session))
    clock.session_exited(session)
    clock.end_sides(now=T0 + 30)
    st = runtime.status(cwd=str(tmp_path), scope="own")
    assert st["status"] == "done"
    state = RunStore(str(tmp_path), "own").load_state()
    assert [rec["status"] for rec in state["asks"].values()] == ["cancelled"]
    assert state["value"]["decision"] == cflow2_clock.EXIT_BY


def test_a_failed_session_leaves_its_end_gate_open(tmp_path):
    """A record that failed (crashed, or its restore was refused for memory)
    was ended by nobody, so the end gate stays open for when it is back
    (2026-11-20: seven runs were finished while their sessions were only
    refused a restore)."""
    _end_gate_run(tmp_path)
    session = FakeSession("own", str(tmp_path))
    session.exited = True
    session.failed_at = "2026-11-20T01:10:00+00:00"
    clock = _clock(FakeManager(session))
    clock.session_exited(session)
    clock.end_sides(now=T0 + 30)
    assert runtime.status(cwd=str(tmp_path), scope="own")["status"] == "waiting_approval"


def test_an_ending_session_leaves_a_question_that_is_not_an_end_gate(tmp_path):
    """Only the end gates are answered by an ending; any other question is
    somebody's real decision and stays open."""
    _start(tmp_path, """
        nodes:
          cost-gate:
            ask:
              prompt: spend?
              otherwise: human
        body: [cost-gate]
    """)
    session = FakeSession("own", str(tmp_path))
    session.exited = True
    clock = _clock(FakeManager(session))
    clock.session_exited(session)
    clock.end_sides(now=T0 + 30)
    assert runtime.status(cwd=str(tmp_path), scope="own")["status"] == "waiting_approval"
