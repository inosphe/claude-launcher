"""Nudges for an ask that keeps waiting (daemon/ask_nudge.py, claunch-8aw16.2).

T1 the schedule: 30, 30, 60, 90, 150, 240, 360, 360 ... minutes -- fibonacci
   from a 30-minute base, capped at six hours (the person's plan decision)
T2 the clock stamps an unanswered ask when its nudge is due and lays the next
   one on the same schedule; nothing is due between two firings
T3 the stop button's mark is on the ask entry, so a store opened again on the
   same file (a daemon restart) still does not nudge it -- the question itself
   keeps waiting and can still be answered
T4 an answered, withdrawn or gate-closed ask is never nudged; a gate whose
   run cannot be read is still nudged (8aw16.1's rule: unknown is waited on)
T5 the rail carries the asks a nudge went out for, per session, with the count
T6 an ask posted before this feature has no schedule block; its message time
   dates it, so a long-waiting card is nudged at the next tick and the
   schedule continues from there
T7 the rail lists every nudged ask of a session, not the rail's reply cap:
   the dashboard takes a card down for an ask missing from the answer
"""

import pytest

from claude_launcher.daemon import ask_nudge, thread_gates
from claude_launcher.cflow2 import runtime as cflow_runtime
from claude_launcher.threads import store as S

START = 1_000_000.0      # an injected wall clock, in epoch seconds


@pytest.fixture
def st(tmp_path):
    return S.ThreadStore(tmp_path / "threads.sqlite3")


def _thread(st, name="s1", title="T", text="hi"):
    return st.open(S.USER, name, title, text)["thread"]["id"]


def _ask(st, tid, *, at=START, gate=None, owner="s1"):
    data = {"type": "text", "choices": [], "answer": None, "nudge": S.new_nudge(at)}
    if gate is not None:
        data["gate"] = gate
    return st.post(owner, tid, "이대로 갈까요?", kind="ask", data=data)["message"]


def test_t1_the_schedule_is_fibonacci_capped_at_six_hours():
    minutes = [ask_nudge.interval(S.NUDGE_BASE, step) / 60 for step in range(1, 9)]
    # fib(1..8) = 1,1,2,3,5,8,13,21 -- 13 and 21 would pass the 360-minute cap.
    assert minutes == [30, 30, 60, 90, 150, 240, 360, 360]


def test_t2_the_clock_nudges_on_the_schedule(st):
    tid = _thread(st)
    ask = _ask(st, tid)

    assert ask_nudge.tick(st, now=START + 60) == [], "a minute after the ask: nothing yet"
    first = ask_nudge.tick(st, now=START + 30 * 60)
    assert [(s["seq"], s["count"]) for s in first] == [(ask["seq"], 1)]
    assert first[0]["session"] == "s1" and first[0]["next_at"] == START + 60 * 60

    assert ask_nudge.tick(st, now=START + 59 * 60) == [], "between two firings"

    # 30, 60, 120, 210, 360 minutes after the ask: 30, 30, 60, 90, 150 apart.
    for step, minutes in enumerate((60, 120, 210, 360), start=2):
        sent = ask_nudge.tick(st, now=START + minutes * 60)
        assert [(s["count"], s["at"]) for s in sent] == [(step, START + minutes * 60)]

    row = [m for m in st.read(tid)["messages"] if m["kind"] == "ask"][0]
    assert row["data"]["nudge"]["count"] == 5
    assert row["data"]["nudge"]["last_at"] == START + 360 * 60
    # The sixth firing is 240 minutes (fib(6) = 8) after the fifth, so at 600.
    assert row["data"]["nudge"]["next_at"] == START + 600 * 60


def test_t3_a_stop_survives_a_restart_and_leaves_the_question_waiting(st, tmp_path):
    tid = _thread(st)
    ask = _ask(st, tid)
    assert ask_nudge.tick(st, now=START + 30 * 60), "the first nudge goes out"

    stopped = st.stop_nudge(S.USER, tid, ask["seq"])
    assert stopped["data"]["nudge"]["stopped_at"] is not None
    assert stopped["data"]["nudge"]["next_at"] is None

    restarted = S.ThreadStore(tmp_path / "threads.sqlite3")
    assert restarted.due_asks(START + 10 * 24 * 3600) == [], "a restart keeps the stop"
    assert ask_nudge.tick(restarted, now=START + 60 * 60) == []

    # Stopping again is the same state; the question still waits for its answer.
    assert restarted.stop_nudge(S.USER, tid, ask["seq"])["data"]["nudge"]["stopped_at"] is not None
    opening = restarted.open_asks("s1")
    assert opening == 1
    answered = restarted.answer(S.USER, tid, ask["seq"], text="간다")
    assert answered["data"]["answer"]["text"] == "간다"


