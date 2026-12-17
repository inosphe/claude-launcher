"""The session state summary (daemon/session_state.py, claunch-hco3e).

One function judges what a session is doing -- working, job, person,
waiting, holding-result, stalled, error -- and what it waits on; the
``children`` tool, the session list and the parent alert read its value.
"""

from __future__ import annotations

import asyncio
import os
import time
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import store
from claude_launcher.daemon import session_state as ss
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.session import DeadSession

BEARER = {"Authorization": "Bearer sekrit"}


@pytest.fixture(autouse=True)
def _no_latest(monkeypatch):
    # A StateClock publishes its cache module-wide for cflow2_clock; keep one
    # test's clock from answering for another's.
    monkeypatch.setattr(ss, "latest", None)


# --------------------------------------------------------------------------- #
# the judgement
# --------------------------------------------------------------------------- #
def test_the_states_are_the_seven_of_the_acceptance_and_asleep():
    # asleep (claunch-8f6s2): a held session a mesh message wakes.
    assert set(ss.STATES) == {"working", "job", "person", "asleep", "waiting",
                              "holding-result", "stalled", "error"}
    assert store.DAEMON_DEFAULTS["session_stall_after"] == 900


@pytest.mark.parametrize("signals, state", [
    ({"failed": True, "person": True, "window_holding": True}, "error"),
    ({"fault": True, "person": True}, "error"),
    ({"person": True, "on_target": "live", "window_holding": True}, "person"),
    ({"on_target": "live", "window_holding": True, "busy": True}, "waiting"),
    ({"on_target": "unknown"}, "waiting"),
    ({"window_queued": True, "busy": True}, "waiting"),
    ({"run_waiting": True}, "waiting"),
    ({"window_holding": True, "busy": True}, "job"),
    ({"busy": True}, "working"),
    ({"quiet_for": 60}, "working"),
    ({"run_finished": True, "quiet_for": 60}, "holding-result"),
    ({"quiet_for": 901}, "stalled"),
    ({"quiet_for": 100, "stall_after": 60}, "stalled"),
    # A gone target does not hold a session in waiting.
    ({"on_target": "gone", "quiet_for": 5000}, "stalled"),
    ({"exited": True}, None),
    # A held session is asleep unless its hold is pinned (claunch-8f6s2);
    # a person's gate on its run still reads person.
    ({"exited": True, "held": True}, "asleep"),
    ({"exited": True, "held": True, "run_waiting": True}, "asleep"),
    ({"exited": True, "held": True, "held_pinned": True}, "person"),
    ({"exited": True, "held": True, "person": True}, "person"),
])
def test_the_judging_order(signals, state):
    assert ss.judge(signals) == state


def test_parse_on():
    assert ss.parse_on("issue:claunch-abc12") == {"kind": "issue", "id": "claunch-abc12"}
    assert ss.parse_on(" Window : g1 ") == {"kind": "window", "id": "g1"}
    for bad in ("", "issue", "issue:", "bogus:1"):
        with pytest.raises(ValueError):
            ss.parse_on(bad)


def test_a_declaration_is_kept_in_a_file(home):
    assert ss.declared("w1") is None
    ss.declare("w1", "session:s9", note="waits on s9's branch")
    got = ss.declared("w1")
    assert got["kind"] == "session" and got["id"] == "s9"
    assert got["note"] == "waits on s9's branch"
    assert ss._decl_path().is_file()
    ss.declare("w1", "")
    assert ss.declared("w1") is None


# --------------------------------------------------------------------------- #
# summarize over a stand-in app
# --------------------------------------------------------------------------- #
class _Sess:
    def __init__(self, name, *, parent="", exited=False, busy=False, quiet=0.0,
                 failed=False, fault=False):
        self.sdef = SimpleNamespace(name=name, cwd="", parent=parent)
        self.exited = exited
        self.failed_at = "2026-12-15T00:00:00Z" if failed else None
        self.held_at = None
        self._busy = busy
        self._fault = fault
        stamp = time.time() - quiet
        from datetime import datetime, timezone
        self.last_output_at = datetime.fromtimestamp(stamp, timezone.utc).isoformat()
        self.delivered = []

    def status(self):
        return "busy" if self._busy else "idle"

    def fault(self):
        return {"active": True} if self._fault else None

    async def deliver(self, text):
        self.delivered.append(text)
        return True


