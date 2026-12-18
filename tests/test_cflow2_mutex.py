"""cflow v2 ``mutex`` (docs/cflow-v2.md 2.17.2, claunch-az237.11.2): a
critical section over a key of the machine's resource table
(``<base home>/daemon/cflow2-resources.json``). Two runs contending in FIFO
order, the wait's deadline, re-entry, release on every way out of the block,
on a session's end and after a restart, a table write that fails
(``release_pending``), the wait-graph cycle check (DECISION B: no wait
registered, ``else`` or ``lock_timeout``), the waits entry, and the compile
checks of design 3.5."""

from __future__ import annotations

import shutil
import textwrap
from types import SimpleNamespace

import pytest

from claude_launcher.cflow2 import frontend, ir, resources, runtime
from claude_launcher.cflow2.store import RunStore
from claude_launcher.daemon import cflow2_clock

T0 = 1_000_000.0

ONE = """
cflow: 2
name: one
nodes:
  work: {prompt: W}
  busy: {prompt: B}
body:
  - mutex: {name: k, scope: machine, wait: 30, do: [work], else: [busy]}
"""

NO_ELSE = """
cflow: 2
name: noelse
nodes:
  work: {prompt: W}
body:
  - mutex: {name: k, scope: machine, wait: 30, do: [work]}
"""


def _nested(first, second):
    """Take ``first`` then, inside it, ``second`` (``else`` on the inner one)."""
    return f"""
cflow: 2
name: nested
params:
  a: {{type: str, default: "{first}"}}
  b: {{type: str, default: "{second}"}}
nodes:
  outer: {{prompt: O}}
  inner: {{prompt: I}}
  busy: {{prompt: B}}
body:
  - mutex:
      name: "${{params.a}}"
      scope: machine
      wait: 600
      do:
        - outer
        - mutex: {{name: "${{params.b}}", scope: machine, wait: 600, do: [inner], else: [busy]}}
"""


def _fixed(first, second):
    return f"""
cflow: 2
name: fixed
nodes:
  outer: {{prompt: O}}
  inner: {{prompt: I}}
  busy: {{prompt: B}}
body:
  - mutex:
      name: {first}
      scope: machine
      wait: 600
      do:
        - outer
        - mutex: {{name: {second}, scope: machine, wait: 600, do: [inner], else: [busy]}}
"""


# a procedure that takes k itself (the call-boundary case)
LOCKPROC = """
cflow: 2
name: lockproc
kind: procedure
nodes:
  inner: {prompt: I}
  busy: {prompt: B}
body:
  - mutex: {name: k, scope: machine, wait: 30, do: [inner], else: [busy]}
  - {return: ok, value: {}}
"""


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)
    v2 = tmp_path / "proj" / ".claunch" / "workflows" / "v2"
    v2.mkdir(parents=True)
    (v2 / "lockproc.yaml").write_text(textwrap.dedent(LOCKPROC), encoding="utf-8")


def _cwd(tmp_path):
    return str(tmp_path / "proj")


def _start(tmp_path, text, scope, now=T0):
    chart = frontend.compile_text(textwrap.dedent(text))
    return runtime.start(chart, cwd=_cwd(tmp_path), scope=scope, caps={}, driver=scope, now=now)


def _status(tmp_path, scope, now=T0, tick=True):
    return runtime.status(cwd=_cwd(tmp_path), scope=scope, now=now, tick=tick)


def _report(tmp_path, scope, label, outcome="ok", now=T0):
    return runtime.report(label, outcome, None, cwd=_cwd(tmp_path), scope=scope, now=now)


def _labels(st):
    return [t["label"].rsplit("/", 1)[-1] for t in st["tasks"]]


def _state(tmp_path, scope):
    return RunStore(_cwd(tmp_path), scope).load_state()


def _journal(tmp_path, scope, event):
    return [e for e in RunStore(_cwd(tmp_path), scope).journal() if e["event"] == event]


def _table():
    return resources.read()["keys"]


def _who(entries):
    return [e["scope"].split("@", 1)[0] for e in entries]


KEY = "mutex:machine::k"


