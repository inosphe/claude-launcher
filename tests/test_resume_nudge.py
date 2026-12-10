"""The resume nudge: who a daemon restart owes a "carry on", and who it does not.

A restart leaves every restored session alive and idle — the terminal is back,
the conversation is back, and the turn that was running is gone with nothing
to start the next one. These tests hold the three parts of the fix to their
contracts: ``persist`` records *which sessions were working* in the moment
before shutdown, ``restore_all`` carries those names forward, and
:class:`ResumeNudge` types the block into exactly those sessions — once, only
when the TUI can take it, and never into one whose cflow run is parked behind
a guardrail the agent cannot open.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import types

import pytest

from claude_launcher import store
from claude_launcher.cflow import engine as cflow_engine
from claude_launcher.daemon import activity, db, paths, restart_wait, resume
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager

LINEAR = """
name: linear
steps:
  one:
    instructions: do one
    next: two
  two:
    instructions: do two
"""

GATED = """
name: gated
steps:
  work:
    instructions: do work
    next: ship
  ship:
    gate: approve shipping
    instructions: ship it
"""

USER_BRANCH = """
name: userbranch
steps:
  landing:
    select:
      prompt: request or hold?
      chooser: user
      options:
        request: {description: ask now, next: after}
        hold:    {description: freeze, next: after}
  after:
    instructions: continue
"""


@pytest.fixture
def proj(home, tmp_path, monkeypatch):
    """An isolated project with the three workflow shapes declared."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    d = tmp_path / "proj"
    (d / ".claunch" / "workflows").mkdir(parents=True)
    for name, body in (
        ("linear", LINEAR), ("gated", GATED), ("userbranch", USER_BRANCH)
    ):
        (d / ".claunch" / "workflows" / f"{name}.yaml").write_text(body, encoding="utf-8")
    return d


# --------------------------------------------------------------------------- #
# fakes
# --------------------------------------------------------------------------- #
class _Recorded:
    """A session as ``persist`` reads one: a definition and a status."""

    def __init__(self, name: str, status: str = "idle", *, cwd: str = "") -> None:
        self.sdef = SessionDef(name=name, cwd=cwd)
        self.exited = status == "exited"
        self._status = status
        self.exit_code = None
        self.pid = 4321
        self.created_at = None
        self.last_output_at = None
        # persist() also records when a person last looked in and last typed
        # here; a double that leaves them off makes it raise instead of
        # writing the file this test then reads.
        self.last_visited_at = None
        self.last_input_at = None
        self.exited_at = None
        # ...and whether the record has been archived, which persist()
        # writes from the same loop.
        self.archived_at = None
        self.held = False

    def status(self, threshold=None) -> str:
        return self._status

    def delivery_held(self) -> bool:
        # persist() records the pinned delivery hold beside the stamps above,
        # for the same reason: it is a setting a person made, and a restart
        # must not quietly undo one — so the double reports back whatever the
        # relaunch handed it (see _NoSpawnManager.create).
        return self.held


class _NoSpawnManager(SessionManager):
    """A manager whose ``create`` registers instead of launching a PTY.

    ``restore_all``'s decisions — who is relaunched, who is retired, who lands
    in ``resumed_busy`` — are all made before anything is spawned, so the
    spawn is the one part these tests do not need.
    """

    def create(
        self,
        sdef,
        *,
        restoring: bool = False,
        opening: str = "",
        created_at: str = "",
        last_visited_at: str = "",
        last_input_at: str = "",
        delivery_hold: bool = False,
    ):
        session = _Recorded(sdef.name, "starting", cwd=sdef.cwd)
        # Carried like the real one does: a restore relaunches into a new
        # object, and the session's creation time has to survive it (the
        # listings are ordered by it -- see manager.list). The same holds for
        # when a person last looked in and last typed here -- and this
        # override has to keep accepting them, or restore_all's call raises
        # TypeError and every restore is counted as a failed relaunch.
        session.created_at = created_at or None
        session.last_visited_at = last_visited_at or None
        session.last_input_at = last_input_at or None
        session.held = bool(delivery_hold)
        self._sessions[sdef.name] = session
        return session


class _Session:
    """A live session as the nudge reads one."""

    def __init__(self, name: str, cwd: str, *, harness: str = "claude") -> None:
        self.sdef = SessionDef(name=name, cwd=cwd, harness=harness)
        self.exited = False
        self.screen = types.SimpleNamespace(bracketed_paste=True)
        self.delivered: list = []
        self.deliver_ok = True
        #: One status per poll, last value repeating — so a test writes the
        #: sequence it wants instead of racing a clock.
        self.statuses = ["idle"]
        self._seen = 0

    def status(self, threshold=None) -> str:
        i = min(self._seen, len(self.statuses) - 1)
        self._seen += 1
        return self.statuses[i]

    async def deliver(self, text: str) -> bool:
        if not self.deliver_ok:
            return False
        self.delivered.append(text)
        return True


class _Manager:
    def __init__(self, sessions: dict) -> None:
        self._sessions = sessions

    def get(self, name: str):
        if name not in self._sessions:
            raise KeyError(name)
        return self._sessions[name]


async def _drain(nudge, *, timeout: float = 5.0) -> None:
    """Start the one-shot and wait for it to finish on its own."""
    nudge.start()
    if nudge._task is not None:
        await asyncio.wait_for(nudge._task, timeout)


@pytest.fixture
def instant(monkeypatch):
    """No startup settle: these tests own the status sequence, not the clock."""
    monkeypatch.setattr(resume, "INPUT_SETTLE", 0.0)


