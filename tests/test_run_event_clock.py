"""The run event clock: an overseer hears when a run stops being its agent's.

The clock's contract is *transition, then one fyi*: entering a human gate,
finishing a recurring round, or losing the driving session gets one block
typed into the overseer (spawn parent first, mesh leader after), and a run
that merely sits — or moves between agent-actionable steps — is silence.
First sight arms rather than fires, so a daemon restart replays nothing.
``orphaned`` comes from the exit hook instead: a driver that exits with no
kill asked for, its run unfinished, is reported once to its live parent.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from claude_launcher import store
from claude_launcher.cflow import engine as cflow_engine
from claude_launcher.daemon import cflow_clock
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.mesh import Member
from claude_launcher.daemon.session import Session

import pytest

LINEAR = """
name: linear
steps:
  one:
    instructions: do one
    next: two
  two:
    instructions: do two
"""

# The gate on the SECOND step: entering it is a transition the clock can see.
GATED = """
name: gated
steps:
  one:
    instructions: do one
    next: ship
  ship:
    ask:
      prompt: ok to ship?
    instructions: ship it
"""

# The gate on the FIRST step: the run is born waiting, no transition ever.
GATED_FIRST = """
name: gatedfirst
steps:
  ship:
    ask:
      prompt: ok?
    instructions: ship it
"""

ROUNDS = """
name: rounds
recur: true
steps:
  one:
    instructions: do the round
"""


@pytest.fixture
def proj(home, tmp_path, monkeypatch):
    """An isolated project with the workflows above declared."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    d = tmp_path / "proj"
    wf = d / ".claunch" / "workflows"
    wf.mkdir(parents=True)
    for text in (LINEAR, GATED, GATED_FIRST, ROUNDS):
        name = text.split("name:", 1)[1].split()[0]
        (wf / f"{name}.yaml").write_text(text, encoding="utf-8")
    return d


class _FakeSession:
    # who asked for the ending: the real rule (first asker wins), so a test
    # reads the same record the rail draws
    note_ender = Session.note_ender

    def __init__(
        self,
        name: str,
        cwd: str,
        parent: str = None,
        *,
        keep_alive: bool = False,
        resumed_by_human: bool = False,
    ) -> None:
        self.exited = False
        self.ended_by = None
        self.sdef = SessionDef(
            name=name, cwd=cwd, parent=parent, keep_alive=keep_alive
        )
        self.resumed_by_human = resumed_by_human
        self.delivered: list = []
        self.deliver_ok = True
        # The kill-on-end half: ``append_wal`` records (and fails when
        # ``wal_ok`` is false), ``kill`` marks the end the way the clock's
        # caller would, and ``status_value`` lets a test park the driver
        # mid-turn.
        self.recorded: list = []
        self.wal_ok = True
        self.killed = False
        self.status_value = "idle"

    def status(self, threshold=None):
        return self.status_value

    async def deliver(self, text: str) -> bool:
        if not self.deliver_ok:
            return False
        self.delivered.append(text)
        return True

    def append_wal(self, text: str) -> bool:
        if not self.wal_ok:
            return False
        self.recorded.append(text)
        return True

    def kill(self, *, force: bool = False) -> None:
        self.killed = True
        self.exited = True


class _FakeManager:
    def __init__(self, sessions: dict) -> None:
        self._sessions = sessions

    def get(self, name: str):
        if name not in self._sessions:
            raise KeyError(name)
        return self._sessions[name]

    def persist(self) -> None:
        pass

    def list(self):
        return list(self._sessions.values())


class _FakeMesh:
    """Just enough of MeshManager for the leader fallback."""

    def __init__(self, memberships: dict, meshes: dict) -> None:
        self._memberships = memberships  # session -> [{mesh: ...}, ...]
        self._meshes = meshes            # name -> namespace with .members

    def meshes_for_session(self, session: str):
        return self._memberships.get(session, [])

    def get(self, name: str):
        return self._meshes[name]

    def _is_local(self, mesh, member) -> bool:
        return not member.machine


# --------------------------------------------------------------------------- #
# what fires, and when
# --------------------------------------------------------------------------- #
def test_gate_entry_fires_once_per_transition(proj):
    cwd = str(proj)
    cflow_engine.start("gated", cwd=cwd, scope="w1")
    clock = cflow_clock.RunEventClock(_FakeManager({}))
    assert clock.scan() == []                       # first sight arms
    cflow_engine.report("did one", cwd=cwd, scope="w1")
    cflow_engine.next_step(cwd=cwd, scope="w1")
    assert cflow_engine.status(cwd, scope="w1")["status"] == "waiting_approval"
    events = clock.scan()
    assert [e["kind"] for e in events] == ["human-gate"]
    assert "waiting on a human approval" in events[0]["block"]
    assert "gated/ship" in events[0]["block"]
    assert "do not clear it for them" in events[0]["block"]
    assert "status -t w1" in events[0]["block"]
    assert clock.scan() == []                       # still at the gate: not news


def test_first_sight_at_a_gate_arms_only(proj):
    """The restart trade, stated as a test: a clock that first sees a run
    already parked at its gate says nothing — the pull channel covers it."""
    cwd = str(proj)
    cflow_engine.start("gatedfirst", cwd=cwd, scope="w1")
    assert cflow_engine.status(cwd, scope="w1")["status"] == "waiting_approval"
    clock = cflow_clock.RunEventClock(_FakeManager({}))
    assert clock.scan() == []
    assert clock.scan() == []


def test_round_done_fires_once(proj):
    cwd = str(proj)
    cflow_engine.start("rounds", cwd=cwd, scope="w1")
    clock = cflow_clock.RunEventClock(_FakeManager({}))
    clock.scan()                                    # arm at the step
    cflow_engine.report("round done", cwd=cwd, scope="w1")
    cflow_engine.next_step(cwd=cwd, scope="w1")     # ends the round; recur files
    events = clock.scan()
    assert [e["kind"] for e in events] == ["round-done"]
    assert "waiting for a goal" in events[0]["block"]
    assert clock.scan() == []


def test_a_finished_nonrecurring_run_is_not_an_event(proj):
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    clock = cflow_clock.RunEventClock(_FakeManager({}))
    clock.scan()
    for summary in ("did one", "did two"):
        cflow_engine.report(summary, cwd=cwd, scope="w1")
        cflow_engine.next_step(cwd=cwd, scope="w1")
    assert clock.scan() == []


def _crash(session) -> None:
    """The process went away on its own: exited, with no kill asked for."""
    session.exited = True


def test_orphaned_is_never_read_off_state(proj):
    """A dead driver's run sitting in the registry is silence to the scan,
    first sight or not: re-reading it off state re-sent every dead run at
    every daemon boot (claunch-4i1n2). The Orphans tab is where it shows."""
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    gone = _FakeSession("w1", cwd, parent="lead")
    gone.exited = True
    lead = _FakeSession("lead", cwd)
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": gone, "lead": lead}))
    assert clock.scan() == []
    assert cflow_clock.run_orphaned(
        clock.manager, cwd, "w1", cflow_engine.status(cwd, scope="w1")
    )