# -- one run ---------------------------------------------------------------------


def test_a_free_key_is_taken_at_once_and_released_when_the_body_ends(tmp_path):
    st = _start(tmp_path, ONE, "w1")
    assert _labels(st) == ["work"]
    assert _who(_table()[KEY]["holders"]) == ["w1"]
    assert _state(tmp_path, "w1")["resources"]  # the run records its hold
    st = _report(tmp_path, "w1", "work")
    assert st["status"] == runtime.ST_DONE
    assert KEY not in _table()
    for ev in ("resource_requested", "resource_granted", "resource_released"):
        assert len(_journal(tmp_path, "w1", ev)) == 1, ev
    assert not _state(tmp_path, "w1").get("resources")


# -- two runs on one key -------------------------------------------------------------


def test_contention_is_strict_fifo_and_a_release_grants_the_head(tmp_path):
    _start(tmp_path, ONE, "w1")
    w2 = _start(tmp_path, ONE, "w2")
    w3 = _start(tmp_path, ONE, "w3")
    assert _labels(w2) == [] and _labels(w3) == []
    assert _who(_table()[KEY]["waiters"]) == ["w2", "w3"]

    waits = [w for w in _status(tmp_path, "w3")["waits"] if w["kind"] == "resource"]
    assert len(waits) == 1
    assert waits[0]["key"] == KEY and waits[0]["position"] == 2
    assert waits[0]["holder"].split("|")[1].startswith("w1")

    _report(tmp_path, "w1", "work")
    # the release marked w2 granted in the same write; w3 moved up
    assert _who(_table()[KEY]["holders"]) == ["w2"]
    assert _who(_table()[KEY]["waiters"]) == ["w3"]
    assert _labels(_status(tmp_path, "w2")) == ["work"]
    assert _labels(_status(tmp_path, "w3")) == []
    w3_wait = [w for w in _status(tmp_path, "w3")["waits"] if w["kind"] == "resource"][0]
    assert w3_wait["position"] == 1

    _report(tmp_path, "w2", "work")
    assert _labels(_status(tmp_path, "w3")) == ["work"]


def test_the_wait_running_out_takes_else(tmp_path):
    _start(tmp_path, ONE, "w1")
    _start(tmp_path, ONE, "w2")
    assert _labels(_status(tmp_path, "w2", now=T0 + 29)) == []
    st = _status(tmp_path, "w2", now=T0 + 31)
    assert _labels(st) == ["busy"]
    assert _who(_table()[KEY].get("waiters") or []) == []
    assert len(_journal(tmp_path, "w2", "resource_timeout")) == 1
    assert not _state(tmp_path, "w2").get("resources")
    # the holder was not touched
    assert _who(_table()[KEY]["holders"]) == ["w1"]


def test_without_else_the_wait_running_out_ends_lock_timeout(tmp_path):
    _start(tmp_path, ONE, "w1")
    _start(tmp_path, NO_ELSE, "w2")
    st = _status(tmp_path, "w2", now=T0 + 31)
    assert st["status"] == runtime.ST_FAILED
    assert _state(tmp_path, "w2")["outcome"] == ir.OUTCOME_LOCK_TIMEOUT


def test_reentry_by_an_enclosing_block_of_the_same_run_ends_lock_reentry(tmp_path):
    _start(tmp_path, _nested("k", "k"), "w1")
    st = _report(tmp_path, "w1", "outer")
    # the inner block did not wait and did not run its body or else
    assert st["status"] == runtime.ST_FAILED
    assert _state(tmp_path, "w1")["outcome"] == ir.OUTCOME_LOCK_REENTRY
    assert len(_journal(tmp_path, "w1", "resource_reentry")) == 1
    assert KEY not in _table()  # the outer block's hold went with the run


# -- every way out of the block releases ---------------------------------------------