# --------------------------------------------------------------------------- #
# who was working: persist -> sessions.json -> restore_all
# --------------------------------------------------------------------------- #
def test_persist_records_which_sessions_were_working(home, tmp_path):
    mgr = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=True)
    mgr._sessions["mid-turn"] = _Recorded("mid-turn", "busy", cwd=str(tmp_path))
    mgr._sessions["finished"] = _Recorded("finished", "idle", cwd=str(tmp_path))
    mgr._sessions["dead"] = _Recorded("dead", "exited", cwd=str(tmp_path))
    mgr.persist()

    entries = {
        e["def"]["name"]: e
        for e in db.open_default().load_all()
    }
    assert entries["mid-turn"]["was_busy"] is True
    assert entries["finished"]["was_busy"] is False
    assert entries["dead"]["was_busy"] is False
    # the pre-existing field keeps its own meaning: alive, not working
    assert entries["finished"]["was_running"] is True
    assert entries["dead"]["was_running"] is False


def _write_sessions_json(entries: list) -> None:
    # Seed the durable registry directly (was a sessions.json write before
    # the store moved to SQLite); allow_empty lets an empty list clear it.
    db.open_default().save(entries, prune=True, allow_empty=True)


def _entry(name: str, *, cwd: str, running: bool = True, busy: bool = False,
           restore: bool = True) -> dict:
    return {
        "def": SessionDef(name=name, cwd=cwd, restore=restore).to_dict(),
        "was_running": running,
        "was_busy": busy,
    }


def test_restore_collects_only_the_sessions_that_were_working(home, tmp_path):
    cwd = str(tmp_path)
    _write_sessions_json([
        _entry("worker", cwd=cwd, busy=True),
        _entry("resting", cwd=cwd, busy=False),
        _entry("gone", cwd=cwd, running=False, busy=True),   # already exited
        _entry("opted-out", cwd=cwd, busy=True, restore=False),
    ])
    mgr = _NoSpawnManager(idle_threshold=0.5, scrollback=100, restore_default=True)
    assert mgr.restore_all() == []
    # relaunched but not working, exited, and opt-out records all stay silent
    assert mgr.resumed_busy == ["worker"]
    assert mgr.get("gone").exited and mgr.get("opted-out").exited


def test_a_file_from_an_older_daemon_nudges_nobody(home, tmp_path):
    """No ``was_busy`` key at all (the field did not exist): read as False."""
    entry = _entry("legacy", cwd=str(tmp_path))
    entry.pop("was_busy")
    _write_sessions_json([entry])
    mgr = _NoSpawnManager(idle_threshold=0.5, scrollback=100, restore_default=True)
    mgr.restore_all()
    assert mgr.resumed_busy == []
    assert not mgr.get("legacy").exited  # still restored, just not nudged


def test_a_fresh_manager_owes_nobody_a_nudge(home):
    mgr = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=True)
    assert mgr.resumed_busy == []


def test_restore_keeps_the_idle_ones_with_their_last_output(home, tmp_path):
    """claunch-ccoof: an idle session is carried forward with the stamp that
    tells a finished agent from one waiting on a background command."""
    cwd = str(tmp_path)
    resting = _entry("resting", cwd=cwd)
    resting["last_output_at"] = "2026-10-09T06:57:00+00:00"
    _write_sessions_json([
        _entry("worker", cwd=cwd, busy=True),
        resting,
        _entry("gone", cwd=cwd, running=False),
    ])
    mgr = _NoSpawnManager(idle_threshold=0.5, scrollback=100, restore_default=True)
    mgr.restore_all()
    assert mgr.resumed_busy == ["worker"]
    assert mgr.resumed_idle == {"resting": "2026-10-09T06:57:00+00:00"}


def test_recent_idle_keeps_only_what_wrote_shortly_before():
    now = 1_000_000.0
    from datetime import datetime, timezone

    def ago(sec):
        return datetime.fromtimestamp(now - sec, timezone.utc).isoformat()

    idle = {
        "cut-off": ago(600),
        "edge": ago(resume.RECENT_OUTPUT),
        "finished": ago(resume.RECENT_OUTPUT + 60),
        "never": None,
        "garbled": "yesterday",
        "future": ago(-60),
    }
    assert sorted(resume.recent_idle(idle, now=now)) == ["cut-off", "edge"]


# --------------------------------------------------------------------------- #
# the guardrail: which cflow positions allow a nudge
# --------------------------------------------------------------------------- #
def test_no_run_at_all_is_not_a_guardrail(proj):
    assert resume.gate(str(proj), "w1") is True


def test_a_step_is_the_agents_to_move(proj):
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    assert cflow_engine.status(cwd, scope="w1")["status"] == "step"
    assert resume.gate(cwd, "w1") is True


def test_a_human_gate_holds_the_nudge(proj):
    cwd = str(proj)
    cflow_engine.start("gated", cwd=cwd, scope="w1")
    cflow_engine.report("done", cwd=cwd, scope="w1")
    payload = cflow_engine.next_step(cwd=cwd, scope="w1")
    assert payload["status"] == "waiting_approval"
    assert resume.gate(cwd, "w1") is False
    # and the moment the human opens it, the session is nudgeable again
    cflow_engine.approve(by="user", cwd=cwd, scope="w1")
    assert resume.gate(cwd, "w1") is True


def test_a_users_selection_holds_the_nudge(proj):
    cwd = str(proj)
    cflow_engine.start("userbranch", cwd=cwd, scope="w1")
    assert cflow_engine.status(cwd, scope="w1")["status"] == "waiting_selection"
    assert resume.gate(cwd, "w1") is False


def test_an_unreadable_run_is_not_an_answer(proj, monkeypatch):
    """Neither go nor stand-down: the caller looks again next poll."""
    def _boom(*a, **kw):
        raise RuntimeError("state locked mid-write")

    monkeypatch.setattr(cflow_engine, "status", _boom)
    assert resume.gate(str(proj), "w1") is None


def test_an_idle_session_needs_a_run_to_be_nudged(proj):
    """For a recently-active idle session, "no run" is a stand-down: its
    agent may simply have finished."""
    assert resume.gate(str(proj), "w1", require_run=True) is False
    cflow_engine.start("linear", cwd=str(proj), scope="w1")
    assert resume.gate(str(proj), "w1", require_run=True) is True


V2_TASK = """cflow: 2
name: v2task
nodes:
  a: {title: Step A, prompt: do a}
body: a
"""

