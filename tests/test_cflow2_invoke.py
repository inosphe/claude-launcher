"""cflow v2 ``invoke`` / ``await`` (docs/cflow-v2.md 2.17, claunch-az237.11.1):
the engine calling a procedure itself, synchronously or with an ``async``
handle its block awaits; the fork pool ``quick_fork:<session>`` (DECISION
A); a callee failure passed on as an empty ``ok`` shown on the rail and as a
notification (DECISION C); and the compile checks on handles."""

from __future__ import annotations

import textwrap
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_launcher import store
from claude_launcher.cflow2 import frontend, runtime
from claude_launcher.cflow2.store import RunStore
from claude_launcher.daemon import cflow2_clock, cflow2_exec, cflow2_web

T0 = 1_000_000.0

PROBE = """
cflow: 2
name: probe
kind: procedure
forkable: true
params:
  target: {type: str, required: true}
returns:
  ok: {found: str}
nodes:
  look: {prompt: "look at ${params.target}", returns: {ok: {found: str}}}
body:
  - look
  - {return: ok, value: {found: "$result.look.value.found"}}
"""

# fails on entry, never forks
BAD = """
cflow: 2
name: bad
kind: procedure
body:
  - {return: fail, value: {reason: nope}}
"""

# forkable, fails after its task
BROKE = """
cflow: 2
name: broke
kind: procedure
forkable: true
nodes:
  t: {prompt: T}
body:
  - t
  - {return: fail, value: {reason: broke after t}}
"""

# a forkable procedure that itself invokes probe (the fork copy's own call)
OUTER = """
cflow: 2
name: outer
kind: procedure
forkable: true
body:
  - {invoke: {procedure: probe, with: {target: inner}, bind: got}}
  - {return: ok, value: {}}
"""

PROCS = {"probe": PROBE, "bad": BAD, "broke": BROKE, "outer": OUTER}


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)
    v2 = tmp_path / "proj" / ".claunch" / "workflows" / "v2"
    v2.mkdir(parents=True)
    for name, text in PROCS.items():
        (v2 / f"{name}.yaml").write_text(textwrap.dedent(text), encoding="utf-8")


def _cwd(tmp_path):
    return str(tmp_path / "proj")


def _start(tmp_path, text):
    chart = frontend.compile_text(textwrap.dedent(text))
    return runtime.start(chart, cwd=_cwd(tmp_path), scope="w1", caps={}, driver="w1", now=T0)


def _status(tmp_path, scope="w1", now=T0):
    return runtime.status(cwd=_cwd(tmp_path), scope=scope, now=now, tick=False)


def _state(tmp_path, scope="w1"):
    return RunStore(_cwd(tmp_path), scope).load_state()


def _labels(st):
    return [t["label"].rsplit("/", 1)[-1] for t in st["tasks"]]


def _calls(tmp_path):
    return _state(tmp_path).get("calls") or {}


def _finish(tmp_path, cid, found="F", now=T0):
    """The callee of ``cid`` reports its ``look`` task (probe)."""
    scope = _calls(tmp_path)[cid]["nested"]["scope"]
    runtime.report("look", "ok", {"found": found}, cwd=_cwd(tmp_path), scope=scope, now=now)


def _journal(tmp_path, event):
    return [e for e in RunStore(_cwd(tmp_path), "w1").journal() if e["event"] == event]


# -- synchronous invoke --------------------------------------------------------


def test_a_sync_invoke_waits_and_ends_with_the_callee_value(tmp_path):
    _start(tmp_path, """
    cflow: 2
    name: m
    nodes:
      after: {prompt: A}
    body:
      - {invoke: {procedure: probe, with: {target: x}, mode: inline, bind: got}}
      - after
    """)
    st = _status(tmp_path)
    assert _labels(st) == [] and [w["kind"] for w in st["waits"]] == ["invoke"]
    (call,) = st["calls"]
    assert call["by"] == "engine" and call["mode"] == "inline"
    _finish(tmp_path, call["id"], "X")
    assert _labels(_status(tmp_path)) == ["after"]
    assert _state(tmp_path)["data"]["got"] == {"found": "X"}


