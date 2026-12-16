"""claunch-0d6c2 (was claunch-tb1ux): the cflow2 clock no longer tells a
driver's parent itself. It publishes the run wait a driver sits at -- its
position, issue and how long the driver has been idle there -- into
``session_state`` (``on: run:<wait>``); the one default implementation in
``session_state`` judges the stall and sends one notice per wait.

The wait is :func:`cflow2_clock._stall_identity` (a task that waits on a call
it opened is measured at the callee's slot, not the calling one); a busy
driver starts the count over; a standby task is never a wait; a restart
measures on from the stored start and keeps the driver's own quiet time when
that reaches further back.
"""

from __future__ import annotations

import json
import textwrap
import time
from types import SimpleNamespace

import pytest

from claude_launcher import milestone
from claude_launcher.cflow2 import executors, frontend, runtime
from claude_launcher.daemon import cflow2_clock, session_state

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
    session_state._run_waits.clear()
    yield
    executors.register(None)
    session_state._run_waits.clear()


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

    def read_labels(cwd_, issue):
        return list((labels or {}).get(issue, []))

    clock = cflow2_clock.Cflow2Clock(Manager(child, boss), poll=5,
                                     renudge_store=store, stall_labels=read_labels, **kw)
    return clock


def _published(name="w1"):
    return session_state.run_wait(name, ttl=1e9)


def test_an_idle_driver_publishes_its_run_wait_and_elapsed(tmp_path):
    _start(tmp_path, TASK_RUN, inputs={"issue": "m-1.2"})
    clock = _clock(tmp_path)
    assert clock.scan(now=T0) == []                          # idle starts here
    rw = _published()
    assert rw["scope"].startswith("w1") and rw["wait_names"] == ["a"]
    assert rw["idle_for"] == 0.0
    assert rw["issue"] == "m-1.2" and rw["restarted"] is False
    clock.scan(now=T0 + AFTER - 1)
    assert _published()["idle_for"] == pytest.approx(AFTER - 1)
    clock.scan(now=T0 + AFTER)
    assert _published()["idle_for"] == pytest.approx(AFTER)
    # the clock sends no notice of its own (the one implementation does)
    assert clock.manager.get("boss").delivered == []


def test_a_busy_pass_starts_the_count_over(tmp_path):
    _start(tmp_path, TASK_RUN)
    child = Driver("w1", str(tmp_path), parent="boss")
    clock = _clock(tmp_path, child=child)
    clock.scan(now=T0)
    child._status = "busy"
    clock.scan(now=T0 + 1000)
    assert _published()["idle_for"] == 0.0
    child._status = "idle"
    clock.scan(now=T0 + 1100)                                # idle again from here
    clock.scan(now=T0 + 1100 + AFTER - 1)
    assert _published()["idle_for"] == pytest.approx(AFTER - 1)
    clock.scan(now=T0 + 1100 + AFTER)
    assert _published()["idle_for"] == pytest.approx(AFTER)


def test_a_new_wait_publishes_the_new_wait(tmp_path):
    _start(tmp_path, TASK_RUN)
    clock = _clock(tmp_path)
    clock.scan(now=T0)
    clock.scan(now=T0 + AFTER)
    assert _published()["wait_names"] == ["a"]
    runtime.report("a", "ok", {}, cwd=str(tmp_path), scope="w1", now=T0 + AFTER + 5)
    clock.scan(now=T0 + AFTER + 10)
    assert _published()["wait_names"] == ["b"]
    assert _published()["idle_for"] == 0.0


def test_a_restart_measures_on(tmp_path):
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
    second.scan(now=T0 + AFTER)
    rw = _published()
    assert rw["restarted"] is True and rw["idle_for"] == pytest.approx(AFTER)


def test_after_a_restart_quiet_for_reaching_further_back_wins(tmp_path):
    store = tmp_path / cflow2_clock.RENUDGE_STORE
    _start(tmp_path, TASK_RUN)
    first = _clock(tmp_path, store)
    first.scan(now=T0 + 600)                                  # stored start T0+600
    second = _clock(tmp_path, store,
                    child=Driver("w1", str(tmp_path), parent="boss", quiet=1500.0))
    # quiet since T0+700-1500 = T0-800: earlier than the stored T0+600
    second.scan(now=T0 + 700)
    assert _published()["idle_for"] == pytest.approx(1500.0)