class _Manager:
    def __init__(self, **sessions):
        self.sessions = sessions

    def get(self, name):
        if name not in self.sessions:
            raise KeyError(name)
        return self.sessions[name]

    def state_lists(self):
        names = list(self.sessions)
        return SimpleNamespace(names_for=lambda cats: names)


class _Shell:
    def __init__(self, rows):
        self.rows = rows

    def suggestions(self, state=None):
        return [r for r in self.rows if state is None or r["state"] == state]


def _app(manager, window=None, shells=None):
    app = {"manager": manager}
    if window is not None:
        app["window"] = window
    if shells is not None:
        app["session_shells"] = shells
    return app


def _none_run(name, cwd):
    return {}


def test_a_window_holder_is_a_job_with_an_implied_target(home):
    window = SimpleNamespace(_holders=[{"session": "w1", "grant_id": "g1", "cls": "heavy"}],
                             _queue=[])
    app = _app(_Manager(w1=_Sess("w1", quiet=5000)), window=window)
    row = ss.summarize(app, "w1", run=_none_run)
    assert row["state"] == "job"
    assert row["on"] == {"kind": "window", "id": "g1", "target": "live"}


def test_a_queued_window_request_is_waiting(home):
    window = SimpleNamespace(_holders=[], _queue=[{"session": "w1", "grant_id": "g2",
                                                   "cls": "sweep"}])
    app = _app(_Manager(w1=_Sess("w1", quiet=5000)), window=window)
    assert ss.summarize(app, "w1", run=_none_run)["state"] == "waiting"


def test_a_pending_shell_suggestion_is_a_persons_move(home):
    shells = SimpleNamespace(get=lambda n: _Shell([
        {"id": "sh-1", "session": "w1", "state": "pending"}]), _shells={})
    shells._shells = {"w1": shells.get("w1")}
    app = _app(_Manager(w1=_Sess("w1", busy=True)), shells=shells)
    row = ss.summarize(app, "w1", run=_none_run)
    assert row["state"] == "person"
    assert row["on"]["kind"] == "shell" and row["on"]["id"] == "sh-1"


def test_a_users_choice_in_the_run_is_a_persons_move(home):
    app = _app(_Manager(w1=_Sess("w1", quiet=5000)))
    row = ss.summarize(app, "w1", run=lambda n, c: {"person": "choice:merge"})
    assert row["state"] == "person"


def test_a_declared_session_target_waits_then_reads_gone(home):
    manager = _Manager(w1=_Sess("w1", quiet=5000), s9=_Sess("s9", busy=True))
    app = _app(manager)
    ss.declare("w1", "session:s9")
    row = ss.summarize(app, "w1", run=_none_run)
    assert row["state"] == "waiting"
    assert row["on"]["target"] == "live" and row["on"]["declared"]
    manager.sessions["s9"].exited = True
    row = ss.summarize(app, "w1", run=_none_run)
    assert row["on"]["target"] == "gone"
    assert row["state"] == "stalled"


class _Threads:
    """A thread store that knows the threads it is given."""

    def __init__(self, **rows):
        self.rows = rows

    def get(self, tid):
        from claude_launcher.threads.store import NotFound
        if tid not in self.rows:
            raise NotFound(f"no thread {tid!r}")
        return {"id": tid, "status": self.rows[tid]}


def test_a_thread_target_reads_live_then_gone_when_closed_or_removed(home):
    threads = _Threads(**{"th-1": "open"})
    app = {"threads": threads}
    assert ss.resolve(app, {"kind": "thread", "id": "th-1"}) == "live"
    threads.rows["th-1"] = "closed"
    assert ss.resolve(app, {"kind": "thread", "id": "th-1"}) == "gone"
    assert ss.resolve(app, {"kind": "thread", "id": "th-none"}) == "gone"
    # No thread store: the daemon cannot look, so it does not say gone.
    assert ss.resolve({}, {"kind": "thread", "id": "th-1"}) == "unknown"


def test_a_declared_thread_target_shows_in_the_summary(home):
    app = _app(_Manager(w1=_Sess("w1", quiet=5000)))
    app["threads"] = _Threads(**{"th-1": "open"})
    ss.declare("w1", "thread:th-1")
    row = ss.summarize(app, "w1", run=_none_run)
    assert row["on"]["target"] == "live" and row["state"] == "waiting"