def test_a_callee_failure_goes_on_as_an_empty_ok_and_stays_visible(tmp_path):
    """DECISION C: ``fail: value`` keeps the run going, and the failure is
    on the session rail (subprocs) after the call ended."""
    _start(tmp_path, """
    cflow: 2
    name: m
    nodes:
      after: {prompt: A}
    body:
      - {invoke: {procedure: bad, bind: b}}
      - after
    """)
    assert _labels(_status(tmp_path)) == ["after"]
    state = _state(tmp_path)
    assert state["data"]["b"] == {"ok": False, "reason": "nope"}
    (sub,) = cflow2_web.rail_subprocs(state)
    assert sub["procedure"] == "bad" and sub["masked_fail"]["reason"] == "nope"
    assert sub["masked_fail"]["outcome"] == "fail"
    (call,) = cflow2_web.calls(state)
    assert call["masked_fail"]["reason"] == "nope"


def test_fail_raise_passes_the_outcome_on(tmp_path):
    _start(tmp_path, """
    cflow: 2
    name: m
    nodes:
      after: {prompt: A}
    body:
      - {invoke: {procedure: bad, fail: raise}}
      - after
    """)
    state = _state(tmp_path)
    assert state["status"] in runtime.FINISHED_STATUSES and state.get("outcome") == "fail"
    assert runtime.masked_failures(state) == []


def test_an_unknown_procedure_is_a_masked_failure_too(tmp_path):
    _start(tmp_path, """
    cflow: 2
    name: m
    nodes:
      after: {prompt: A}
    body:
      - {invoke: {procedure: nowhere, bind: b}}
      - after
    """)
    state = _state(tmp_path)
    assert _labels(_status(tmp_path)) == ["after"]
    assert state["data"]["b"]["ok"] is False and "nowhere" in state["data"]["b"]["reason"]
    (sub,) = cflow2_web.rail_subprocs(state)
    assert sub["status"] == "refused" and "nowhere" in sub["masked_fail"]["reason"]


# -- async + await, inline -------------------------------------------------------

ASYNC2 = """
cflow: 2
name: m
nodes:
  after: {prompt: A}
body:
  - {invoke: {procedure: probe, with: {target: x}, async: h1, bind: r1, mode: inline}}
  - {invoke: {procedure: probe, with: {target: y}, async: h2, bind: r2, mode: inline}}
  - {await: {of: [h1, h2], bind: both}}
  - after
"""


def test_inline_async_runs_first_and_the_await_passes_through(tmp_path):
    """An async invoke that runs inline is a synchronous one: its node ends
    after the callee, and the await finds its handles settled."""
    _start(tmp_path, ASYNC2)
    (c1,) = _status(tmp_path)["calls"]
    _finish(tmp_path, c1["id"], "X")
    c2 = [c for c in _status(tmp_path)["calls"] if c["id"] != c1["id"]][0]
    _finish(tmp_path, c2["id"], "Y")
    assert _labels(_status(tmp_path)) == ["after"]
    data = _state(tmp_path)["data"]
    assert data["r1"] == {"found": "X"} and data["r2"] == {"found": "Y"}
    assert data["both"]["h1"] == {"outcome": "ok", "value": {"found": "X"}}
    assert data["both"]["h2"]["value"] == {"found": "Y"}


# -- the clock: forks, the pool, notifications ---------------------------------------


class FakeSession:
    def __init__(self, name, cwd, quick_fork_of=None):
        self.sdef = SimpleNamespace(name=name, cwd=cwd, quick_fork_of=quick_fork_of)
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


