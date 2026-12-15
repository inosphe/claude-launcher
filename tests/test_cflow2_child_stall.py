"""claunch-tb1ux: the cflow2 clock tells a run driver's PARENT session once
when the driver has sat idle at the same wait past
``cflow2_child_stall_after`` (``child-stalled``).

The re-nudge (``_renudge_once``) tells the driver itself; a milestone
scheduler waiting on that driver heard nothing. The time counts from when the
driver went idle at the wait, so a busy driver is never reported; a wait gets
one notice; a task that waits on a call it opened is not the wait (the
callee's slot is); a standby task, a parentless driver and an issue labelled
``decision-wait`` / ``hold`` are left alone. A restart is simulated by
building a second clock on the same store file.
"""

from __future__ import annotations

import json
import textwrap
import time
from types import SimpleNamespace

import pytest

from claude_launcher import milestone
from claude_launcher.cflow2 import executors, frontend, runtime
from claude_launcher.daemon import cflow2_clock

T0 = float(int(time.time()))
AFTER = 1200.0

TASK_RUN = """
    inputs:
      issue: {type: string}
    nodes:
      a: {prompt: A}
      b: {prompt: B}
    body:
      - a
      - b
"""

STANDBY_RUN = """
    nodes:
      listen: {prompt: wait for events, standby: true}
    body:
      - listen
"""

PROC = """
cflow: 2
name: probe
kind: procedure
params:
  issue: {type: str, required: true}
returns:
  ok: {}
nodes:
  look: {prompt: "look at ${params.issue}"}
body:
  - look
  - {return: ok, value: {}}
"""


class Driver:
    def __init__(self, name, cwd, status="idle", parent="", quiet=None):
        self.sdef = SimpleNamespace(name=name, cwd=cwd, parent=parent)
        self.exited = False
        self.delivered = []
        self._status = status
        self._quiet = quiet

    def queue_delivery(self, text):
        self.delivered.append(text)
        return True

    def status(self, threshold=None):
        return self._status

    def quiet_for(self, now=None):
        if self._quiet is None:
            raise AttributeError("quiet_for")
        return self._quiet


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


def _start(cwd, src, scope="w1", now=T0, inputs=None):
    chart = frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(src))
    return runtime.start(chart, cwd=str(cwd), scope=scope, caps={}, now=now,
                         inputs=inputs)


def _clock(cwd, store=None, child=None, labels=None, **kw):
    child = child or Driver("w1", str(cwd), parent="boss")
    boss = Driver("boss", str(cwd))
    kw.setdefault("probe_runner", None)
    kw.setdefault("threaded", False)
    kw.setdefault("renudge_interval", 0.0)        # the driver's own re-nudge off
    kw.setdefault("child_stall_after", AFTER)
    seen = []

    def read_labels(cwd_, issue):
        seen.append(issue)
        return list((labels or {}).get(issue, []))

    clock = cflow2_clock.Cflow2Clock(Manager(child, boss), poll=5,
                                     renudge_store=store, stall_labels=read_labels, **kw)
    clock.label_reads = seen
    return clock


def _to(notices, name):
    return [text for _cwd, who, text in notices if who == name]


def test_an_idle_driver_past_the_threshold_tells_its_parent_once(tmp_path):
    _start(tmp_path, TASK_RUN)
    clock = _clock(tmp_path)
    assert _to(clock.scan(now=T0), "boss") == []            # idle starts here
    assert _to(clock.scan(now=T0 + AFTER - 1), "boss") == []
    told = _to(clock.scan(now=T0 + AFTER), "boss")
    assert len(told) == 1
    text = told[0]
    assert "event: child-stalled" in text
    assert "session: w1" in text and "wait: a" in text
    assert "restarted: false" in text and "nudged_at: none" in text
    assert _to(clock.scan(now=T0 + 10 * AFTER), "boss") == []   # one per wait