def test_a_crash_mid_run_tells_the_parent_once(proj):
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    child = _FakeSession("w1", cwd, parent="lead")
    lead = _FakeSession("lead", cwd)
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": child, "lead": lead}))
    clock.scan()
    _crash(child)
    clock.session_exited(child)
    events = clock.scan()
    assert [e["kind"] for e in events] == ["orphaned"]
    assert events[0]["to"] == "lead"
    assert "without a kill request" in events[0]["block"]
    assert "linear" in events[0]["block"] and "'one'" in events[0]["block"]
    assert "respawn w1" in events[0]["block"]
    assert clock.scan() == []                       # once: the exit, not state
    assert asyncio.run(clock._deliver(events[0])) is True
    assert lead.delivered == [events[0]["block"]]


def test_a_requested_ending_is_not_reported(proj):
    """Kill, pause: somebody asked, so somebody knows."""
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    lead = _FakeSession("lead", cwd)
    killed = _FakeSession("w1", cwd, parent="lead")
    killed.kill_requested = True
    paused = _FakeSession("w1", cwd, parent="lead")
    paused.paused_at = "2026-09-27T00:00:00Z"
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": killed, "lead": lead}))
    for session in (killed, paused):
        _crash(session)
        clock.session_exited(session)
    assert clock.scan() == []


def test_a_crash_after_the_run_or_without_one_is_not_reported(proj):
    cwd = str(proj)
    lead = _FakeSession("lead", cwd)
    norun = _FakeSession("w0", cwd, parent="lead")
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    for summary in ("did one", "did two"):
        cflow_engine.report(summary, cwd=cwd, scope="w1")
        cflow_engine.next_step(cwd=cwd, scope="w1")
    assert cflow_engine.status(cwd, scope="w1")["status"] == "done"
    finished = _FakeSession("w1", cwd, parent="lead")
    clock = cflow_clock.RunEventClock(
        _FakeManager({"w0": norun, "w1": finished, "lead": lead})
    )
    clock.scan()
    for session in (norun, finished):
        _crash(session)
        clock.session_exited(session)
    assert [e for e in clock.scan() if e["kind"] == "orphaned"] == []


def test_a_crash_goes_to_the_parent_or_nobody(proj):
    """No mesh-leader fallback for this one: that fallback is where the
    reports about other trees' dead runs came from."""
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    cflow_engine.start("linear", cwd=cwd, scope="w2")
    orphan = _FakeSession("w1", cwd)                # no parent: not recorded
    child = _FakeSession("w2", cwd, parent="lead")
    lead = _FakeSession("lead", cwd)
    leader = _FakeSession("boss", cwd)
    mesh = _FakeMesh(
        {"w2": [{"mesh": "m"}]},
        {"m": SimpleNamespace(members={
            "boss": Member("boss", "boss", role="leader"),
        })},
    )
    manager = _FakeManager({"w1": orphan, "w2": child, "lead": lead, "boss": leader})
    clock = cflow_clock.RunEventClock(manager, mesh)
    for session in (orphan, child):
        _crash(session)
        clock.session_exited(session)
    lead.exited = True                              # the parent is gone too
    events = clock.scan()
    assert [e["scope"] for e in events] == ["w2"]
    assert asyncio.run(clock._deliver(events[0])) is True   # settled: dropped
    assert leader.delivered == [] and lead.delivered == []


def test_a_crash_heard_while_disabled_is_not_replayed(proj):
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    child = _FakeSession("w1", cwd, parent="lead")
    lead = _FakeSession("lead", cwd)
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": child, "lead": lead}))
    store.set_daemon_field("cflow_events", False)
    _crash(child)
    clock.session_exited(child)
    assert clock.scan() == []
    store.set_daemon_field("cflow_events", True)
    assert clock.scan() == []


def test_a_crash_whose_session_is_back_already_is_not_reported(proj):
    """Respawned (or redefined) under the same name before the next pass:
    the run has a driver again, so there is nothing to tell."""
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    old = _FakeSession("w1", cwd, parent="lead")
    lead = _FakeSession("lead", cwd)
    manager = _FakeManager({"w1": old, "lead": lead})
    clock = cflow_clock.RunEventClock(manager)
    _crash(old)
    clock.session_exited(old)
    manager._sessions["w1"] = _FakeSession("w1", cwd, parent="lead")
    assert clock.scan() == []


def test_session_shutdown_marks_the_ending_as_requested():
    """redefine, migrate, archive and clear --running end a session through
    Session.shutdown, not Session.kill."""
    from claude_launcher.daemon.session import Session

    # ``_finished``/``_finishing`` are class attributes of a real Session
    # (session.py: ``_finishing: bool = False``), so a stand-in that leaves
    # them out no longer models the object shutdown reads (claunch-rcl3h).
    fake = SimpleNamespace(exited=False, kill_requested=False, _deferred_deliveries=set(),
                           _finished=False, _finishing=False)

    def terminate(force=False):
        # The program is gone and its finish ran: a real Session sets
        # ``exited`` at the start of _finish and ``_finished`` at its end
        # (session.py:3452, :1947). The double stands for the finished one,
        # so shutdown does not enter its wait loop — that loop calls the
        # Session-only ``_exit_or``, and the wait itself is covered by
        # ``test_session_shutdown_wait``.
        fake.exited = True
        fake._finished = True

    fake.pty = SimpleNamespace(terminate=terminate)
    asyncio.run(Session.shutdown(fake, grace=0.1))
    assert fake.kill_requested is True


def test_a_redefine_is_not_reported(proj):
    """The most common of the shutdown-path endings, end to end through a
    real manager: the old incarnation's exit is not recorded at all."""
    import sys

    from claude_launcher import lineage, profile
    from claude_launcher.daemon.manager import SessionManager

    store.update(lambda doc: doc.update({"harnesses": {"py": {"command": [
        sys.executable, "-u", "-c", "import sys\nprint('READY')\nsys.stdin.read()\n",
    ]}}}))
    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")
    cwd = str(proj)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        clock = cflow_clock.RunEventClock(mgr)
        mgr.exit_hooks.append(clock.session_exited)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=cwd))
            mgr.create(SessionDef(name="w1", harness="py", cwd=cwd, parent="lead"))
            cflow_engine.start("linear", cwd=cwd, scope="w1")
            await mgr.redefine("w1", cols=100)
            assert list(clock._exits) == []
            assert [e for e in clock.scan() if e["kind"] == "orphaned"] == []
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())


