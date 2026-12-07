"""The cflow v2 clock skips a held driver's slot that has nothing to do
(runtime.quiescent) until its files change (2026-10-26: 9 of the 46 live runs
in the directories the clock scans)."""

from __future__ import annotations

import textwrap

import pytest

from claude_launcher.cflow2 import frontend, runtime
from claude_launcher.cflow2.store import RunStore
from claude_launcher.daemon import cflow2_clock

from test_cflow2_clock import FakeManager, FakeSession, _clock  # noqa: E402

T0 = 1_000_000.0

TASK = """
    nodes:
      a: {prompt: A}
    body: a
"""


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)


def _start(cwd, src, scope="s15"):
    chart = frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(src))
    return runtime.start(chart, cwd=str(cwd), scope=scope, caps={}, now=T0)


class HeldManager(FakeManager):
    def __init__(self, *sessions):
        super().__init__(*sessions)
        self.woken = []

    def wake_soon(self, name, *, by="", deliver=""):
        self.woken.append((name, deliver))
        return True


def _neighbour(cwd):
    """A live session in the same directory: the clock scans only the
    directories of live sessions."""
    return FakeSession("k1", str(cwd))


def _held(name, cwd):
    s = FakeSession(name, str(cwd))
    s.exited = True
    s.held_at = "2026-10-26T00:00:00Z"
    return s


def _counting(clock):
    """The slots each pass gave a full tick (a slot is ``s15@<daemon>``)."""
    ticks = []
    original = clock.tick_slot

    def tick_slot(cwd, scope, now, notices, probe_now=False):
        ticks.append(scope.split("@")[0])
        return original(cwd, scope, now, notices, probe_now=probe_now)

    clock.tick_slot = tick_slot
    return ticks


def _quiescent(cwd, src):
    _start(cwd, src)
    return runtime.quiescent(runtime.Run.load(RunStore(str(cwd), "s15"), T0 + 1))


# -- runtime.quiescent ---------------------------------------------------------

def test_a_run_at_an_agents_task_is_quiescent(tmp_path):
    assert _quiescent(tmp_path, TASK)


@pytest.mark.parametrize("body", [
    "body:\n  seq:\n    - wait: {seconds: 30}\n    - a\n",
    "body:\n  seq:\n    - wait: {probe: check, poll: 10}\n    - a\n",
])
def test_a_run_at_a_timed_or_probed_wait_is_not(tmp_path, body):
    assert not _quiescent(tmp_path, "nodes:\n  a: {prompt: A}\n" + body)


def test_a_task_that_declares_a_restart_is_not(tmp_path):
    assert not _quiescent(tmp_path, """
        nodes:
          a: {prompt: A, restart: {linux: "bash tools/restart_live.sh", timeout: 30}}
        body: a
    """)


def test_a_run_with_monitors_is_not(tmp_path):
    assert not _quiescent(tmp_path, """
        nodes:
          a: {prompt: A}
        body: a
        spec:
          monitors:
            m:
              always: "$probe.x == 1"
              probe: {x: "echo 1"}
              every: 60
              on_violation: notify
    """)


WATCHED = """
    collections:
      landing:
        kind: queue
        key: issue
        item: {issue: str}
        status: {values: [requested, landed], initial: requested, settled: [landed]}
        access: {push: [driver, person, daemon], set: [driver, person, daemon]}
        watch: {every: 60, probe: [git, log, "-1"], on: {0: {set: {status: landed}}}}
    nodes:
      a: {prompt: A}
    body: a
"""


def test_a_watched_queue_keeps_the_run_off_only_while_a_record_is_unsettled(tmp_path):
    _start(tmp_path, WATCHED)
    st = RunStore(str(tmp_path), "s15")
    assert runtime.quiescent(runtime.Run.load(st, T0 + 1))
    kw = {"cwd": str(tmp_path), "scope": "s15", "now": T0 + 2}
    runtime.collection_op("push", "landing", principal="person", item={"issue": "x"}, **kw)
    assert not runtime.quiescent(runtime.Run.load(st, T0 + 3))
    runtime.collection_op("set", "landing", principal="person", key="x",
                          fields={"status": "landed"}, **kw)
    assert runtime.quiescent(runtime.Run.load(st, T0 + 4))