def test_t4_settled_and_closed_asks_are_not_nudged(st, tmp_path, monkeypatch):
    tid = _thread(st)
    answered = _ask(st, tid)
    withdrawn = _ask(st, tid)
    st.answer(S.USER, tid, answered["seq"], text="응")
    st.withdraw(S.USER, tid, withdrawn["seq"], kind="cancel")
    # claunch-8aw16.14: the asking session's own withdrawal stops it the same way
    called_off = _ask(st, tid)
    st.withdraw("s1", tid, called_off["seq"], kind="cancel", text="다른 경로로 답을 얻음")
    assert st.due_asks(START + 24 * 3600) == []

    # A gate entry whose run cannot be READ is not closed: 8aw16.1's rule
    # (thread_gates.states_of) calls that state "unknown", and a person still
    # waits on it -- so the nudge keeps going rather than going quiet when the
    # daemon is in trouble.
    def _boom(**_kw):
        raise RuntimeError("run store unreadable")
    monkeypatch.setattr(cflow_runtime, "status", _boom)
    unknown = _ask(st, tid, gate={"kind": "ask", "ask": "ask2-x", "cwd": "/run", "scope": "s1@main"})
    sent = ask_nudge.tick(st, now=START + 30 * 60)
    assert [(s["seq"], s["count"]) for s in sent] == [(unknown["seq"], 1)]
    assert ask_nudge.gate_open({"data": {"gate": {"kind": "ask", "ask": "ask2-x",
                                                  "cwd": "/run", "scope": "s1@main"}}})

    # A run that says it moved past the gate closes it -- and the closed
    # entry is stamped on the ask, so later ticks do not read the run for it
    # again (claunch-8aw16.2 review).
    reads = []

    def _live(**_kw):
        reads.append(_kw.get("scope"))
        return {"status": "running", "asks": [{"ask": "ask2-live"}], "choices": []}

    monkeypatch.setattr(cflow_runtime, "status", _live)
    live = _ask(st, tid, gate={"kind": "ask", "ask": "ask2-live", "cwd": "/run", "scope": "s1@main"})
    stale = _ask(st, tid, gate={"kind": "ask", "ask": "ask2-gone", "cwd": "/run2", "scope": "s2@main"})
    sent = ask_nudge.tick(st, now=START + 30 * 60)
    assert [(s["seq"], s["count"]) for s in sent] == [(live["seq"], 1)]
    assert stale["seq"] not in [s["seq"] for s in sent]
    assert len(reads) == 2, "one run read per (cwd, scope) pair, not one per ask"

    stale_row = [m for m in st.read(tid)["messages"] if m["seq"] == stale["seq"]][0]
    assert stale_row["data"]["nudge"]["gate_closed_at"] == START + 30 * 60
    assert stale["seq"] not in [r["seq"] for r in st.due_asks(START + 24 * 3600)]

    reads.clear()
    ask_nudge.tick(st, now=START + 31 * 60)
    assert reads == [], "a closed gate is not re-read on every tick"

    # The run ended: nothing it posted still waits.
    monkeypatch.setattr(cflow_runtime, "status", lambda **_kw: {"status": "done", "asks": [], "choices": []})
    # claunch-52tf7: the run-state read is reused while the run's own files are
    # unchanged, and this fake slot has no files to notice a change in — a test
    # that swaps the reader itself drops what was read before, as a caller
    # would after a write the files did not record.
    thread_gates.clear_run_state_cache()
    assert not ask_nudge.gate_open({"data": {"gate": {"kind": "ask", "ask": "ask2-live",
                                                     "cwd": "/run", "scope": "s1@main"}}})