V2_USER_CHOICE = """cflow: 2
name: v2pick
nodes:
  a: {title: Step A, prompt: do a}
  b: {title: Step B, prompt: do b}
body:
  choose:
    prompt: which way?
    chooser: user
    options:
      left: {then: a}
      right: {then: b}
"""


def _start_v2(cwd, src, scope="w1"):
    from claude_launcher.cflow2 import frontend, runtime
    return runtime.start(frontend.compile_text(src), cwd=cwd, scope=scope, caps={})


@pytest.mark.parametrize("require_run", [False, True])
def test_a_v2_task_is_the_agents_to_move(proj, require_run):
    _start_v2(str(proj), V2_TASK)
    assert resume.gate(str(proj), "w1", require_run=require_run) is True


@pytest.mark.parametrize("require_run", [False, True])
def test_a_v2_users_choice_holds_the_nudge(proj, require_run):
    """v1's status cannot see a v2 run; read alone it says "no run here"
    and the parked session would be typed into."""
    _start_v2(str(proj), V2_USER_CHOICE)
    assert resume.gate(str(proj), "w1", require_run=require_run) is False


V2_CALLER = """cflow: 2
name: v2caller
nodes:
  work: {title: Work, prompt: call it, calls: [v2callee]}
body: work
"""

V2_CALLEE = """cflow: 2
name: v2callee
kind: procedure
nodes:
  design: {title: Design, prompt: design it}
body: design
"""

V2_CALLEE_USER = """cflow: 2
name: v2callee
kind: procedure
nodes:
  a: {title: Step A, prompt: do a}
body:
  choose:
    prompt: which way?
    chooser: user
    options:
      left: {then: a}
"""


def _open_call(cwd, callee):
    """A v2 run parked on an inline call: its own tasks are empty and the
    work waits in the callee's slot ``w1@main~c1`` (claunch-lbmqd.1)."""
    from pathlib import Path

    from claude_launcher.cflow2 import runtime
    v2 = Path(cwd) / ".claunch" / "workflows" / "v2"
    v2.mkdir(parents=True, exist_ok=True)
    (v2 / "v2callee.yaml").write_text(callee, encoding="utf-8")
    _start_v2(cwd, V2_CALLER)
    out = runtime.call("v2callee", "work", None, mode="inline", cwd=cwd, scope="w1")
    assert out["called"]["scope"] == "w1@main~c1"
    parent = runtime.status(cwd=cwd, scope="w1", tick=False)
    assert parent["tasks"] == [] and parent["choices"] == []


@pytest.mark.parametrize("require_run", [False, True])
def test_a_v2_callees_task_is_the_agents_to_move(proj, require_run):
    """The run waits on its driver inside the callee: before claunch-lbmqd.1
    the gate read only the caller's slot and held the restart nudge."""
    _open_call(str(proj), V2_CALLEE)
    assert resume.gate(str(proj), "w1", require_run=require_run) is True


@pytest.mark.parametrize("require_run", [False, True])
def test_a_v2_callees_users_choice_holds_the_nudge(proj, require_run):
    _open_call(str(proj), V2_CALLEE_USER)
    assert resume.gate(str(proj), "w1", require_run=require_run) is False


def test_an_unreadable_v2_callee_is_not_an_answer(proj, monkeypatch):
    _open_call(str(proj), V2_CALLEE)
    real = resume.cflow2_runtime.status

    def _status(*a, scope, **kw):
        if scope != "w1":
            raise RuntimeError("callee store locked")
        return real(*a, scope=scope, **kw)

    monkeypatch.setattr(resume.cflow2_runtime, "status", _status)
    assert resume.gate(str(proj), "w1", require_run=True) is None


def test_an_unreadable_v2_run_is_not_an_answer(proj, monkeypatch):
    def _boom(*a, **kw):
        raise RuntimeError("run store locked")

    monkeypatch.setattr(resume.cflow2_runtime, "status", _boom)
    assert resume.gate(str(proj), "w1") is None


# --------------------------------------------------------------------------- #
# the nudge itself
# --------------------------------------------------------------------------- #
def test_it_delivers_once_and_stops(home, tmp_path, monkeypatch, instant):
    monkeypatch.setattr(resume, "gate", lambda cwd, scope: True)
    session = _Session("w1", str(tmp_path))
    nudge = resume.ResumeNudge(
        _Manager({"w1": session}), ["w1"], poll=0.01, window=5.0
    )
    asyncio.run(_drain(nudge))

    assert nudge.delivered == ["w1"]
    assert len(session.delivered) == 1
    block = session.delivered[0]
    assert "session resume" in block and "machine-generated" in block
    assert "session: w1" in block
    assert nudge.pending == []


def test_a_parked_run_hears_nothing(home, tmp_path, monkeypatch, instant):
    monkeypatch.setattr(resume, "gate", lambda cwd, scope: False)
    session = _Session("w1", str(tmp_path))
    nudge = resume.ResumeNudge(
        _Manager({"w1": session}), ["w1"], poll=0.01, window=5.0
    )
    asyncio.run(_drain(nudge))

    assert session.delivered == []
    assert nudge.delivered == []
    assert nudge.pending == []  # settled, not left spinning


def _recorded_gate(answer):
    calls = []

    def gate(cwd, scope, require_run=False):
        calls.append((scope, require_run))
        return answer
    return gate, calls


def test_a_recently_active_idle_session_hears_what_was_lost(
        home, tmp_path, monkeypatch, instant):
    gate, calls = _recorded_gate(True)
    monkeypatch.setattr(resume, "gate", gate)
    worker, waiter = _Session("w1", str(tmp_path)), _Session("w2", str(tmp_path))
    nudge = resume.ResumeNudge(
        _Manager({"w1": worker, "w2": waiter}), ["w1"], recent=["w2", "w1"],
        poll=0.01, window=5.0,
    )
    asyncio.run(_drain(nudge))

    assert sorted(nudge.delivered) == ["w1", "w2"]
    assert sorted(calls) == [("w1", False), ("w2", True)]
    assert "was idle" not in worker.delivered[0]   # busy wins over recent
    assert len(waiter.delivered) == 1
    assert "while this session was idle" in waiter.delivered[0]
    assert "background" in waiter.delivered[0]