# -- a watched queue dates its next check (claunch-lrt95.8.2.1) ---------------

def _push(cwd, issue, now):
    runtime.collection_op("push", "landing", principal="person", item={"issue": issue},
                          cwd=str(cwd), scope="s15", now=now)


def test_a_checked_watched_record_is_quiet_until_its_next_check(tmp_path):
    _start(tmp_path, WATCHED)
    st = RunStore(str(tmp_path), "s15")
    _push(tmp_path, "x", T0 + 2)
    assert runtime.quiet_until(runtime.Run.load(st, T0 + 3)) is None  # never checked
    assert [e["key"] for e in runtime.watch_due(str(tmp_path), "s15", T0 + 10)] == ["x"]
    assert runtime.quiet_until(runtime.Run.load(st, T0 + 11)) == T0 + 10 + 60
    # A second record, checked later: the earlier check is still the bound.
    _push(tmp_path, "y", T0 + 20)
    assert runtime.quiet_until(runtime.Run.load(st, T0 + 21)) is None
    assert [e["key"] for e in runtime.watch_due(str(tmp_path), "s15", T0 + 30)] == ["y"]
    assert runtime.quiet_until(runtime.Run.load(st, T0 + 31)) == T0 + 70
    # Once the earlier record settles, only the later one dates the run.
    runtime.collection_op("set", "landing", principal="person", key="x",
                          fields={"status": "landed"}, cwd=str(tmp_path), scope="s15",
                          now=T0 + 40)
    assert runtime.quiet_until(runtime.Run.load(st, T0 + 41)) == T0 + 90


def test_the_next_check_is_when_watch_due_hands_the_probe_out(tmp_path):
    """The date is the first moment :func:`runtime.watch_due` gives the probe
    again: nothing before it, the probe at it."""
    _start(tmp_path, WATCHED)
    _push(tmp_path, "x", T0 + 2)
    runtime.watch_due(str(tmp_path), "s15", T0 + 10)
    due = runtime.quiet_until(runtime.Run.load(RunStore(str(tmp_path), "s15"), T0 + 11))
    assert runtime.watch_due(str(tmp_path), "s15", due - 0.001) == []
    assert [e["key"] for e in runtime.watch_due(str(tmp_path), "s15", due)] == ["x"]


def _drive_watched(tmp_path, held, skip):
    cwd = tmp_path / ("on" if skip else "off")
    cwd.mkdir()
    _start(cwd, WATCHED)
    _push(cwd, "x", T0 + 0.5)
    asked = []

    def probe(p, c, *a, **kw):
        asked.append(p)
        return (0, "ok") if len(asked) >= 6 else (1, "not yet")

    if held:
        mgr = HeldManager(_held("s15", cwd), _neighbour(cwd))
    else:
        mgr = FakeManager(FakeSession("s15", str(cwd)))
    clock = _clock(mgr, probe_runner=probe)
    if not skip:
        clock._still_quiet = lambda *a: False
    ticks = _counting(clock)
    seen = []
    for t in range(1, 600, 5):
        notices = clock.scan(now=T0 + t)
        state = RunStore(str(cwd), "s15").load_state()
        recs = (state.get("collections") or {}).get("landing", {}).get("items") or []
        seen.append((t, [n[2].split("\n")[0] for n in notices],
                     [(r.get("issue"), r.get("status")) for r in recs], len(asked)))
    return seen, [s for s in ticks if s == "s15"]


@pytest.mark.parametrize("held", [False, True], ids=["live", "held"])
def test_a_skipping_clock_probes_a_watched_queue_on_the_same_pass(tmp_path, held):
    """Skipping a run that waits on a watched queue until its next check
    probes on the same passes as ticking it every pass -- no probe late, none
    extra -- and settles the record on the same pass, with fewer ticks."""
    on, on_ticks = _drive_watched(tmp_path, held, True)
    off, off_ticks = _drive_watched(tmp_path, held, False)
    assert on == off
    assert on[-1][2] == [("x", "landed")], "the record settled"
    assert on[-1][3] == 6
    assert len(on_ticks) < len(off_ticks) / 2