@pytest.mark.parametrize("how", ["fail", "abort", "step_out"])
def test_leaving_the_block_any_way_releases_the_key(tmp_path, how):
    _start(tmp_path, ONE, "w1")
    _start(tmp_path, ONE, "w2")
    if how == "fail":
        _report(tmp_path, "w1", "work", outcome="fail")
    elif how == "abort":
        runtime.abort("stop", cwd=_cwd(tmp_path), scope="w1", now=T0)
    else:
        mutex = next(iid for iid, i in _state(tmp_path, "w1")["inst"].items()
                     if i["node"] == "body.0")
        runtime.step_out(mutex, "ok", None, cwd=_cwd(tmp_path), scope="w1", now=T0)
    assert _who(_table()[KEY]["holders"]) == ["w2"]
    assert _labels(_status(tmp_path, "w2")) == ["work"]


def test_a_waiter_that_leaves_gives_up_its_place(tmp_path):
    _start(tmp_path, ONE, "w1")
    _start(tmp_path, ONE, "w2")
    _start(tmp_path, ONE, "w3")
    runtime.abort("stop", cwd=_cwd(tmp_path), scope="w2", now=T0)
    assert _who(_table()[KEY]["waiters"]) == ["w3"]
    _report(tmp_path, "w1", "work")
    assert _labels(_status(tmp_path, "w3")) == ["work"]


# -- the table write failing: release_pending ------------------------------------------


def test_a_release_that_cannot_be_written_is_retried_by_the_next_pass(tmp_path, monkeypatch):
    _start(tmp_path, ONE, "w1")
    _start(tmp_path, ONE, "w2")
    real = resources._write

    def broken(path, doc):
        raise OSError("disk full")

    monkeypatch.setattr(resources, "_write", broken)
    st = _report(tmp_path, "w1", "work")
    assert st["status"] == runtime.ST_DONE  # the run's own move is not refused
    pending = _state(tmp_path, "w1")["release_pending"]
    assert [p["key"] for p in pending] == [KEY]
    assert _who(_table()[KEY]["holders"]) == ["w1"]  # not written yet
    assert len(_journal(tmp_path, "w1", "resource_release_pending")) == 1
    assert not runtime.quiescent(runtime.Run.load(RunStore(_cwd(tmp_path), "w1"), T0))

    monkeypatch.setattr(resources, "_write", real)
    # a finished run is not ticked; the clock's pass over the slot retries it
    _clock().tick_slot(_cwd(tmp_path), RunStore(_cwd(tmp_path), "w1").scope, T0, [])
    assert not _state(tmp_path, "w1").get("release_pending")
    assert _who(_table()[KEY]["holders"]) == ["w2"]


def test_a_live_run_retries_its_pending_release_at_its_next_tick(tmp_path, monkeypatch):
    text = """
cflow: 2
name: two
nodes:
  work: {prompt: W}
  after: {prompt: A}
body:
  - mutex: {name: k, scope: machine, wait: 30, do: [work]}
  - after
"""
    _start(tmp_path, text, "w1")
    real = resources._write
    monkeypatch.setattr(resources, "_write", lambda p, d: (_ for _ in ()).throw(OSError("x")))
    _report(tmp_path, "w1", "work")
    assert _state(tmp_path, "w1")["release_pending"]
    monkeypatch.setattr(resources, "_write", real)
    _status(tmp_path, "w1")
    assert not _state(tmp_path, "w1").get("release_pending")
    assert KEY not in _table()


# -- the daemon: a session's end, a restart --------------------------------------------


class FakeSession:
    def __init__(self, name, cwd, failed=False):
        self.sdef = SimpleNamespace(name=name, cwd=cwd, quick_fork_of=None)
        self.exited = True
        self.paused_at = None
        self.failed_at = "2026-11-25T00:00:00Z" if failed else None


class FakeManager:
    def __init__(self, *sessions):
        self.sessions = {s.sdef.name: s for s in sessions}

    def list(self):
        return list(self.sessions.values())

    def get(self, name):
        if name not in self.sessions:
            raise KeyError(name)
        return self.sessions[name]


def _clock(*sessions):
    return cflow2_clock.Cflow2Clock(FakeManager(*sessions), poll=5, probe_runner=None,
                                    threaded=False)