def test_a_recently_active_idle_session_without_a_run_hears_nothing(
        home, tmp_path, monkeypatch, instant):
    gate, calls = _recorded_gate(False)
    monkeypatch.setattr(resume, "gate", gate)
    session = _Session("w2", str(tmp_path))
    nudge = resume.ResumeNudge(
        _Manager({"w2": session}), [], recent=["w2"], poll=0.01, window=5.0
    )
    asyncio.run(_drain(nudge))

    assert calls == [("w2", True)]
    assert session.delivered == [] and nudge.pending == []


def test_an_unreadable_run_is_retried_not_dropped(home, tmp_path, monkeypatch, instant):
    answers = [None, None, True]

    monkeypatch.setattr(resume, "gate", lambda cwd, scope: answers.pop(0))
    session = _Session("w1", str(tmp_path))
    nudge = resume.ResumeNudge(
        _Manager({"w1": session}), ["w1"], poll=0.01, window=5.0
    )
    asyncio.run(_drain(nudge))

    assert nudge.delivered == ["w1"]
    assert answers == []


def test_it_waits_for_the_tui_to_take_the_keyboard(home, tmp_path, monkeypatch, instant):
    monkeypatch.setattr(resume, "gate", lambda cwd, scope: True)
    session = _Session("w1", str(tmp_path))
    session.statuses = ["starting", "starting", "idle", "idle"]
    session.screen.bracketed_paste = False

    async def run():
        nudge = resume.ResumeNudge(
            _Manager({"w1": session}), ["w1"], poll=0.01, window=5.0
        )
        nudge.start()
        await asyncio.sleep(0.05)
        assert session.delivered == []  # still starting: nothing typed into it
        session.screen.bracketed_paste = True  # the TUI takes the keyboard
        await asyncio.wait_for(nudge._task, 5.0)
        return nudge

    nudge = asyncio.run(run())
    assert nudge.delivered == ["w1"]


def test_a_session_working_again_is_left_alone(home, tmp_path, monkeypatch, instant):
    """Somebody else got there first — a human, a mesh delivery, a reminder."""
    monkeypatch.setattr(resume, "gate", lambda cwd, scope: True)
    session = _Session("w1", str(tmp_path))
    session.statuses = ["idle", "busy"]  # armed, then driven by somebody
    nudge = resume.ResumeNudge(
        _Manager({"w1": session}), ["w1"], poll=0.01, window=5.0
    )
    asyncio.run(_drain(nudge))

    assert session.delivered == []
    assert nudge.delivered == []


_BUSY_TITLE = "\x1b]0;◐ working\x07".encode()


class _AnimatedSession(_Session):
    """A session with a real turn detector. ``turn_at`` lists the polls at
    which the harness animates its title -- a turn starting -- as it does
    when a message, a person or a reminder drives it."""

    def __init__(self, name: str, cwd: str, *, turn_at=()) -> None:
        super().__init__(name, cwd)
        self._activity = activity.Detector("claude")
        self.turn_at = set(turn_at)

    def status(self, threshold=None) -> str:
        if self._seen in self.turn_at:
            self._activity.feed(_BUSY_TITLE)
        return super().status(threshold)


def test_busy_after_a_turn_began_is_left_alone(home, tmp_path, monkeypatch, instant):
    """The real ``working again``: a turn started after the arm."""
    monkeypatch.setattr(resume, "gate", lambda cwd, scope: True)
    session = _AnimatedSession("w1", str(tmp_path), turn_at={1})
    session.statuses = ["idle", "busy"]
    nudge = resume.ResumeNudge(
        _Manager({"w1": session}), ["w1"], poll=0.01, window=5.0
    )
    asyncio.run(_drain(nudge))

    assert session.delivered == []
    assert nudge.pending == []


def test_busy_without_a_turn_is_waited_out_and_nudged(
        home, tmp_path, monkeypatch, instant):
    """Screen movement with no turn behind it is not somebody driving the
    session. On 2026-10-14 s498 was dropped this way and sat idle until a
    person typed (claunch-f9ene.2)."""
    monkeypatch.setattr(resume, "gate", lambda cwd, scope: True)
    session = _AnimatedSession("w1", str(tmp_path))
    session.statuses = ["idle", "busy", "busy", "idle", "idle"]
    nudge = resume.ResumeNudge(
        _Manager({"w1": session}), ["w1"], poll=0.01, window=5.0
    )
    asyncio.run(_drain(nudge))

    assert nudge.delivered == ["w1"]
    assert len(session.delivered) == 1


def test_a_turn_from_before_the_arm_does_not_count(
        home, tmp_path, monkeypatch, instant):
    """The restored TUI may animate while it starts; only a turn that began
    after the session settled says somebody else is driving it."""
    monkeypatch.setattr(resume, "gate", lambda cwd, scope: True)
    session = _AnimatedSession("w1", str(tmp_path))
    session._activity.feed(_BUSY_TITLE)
    session._activity.feed(b"\x1b]0;claude\x07")
    session.statuses = ["idle", "busy", "idle", "idle"]
    nudge = resume.ResumeNudge(
        _Manager({"w1": session}), ["w1"], poll=0.01, window=5.0
    )
    asyncio.run(_drain(nudge))

    assert nudge.delivered == ["w1"]


def test_a_refused_delivery_is_tried_again(home, tmp_path, monkeypatch, instant):
    monkeypatch.setattr(resume, "gate", lambda cwd, scope: True)
    session = _Session("w1", str(tmp_path))
    session.deliver_ok = False

    async def run():
        nudge = resume.ResumeNudge(
            _Manager({"w1": session}), ["w1"], poll=0.01, window=5.0
        )
        nudge.start()
        await asyncio.sleep(0.05)
        assert nudge.delivered == []  # held, and still owed
        assert nudge.pending == ["w1"]
        session.deliver_ok = True
        await asyncio.wait_for(nudge._task, 5.0)
        return nudge

    nudge = asyncio.run(run())
    assert nudge.delivered == ["w1"]