def test_session_kill_marks_the_ending_as_requested():
    """Every kill verb, the beads wind-down, kill-on-end and pause end a
    session through Session.kill, so the marker is set in one place."""
    from claude_launcher.daemon.session import Session

    terminated = []
    fake = SimpleNamespace(
        exited=False, kill_requested=False,
        pty=SimpleNamespace(terminate=lambda force=False: terminated.append(force)),
    )
    Session.kill(fake)
    assert fake.kill_requested is True and terminated == [False]
    already = SimpleNamespace(exited=True, kill_requested=False, pty=None)
    Session.kill(already)
    assert already.kill_requested is False


def test_disabled_tracks_silently(proj):
    """Off means quiet, not blind: transitions in the dark are not replayed
    when the switch comes back on."""
    cwd = str(proj)
    store.set_daemon_field("cflow_events", False)
    cflow_engine.start("gated", cwd=cwd, scope="w1")
    clock = cflow_clock.RunEventClock(_FakeManager({}))
    clock.scan()
    cflow_engine.report("did one", cwd=cwd, scope="w1")
    cflow_engine.next_step(cwd=cwd, scope="w1")
    assert clock.scan() == []                       # disabled: silence
    store.set_daemon_field("cflow_events", True)
    assert clock.scan() == []                       # ...and no replay


# --------------------------------------------------------------------------- #
# who is told
# --------------------------------------------------------------------------- #
def _event(cwd: str) -> dict:
    return {"cwd": cwd, "scope": "w1", "kind": "human-gate", "block": "hello"}


def test_recipient_parent_first(proj):
    cwd = str(proj)
    boss = _FakeSession("boss", cwd)
    worker = _FakeSession("w1", cwd, parent="boss")
    clock = cflow_clock.RunEventClock(_FakeManager({"boss": boss, "w1": worker}))
    assert asyncio.run(clock._deliver(_event(cwd))) is True
    assert boss.delivered == ["hello"]


def test_recipient_falls_back_to_the_mesh_leader(proj):
    cwd = str(proj)
    worker = _FakeSession("w1", cwd, parent="boss")  # parent named, not present
    lead = _FakeSession("lead", cwd)
    mesh = _FakeMesh(
        {"w1": [{"mesh": "team", "handle": "w1", "role": "worker"}]},
        {
            "team": SimpleNamespace(
                members={
                    "lead": Member("lead", "lead", role="leader"),
                    "w1": Member("w1", "w1", role="worker"),
                }
            )
        },
    )
    clock = cflow_clock.RunEventClock(
        _FakeManager({"w1": worker, "lead": lead}), mesh
    )
    assert asyncio.run(clock._deliver(_event(cwd))) is True
    assert lead.delivered == ["hello"]


def test_no_overseer_settles_by_dropping(proj):
    clock = cflow_clock.RunEventClock(_FakeManager({}))
    assert asyncio.run(clock._deliver(_event(str(proj)))) is True


def test_failed_delivery_keeps_the_debt(proj):
    cwd = str(proj)
    boss = _FakeSession("boss", cwd)
    boss.deliver_ok = False
    worker = _FakeSession("w1", cwd, parent="boss")
    clock = cflow_clock.RunEventClock(_FakeManager({"boss": boss, "w1": worker}))
    event = _event(cwd)
    assert asyncio.run(clock._deliver(event)) is False   # held...
    boss.deliver_ok = True
    assert asyncio.run(clock._deliver(event)) is True    # ...and lands later
    assert boss.delivered == ["hello"]


# --------------------------------------------------------------------------- #
# the pull-side summary (the children API view)
# --------------------------------------------------------------------------- #
def test_run_summary_maps_only_the_sessions_own_run(proj):
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    out = cflow_clock.run_summary("w1", cwd)
    assert out["workflow"] == "linear"
    assert out["status"] == "step"
    assert out["step"] == "one"
    assert out["run"]
    # another scope, another directory, no directory: not this session's run
    assert cflow_clock.run_summary("w2", cwd) is None
    assert cflow_clock.run_summary("w1", str(proj.parent)) is None
    assert cflow_clock.run_summary("w1", "") is None


def test_run_summary_shows_the_recur_wait(proj):
    cwd = str(proj)
    cflow_engine.start("rounds", cwd=cwd, scope="w1")
    cflow_engine.report("round done", cwd=cwd, scope="w1")
    cflow_engine.next_step(cwd=cwd, scope="w1")
    out = cflow_clock.run_summary("w1", cwd)
    # recur records the workflow by the name the round ran under, and the
    # summary passes the record through rather than prettifying it
    assert out["pending_start"]["by"] == "recur"
    assert out["pending_start"]["workflow"] == "rounds"


# --------------------------------------------------------------------------- #
# kill-on-end: a finished ONE-SHOT run gets its session reaped — record first
# --------------------------------------------------------------------------- #
def _finish_linear(cwd: str, scope: str = "w1") -> None:
    """Advance the two-step LINEAR workflow all the way to ``done``."""
    for summary in ("did one", "did two"):
        cflow_engine.report(summary, cwd=cwd, scope=scope)
        cflow_engine.next_step(cwd=cwd, scope=scope)


def _run_id(cwd: str, scope: str = "w1") -> str:
    return cflow_engine.status(cwd, scope=scope)["run"]


def test_kill_on_end_records_then_ends(proj):
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    worker = _FakeSession("w1", cwd)
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker}))
    clock.scan()                                # arm at the step
    _finish_linear(cwd)
    run_id = _run_id(cwd)
    assert clock.scan() == []                   # not an overseer event
    assert len(worker.recorded) == 1            # the WAL landed first
    assert "session ended" in worker.recorded[0]
    assert [s[1] for s in clock._end_pending] == ["w1"]
    asyncio.run(clock._finish_end(cwd, "w1", run_id))
    assert worker.killed is True
    assert worker.exited is True
    assert worker.ended_by == {"kind": "cflow", "name": "w1", "reason": "kill-on-end"}
    assert clock.scan() == []                   # marked — never replayed


def test_kill_on_end_record_failure_leaves_session_alive(proj):
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    worker = _FakeSession("w1", cwd)
    worker.wal_ok = False
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker}))
    clock.scan()
    _finish_linear(cwd)
    assert clock.scan() == []
    assert clock._end_pending == []             # no kill queued
    assert worker.recorded == []
    assert worker.killed is False
    assert worker.exited is False               # the session survives
    assert clock.scan() == []                   # and it is not retried


def test_kill_on_end_skips_a_recurring_round(proj):
    cwd = str(proj)
    cflow_engine.start("rounds", cwd=cwd, scope="w1")
    worker = _FakeSession("w1", cwd)
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker}))
    clock.scan()
    cflow_engine.report("round done", cwd=cwd, scope="w1")
    cflow_engine.next_step(cwd=cwd, scope="w1")
    events = clock.scan()
    assert [e["kind"] for e in events] == ["round-done"]  # recur is an EVENT
    assert worker.recorded == []                 # ...never a kill-on-end
    assert clock._end_pending == []
    assert worker.killed is False