def _clock(tmp_path, monkeypatch, *, harness_ok=True, queue_max=None,
           callee_max=None, kill_child=None):
    mgr = FakeManager(FakeSession("w1", _cwd(tmp_path)))
    forks, events, killed = [], [], []

    def fork(parent, body):
        name = f"{parent}-qf{len(forks) + 1}"
        forks.append((parent, body))
        mgr.sessions[name] = FakeSession(name, _cwd(tmp_path), quick_fork_of=parent)
        return name

    def kill(parent, child):
        killed.append((parent, child))
        mgr.get(child).exited = True

    monkeypatch.setattr(cflow2_exec, "harness_fork_refusal",
                        lambda s: "" if harness_ok else "the driver's harness (x) cannot")
    from claude_launcher.daemon import spawn_events

    monkeypatch.setattr(spawn_events, "report",
                        lambda target, **kw: events.append((target, kw)))
    overrides = {}
    if queue_max is not None:
        overrides["cflow2_fork_queue_max"] = queue_max
    if callee_max is not None:
        overrides["cflow2_fork_callee_max"] = callee_max
    if overrides:
        real = store.daemon_config
        monkeypatch.setattr(store, "daemon_config",
                            lambda *a, **k: {**real(*a, **k), **overrides})
    clock = cflow2_clock.Cflow2Clock(
        mgr, poll=5, fork=fork, context_left=lambda s: (500_000, "stub"),
        probe_runner=None, threaded=False, fork_min_context=100_000,
        kill_child=kill_child or kill)
    return SimpleNamespace(clock=clock, mgr=mgr, forks=forks, events=events, killed=killed)


def _pool_chart(n, queue_max=None, extra=""):
    lines = []
    for i in range(1, n + 1):
        qm = f", queue_max: {queue_max}" if queue_max is not None and i == n else ""
        lines.append(f"  - {{invoke: {{procedure: probe, with: {{target: t{i}}}, "
                     f"async: h{i}, bind: r{i}{qm}}}}}")
    handles = ", ".join(f"h{i}" for i in range(1, n + 1))
    return ("cflow: 2\nname: m\nnodes:\n  after: {prompt: A}\nbody:\n" + "\n".join(lines)
            + f"\n  - {{await: {{of: [{handles}]{extra}}}, bind: all}}\n  - after\n")


def _scan(k, times, now):
    for _ in range(times):
        k.clock.scan(now=now)


def _fork_status(tmp_path):
    return {cid: (rec.get("fork") or {}).get("status") for cid, rec in _calls(tmp_path).items()}


def test_two_async_forks_go_on_and_the_await_joins_them(tmp_path, monkeypatch):
    k = _clock(tmp_path, monkeypatch)
    k.clock.scan(now=T0)
    _start(tmp_path, ASYNC2.replace(", mode: inline", ""))
    # the first invoke holds its node until the clock decides its fork
    assert [w["kind"] for w in _status(tmp_path)["waits"]] == ["invoke"]
    _scan(k, 3, T0 + 1)
    assert [p for p, _ in k.forks] == ["w1", "w1"]
    st = _status(tmp_path)
    assert [w["kind"] for w in st["waits"]] == ["await"]
    assert {c["handle"]: c["awaited_by"] for c in st["calls"]} == {"h1": "body.2", "h2": "body.2"}
    assert _fork_status(tmp_path) == {"c1": "running", "c2": "running"}
    # the copies drive the callees to their ends, in either order
    _finish(tmp_path, "c2", "Y")
    assert _labels(_status(tmp_path)) == []
    _finish(tmp_path, "c1", "X")
    assert _labels(_status(tmp_path)) == ["after"]
    assert _state(tmp_path)["data"]["both"]["h1"]["value"] == {"found": "X"}


def test_up_to_three_forks_take_the_pool_at_once(tmp_path, monkeypatch):
    """The regression line of option (a): three concurrent forks of one
    driver are what they were before the pool existed -- none waits."""
    k = _clock(tmp_path, monkeypatch, queue_max=0)
    k.clock.scan(now=T0)
    _start(tmp_path, _pool_chart(3))
    _scan(k, 4, T0 + 1)
    assert len(k.forks) == 3
    assert set(_fork_status(tmp_path).values()) == {"running"}
    assert not any((r.get("fork") or {}).get("pool_wait") for r in _calls(tmp_path).values())
    assert k.events == []