def test_an_open_delegation_is_not(tmp_path):
    _start(tmp_path, TASK)
    r = runtime.Run.load(RunStore(str(tmp_path), "s15"), T0 + 1)
    r.state["delegations"] = {"d1": {"id": "d1", "status": "pending"}}
    assert not runtime.quiescent(r)
    r.state["delegations"]["d1"]["status"] = "returned"
    assert runtime.quiescent(r)


# -- the clock -----------------------------------------------------------------

def test_a_held_drivers_quiescent_slot_is_skipped_until_it_changes(tmp_path):
    _start(tmp_path, TASK)
    clock = _clock(HeldManager(_held("s15", tmp_path), _neighbour(tmp_path)))
    ticks = _counting(clock)
    clock.scan(now=T0 + 1)
    clock.scan(now=T0 + 11)
    clock.scan(now=T0 + 21)
    assert ticks == ["s15"]
    st = RunStore(str(tmp_path), "s15")
    with st.lock():
        st.commit(dict(st.load_state(), marker=1), [])
    clock.scan(now=T0 + 31)
    assert ticks == ["s15", "s15"]


def test_a_skipped_slot_gets_a_full_pass_after_the_recheck(tmp_path):
    _start(tmp_path, TASK)
    clock = _clock(HeldManager(_held("s15", tmp_path), _neighbour(tmp_path)))
    ticks = _counting(clock)
    clock.scan(now=T0 + 1)
    (cwd, scope), = clock._quiet
    after = cflow2_clock._recheck_after(cwd, scope)
    assert cflow2_clock.HELD_RECHECK / 2 <= after <= cflow2_clock.HELD_RECHECK
    clock.scan(now=T0 + after)
    assert ticks == ["s15"]
    clock.scan(now=T0 + 2 + after)
    assert ticks == ["s15", "s15"]


def test_the_recheck_interval_differs_between_slots():
    """Slots noted quiet on one pass do not all come due on the same later
    pass (claunch-lrt95.8.1)."""
    afters = {cflow2_clock._recheck_after("/w", f"s{i}@main") for i in range(50)}
    assert len(afters) > 40
    assert all(cflow2_clock.HELD_RECHECK / 2 <= a <= cflow2_clock.HELD_RECHECK
               for a in afters)


def test_a_live_drivers_quiescent_slot_is_skipped_until_it_changes(tmp_path):
    """A live driver's run at a task moves only through its files or the
    clock's own timers (claunch-1jy63.6, claunch-lrt95.8)."""
    _start(tmp_path, TASK)
    clock = _clock(FakeManager(FakeSession("s15", str(tmp_path))))
    ticks = _counting(clock)
    clock.scan(now=T0 + 1)
    clock.scan(now=T0 + 11)
    assert ticks == ["s15"]
    st = RunStore(str(tmp_path), "s15")
    with st.lock():
        st.commit(dict(st.load_state(), marker=1), [])
    clock.scan(now=T0 + 21)
    assert ticks == ["s15", "s15"]


def test_a_driver_that_is_held_after_a_live_skip_is_ticked_again(tmp_path):
    _start(tmp_path, TASK)
    driver = FakeSession("s15", str(tmp_path))
    clock = _clock(HeldManager(driver, _neighbour(tmp_path)))
    ticks = _counting(clock)
    clock.scan(now=T0 + 1)
    driver.exited, driver.held_at = True, "2026-12-07T00:00:00Z"
    clock.scan(now=T0 + 11)
    assert ticks == ["s15", "s15"]


class _Idle(FakeSession):
    def __init__(self, name, cwd):
        super().__init__(name, cwd)
        self.state = "idle"
        self.notified = []

    def status(self, threshold=None):
        return self.state

    def notify(self, *a, **k):
        self.notified.append(a)
        return True


CHOOSE = """
    nodes:
      a: {prompt: A}
    body:
      seq:
        - choose:
            chooser: agent
            options:
              x: {then: a}
              y: {then: []}
"""