def test_a_busy_pass_starts_the_count_over(tmp_path):
    _start(tmp_path, TASK_RUN)
    child = Driver("w1", str(tmp_path), parent="boss")
    clock = _clock(tmp_path, child=child)
    clock.scan(now=T0)
    child._status = "busy"
    assert _to(clock.scan(now=T0 + 1000), "boss") == []
    child._status = "idle"
    clock.scan(now=T0 + 1100)                                # idle again from here
    assert _to(clock.scan(now=T0 + 1100 + AFTER - 1), "boss") == []
    assert len(_to(clock.scan(now=T0 + 1100 + AFTER), "boss")) == 1


def test_a_new_wait_earns_its_own_notice(tmp_path):
    _start(tmp_path, TASK_RUN)
    clock = _clock(tmp_path)
    clock.scan(now=T0)
    assert len(_to(clock.scan(now=T0 + AFTER), "boss")) == 1
    runtime.report("a", "ok", {}, cwd=str(tmp_path), scope="w1", now=T0 + AFTER + 5)
    assert _to(clock.scan(now=T0 + AFTER + 10), "boss") == []
    told = _to(clock.scan(now=T0 + 2 * AFTER + 10), "boss")
    assert len(told) == 1 and "wait: b" in told[0]


def test_a_restart_measures_on_and_does_not_retell(tmp_path):
    store = tmp_path / "home" / cflow2_clock.RENUDGE_STORE
    _start(tmp_path, TASK_RUN)
    first = _clock(tmp_path, store)
    first.scan(now=T0)
    first.scan(now=T0 + 600)
    assert store.is_file()
    doc = json.loads(store.read_text(encoding="utf-8"))
    (stall,) = [s["stall"] for s in doc["slots"].values() if s.get("stall")]
    assert stall["since"] == T0 and stall["told"] is False
    # the daemon restarts: the new incarnation's quiet_for is short, so the
    # stored idle start is the earlier one and is kept
    second = _clock(tmp_path, store,
                    child=Driver("w1", str(tmp_path), parent="boss", quiet=5.0))
    told = _to(second.scan(now=T0 + AFTER), "boss")
    assert len(told) == 1 and "restarted: true" in told[0]
    third = _clock(tmp_path, store)
    assert _to(third.scan(now=T0 + 5 * AFTER), "boss") == []    # told stays told


def test_after_a_restart_quiet_for_reaching_further_back_wins(tmp_path):
    store = tmp_path / cflow2_clock.RENUDGE_STORE
    _start(tmp_path, TASK_RUN)
    first = _clock(tmp_path, store)
    first.scan(now=T0 + 600)                                  # stored start T0+600
    second = _clock(tmp_path, store,
                    child=Driver("w1", str(tmp_path), parent="boss", quiet=1500.0))
    # quiet since T0+700-1500 = T0-800: earlier than the stored T0+600
    assert len(_to(second.scan(now=T0 + 700), "boss")) == 1


def test_a_standby_task_is_never_reported(tmp_path):
    _start(tmp_path, STANDBY_RUN)
    clock = _clock(tmp_path)
    clock.scan(now=T0)
    assert _to(clock.scan(now=T0 + 10 * AFTER), "boss") == []


def test_a_driver_without_a_parent_is_left_alone(tmp_path):
    _start(tmp_path, TASK_RUN)
    clock = _clock(tmp_path, child=Driver("w1", str(tmp_path)))
    clock.scan(now=T0)
    assert clock.scan(now=T0 + 10 * AFTER) == []


@pytest.mark.parametrize("label", [milestone.LABEL_DECISION, milestone.LABEL_HOLD])
def test_an_issue_under_decision_wait_or_hold_is_not_reported(tmp_path, label):
    _start(tmp_path, TASK_RUN, inputs={"issue": "m-1.2"})
    clock = _clock(tmp_path, labels={"m-1.2": [label, "scope"]})
    clock.scan(now=T0)
    assert _to(clock.scan(now=T0 + AFTER), "boss") == []
    assert _to(clock.scan(now=T0 + 3 * AFTER), "boss") == []
    assert clock.label_reads == ["m-1.2"]                     # read once, right before


