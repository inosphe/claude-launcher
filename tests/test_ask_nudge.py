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

from claude_launcher.daemon import ask_nudge
from claude_launcher.cflow2 import runtime as cflow_runtime
from claude_launcher.threads import store as S

START = 1_000_000.0      # an injected wall clock, in epoch seconds


@pytest.fixture
def st(tmp_path):
    return S.ThreadStore(tmp_path / "threads.sqlite3")


def _thread(st, name="s1", title="T", text="hi"):
    return st.open(S.USER, name, title, text)["thread"]["id"]


def _ask(st, tid, *, at=START, gate=None):
    data = {"type": "text", "choices": [], "answer": None, "nudge": S.new_nudge(at)}
    if gate is not None:
        data["gate"] = gate
    return st.post("s1", tid, "이대로 갈까요?", kind="ask", data=data)["message"]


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
    assert not ask_nudge.gate_open({"data": {"gate": {"kind": "ask", "ask": "ask2-live",
                                                     "cwd": "/run", "scope": "s1@main"}}})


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