def test_kill_on_end_skips_a_session_that_already_exited(proj):
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    gone = _FakeSession("w1", cwd)
    gone.exited = True
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": gone}))
    # The run finished while the clock was away (a restart): first sight at
    # done, session already gone — there is nothing to record into or to reap.
    _finish_linear(cwd)
    assert clock.scan() == []
    assert gone.recorded == []
    assert gone.killed is False


def test_kill_on_end_judges_again_once_a_held_session_wakes(proj):
    """claunch-u9m6z: right after a boot a done run's session may be held or
    still queued for a delayed restore. The first pass finds no running
    session; that must not exempt the run, or the session -- woken later by
    the restore queue or a mesh delivery -- stays alive with its run done
    until the next boot (s122). The wake here is one nobody asked for
    (resumed_by_human stays False); that a mesh or restore-queue wake leaves
    it False is test_session_hold's
    test_only_a_person_s_wake_marks_the_session_resumed_by_human."""
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    _finish_linear(cwd)
    worker = _FakeSession("w1", cwd)
    worker.exited = True                          # held / not restored yet
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker}))
    assert clock.scan() == []
    assert worker.recorded == []
    assert clock._end_pending == []
    assert clock.scan() == []                     # still asleep: still nothing
    assert clock._end_pending == []

    worker.exited = False                         # woken
    assert clock.scan() == []
    assert len(worker.recorded) == 1
    assert "session ended" in worker.recorded[0]
    assert [s[1] for s in clock._end_pending] == ["w1"]
    asyncio.run(clock._finish_end(cwd, "w1", _run_id(cwd)))
    assert worker.killed is True
    clock._end_pending.clear()
    assert clock.scan() == []                     # judged once, now marked
    assert clock._end_pending == []
    assert len(worker.recorded) == 1


def test_kill_on_end_after_a_wake_still_defers_to_a_person(proj):
    """The retry does not override claunch-dgnv.1: a session a person
    respawned after the run finished is recorded on its first live pass and
    the kill is called off, exactly as when the clock saw it alive at once."""
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    _finish_linear(cwd)
    worker = _FakeSession("w1", cwd)
    worker.exited = True
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker}))
    clock.scan()
    worker.exited = False                         # a person respawned it
    worker.resumed_by_human = True
    clock.scan()
    assert [s[1] for s in clock._end_pending] == ["w1"]
    asyncio.run(clock._finish_end(cwd, "w1", _run_id(cwd)))
    assert worker.killed is False
    assert "respawned" in worker.recorded[-1]


def test_kill_on_end_keep_alive_records_but_ends_nothing(proj):
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    worker = _FakeSession("w1", cwd, keep_alive=True)
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker}))
    clock.scan()
    _finish_linear(cwd)
    assert clock.scan() == []
    assert len(worker.recorded) == 1            # the record is still written
    assert "keep-alive" in worker.recorded[0]
    assert [s[1] for s in clock._end_pending] == ["w1"]
    asyncio.run(clock._finish_end(cwd, "w1", _run_id(cwd)))
    assert worker.killed is False               # ...but nothing is ended
    assert worker.exited is False


def test_kill_on_end_defers_to_a_person_who_just_respawned_it(proj):
    """claunch-dgnv.1: a person respawning the session after the run
    finished is a signal of its own, independent of keep_alive -- it holds
    off this one kill and corrects the transcript, without the session
    ever having to opt into keep_alive."""
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    worker = _FakeSession("w1", cwd)
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker}))
    clock.scan()
    _finish_linear(cwd)
    run_id = _run_id(cwd)
    assert clock.scan() == []
    assert "session ended" in worker.recorded[0]  # the scan's notice landed
    worker.resumed_by_human = True                # ...then a person respawned it
    asyncio.run(clock._finish_end(cwd, "w1", run_id))
    assert worker.killed is False                 # ...so the kill is called off
    assert worker.exited is False
    assert len(worker.recorded) == 2              # and the transcript says why
    assert "respawned" in worker.recorded[1]


def test_kill_on_end_resumed_by_human_lapses_on_the_next_incarnation(proj):
    """The deference is one-time: a fresh Session (a restart's own unattended
    restore_all, never a person asking) starts with resumed_by_human False,
    so the same still-done run is judged again from scratch."""
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    worker = _FakeSession("w1", cwd, resumed_by_human=True)
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker}))
    clock.scan()
    _finish_linear(cwd)
    run_id = _run_id(cwd)
    clock.scan()
    asyncio.run(clock._finish_end(cwd, "w1", run_id))
    assert worker.killed is False                 # deferred, same as above

    # A restart: fresh clock (in-memory _end_done gone) and a fresh Session
    # auto-restored by restore_all, which never sets the flag.
    restarted = _FakeSession("w1", cwd)
    assert restarted.resumed_by_human is False
    clock2 = cflow_clock.RunEventClock(_FakeManager({"w1": restarted}))
    clock2.scan()                                  # the run is still "done"
    assert [s[1] for s in clock2._end_pending] == ["w1"]
    asyncio.run(clock2._finish_end(cwd, "w1", run_id))
    assert restarted.killed is True                # ...and this time it ends


def test_kill_on_end_waits_out_a_busy_turn_then_kills(proj):
    cwd = str(proj)
    store.set_daemon_field("cflow_kill_on_end_grace", 0.3)
    try:
        cflow_engine.start("linear", cwd=cwd, scope="w1")
        worker = _FakeSession("w1", cwd)
        worker.status_value = "busy"            # the finishing turn is running
        clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker}))
        clock.scan()
        _finish_linear(cwd)
        assert clock.scan() == []
        assert len(worker.recorded) == 1
        assert worker.killed is False           # not cut mid-turn
        asyncio.run(clock._finish_end(cwd, "w1", _run_id(cwd)))
        assert worker.killed is True            # the cap, then ended
    finally:
        store.set_daemon_field("cflow_kill_on_end_grace", None)


def test_kill_on_end_disabled_tracks_silently(proj):
    cwd = str(proj)
    store.set_daemon_field("cflow_kill_on_end", False)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    worker = _FakeSession("w1", cwd)
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker}))
    clock.scan()
    _finish_linear(cwd)
    assert clock.scan() == []                   # off: silence
    assert worker.recorded == []
    assert clock._end_pending == []
    store.set_daemon_field("cflow_kill_on_end", True)
    assert clock.scan() == []                   # ...and no replay
    assert worker.recorded == []
    assert worker.killed is False


# --------------------------------------------------------------------------- #
# the ending notice: the overseer hears that the session is gone
# --------------------------------------------------------------------------- #