@pytest.fixture
def gds6(monkeypatch):
    """The gds6 card resolver, answering with the cards a test sets."""
    from claude_launcher import thread_cards_gds6
    seen = []
    answer = {"data": {"state": "open"}, "card": None}

    def resolve(ctx, refs, *, budget=None):
        # Cards come from the real builder, so the test reads the shape
        # the resolver actually returns; ``card`` overrides it for the
        # cards gds6 did not serve.
        seen.append((refs, budget))
        if answer["card"] is not None:
            return [dict(answer["card"]) for _ in refs]
        return [thread_cards_gds6.card_of(ref, dict(answer["data"]), "") for ref in refs]

    monkeypatch.setattr(thread_cards_gds6, "resolve", resolve)
    monkeypatch.setattr(ss, "_gds6_cache", {})
    return SimpleNamespace(answer=answer, seen=seen)


def test_a_gds6_target_reads_live_while_open_and_gone_once_answered(home, gds6):
    on = {"kind": "gds6", "id": "ws/run1/k1"}
    assert ss.resolve({}, on) == "live"
    ref, budget = gds6.seen[0][0][0], gds6.seen[0][1]
    assert ref["gds6"] == {"ws": "ws", "run": "run1", "key": "k1"}
    assert budget == ss.GDS6_BUDGET
    for state in ("answered", "closed"):
        ss._gds6_cache.clear()
        gds6.answer["data"] = {"state": state}
        assert ss.resolve({}, on) == "gone"
    ss._gds6_cache.clear()
    gds6.answer["data"] = {"state": "proposing"}
    assert ss.resolve({}, {"kind": "gds6", "id": "gds6:ws/run1/k1"}) == "live"


@pytest.mark.parametrize("status", ["remote", "missing"])
def test_a_gds6_card_the_resolver_could_not_read_stays_unknown(home, gds6, status):
    gds6.answer["card"] = {"status": status, "why": "x"}
    assert ss.resolve({}, {"kind": "gds6", "id": "ws/run1/k1"}) == "unknown"


def test_a_gds6_id_that_names_no_decision_stays_unknown(home, gds6):
    assert ss.resolve({}, {"kind": "gds6", "id": "only-one-part"}) == "unknown"
    assert gds6.seen == []


def test_a_gds6_look_is_cached_for_the_issue_ttl(home, gds6):
    on = {"kind": "gds6", "id": "ws/run1/k1"}
    ss.resolve({}, on)
    ss.resolve({}, on)
    assert len(gds6.seen) == 1


def test_a_declared_window_target_reads_gone_when_the_window_dropped_it(home):
    window = SimpleNamespace(_holders=[], _queue=[])
    app = _app(_Manager(w1=_Sess("w1", quiet=10)), window=window)
    ss.declare("w1", "window:req-1")
    assert ss.summarize(app, "w1", run=_none_run)["on"]["target"] == "gone"
    window._queue.append({"session": "other", "request_id": "req-1", "grant_id": "g"})
    assert ss.summarize(app, "w1", run=_none_run)["on"]["target"] == "live"


def test_a_finished_run_holds_its_result(home):
    app = _app(_Manager(w1=_Sess("w1", quiet=5000)))
    row = ss.summarize(app, "w1", run=lambda n, c: {"run_finished": True})
    assert row["state"] == "holding-result"


def test_an_exited_session_has_no_summary(home):
    app = _app(_Manager(w1=_Sess("w1", exited=True)))
    assert ss.summarize(app, "w1", run=_none_run) is None
    failed = _app(_Manager(w1=_Sess("w1", exited=True, failed=True)))
    assert ss.summarize(failed, "w1", run=_none_run)["state"] == "error"


# --------------------------------------------------------------------------- #
# transitions and the clock
# --------------------------------------------------------------------------- #
def test_transitions_that_tell_the_parent():
    working = {"state": "working", "on": None}
    assert ss.transition(working, {"state": "stalled"}) == "stalled"
    assert ss.transition(working, {"state": "error"}) == "error"
    assert ss.transition({"state": "stalled"}, {"state": "stalled"}) is None
    assert ss.transition(working, {"state": "job"}) is None
    assert ss.transition(working, {"state": "waiting"}) is None
    live = {"state": "waiting", "on": {"kind": "issue", "id": "x", "target": "live"}}
    gone = {"state": "stalled", "on": {"kind": "issue", "id": "x", "target": "gone"}}
    assert ss.transition(live, {"state": "working", "on": gone["on"]}) == "gone"
    assert ss.transition(gone, gone) is None