def test_a_session_that_went_away_settles_quietly(home, tmp_path, monkeypatch, instant):
    monkeypatch.setattr(resume, "gate", lambda cwd, scope: True)
    dead = _Session("dead", str(tmp_path))
    dead.exited = True
    nudge = resume.ResumeNudge(
        _Manager({"dead": dead}), ["dead", "never-existed"], poll=0.01, window=5.0
    )
    asyncio.run(_drain(nudge))

    assert nudge.delivered == []
    assert nudge.pending == []


def test_a_session_that_never_becomes_ready_is_given_up_on(home, tmp_path,
                                                           monkeypatch, instant,
                                                           caplog):
    """The window bounds it: a paste into a TUI still starting is never sent.

    And the line says *starting*, which is the one of the six reasons this
    wording was invented for.
    """
    monkeypatch.setattr(resume, "gate", lambda cwd, scope: True)
    session = _Session("w1", str(tmp_path))
    session.statuses = ["starting"]
    nudge = resume.ResumeNudge(
        _Manager({"w1": session}), ["w1"], poll=0.01, window=0.05
    )
    with caplog.at_level("INFO", logger="claunch.daemon.resume"):
        asyncio.run(_drain(nudge))

    assert session.delivered == []
    assert nudge.pending == ["w1"]  # owed and unpaid, said so in the log
    assert "gave up on 'w1' (its TUI never finished starting)" in caplog.text


def test_a_session_that_worked_the_whole_window_is_not_called_unready(
    home, tmp_path, monkeypatch, instant, caplog
):
    """Busy from the first poll to the last is being driven, not unready.

    ``driven`` is only reachable *after* a session has armed, so a session
    that never finds a quiet moment never gets that verdict — and used to be
    reported as "never became ready" whatever it was actually doing. That is
    the wording this test exists to keep honest: s635 was logged that way on
    2026-09-21 04:24:19 while its own transcript carried 66 entries inside
    the window. The nudge is still not delivered (a turn is in flight, so
    there is nothing to restore); only the reason changes.
    """
    monkeypatch.setattr(resume, "gate", lambda cwd, scope: True)
    session = _Session("w1", str(tmp_path))
    session.statuses = ["busy"]  # the TUI is up and a turn is running
    nudge = resume.ResumeNudge(
        _Manager({"w1": session}), ["w1"], poll=0.01, window=0.05
    )
    with caplog.at_level("INFO", logger="claunch.daemon.resume"):
        asyncio.run(_drain(nudge))

    assert session.delivered == []
    assert nudge.pending == ["w1"]
    assert "it was working the whole window (a turn was in flight)" in caplog.text
    assert "never became ready" not in caplog.text


def test_a_tui_that_never_took_the_keyboard_is_reported_as_such(
    home, tmp_path, monkeypatch, instant, caplog
):
    """A third state, and not the same finding as a session that never started."""
    monkeypatch.setattr(resume, "gate", lambda cwd, scope: True)
    session = _Session("w1", str(tmp_path))
    session.statuses = ["idle"]
    session.screen.bracketed_paste = False
    nudge = resume.ResumeNudge(
        _Manager({"w1": session}), ["w1"], poll=0.01, window=0.05
    )
    with caplog.at_level("INFO", logger="claunch.daemon.resume"):
        asyncio.run(_drain(nudge))

    assert session.delivered == []
    assert "its TUI never took the keyboard (no bracketed paste)" in caplog.text


def test_a_relaunch_that_raises_leaves_its_traceback_in_the_log(
    home, tmp_path, caplog
):
    """A restore that fails must say *why*, because nothing retries it.

    The record is retired as an exited session on the same code path, so the
    next boot starts from a fleet that simply has one fewer terminal in it.
    Before this, the only trace was the name: `failed to restore session
    's560'` and `'s571'` (2026-09-18 11:35:57) cannot be diagnosed now.
    """
    cwd = str(tmp_path)
    _write_sessions_json([_entry("boom", cwd=cwd, busy=True)])

    class _Boom(_NoSpawnManager):
        def create(self, sdef, **_kwargs):
            raise OSError("pty is gone")

    mgr = _Boom(idle_threshold=0.5, scrollback=100, restore_default=True)
    with caplog.at_level("ERROR", logger="claunch.daemon.manager"):
        failed = mgr.restore_all()

    assert failed == ["boom"]
    assert mgr.get("boom").exited  # retired, not half-registered
    assert "failed to restore session 'boom'" in caplog.text
    assert "pty is gone" in caplog.text  # the cause, not just the name
    assert any(r.exc_info for r in caplog.records)


def test_the_switch_turns_the_whole_thing_off(home, tmp_path, monkeypatch, instant):
    monkeypatch.setattr(resume, "gate", lambda cwd, scope: True)
    store.set_daemon_field("resume_nudge", False)
    assert store.daemon_config()["resume_nudge"] is False
    session = _Session("w1", str(tmp_path))
    nudge = resume.ResumeNudge(
        _Manager({"w1": session}), ["w1"], poll=0.01, window=5.0
    )
    asyncio.run(_drain(nudge))

    assert nudge._task is None  # never started
    assert session.delivered == []


def test_nobody_to_nudge_starts_nothing(home, tmp_path):
    nudge = resume.ResumeNudge(_Manager({}), [], poll=0.01, window=5.0)
    asyncio.run(_drain(nudge))
    assert nudge._task is None


def test_a_non_tui_harness_is_not_waited_on_for_bracketed_paste(home, tmp_path,
                                                                monkeypatch, instant):
    monkeypatch.setattr(resume, "gate", lambda cwd, scope: True)
    session = _Session("w1", str(tmp_path), harness="py")
    session.screen.bracketed_paste = False  # a plain program never sets it
    nudge = resume.ResumeNudge(
        _Manager({"w1": session}), ["w1"], poll=0.01, window=5.0
    )
    asyncio.run(_drain(nudge))

    assert nudge.delivered == ["w1"]


