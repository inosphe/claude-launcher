"""claunch-1uvx5.11: a plan decision wakes the clock, and the run's plan wait
is measured at once.

A plan wait polls ``claunch gate plan-waiting`` every 30 seconds, and nothing
about a decision saved in the plan pane reached the clock: the user picked an
option in the dashboard and the run sat out the rest of the poll (plan-wait
p50 6 s but p90 42 s on 168 waits after 2026-11-27). The fix is the decision
saved -> the clock measures that one wait now:

* the save itself stays cheap -- the handler records the slot and sets the
  loop's event, a pass never runs in the request (:meth:`Cflow2Clock.request_pass`);
* wakes that land while a pass runs collapse into one more pass;
* only the plan wait is forced -- every other probe keeps its interval, and
  another run's plan wait is not measured early either;
* with nobody asking, the wait keeps its ``poll`` interval.
"""

from __future__ import annotations

import asyncio
import math
import textwrap
import time
from types import SimpleNamespace

import pytest

from claude_launcher.cflow2 import executors, frontend, runtime
from claude_launcher.daemon import cflow2_clock


T0 = 1_000_000.0

PLAN_WAIT = """
    nodes:
      a: {prompt: A}
    body:
      seq:
        - wait: {probe: "claunch gate plan-waiting --scope start", poll: 30}
        - a
"""


class FakeSession:
    def __init__(self, name, cwd, exited=False):
        self.sdef = SimpleNamespace(name=name, cwd=cwd)
        self.exited = exited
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
    executors.clear_heartbeat()


def _start(cwd, scope="own", now=T0, driver=None):
    chart = frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(PLAN_WAIT))
    return runtime.start(chart, cwd=str(cwd), scope=scope, caps={}, now=now, driver=driver)


def _clock(manager, **kw):
    kw.setdefault("probe_runner", None)
    kw.setdefault("threaded", False)
    return cflow2_clock.Cflow2Clock(manager, poll=5, **kw)


def _tasks(cwd, scope="own"):
    return [t["label"] for t in runtime.status(cwd=str(cwd), scope=scope, tick=False)["tasks"]]


# -- the runtime half: probe_now measures the plan wait at once -------------------


def test_probe_now_measures_the_plan_wait_without_waiting_for_the_poll(tmp_path):
    _start(tmp_path)
    asked = []

    def probe(cmd, cwd):
        asked.append(cmd)
        return (1, "not yet") if len(asked) == 1 else (0, "open")

    runtime.wait_tick(T0 + 1, probe, cwd=str(tmp_path), scope="own")
    assert len(asked) == 1 and _tasks(tmp_path) == []      # first poll: still waiting
    runtime.wait_tick(T0 + 2, probe, cwd=str(tmp_path), scope="own")
    assert len(asked) == 1                                  # 30 s have not passed

    payload = runtime.wait_tick(T0 + 3, probe, cwd=str(tmp_path), scope="own", probe_now=True)
    assert len(asked) == 2, "the decision asked for the wait to be measured now"
    assert payload["ticked"] == 1
    assert _tasks(tmp_path) == ["a"], "the answer in hand moved the run past the wait"


def test_probe_now_forces_only_the_plan_wait(tmp_path):
    """Two waits stand side by side: the decision re-measures the plan-wait
    and leaves the other one at its interval -- nothing about a plan decision
    is what that probe measures."""
    chart = frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent("""
        body:
          concurrent:
            branches:
              x:
                - wait: {probe: "check plan", poll: 30}
              y:
                - wait: {probe: "claunch gate plan-waiting --scope start", poll: 30}
    """))
    runtime.start(chart, cwd=str(tmp_path), scope="own", caps={}, now=T0)
    asked = []

    def probe(cmd, cwd):
        asked.append(cmd)
        return (1, "not yet")

    runtime.wait_tick(T0 + 1, probe, cwd=str(tmp_path), scope="own")
    assert sorted(asked) == ["check plan", "claunch gate plan-waiting --scope start"]

    asked.clear()
    runtime.wait_tick(T0 + 2, probe, cwd=str(tmp_path), scope="own", probe_now=True)
    assert asked == ["claunch gate plan-waiting --scope start"]


# -- the clock half: a request is measured now, and nobody else's ------------------


def test_a_request_measures_that_slot_s_plan_wait_at_once(tmp_path):
    _start(tmp_path)
    answers = [(1, "not yet"), (0, "open")]
    asked = []

    def probe(cmd, cwd):
        asked.append(cmd)
        return answers[len(asked) - 1] if len(asked) <= len(answers) else (1, "not yet")

    mgr = FakeManager(FakeSession("own", str(tmp_path)))
    clock = _clock(mgr, probe_runner=probe)
    clock.scan(now=T0 + 1)
    assert len(asked) == 1 and _tasks(tmp_path) == []

    assert clock.request_pass("own") is True
    clock.scan(now=T0 + 2)
    assert len(asked) == 2, "the request measured the wait before its poll was due"
    assert _tasks(tmp_path) == ["a"]