def test_a_session_that_ends_releases_what_it_holds_and_waits_for(tmp_path):
    _start(tmp_path, ONE, "w1")
    _start(tmp_path, ONE, "w2")
    _start(tmp_path, ONE, "w3")
    w1, w3 = FakeSession("w1", _cwd(tmp_path)), FakeSession("w3", _cwd(tmp_path))
    clock = _clock(w1, w3)
    clock.session_exited(w1)
    clock.session_exited(w3)
    clock.end_sides(T0)
    slot = _table()[KEY]
    assert _who(slot["holders"]) == ["w2"] and slot["waiters"] == []


def test_a_failed_session_keeps_its_hold_until_a_person_settles_it(tmp_path):
    _start(tmp_path, ONE, "w1")
    _start(tmp_path, ONE, "w2")
    w1 = FakeSession("w1", _cwd(tmp_path), failed=True)
    clock = _clock(w1)
    clock.session_exited(w1)
    clock.end_sides(T0)
    assert _who(_table()[KEY]["holders"]) == ["w1"]
    clock.session_settled(w1)  # kill / archive / remove of the failed record
    clock.resources_pass(T0)
    assert _who(_table()[KEY]["holders"]) == ["w2"]


def test_a_restart_revalidates_holders_against_their_runs(tmp_path, monkeypatch):
    _start(tmp_path, ONE, "w1")
    _start(tmp_path, ONE, "w2")
    monkeypatch.setattr(resources, "FRESH", 0.0)
    clock = _clock()
    clock.resources_pass(T0)  # the first pass: w1's run still holds it
    assert _who(_table()[KEY]["holders"]) == ["w1"]

    shutil.rmtree(RunStore(_cwd(tmp_path), "w1").dir)  # the owning slot is gone
    clock = _clock()  # a new daemon: its first pass rechecks every holder
    clock.resources_pass(T0)
    assert _who(_table()[KEY]["holders"]) == ["w2"]
    assert _labels(_status(tmp_path, "w2")) == ["work"]


def test_revalidation_drops_a_holder_whose_run_no_longer_records_the_hold(tmp_path, monkeypatch):
    _start(tmp_path, ONE, "w1")
    monkeypatch.setattr(resources, "FRESH", 0.0)
    # a hold the run never committed (its transaction was refused after the
    # request was written): the run state has no record of it
    resources.request("mutex:machine::orphan",
                      {"cwd": _cwd(tmp_path), "scope": RunStore(_cwd(tmp_path), "w1").scope,
                       "instance": "body.0@9", "run": _state(tmp_path, "w1")["run_id"],
                       "session": "w1"}, ancestors=[], deadline=None)
    assert "mutex:machine::orphan" in _table()
    resources.revalidate(waiters=False)
    assert "mutex:machine::orphan" not in _table()
    assert _who(_table()[KEY]["holders"]) == ["w1"]


def test_waiters_are_revalidated_only_after_the_grace(tmp_path, monkeypatch):
    _start(tmp_path, ONE, "w1")
    _start(tmp_path, ONE, "w2")
    monkeypatch.setattr(resources, "FRESH", 0.0)
    scope2 = RunStore(_cwd(tmp_path), "w2")
    # the waiting run's slot disappears while the daemon is down
    shutil.rmtree(scope2.dir)
    clock = _clock()
    clock.resources_pass(clock._started_at + 1)
    assert _who(_table()[KEY]["waiters"]) == ["w2"]
    clock._resources_checked = None
    clock.resources_pass(clock._started_at + resources.WAITER_GRACE + 1)
    assert _table()[KEY]["waiters"] == []


# -- the wait-graph cycle (DECISION B) --------------------------------------------------


