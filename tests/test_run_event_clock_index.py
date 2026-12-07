"""RunEventClock's v2 passes read each run once, and only when it was written
(claunch-1jy63.1).

The two v2 passes used to read, for every session, every run in that
session's directory and then keep the ones the session drives. Sessions
share directories, so one pass on 2026-12-04 made 46,388 state reads for
3,620 distinct runs (24.8 s of a 34 s pass). The index reads each run once
per pass and keeps what it judged between passes only while the run's
identity (checkpoint stat + SQLite change counter) is unchanged.

These pin the cost and that the cache is never stale: every write is seen on
the next pass, so an event fires on the same pass it did before.
"""

from __future__ import annotations

import textwrap

import pytest

from claude_launcher.cflow2 import frontend, runtime
from claude_launcher.cflow2.store import RunStore, session_of
from claude_launcher.daemon import cflow_clock

T0 = 1_000_000.0

WORKER = """
cflow: 2
name: t
nodes:
  intake: {prompt: I, force_target: true}
  work: {prompt: W}
  wrap: {prompt: X}
body:
  try:
    id: rounds
    loop:
      while: "true"
      max: 3
      do:
        seq:
          - intake
          - work
          - choose:
              chooser: agent
              options:
                more: {then: []}
                stop: {then: {break: rounds}}
  finally:
    seq:
      - wrap
      - choose:
          chooser: user
          prompt: the round is over -- take a new task, hold, or end?
          options:
            new-task: {then: []}
            hold: {then: []}
            end: {then: []}
"""

ONE_SHOT = """
cflow: 2
name: once
nodes:
  a: {prompt: A}
body: a
"""


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)


class _Session:
    def __init__(self, name, cwd, parent=None):
        from claude_launcher.daemon.harness import SessionDef

        self.exited = False
        self.ended_by = None
        self.held_at = None
        self.sdef = SessionDef(name=name, cwd=cwd, parent=parent)
        self.status_value = "idle"
        self.walled: list = []

    def status(self, threshold=None):
        return self.status_value

    def append_wal(self, text):
        self.walled.append(text)
        return True


class _Manager:
    def __init__(self, sessions):
        self._s = {s.sdef.name: s for s in sessions}

    def get(self, name):
        return self._s[name]

    def list(self):
        return list(self._s.values())

    def persist(self):
        pass


def _start(cwd, driver, src=WORKER, parent=""):
    chart = frontend.compile_text(textwrap.dedent(src))
    return runtime.start(chart, cwd=cwd, scope=driver, caps={}, now=T0,
                         driver=driver, driver_parent=parent)


def _report(cwd, scope, st, label):
    inst = [t["instance"] for t in st["tasks"] if t["label"] == label][0]
    return runtime.report(inst, "ok", None, cwd=cwd, scope=scope, now=T0)


def _to_end_decision(cwd, scope, st):
    st = _report(cwd, scope, st, "intake")
    st = _report(cwd, scope, st, "work")
    st = runtime.select(st["choices"][0]["instance"], "stop", cwd=cwd, scope=scope, now=T0)
    return _report(cwd, scope, st, "wrap")


def _shared_checkout(tmp_path, n):
    """``n`` sessions in one directory, each driving its own run, all with a
    live parent -- the shape that made one pass read n*n states."""
    cwd = str(tmp_path)
    (tmp_path / "boss").mkdir()
    runs = {f"w{i}": _start(cwd, f"w{i}", parent="boss") for i in range(n)}
    sessions = [_Session(name, cwd, parent="boss") for name in runs]
    sessions.append(_Session("boss", str(tmp_path / "boss")))
    return cwd, runs, cflow_clock.RunEventClock(_Manager(sessions))


def test_a_pass_reads_each_run_once_however_many_sessions_share_its_directory(tmp_path):
    cwd, runs, clock = _shared_checkout(tmp_path, 5)
    assert clock.scan() == []
    assert clock._v2_index.loads == 5           # was 5 sessions x 5 runs x 2 passes


