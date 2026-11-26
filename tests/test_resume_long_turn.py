"""claunch-trh9f.5: an idle session counts as cut off by a restart only when a
stretch of continuous work -- a turn of at least ``activity.LONG_TURN`` (180 s)
-- ended within ``resume.RECENT_OUTPUT`` of it (user decision m-bfe7a74b).

Before: any PTY output inside 1800 s counted, and a few-second reply to a
daemon notice is output, so each restart's resume was answered, that answer
was "recent output" at the next restart, and s7388 got 40+ resumes with no
change. A harness that never shows a turn keeps the PTY stamp (claunch-ccoof).
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from claude_launcher.daemon import activity, db, resume
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager

BUSY = "\x1b]0;◐ working\x07".encode()
IDLE = "\x1b]0;claude\x07".encode()
NOW = 2_000_000_000.0


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="seconds")


class _Clock:
    def __init__(self, at: float = 1000.0) -> None:
        self.at = at

    def __call__(self) -> float:
        return self.at


@pytest.fixture
def mono(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(activity.time, "monotonic", clock)
    return clock


def _turn(det: activity.Detector, clock: _Clock, seconds: float, gap: float = 30.0) -> None:
    """One turn of ``seconds`` (busy frames every 5 s), then idle, then ``gap``."""
    det.feed(BUSY)
    end = clock.at + seconds
    while clock.at + 5 < end:
        clock.at += 5
        det.feed(BUSY)
    clock.at = end
    det.feed(BUSY)
    det.feed(IDLE)
    clock.at += gap


# -- the detector ---------------------------------------------------------------

def test_short_turns_alone_leave_no_long_turn(mono):
    det = activity.Detector("claude")
    for _ in range(4):
        _turn(det, mono, 8)
    assert det.observes_turns
    assert det.last_long_turn_end() is None


def test_short_turns_after_a_long_one_keep_its_end(mono):
    """The parent review's case (m-92743469): 15 minutes of work, then two or
    three seconds-long replies to daemon notices. The long turn's end stays."""
    det = activity.Detector("claude")
    _turn(det, mono, 900)
    end = det.last_long_turn_end()
    assert end is not None
    for _ in range(3):
        _turn(det, mono, 6)
    assert det.last_long_turn_end() == end


def test_a_long_turn_still_running_counts_up_to_its_latest_frame(mono):
    det = activity.Detector("claude")
    det.feed(BUSY)
    mono.at += 200
    det.feed(BUSY)
    assert det.last_long_turn_end() == mono.at


def test_a_harness_without_turn_signals_has_none(mono):
    det = activity.Detector("cursor")
    det.feed(BUSY)
    assert det.last_long_turn_end() is None
    assert not det.observes_turns


# -- recent_idle ----------------------------------------------------------------

def test_recent_idle_counts_continuous_work_not_output():
    idle = {name: _iso(NOW - 30) for name in
            ("worked", "replies-only", "worked-long-ago", "no-signal", "old-record")}
    work = {
        # a long turn ended 20 min ago, short replies since: cut off (ccoof)
        "worked": {"long_turn_at": _iso(NOW - 1200), "turns_seen": True},
        # turns seen, none long: the s7388 loop -- not counted
        "replies-only": {"long_turn_at": None, "turns_seen": True},
        # its last long turn is outside the window
        "worked-long-ago": {"long_turn_at": _iso(NOW - resume.RECENT_OUTPUT - 60),
                            "turns_seen": True},
        # no turn signal: the PTY stamp decides, as before
        "no-signal": {"long_turn_at": None, "turns_seen": False},
    }
    got = sorted(resume.recent_idle(idle, now=NOW, work=work))
    assert got == ["no-signal", "old-record", "worked"]


def test_recent_idle_without_work_keeps_the_pty_stamp():
    idle = {"a": _iso(NOW - 60), "b": _iso(NOW - resume.RECENT_OUTPUT - 1)}
    assert resume.recent_idle(idle, now=NOW) == ["a"]


def test_long_turn_is_three_minutes():
    assert resume.LONG_TURN == activity.LONG_TURN == 180.0