def test_a_request_for_one_run_does_not_measure_another(tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    one.mkdir()
    two.mkdir()
    _start(one, scope="own")
    _start(two, scope="other")
    asked = []

    def probe(cmd, cwd):
        asked.append(str(cwd))
        return (1, "not yet")

    mgr = FakeManager(FakeSession("own", str(one)), FakeSession("other", str(two)))
    clock = _clock(mgr, probe_runner=probe)
    clock.scan(now=T0 + 1)
    assert sorted(asked) == sorted([str(one), str(two)])

    asked.clear()
    clock.request_pass("own")
    clock.scan(now=T0 + 2)
    assert asked == [str(one)], "the other run's plan wait keeps its interval"


def test_without_a_request_the_wait_keeps_its_poll_interval(tmp_path):
    _start(tmp_path)
    asked = []

    def probe(cmd, cwd):
        asked.append(cmd)
        return (1, "not yet")

    mgr = FakeManager(FakeSession("own", str(tmp_path)))
    clock = _clock(mgr, probe_runner=probe)
    clock.scan(now=T0 + 1)
    clock.scan(now=T0 + 2)
    assert len(asked) == 1
    clock.scan(now=T0 + 31)
    assert len(asked) == 2, "the interval is what asks the probe again"


def test_a_request_for_an_unknown_session_is_refused(tmp_path):
    mgr = FakeManager(FakeSession("own", str(tmp_path)))
    clock = _clock(mgr)
    assert clock.request_pass("nobody") is False
    with clock._lock:
        assert clock._recheck == set()


def test_a_request_drops_a_quiet_note_so_a_held_slot_is_ticked(tmp_path):
    """A held driver's slot a full pass found quiescent is skipped as quiet
    (10 minutes). The plan decision is what would have moved it, so the slot a
    request names is not skipped -- the note is dropped and the pass ticks it.
    """
    from claude_launcher.cflow2 import store as cstore
    from claude_launcher.daemon.cflow2_clock import _slot_files

    cwd = str(tmp_path.resolve())
    _start(tmp_path)
    asked = []

    def probe(cmd, cwd_):
        asked.append(cmd)
        return (1, "not yet")

    held = FakeSession("own", str(tmp_path), exited=True)
    held.held_at = time.time()                     # the driver is held: quiet applies
    mgr = FakeManager(held)
    clock = _clock(mgr, probe_runner=probe)
    scope = cstore.list_scopes(cwd)[0]
    # A held session's directory stays in the scan set only because it was
    # announced (the daemon keeps the slot the run stands in).
    clock.extra_cwds.add(cwd)
    files = _slot_files(cwd, scope)

    clock._quiet[(cwd, scope)] = (files, time.time(), "held", "own", math.inf, ())
    clock.scan(now=T0 + 1)
    assert asked == [], "the quiet note is what skips a held slot"

    clock._quiet[(cwd, scope)] = (files, time.time(), "held", "own", math.inf, ())
    clock.request_pass("own")
    clock.scan(now=T0 + 2)
    assert asked == ["claunch gate plan-waiting --scope start"]
    # The pass noted the slot again, dated to the wait's next poll
    # (claunch-lrt95.8.1) instead of the request's stale note.
    assert clock._quiet[(cwd, scope)][4] == T0 + 2 + 30


# -- coalescing: wakes during a pass leave one more pass ---------------------------


def test_wakes_during_a_pass_collapse_into_one_more_pass(tmp_path):
    mgr = FakeManager(FakeSession("own", str(tmp_path)))
    clock = _clock(mgr)
    passes = []

    def scan(now=None):
        passes.append(now)
        if len(passes) == 1:
            # A burst of saves while the pass runs (a user picking several
            # decisions in a row): each records the slot and sets the event.
            for _ in range(3):
                assert clock.request_pass("own") is True
        return []

    clock.scan = scan

    async def go():
        clock.start()
        try:
            clock._wake_up()                     # the first pass
            for _ in range(500):
                if len(passes) >= 2:
                    break
                await asyncio.sleep(0.01)
            assert len(passes) == 2, f"one extra pass, not {len(passes) - 1}"
            await asyncio.sleep(0.2)             # poll is 5 s: nothing else fires
            assert len(passes) == 2
        finally:
            await clock.shutdown()

    asyncio.run(go())