def test_a_fourth_fork_waits_in_the_pool_and_the_main_path_goes_on(tmp_path, monkeypatch):
    k = _clock(tmp_path, monkeypatch)
    k.clock.scan(now=T0)
    _start(tmp_path, _pool_chart(4))
    _scan(k, 5, T0 + 1)
    assert len(k.forks) == 3
    rec = _calls(tmp_path)["c4"]
    assert rec["fork"]["status"] == "queued"
    assert "quick_fork:w1 full" in rec["fork"]["pool_wait"]["why"]
    # released: the block reached its await
    assert [w["kind"] for w in _status(tmp_path)["waits"]] == ["await"]
    (sub,) = [s for s in cflow2_web.rail_subprocs(_state(tmp_path)) if s["id"] == "c4"]
    assert sub["pool_wait"] and sub["handle"] == "h4"
    assert len(_journal(tmp_path, "call_pool_wait")) == 1


def test_a_freed_place_within_the_limit_forks_the_waiting_call(tmp_path, monkeypatch):
    k = _clock(tmp_path, monkeypatch)
    k.clock.scan(now=T0)
    _start(tmp_path, _pool_chart(4))
    _scan(k, 5, T0 + 1)
    _finish(tmp_path, "c1", "X", now=T0 + 10)
    _scan(k, 1, T0 + 20)
    assert len(k.forks) == 4
    assert _calls(tmp_path)["c4"]["fork"]["status"] == "running"
    assert _calls(tmp_path)["c4"].get("fallback") is None


def test_past_the_limit_the_waiting_call_runs_inline_first(tmp_path, monkeypatch):
    k = _clock(tmp_path, monkeypatch, queue_max=60)
    k.clock.scan(now=T0)
    _start(tmp_path, _pool_chart(4))
    _scan(k, 5, T0 + 1)
    _scan(k, 1, T0 + 30)
    assert _calls(tmp_path)["c4"]["fork"]["status"] == "queued"
    notices = k.clock.scan(now=T0 + 61)
    rec = _calls(tmp_path)["c4"]
    assert rec["mode"] == "inline" and "full" in rec["fallback"]["cause"]
    assert rec["preempt"] is True
    assert [kw["kind"] for _, kw in k.events] == ["fallback"]
    assert any("fell back to inline" in text for _, who, text in notices if who == "w1")
    # the main path waits until that callee is driven to its end
    with pytest.raises(runtime.FlowError, match="runs inline now"):
        runtime.report("after", cwd=_cwd(tmp_path), scope="w1", now=T0 + 62)
    _finish(tmp_path, "c4", "D", now=T0 + 63)
    assert runtime.preempting_call(_state(tmp_path)) is None


def test_queue_max_zero_runs_inline_at_once_when_the_pool_is_full(tmp_path, monkeypatch):
    k = _clock(tmp_path, monkeypatch)
    k.clock.scan(now=T0)
    _start(tmp_path, _pool_chart(4, queue_max=0))
    _scan(k, 5, T0 + 1)
    rec = _calls(tmp_path)["c4"]
    assert len(k.forks) == 3
    assert rec["mode"] == "inline" and rec["fork"]["status"] == "fallback"
    assert not rec["fork"].get("pool_wait")
    assert "quick_fork:w1 full" in rec["fallback"]["cause"]