# -- persist -> restore -----------------------------------------------------------

class _Live:
    """What persist reads off a session, with a real activity detector."""

    def __init__(self, name: str, cwd: str, det: activity.Detector) -> None:
        self.sdef = SessionDef(name=name, cwd=cwd)
        self.exited = False
        self.exit_code = None
        self.pid = 1
        self.created_at = None
        self.last_output_at = _iso(NOW)
        self.last_visited_at = None
        self.last_input_at = None
        self.exited_at = None
        self.archived_at = None
        self._activity = det

    def status(self, threshold=None) -> str:
        return "idle"

    def delivery_held(self) -> bool:
        return False


def _entries():
    return {e["def"]["name"]: e for e in db.open_default().load_all()}


def test_persist_writes_the_long_turn_and_restore_carries_it(home, tmp_path, mono):
    worked = activity.Detector("claude")
    _turn(worked, mono, 600)
    _turn(worked, mono, 5)
    replied = activity.Detector("claude")
    _turn(replied, mono, 5)
    mgr = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=True)
    mgr._sessions["worked"] = _Live("worked", str(tmp_path), worked)
    mgr._sessions["replied"] = _Live("replied", str(tmp_path), replied)
    mgr._sessions["silent"] = _Live("silent", str(tmp_path), activity.Detector("cursor"))
    mgr.persist()
    e = _entries()
    assert e["worked"]["turns_observed"] is True and e["worked"]["last_long_turn_at"]
    assert e["replied"]["turns_observed"] is True and e["replied"]["last_long_turn_at"] is None
    assert e["silent"]["turns_observed"] is False

    # the next boot: the record's values come back, and a session that ran no
    # turn in that process writes them again unchanged at its next persist
    mgr2 = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=True)
    work = mgr2._note_restored_turns("worked", e["worked"])
    assert work == {"long_turn_at": e["worked"]["last_long_turn_at"], "turns_seen": True}
    fresh = _Live("worked", str(tmp_path), activity.Detector("claude"))
    assert mgr2._long_turn_record(fresh) == {
        "last_long_turn_at": e["worked"]["last_long_turn_at"], "turns_observed": True}


def test_a_restore_fills_the_idle_work_record(home, tmp_path):
    cwd = str(tmp_path)
    entry = {
        "def": SessionDef(name="resting", cwd=cwd, restore=True).to_dict(),
        "was_running": True, "was_busy": False,
        "last_output_at": _iso(NOW - 10),
        "last_long_turn_at": _iso(NOW - 600), "turns_observed": True,
    }
    db.open_default().save([entry], prune=True, allow_empty=True)

    class _NoSpawn(SessionManager):
        def create(self, sdef, **kw):
            s = _Live(sdef.name, sdef.cwd, activity.Detector("claude"))
            self._sessions[sdef.name] = s
            return s

    mgr = _NoSpawn(idle_threshold=0.5, scrollback=100, restore_default=True)
    mgr.restore_all()
    assert mgr.resumed_idle_work == {
        "resting": {"long_turn_at": _iso(NOW - 600), "turns_seen": True}}
    assert resume.recent_idle(mgr.resumed_idle, now=NOW,
                              work=mgr.resumed_idle_work) == ["resting"]


# -- a settled resume spends the restored long turn (review of be1148480) ---------

class _Idle:
    """A restored idle session as the resume nudge reads one."""

    def __init__(self, name: str, cwd: str, *, deliver_ok: bool = True) -> None:
        self.sdef = SessionDef(name=name, cwd=cwd)
        self.exited = False
        self.screen = type("S", (), {"bracketed_paste": True})()
        self.delivered: list = []
        self.deliver_ok = deliver_ok
        self._activity = activity.Detector("claude")

    def status(self, threshold=None) -> str:
        return "idle"

    async def deliver(self, text: str) -> bool:
        if not self.deliver_ok:
            return False
        self.delivered.append(text)
        return True