@pytest.mark.parametrize("make", [_fixed, _nested], ids=["fixed-names", "dynamic-names"])
def test_two_runs_taking_two_keys_in_opposite_orders_end_the_second_waiter_by_else(
        tmp_path, make):
    _start(tmp_path, make("x", "y"), "w1")
    _start(tmp_path, make("y", "x"), "w2")
    # w1 holds x, w2 holds y
    st1 = _report(tmp_path, "w1", "outer")
    assert _labels(st1) == []  # w1 waits for y (no cycle yet)
    assert _who(_table()["mutex:machine::y"]["waiters"]) == ["w1"]

    st2 = _report(tmp_path, "w2", "outer")
    # w2 waiting for x would close x -> w1 -> y -> w2: no wait is registered,
    # it takes else at once
    assert _labels(st2) == ["busy"]
    assert _who(_table()["mutex:machine::x"].get("waiters") or []) == []
    dead = _journal(tmp_path, "w2", "resource_deadlock")
    assert len(dead) == 1
    assert [c["key"] for c in dead[0]["cycle"]] == ["mutex:machine::x", "mutex:machine::y"]
    assert not _journal(tmp_path, "w2", "resource_timeout")

    # w2 finishes; its y goes to w1
    _report(tmp_path, "w2", "busy")
    assert _labels(_status(tmp_path, "w1")) == ["inner"]


def test_a_cycle_without_else_ends_lock_timeout(tmp_path):
    def text(a, b):
        return f"""
cflow: 2
name: noelse
nodes:
  outer: {{prompt: O}}
  inner: {{prompt: I}}
body:
  - mutex:
      name: {a}
      scope: machine
      wait: 600
      do:
        - outer
        - mutex: {{name: {b}, scope: machine, wait: 600, do: [inner]}}
"""
    _start(tmp_path, text("x", "y"), "w1")
    _start(tmp_path, text("y", "x"), "w2")
    _report(tmp_path, "w1", "outer")
    st = _report(tmp_path, "w2", "outer")
    assert st["status"] == runtime.ST_FAILED
    assert _state(tmp_path, "w2")["outcome"] == ir.OUTCOME_LOCK_TIMEOUT
    # w2's y went with its run: w1 is granted
    assert _labels(_status(tmp_path, "w1")) == ["inner"]


# -- the call boundary (claunch-az237.11.10) ---------------------------------------------


def _caller(invoke, tail=""):
    return f"""
cflow: 2
name: caller
nodes:
  after: {{prompt: A}}
body:
  - mutex:
      name: k
      scope: machine
      wait: 600
      do:
        - {{invoke: {{procedure: lockproc{invoke}}}}}
{tail}        - after
"""


@pytest.mark.parametrize("invoke,tail", [
    (", mode: inline", ""),
    (", mode: inline, async: h", "        - {await: {of: [h]}}\n"),
], ids=["sync", "async-inline"])
def test_a_callee_asking_for_its_callers_key_ends_lock_reentry(tmp_path, invoke, tail):
    """docs 2.17.2 "호출 경계" (decision d1 of claunch-az237.11.10): a caller
    that waits on its callee cannot release what its blocks hold, so the
    callee asking for that key is a re-entry -- it ends ``lock_reentry`` at
    once instead of queueing behind its caller until the wait runs out. An
    async invoke that runs inline runs first, the caller waiting, the same."""
    _start(tmp_path, _caller(invoke, tail), "w1")
    (rec,) = (_state(tmp_path, "w1").get("calls") or {}).values()
    callee = rec["nested"]["scope"]
    cst = _state(tmp_path, callee)
    (held,) = _table()[KEY]["holders"]
    assert cst["parent"][runtime.LINK_MUTEX_HOLDERS] == [resources.entry_id(held)]
    assert cst["outcome"] == ir.OUTCOME_LOCK_REENTRY
    j = [e["event"] for e in RunStore(_cwd(tmp_path), callee).journal()]
    assert "resource_reentry" in j and "resource_timeout" not in j
    assert _who(_table()[KEY]["holders"]) == ["w1"]
    assert not _table()[KEY].get("waiters")


LATEPROC = """
cflow: 2
name: lateproc
kind: procedure
nodes:
  first: {prompt: F}
  inner: {prompt: I}
  busy: {prompt: B}
body:
  - first
  - mutex: {name: k, scope: machine, wait: 30, do: [inner], else: [busy]}
  - {return: ok, value: {}}
"""