def test_kill_on_end_tells_the_overseer_the_session_ended(proj):
    """The kill is silent to everyone but the session that dies.

    ``end_block`` goes into the dying session's OWN transcript, which no peer
    reads, so before this the first anyone learned of the kill was a message
    that never landed. The overseer is told after the kill lands, through the
    same debt queue the other events use.
    """
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    boss = _FakeSession("boss", cwd)
    worker = _FakeSession("w1", cwd, parent="boss")
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker, "boss": boss}))
    clock.scan()
    _finish_linear(cwd)
    assert clock.scan() == []
    assert clock._debt == []                    # nothing yet: the kill is next
    asyncio.run(clock._finish_end(cwd, "w1", _run_id(cwd), "linear"))
    assert worker.killed is True
    assert [e["kind"] for e in clock._debt] == ["session-ended"]
    assert asyncio.run(clock._deliver(clock._debt[0])) is True
    block = boss.delivered[0]
    assert "session: w1" in block
    assert "ENDED" in block
    # ...and what the reader is to do instead of messaging it.
    assert "queued" in block and "claunch respawn w1" in block


def test_the_ending_notice_names_the_workflow_the_scan_queued(proj):
    """The workflow name travels with the queued end-sequence.

    ``_finish_end`` runs after the run is done and cannot read the position
    back, so a notice composed there would say '?' unless the scan hands the
    name over with the queue entry.
    """
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    worker = _FakeSession("w1", cwd)
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker}))
    clock.scan()
    _finish_linear(cwd)
    clock.scan()
    assert clock._end_pending == [(cwd, "w1", _run_id(cwd), "linear")]


def test_no_ending_notice_when_keep_alive_kept_the_session(proj):
    """Nothing ended, so nothing is announced — the peers can still reach it."""
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    worker = _FakeSession("w1", cwd, keep_alive=True)
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker}))
    clock.scan()
    _finish_linear(cwd)
    clock.scan()
    asyncio.run(clock._finish_end(cwd, "w1", _run_id(cwd), "linear"))
    assert worker.killed is False
    assert clock._debt == []


def test_the_ending_notice_is_not_gated_on_cflow_events(proj):
    """``cflow_events`` mutes transitions; a session disappearing is not one.

    The switch that governs the ending is ``cflow_kill_on_end`` — the one that
    caused the kill. Muting the notice with the other switch would restore
    exactly the silence being fixed: the daemon ends a session and the peers
    find out by talking to a closed terminal.
    """
    cwd = str(proj)
    store.set_daemon_field("cflow_events", False)
    try:
        cflow_engine.start("linear", cwd=cwd, scope="w1")
        worker = _FakeSession("w1", cwd)
        clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker}))
        clock.scan()
        _finish_linear(cwd)
        clock.scan()
        asyncio.run(clock._finish_end(cwd, "w1", _run_id(cwd), "linear"))
        assert [e["kind"] for e in clock._debt] == ["session-ended"]
    finally:
        store.set_daemon_field("cflow_events", True)


def test_a_failed_kill_announces_nothing(proj):
    """A session that is still alive must not be reported as ended."""
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    worker = _FakeSession("w1", cwd)

    def boom(*, force: bool = False):
        raise RuntimeError("pty is wedged")

    worker.kill = boom
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker}))
    clock.scan()
    _finish_linear(cwd)
    clock.scan()
    asyncio.run(clock._finish_end(cwd, "w1", _run_id(cwd), "linear"))
    assert worker.exited is False
    assert clock._debt == []


# --------------------------------------------------------------------------- #
# kill-on-end for cflow v2 runs (claunch-du6mx): same contract, v2 slots
# --------------------------------------------------------------------------- #
V2_ONE = """\
cflow: 2
name: v2one
nodes:
  a: {prompt: A}
body: a
"""

V2_RECUR = """\
cflow: 2
name: v2rounds
recur: true
nodes:
  a: {prompt: A}
body: a
"""


def _v2_finish(cwd: str, scope: str, src: str = V2_ONE, driver: str = None) -> str:
    """Start a one-node v2 run in (cwd, scope), report its task, return its id."""
    from claude_launcher.cflow2 import frontend, runtime as v2

    st = v2.start(frontend.compile_text(src), cwd=cwd, scope=scope, caps={},
                  driver=driver or scope)
    st = v2.report(st["tasks"][0]["instance"], cwd=cwd, scope=scope)
    assert st["status"] == "done"
    return st["run"]


def test_v2_kill_on_end_records_then_ends(proj):
    cwd = str(proj)
    run_id = _v2_finish(cwd, "w1")
    worker = _FakeSession("w1", cwd)
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker}))
    assert clock.scan() == []                   # first sight at done mops up
    assert len(worker.recorded) == 1
    assert "session ended" in worker.recorded[0]
    assert run_id in worker.recorded[0]
    assert "v2one" in worker.recorded[0]
    [(q_cwd, q_scope, q_run, q_wf, q_reap, q_slot)] = clock._end_pending
    assert (q_scope, q_run, q_wf, q_reap) == ("w1", run_id, "v2one", True)
    assert q_slot[1] == "w1@main"
    asyncio.run(clock._finish_end(q_cwd, q_scope, q_run, q_wf))
    assert worker.killed is True
    clock._end_pending.clear()
    worker.exited = False                       # even if it were back...
    clock.scan()
    assert len(worker.recorded) == 1            # ...the run is never replayed
    assert clock._end_pending == []


def test_v2_kill_on_end_skips_a_live_run(proj):
    from claude_launcher.cflow2 import frontend, runtime as v2

    cwd = str(proj)
    v2.start(frontend.compile_text(V2_ONE), cwd=cwd, scope="w1", caps={}, driver="w1")
    worker = _FakeSession("w1", cwd)
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker}))
    clock.scan()
    assert worker.recorded == [] and clock._end_pending == []


def test_v2_kill_on_end_skips_a_recurring_run(proj):
    cwd = str(proj)
    _v2_finish(cwd, "w1", V2_RECUR)
    worker = _FakeSession("w1", cwd)
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker}))
    clock.scan()
    assert worker.recorded == [] and clock._end_pending == []


def test_v2_kill_on_end_ignores_another_drivers_run(proj):
    cwd = str(proj)
    _v2_finish(cwd, "other", driver="other")    # same directory, not w1's run
    worker = _FakeSession("w1", cwd)
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker}))
    clock.scan()
    assert worker.recorded == [] and clock._end_pending == []


def test_v2_kill_on_end_keep_alive_records_but_ends_nothing(proj):
    cwd = str(proj)
    _v2_finish(cwd, "w1")
    worker = _FakeSession("w1", cwd, keep_alive=True)
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker}))
    clock.scan()
    assert len(worker.recorded) == 1 and "keep-alive" in worker.recorded[0]
    [queued] = clock._end_pending
    asyncio.run(clock._finish_end(*queued[:4]))
    assert worker.killed is False