def test_an_issue_with_other_labels_is_reported_with_its_id(tmp_path):
    _start(tmp_path, TASK_RUN, inputs={"issue": "m-1.2"})
    clock = _clock(tmp_path, labels={"m-1.2": ["scope"]})
    clock.scan(now=T0)
    told = _to(clock.scan(now=T0 + AFTER), "boss")
    assert len(told) == 1 and "issue: m-1.2" in told[0]


def test_the_label_names_are_milestones():
    assert cflow2_clock.LABEL_DECISION_WAIT == milestone.LABEL_DECISION
    assert cflow2_clock.LABEL_HOLD == milestone.LABEL_HOLD


def test_off_by_config_or_zero(tmp_path):
    _start(tmp_path, TASK_RUN)
    clock = _clock(tmp_path, child_stall_after=0.0)
    clock.scan(now=T0)
    assert _to(clock.scan(now=T0 + 10 * AFTER), "boss") == []


def test_the_callee_slot_is_reported_and_the_calling_slot_is_not(tmp_path):
    """The worker's main run waits on the scope run it called: that slot
    counts 0, the callee slot (``w1~c1``) where the task stands counts 1."""
    v2 = tmp_path / ".claunch" / "workflows" / "v2"
    v2.mkdir(parents=True)
    (v2 / "probe.yaml").write_text(PROC, encoding="utf-8")
    _start(tmp_path, """
        inputs:
          issue: {type: string}
        nodes:
          scope: {prompt: S, calls: [probe]}
        body: scope
    """, inputs={"issue": "m-1.2"})
    called = runtime.call("probe", "scope", {"issue": "m-1.3"},
                          cwd=str(tmp_path), scope="w1", now=T0)
    callee = called["called"]["scope"]
    clock = _clock(tmp_path)
    clock.scan(now=T0)
    notices = clock.scan(now=T0 + AFTER)
    told = _to(notices, "boss")
    assert len(told) == 1
    assert f"run: {callee} " in told[0] and "wait: look" in told[0]
    assert "issue: m-1.3" in told[0]
    assert [n for n in told if "run: w1 " in n] == []
    assert clock.label_reads == ["m-1.3"]


def test_stall_identity_leaves_out_a_task_that_calls():
    payload = {"tasks": [{"instance": "scope@3"}, {"instance": "x@4"}],
               "calls": [{"instance": "scope@3", "status": runtime.CALL_OPEN},
                         {"instance": "x@4", "status": "returned"}]}
    assert cflow2_clock._stall_identity(payload) == ("x@4",)


def test_the_notice_reaches_the_parent_terminal(tmp_path):
    """The notice is delivered like any clock notice: ``queue_delivery`` on
    the parent session (the same door ``/api/milestone/wake`` uses)."""
    _start(tmp_path, TASK_RUN)
    clock = _clock(tmp_path)
    clock.scan(now=T0)
    for cwd, name, text in clock.scan(now=T0 + AFTER):
        clock._deliver(cwd, name, text)
    boss = clock.manager.get("boss")
    assert len(boss.delivered) == 1 and "event: child-stalled" in boss.delivered[0]
    assert clock.manager.get("w1").delivered == []


@pytest.mark.parametrize("state", ["job", "waiting"])
def test_a_child_running_a_job_or_waiting_is_not_reported(tmp_path, monkeypatch, state):
    """claunch-hco3e acceptance 3: the state summary says the child holds a
    window grant or waits on a declared target, so its quiet terminal is the
    wait and the parent is not told."""
    from claude_launcher.daemon import session_state

    cache = session_state.Cache()
    cache.put("w1", {"state": state, "on": None})
    monkeypatch.setattr(session_state, "latest", cache)
    _start(tmp_path, TASK_RUN)
    clock = _clock(tmp_path)
    clock.scan(now=T0)
    assert _to(clock.scan(now=T0 + 10 * AFTER), "boss") == []
    cache.put("w1", {"state": "stalled", "on": None})
    clock.scan(now=T0 + 10 * AFTER + 1)
    assert len(_to(clock.scan(now=T0 + 12 * AFTER), "boss")) == 1