# --------------------------------------------------------------------------- #
# the whole chain, on a real PTY
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# a session waiting on the restart with await_daemon_restart (claunch-2ybw3.4)
# --------------------------------------------------------------------------- #
def _restored(*, busy=(), idle=(), adopted=()):
    """A manager as the boot reads one after ``restore_all``."""
    return types.SimpleNamespace(
        resumed_busy=list(busy), resumed_idle=list(idle), adopted=list(adopted))


def test_an_adopted_session_waiting_on_the_restart_is_not_typed_into(
        home, tmp_path, monkeypatch, instant):
    """Its tool call lived through the restart and returns the news itself."""
    monkeypatch.setattr(resume, "gate", lambda cwd, scope: True)
    restart_wait.register("w1", timeout=1800.0, boot_id="boot-a")
    restored = _restored(busy=["w1", "w2"], adopted=["w1", "w2"])

    waiters = resume.restart_waiters(restored)
    assert waiters == {"w1"}

    waiting, working = _Session("w1", str(tmp_path)), _Session("w2", str(tmp_path))
    nudge = resume.ResumeNudge(
        _Manager({"w1": waiting, "w2": working}), restored.resumed_busy,
        exclude=waiters, poll=0.01, window=5.0,
    )
    asyncio.run(_drain(nudge))

    assert waiting.delivered == [], "session resume was typed into a waiting session"
    assert nudge.delivered == ["w2"] and len(working.delivered) == 1
    assert "session resume" in working.delivered[0]
    assert nudge.excluded == {"w1"}


def test_a_relaunched_session_that_was_waiting_is_still_nudged(
        home, tmp_path, monkeypatch, instant):
    """Its process ended with the restart and took the call with it: the
    nudge is the only notice of the restart it gets."""
    monkeypatch.setattr(resume, "gate", lambda cwd, scope: True)
    restart_wait.register("w1", timeout=1800.0, boot_id="boot-a")
    restored = _restored(busy=["w1"], adopted=[])

    waiters = resume.restart_waiters(restored)
    assert waiters == set()

    session = _Session("w1", str(tmp_path))
    nudge = resume.ResumeNudge(
        _Manager({"w1": session}), restored.resumed_busy,
        exclude=waiters, poll=0.01, window=5.0,
    )
    asyncio.run(_drain(nudge))

    assert nudge.delivered == ["w1"]
    assert "session resume" in session.delivered[0]
    assert restart_wait.read("w1") is None


def test_a_wait_that_already_timed_out_does_not_excuse_the_session(
        home, tmp_path, monkeypatch, instant):
    monkeypatch.setattr(resume, "gate", lambda cwd, scope: True)
    restart_wait.register("w1", timeout=60.0, boot_id="boot-a", now=time.time() - 3600)
    restored = _restored(busy=["w1"], adopted=["w1"])

    waiters = resume.restart_waiters(restored)
    assert waiters == set()

    session = _Session("w1", str(tmp_path))
    nudge = resume.ResumeNudge(
        _Manager({"w1": session}), restored.resumed_busy,
        exclude=waiters, poll=0.01, window=5.0,
    )
    asyncio.run(_drain(nudge))
    assert nudge.delivered == ["w1"]


def test_a_waiting_session_recorded_idle_is_left_off_the_recent_list_too(
        home, tmp_path, monkeypatch, instant):
    """The host moves a long tool call to the background after a minute, so a
    waiting session can be recorded idle; it is found there as well."""
    gate, calls = _recorded_gate(True)
    monkeypatch.setattr(resume, "gate", gate)
    restart_wait.register("w2", timeout=1800.0, boot_id="boot-a")
    restored = _restored(busy=["w1"], idle=["w2", "w3"], adopted=["w1", "w2", "w3"])

    waiters = resume.restart_waiters(restored)
    assert waiters == {"w2"}

    sessions = {n: _Session(n, str(tmp_path)) for n in ("w1", "w2", "w3")}
    nudge = resume.ResumeNudge(
        _Manager(sessions), restored.resumed_busy, recent=["w2", "w3"],
        operators=["w2"], exclude=waiters, poll=0.01, window=5.0,
    )
    asyncio.run(_drain(nudge))

    assert sessions["w2"].delivered == []
    assert sorted(nudge.delivered) == ["w1", "w3"]
    assert "w2" not in [name for name, _ in calls]


def test_a_blank_session_is_told_even_when_it_was_waiting(home, tmp_path):
    """A session that came back with nothing in it has no call to hear from."""
    nudge = resume.ResumeNudge(
        _Manager({}), ["w1"], blank=["w1"], exclude=["w1", "w2"], enabled=False)
    assert nudge.excluded == {"w2"}


def test_unreadable_markers_cost_nobody_the_nudge(home, monkeypatch):
    def boom(names, adopted):
        raise OSError("disk")

    monkeypatch.setattr(restart_wait, "consume", boom)
    assert resume.restart_waiters(_restored(busy=["w1"], adopted=["w1"])) == set()


def test_the_boot_builds_its_nudge_without_the_waiters():
    """The wiring: the boot's nudge takes ``restart_waiters`` as ``exclude``.
    The nudge built after a late PTY-host relaunch does not: every session it
    names was relaunched, so none of them still has the call."""
    import inspect

    from claude_launcher.daemon import __main__ as daemon_main

    source = inspect.getsource(daemon_main)
    assert source.count("resume.restart_waiters(manager)") == 1
    boot = source.index("resume_nudge = resume.ResumeNudge(")
    assert "exclude=resume.restart_waiters(manager)" in source[boot:boot + 1200]


CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip())\n"
)