def test_v2_kill_on_end_record_failure_leaves_session_alive(proj):
    cwd = str(proj)
    _v2_finish(cwd, "w1")
    worker = _FakeSession("w1", cwd)
    worker.wal_ok = False
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker}))
    clock.scan()
    assert clock._end_pending == [] and worker.killed is False


def test_v2_kill_on_end_disabled_tracks_silently(proj):
    cwd = str(proj)
    _v2_finish(cwd, "w1")
    worker = _FakeSession("w1", cwd)
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": worker}))
    store.set_daemon_field("cflow_kill_on_end", False)
    try:
        clock.scan()
    finally:
        store.set_daemon_field("cflow_kill_on_end", True)
    assert worker.recorded == []
    clock.scan()                                # toggled back on: no replay
    assert worker.recorded == [] and clock._end_pending == []


# --------------------------------------------------------------------------- #
# claunch-du6mx.1: the v2 end-sequence ends the driver's own reviewers first
# --------------------------------------------------------------------------- #
class _TreeManager(_FakeManager):
    def children(self, name: str):
        return [n for n, s in self._sessions.items() if s.sdef.parent == name]


def _reviewer_tree(cwd: str, *, keep_alive: bool = False):
    order: list = []
    sessions = {
        "w1": _FakeSession("w1", cwd, keep_alive=keep_alive),
        "w1-rev": _FakeSession("w1-rev", cwd, parent="w1"),
        "w1-kid": _FakeSession("w1-kid", cwd, parent="w1"),
        "w1-kid-rev": _FakeSession("w1-kid-rev", cwd, parent="w1-kid"),
    }
    for name, s in sessions.items():
        def kill(*, force=False, s=s, name=name):
            order.append(name)
            s.killed = s.exited = True
        s.kill = kill
    mesh = _FakeMesh(
        {
            "w1": [{"mesh": "m", "role": "worker"}],
            "w1-rev": [{"mesh": "m", "role": "reviewer"}],
            "w1-kid": [{"mesh": "m", "role": "worker"}],
            "w1-kid-rev": [{"mesh": "m", "role": "reviewer"}],
        },
        {},
    )
    clock = cflow_clock.RunEventClock(_TreeManager(sessions), mesh)
    return clock, sessions, order


def test_v2_end_ends_the_drivers_own_reviewer_first(proj):
    cwd = str(proj)
    _v2_finish(cwd, "w1")
    clock, sessions, order = _reviewer_tree(cwd)
    clock.scan()
    [queued] = clock._end_pending
    # the slot re-read beside the kill finds the same run: the end goes on
    asyncio.run(clock._finish_end(*queued[:4], reap_reviewers=queued[4],
                                  v2_slot=queued[5]))
    assert order == ["w1-rev", "w1"]            # reviewer before its driver
    assert sessions["w1-kid"].exited is False   # a worker child is not ours
    assert sessions["w1-kid-rev"].exited is False  # nor a grandchild reviewer


def test_v2_end_records_cflow_as_the_ender_of_driver_and_reviewer(proj):
    # claunch-o6xws: the rail says who ended a session; for this path it is
    # the run, named by its driver, with the reason each kill was for.
    cwd = str(proj)
    _v2_finish(cwd, "w1")
    clock, sessions, order = _reviewer_tree(cwd)
    clock.scan()
    [queued] = clock._end_pending
    asyncio.run(clock._finish_end(*queued[:4], reap_reviewers=queued[4]))
    assert order == ["w1-rev", "w1"]
    assert sessions["w1"].ended_by == {
        "kind": "cflow", "name": "w1", "reason": "kill-on-end"}
    assert sessions["w1-rev"].ended_by == {
        "kind": "cflow", "name": "w1", "reason": "reviewer-reap"}
    assert sessions["w1-kid"].ended_by is None   # not ended, nothing recorded


def test_v2_end_keep_alive_ends_the_reviewer_but_not_the_driver(proj):
    # claunch-472wq.1: keep-alive holds off the driver's kill, not the run's
    # end -- the reviewer was there for that run.
    cwd = str(proj)
    _v2_finish(cwd, "w1")
    clock, sessions, order = _reviewer_tree(cwd, keep_alive=True)
    clock.scan()
    [queued] = clock._end_pending
    asyncio.run(clock._finish_end(*queued[:4], reap_reviewers=queued[4]))
    assert order == ["w1-rev"]
    assert sessions["w1-rev"].ended_by == {
        "kind": "cflow", "name": "w1", "reason": "reviewer-reap"}
    assert sessions["w1-kid"].exited is False
    assert sessions["w1-kid-rev"].exited is False


def test_v2_end_resumed_by_human_ends_the_reviewer_but_not_the_driver(proj):
    cwd = str(proj)
    _v2_finish(cwd, "w1")
    clock, sessions, order = _reviewer_tree(cwd)
    sessions["w1"].resumed_by_human = True
    clock.scan()
    [queued] = clock._end_pending
    asyncio.run(clock._finish_end(*queued[:4], reap_reviewers=queued[4]))
    assert order == ["w1-rev"]
    assert sessions["w1-kid"].exited is False
    assert sessions["w1-kid-rev"].exited is False


def test_v2_end_is_called_off_when_a_new_run_took_the_slot(proj):
    """claunch-5aysr (s712, 2026-10-16 04:36): the run finished, the scan
    recorded the end, settle's new-task started the next run in the same
    slot -- and the kill, after its idle wait, ended the session under the
    new run. The slot is read again beside the kill: a new run there calls
    the end off, reviewers included (they may be the new run's), and the
    session's record gets the correction."""
    from claude_launcher.cflow2 import frontend, runtime as v2

    cwd = str(proj)
    old = _v2_finish(cwd, "w1")
    clock, sessions, order = _reviewer_tree(cwd)
    clock.scan()
    [queued] = clock._end_pending
    new = v2.start(frontend.compile_text(V2_ONE), cwd=cwd, scope="w1", caps={},
                   driver="w1")["run"]
    assert new != old
    asyncio.run(clock._finish_end(*queued[:4], reap_reviewers=queued[4],
                                  v2_slot=queued[5]))
    assert order == []
    assert sessions["w1"].ended_by is None
    recorded = sessions["w1"].recorded
    assert len(recorded) == 2 and "session ended" in recorded[0]
    assert "superseded" in recorded[1]
    assert f"run: {old}" in recorded[1] and f"next run: {new}" in recorded[1]


