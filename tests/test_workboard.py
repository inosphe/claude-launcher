"""The work board (daemon/workboard.py, claunch-29dda).

The board replaces the decision timeline and the context page. What it must
get right, and what these tests pin:

* the unit is the spawn tree: a root (no parent, or a parent that is not on
  the board) and every session under it;
* one queue (``needs``) holds the decisions that hold up a RUNNING session,
  urgent first, then oldest first;
* the decisions of a session that is not running (held, paused, failed) go
  to ``parked``, and a gate the parent holds is counted on the node only --
  neither is on the queue;
* trees without a running session are ``resting``, not ``trees``;
* every source is read from the daemon's own records, and the route answers.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import workboard
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager
from claude_launcher.daemon.session import DeadSession

BEARER = {"Authorization": "Bearer sekrit"}
NOW = 2_000_000_000.0


def S(name, parent=None, category="running", status="idle", **kw):
    return {"name": name, "parent": parent, "category": category, "status": status, **kw}


def D(key, session, kind="gate", opened=NOW - 60, **kw):
    return {"key": key, "kind": kind, "session": session, "title": key,
            "opened_at": opened, "urgent": False, "for_parent": False, **kw}


def test_the_tree_is_the_spawn_tree_and_a_missing_parent_makes_a_root():
    board = workboard.build([
        S("r1", project="claunch", issue="c-1", task_line="do it"),
        S("r1-a", "r1", status="busy"),
        S("r1-a-1", "r1-a"),
        S("r1-b", "r1", category="hold"),
        S("orphan", "gone-parent"),
    ], [], now=NOW)
    roots = {t["root"]: t for t in board["trees"]}
    assert set(roots) == {"r1", "orphan"}
    tree = roots["r1"]
    assert [(n["name"], n["depth"]) for n in tree["nodes"]] == [
        ("r1", 0), ("r1-a", 1), ("r1-a-1", 2), ("r1-b", 1)]
    assert (tree["live"], tree["busy"], tree["ended"]) == (3, 1, 1)
    assert tree["issue"] == "c-1" and tree["project"] == "claunch"
    orphan = roots["orphan"]["nodes"][0]
    assert orphan["parent"] is None and orphan["parent_gone"] is True


def test_finished_records_are_not_read():
    board = workboard.build([S("r"), S("k", category="killed"), S("a", category="archived")],
                            [], now=NOW)
    assert [t["root"] for t in board["trees"]] == ["r"]
    assert board["resting"] == []


def test_the_queue_holds_running_sessions_decisions_urgent_then_oldest():
    board = workboard.build(
        [S("r1"), S("r1-a", "r1"), S("r2"), S("held", category="hold")],
        [D("late", "r1", opened=NOW - 10),
         D("early", "r1-a", opened=NOW - 500),
         D("urgent", "r2", opened=NOW - 1, urgent=True),
         D("no-time", "r2", opened=None),
         D("parked", "held", opened=NOW - 9999),
         D("parents", "r1-a", for_parent=True),
         D("unknown", "nobody")],
        now=NOW)
    assert [d["key"] for d in board["needs"]] == ["urgent", "early", "late", "no-time"]
    assert [d["key"] for d in board["parked"]] == ["parked"]
    assert board["counts"]["dropped_decisions"] == 1
    early = board["needs"][1]
    assert early["root"] == "r1" and early["kind_label"] == "런 게이트"
    nodes = {n["name"]: n for t in board["trees"] for n in t["nodes"]}
    assert nodes["r1-a"]["needs"] == 1 and nodes["r1-a"]["parent_waits"] == 1
    # the held session is alone in its tree: resting, with its parked decision
    assert [t["root"] for t in board["resting"]] == ["held"]
    assert board["resting"][0]["parked"] == 1


def test_trees_waiting_on_the_person_come_first_then_working_then_recent():
    board = workboard.build(
        [S("quiet", last_activity_at=NOW - 10),
         S("busy", status="busy", last_activity_at=NOW - 100),
         S("waits-new"), S("waits-old")],
        [D("a", "waits-new", opened=NOW - 5), D("b", "waits-old", opened=NOW - 50)],
        now=NOW)
    assert [t["root"] for t in board["trees"]] == ["waits-old", "waits-new", "busy", "quiet"]


def test_the_project_filter_keeps_whole_trees_and_their_decisions():
    board = workboard.build(
        [S("a", project="claunch"), S("a-1", "a", project="gds6"), S("b", project="gds6"),
         S("c")],
        [D("da", "a-1"), D("db", "b")], now=NOW, project="claunch")
    assert [t["root"] for t in board["trees"]] == ["a"]
    assert [n["name"] for n in board["trees"][0]["nodes"]] == ["a", "a-1"]
    assert [d["key"] for d in board["needs"]] == ["da"]
    assert board["projects"] == ["claunch", "default", "gds6"]


def test_a_parent_cycle_does_not_hang_the_board():
    board = workboard.build([S("x", "y"), S("y", "x")], [], now=NOW)
    # neither is a root, so neither tree is drawn -- but the call returns
    assert board["trees"] == []


def test_gate_rows_become_decisions_with_the_card_facts():
    (d,) = workboard.gate_decisions([{
        "key": "s1:r:ask:a1", "seq": 3, "session": "s1", "label": "coding-approval",
        "workflow": "improv-worker-v2", "opened_at": 100.0, "closed_at": None,
        "card": {"prompt": "x" * 400, "urgent": True, "held_by_parent": True,
                 "closes_at": 400.0, "options": [{"name": "yes"}, {"name": "no"}],
                 "recommended": "yes"}}])
    assert d["key"] == "gate:s1:r:ask:a1" and d["title"] == "coding-approval"
    assert d["urgent"] and d["for_parent"] and d["closes_at"] == 400.0
    assert d["options"] == ["yes", "no"] and len(d["detail"]) == workboard.DETAIL_CHARS
    assert workboard.gate_decisions([{"key": "k", "closed_at": 5.0, "card": {}}]) == []


def test_requests_only_pending_ones_count():
    out = workboard.request_decisions(
        spawn=[{"id": "s1", "status": "pending", "session": "p", "spec": {"role": "worker"},
                "reason": "child", "requested_at": "2026-12-07T04:24:11+00:00"},
               {"id": "s2", "status": "approved", "session": "p"}],
        kill=[{"id": "k1", "status": "pending", "session": "p", "target": "p-a"},
              {"id": "k2", "status": "reaped", "session": "p"}],
        adopt=[{"id": "a1", "status": "moving", "session": "p", "target": "q"},
               {"id": "a2", "status": "moot", "session": "p"}],
        restart={"id": "r1", "status": "pending", "session": "p", "reason": "x"})
    assert [d["key"] for d in out] == ["spawn:s1", "kill:k1", "adopt:a1", "restart:r1"]
    assert out[0]["title"] == "자식 세션 생성 (worker)"
    assert out[0]["opened_at"] == workboard.to_epoch("2026-12-07T04:24:11+00:00")
    assert out[3]["urgent"] is True
    assert workboard.request_decisions(restart={"status": "rejected"}) == []


def test_qa_and_thread_asks():
    qa = workboard.qa_decisions({"s1": {"waiting": [
        {"id": "qa-1", "title": "which?", "status": "stale",
         "updated_at": "2026-12-07T00:00:00+00:00"}]}, "s2": {"waiting": []}})
    assert [(d["key"], d["session"]) for d in qa] == [("qa:qa-1", "s1")]
    assert "낡음" in qa[0]["detail"]
    asks = workboard.ask_decisions([{"session": "s1", "thread": "th-1", "id": "m-1",
                                     "title": "t", "text": "go?", "choices": ["a", 3],
                                     "at": "2026-12-07T00:00:00+00:00"}])
    assert asks[0]["key"] == "ask:th-1:m-1" and asks[0]["options"] == ["a"]


def test_to_epoch_reads_numbers_and_iso():
    assert workboard.to_epoch(5) == 5.0
    assert workboard.to_epoch("1970-01-01T00:00:10Z") == 10.0
    assert workboard.to_epoch("1970-01-01T00:00:10") == 10.0
    assert workboard.to_epoch("nonsense") is None
    assert workboard.to_epoch(None) is None


def test_the_thread_store_lists_plain_asks_only(tmp_path):
    from claude_launcher.threads import store as threads_store

    st = threads_store.ThreadStore(tmp_path / "threads.sqlite3")
    tid = st.open("s1", "s1", "topic", "context")["thread"]["id"]
    st.post("s1", tid, "pick one", kind="ask",
            data={"type": "choice", "choices": ["a", "b"], "answer": None})
    st.post("s1", tid, "gate", kind="ask",
            data={"type": "approve", "choices": [], "answer": None,
                  "gate": {"kind": "ask", "cwd": "/x", "scope": "s1", "ask": "ask2-x"}})
    other = st.open("s2", "s2", "other", "")["thread"]["id"]
    st.post("s2", other, "not asked for", kind="ask",
            data={"type": "text", "choices": [], "answer": None})
    rows = st.open_plain_asks(["s1"])
    assert [(r["session"], r["text"], r["choices"]) for r in rows] == [("s1", "pick one", ["a", "b"])]
    assert st.open_plain_asks([]) == []


def _stub_session(name, *, parent=None, status="idle", exited=False, held_at=None, **kw):
    return SimpleNamespace(
        sdef=SessionDef(name=name, harness="claude", cwd="/w", parent=parent,
                        task=kw.pop("task", None), issue=kw.pop("issue", None)),
        exited=exited, archived_at=None, held_at=held_at, delayed_at=None,
        failed_at=None, paused_at=None, created_at=None,
        status=lambda: status, last_activity_at=lambda: None)


def test_collect_reads_every_source_and_one_failing_does_not_stop_the_rest():
    sessions = [_stub_session("r", task="first\nsecond", issue="c-1"),
                _stub_session("r-a", parent="r", status="busy")]

    class Gates:
        def rows(self, state, limit):
            assert state == "open"
            return [{"key": "g1", "session": "r-a", "label": "gate", "opened_at": 10.0,
                     "card": {}}]

    class Broken:
        def rail(self):
            raise RuntimeError("qa down")

    class Spawns:
        def list(self):
            return [{"id": "x", "status": "pending", "session": "r", "spec": {}}]

    class Threads:
        def open_plain_asks(self, owners):
            assert sorted(owners) == ["r", "r-a"]
            return []

    app = {"manager": SimpleNamespace(list=lambda: sessions), "gates": Gates(),
           "qa": Broken(), "spawn_gate": Spawns(), "threads": Threads()}
    board = workboard.collect(app)
    assert board["sources"]["gates"] == "ok"
    assert board["sources"]["qa"].startswith("error:")
    assert sorted(d["key"] for d in board["needs"]) == ["gate:g1", "spawn:x"]
    (tree,) = board["trees"]
    assert tree["task_line"] == "first" and tree["issue"] == "c-1"


def test_the_route_answers_from_the_daemons_records(home):
    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        stamp = "2026-12-01T00:00:00+00:00"
        for name, parent in (("root", None), ("root-a", "root")):
            mgr._sessions[name] = DeadSession(
                SessionDef(name=name, harness="claude", cwd="/w", parent=parent),
                exit_code=0, exited_at=stamp, held_at=stamp)
        mgr._sessions["done"] = DeadSession(
            SessionDef(name="done", harness="claude", cwd="/w"), exit_code=0, exited_at=stamp)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr))
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.get("/api/workboard", headers=BEARER)
            assert resp.status == 200
            body = await resp.json()
            assert body["trees"] == []
            assert [t["root"] for t in body["resting"]] == ["root"]
            assert [n["name"] for n in body["resting"][0]["nodes"]] == ["root", "root-a"]
            assert set(body["sources"]) == {"gates", "requests", "qa", "asks"}
            assert all(v == "ok" for v in body["sources"].values()), body["sources"]
            resp = await client.get("/api/workboard?project=nothing", headers=BEARER)
            assert (await resp.json())["resting"] == []
            # the routes of the two pages it replaced are gone
            for gone in ("/api/timeline/view", "/api/ctxsum/sessions", "/api/attention/events"):
                assert (await client.get(gone, headers=BEARER)).status == 404, gone
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())