def test_a_restarted_daemon_nudges_the_session_that_was_working(home, tmp_path):
    """persist -> restore_all -> a real child reading the block off its stdin."""
    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mgr.create(SessionDef(name="mid", harness="py", cwd=str(tmp_path)))
        # The old daemon's last act: record what each session was doing. The
        # status is forced rather than raced — what is under test is the
        # nudge, not the idle tracker (tests/test_idle.py owns that).
        entries = [
            {
                "def": mgr.get("mid").sdef.to_dict(),
                "was_running": True,
                "was_busy": True,
            }
        ]
        await mgr.shutdown_all()
        db.open_default().save(entries, prune=True, allow_empty=True)

        mgr2 = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        assert mgr2.restore_all() == []
        assert mgr2.resumed_busy == ["mid"]
        session = mgr2.get("mid")
        deadline = time.monotonic() + 15.0
        while "READY" not in "\n".join(session.capture()):
            assert time.monotonic() < deadline, "child never started"
            await asyncio.sleep(0.1)

        nudge = resume.ResumeNudge(mgr2, mgr2.resumed_busy, poll=0.05, window=20.0)
        nudge.start()
        try:
            await asyncio.wait_for(nudge._task, 20.0)
            assert nudge.delivered == ["mid"]
            deadline = time.monotonic() + 10.0
            while "session resume" not in "\n".join(session.capture()):
                assert time.monotonic() < deadline, (
                    "the block never reached the child:\n"
                    + "\n".join(session.capture())
                )
                await asyncio.sleep(0.1)
        finally:
            await nudge.shutdown()
            await mgr2.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the blank restore: a session that came back with nothing in it
# --------------------------------------------------------------------------- #
def _blank_entry(name: str, *, cwd: str, cid: str, busy: bool = False) -> dict:
    """A record whose pinned conversation is not on disk anywhere."""
    sdef = SessionDef(
        name=name, profile="work", cwd=cwd, conversation_id=cid, restore=True
    )
    return {"def": sdef.to_dict(), "was_running": True, "was_busy": busy}


def test_restore_collects_the_sessions_that_came_back_empty(home, tmp_path):
    """``resumed_blank`` answers a different question than ``resumed_busy``.

    ``was_busy`` is "was a turn cut off". This is "did the session come back
    knowing anything at all" — and an idle session whose conversation was never
    written lost every bit as much as a working one, so it is on the list too.
    """
    from claude_launcher import profile, transcripts

    profile.create("work")
    cwd = str(tmp_path)
    written = "11111111-1111-1111-1111-111111111111"
    d = transcripts.project_dir(profile.require("work").config_dir, cwd)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{written}.jsonl").write_text("{}", encoding="utf-8")

    _write_sessions_json([
        _blank_entry("newborn", cwd=cwd, cid="22222222-2222-2222-2222-222222222222"),
        _blank_entry(
            "newborn-busy", cwd=cwd,
            cid="33333333-3333-3333-3333-333333333333", busy=True,
        ),
        _blank_entry("veteran", cwd=cwd, cid=written, busy=True),
    ])
    mgr = _NoSpawnManager(idle_threshold=0.5, scrollback=100, restore_default=True)
    assert mgr.restore_all() == []

    assert sorted(mgr.resumed_blank) == ["newborn", "newborn-busy"]
    assert mgr.resumed_busy == ["newborn-busy", "veteran"]


def test_a_fresh_manager_owes_nobody_a_blank_notice(home):
    mgr = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=True)
    assert mgr.resumed_blank == []


def test_a_blank_session_is_told_its_scrollback_is_not_its_own(
    home, tmp_path, monkeypatch, instant
):
    """The standing nudge is false for this branch, so it is not what is sent.

    Saying "the conversation above is intact -- re-read the last messages" to a
    terminal that came back empty sends the agent to read nothing, or worse,
    whatever the screen still shows. What it hears instead names the loss and
    carries the task the restore did not replay.
    """
    monkeypatch.setattr(resume, "gate", lambda cwd, scope: True)
    monkeypatch.setattr(
        resume.rebrief, "compose", lambda name, **kw: f"BRIEFING for {name}"
    )
    session = _Session("w1", str(tmp_path))
    nudge = resume.ResumeNudge(
        _Manager({"w1": session}), [], blank=["w1"],
        mesh_mgr=object(), poll=0.01, window=5.0,
    )
    asyncio.run(_drain(nudge))

    assert nudge.delivered == ["w1"]
    assert len(session.delivered) == 1
    block = session.delivered[0]
    assert "session resume (empty)" in block
    assert "nothing above this line is your history" in block
    assert "BRIEFING for w1" in block
    # the two blocks must not be confusable: this one never claims the
    # conversation survived
    assert "the conversation above is intact" not in block


def test_a_blank_session_on_both_lists_hears_the_blank_block_once(
    home, tmp_path, monkeypatch, instant
):
    """A session can be both mid-turn and empty. It gets one message, and it is
    the one that does not lie about the scrollback."""
    monkeypatch.setattr(resume, "gate", lambda cwd, scope: True)
    monkeypatch.setattr(resume.rebrief, "compose", lambda name, **kw: "B")
    session = _Session("w1", str(tmp_path))
    nudge = resume.ResumeNudge(
        _Manager({"w1": session}), ["w1"], blank=["w1"],
        mesh_mgr=object(), poll=0.01, window=5.0,
    )
    asyncio.run(_drain(nudge))

    assert len(session.delivered) == 1
    assert "session resume (empty)" in session.delivered[0]
    assert nudge.pending == []


def test_a_parked_run_does_not_hold_the_blank_notice(
    home, tmp_path, monkeypatch, instant
):
    """The cflow gate stops the daemon telling an agent to walk through a
    guardrail. This message does not tell it to do anything of the sort — it
    says who the session is — and a session parked on a human gate with an
    empty terminal is exactly the one that cannot work that out alone."""
    monkeypatch.setattr(resume, "gate", lambda cwd, scope: False)
    monkeypatch.setattr(resume.rebrief, "compose", lambda name, **kw: "B")
    session = _Session("w1", str(tmp_path))
    nudge = resume.ResumeNudge(
        _Manager({"w1": session}), [], blank=["w1"],
        mesh_mgr=object(), poll=0.01, window=5.0,
    )
    asyncio.run(_drain(nudge))

    assert nudge.delivered == ["w1"]
    assert "session resume (empty)" in session.delivered[0]