def test_a_successor_run_has_the_settle_reaped_reviewers_asked_back(proj):
    """claunch-4hpjw: the settle reap ended the finished run's reviewer; when
    the same driver's next run takes the slot, the clock hands that reviewer
    to ``on_successor`` (the daemon's reviewer recycle files the resume
    request). Once: the record is consumed by the end it belongs to."""
    from claude_launcher.cflow2 import frontend, runtime as v2

    cwd = str(proj)
    old = _v2_finish(cwd, "w1")
    clock, sessions, order = _reviewer_tree(cwd)
    clock._settle_pending.append(("w1", old, frozenset()))
    clock.scan()
    queued = clock._end_pending[-1]
    clock._end_pending.clear()

    async def drain():
        clock._drain_ends()

    asyncio.run(drain())
    assert clock._settle_reaped == {("w1", old): ["w1-rev"]}
    calls = []

    async def on_successor(*args):
        calls.append(args)

    clock.on_successor = on_successor
    new = v2.start(frontend.compile_text(V2_ONE), cwd=cwd, scope="w1", caps={},
                   driver="w1")["run"]
    asyncio.run(clock._finish_end(*queued[:4], reap_reviewers=queued[4],
                                  v2_slot=queued[5]))
    assert calls == [("w1", old, new, queued[5], ["w1-rev"])]
    assert clock._settle_reaped == {}


def test_v2_end_is_held_when_the_next_run_failed_to_start(proj):
    """claunch-jlr6m (s7098, 2026-11-18 14:02): the run finished, the driver's
    flow_start of the next run was refused (a definition that did not
    compile), and kill-on-end ended the session three minutes later with
    nobody told. A failed start recorded in the slot after the run holds the
    end for a person; the record gets the correction and the viewer an
    error notice."""
    from claude_launcher.cflow2 import runtime as v2, start_failure

    cwd = str(proj)
    old = _v2_finish(cwd, "w1")
    clock, sessions, order = _reviewer_tree(cwd)
    notices: list = []
    sessions["w1"].notify = lambda text, **kw: notices.append((text, kw)) or 1
    clock.scan()
    [queued] = clock._end_pending
    start_failure.record(cwd, "w1", workflow="improv-worker-v2",
                         error="improv-worker-v2.yaml:255: unknown precheck 'fork'",
                         session="w1", live_statuses=v2.LIVE_STATUSES)
    asyncio.run(clock._finish_end(*queued[:4], reap_reviewers=queued[4],
                                  v2_slot=queued[5]))
    assert "w1" not in order and sessions["w1"].ended_by is None
    assert order == ["w1-rev"]          # the done run's reviewer still goes
    recorded = sessions["w1"].recorded
    assert len(recorded) == 2 and "session ended" in recorded[0]
    assert "withdrawn" in recorded[1] and f"run: {old}" in recorded[1]
    assert "unknown precheck 'fork'" in recorded[1]
    [(text, kw)] = notices
    assert kw.get("level") == "error" and "run start failed" in text


def test_v2_end_goes_ahead_when_the_recorded_failure_is_older_than_the_run(proj):
    # A failure written before this run started belongs to another run: it
    # does not hold this run's end.
    from claude_launcher.cflow2 import runtime as v2, start_failure

    cwd = str(proj)
    start_failure.record(cwd, "w1", workflow="w", error="old",
                         live_statuses=v2.LIVE_STATUSES)
    _v2_finish(cwd, "w1")
    clock, sessions, order = _reviewer_tree(cwd)
    clock.scan()
    [queued] = clock._end_pending
    asyncio.run(clock._finish_end(*queued[:4], reap_reviewers=queued[4],
                                  v2_slot=queued[5]))
    assert "w1" in order


def test_a_finished_run_without_a_successor_asks_nobody_back(proj):
    cwd = str(proj)
    old = _v2_finish(cwd, "w1")
    clock, sessions, order = _reviewer_tree(cwd)
    clock._settle_reaped[("w1", old)] = ["w1-rev"]
    calls = []

    async def on_successor(*args):
        calls.append(args)

    clock.on_successor = on_successor
    clock.scan()
    [queued] = clock._end_pending
    asyncio.run(clock._finish_end(*queued[:4], reap_reviewers=queued[4],
                                  v2_slot=queued[5]))
    assert calls == []
    assert clock._settle_reaped == {}


V2_SETTLE = """\
cflow: 2
name: v2settle
collections:
  signals: {kind: log, item: {name: str}, lifecycle: {inherit: true}}
nodes:
  work: {prompt: W}
  settle:
    prompt: S
    do:
      - {push: {to: signals, item: {name: "'settle'"}}, at: enter}
body: [work, settle]
"""