CATEGORIES = {
    "s-live": "running", "s-hold": "hold", "s-delayed": "delayed",
    "s-paused": "paused", "s-killed": "killed", "s-archived": "archived",
    "s-failed": "failed",
}
ENDED = ("s-paused", "s-killed", "s-archived", "s-failed")


def _one_ask_each(st):
    return {owner: _ask(st, _thread(st, name=owner), owner=owner)
            for owner in CATEGORIES}


def test_t8_an_ended_sessions_ask_is_not_nudged_again(st):
    """A paused, killed, archived or failed session has ended and cannot
    answer, so its ask is not told again -- the question keeps waiting for an
    answer and a resumed session is nudged again (claunch-evjml; ``failed`` is
    claunch-dq4e5). A session that is still going to answer (running) or that
    is queued to come back (hold, delayed) keeps its schedule exactly as
    before."""
    asks = _one_ask_each(st)
    sent = ask_nudge.tick(st, now=START + 30 * 60, category_of=CATEGORIES.get)
    nudged = {s["session"] for s in sent}
    assert nudged == {"s-live", "s-hold", "s-delayed"}
    assert {s["seq"] for s in sent} == {asks[n]["seq"] for n in nudged}

    # Nothing was stamped on the ended ones: the ask still waits, so a session
    # that comes back is nudged at the original time -- not lost, and not
    # repeated while it was gone.
    for owner in ENDED:
        row = [m for m in st.read(asks[owner]["thread"])["messages"]
               if m["seq"] == asks[owner]["seq"]][0]
        assert (row["data"]["nudge"] or {}).get("last_at") is None


def test_t8b_a_resumed_session_is_nudged_again(tmp_path):
    st = S.ThreadStore(tmp_path / "resumed.sqlite3")
    asks = _one_ask_each(st)
    resumed = dict(CATEGORIES, **{"s-killed": "running"})
    sent = ask_nudge.tick(st, now=START + 30 * 60, category_of=resumed.get)
    assert "s-killed" in {s["session"] for s in sent}
    assert asks["s-killed"]["seq"] in {s["seq"] for s in sent}


def test_t8c_a_session_the_lookup_cannot_resolve_is_still_nudged(tmp_path):
    """Unknown is waited on, the same rule ``gate_open`` keeps: a registry
    that cannot answer is not evidence that the session ended."""
    st = S.ThreadStore(tmp_path / "unknown.sqlite3")
    _one_ask_each(st)

    def _unknown(name):
        raise RuntimeError("registry offline")

    sent = ask_nudge.tick(st, now=START + 30 * 60, category_of=_unknown)
    assert {s["session"] for s in sent} == set(CATEGORIES)


def test_t9_the_clock_reads_the_daemons_session_category():
    """The wiring ends at one question: this daemon's session of that name is
    which category. ``install`` passes it ``app["manager"]``; a store-only
    caller passes nothing and keeps nudging every due ask."""
    from types import SimpleNamespace
    from claude_launcher.daemon import ask_nudge, session as session_mod

    killed = SimpleNamespace(archived_at=None, exited=True, held_at=None,
                             delayed_at=None, failed_at=None, paused_at=None)
    running = SimpleNamespace(archived_at=None, exited=False, held_at=None,
                              delayed_at=None, failed_at=None, paused_at=None)
    assert session_mod.session_category(killed) == "killed"
    assert session_mod.session_category(running) == "running"

    class Manager:
        def get(self, name):
            return {"s-killed": killed, "s-live": running}[name]

    category_of = ask_nudge.session_categories(Manager())
    assert category_of("s-killed") == "killed"
    assert category_of("s-live") == "running"
    assert category_of("s-elsewhere") is None, "unknown is not an ended session"
    assert ask_nudge.session_categories(None) is None


def test_t6_an_ask_from_before_the_schedule_is_dated_by_its_message(st, monkeypatch):
    """The cards that waited longest are the ones posted before this feature,
    and they carry no ``nudge`` block at all. Its message time dates it, so
    the person is told once at the next tick and the schedule runs from there."""
    tid = _thread(st)
    old = st.post("s1", tid, "예전 질문", kind="ask",
                  data={"type": "text", "choices": [], "answer": None})["message"]
    assert "nudge" not in (old.get("data") or {})

    # Its message time is the clock's origin: nothing before it plus the base.
    at = S.nudge_due_at(old)
    assert at is not None
    assert ask_nudge.tick(st, now=START + 60) == [], "the message is dated long before START"
    sent = ask_nudge.tick(st, now=at + 1)
    assert [(s["seq"], s["count"]) for s in sent] == [(old["seq"], 1)]

    row = [m for m in st.read(tid)["messages"] if m["kind"] == "ask"][0]
    assert row["data"]["nudge"]["count"] == 1
    assert row["data"]["nudge"]["next_at"] == at + 1 + S.NUDGE_BASE
    assert st.rail_nudges()["s1"][0]["count"] == 1