def test_the_clock_tells_the_parent_once_and_keeps_job_and_waiting_quiet(home):
    lead = _Sess("lead", busy=True)
    w1 = _Sess("w1", parent="lead", busy=True)
    w2 = _Sess("w2", parent="lead", quiet=5000)
    window = SimpleNamespace(_holders=[{"session": "w2", "grant_id": "g", "cls": "heavy"}],
                             _queue=[])
    app = _app(_Manager(lead=lead, w1=w1, w2=w2), window=window)
    clock = ss.StateClock(app, summarize_fn=lambda a, n: ss.summarize(a, n, run=_none_run))
    assert clock.scan() == []
    assert ss.latest_state("w2") == "job"
    # w1 goes quiet past the threshold: stalled, told once.
    w1._busy = False
    from datetime import datetime, timezone
    w1.last_output_at = datetime.fromtimestamp(time.time() - 5000, timezone.utc).isoformat()
    due = clock.scan()
    assert [(d[0], d[1], d[2]) for d in due] == [("lead", "w1", "stalled")]
    assert clock.scan() == []
    block = ss.alert_block("w1", "stalled", due[0][3], old=due[0][4])
    assert "event: child-stalled" in block and "session: w1" in block
    asyncio.run(clock._deliver(*due[0]))
    assert lead.delivered and "child-stalled" in lead.delivered[0]


def test_a_restart_compares_against_what_the_last_daemon_saw(home):
    w1 = _Sess("w1", parent="lead", quiet=10)
    lead = _Sess("lead", busy=True)
    app = _app(_Manager(lead=lead, w1=w1))
    ss.declare("w1", "session:s9")   # s9 is not here: gone
    first = ss.StateClock(app, summarize_fn=lambda a, n: ss.summarize(a, n, run=_none_run))
    assert [(d[1], d[2]) for d in first.scan()] == [("w1", "gone")]
    # A new clock (the next daemon) reads the stored rows: no second notice.
    again = ss.StateClock(_app(_Manager(lead=lead, w1=w1)),
                          summarize_fn=lambda a, n: ss.summarize(a, n, run=_none_run))
    assert again.scan() == []


# --------------------------------------------------------------------------- #
# review (CHANGES REQUESTED @ 83019a474): the quiet time, one notice, forget
# --------------------------------------------------------------------------- #
class _Animated(_Sess):
    """A stand-in carrying the real ``Session.quiet_for`` and a real tracker
    that has watched a spinner repaint one row for ``quiet`` seconds."""

    from claude_launcher.daemon.session import Session as _Session

    quiet_for = _Session.quiet_for

    def __init__(self, name, *, parent="", quiet=2000.0):
        from claude_launcher.daemon.idle import IdleTracker

        super().__init__(name, parent=parent)   # last output: just now
        now = time.monotonic()
        self._started_mono = now - quiet
        self._last_human_input = 0.0
        self._last_visit_mono = 0.0
        self.tracker = IdleTracker()
        t, frame = self._started_mono, 0
        while t <= now:
            # row 0 is the spinner, rows 1-2 the screen that does not move
            self.tracker.sample((frame, 11, 12), t)
            frame += 1
            t += 5.0


def test_a_spinning_tui_with_fresh_output_still_reads_stalled(home):
    sess = _Animated("w1", quiet=2000.0)
    assert time.time() - ss._epoch(sess.last_output_at) < 5   # raw output is fresh
    assert sess.quiet_for() > 900
    row = ss.summarize(_app(_Manager(w1=sess)), "w1", run=_none_run)
    assert row["state"] == "stalled"
    # and a screen that changed a moment ago is working
    busy = _Animated("w2", quiet=30.0)
    assert ss.summarize(_app(_Manager(w2=busy)), "w2", run=_none_run)["state"] == "working"