def test_a_pass_with_no_write_reads_nothing(tmp_path):
    cwd, runs, clock = _shared_checkout(tmp_path, 3)
    clock.scan()
    clock.scan()                                # first pass's own edge writes settle
    clock.scan()
    assert clock._v2_index.loads == 0


def test_a_write_is_read_on_the_next_pass_and_its_gate_is_told_then(tmp_path):
    """The cache is the one thing that could delay an event: a gate that
    opens between two passes must reach the parent on the very next pass,
    as it did when every pass read every run."""
    cwd, runs, clock = _shared_checkout(tmp_path, 3)
    clock.scan()
    clock.scan()
    _to_end_decision(cwd, "w1", runs["w1"])
    events = clock.scan()
    assert [(e["kind"], session_of(e["scope"])) for e in events] == [("child-gate", "w1")]
    assert clock._v2_index.loads == 1           # only the run that was written


def test_a_write_that_keeps_the_file_size_is_still_seen(tmp_path):
    """The identity carries SQLite's change counter, so a commit whose file
    keeps its size and lands within the same mtime tick is still a change."""
    cwd = str(tmp_path)
    _start(cwd, "w1")
    st = RunStore(cwd, "w1")
    before = cflow_clock._v2_identity(st)
    with st.lock():
        state = st.load_state()
        state["reason"] = "x"
        st.save_state(state)
    with st.lock():
        state = st.load_state()
        state["reason"] = "y"                   # same length as "x"
        st.save_state(state)
    after = cflow_clock._v2_identity(st)
    assert before is not None and after is not None
    assert before[-1] != after[-1]              # the change counter moved


def test_a_one_shot_run_that_finishes_after_a_cached_pass_is_still_ended(tmp_path):
    cwd = str(tmp_path)
    st = _start(cwd, "w1", src=ONE_SHOT)
    session = _Session("w1", cwd)
    clock = cflow_clock.RunEventClock(_Manager([session]))
    clock.scan()
    clock.scan()
    assert clock._end_pending == []
    _report(cwd, "w1", st, "a")
    assert RunStore(cwd, "w1").load_state()["status"] == runtime.ST_DONE
    clock.scan()
    assert [p[2] for p in clock._end_pending] == [st["run"]]
    assert session.walled                       # the ending was recorded first


def test_a_run_that_leaves_the_directory_leaves_the_cache(tmp_path):
    import shutil

    cwd, runs, clock = _shared_checkout(tmp_path, 2)
    clock.scan()
    assert len(clock._v2_index._kept) == 2
    shutil.rmtree(RunStore(cwd, "w1").dir)
    clock.scan()
    assert [session_of(k[1]) for k in clock._v2_index._kept] == ["w0"]


def _slots(index, cwd):
    """A comparable picture of one directory's index answer."""
    got = index.by_driver([cwd]).get(cwd, {})
    return {d: sorted((s.scope, s.run_id, s.status, s.next_round, s.settle) for s in slots)
            for d, slots in got.items()}


def test_an_unchanged_directory_is_not_listed_again_and_old_files_are_judged_by_stat(
        tmp_path, monkeypatch):
    """Past the racy margin a pass keeps each directory's listing while its
    ``runs/`` is unchanged and identifies a run by its checkpoint's stat
    alone (claunch-lrt95.8: 1.8-3.3 s of listing and 1-1.5 s of header reads
    a pass, for nothing that changed). The margin is set to zero here so the
    files just written count as old."""
    monkeypatch.setattr(cflow_clock, "_RACY_NS", -1)
    cwd, runs, clock = _shared_checkout(tmp_path, 3)
    clock.scan()
    clock.scan()
    kinds = []
    real = cflow_clock._v2_identity
    monkeypatch.setattr(cflow_clock, "_v2_identity", lambda st: kinds.append(real(st)[0]) or real(st))
    clock.scan()
    assert clock._v2_index.listings == 0
    assert clock._v2_index.loads == 0
    assert kinds and set(kinds) == {"ckpt-stat"}  # no header read for an old checkpoint
    assert cflow_clock._v2_identity(RunStore(cwd, "w0"))[0] == "ckpt-stat"