def test_a_stale_copy_of_the_callers_holders_is_no_reentry(tmp_path):
    """The link's ``mutex_holders`` is a copy from when the call opened. The
    re-entry check matches it against the table's current holders, so once
    the caller's hold is gone (a session end, a revalidation) a holder id
    left in the copy matches nobody: the callee queues behind whoever holds
    the key now."""
    v2 = tmp_path / "proj" / ".claunch" / "workflows" / "v2"
    (v2 / "lateproc.yaml").write_text(textwrap.dedent(LATEPROC), encoding="utf-8")
    _start(tmp_path, _caller(", mode: inline").replace("lockproc", "lateproc"), "w1")
    (rec,) = _state(tmp_path, "w1")["calls"].values()
    callee = rec["nested"]["scope"]
    (held,) = _table()[KEY]["holders"]
    assert _state(tmp_path, callee)["parent"][runtime.LINK_MUTEX_HOLDERS] == [
        resources.entry_id(held)]
    resources.release(KEY, resources.entry_id(held))  # the caller's hold is gone
    _start(tmp_path, ONE, "w2")  # somebody else takes k
    assert _labels(_report(tmp_path, callee, "first")) == []  # the callee waits
    assert _who(_table()[KEY]["waiters"]) == [callee.split("@", 1)[0]]
    assert not _journal(tmp_path, callee, "resource_reentry")


MIDPROC = """
cflow: 2
name: midproc
kind: procedure
body:
  - {invoke: {procedure: lockproc, mode: inline}}
  - {return: ok, value: {}}
"""


def test_a_grandchild_callee_asking_for_its_grandcallers_key_ends_lock_reentry(tmp_path):
    """Two call levels (claunch-az237.11.10.1): w1 holds k and calls midproc,
    which holds nothing and calls lockproc. midproc's link carries w1's
    holder; the link it opens for lockproc copies that inherited list, so
    the grandchild asking for k ends ``lock_reentry`` at once instead of
    queueing behind w1."""
    v2 = tmp_path / "proj" / ".claunch" / "workflows" / "v2"
    (v2 / "midproc.yaml").write_text(textwrap.dedent(MIDPROC), encoding="utf-8")
    _start(tmp_path, _caller(", mode: inline").replace("lockproc", "midproc"), "w1")
    (rec,) = _state(tmp_path, "w1")["calls"].values()
    mid = rec["nested"]["scope"]
    (mrec,) = _state(tmp_path, mid)["calls"].values()
    grandchild = mrec["nested"]["scope"]
    (held,) = _table()[KEY]["holders"]
    want = [resources.entry_id(held)]
    assert _state(tmp_path, mid)["parent"][runtime.LINK_MUTEX_HOLDERS] == want
    gst = _state(tmp_path, grandchild)
    assert gst["parent"][runtime.LINK_MUTEX_HOLDERS] == want
    assert gst["outcome"] == ir.OUTCOME_LOCK_REENTRY
    assert len(_journal(tmp_path, grandchild, "resource_reentry")) == 1
    assert not _journal(tmp_path, grandchild, "resource_timeout")
    assert _who(_table()[KEY]["holders"]) == ["w1"]
    assert not _table()[KEY].get("waiters")


def test_an_async_invoke_that_forks_carries_no_holders(tmp_path):
    """A forked async callee runs beside its caller, whose block goes on and
    may release the key: its link carries no holders, the callee is another
    owner and queues (d-lock-owner)."""
    v2 = tmp_path / "proj" / ".claunch" / "workflows" / "v2"
    (v2 / "lockfork.yaml").write_text(
        textwrap.dedent(LOCKPROC).replace("name: lockproc", "name: lockfork\nforkable: true"),
        encoding="utf-8")
    text = _caller(", async: h", "        - {await: {of: [h]}}\n").replace("lockproc", "lockfork")
    _start(tmp_path, text, "w1")
    (rec,) = (_state(tmp_path, "w1").get("calls") or {}).values()
    assert rec["mode"] == runtime.CALL_MODE_FORK
    link = _state(tmp_path, rec["nested"]["scope"])["parent"]
    assert runtime.LINK_MUTEX_HOLDERS not in link