def test_a_run_wait_is_published_to_session_state_and_told_once_per_wait(home, monkeypatch):
    # claunch-0d6c2: the cflow2 clock no longer tells the parent; it publishes
    # the run wait (position, elapsed) here, and this clock judges it with the
    # one threshold and sends the one notice per wait.
    working = {"state": "working", "on": None}
    assert ss.transition(working, {"state": "stalled", "run_on_driver": True}) == "stalled"
    assert ss.transition(working, {"state": "error", "run_on_driver": True}) == "error"
    # _run_signals still reports run_on_driver (a run reader may show it)
    from claude_launcher.cflow2 import runtime

    monkeypatch.setattr(runtime, "status", lambda **kw: {
        "status": "running", "tasks": [{"instance": "work@1"}], "calls": []})
    assert ss._run_signals("w1", "/x")["run_on_driver"] is True
    # the clock: a published run wait past the threshold reads stalled and is
    # told once, with on: run:<wait>; the same wait is not told twice, a
    # different wait is.
    lead = _Sess("lead", busy=True)
    w1 = _Sess("w1", parent="lead", quiet=10)
    app = _app(_Manager(lead=lead, w1=w1))
    clock = ss.StateClock(app, summarize_fn=lambda a, n: ss.summarize(a, n, run=_none_run))
    try:
        ss.set_run_wait("w1", {
            "cwd": "", "scope": "w1", "driver": "w1", "wait": ["work@1"],
            "wait_names": ["build"], "wait_nodes": ["n.build"], "since": 0.0,
            "idle_for": 100.0, "restarted": False, "issue": ""})
        row = ss.summarize(app, "w1", run=_none_run)
        assert row["state"] == "working"
        assert row["on"]["kind"] == "run" and row["on"]["id"] == "build"
        assert clock.scan() == []          # caches the working row
        ss.set_run_wait("w1", {
            "cwd": "", "scope": "w1", "driver": "w1", "wait": ["work@1"],
            "wait_names": ["build"], "wait_nodes": ["n.build"], "since": 0.0,
            "idle_for": 901.0, "restarted": False, "issue": ""})
        due = clock.scan()
        assert [(d[0], d[1], d[2]) for d in due] == [("lead", "w1", "stalled")]
        assert ss.latest_state("w1") == "stalled"
        assert clock.scan() == []          # the same wait is told once
        row = ss.summarize(app, "w1", run=_none_run)
        assert row["on"] == {"kind": "run", "id": "build", "scope": "w1"}
        # a different wait earns its own notice
        ss.set_run_wait("w1", {
            "cwd": "", "scope": "w1", "driver": "w1", "wait": ["work@2"],
            "wait_names": ["report"], "wait_nodes": ["n.report"], "since": 0.0,
            "idle_for": 1000.0, "restarted": False, "issue": ""})
        due = clock.scan()
        assert [(d[0], d[1], d[2]) for d in due] == [("lead", "w1", "stalled")]
        assert due[0][3]["on"]["id"] == "report"
    finally:
        ss.clear_run_wait("w1")


def test_a_window_reclaimed_restarts_the_stalled_clock_of_the_same_wait(home):
    # claunch-0d6c2 (sched th-e8db67 m-33bc4b39): after window-reclaimed is
    # sent the same wait's clock starts over, so the same event is not told
    # twice at once.
    lead = _Sess("lead", busy=True)
    w1 = _Sess("w1", parent="lead", quiet=10)
    app = _app(_Manager(lead=lead, w1=w1))
    clock = ss.StateClock(app, summarize_fn=lambda a, n: ss.summarize(a, n, run=_none_run))
    rw = {"cwd": "", "scope": "w1", "driver": "w1", "wait": ["work@1"],
          "wait_names": ["build"], "wait_nodes": ["n.build"], "since": 0.0,
          "idle_for": 100.0, "restarted": False, "issue": ""}
    try:
        ss.set_run_wait("w1", rw)
        assert clock.scan() == []
        ss.set_run_wait("w1", {**rw, "idle_for": 901.0})
        due = clock.scan()
        assert [(d[0], d[1], d[2]) for d in due] == [("lead", "w1", "stalled")]
        row = {"state": "stalled", "on": {"kind": "run", "id": "build", "scope": "w1"},
               "why": "run wait build", "run_scope": "w1", "run_issue": ""}
        asyncio.run(clock._deliver("lead", "w1", "window-reclaimed", row, None,
                                   "", {"deliver": "terminal"}))
        assert any("event: child-window-reclaimed" in t for t in lead.delivered)
        assert ss.take_run_wait_reset("w1") is not None
        # the consumed reset is gone after one take
        assert ss.take_run_wait_reset("w1") is None
    finally:
        ss.clear_run_wait("w1")