def test_a_briefing_that_cannot_be_composed_still_leaves_the_warning(
    home, tmp_path, monkeypatch, instant
):
    """Told half is better than told nothing: the sentence that matters most is
    that the scrollback is not this session's history, and it does not depend
    on the re-briefing being composable."""
    monkeypatch.setattr(resume, "gate", lambda cwd, scope: True)

    def boom(name, **kw):
        raise RuntimeError("no mesh here")

    monkeypatch.setattr(resume.rebrief, "compose", boom)
    session = _Session("w1", str(tmp_path))
    nudge = resume.ResumeNudge(
        _Manager({"w1": session}), [], blank=["w1"],
        mesh_mgr=object(), poll=0.01, window=5.0,
    )
    asyncio.run(_drain(nudge))

    assert nudge.delivered == ["w1"]
    assert "nothing above this line is your history" in session.delivered[0]


def test_the_blank_block_states_the_cause_its_harness_actually_had(home):
    """Two branches reach this message and only the consequences are shared.

    Telling a codex session that it "was created within seconds of the restart"
    is a claim it can check and find false, and an agent that finds a false
    claim in its own briefing goes looking for the contradiction instead of
    starting work.
    """
    claude_side = resume.blank_block("w1")
    codex_side = resume.blank_block("w1", harness="codex")

    assert "had not been written to disk yet" in claude_side
    assert "within seconds of the restart" not in codex_side
    assert "belongs to another session" in codex_side
    # The consequences are the same for both and must not have been dropped.
    for block in (claude_side, codex_side):
        assert "nothing above this line is your history" in block
        assert "came back empty" in block


def test_blank_block_without_a_briefing_says_only_what_it_knows(home):
    block = resume.blank_block("w1")
    assert "session: w1" in block
    assert block.rstrip().endswith("---")


# --------------------------------------------------------------------------- #
# operators: told of every restart (claunch-gi7g4)
# --------------------------------------------------------------------------- #
def test_an_idle_operator_with_a_parked_run_hears_the_restart(
        home, tmp_path, monkeypatch, instant):
    """Neither busy nor recent, and its run parked on its rest timer: the
    rules for everyone else leave it silent, an operator still hears it."""
    gate, calls = _recorded_gate(False)
    monkeypatch.setattr(resume, "gate", gate)
    op = _Session("op1", str(tmp_path))
    nudge = resume.ResumeNudge(
        _Manager({"op1": op}), [], operators=["op1"], poll=0.01, window=5.0
    )
    asyncio.run(_drain(nudge))

    assert nudge.delivered == ["op1"]
    assert calls == []  # not gated on the run's position
    assert len(op.delivered) == 1
    block = op.delivered[0]
    assert "session resume (operator)" in block and "machine-generated" in block
    assert "session: op1" in block and "opv2_inbox" in block


def test_a_busy_or_recent_operator_hears_the_operator_block(
        home, tmp_path, monkeypatch, instant):
    monkeypatch.setattr(resume, "gate", lambda *a, **kw: False)
    busy, recent = _Session("op1", str(tmp_path)), _Session("op2", str(tmp_path))
    nudge = resume.ResumeNudge(
        _Manager({"op1": busy, "op2": recent}), ["op1"], recent=["op2"],
        operators=["op1", "op2"], poll=0.01, window=5.0,
    )
    asyncio.run(_drain(nudge))

    assert sorted(nudge.delivered) == ["op1", "op2"]
    for session in (busy, recent):
        assert len(session.delivered) == 1
        assert "session resume (operator)" in session.delivered[0]


def test_a_driven_operator_is_waited_for_not_dropped(
        home, tmp_path, monkeypatch, instant):
    op = _Session("op1", str(tmp_path))
    op.statuses = ["idle", "busy", "busy", "idle"]
    nudge = resume.ResumeNudge(
        _Manager({"op1": op}), [], operators=["op1"], poll=0.01, window=5.0
    )
    asyncio.run(_drain(nudge))

    assert nudge.delivered == ["op1"]
    assert len(op.delivered) == 1


def test_a_blank_operator_hears_the_blank_block(home, tmp_path, instant):
    op = _Session("op1", str(tmp_path))
    nudge = resume.ResumeNudge(
        _Manager({"op1": op}), [], blank=["op1"], operators=["op1"],
        poll=0.01, window=5.0,
    )
    asyncio.run(_drain(nudge))

    assert len(op.delivered) == 1
    assert "session resume (empty)" in op.delivered[0]


def test_the_switch_still_decides_for_operators(home, tmp_path, instant):
    op = _Session("op1", str(tmp_path))
    nudge = resume.ResumeNudge(
        _Manager({"op1": op}), [], operators=["op1"], enabled=False,
        poll=0.01, window=5.0,
    )
    asyncio.run(_drain(nudge))
    assert op.delivered == []


class _Operators:
    def __init__(self, names):
        self.names = names

    def operator_names(self):
        if self.names is None:
            raise OSError("records unreadable")
        return set(self.names)


class _Meshes:
    def __init__(self, roles):
        self.roles = roles

    def meshes_for_session(self, name):
        if name == "broken":
            raise RuntimeError("mesh state unreadable")
        return [{"role": r, "roles": [r]} for r in self.roles.get(name, [])]


def test_operator_sessions_are_bound_records_and_operator_role_members():
    names = ["bot", "relay", "worker", "plain", "broken"]
    picked = resume.operator_sessions(
        names,
        operators=_Operators({"bot"}),
        mesh_mgr=_Meshes({"relay": ["operator"], "worker": ["worker"]}),
    )
    assert picked == ["bot", "relay"]


def test_operator_sessions_survive_unreadable_sources():
    assert resume.operator_sessions(["a"], operators=_Operators(None)) == []
    assert resume.operator_sessions(["broken"], mesh_mgr=_Meshes({})) == []
    assert resume.operator_sessions(["a"]) == []