YPROC = """
cflow: 2
name: yproc
kind: procedure
nodes:
  inner: {prompt: I}
  busy: {prompt: B}
body:
  - mutex: {name: y, scope: machine, wait: 600, do: [inner], else: [busy]}
  - {return: ok, value: {}}
"""

XCALLER = """
cflow: 2
name: xcaller
nodes:
  outer: {prompt: O}
  after: {prompt: A}
body:
  - mutex:
      name: x
      scope: machine
      wait: 600
      do:
        - outer
        - {invoke: {procedure: yproc, mode: inline}}
        - after
"""


@pytest.mark.parametrize("first", ["other", "callee"])
def test_a_cycle_through_a_callers_key_is_a_deadlock(tmp_path, first):
    """(b): w1 holds x and calls a procedure asking for y; w2 holds y and
    asks for x. The callee's wait is inside w1's block, so whichever closes
    the cycle -- w2 asking for x, or the callee asking for y -- registers no
    wait and takes else (DECISION B)."""
    v2 = tmp_path / "proj" / ".claunch" / "workflows" / "v2"
    (v2 / "yproc.yaml").write_text(textwrap.dedent(YPROC), encoding="utf-8")
    _start(tmp_path, _fixed("y", "x"), "w2")  # w2 holds y
    _start(tmp_path, XCALLER, "w1")  # w1 holds x
    if first == "other":
        assert _labels(_report(tmp_path, "w2", "outer")) == []  # w2 waits for x
        _report(tmp_path, "w1", "outer")  # the callee asks for y: closes it
        (rec,) = _state(tmp_path, "w1")["calls"].values()
        closer = rec["nested"]["scope"]
        assert _labels(_status(tmp_path, closer)) == ["busy"]
        assert _who(_table()["mutex:machine::x"]["waiters"]) == ["w2"]
    else:
        _report(tmp_path, "w1", "outer")  # the callee waits for y
        (rec,) = _state(tmp_path, "w1")["calls"].values()
        assert _labels(_status(tmp_path, rec["nested"]["scope"])) == []
        closer = "w2"
        assert _labels(_report(tmp_path, "w2", "outer")) == ["busy"]  # w2 closes it
    dead = _journal(tmp_path, closer, "resource_deadlock")
    assert len(dead) == 1
    assert {c["key"] for c in dead[0]["cycle"]} == {"mutex:machine::x", "mutex:machine::y"}
    assert not _journal(tmp_path, closer, "resource_timeout")


def test_a_nested_delegation_run_reads_the_blocks_around_its_delegation(tmp_path):
    """The parent link of a nested delegation run carries the holders the
    same way: a block of the nested run asking for the key held around the
    delegation ends lock_reentry."""
    text = """
cflow: 2
name: deleg
params:
  a: {type: str, default: k}
nodes:
  inner: {prompt: I}
  busy: {prompt: B}
body:
  - mutex:
      name: k
      scope: machine
      wait: 600
      do:
        - id: sub
          executor: [subagent]
          seq:
            - mutex: {name: "${params.a}", scope: machine, wait: 600, do: [inner], else: [busy]}
            - cond:
                - {if: "true", then: inner}
"""
    chart = frontend.compile_text(textwrap.dedent(text))
    runtime.start(chart, cwd=_cwd(tmp_path), scope="w1",
                  caps={"subagent.spawn": True, "mcp.claunch": True}, driver="w1", now=T0)
    (d,) = _state(tmp_path, "w1")["delegations"].values()
    nested = d["nested"]["scope"]
    nst = _state(tmp_path, nested)
    (req,) = _journal(tmp_path, "w1", "resource_requested")
    assert nst["parent"][runtime.LINK_MUTEX_HOLDERS] == [
        resources.owner_id(_cwd(tmp_path), _state(tmp_path, "w1")["scope"], req["instance"])]
    assert len(_journal(tmp_path, nested, "resource_reentry")) == 1
    assert not _journal(tmp_path, nested, "resource_timeout")


# -- keys and scopes -----------------------------------------------------------------