def test_a_task_fork_call_without_queue_max_waits_the_daemon_value(tmp_path, monkeypatch):
    """Option (a): ``fork_calls`` gets the pool too; a task with no
    ``queue_max`` waits ``cflow2_fork_queue_max`` (here 120 s), not 0."""
    k = _clock(tmp_path, monkeypatch, queue_max=120)
    k.clock.scan(now=T0)
    text = _pool_chart(3).replace(
        "nodes:\n  after: {prompt: A}\n",
        "nodes:\n  after: {prompt: A}\n  work: {prompt: W, calls: [probe], fork_calls: true}\n")
    text = text.replace("  - {await:", "  - work\n  - {await:")
    _start(tmp_path, text)
    _scan(k, 4, T0 + 1)
    assert len(k.forks) == 3 and _labels(_status(tmp_path)) == ["work"]
    runtime.call("probe", "work", {"target": "w"}, cwd=_cwd(tmp_path), scope="w1", now=T0 + 4)
    _scan(k, 1, T0 + 5)
    rec = _calls(tmp_path)["c4"]
    assert rec["by"] == "agent" and rec["fork"]["status"] == "queued"
    assert rec["fork"]["pool_wait"]
    _scan(k, 1, T0 + 100)
    assert _calls(tmp_path)["c4"]["fork"]["status"] == "queued"
    _scan(k, 1, T0 + 125)
    rec = _calls(tmp_path)["c4"]
    assert rec["mode"] == "inline" and "for 120s" in rec["fallback"]["cause"]
    # a task's own call is not an async handle: nothing preempts the run
    assert not rec.get("preempt")


# -- a fork copy that stops driving the callee (claunch-i4fne) ---------------------

ONE_FORK = """
cflow: 2
name: m
nodes:
  after: {prompt: A}
body:
  - {invoke: {procedure: probe, with: {target: t1}, async: h1, bind: r1}}
  - {await: {of: [h1]}}
  - after
"""


def _iso(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="seconds")


def _running_fork(tmp_path, monkeypatch, **kw):
    k = _clock(tmp_path, monkeypatch, **kw)
    k.clock.scan(now=T0)
    _start(tmp_path, ONE_FORK)
    _scan(k, 3, T0 + 1)
    rec = _calls(tmp_path)["c1"]
    assert rec["fork"]["status"] == "running"
    return k, rec


def test_a_live_copy_past_the_callee_cap_falls_back_inline(tmp_path, monkeypatch):
    """The cap: a copy that never finishes is stopped at the limit, and only
    after it is gone does the calling run's driver take the callee over. The
    journal records how long the fork stood and that the copy exited."""
    k, rec = _running_fork(tmp_path, monkeypatch, callee_max=120)
    copy = rec["fork"]["session"]
    _scan(k, 1, T0 + 100)  # 99 s on the copy: under the cap
    assert _calls(tmp_path)["c1"]["fork"]["status"] == "running"
    _scan(k, 1, T0 + 122)
    rec = _calls(tmp_path)["c1"]
    assert rec["mode"] == "inline" and rec["fork"]["status"] == "fallback"
    assert "cap 120s" in rec["fallback"]["cause"]
    assert rec["fallback"]["copy_exited"] is True
    assert (("w1", copy)) in k.killed
    event = _journal(tmp_path, "fallback")[-1]
    assert event["waited_seconds"] >= 120
    assert event["copy_exited"] is True


def test_a_callee_journal_with_a_stale_driver_falls_back_early(tmp_path, monkeypatch):
    """The callee's own journal names the failure: ``driver_mcp_stale`` as its
    last event, with no movement for the grace, is the copy being unable to
    drive it -- the parent takes over before the cap."""
    k, rec = _running_fork(tmp_path, monkeypatch, callee_max=100_000)
    copy = rec["fork"]["session"]
    nested = rec["nested"]
    RunStore(nested["cwd"], nested["scope"]).append([{
        "ts": _iso(T0 + 30), "event": "driver_mcp_stale", "driver": copy,
        "waited_seconds": 900, "threshold": 900}])
    _scan(k, 1, T0 + 60)  # silence 30 s: under DRIVER_STALE_GRACE
    assert _calls(tmp_path)["c1"]["fork"]["status"] == "running"
    _scan(k, 1, T0 + 95)  # silence 65 s
    rec = _calls(tmp_path)["c1"]
    assert rec["mode"] == "inline" and rec["fork"]["status"] == "fallback"
    assert "driver_mcp_stale" in rec["fallback"]["cause"]
    assert rec["fallback"]["copy_exited"] is True