def _drive(tmp_path, monkeypatch, skip, mcp):
    """One clock over a fixed timeline -- a renudge interval, a driver busy
    then idle, an MCP endpoint that goes quiet -- with the quiet skip on or
    off. Returns each pass's notices and cards."""
    monkeypatch.setattr(cflow2_clock, "MCP_LIVENESS_AFTER", 300.0)
    cwd = tmp_path / ("on" if skip else "off")
    cwd.mkdir()
    _start(cwd, CHOOSE)
    driver = _Idle("s15", str(cwd))
    driver.state = "busy"
    clock = _clock(FakeManager(driver), renudge_interval=600.0, mcp_idle=lambda n: mcp[0])
    if not skip:
        clock._still_quiet = lambda *a: False
    ticks = _counting(clock)
    seen = []
    for t in range(0, 2400, 45):
        if t >= 900:
            driver.state = "idle"
        if t >= 1500:
            mcp[0] = 3600.0
        notices = clock.scan(now=T0 + t)
        seen.append((t, [(n[1], n[2].split("\n")[0]) for n in notices], len(driver.notified)))
    return seen, ticks


def test_a_skipping_clock_tells_what_a_ticking_clock_tells_on_the_same_pass(
        tmp_path, monkeypatch):
    """The skip must never move a notice by a pass: the renudge that waited
    for a busy driver, and the MCP card once the endpoint went quiet, land on
    the same pass with the skip as without it -- with fewer ticks."""
    on, on_ticks = _drive(tmp_path, monkeypatch, True, [5.0])
    off, off_ticks = _drive(tmp_path, monkeypatch, False, [5.0])
    assert on == off
    assert any(n for _, n, _ in on)             # a renudge went out
    assert on[-1][2] == 1                       # and one MCP card
    assert len(on_ticks) < len(off_ticks) / 2


def test_a_live_slot_watching_a_lost_child_is_not_skipped(tmp_path):
    _start(tmp_path, TASK)
    clock = _clock(FakeManager(FakeSession("s15", str(tmp_path))))
    ticks = _counting(clock)
    st = RunStore(str(tmp_path), "s15")
    st.receipts_dir.mkdir(parents=True, exist_ok=True)
    import json, time
    (st.receipts_dir / "d1.lost.json").write_text(json.dumps({"since": time.time()}))
    clock.scan(now=T0 + 1)
    clock.scan(now=T0 + 11)
    assert ticks == ["s15", "s15"]


def test_a_driver_that_wakes_is_ticked_again(tmp_path):
    _start(tmp_path, TASK)
    driver = _held("s15", tmp_path)
    clock = _clock(HeldManager(driver, _neighbour(tmp_path)))
    ticks = _counting(clock)
    clock.scan(now=T0 + 1)
    driver.exited, driver.held_at = False, None
    clock.scan(now=T0 + 11)
    assert ticks == ["s15", "s15"]


def test_a_held_wait_still_fires_and_wakes_its_driver(tmp_path):
    _start(tmp_path, """
        nodes:
          a: {prompt: A}
        body:
          seq:
            - wait: {seconds: 30}
            - a
    """)
    mgr = HeldManager(_held("s15", tmp_path), _neighbour(tmp_path))
    clock = _clock(mgr)
    ticks = _counting(clock)
    assert clock.scan(now=T0 + 1) == [] and clock.scan(now=T0 + 11) == []
    assert ticks == ["s15"], "a timer wait is quiet until its deadline"
    notices = clock.scan(now=T0 + 31)
    assert [name for _, name, _ in notices] == ["s15"]
    for cwd, name, text in notices:
        clock._deliver(cwd, name, text)
    assert [name for name, _ in mgr.woken] == ["s15"]


# -- dated quiet: timers, probes, timeout deadlines, calls (claunch-lrt95.8.1) --

def _until(cwd, src):
    _start(cwd, src)
    return runtime.quiet_until(runtime.Run.load(RunStore(str(cwd), "s15"), T0 + 1))


def test_a_timer_wait_is_quiet_until_its_deadline(tmp_path):
    assert _until(tmp_path, "nodes:\n  a: {prompt: A}\n"
                  "body:\n  seq:\n    - wait: {seconds: 30}\n    - a\n") == T0 + 30