def test_scope_run_keys_apart_and_scope_repo_keys_by_the_common_git_dir(tmp_path):
    text = """
cflow: 2
name: s
nodes:
  work: {prompt: W}
body:
  - mutex: {name: k, scope: %s, wait: 30, do: [work]}
"""
    _start(tmp_path, text % "run", "w1")
    st = _start(tmp_path, text % "run", "w2")
    assert _labels(st) == ["work"]  # one key per run slot
    runs = [k for k in _table() if k.startswith("mutex:run:")]
    assert len(runs) == 2
    key = resources.make_key("repo", "k", cwd=_cwd(tmp_path), slot="", session="")
    assert key.startswith("mutex:repo:") and key.endswith(":k")


def test_an_unrendered_name_fails_the_block(tmp_path):
    text = """
cflow: 2
name: bad
params:
  x: {type: str}
nodes:
  work: {prompt: W}
body:
  - mutex: {name: "k:${params.x}", scope: machine, wait: 30, do: [work]}
"""
    st = _start(tmp_path, text, "w1")
    assert st["status"] == runtime.ST_FAILED
    assert _table() == {}


# -- compile checks (design 3.5) ---------------------------------------------------------


def _compile(body):
    return frontend.compile_text(textwrap.dedent(f"""
cflow: 2
name: c
params:
  x: {{type: str, default: q}}
nodes:
  t: {{prompt: T}}
  u: {{prompt: U}}
body:
{textwrap.indent(textwrap.dedent(body).strip(), "  ")}
"""))


def test_a_mutex_without_wait_is_refused():
    with pytest.raises(frontend.FrontendError, match="needs wait"):
        _compile("- mutex: {name: k, do: [t]}")


def test_an_unknown_scope_is_refused():
    with pytest.raises(frontend.FrontendError, match="mutex.scope"):
        _compile("- mutex: {name: k, scope: mesh, wait: 5, do: [t]}")


def test_the_same_fixed_name_nested_is_refused():
    with pytest.raises(frontend.FrontendError, match="mutex-reentry"):
        _compile("""
- mutex:
    name: k
    wait: 5
    do:
      - t
      - mutex: {name: k, wait: 5, do: [u]}
""")


def test_the_same_name_in_another_scope_or_in_else_is_not_nesting():
    _compile("""
- mutex:
    name: k
    wait: 5
    do:
      - mutex: {name: k, scope: machine, wait: 5, do: [t]}
    else:
      - mutex: {name: k, wait: 5, do: [u]}
""")


def test_par_branches_taking_fixed_names_in_opposite_orders_are_refused():
    with pytest.raises(frontend.FrontendError, match="mutex-order"):
        _compile("""
- concurrent:
    branches:
      left:
        - mutex: {name: a, wait: 5, do: [{mutex: {name: b, wait: 5, do: [t]}}]}
      right:
        - mutex: {name: b, wait: 5, do: [{mutex: {name: a, wait: 5, do: [u]}}]}
""")


def test_par_branches_taking_one_name_each_or_in_one_order_compile():
    _compile("""
- concurrent:
    branches:
      left:
        - mutex: {name: a, wait: 5, do: [{mutex: {name: b, wait: 5, do: [t]}}]}
      right:
        - mutex: {name: a, wait: 5, do: [{mutex: {name: b, wait: 5, do: [u]}}]}
      third:
        - mutex: {name: b, wait: 5, do: [t]}
""")


def test_an_expression_name_is_a_warning():
    chart = _compile('- mutex: {name: "k:${params.x}", wait: 5, do: [t]}')
    assert any("mutex-dynamic-name" in w for w in chart.warnings)


def test_check_reports_the_mutex_findings_and_outcomes():
    from claude_launcher.cflow2 import check

    chart = _compile('- mutex: {name: "k:${params.x}", wait: 5, do: [t]}')
    codes = {f.code for f in check.check(chart)}
    assert "mutex-dynamic-name" in codes
    node = next(n for n in chart.walk() if n.type == ir.T_MUTEX)
    assert {ir.OUTCOME_LOCK_TIMEOUT, ir.OUTCOME_LOCK_REENTRY} <= check._possible_outcomes(node)