def test_t5_the_rail_carries_what_was_nudged(st):
    tid = _thread(st)
    ask = _ask(st, tid)
    assert st.rail_nudges() == {}, "nothing nudged yet"

    ask_nudge.tick(st, now=START + 30 * 60)
    rows = st.rail_nudges()
    assert list(rows) == ["s1"]
    row = rows["s1"][0]
    assert (row["thread"], row["seq"], row["count"]) == (tid, ask["seq"], 1)
    assert row["title"] == "T" and row["excerpt"]

    st.stop_nudge(S.USER, tid, ask["seq"])
    assert st.rail_nudges() == {}, "a stopped ask is not announced again"


def test_t7_the_rail_carries_every_nudged_ask_of_a_session(st):
    """A session may hold up to MAX_OPEN_ASKS unanswered asks, so the rail
    cannot cap the nudge list lower than that: the dashboard takes a card
    down for an ask missing from an answer (claunch-8aw16.2 review)."""
    tid = _thread(st)
    asks = [_ask(st, tid) for _ in range(7)]
    assert len(asks) > S.RAIL_REPLIES
    sent = ask_nudge.tick(st, now=START + 30 * 60)
    assert len(sent) == len(asks)
    rows = st.rail_nudges()["s1"]
    assert [r["seq"] for r in rows] == [a["seq"] for a in asks]
    assert all(r["count"] == 1 for r in rows)


def test_t10_the_rail_leaves_out_an_ended_sessions_card(st):
    """claunch-dq4e5: the card comes down for a session that has ended, not
    only its nudge stopping. The rail takes the same lookup the tick uses
    (``ask_nudge.session_categories``); a caller that gives none keeps every
    row, and a name the lookup cannot resolve keeps its card -- unknown is
    waited on, the same rule the tick follows."""
    _one_ask_each(st)
    # Every ask is nudged first (no lookup), so every card is up.
    assert len(ask_nudge.tick(st, now=START + 30 * 60)) == len(CATEGORIES)
    assert set(st.rail_nudges()) == set(CATEGORIES)

    rows = st.rail_nudges(category_of=CATEGORIES.get,
                          ended_categories=ask_nudge.ENDED_CATEGORIES)
    assert set(rows) == {"s-live", "s-hold", "s-delayed"}
    assert all(row["count"] == 1 for items in rows.values() for row in items)

    def _unknown(_name):
        raise RuntimeError("registry offline")

    assert set(st.rail_nudges(category_of=_unknown,
                              ended_categories=ask_nudge.ENDED_CATEGORIES)) == set(CATEGORIES)
    assert set(st.rail_nudges(category_of=lambda _name: None,
                              ended_categories=ask_nudge.ENDED_CATEGORIES)) == set(CATEGORIES)


def test_t11_a_card_already_up_comes_down_when_the_session_ends(st):
    """The request path re-asks the lookup on every poll: a session that ends
    after its card went up loses the card on the next answer, without a tick
    and without a thread write. The count of what stays matches what the same
    answer carried before (claunch-dq4e5)."""
    _one_ask_each(st)
    ask_nudge.tick(st, now=START + 30 * 60)
    before = st.rail_nudges(category_of=CATEGORIES.get,
                            ended_categories=ask_nudge.ENDED_CATEGORIES)
    assert "s-live" in before and before["s-live"][0]["count"] == 1

    later = dict(CATEGORIES, **{"s-live": "failed"})
    after = st.rail_nudges(category_of=later.get,
                           ended_categories=ask_nudge.ENDED_CATEGORIES)
    assert "s-live" not in after, "the card is down the poll after the session failed"
    assert after["s-hold"] == before["s-hold"], "a live card keeps its count"