def test_an_ended_session_forgets_its_declaration(home):
    clock = ss.StateClock(_app(_Manager()))
    ss.declare("w1", "issue:claunch-x")
    ss.declare("w2", "issue:claunch-y")
    ss.declare("w3", "issue:claunch-z")
    held = SimpleNamespace(sdef=SimpleNamespace(name="w2"), held_at="t",
                           failed_at=None, paused_at=None)
    failed = SimpleNamespace(sdef=SimpleNamespace(name="w3"), held_at=None,
                             failed_at="t", paused_at=None)
    clock.session_exited(SimpleNamespace(sdef=SimpleNamespace(name="w1")))
    clock.session_exited(held)
    clock.session_exited(failed)
    assert ss.declared("w1") is None
    assert ss.declared("w2") is not None and ss.declared("w3") is not None
    clock.session_settled(failed)
    assert ss.declared("w3") is None


def test_the_daemon_registers_the_forget_hooks():
    import inspect

    from claude_launcher.daemon import __main__ as main

    src = inspect.getsource(main)
    assert "exit_hooks.append(session_state_clock.session_exited)" in src
    assert "settle_hooks.append(session_state_clock.session_settled)" in src


# --------------------------------------------------------------------------- #
# the API: children and the rail read the same value
# --------------------------------------------------------------------------- #
@pytest.fixture
def mgr(home):
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


def test_children_and_the_rail_answer_the_same_state(mgr, tmp_path):
    mgr._sessions["lead"] = DeadSession(
        SessionDef(name="lead", harness="claude", cwd=str(tmp_path)), exit_code=0)
    failed = DeadSession(SessionDef(name="w1", harness="claude", cwd=str(tmp_path),
                                    parent="lead"), exit_code=1)
    failed.failed_at = "2026-12-15T00:00:00Z"
    mgr._sessions["w1"] = failed

    async def scenario(client):
        kids = await (await client.get("/api/sessions/lead/children", headers=BEARER)).json()
        rail = await (await client.get("/api/sessions?view=rail&state=all",
                                       headers=BEARER)).json()
        state = await (await client.get("/api/sessions/w1/state", headers=BEARER)).json()
        return kids, rail, state

    async def run():
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            return await scenario(client)
        finally:
            await client.close()

    kids, rail, state = asyncio.run(run())
    (row,) = kids["children"]
    assert row["state"] == "error"
    assert state["summary"]["state"] == "error"
    rail_rows = {r["name"]: r for r in rail["sessions"]}
    if "w1" in rail_rows:
        assert rail_rows["w1"].get("state") == "error"


def test_the_on_endpoint_declares_and_refuses_bad_input(mgr, tmp_path):
    mgr._sessions["w1"] = DeadSession(
        SessionDef(name="w1", harness="claude", cwd=str(tmp_path)), exit_code=0)

    async def run():
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            ok = await client.post("/api/sessions/w1/on", headers=BEARER,
                                   json={"on": "issue:claunch-x", "note": "n"})
            bad = await client.post("/api/sessions/w1/on", headers=BEARER,
                                    json={"on": "nope:1"})
            other = await client.post("/api/sessions/w1/on",
                                      headers={**BEARER, "X-Claunch-Actor": "agent:w2"},
                                      json={"on": "issue:claunch-x"})
            return ok.status, (await ok.json()), bad.status, other.status
        finally:
            await client.close()

    ok, body, bad, other = asyncio.run(run())
    assert ok == 200 and body["declared"]["kind"] == "issue"
    assert bad == 400
    assert other == 403
    assert ss.declared("w1")["id"] == "claunch-x"