class _Mgr(SessionManager):
    def __init__(self, sessions: dict) -> None:
        super().__init__(idle_threshold=0.5, scrollback=100, restore_default=True)
        self._sessions.update(sessions)
        self.persisted = 0

    def persist_soon(self) -> None:
        self.persisted += 1


def _restart_with(mgr: _Mgr, name: str, at: float) -> None:
    mgr._note_restored_turns(name, {"last_long_turn_at": _iso(at),
                                    "turns_observed": True})


def _run_nudge(mgr, recent, monkeypatch, *, gate_answer=True, window=5.0):
    import asyncio

    monkeypatch.setattr(resume, "INPUT_SETTLE", 0.0)
    monkeypatch.setattr(resume, "gate", lambda cwd, scope, require_run=False: gate_answer)
    nudge = resume.ResumeNudge(mgr, [], recent=recent, poll=0.01, window=window)

    async def drain():
        nudge.start()
        if nudge._task is not None:
            await asyncio.wait_for(nudge._task, 5.0)
    asyncio.run(drain())
    return nudge


@pytest.mark.parametrize("gate_answer", [True, False], ids=["delivered", "held"])
def test_a_settled_resume_is_not_repeated_at_the_next_restart(
        home, tmp_path, monkeypatch, gate_answer):
    """A 10-minute turn ended 5 min before restart 1; restart 1 resumes (or
    holds) the idle session; restart 2 comes 25 min later, still inside
    RECENT_OUTPUT of that turn. The turn was spent at restart 1, so restart 2
    leaves it alone -- while the record still says turns are observed."""
    session = _Idle("w", str(tmp_path))
    mgr = _Mgr({"w": session})
    _restart_with(mgr, "w", NOW - 300)
    nudge = _run_nudge(mgr, ["w"], monkeypatch, gate_answer=gate_answer)
    assert (nudge.delivered == ["w"]) is gate_answer
    assert len(session.delivered) == int(gate_answer)
    assert mgr.persisted == 1

    rec = mgr._long_turn_record(session)
    assert rec == {"last_long_turn_at": None, "turns_observed": True}
    later = NOW + 1500
    idle = {"w": _iso(later - 30)}
    work = {"w": {"long_turn_at": rec["last_long_turn_at"],
                  "turns_seen": rec["turns_observed"]}}
    assert resume.recent_idle(idle, now=later, work=work) == []


def test_an_undelivered_resume_keeps_the_long_turn(home, tmp_path, monkeypatch):
    """The control: the paste never lands before the window closes, so the
    turn is still owed its resume and the next restart counts it again."""
    session = _Idle("w", str(tmp_path), deliver_ok=False)
    mgr = _Mgr({"w": session})
    _restart_with(mgr, "w", NOW - 300)
    nudge = _run_nudge(mgr, ["w"], monkeypatch, window=0.2)
    assert nudge.delivered == [] and session.delivered == []
    assert mgr.persisted == 0

    rec = mgr._long_turn_record(session)
    assert rec == {"last_long_turn_at": _iso(NOW - 300), "turns_observed": True}
    later = NOW + 1500
    work = {"w": {"long_turn_at": rec["last_long_turn_at"], "turns_seen": True}}
    assert resume.recent_idle({"w": _iso(later - 30)}, now=later, work=work) == ["w"]


def test_a_new_long_turn_after_the_consumed_one_is_recorded(home, tmp_path, monkeypatch):
    session = _Idle("w", str(tmp_path))
    mgr = _Mgr({"w": session})
    _restart_with(mgr, "w", NOW - 300)
    _run_nudge(mgr, ["w"], monkeypatch)
    # the fake clock only after the nudge: it patches time.monotonic, which
    # the event loop reads too
    clock = _Clock()
    monkeypatch.setattr(activity.time, "monotonic", clock)
    _turn(session._activity, clock, 400)
    assert mgr._long_turn_record(session)["last_long_turn_at"] is not None


def test_consume_long_turn_on_a_session_without_a_record_is_a_no_op(home):
    mgr = _Mgr({})
    mgr.consume_long_turn("nobody")
    assert mgr.persisted == 0