def test_settle_reap_skips_the_record_the_next_run_inherited(proj, monkeypatch):
    """claunch-5aysr: ``signals`` is inherited, so a run settle's new-task
    starts in the same slot begins holding the previous run's ``settle``
    record. Through the scan, that record must not end the reviewer the new
    run spawned; the run's own record does."""
    from datetime import datetime, timedelta, timezone

    from claude_launcher.cflow2 import asks, frontend, runtime as v2, store as v2_store

    monkeypatch.setattr(asks, "pending_for", lambda name: [])
    cwd = str(proj)
    chart = frontend.compile_text(V2_SETTLE)
    st = v2.start(chart, cwd=cwd, scope="w1", caps={}, driver="w1")
    st = v2.report(st["tasks"][0]["instance"], cwd=cwd, scope="w1")
    clock, sessions, order = _reviewer_tree(cwd)
    clock.scan()                                # control: this run's record
    assert [(d, keep) for d, _run, keep in clock._settle_pending] == [("w1", frozenset())]
    st = v2.report(st["tasks"][0]["instance"], cwd=cwd, scope="w1")
    assert st["status"] == "done"
    # The next run starts later than the record was written, as it does
    # after a person's end-decision; stamps are whole seconds.
    later = (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat(timespec="seconds")
    monkeypatch.setattr(v2_store, "utcnow", lambda: later)
    st = v2.start(chart, cwd=cwd, scope="w1", caps={}, driver="w1")
    inherited = st["collections"]["signals"]["items"]
    assert [r["name"] for r in inherited] == ["settle"]
    clock, sessions, order = _reviewer_tree(cwd)
    clock.scan()
    assert clock._settle_pending == []
    assert order == [] and sessions["w1-rev"].exited is False


def test_v2_end_keep_alive_without_the_flag_ends_no_reviewer(proj):
    # The flag is the v2 queue's; a caller that does not pass it (the v1
    # end-sequence) keeps its reviewers as before.
    cwd = str(proj)
    _v2_finish(cwd, "w1")
    clock, sessions, order = _reviewer_tree(cwd, keep_alive=True)
    clock.scan()
    [queued] = clock._end_pending
    asyncio.run(clock._finish_end(*queued[:4]))
    assert order == []


# --------------------------------------------------------------------------- #
# claunch-472wq.1: any exit of the parent ends its own reviewers
# --------------------------------------------------------------------------- #
def _exit(session, *, requested: bool) -> None:
    session.exited = True
    session.kill_requested = requested


def test_parent_kill_ends_its_own_reviewer_only(proj):
    clock, sessions, order = _reviewer_tree(str(proj))
    _exit(sessions["w1"], requested=True)
    clock.session_exited(sessions["w1"])
    assert order == ["w1-rev"]
    assert sessions["w1-rev"].ended_by == {
        "kind": "cflow", "name": "w1", "reason": "parent-exited"}
    assert sessions["w1-kid"].exited is False       # a worker child stays
    assert sessions["w1-kid-rev"].exited is False   # so does a grandchild
    assert list(clock._exits) == []                 # asked-for: no orphan push


def test_parent_crash_ends_its_reviewer_and_is_still_reported(proj):
    clock, sessions, order = _reviewer_tree(str(proj))
    sessions["w1"].sdef = SessionDef(name="w1", cwd=str(proj), parent="lead")
    _exit(sessions["w1"], requested=False)
    clock.session_exited(sessions["w1"])
    assert order == ["w1-rev"]
    assert [e[0] for e in clock._exits] == ["w1"]


def test_paused_parent_keeps_its_reviewer(proj):
    clock, sessions, order = _reviewer_tree(str(proj))
    _exit(sessions["w1"], requested=True)
    sessions["w1"].paused_at = "2026-10-15T00:00:00+00:00"
    clock.session_exited(sessions["w1"])
    assert order == []


def test_reviewer_exit_ends_nothing_above_it(proj):
    clock, sessions, order = _reviewer_tree(str(proj))
    _exit(sessions["w1-kid-rev"], requested=True)
    clock.session_exited(sessions["w1-kid-rev"])
    assert order == []
    assert sessions["w1-kid"].exited is False and sessions["w1"].exited is False


def test_parent_exit_without_a_mesh_ends_nothing(proj):
    clock, sessions, order = _reviewer_tree(str(proj))
    clock.mesh = None
    _exit(sessions["w1"], requested=True)
    clock.session_exited(sessions["w1"])
    assert order == []


def test_parent_exit_through_a_real_manager(proj):
    """End to end on the py harness: a kill of the parent ends its reviewer
    child; a hold and a redefine (relaunch) of the parent do not reach the
    exit hook, so the reviewer stays. A daemon shutdown is the manager's
    own guard (test_basetemp_reaper: a daemon shutdown runs no exit hooks).
    """
    import sys

    from claude_launcher import lineage, profile
    from claude_launcher.daemon.manager import SessionManager

    store.update(lambda doc: doc.update({"harnesses": {"py": {"command": [
        sys.executable, "-u", "-c", "import sys\nprint('READY')\nsys.stdin.read()\n",
    ]}}}))
    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")
    cwd = str(proj)
    mesh = _FakeMesh(
        {
            "lead": [{"mesh": "m", "role": "worker"}],
            "lead-rev": [{"mesh": "m", "role": "reviewer"}],
            "lead-kid": [{"mesh": "m", "role": "worker"}],
        },
        {},
    )

    async def exited(session):
        await session.wait_for("exited", timeout=10.0, threshold=0.5)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mgr.resumable = lambda s: True
        clock = cflow_clock.RunEventClock(mgr, mesh)
        mgr.exit_hooks.append(clock.session_exited)
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=cwd))
            mgr.create(SessionDef(name="lead-rev", harness="py", cwd=cwd, parent="lead"))
            mgr.create(SessionDef(name="lead-kid", harness="py", cwd=cwd, parent="lead"))

            await mgr.redefine("lead", cols=100)
            assert not mgr.get("lead-rev").exited

            mgr.hold("lead", reason="idle")
            await exited(mgr.get("lead"))
            assert mgr.get("lead").held_at
            await asyncio.sleep(0.3)
            assert not mgr.get("lead-rev").exited

            await mgr.wake_async("lead")
            mgr.kill("lead")
            await exited(mgr.get("lead"))
            await exited(mgr.get("lead-rev"))
            assert mgr.get("lead-rev").ended_by == {
                "kind": "cflow", "name": "lead", "reason": "parent-exited"}
            assert not mgr.get("lead-kid").exited
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())


def test_drain_ends_passes_the_reviewer_flag(proj):
    cwd = str(proj)
    _v2_finish(cwd, "w1")
    clock, sessions, order = _reviewer_tree(cwd)
    clock.scan()

    async def drain():
        clock._drain_ends()
        await asyncio.gather(*clock._end_tasks)

    asyncio.run(drain())
    assert order == ["w1-rev", "w1"]


def test_v1_end_leaves_reviewers_alone(proj):
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    clock, sessions, order = _reviewer_tree(cwd)
    clock.scan()
    _finish_linear(cwd)
    clock.scan()
    [queued] = clock._end_pending
    assert len(queued) == 4                     # the v1 queue entry has no flag

    async def drain():
        clock._drain_ends()
        await asyncio.gather(*clock._end_tasks)

    asyncio.run(drain())
    assert order == ["w1"]


# --------------------------------------------------------------------------- #
# claunch-pbh7k: a session delegation's child runs oneshot-job-v2; choosing
# done in its finish is what ends the child (the v2 kill-on-end above)
# --------------------------------------------------------------------------- #
def test_oneshot_job_done_ends_its_session(proj):
    from claude_launcher.cflow2 import layers, runtime as v2

    cwd = str(proj)
    chart = layers.load("oneshot-job-v2", cwd)
    st = v2.start(chart, cwd=cwd, scope="kid", caps={}, driver="kid",
                  inputs={"delegation": "d1", "delegation_scope": "own@main",
                          "delegation_cwd": cwd})
    kid = _FakeSession("kid", cwd, parent="own")
    clock = cflow_clock.RunEventClock(_FakeManager({"kid": kid}))

    st = v2.report(st["tasks"][0]["instance"], "ok",
                   {"summary": "report written", "result": "accepted"}, cwd=cwd, scope="kid")
    [choice] = st["choices"]
    # not done yet: the agent judged there is more to do
    st = v2.select(choice["instance"], "again", reason="receipt refused", cwd=cwd, scope="kid")
    assert st["status"] == "running"
    clock.scan()
    assert kid.recorded == [] and clock._end_pending == []

    st = v2.report(st["tasks"][0]["instance"], "ok",
                   {"summary": "resubmitted", "result": "accepted"}, cwd=cwd, scope="kid")
    st = v2.select(st["choices"][0]["instance"], "done", reason="flow_delegate accepted",
                   cwd=cwd, scope="kid")
    assert st["status"] == "done"
    clock.scan()
    [(q_cwd, q_scope, q_run, q_wf, *_)] = clock._end_pending
    assert (q_scope, q_wf) == ("kid", "oneshot-job-v2")
    asyncio.run(clock._finish_end(q_cwd, q_scope, q_run, q_wf))
    assert kid.killed is True