def test_a_copy_that_ends_before_the_callee_keeps_its_own_cause(tmp_path, monkeypatch):
    """The pre-existing fallback keeps its cause ("the copy ended"), and now
    records the wait too -- the three causes stay distinguishable."""
    k, rec = _running_fork(tmp_path, monkeypatch, callee_max=100_000)
    copy = rec["fork"]["session"]
    k.mgr.get(copy).exited = True
    _scan(k, 1, T0 + 31)
    rec = _calls(tmp_path)["c1"]
    assert rec["mode"] == "inline" and rec["fork"]["status"] == "fallback"
    assert "ended before the callee finished" in rec["fallback"]["cause"]
    assert "cap" not in rec["fallback"]["cause"]
    assert "driver_mcp_stale" not in rec["fallback"]["cause"]
    assert _journal(tmp_path, "fallback")[-1]["waited_seconds"] == 30


def test_a_copy_that_will_not_stop_is_not_fallen_back(tmp_path, monkeypatch):
    """If the copy does not go away, the driver keeps writing to the callee
    too: no fallback. The driver is told once, and the journal records it."""
    monkeypatch.setattr(cflow2_clock, "CALLEE_STOP_GRACE", 30.0)
    k, rec = _running_fork(tmp_path, monkeypatch, callee_max=60,
                           kill_child=lambda parent, child: None)
    copy = rec["fork"]["session"]
    _scan(k, 1, T0 + 70)  # cap passed: stop asked, copy still alive
    rec = _calls(tmp_path)["c1"]
    assert rec["fork"]["status"] == "running" and rec["mode"] != "inline"
    assert "cap 60s" in rec["fork"]["stopping"]["why"]
    assert _journal(tmp_path, "call_fork_stop")
    notices = k.clock.scan(now=T0 + 110)  # past the stop grace
    assert _calls(tmp_path)["c1"]["fork"]["status"] == "running"
    assert _journal(tmp_path, "call_fork_stop_failed")
    assert [t for (_cwd, _who, t) in notices if "did not stop" in t]


def test_a_callee_that_finished_during_the_stop_is_not_fallen_back(tmp_path, monkeypatch):
    """The stop was asked for the cap and the copy then goes away -- but the
    callee ended first. Its result is already on its way back, so the calling
    run must not take over a run that has nothing left to do (claunch-e2yov,
    the same guard the ordinary branch keeps)."""
    k, rec = _running_fork(tmp_path, monkeypatch, callee_max=60,
                           kill_child=lambda parent, child: None)
    copy = rec["fork"]["session"]
    nested = rec["nested"]
    _scan(k, 1, T0 + 70)  # cap passed: stop asked, the copy is still alive
    assert _calls(tmp_path)["c1"]["fork"]["stopping"]
    callee = RunStore(nested["cwd"], nested["scope"])
    callee.save_state(dict(callee.load_state(), status="done"))
    k.mgr.get(copy).exited = True
    # the call is still open (its closing is the clock's own question here);
    # drive the call watch itself, as the pass would right after the stop
    k.clock._fork_calls(_cwd(tmp_path), "w1", _state(tmp_path), [], False, now=T0 + 75)
    rec = _calls(tmp_path)["c1"]
    assert rec["fork"]["status"] == "running" and rec["mode"] != "inline"
    assert not rec.get("fallback")
    assert not _journal(tmp_path, "fallback")