def _ask_run(resolution):
    """A run payload like s1433-bc's on 2026-12-15 (claunch-szhd4): no task,
    no choice, no wait -- one ask whose responders are exhausted or not."""
    from claude_launcher.cflow2 import runtime

    # The run is waiting_approval only while the ask is a person's
    # (runtime._sync_waiting); routed to agents it keeps running.
    status = runtime.ST_WAITING if resolution == runtime.RES_HUMAN else "running"
    return {"status": status, "tasks": [], "choices": [], "calls": [],
            "asks": [{"instance": "round/land/landing-review-leader@233",
                      "node": "round/land/landing-review-leader",
                      "resolution": resolution}]}


def test_an_ask_that_fell_to_a_person_reads_person_not_stalled(home, monkeypatch):
    from claude_launcher.cflow2 import runtime

    monkeypatch.setattr(runtime, "status", lambda **kw: _ask_run(runtime.RES_HUMAN))
    sig = ss._run_signals("w1", "/x")
    assert sig["person"] == "ask:round/land/landing-review-leader@233"
    manager = _Manager(w1=_Sess("w1", quiet=5000))
    row = ss.summarize(_app(manager), "w1", run=lambda n, c: sig)
    assert row["state"] == "person"
    assert "landing-review-leader@233" in row["why"]


@pytest.mark.parametrize("resolution", ["routing", "asked", "self", None])
def test_an_ask_still_with_agents_or_the_driver_is_not_a_persons(home, monkeypatch, resolution):
    from claude_launcher.cflow2 import runtime

    monkeypatch.setattr(runtime, "status", lambda **kw: _ask_run(resolution))
    assert "person" not in ss._run_signals("w1", "/x")


def test_a_persons_ask_child_raises_no_stalled_notice(home):
    # transition() is what the parent alert reads: person never becomes stalled.
    quiet = {"state": "person", "on": None}
    row = {"state": "person", "why": "a person's answer: ask:x"}
    assert ss.transition(quiet, row) is None


def test_an_ask_a_person_handed_to_the_parent_is_not_a_persons(home, monkeypatch):
    # ``to-parent`` (claunch-17ytf) puts the ask back in routing with the
    # hand-over on record: the parent holds it, so the child is not a person's.
    from claude_launcher.cflow2 import runtime

    run = _ask_run(runtime.RES_ROUTING)
    run["asks"][0]["handed"] = {"pending": True, "parent": "s1433", "by": "user"}
    monkeypatch.setattr(runtime, "status", lambda **kw: run)
    assert "person" not in ss._run_signals("w1", "/x")
    run["asks"][0]["resolution"] = runtime.RES_ASKED
    assert "person" not in ss._run_signals("w1", "/x")


@pytest.mark.parametrize("probe", [
    ["claunch", "gate", "plan-waiting"],
    ["claunch", "gate", "plan-waiting", "--all-user", "--notify"],
])
def test_a_wait_on_the_plan_gate_reads_person(home, monkeypatch, probe):
    from claude_launcher.cflow2 import runtime

    monkeypatch.setattr(runtime, "status", lambda **kw: {
        "status": "running", "tasks": [], "choices": [], "calls": [], "asks": [],
        "waits": [{"instance": "round/item/plan-wait@1064", "node": "round/item/plan-wait",
                   "kind": "wait", "probe": probe}]})
    sig = ss._run_signals("w1", "/x")
    assert sig["person"] == "plan:round/item/plan-wait@1064"
    assert sig["run_waiting"] is True


def test_a_wait_on_another_probe_is_not_a_persons(home, monkeypatch):
    from claude_launcher.cflow2 import runtime

    monkeypatch.setattr(runtime, "status", lambda **kw: {
        "status": "running", "tasks": [], "choices": [], "calls": [], "asks": [],
        "waits": [{"instance": "round/await-landing@9", "node": "round/await-landing",
                   "kind": "wait", "probe": ["claunch", "gate", "landed"]}]})
    sig = ss._run_signals("w1", "/x")
    assert "person" not in sig
    assert sig["run_waiting"] is True


