"""Context summaries, stage 2 (claunch-5cijd.2): events read from the thread,
QA and plan stores and from cflow2 run files, filed once in the ledger,
attached to segments by time, listed in the segment's summary prompt and
served by the read routes.

The thread, QA and plan records are written through the real stores, so their
shape is whatever those stores write. The cflow2 records are the shape the
runtime writes: the ask record and the journal lines below are copied from
runs of this repository (``s7341-a@main``, ``s7341-b@main``) with the long
texts cut. No test calls an LLM or Jev: both are replaced, and the collector
is asserted to add no call of either.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import store
from claude_launcher.cflow2 import store as run_store
from claude_launcher.daemon import briefing, ctxsum, ctxsum_events, ctxsum_store, jev
from claude_launcher.daemon import transcript_view as tv
from claude_launcher.plan import store as plan_store
from claude_launcher.qa import store as qa_store
from claude_launcher.threads import store as thread_store

S = "s1"
SEGMENT_JSON = json.dumps({"title": "사건 인용", "summary": "사용자가 방안을 정했다(m-1).",
                           "decisions": [], "open": []}, ensure_ascii=False)
SESSION_JSON = json.dumps({"goal": "g", "state": "s", "progress": [], "open": []})


def run(coro):
    return asyncio.run(coro)


class FakeDef:
    def __init__(self, name=S, cwd="", parent=None):
        self.name, self.harness, self.task, self.parent, self.cwd = name, "claude", None, parent, cwd


# --------------------------------------------------------------------------- #
# stores
# --------------------------------------------------------------------------- #
@pytest.fixture
def ledger(tmp_path):
    led = ctxsum_store.Ledger(tmp_path / "ledger" / "ctxsum.sqlite")
    yield led
    led.close()


@pytest.fixture
def threads(tmp_path):
    st = thread_store.ThreadStore(tmp_path / "threads.sqlite")
    yield st
    st.close_connection()


@pytest.fixture
def qa(tmp_path):
    st = qa_store.QaStore(tmp_path / "qa.sqlite")
    yield st
    st.close_connection()


@pytest.fixture
def plans(tmp_path):
    return plan_store.PlanStore(tmp_path / "plan.sqlite")


@pytest.fixture
def collector(threads, qa, plans):
    return ctxsum_events.Collector(threads=threads, qa=qa, plans=plans,
                                   slots=lambda name, sdef: [])


def _by_key(ledger, kind=None):
    return {e["key"]: e for e in ledger.events(S) if kind is None or e["kind"] == kind}


# --------------------------------------------------------------------------- #
# cflow2 records, as the runtime writes them
# --------------------------------------------------------------------------- #
RUN_ID = "20261116-052110-aa11bb"
ASK = {   # state["asks"]["ask2-551f81ff"] of s7341-a@main, prompt cut
    "id": "ask2-551f81ff", "instance": "round/land/peer-review@134",
    "node": "round/land/peer-review", "label": "peer-review", "kind": "decision",
    "prompt": "이 메시의 워커 하나가 한 회차의 목표를 자기 브랜치에 커밋했고\n표적 테스트가 green이다.",
    "from": [{"role": "reviewer", "scope": "descendant", "connect": False}],
    "otherwise": "self", "default_option": "pass", "timeout": 900.0,
    "options": [{"name": "pass", "outcome": "ok", "description": "리뷰 통과"},
                {"name": "changes", "outcome": "changes", "description": "고칠 것이 있다"}],
    "status": "answered", "resolution": "asked", "group": 0,
    "asked": [{"kind": "member", "session": "s7341-a-1", "handle": "reviewer-s7341-a",
               "role": "reviewer", "roles": ["reviewer"]}],
    "opened": "2026-11-16T06:21:29+00:00", "opened_at": 1794810089.3993938, "visit": 1,
    "closed": "2026-11-16T06:31:23+00:00",
    "answer": {"decision": "pass", "by": "reviewer-s7341-a",
               "reason": "diff 11개 파일을 읽었다. 108 passed.", "channel": "responder"},
}
JOURNAL = [   # journal.jsonl lines of s7341-b@main; the end-decision pair has the same shape
    {"ts": "2026-11-16T06:53:02+00:00", "event": "entered", "node": "round/resolve/issue-check",
     "instance": "round/resolve/issue-check@20", "type": "choose", "label": "issue-check"},
    {"ts": "2026-11-16T06:53:02+00:00", "event": "waiting", "node": "round/resolve/issue-check",
     "instance": "round/resolve/issue-check@20", "kind": "choose", "chooser": "agent"},
    {"ts": "2026-11-16T06:53:06+00:00", "event": "selected", "node": "round/resolve/issue-check",
     "instance": "round/resolve/issue-check@20", "option": "claimed",
     "reason": "보드에 in_progress로 있다.", "by": "agent"},
    {"ts": "2026-11-16T07:40:00+00:00", "event": "waiting", "node": "end/end-decision",
     "instance": "end/end-decision@301", "kind": "choose", "chooser": "user"},
    {"ts": "2026-11-16T07:55:10+00:00", "event": "selected", "node": "end/end-decision",
     "instance": "end/end-decision@301", "option": "close", "reason": "끝내도 된다", "by": "user"},
    {"ts": "2026-11-16T07:56:00+00:00", "event": "selected", "node": "rounds",
     "instance": "rounds@5", "option": "extend", "by": 1, "kind": "loop_limit"},
]


def _state(**extra):
    return {"run_id": RUN_ID, "workflow": "improv-worker-v2", "status": "running",
            "driver": S, "driver_parent": "s7341", "asks": {}, "inst": {}, **extra}


# --------------------------------------------------------------------------- #
# text and time
# --------------------------------------------------------------------------- #
def test_store_timestamps_of_every_spelling_read_as_one_clock():
    z = ctxsum_events.to_epoch("2026-11-16T06:21:29Z")
    assert z == ctxsum_events.to_epoch("2026-11-16T06:21:29+00:00")
    assert z == ctxsum_events.to_epoch("2026-11-16T15:21:29+09:00")
    assert z == ctxsum_events.to_epoch("2026-11-16T06:21:29")   # no offset reads as UTC
    assert ctxsum_events.to_epoch("2026-11-16T06:21:29.500Z") == z + 0.5
    assert ctxsum_events.to_epoch(1794810089.4) == 1794810089.4
    assert ctxsum_events.to_epoch("") is None and ctxsum_events.to_epoch("어제") is None
    assert ctxsum_events.to_epoch(None) is None and ctxsum_events.to_epoch(True) is None


def test_a_persons_text_is_quoted_and_an_agents_is_cut_to_its_first_line():
    user = "첫 줄이다.\n\n둘째 줄도   남는다. " + "가" * 400
    quoted = ctxsum_events.quote_of(user, "user")
    assert quoted.startswith("첫 줄이다. 둘째 줄도 남는다. 가")
    assert len(quoted) == ctxsum_events.QUOTE_USER and quoted.endswith("…")
    agent = "\n요약 한 줄 " + "나" * 300 + "\n상세는 버린다"
    cut = ctxsum_events.quote_of(agent, "agent")
    assert cut.startswith("요약 한 줄") and "상세" not in cut
    assert len(cut) == ctxsum_events.QUOTE_AGENT
    assert ctxsum_events.quote_of("짧다", "session") == "짧다"


# --------------------------------------------------------------------------- #
# the ledger
# --------------------------------------------------------------------------- #
def test_a_stage_one_ledger_file_gains_the_event_tables(tmp_path):
    path = tmp_path / "ctxsum.sqlite"
    led = ctxsum_store.Ledger(path)
    led.new_segment(S, "src", 0, "2026-11-16T00:00:00Z", 1.0)
    led.close()
    with sqlite3.connect(path) as db:   # the file as stage 1 left it
        db.execute("DROP TABLE events")
        db.execute("DROP TABLE event_cursors")
        db.execute("PRAGMA user_version = 1")
    led = ctxsum_store.Ledger(path)
    try:
        assert ctxsum_store.SCHEMA_VERSION == 5
        assert len(led.segments(S)) == 1 and led.events(S) == []
        assert led.upsert_event(S, {"kind": "qa", "key": "qa-1", "ts": 2.0}, now=3.0) == "new"
    finally:
        led.close()
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 5


def test_an_event_is_one_row_per_session_kind_and_key(ledger):
    event = {"kind": "qa", "key": "qa-1", "ref": "qa-1", "author": "agent", "ts": 100.0,
             "quote": "어느 안인가", "needs_answer": True, "status": "open",
             "data": {"options": ["A", "B"]}}
    assert ledger.upsert_event(S, event, now=200.0) == "new"
    assert ledger.upsert_event(S, dict(event), now=201.0) == "same"
    row = ledger.event(S, "qa", "qa-1")
    assert row["updated_at"] == 200.0 and row["data"] == {"options": ["A", "B"]}
    ledger.attach_event(row["id"], 7, 202.0)

    answered = {**event, "ts": 999.0, "status": "answered", "answer": "A",
                "answered_by": "user", "answered_at": 300.0}
    assert ledger.upsert_event(S, answered, now=301.0) == "updated"
    rows = ledger.events(S)
    assert len(rows) == 1
    row = rows[0]
    assert (row["status"], row["answer"], row["answered_by"]) == ("answered", "A", "user")
    # the answer changes the row where it is: its time and segment stay
    assert (row["ts"], row["segment_id"], row["created_at"]) == (100.0, 7, 200.0)
    ledger.attach_event(row["id"], 9, 302.0)
    assert ledger.event(S, "qa", "qa-1")["segment_id"] == 7

    # the same key under another kind, or another session, is another event
    assert ledger.upsert_event(S, {**event, "kind": "thread_ask"}, now=1.0) == "new"
    assert ledger.upsert_event("s2", event, now=1.0) == "new"
    assert [e["key"] for e in ledger.unanswered_events(S)] == ["qa-1"]
    assert ledger.unanswered_events(S, ("qa",)) == []
    assert len(ledger.unanswered_events("s2")) == 1


# --------------------------------------------------------------------------- #
# threads
# --------------------------------------------------------------------------- #
def test_thread_messages_are_filed_with_who_wrote_them(threads, ledger, collector):
    thread = threads.open("user", S, "묶음 기준", "통합 트리로 가자.\n이유는 둘이다.")["thread"]
    tid = thread["id"]
    threads.post(S, tid, "확인했다. 통합 트리로 진행한다.\n\n- 상세 1\n- 상세 2")
    threads.invite("user", tid, "s9")
    threads.post("s9", tid, "검토 의견: 위치 고정이 필요하다")
    threads.post(S, tid, "손님이 나갔다", system=True)
    out = collector.collect(S, FakeDef(), ledger, now=1000.0)
    assert out["new"] == 3 and out["errors"] == {}

    rows = ledger.events(S)
    assert [r["kind"] for r in rows] == ["thread"] * 3
    user, agent, guest = rows
    assert (user["author"], user["quote"]) == ("user", "통합 트리로 가자. 이유는 둘이다.")
    assert (agent["author"], agent["quote"]) == ("agent", "확인했다. 통합 트리로 진행한다.")
    assert (guest["author"], guest["author_name"]) == ("session", "s9")
    for row in rows:
        assert row["key"].startswith("m-") and row["ref"] == row["key"]
        assert row["container"] == tid and row["title"] == "묶음 기준"
        assert row["needs_answer"] == 0 and row["data"]["thread"] == tid
    stored = threads.read(tid)["messages"]
    assert [r["key"] for r in rows] == [m["id"] for m in stored if m["author"] != "system"]
    assert user["ts"] == ctxsum_events.to_epoch(stored[0]["at"])


def test_a_second_pass_files_nothing_twice_and_reads_only_what_is_new(
        threads, ledger, collector, monkeypatch):
    tid = threads.open("user", S, "주제", "첫 글")["thread"]["id"]
    threads.post(S, tid, "답")
    assert collector.collect(S, FakeDef(), ledger, now=1.0)["new"] == 2
    again = collector.collect(S, FakeDef(), ledger, now=2.0)
    assert (again["new"], again["updated"]) == (0, 0) and len(ledger.events(S)) == 2

    floors = []
    scan = threads.scan
    monkeypatch.setattr(threads, "scan", lambda owner, **kw: floors.append(kw) or scan(owner, **kw))
    threads.post("user", tid, "둘째 글")
    third = collector.collect(S, FakeDef(), ledger, now=3.0)
    assert third["new"] == 1 and len(ledger.events(S)) == 3
    assert floors == [{"after": 2}]   # the cursor: the last seq already filed


class _ThreadClock(datetime):
    """``thread_store.datetime`` with ``now()`` set by the test."""

    at: datetime

    @classmethod
    def now(cls, tz=None):
        return cls.at


def test_a_thread_ask_is_open_until_the_user_answers_it_in_place(
        threads, ledger, collector, monkeypatch):
    # The ask and its answer are both stamped by thread_store._now(). The
    # answer is taken 0.6 s *before* the ask on the wall clock -- this
    # machine's time.time() steps back by up to 0.611 s (claunch-gkdp7,
    # claunch-qssp0) -- and _now() must still not stamp it earlier.
    asked = datetime(2026, 11, 27, 0, 0, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(thread_store, "datetime", _ThreadClock)
    monkeypatch.setattr(thread_store, "_last_now", "")
    _ThreadClock.at = asked
    tid = threads.open(S, S, "확인", "방향을 묻는다")["thread"]["id"]
    ask = threads.post(S, tid, "A안과 B안 가운데 어느 쪽인가?", kind="ask",
                       data={"type": "choice", "choices": ["A", "B"], "answer": None})["message"]
    text_ask = threads.post(S, tid, "이름을 정해 달라", kind="ask",
                            data={"type": "text", "choices": [], "answer": None})["message"]
    collector.collect(S, FakeDef(), ledger, now=10.0)
    row = ledger.event(S, "thread_ask", ask["id"])
    assert (row["status"], row["needs_answer"], row["author"]) == ("open", 1, "agent")
    assert row["data"]["choices"] == ["A", "B"] and row["answer"] == ""
    assert {e["key"] for e in ledger.unanswered_events(S)} == {ask["id"], text_ask["id"]}
    ledger.attach_event(row["id"], 3, 11.0)

    _ThreadClock.at = asked - timedelta(seconds=0.6)
    threads.answer("user", tid, ask["seq"], decision="B", text="B가 단순하다")
    threads.withdraw("user", tid, text_ask["seq"], kind="rediscuss", text="질문이 이르다")
    out = collector.collect(S, FakeDef(), ledger, now=20.0)
    assert (out["new"], out["updated"]) == (0, 2)
    after = ledger.event(S, "thread_ask", ask["id"])
    assert after["id"] == row["id"] and after["segment_id"] == 3 and after["ts"] == row["ts"]
    assert (after["status"], after["answer"], after["answered_by"]) == (
        "answered", "B — B가 단순하다", "user")
    assert after["ts"] == asked.timestamp()
    assert after["answered_at"] == after["ts"]
    gone = ledger.event(S, "thread_ask", text_ask["id"])
    assert (gone["status"], gone["answer"]) == ("withdrawn", "[rediscuss] — 질문이 이르다")
    assert ledger.unanswered_events(S) == []
    assert len(_by_key(ledger, "thread_ask")) == 2   # no second row for the answer


# --------------------------------------------------------------------------- #
# QA
# --------------------------------------------------------------------------- #
def test_a_qa_question_and_its_answer_are_one_event(qa, ledger, collector):
    q = qa.ask(S, title="요약 길이를 어떻게 둘까?", body="short / default / long",
               options=[{"label": "short"}, {"label": "default"}])
    collector.collect(S, FakeDef(), ledger, now=10.0)
    row = ledger.event(S, "qa", q["id"])
    assert q["id"].startswith("qa-") and row["ref"] == q["id"]
    assert (row["status"], row["author"], row["quote"]) == ("open", "agent", "요약 길이를 어떻게 둘까?")
    assert row["data"]["options"] == ["short", "default"]
    assert [e["key"] for e in ledger.unanswered_events(S)] == [q["id"]]

    qa.answer("user", q["id"], q["revision"], text="짧게 가자", choices=["short"])
    assert collector.collect(S, FakeDef(), ledger, now=20.0)["updated"] == 1
    row = ledger.event(S, "qa", q["id"])
    assert (row["status"], row["answer"], row["answered_by"]) == ("answered", "short — 짧게 가자", "user")
    assert ledger.unanswered_events(S) == []

    # the session rewords an answered question: it waits on the user again
    now = qa.get(q["id"])
    qa.update(S, q["id"], now["revision"], title="요약 길이와 항목 수를 어떻게 둘까?")
    collector.collect(S, FakeDef(), ledger, now=30.0)
    row = ledger.event(S, "qa", q["id"])
    assert row["status"] == "stale" and row["quote"].startswith("요약 길이와 항목 수")
    assert [e["key"] for e in ledger.unanswered_events(S)] == [q["id"]]
    assert len(ledger.events(S)) == 1


def test_a_deleted_question_stops_waiting(qa, ledger, collector):
    q = qa.ask(S, title="지울 질문")
    collector.collect(S, FakeDef(), ledger, now=10.0)
    qa.delete(S, q["id"], q["revision"])
    collector.collect(S, FakeDef(), ledger, now=20.0)
    row = ledger.event(S, "qa", q["id"])
    assert row["status"] == "closed" and row["data"]["gone"] is True
    assert ledger.unanswered_events(S) == []


# --------------------------------------------------------------------------- #
# plan
# --------------------------------------------------------------------------- #
def _decision(node_id, title, *, default=None, children=None):
    options = [{"label": "A안", "effect": "e", "risk": "r"},
               {"label": "B안", "effect": "e", "risk": "r"}]
    if default:
        next(o for o in options if o["label"] == default)["default"] = True
    return {"id": node_id, "kind": "decision", "title": title, "options": options,
            "children": children or []}


def test_plan_decisions_are_keyed_by_round_and_keep_who_answered(plans, ledger, collector):
    plans.new_round(S, S, run="run-1", round=1)
    doc = plans.get(S)
    plans.set(S, S, doc["revision"], title="2단계", steps=[
        {"id": "s1", "title": "구현"},
        _decision("d-tree", "트리의 묶음 기준"),
        _decision("d-quote", "인용 길이", default="A안"),
        _decision("d-outer", "바깥 결정", children=[
            {**_decision("d-inner", "B안일 때만 묻는 결정"), "under": "B안"}]),
    ])
    collector.collect(S, FakeDef(), ledger, now=10.0)
    rows = _by_key(ledger, "plan")
    assert set(rows) == {"run-1/1/d-tree", "run-1/1/d-quote", "run-1/1/d-outer"}
    tree, quote = rows["run-1/1/d-tree"], rows["run-1/1/d-quote"]
    assert (tree["ref"], tree["container"], tree["status"]) == ("d-tree", "run-1/1", "open")
    assert tree["quote"] == "트리의 묶음 기준" and tree["data"]["options"] == ["A안", "B안"]
    # the session's own default is an answer, by the agent
    assert (quote["status"], quote["answer"], quote["answered_by"]) == ("answered", "A안", "agent")
    assert {e["ref"] for e in ledger.unanswered_events(S)} == {"d-tree", "d-outer"}

    node = next(n for n in plan_store.walk(plans.get(S)["steps"]) if n["id"] == "d-tree")
    plans.decide("user", S, "d-tree", node["rev"], choice="B안", note="통합 트리")
    node = next(n for n in plan_store.walk(plans.get(S)["steps"]) if n["id"] == "d-quote")
    plans.decide("user", S, "d-quote", node["rev"], choice="B안")
    assert collector.collect(S, FakeDef(), ledger, now=20.0)["updated"] == 2
    rows = _by_key(ledger, "plan")
    assert (rows["run-1/1/d-tree"]["answer"], rows["run-1/1/d-tree"]["answered_by"]) == (
        "B안 — 통합 트리", "user")
    assert rows["run-1/1/d-tree"]["ts"] == tree["ts"]
    assert (rows["run-1/1/d-quote"]["answer"], rows["run-1/1/d-quote"]["answered_by"]) == ("B안", "user")
    assert len(rows) == 3


def test_a_node_id_reused_in_the_next_round_is_another_event(plans, ledger, collector):
    plans.new_round(S, S, run="run-1", round=1)
    plans.set(S, S, plans.get(S)["revision"], title="1회차",
              steps=[_decision("d1", "첫 회차의 결정"), _decision("d2", "답 없이 봉인될 결정")])
    node = next(n for n in plan_store.walk(plans.get(S)["steps"]) if n["id"] == "d1")
    plans.decide("user", S, "d1", node["rev"], choice="A안")
    collector.collect(S, FakeDef(), ledger, now=10.0)

    plans.new_round(S, S, run="run-1", round=2)
    plans.set(S, S, plans.get(S)["revision"], title="2회차",
              steps=[_decision("d1", "둘째 회차의 결정")])
    collector.collect(S, FakeDef(), ledger, now=20.0)
    rows = _by_key(ledger, "plan")
    assert set(rows) == {"run-1/1/d1", "run-1/1/d2", "run-1/2/d1"}
    assert rows["run-1/1/d1"]["answer"] == "A안" and rows["run-1/2/d1"]["status"] == "open"
    # nobody can answer a sealed round's decision any more
    assert rows["run-1/1/d2"]["status"] == "closed"
    assert [e["key"] for e in ledger.unanswered_events(S)] == ["run-1/2/d1"]
    assert ledger.event_cursor(S, "plan") == "1"
    assert collector.collect(S, FakeDef(), ledger, now=30.0)["updated"] == 0


# --------------------------------------------------------------------------- #
# cflow2 gates
# --------------------------------------------------------------------------- #
def test_an_ask_is_a_gate_event_answered_by_another_session():
    events = ctxsum_events.gate_events(_state(asks={ASK["id"]: ASK}), [], session=S,
                                       scope="s1@main")
    assert len(events) == 1
    e = events[0]
    assert (e["kind"], e["key"], e["ref"]) == ("gate", "ask2-551f81ff", "ask2-551f81ff")
    assert e["ts"] == ASK["opened_at"] and e["title"] == "peer-review"
    assert e["quote"] == "이 메시의 워커 하나가 한 회차의 목표를 자기 브랜치에 커밋했고"
    assert (e["status"], e["answered_by"], e["answered_by_name"]) == ("answered", "session", "s7341-a-1")
    assert e["answer"] == "pass — diff 11개 파일을 읽었다. 108 passed."
    assert e["answered_at"] == ctxsum_events.to_epoch("2026-11-16T06:31:23+00:00")
    assert e["data"]["options"] == ["pass", "changes"] and e["container"] == f"{RUN_ID}@s1@main"

    waiting = {**ASK, "status": "open"}
    waiting.pop("answer"), waiting.pop("closed")
    e = ctxsum_events.gate_events(_state(asks={ASK["id"]: waiting}), [], session=S)[0]
    assert (e["status"], e["answer"], e["answered_by"]) == ("open", "", "")
    for by, who in (("user", ("user", "")), ("parent", ("session", "s7341")),
                    ("unanswered", ("agent", "")), (S, ("agent", ""))):
        rec = {**ASK, "answer": {**ASK["answer"], "by": by}}
        e = ctxsum_events.gate_events(_state(asks={ASK["id"]: rec}), [], session=S)[0]
        assert (e["answered_by"], e["answered_by_name"]) == who


def test_only_a_choice_a_person_takes_part_in_is_a_gate_event():
    events = ctxsum_events.gate_events(_state(), JOURNAL, session=S)
    assert [e["key"] for e in events] == [f"{RUN_ID}:end/end-decision@301"]
    e = events[0]
    assert (e["ref"], e["title"], e["quote"]) == ("end/end-decision@301", "end-decision", "end-decision")
    assert (e["status"], e["answer"], e["answered_by"]) == ("answered", "close — 끝내도 된다", "user")
    assert e["ts"] == ctxsum_events.to_epoch("2026-11-16T07:40:00+00:00")

    open_only = ctxsum_events.gate_events(
        _state(), JOURNAL[:4], session=S,
        prompts={"end/end-decision@301": "회차가 끝났다. 세션을 닫을까?\n선택지…"})
    assert (open_only[0]["status"], open_only[0]["quote"]) == ("open", "회차가 끝났다. 세션을 닫을까?")
    every = ctxsum_events.gate_events(_state(), JOURNAL, session=S, all_choices=True)
    assert len(every) == 2   # the loop-limit extension is not a choice


def test_a_held_pick_is_the_agents_and_a_cancelled_choice_stops_waiting():
    # both pairs are journal lines of s7341-a@main, reasons cut
    journal = [
        {"ts": "2026-11-16T05:56:16+00:00", "event": "waiting", "node": "round/item/test-skip-gate",
         "instance": "round/item/test-skip-gate@90", "kind": "choose", "chooser": "user"},
        {"ts": "2026-11-16T06:01:11+00:00", "event": "left", "node": "round/item/test-skip-gate",
         "instance": "round/item/test-skip-gate@90", "outcome": "cancelled",
         "why": "par settled (race)"},
        {"ts": "2026-11-16T06:35:21+00:00", "event": "waiting", "node": "round/land/await-landing",
         "instance": "round/land/await-landing@162", "kind": "choose", "chooser": "agent"},
        {"ts": "2026-11-16T06:35:24+00:00", "event": "select_held", "option": "nudge",
         "node": "round/land/await-landing", "instance": "round/land/await-landing@162"},
        {"ts": "2026-11-16T06:45:16+00:00", "event": "selected", "node": "round/land/await-landing",
         "instance": "round/land/await-landing@162", "option": "nudge", "reason": "답이 없다",
         "by": "window"},
        {"ts": "2026-11-16T06:45:27+00:00", "event": "left", "node": "round/land/await-landing",
         "instance": "round/land/await-landing@162", "outcome": "ok"},
    ]
    events = ctxsum_events.gate_events(_state(), journal[:1], session=S)
    assert [(e["ref"], e["status"]) for e in events] == [("round/item/test-skip-gate@90", "open")]
    events = ctxsum_events.gate_events(_state(), journal, session=S)
    assert len(events) == 1   # the window released the agent's own pick: no person in it
    e = events[0]
    assert (e["status"], e["answer"], e["answered_by"]) == ("closed", "", "")
    assert e["data"]["left"] == "cancelled" and e["data"]["why"] == "par settled (race)"
    assert e["answered_at"] == ctxsum_events.to_epoch("2026-11-16T06:01:11+00:00")


def test_a_prompt_that_opens_with_a_bare_label_is_quoted_with_its_next_line():
    assert ctxsum_events.first_line("문제:\n표적 테스트를 건너뛸 것인가\n선택지", 120) == (
        "문제: 표적 테스트를 건너뛸 것인가")
    assert ctxsum_events.first_line("이 줄은 그대로다: 길고 스스로 뜻이 있는 문장이므로:\n다음", 120).endswith("이므로:")
    assert ctxsum_events.first_line("문제:", 120) == "문제:"


def test_a_choice_routed_to_the_parent_is_the_choice_and_not_a_second_gate():
    routed = {**ASK, "id": "ask2-0000aaaa", "instance": "end/end-decision@301",
              "label": "end-decision", "prompt": "The choice 'end-decision' stands on a person",
              "gate": {"id": "g-1", "target": "choice", "instance": "end/end-decision@301"},
              "answer": {"decision": "close", "by": "parent", "reason": "", "channel": "parent"}}
    events = ctxsum_events.gate_events(_state(asks={routed["id"]: routed}), JOURNAL[:4], session=S)
    assert [e["key"] for e in events] == [f"{RUN_ID}:end/end-decision@301"]
    e = events[0]
    assert e["data"]["ask"] == "ask2-0000aaaa" and e["quote"].startswith("The choice")
    assert (e["status"], e["answered_by"], e["answered_by_name"]) == ("answered", "session", "s7341")


def _write_run(cwd, scope, state, journal):
    st = run_store.RunStore(str(cwd), scope)
    st.dir.mkdir(parents=True, exist_ok=True)
    st.state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    st.journal_path.write_text(
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in journal), encoding="utf-8")
    return st.scope


def test_gates_are_read_from_every_run_slot_the_session_drives(home, tmp_path, ledger):
    cwd = tmp_path / "work"
    main = _write_run(cwd, S, _state(asks={ASK["id"]: ASK}), JOURNAL)
    nested = _write_run(cwd, main + "~c1", _state(
        run_id="nested-run", asks={"ask2-nested01": {**ASK, "id": "ask2-nested01"}}), [])
    _write_run(cwd, "other", _state(asks={"ask2-other001": {**ASK, "id": "ask2-other001"}}), [])
    sdef = FakeDef(cwd=str(cwd))
    assert ctxsum_events.run_slots(S, sdef) == [(str(cwd), main), (str(cwd), nested)]
    assert ctxsum_events.run_slots(S, FakeDef()) == []

    collector = ctxsum_events.Collector()   # no thread, QA or plan store: skipped
    out = collector.collect(S, sdef, ledger, now=10.0)
    assert out["errors"] == {} and out["new"] == 3
    assert set(_by_key(ledger, "gate")) == {
        "ask2-551f81ff", "ask2-nested01", f"{RUN_ID}:end/end-decision@301"}
    assert collector.collect(S, sdef, ledger, now=20.0)["new"] == 0


OPEN_ASK = {k: v for k, v in ASK.items() if k not in ("answer", "closed")}
OPEN_ASK.update(id="ask2-aaa", status="open")
OPEN_CHOICE = [{"ts": "2026-11-16T07:40:00+00:00", "event": "waiting", "node": "round/x",
                "instance": "round/x@1", "kind": "choose", "chooser": "user"}]


def _open_gates(home, tmp_path, ledger):
    """A run with one open ask and one choice waiting on the user, filed."""
    cwd = tmp_path / "work"
    scope = _write_run(cwd, S, _state(run_id="runA", asks={"ask2-aaa": OPEN_ASK}), OPEN_CHOICE)
    sdef = FakeDef(cwd=str(cwd))
    collector = ctxsum_events.Collector()
    assert collector.collect(S, sdef, ledger, now=10.0)["new"] == 2
    assert {e["key"] for e in ledger.unanswered_events(S)} == {"ask2-aaa", "runA:round/x@1"}
    return cwd, scope, sdef, collector


def test_gates_of_a_run_that_left_its_slot_are_closed(home, tmp_path, ledger):
    cwd, scope, sdef, collector = _open_gates(home, tmp_path, ledger)
    _write_run(cwd, scope, _state(run_id="runB"), [])   # a new run took the slot
    out = collector.collect(S, sdef, ledger, now=20.0)
    assert out["errors"] == {} and out["updated"] == 2
    assert ledger.unanswered_events(S) == []
    rows = _by_key(ledger, "gate")
    assert {r["status"] for r in rows.values()} == {"closed"}
    assert all(r["data"]["gone"] and r["data"]["run"] == "runA" for r in rows.values())
    assert collector.collect(S, sdef, ledger, now=30.0)["updated"] == 0


def test_gates_of_an_archived_slot_are_closed(home, tmp_path, ledger):
    cwd, scope, sdef, _ = _open_gates(home, tmp_path, ledger)
    collector = ctxsum_events.Collector(slots=lambda name, sdef: [])   # the slot is gone
    assert collector.collect(S, sdef, ledger, now=20.0)["updated"] == 2
    assert ledger.unanswered_events(S) == []


def test_gates_closed_by_an_empty_slot_list_reopen_when_the_run_is_read_again(
        home, tmp_path, ledger):
    """claunch-5cijd.2 REVIEW 2: a pass that reads no slot at all (the session
    record had no cwd) closes the rows; the run is still there, and the next
    pass that reads it files them open again, in the same rows."""
    cwd, scope, sdef, collector = _open_gates(home, tmp_path, ledger)
    before = {k: (r["id"], r["ts"]) for k, r in _by_key(ledger, "gate").items()}
    assert collector.collect(S, FakeDef(), ledger, now=20.0)["updated"] == 2   # no cwd
    assert ledger.unanswered_events(S) == []
    out = collector.collect(S, sdef, ledger, now=30.0)
    assert out["errors"] == {} and (out["new"], out["updated"]) == (0, 2)
    rows = _by_key(ledger, "gate")
    assert {e["key"] for e in ledger.unanswered_events(S)} == {"ask2-aaa", "runA:round/x@1"}
    assert {r["status"] for r in rows.values()} == {"open"}
    assert not any("gone" in r["data"] for r in rows.values())
    assert {k: (r["id"], r["ts"]) for k, r in rows.items()} == before


def test_open_gates_of_a_run_that_ended_are_closed(home, tmp_path, ledger):
    cwd, scope, sdef, collector = _open_gates(home, tmp_path, ledger)
    _write_run(cwd, scope, _state(run_id="runA", status="aborted",
                                  asks={"ask2-aaa": OPEN_ASK}), OPEN_CHOICE)
    assert collector.collect(S, sdef, ledger, now=20.0)["updated"] == 2
    assert ledger.unanswered_events(S) == []
    rows = _by_key(ledger, "gate")
    assert {r["status"] for r in rows.values()} == {"closed"}
    assert all(r["data"]["run_status"] == "aborted" for r in rows.values())


def test_a_slot_that_fails_to_load_closes_nothing(home, tmp_path, ledger):
    cwd, scope, sdef, collector = _open_gates(home, tmp_path, ledger)
    run_store.RunStore(str(cwd), scope).state_path.write_text("{", encoding="utf-8")
    out = collector.collect(S, sdef, ledger, now=20.0)
    assert out["updated"] == 0
    assert len(ledger.unanswered_events(S)) == 2


def test_a_child_gate_read_from_a_thread_is_not_closed_by_the_run_reader(home, tmp_path, ledger):
    ledger.upsert_event(S, {
        "kind": "gate", "key": "ask2-child001", "ts": 5.0, "author": "session",
        "title": "자식 런의 질문", "quote": "자식 런의 질문", "needs_answer": True,
        "status": "open", "data": {"run": "child-run", "child": "s1-1", "thread": "th-1"}}, now=5.0)
    collector = ctxsum_events.Collector(slots=lambda name, sdef: [])
    collector.collect(S, FakeDef(cwd=str(tmp_path)), ledger, now=20.0)
    assert [e["key"] for e in ledger.unanswered_events(S)] == ["ask2-child001"]


def test_a_gate_posted_into_a_thread_is_filed_once_as_the_gate(home, tmp_path, threads, ledger):
    cwd = tmp_path / "work"
    waiting = {**ASK, "status": "open"}
    waiting.pop("answer"), waiting.pop("closed")
    scope = _write_run(cwd, S, _state(asks={ASK["id"]: waiting}), [])
    tid = threads.open(S, S, "게이트", "런의 질문을 올린다")["thread"]["id"]
    gate = {"run": RUN_ID, "workflow": "improv-worker-v2", "cwd": str(cwd), "scope": scope,
            "child": None, "opened_at": ASK["opened_at"], "result": None, "kind": "ask",
            "ask": ASK["id"], "instance": ASK["instance"], "label": "peer-review",
            "prompt": ASK["prompt"], "title": None,
            "options": [{"name": "pass", "description": ""}, {"name": "changes", "description": ""}],
            "unavailable": [], "resolution": "human", "require_reason": False, "urgent": False}
    posted = threads.post(S, tid, "**peer-review** — 통과인가?", kind="ask", data={
        "type": "choice", "choices": ["pass", "changes"], "answer": None, "gate": gate})["message"]
    sdef = FakeDef(cwd=str(cwd))
    collector = ctxsum_events.Collector(threads=threads)
    collector.collect(S, sdef, ledger, now=10.0)

    assert _by_key(ledger, "thread_ask") == {}
    gates = _by_key(ledger, "gate")
    assert list(gates) == [ASK["id"]]
    row = gates[ASK["id"]]
    assert row["status"] == "open" and row["data"]["thread_message"] == posted["id"]
    assert row["data"]["thread"] == tid and row["data"]["asked"] == ["reviewer-s7341-a"]
    # time order: the ask opened (the run's clock) before the thread was written
    assert [e["kind"] for e in ledger.events(S)] == ["gate", "thread"]

    # the run is answered (the thread route applies it there first), then the entry
    st = run_store.RunStore(str(cwd), S)
    st.state_path.write_text(json.dumps(_state(asks={ASK["id"]: {
        **ASK, "answer": {"decision": "pass", "by": "user", "reason": None, "channel": "human"}}})),
        encoding="utf-8")
    threads.answer("user", tid, posted["seq"], decision="pass")
    out = collector.collect(S, sdef, ledger, now=20.0)
    assert (out["new"], out["updated"]) == (0, 1)
    row = ledger.event(S, "gate", ASK["id"])
    assert (row["status"], row["answer"], row["answered_by"]) == ("answered", "pass", "user")
    assert row["data"]["thread_message"] == posted["id"]   # kept across later run reads
    assert collector.collect(S, sdef, ledger, now=30.0)["updated"] == 0
    assert len(_by_key(ledger, "gate")) == 1


def test_one_unreadable_source_does_not_stop_the_others(qa, ledger):
    class Broken:
        def scan(self, *a, **kw):
            raise sqlite3.OperationalError("database is locked")
    q = qa.ask(S, title="질문")
    out = ctxsum_events.Collector(threads=Broken(), qa=qa, slots=lambda n, s: []).collect(
        S, FakeDef(), ledger, now=1.0)
    assert out["new"] == 1 and "locked" in out["errors"]["thread"]
    assert ledger.event(S, "qa", q["id"]) is not None


# --------------------------------------------------------------------------- #
# segments
# --------------------------------------------------------------------------- #
def _segment(ledger, start, end, *, close=True):
    sid = ledger.new_segment(S, "src", 0, start, 1.0)
    ledger.add_exchange(sid, S, "src", {"seq_start": sid * 10, "seq_end": sid * 10 + 1,
                                        "ts_start": start, "ts_end": end, "digest": "d"},
                        noise=False, now=2.0)
    if close:
        ledger.close_segment(sid, "manual", 3.0)
    return sid


def _at(ledger, key, stamp, **extra):
    ledger.upsert_event(S, {"kind": "thread", "key": key, "author": "user",
                            "ts": ctxsum_events.to_epoch(stamp), **extra}, now=5.0)


def test_an_event_joins_the_segment_its_time_falls_in_or_the_next_one(ledger):
    first = _segment(ledger, "2026-11-16T01:00:00Z", "2026-11-16T01:10:00Z")
    second = _segment(ledger, "2026-11-16T02:00:00Z", "2026-11-16T02:10:00Z", close=False)
    _at(ledger, "before", "2026-11-16T00:30:00Z")
    _at(ledger, "inside", "2026-11-16T01:05:00.250Z")
    _at(ledger, "between", "2026-11-16T01:30:00Z")   # the turn it caused is in the next one
    _at(ledger, "edge", "2026-11-16T02:10:00Z")
    _at(ledger, "later", "2026-11-16T03:00:00Z")
    assert ctxsum_events.attach(S, ledger, now=6.0) == 4
    where = {e["key"]: e["segment_id"] for e in ledger.events(S)}
    assert where == {"before": first, "inside": first, "between": second, "edge": second,
                     "later": None}
    assert [e["key"] for e in ledger.unattached_events(S)] == ["later"]

    # the open segment grows past it: the next pass attaches it
    ledger.add_exchange(second, S, "src", {
        "seq_start": 99, "seq_end": 100, "ts_start": "2026-11-16T03:00:01Z",
        "ts_end": "2026-11-16T03:05:00Z", "digest": "d"}, noise=False, now=7.0)
    assert ctxsum_events.attach(S, ledger, now=8.0) == 1
    assert ledger.event(S, "thread", "later")["segment_id"] == second

    # nothing follows the last segment of a session that ended
    _at(ledger, "after-the-end", "2026-11-16T09:00:00Z")
    assert ctxsum_events.attach(S, ledger, now=9.0) == 0
    assert ctxsum_events.attach(S, ledger, final=True, now=9.0) == 1
    assert ledger.event(S, "thread", "after-the-end")["segment_id"] == second


def test_a_segment_without_transcript_times_uses_the_ledgers_clock(ledger):
    sid = ledger.new_segment(S, "src", 0, "", 1000.0)
    ledger.add_exchange(sid, S, "src", {"seq_start": 0, "seq_end": 1, "digest": "d"},
                        noise=False, now=1500.0)
    assert ctxsum_events.segment_span(ledger.segment(sid)) == (1000.0, 1500.0)
    assert ctxsum_events.segment_for(1200.0, ledger.segments(S)) == sid
    assert ctxsum_events.segment_for(1600.0, ledger.segments(S)) is None


def test_prompt_lines_name_each_event_by_the_id_a_person_quotes():
    lines = ctxsum_events.prompt_lines([
        {"ref": "m-aaaa1111", "kind": "thread", "author": "user", "quote": "통합 트리로 가자"},
        {"ref": "qa-12ab", "kind": "qa", "author": "agent", "quote": "길이는?", "needs_answer": 1,
         "status": "answered", "answer": "short", "answered_by": "user"},
        {"ref": "ask2-551f81ff", "kind": "gate", "author": "agent", "quote": "통과인가",
         "needs_answer": 1, "status": "answered", "answer": "pass", "answered_by": "session",
         "answered_by_name": "s7341-a-1"},
        {"ref": "d-tree", "kind": "plan", "author": "agent", "quote": "묶음 기준",
         "needs_answer": 1, "status": "open", "answer": ""},
    ])
    assert lines == [
        "- m-aaaa1111 [thread, user] 통합 트리로 가자",
        "- qa-12ab [qa, agent] 길이는? → 답(user): short",
        "- ask2-551f81ff [gate, agent] 통과인가 → 답(s7341-a-1): pass",
        "- d-tree [plan, agent] 묶음 기준 → 미응답",
    ]
    many = [{"ref": f"m-{i}", "kind": "thread", "author": "user", "quote": "q"} for i in range(50)]
    assert len(ctxsum_events.prompt_lines(many)) == ctxsum_events.PROMPT_EVENTS
    assert ctxsum_events.prompt_lines(many)[-1].startswith("- m-49 ")


# --------------------------------------------------------------------------- #
# the summarizer: prompt, late answers, routes
# --------------------------------------------------------------------------- #
@pytest.fixture
def transcript(tmp_path, monkeypatch):
    src = tmp_path / "conv.jsonl"
    monkeypatch.setattr(tv, "locate_transcript", lambda sdef, **kw: src)
    monkeypatch.setattr(tv.paths, "session_dir", lambda name: tmp_path / "sessions" / name)

    def turn(ask, answer, start, end):
        with src.open("a", encoding="utf-8") as fh:
            for kind, text, stamp in (("user", ask, start), ("assistant", answer, end)):
                content = text if kind == "user" else [{"type": "text", "text": text}]
                fh.write(json.dumps({"type": kind, "timestamp": stamp,
                                     "message": {"role": kind, "content": content}},
                                    ensure_ascii=False) + "\n")
    return turn


@pytest.fixture
def calls(monkeypatch):
    """Jev and the ``llm:`` backend replaced; every call is counted."""
    monkeypatch.setenv("TYPESAFE_API_KEY", "sk-test")
    box = {"jev": 0, "llm": []}

    async def system_one(cfg, state, questions, **kw):
        box["jev"] += 1
        return {"model": "jev-test", "usage": {}, "answers": {"segment": {
            "choice": "continue", "confidence": 0.9, "probabilities": {}}}}

    async def call_llm(cfg, prompt, **kw):
        box["llm"].append({**kw, "content": prompt, "prompt": kw.get("system", "") + prompt})
        return briefing.LlmAnswer(SEGMENT_JSON if kw["purpose"] == "segment" else SESSION_JSON,
                                  "stop", 42)
    monkeypatch.setattr(jev, "system_one", system_one)
    monkeypatch.setattr(briefing, "llm_config", lambda *_a, **_kw: {
        "endpoint": "http://llm.invalid/v1", "model": "sum-model", "api_key": "k",
        "provider": "local", "max_tokens": 512})
    monkeypatch.setattr(briefing, "call_llm", call_llm)
    return box


def _stamp(offset):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + offset))


def test_the_segment_prompt_lists_its_events_and_a_late_answer_only_updates_the_row(
        transcript, ledger, threads, qa, plans, collector, calls):
    summarizer = ctxsum.Summarizer(ledger, collector=collector)
    cfg = {**store.DAEMON_DEFAULTS, "ctxsum_backfill": "tail"}
    tid = threads.open("user", S, "묶음 기준", "통합 트리로 가자")["thread"]["id"]
    said = threads.read(tid)["messages"][0]
    q = qa.ask(S, title="요약 길이는?")
    transcript("thread 글을 봤나", "봤다. 통합 트리로 간다.", _stamp(-5), _stamp(5))

    first = run(summarizer.process(S, FakeDef(), turn_ended=True, cfg=cfg))
    assert first["events"] == {"new": 2, "updated": 0, "attached": 2, "errors": {}}
    assert calls["jev"] == 1 and calls["llm"] == []   # collecting adds no call of either
    segment = ledger.open_segment(S)
    assert {e["segment_id"] for e in ledger.events(S)} == {segment["id"]}

    closed = run(summarizer.process(S, FakeDef(), turn_ended=True, cfg=cfg, close=True))
    assert closed["summaries"] == {"segments": 1, "revisions": 1}
    assert calls["jev"] == 1 and [c["purpose"] for c in calls["llm"]] == ["segment", "session"]
    prompt = calls["llm"][0]["prompt"]
    assert "## 사건" in prompt and "id(m-…, qa-…, ask2-… 등)를 원문 그대로" in prompt
    assert f"- {said['id']} [thread, user] 통합 트리로 가자" in prompt
    assert f"- {q['id']} [qa, agent] 요약 길이는? → 미응답" in prompt
    assert "## 사건" not in calls["llm"][1]["prompt"]

    # the answer arrives after the segment closed: the row changes, nothing is re-summarized
    qa.answer("user", q["id"], q["revision"], text="short")
    late = run(summarizer.process(S, FakeDef(), turn_ended=True, cfg=cfg))
    assert late["events"]["updated"] == 1 and "summaries" not in late
    assert len(calls["llm"]) == 2 and calls["jev"] == 1
    row = ledger.event(S, "qa", q["id"])
    assert (row["status"], row["answer"], row["segment_id"]) == ("answered", "short", segment["id"])
    assert len(ledger.events(S)) == 2

    view = summarizer.session_view(S)
    assert [e["key"] for e in view["events"]] == [said["id"], q["id"]]
    assert view["unanswered"] == [] and view["segments"][0]["events"] == 2
    assert [e["key"] for e in summarizer.segment_view(S, segment["id"])["events"]] == [
        said["id"], q["id"]]


def test_a_segment_with_no_event_has_no_event_section_and_the_same_instructions(
        transcript, ledger, calls):
    # claunch-5cijd.8: the instructions carry the event rule whether or not
    # the segment has events, so every segment call opens with the same bytes
    # (the provider's prompt cache); only the content leaves the section out.
    summarizer = ctxsum.Summarizer(ledger)   # no collector at all
    transcript("질문", "답", _stamp(-5), _stamp(5))
    out = run(summarizer.process(S, FakeDef(), turn_ended=True,
                                 cfg={**store.DAEMON_DEFAULTS, "ctxsum_backfill": "tail"}, close=True))
    assert out["events"]["new"] == 0 and out["summaries"]["segments"] == 1
    assert "사건" not in calls["llm"][0]["content"]
    assert calls["llm"][0]["system"] == ctxsum.segment_parts(
        ["d"], "", "default", ["qa-1 [qa, user] x"])[0]
    assert ctxsum.segment_prompt(["d"], "", "default") == ctxsum.segment_prompt(
        ["d"], "", "default", [])


def test_a_session_that_ended_leaves_its_last_events_to_the_last_segment(
        transcript, ledger, threads, collector, calls):
    summarizer = ctxsum.Summarizer(ledger, collector=collector)
    cfg = {**store.DAEMON_DEFAULTS, "ctxsum_backfill": "tail"}
    transcript("일", "했다", _stamp(-600), _stamp(-590))
    run(summarizer.process(S, FakeDef(), turn_ended=True, cfg=cfg))
    threads.open("user", S, "늦은 글", "세션이 끝난 뒤에 읽힐 글")
    out = run(summarizer.sweep(S, live=False, cfg=cfg, sdef=FakeDef()))
    assert out["closed"][0]["by"] == "session_end"
    assert out["events"] == {"new": 1, "updated": 0, "attached": 1, "errors": {}}
    assert ledger.unattached_events(S) == []
    assert "세션이 끝난 뒤에 읽힐 글" in calls["llm"][0]["prompt"]


class _Session:
    def __init__(self, name):
        self.sdef = FakeDef(name)

    def status(self):
        return "idle"

    def idle_since(self):
        return 60.0


class _Manager:
    def __init__(self, *sessions):
        self._s = {s.sdef.name: s for s in sessions}

    def list(self):
        return list(self._s.values())

    def get(self, name):
        return self._s[name]


def test_the_routes_serve_events_and_unanswered_questions(
        home, transcript, threads, qa, plans, calls, monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    tid = threads.open("user", S, "주제", "사용자의 글")["thread"]["id"]
    ask = threads.post(S, tid, "어느 쪽인가?", kind="ask",
                       data={"type": "choice", "choices": ["A", "B"], "answer": None})["message"]
    q = qa.ask(S, title="QA 질문")
    transcript("입력", "답", _stamp(-5), _stamp(5))

    async def scenario():
        app = web.Application()
        app["manager"] = _Manager(_Session(S))
        ctxsum.install(app)
        # installed after ctxsum, as the daemon may: the collector reads them per pass
        app["threads"], app["qa"], app["plans"] = threads, qa, plans
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            base = f"/api/ctxsum/sessions/{S}"
            assert (await (await client.get(base + "/events")).json())["events"] == []
            body = await (await client.post(base + "/refresh", json={})).json()
            assert body["result"]["events"]["new"] == 3
            assert {e["kind"] for e in body["events"]} == {"thread", "thread_ask", "qa"}
            assert {e["key"] for e in body["unanswered"]} == {ask["id"], q["id"]}

            body = await (await client.get(base + "/events")).json()
            assert len(body["events"]) == 3 and body["unanswered"] == 2
            body = await (await client.get(base + "/events?kind=qa")).json()
            assert [e["key"] for e in body["events"]] == [q["id"]]
            body = await (await client.get(base + "/events?unanswered=1&limit=1")).json()
            assert len(body["events"]) == 1 and body["events"][0]["status"] == "open"
            assert (await client.get(base + "/events?kind=mesh")).status == 400
            assert (await client.get(base + "/events?limit=x")).status == 400

            threads.answer("user", tid, ask["seq"], decision="A")
            await client.post(base + "/refresh", json={})
            body = await (await client.get(base + "/events?unanswered=1")).json()
            assert [e["key"] for e in body["events"]] == [q["id"]] and body["unanswered"] == 1
            segment = (await (await client.get(base)).json())["segments"][0]
            body = await (await client.get(f"{base}/segments/{segment['id']}")).json()
            assert len(body["events"]) == 3 and segment["events"] == 3
        finally:
            await client.close()
            app["ctxsum"].ledger.close()
    run(scenario())