def test_a_masked_fork_failure_is_notified_once(tmp_path, monkeypatch):
    """DECISION C: the rail line and one warning notification."""
    k = _clock(tmp_path, monkeypatch)
    k.clock.scan(now=T0)
    _start(tmp_path, """
    cflow: 2
    name: m
    nodes:
      after: {prompt: A}
    body:
      - {invoke: {procedure: broke, async: h, bind: b}}
      - {await: {of: [h]}}
      - after
    """)
    _scan(k, 2, T0 + 1)
    scope = _calls(tmp_path)["c1"]["nested"]["scope"]
    runtime.report("t", cwd=_cwd(tmp_path), scope=scope, now=T0 + 2)
    assert _labels(_status(tmp_path)) == ["after"]
    assert _state(tmp_path)["data"]["b"] == {"ok": False, "reason": "broke after t"}
    _scan(k, 2, T0 + 3)
    hits = [(t, kw) for t, kw in k.events if kw["kind"] == "invoke_fail"]
    assert len(hits) == 1 and hits[0][0] == "w1"
    assert "broke after t" in hits[0][1]["reason"] and hits[0][1]["site"] == "cflow2 invoke"
    (sub,) = cflow2_web.rail_subprocs(_state(tmp_path))
    assert sub["masked_fail"]["reason"] == "broke after t"


def test_a_race_await_cancels_the_other_fork_and_its_copy_ends(tmp_path, monkeypatch):
    k = _clock(tmp_path, monkeypatch)
    k.clock.scan(now=T0)
    _start(tmp_path, _pool_chart(2, extra=", settle: race"))
    _scan(k, 3, T0 + 1)
    _finish(tmp_path, "c2", "Y", now=T0 + 2)
    assert _labels(_status(tmp_path)) == ["after"]
    calls = _calls(tmp_path)
    assert calls["c1"]["status"] == "cancelled" and calls["c1"]["fork"]["stop"] == "requested"
    assert _journal(tmp_path, "call_cancelled")[-1]["why"].startswith("await settled")
    _scan(k, 1, T0 + 3)
    assert k.killed == [("w1", "w1-qf1")]
    assert _calls(tmp_path)["c1"]["fork"]["stop"] == "sent"


def test_leaving_the_block_cancels_its_open_handles(tmp_path, monkeypatch):
    k = _clock(tmp_path, monkeypatch)
    k.clock.scan(now=T0)
    _start(tmp_path, """
    cflow: 2
    name: m
    nodes:
      after: {prompt: A}
    body:
      - timeout:
          seconds: 30
          do:
            - {invoke: {procedure: probe, with: {target: x}, async: h}}
            - {await: {of: [h]}}
      - after
    """)
    _scan(k, 2, T0 + 1)
    assert _calls(tmp_path)["c1"]["fork"]["status"] == "running"
    runtime.status(cwd=_cwd(tmp_path), scope="w1", now=T0 + 40)
    assert _calls(tmp_path)["c1"]["status"] == "cancelled"
    _scan(k, 1, T0 + 41)
    assert k.killed == [("w1", "w1-qf1")]


def test_an_await_deadline_ends_timeout_and_cancels(tmp_path, monkeypatch):
    k = _clock(tmp_path, monkeypatch)
    k.clock.scan(now=T0)
    _start(tmp_path, _pool_chart(1, extra=", seconds: 10"))
    _scan(k, 2, T0 + 1)
    runtime.status(cwd=_cwd(tmp_path), scope="w1", now=T0 + 20)
    state = _state(tmp_path)
    assert state["calls"]["c1"]["status"] == "cancelled"
    assert state.get("outcome") == "timeout"


def test_a_refused_fork_runs_inline_and_the_await_passes(tmp_path, monkeypatch):
    k = _clock(tmp_path, monkeypatch, harness_ok=False)
    k.clock.scan(now=T0)
    _start(tmp_path, _pool_chart(1))
    k.clock.scan(now=T0 + 1)
    rec = _calls(tmp_path)["c1"]
    assert k.forks == [] and rec["mode"] == "inline" and "harness" in rec["fallback"]["cause"]
    # the node never left: it waits for the callee like a synchronous one
    assert not rec.get("preempt")
    assert [w["kind"] for w in _status(tmp_path)["waits"]] == ["invoke"]
    _finish(tmp_path, "c1", "X", now=T0 + 2)
    assert _labels(_status(tmp_path)) == ["after"]