def test_a_standby_task_is_never_published(tmp_path):
    _start(tmp_path, STANDBY_RUN)
    clock = _clock(tmp_path)
    clock.scan(now=T0)
    assert clock.scan(now=T0 + 10 * AFTER) == []
    assert _published() is None


def test_a_driver_without_a_parent_publishes_nothing_to_the_parent(tmp_path):
    _start(tmp_path, TASK_RUN)
    clock = _clock(tmp_path, child=Driver("w1", str(tmp_path)))
    clock.scan(now=T0)
    assert clock.scan(now=T0 + 10 * AFTER) == []
    assert clock.manager.get("w1").delivered == []


def test_the_label_names_are_milestones():
    assert cflow2_clock.LABEL_DECISION_WAIT == milestone.LABEL_DECISION
    assert cflow2_clock.LABEL_HOLD == milestone.LABEL_HOLD


def test_the_callee_slot_is_published_and_the_calling_slot_is_not(tmp_path):
    """The worker's main run waits on the scope run it called: that slot
    publishes nothing; the callee slot (``w1~c1``) where the task stands
    publishes the wait, its issue and the elapsed time."""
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
    clock.scan(now=T0 + AFTER)
    rw = _published()
    assert rw["scope"] == callee and rw["wait_names"] == ["look"]
    assert rw["issue"] == "m-1.3" and rw["idle_for"] == pytest.approx(AFTER)
    assert clock.manager.get("boss").delivered == []


def test_stall_identity_leaves_out_a_task_that_calls():
    payload = {"tasks": [{"instance": "scope@3"}, {"instance": "x@4"}],
               "calls": [{"instance": "scope@3", "status": runtime.CALL_OPEN},
                         {"instance": "x@4", "status": "returned"}]}
    assert cflow2_clock._stall_identity(payload) == ("x@4",)


def test_a_finished_run_clears_the_published_wait(tmp_path):
    _start(tmp_path, TASK_RUN)
    clock = _clock(tmp_path)
    clock.scan(now=T0)
    assert _published() is not None
    runtime.report("a", "ok", {}, cwd=str(tmp_path), scope="w1", now=T0 + 1)
    runtime.report("b", "ok", {}, cwd=str(tmp_path), scope="w1", now=T0 + 2)
    clock.scan(now=T0 + 3)
    assert _published() is None


@pytest.mark.parametrize("state", ["job", "waiting"])
def test_a_child_running_a_job_or_waiting_starts_the_count_over(tmp_path, monkeypatch, state):
    """claunch-hco3e acceptance 3: the state summary says the child holds a
    window grant or waits on a declared target, so its quiet terminal is the
    wait -- the elapsed time restarts at 0."""
    cache = session_state.Cache()
    cache.put("w1", {"state": state, "on": None})
    monkeypatch.setattr(session_state, "latest", cache)
    _start(tmp_path, TASK_RUN)
    clock = _clock(tmp_path)
    clock.scan(now=T0)
    clock.scan(now=T0 + 10 * AFTER)
    assert _published()["idle_for"] == 0.0


def test_window_reclaimed_restarts_the_same_waits_clock(tmp_path):
    # claunch-0d6c2 (sched th-e8db67 m-33bc4b39): a window-reclaimed signal
    # restarts the stalled clock of the same wait -- the same event is not
    # told twice at once.
    _start(tmp_path, TASK_RUN)
    clock = _clock(tmp_path)
    clock.scan(now=T0)
    clock.scan(now=T0 + AFTER)
    assert _published()["idle_for"] == pytest.approx(AFTER)
    session_state.request_run_wait_reset("w1")
    clock.scan(now=T0 + AFTER + 10)
    rw = _published()
    assert rw["idle_for"] == 0.0 and rw["restarted"] is False
    clock.scan(now=T0 + AFTER + 10 + AFTER - 1)
    assert _published()["idle_for"] == pytest.approx(AFTER - 1)
