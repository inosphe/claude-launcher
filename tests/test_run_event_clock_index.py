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