@pytest.mark.parametrize("extra, named", [
    ({"loop_limits": [{"instance": "round/recheck@40", "node": "round/recheck"}]},
     "hold:loop round/recheck@40"),
    ({"visit_limits": [{"instance": "round/land@7", "node": "round/land"}]},
     "hold:visit round/land@7"),
    ({"halted": ["budget"], "reason": "halt"}, "hold:halt budget"),
    ({"reason": "loop_limit"}, "hold:loop_limit"),
])
def test_a_run_held_for_a_person_reads_person_not_stalled(home, monkeypatch, extra, named):
    # waiting_approval is only ever a hold a person releases (runtime._sync_waiting),
    # so a quiet session there is the person's, not stalled (review m-aee85835).
    from claude_launcher.cflow2 import runtime

    run = {"status": runtime.ST_WAITING, "tasks": [], "choices": [], "calls": [],
           "asks": [], "waits": [], **extra}
    monkeypatch.setattr(runtime, "status", lambda **kw: run)
    sig = ss._run_signals("w1", "/x")
    assert sig["person"] == named
    manager = _Manager(w1=_Sess("w1", quiet=5000))
    row = ss.summarize(_app(manager), "w1", run=lambda n, c: sig)
    assert row["state"] == "person"


# --------------------------------------------------------------------------- #
# a held child says it is asleep and what wakes it (claunch-8f6s2)
# --------------------------------------------------------------------------- #
# th-16de28: a scheduler read an idle-held worker's row (status exited, state
# person, on null) as ended and offered to spawn a replacement.
def _held(name, *, pinned=False, delayed=False, reason="idle"):
    sess = _Sess(name, exited=True)
    sess.held_at = "2026-12-17T08:00:00+00:00"
    sess.hold_pinned_at = sess.held_at if pinned else None
    sess.delayed_at = sess.held_at if delayed else None
    sess.ended_by = {"kind": "daemon", "reason": reason}
    return sess


@pytest.mark.parametrize("pinned, delayed, kind, by_message", [
    (False, False, "idle", True),
    (False, True, "delayed", True),
    (True, False, "pinned", False),
])
def test_hold_of_tells_the_kinds_apart(pinned, delayed, kind, by_message):
    hold = ss.hold_of(_held("w1", pinned=pinned, delayed=delayed))
    assert hold["kind"] == kind
    assert hold["wakes_on_message"] is by_message
    assert hold["reason"] == "idle"
    assert hold["since"] == "2026-12-17T08:00:00+00:00"
    if by_message:
        assert "a mesh message (send) wakes it" in hold["wakes_on"]
    else:
        assert "claunch hold <name> --wake" in hold["wakes_on"]
        assert "claunch respawn <name>" in hold["wakes_on"]


def test_hold_of_is_none_for_a_running_or_plainly_exited_session():
    assert ss.hold_of(_Sess("w1")) is None
    assert ss.hold_of(_Sess("w2", exited=True)) is None


def test_an_idle_held_session_reads_asleep_and_says_a_message_wakes_it(home):
    app = _app(_Manager(w3=_held("w3")))
    row = ss.summarize(app, "w3", run=lambda n, c: {"run_waiting": True})
    assert row["state"] == "asleep"
    assert "asleep, not ended" in row["why"]
    assert "a mesh message (send) wakes it" in row["why"]


def test_a_pinned_hold_reads_person_and_names_the_hold_it_waits_on(home):
    app = _app(_Manager(w3=_held("w3", pinned=True)))
    row = ss.summarize(app, "w3", run=lambda n, c: {})
    assert row["state"] == "person"
    assert row["on"] == {"kind": "hold", "id": "pinned", "target": "live"}
    assert "pinned hold" in row["why"]


def test_a_held_session_whose_run_waits_on_a_person_stays_person(home):
    app = _app(_Manager(w3=_held("w3")))
    row = ss.summarize(app, "w3", run=lambda n, c: {"person": "choice:merge"})
    assert row["state"] == "person"
    assert "asleep" not in row["why"]


def test_falling_asleep_tells_no_parent():
    # Being held is not a fault: the parent alert stays on stalled and error
    # (claunch-8f6s2 review (a)).
    assert ss.ASLEEP not in ss.ALERT_STATES
    assert set(ss.ALERT_STATES) == {ss.STALLED, ss.ERROR}


def test_the_child_stall_clock_does_not_time_an_asleep_child():
    # cflow2_clock resets the stall clock for a child that is not stalled;
    # an idle-held child read WAITING there before ASLEEP existed
    # (claunch-8f6s2 review (b)).
    import inspect

    from claude_launcher.daemon import cflow2_clock

    src = inspect.getsource(cflow2_clock)
    assert "session_state.JOB, session_state.WAITING, session_state.ASLEEP" in src