def test_a_cached_listing_still_sees_every_kind_of_write_and_matches_a_fresh_index(
        tmp_path, monkeypatch):
    """Whatever moves in the directory -- a run written, a new slot, a slot
    whose first state lands after it was listed, a slot removed -- the kept
    index answers what a fresh one answers, on the next pass."""
    import shutil

    monkeypatch.setattr(cflow_clock, "_RACY_NS", -1)
    cwd = str(tmp_path)
    runs = {f"w{i}": _start(cwd, f"w{i}") for i in range(2)}
    index = cflow_clock._V2Index()
    assert _slots(index, cwd) == _slots(cflow_clock._V2Index(), cwd)

    _to_end_decision(cwd, "w1", runs["w1"])     # a write inside a slot
    assert _slots(index, cwd) == _slots(cflow_clock._V2Index(), cwd)
    assert index.loads == 1

    _start(cwd, "w2")                           # a new slot
    assert _slots(index, cwd) == _slots(cflow_clock._V2Index(), cwd)
    assert "w2" in {session_of(s[0]) for v in _slots(index, cwd).values() for s in v}

    # A slot listed while empty, whose run starts later without moving runs/.
    empty = RunStore(cwd, "w3").dir
    empty.mkdir(parents=True)
    _slots(index, cwd)
    runs_dir = empty.parent
    before = runs_dir.stat().st_mtime_ns
    _start(cwd, "w3")
    import os
    os.utime(runs_dir, ns=(before, before))     # the listing's stamp is unchanged
    assert _slots(index, cwd) == _slots(cflow_clock._V2Index(), cwd)
    assert "w3" in {session_of(s[0]) for v in _slots(index, cwd).values() for s in v}

    shutil.rmtree(RunStore(cwd, "w0").dir)      # a slot removed
    assert _slots(index, cwd) == _slots(cflow_clock._V2Index(), cwd)


def test_a_checkpoint_written_within_the_margin_is_read_by_its_header(tmp_path):
    """Inside the racy margin the stat could hide a second write in the same
    timestamp tick, so the identity still carries SQLite's change counter."""
    cwd = str(tmp_path)
    _start(cwd, "w1")
    assert cflow_clock._v2_identity(RunStore(cwd, "w1"))[0] == "ckpt"


def test_a_directory_without_runs_is_listed_again_once_its_first_run_starts(tmp_path, monkeypatch):
    monkeypatch.setattr(cflow_clock, "_RACY_NS", -1)
    cwd = str(tmp_path)
    index = cflow_clock._V2Index()
    assert _slots(index, cwd) == {}
    _slots(index, cwd)
    assert index.listings == 0                  # the absence is kept too
    _start(cwd, "w1")
    assert _slots(index, cwd) == _slots(cflow_clock._V2Index(), cwd) != {}


def test_a_pass_with_no_write_reads_no_rail_entry_and_a_write_is_judged_afresh(
        tmp_path, monkeypatch):
    """The owed gates are read once per run identity (claunch-lrt95.8): a
    pass that finds nothing written asks ``rail_entry`` nothing, and a run
    written between passes is judged exactly as a fresh clock judges it."""
    from claude_launcher.daemon import cflow2_web

    calls = []
    real = cflow2_web.rail_entry
    monkeypatch.setattr(cflow2_web, "rail_entry",
                        lambda cwd, scope: calls.append(scope) or real(cwd, scope))
    cwd, runs, clock = _shared_checkout(tmp_path, 3)
    clock.scan()
    clock.scan()
    calls.clear()
    clock.scan()
    assert calls == []
    _to_end_decision(cwd, "w1", runs["w1"])
    events = clock.scan()
    assert [session_of(c) for c in calls] == ["w1"]
    fresh = cflow_clock.RunEventClock(clock.manager)
    fresh.scan()
    assert clock._v2_gates == fresh._v2_gates     # the same owed gates per run
    assert [(e["kind"], session_of(e["scope"])) for e in events] == [("child-gate", "w1")]