def test_a_timeout_block_bounds_a_quiet_task(tmp_path):
    src = """
        nodes:
          a: {prompt: A}
        body:
          timeout: {seconds: 60, do: a}
    """
    assert _until(tmp_path, src) == T0 + 60
    assert not runtime.quiescent(runtime.Run.load(RunStore(str(tmp_path), "s15"), T0 + 1))


def test_a_probed_wait_not_yet_asked_is_not_quiet(tmp_path):
    assert _until(tmp_path, "nodes:\n  a: {prompt: A}\n"
                  "body:\n  seq:\n    - wait: {probe: check, poll: 10}\n    - a\n") is None


TIMED = {
    "timer": "nodes:\n  a: {prompt: A}\nbody:\n  seq:\n    - wait: {seconds: 300}\n    - a\n",
    "probe": ("nodes:\n  a: {prompt: A}\nbody:\n  seq:\n"
              "    - wait: {probe: check, poll: 120, seconds: 3000}\n    - a\n"),
    "timeout": "nodes:\n  a: {prompt: A}\n  b: {prompt: B}\nbody:\n  timeout: {seconds: 400, do: a, else: b}\n",
}


def _drive_timed(tmp_path, src, skip):
    cwd = tmp_path / ("on" if skip else "off")
    cwd.mkdir()
    _start(cwd, src)
    holds = [False]
    asked = []

    def probe(p, c):
        asked.append(p)
        return (0, "ok") if holds[0] else (1, "not yet")

    clock = _clock(FakeManager(FakeSession("s15", str(cwd))), probe_runner=probe)
    if not skip:
        clock._still_quiet = lambda *a: False
    ticks = _counting(clock)
    seen = []
    for t in range(1, 900, 15):
        holds[0] = t >= 500
        notices = clock.scan(now=T0 + t)
        state = RunStore(str(cwd), "s15").load_state()
        active = sorted(i.get("node") for i in (state.get("inst") or {}).values()
                        if i.get("await"))
        seen.append((t, [n[2].split("\n")[0] for n in notices], active, len(asked)))
    return seen, ticks


@pytest.mark.parametrize("kind", sorted(TIMED))
def test_a_skipping_clock_moves_a_dated_run_on_the_same_pass(tmp_path, kind):
    """A timer, a probe's poll and a timeout's deadline fire on the same pass
    with the skip as without it, with fewer ticks."""
    on, on_ticks = _drive_timed(tmp_path, TIMED[kind], True)
    off, off_ticks = _drive_timed(tmp_path, TIMED[kind], False)
    assert on == off
    assert on[0][2] != on[-1][2], "the run moved"
    assert len(on_ticks) < len(off_ticks) / 2


PROC = """
cflow: 2
name: probe
kind: procedure
params:
  target: {type: str, required: true}
returns:
  ok: {}
nodes:
  look: {prompt: "look at ${params.target}"}
body:
  - look
  - {return: ok, value: {}}
"""


def test_a_calling_parent_is_quiet_until_its_callee_changes(tmp_path):
    v2 = tmp_path / ".claunch" / "workflows" / "v2"
    v2.mkdir(parents=True)
    (v2 / "probe.yaml").write_text(PROC, encoding="utf-8")
    _start(tmp_path, """
        nodes:
          work: {prompt: W, calls: [probe]}
        body: work
    """)
    runtime.call("probe", "work", {"target": "x"}, cwd=str(tmp_path), scope="s15", now=T0)
    clock = _clock(FakeManager(FakeSession("s15", str(tmp_path))))
    ticks = []
    original = clock.tick_slot

    def tick_slot(cwd, scope, now, notices, probe_now=False):
        ticks.append("callee" if "~" in scope else "parent")
        return original(cwd, scope, now, notices, probe_now=probe_now)

    clock.tick_slot = tick_slot
    clock.scan(now=T0 + 1)
    clock.scan(now=T0 + 11)
    assert ticks.count("parent") == 1
    callee = RunStore(str(tmp_path), "s15~c1")
    with callee.lock():
        callee.commit(dict(callee.load_state(), marker=1), [])
    clock.scan(now=T0 + 21)
    assert ticks.count("parent") == 2, "a write to the callee gives the parent a full pass"