def test_an_invoke_inside_a_fork_copy_runs_inline(tmp_path, monkeypatch):
    k = _clock(tmp_path, monkeypatch)
    k.clock.scan(now=T0)
    _start(tmp_path, """
    cflow: 2
    name: m
    nodes:
      after: {prompt: A}
    body:
      - {invoke: {procedure: outer}}
      - after
    """)
    _scan(k, 2, T0 + 1)
    assert [p for p, _ in k.forks] == ["w1"]
    scope = _calls(tmp_path)["c1"]["nested"]["scope"]
    # entered before the fork stood, the invoke waited for a driver; the
    # clock's tick of the callee slot (or the copy's status) starts it
    assert any(e.get("kind") == "invoke_driver"
               for e in RunStore(_cwd(tmp_path), scope).journal())
    runtime.status(cwd=_cwd(tmp_path), scope=scope, now=T0 + 2)
    _scan(k, 2, T0 + 3)
    assert [p for p, _ in k.forks] == ["w1"]
    outer = RunStore(_cwd(tmp_path), scope).load_state()
    (inner,) = outer["calls"].values()
    assert inner["driver"] == "w1-qf1"
    assert inner["mode"] == "inline" and "itself a quick-fork" in inner["fallback"]["cause"]


# -- compile checks --------------------------------------------------------------


@pytest.mark.parametrize("body, msg", [
    ("  - {await: {of: [h]}}\n", "not started"),
    ("  - {invoke: {procedure: probe, async: h}}\n  - {invoke: {procedure: probe, async: h}}\n"
     "  - {await: {of: [h]}}\n", "twice"),
    ("  - {invoke: {procedure: probe, async: h}}\n", "never awaited"),
    ("  - {invoke: {procedure: probe, async: h}}\n  - {await: {of: [h]}}\n"
     "  - {await: {of: [h]}}\n", "twice"),
    ("  - {invoke: {procedure: probe, async: h, bind: v}}\n"
     "  - {invoke: {procedure: probe, bind: v}}\n  - {await: {of: [h]}}\n", "v"),
    ("  - {invoke: {procedure: probe, mode: sometimes}}\n", "mode"),
    ("  - {invoke: {procedure: probe, fail: shrug}}\n", "fail"),
    ("  - concurrent:\n      branches:\n        a: {invoke: {procedure: probe, async: h}}\n"
     "        b: {await: {of: [h]}}\n", "seq"),
])
def test_the_compiler_refuses_bad_handles(body, msg):
    text = "cflow: 2\nname: m\nnodes:\n  t: {prompt: T}\nbody:\n" + body
    with pytest.raises(frontend.FrontendError, match=msg):
        frontend.compile_text(text)


def test_a_sync_bind_reused_elsewhere_is_allowed():
    """The duplicate-bind check is for async invokes only."""
    frontend.compile_text("cflow: 2\nname: m\nnodes:\n  t: {prompt: T}\nbody:\n"
                          "  - {invoke: {procedure: probe, bind: v}}\n"
                          "  - {invoke: {procedure: probe, bind: v}}\n")


def test_queue_max_needs_fork_calls():
    with pytest.raises(frontend.FrontendError, match="fork_calls"):
        frontend.compile_text("cflow: 2\nname: m\nnodes:\n  t: {prompt: T, queue_max: 5}\n"
                              "body:\n  - t\n")


WF_V2 = Path(__file__).resolve().parents[1] / "src" / "claude_launcher" / "workflows" / "v2"


@pytest.mark.parametrize("path", sorted(WF_V2.glob("*.yaml")), ids=lambda p: p.name)
def test_every_packaged_v2_definition_compiles(path):
    frontend.compile_file(path)


def test_the_setting_has_its_default():
    assert store.DAEMON_DEFAULTS["cflow2_fork_queue_max"] == 600.0
    assert cflow2_clock.DEFAULT_FORK_QUEUE_MAX == 600
    assert cflow2_clock.FORK_POOL_CAPACITY == 3
