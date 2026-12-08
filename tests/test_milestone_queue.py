"""The milestone queue (claunch-ptgkg, daemon/milestone_queue.py).

A milestone spec uploaded on the Fleet page waits in the queue as text; its
turn imports it and files the Fleet proposal its import always files; the
next turn comes when the running milestone is done (``milestone.state``
answers ``done``) or a person moves on. The store is tested with plain
callables for the three questions a turn asks; the routes with the fake
board and backend of test_fleet_import_proposal.
"""
from __future__ import annotations

import asyncio
import copy

import yaml
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import fleet_api, fleet_proposals, milestone_queue
from test_fleet_declaration import _ok_http, _ok_planner, _workspace
from test_fleet_import_proposal import NAME, _board
from test_workspec_import import FakeBackend
from test_workspec_milestone import milestone_spec


def _text(name=NAME, workspace="ws"):
    doc = copy.deepcopy(milestone_spec())
    doc["name"], doc["workspace"] = name, workspace
    return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False)


def _queued(q, *names):
    for n in names:
        doc, errs = milestone_queue.parse(_text(n))
        assert not errs, errs
        q.enqueue(text=_text(n), doc=doc, by="web")
    return [r["name"] for r in q.list()]


# ------------------------------------------------------------------ store


def test_enqueue_keeps_the_text_and_survives_a_restart(home, tmp_path):
    where = tmp_path / "q.json"
    q = milestone_queue.MilestoneQueue(path=where)
    assert _queued(q, "a-m1", "b-m1") == ["a-m1", "b-m1"]
    row = q.list()[0]
    assert (row["status"], row["workspace"]) == ("queued", "ws")
    assert "yaml" not in row and row["size"] == len(_text("a-m1"))
    again = milestone_queue.MilestoneQueue(path=where)
    assert [r["name"] for r in again.list()] == ["a-m1", "b-m1"]
    assert again.get(row["id"])["yaml"] == _text("a-m1")


def test_the_same_spec_name_is_refused_while_it_waits_or_runs(home):
    q = milestone_queue.MilestoneQueue()
    _queued(q, "a-m1")
    doc, _ = milestone_queue.parse(_text("a-m1"))
    try:
        q.enqueue(text=_text("a-m1"), doc=doc, by="web")
    except milestone_queue.QueueRefused as exc:
        assert exc.status == 409 and exc.extra["duplicate"] == q.list()[0]["id"]
    else:
        raise AssertionError("a second row for a-m1 was taken")
    assert len(q.list()) == 1
    # Once the first one is finished the name can come back.
    q.tick(start=lambda r: {"ok": True}, finished=lambda r: (True, ""))
    q.tick(start=lambda r: {"ok": True}, finished=lambda r: (True, ""))
    assert q.list()[0]["status"] == "done"
    q.enqueue(text=_text("a-m1"), doc=doc, by="web")
    assert [r["status"] for r in q.list()] == ["done", "queued"]


def test_only_a_milestone_spec_with_a_workspace_is_queued():
    plain = yaml.safe_dump({"spec": 1, "name": "x", "workspace": "ws",
                            "issues": [{"key": "a", "title": "a"}]})
    assert milestone_queue.parse(plain)[0] is None
    assert "milestone spec" in milestone_queue.parse(plain)[1][0]
    assert "names no workspace" in milestone_queue.parse(_text(workspace=""))[1][0]
    assert milestone_queue.parse(_text(workspace=""), "ws")[0]["workspace"] == "ws"
    assert "contradict" in milestone_queue.parse(_text(), "other")[1][0]
    assert milestone_queue.parse("spec: [", "ws")[0] is None


def test_a_spec_that_would_start_sessions_is_not_queued():
    # The turn starts without a person, so nothing it imports may spawn.
    assert milestone_queue.parse(_text())[0] is not None
    with_agent = copy.deepcopy(milestone_spec())
    with_agent["workspace"] = "ws"
    with_agent["agents"] = [{"id": "w1", "role": "worker", "task": "x", "parent": "none"}]
    doc, errs = milestone_queue.parse(yaml.safe_dump(with_agent, sort_keys=False))
    assert doc is None and "must not declare agents (w1)" in errs[0]
    for mode in ("own", "shared", "ask"):
        led = copy.deepcopy(milestone_spec())
        led["workspace"] = "ws"
        led["leader"] = {"mode": mode}
        doc, errs = milestone_queue.parse(yaml.safe_dump(led, sort_keys=False))
        assert doc is None and "leader.mode: none" in "".join(errs), (mode, errs)
    # No leader block at all: workspec defaults the mode to ``ask``.
    bare = copy.deepcopy(milestone_spec())
    bare["workspace"] = "ws"
    bare.pop("leader")
    doc, errs = milestone_queue.parse(yaml.safe_dump(bare, sort_keys=False))
    assert doc is None and "leader.mode: none" in "".join(errs), errs


def test_move_reorders_only_the_queued_rows(home):
    q = milestone_queue.MilestoneQueue()
    _queued(q, "a-m1", "b-m1", "c-m1")
    ids = {r["name"]: r["id"] for r in q.list()}
    q.move(ids["c-m1"], "up")
    assert [r["name"] for r in q.list()] == ["a-m1", "c-m1", "b-m1"]
    q.move(ids["a-m1"], 2)
    assert [r["name"] for r in q.list()] == ["c-m1", "b-m1", "a-m1"]
    q.move(ids["c-m1"], "up")   # already first: nothing moves
    assert [r["name"] for r in q.list()] == ["c-m1", "b-m1", "a-m1"]
    # A started row keeps its place and cannot be moved.
    q.tick(start=lambda r: {"ok": True}, finished=lambda r: (False, ""))
    assert q.list()[0]["status"] == "running"
    try:
        q.move(ids["c-m1"], "down")
    except milestone_queue.QueueRefused as exc:
        assert exc.status == 409
    else:
        raise AssertionError("a running row moved")
    q.move(ids["a-m1"], 0)
    assert [r["name"] for r in q.list()] == ["c-m1", "a-m1", "b-m1"]


def test_remove_takes_a_waiting_row_and_refuses_a_running_one(home):
    q = milestone_queue.MilestoneQueue()
    _queued(q, "a-m1", "b-m1")
    q.tick(start=lambda r: {"ok": True}, finished=lambda r: (False, ""))
    run, wait = q.list()
    try:
        q.remove(run["id"])
    except milestone_queue.QueueRefused as exc:
        assert exc.status == 409
    else:
        raise AssertionError("a running row was removed")
    q.remove(wait["id"])
    assert [r["name"] for r in q.list()] == ["a-m1"]


def test_the_next_turn_waits_for_the_running_milestone(home):
    q = milestone_queue.MilestoneQueue()
    _queued(q, "a-m1", "b-m1")
    started = []
    start = lambda r: started.append(r["name"]) or {"ok": True, "epic": "E", "proposal": "fp-1"}
    out = q.tick(start=start, finished=lambda r: (False, "a-m1 진행 중"))
    assert out["moved"] == "started" and started == ["a-m1"]
    assert q.list()[0]["proposal"] == "fp-1"
    out = q.tick(start=start, finished=lambda r: (False, "a-m1 진행 중"))
    assert out == {"moved": "", "wait": "a-m1 진행 중"} and started == ["a-m1"]
    out = q.tick(start=start, finished=lambda r: (True, ""))
    assert started == ["a-m1", "b-m1"]
    assert [r["status"] for r in q.list()] == ["done", "running"]


def test_a_milestone_running_outside_the_queue_holds_the_head(home):
    q = milestone_queue.MilestoneQueue()
    _queued(q, "a-m1")
    out = q.tick(start=lambda r: {"ok": True}, finished=lambda r: (False, ""),
                 outside=lambda: "x 실행 중")
    assert out["wait"] == "x 실행 중" and q.list()[0]["status"] == "queued"


def test_a_refused_import_or_declined_proposal_fails_the_row(home):
    q = milestone_queue.MilestoneQueue()
    _queued(q, "a-m1", "b-m1")
    q.tick(start=lambda r: {"ok": False, "error": "rerun refused"}, finished=lambda r: (False, ""))
    assert [(r["status"], r["error"]) for r in q.list()] == [("failed", "rerun refused"), ("queued", "")]
    q.tick(start=lambda r: {"ok": True}, finished=lambda r: (False, ""))
    q.tick(start=lambda r: {"ok": True}, finished=lambda r: (True, "제안 거절"))
    assert [r["status"] for r in q.list()] == ["failed", "failed"]
    assert q.list()[1]["error"] == "제안 거절"


def test_advance_ends_the_running_row_by_hand(home):
    q = milestone_queue.MilestoneQueue()
    _queued(q, "a-m1", "b-m1")
    q.tick(start=lambda r: {"ok": True}, finished=lambda r: (False, ""))
    assert q.advance(by="web")["name"] == "a-m1"
    q.tick(start=lambda r: {"ok": True}, finished=lambda r: (False, ""))
    assert [r["status"] for r in q.list()] == ["done", "running"]
    assert "넘겼다" in q.list()[0]["note"]


def test_a_daemon_stopped_mid_import_puts_the_row_back(home, tmp_path):
    where = tmp_path / "q.json"
    q = milestone_queue.MilestoneQueue(path=where)
    _queued(q, "a-m1")

    def stop(row):
        again = milestone_queue.MilestoneQueue(path=where)
        assert again.list()[0]["status"] == "queued"
        return {"ok": True}
    q.tick(start=stop, finished=lambda r: (False, ""))


# ----------------------------------------------------------------- routes


def _app(board, store):
    app = web.Application()
    fleet_api.install(app, backend=lambda *a, **k: FakeBackend(), proposals=store,
                      board=lambda _d: board, http_probe=_ok_http, planner_probe=_ok_planner, queue_timer=False)
    return app


def _go(app, scenario):
    async def go():
        async with TestClient(TestServer(app)) as client:
            await scenario(client, app)
    asyncio.run(go())


def test_enqueue_route_imports_the_head_and_files_its_proposal(home, tmp_path):
    _workspace(tmp_path)
    store = fleet_proposals.FleetProposals()
    board = _board(tmp_path)

    async def scenario(client, app):
        r = await client.post("/api/fleet/milestone-queue",
                              json={"yaml": _text(), "filename": "m1.yaml", "profile": "sr"})
        body = await r.json()
        assert r.status == 200, body
        row = body["row"]
        assert (row["name"], row["status"], row["filename"]) == (NAME, "running", "m1.yaml")
        assert row["epic"] == "E" and row["proposal"]
        prop = store.get(row["proposal"])
        assert prop["launch"]["inputs"] == {"epic": NAME}
        # The same spec again: refused, nothing added.
        r = await client.post("/api/fleet/milestone-queue", json={"yaml": _text()})
        assert r.status == 409 and "이미 대기열" in (await r.json())["error"]
        await app["milestone_queue_tick"]()
        got = await (await client.get("/api/fleet/milestone-queue")).json()
        assert [x["name"] for x in got["rows"]] == [NAME]
        assert got["wait"] == f"{NAME} 진행 중 — 범위 0/2 닫힘, next assign"
        # Every scope and the check closed with no approval: not finished
        # (closing the check approves nothing, claunch-f92qg).
        board.add("check", type="chore", parent="E", labels=["human"],
                  ref=f"spec:{NAME}:check")
        board.rows["check"]["labels"] = [f"spec:{NAME}", "human"]
        for row_ in board.rows.values():
            if row_["id"] != "E":
                row_["status"] = "closed"
        await app["milestone_queue_tick"]()
        got = await (await client.get("/api/fleet/milestone-queue")).json()
        assert got["rows"][0]["status"] == "running"
        assert "승인 기록 없음" in got["wait"]
        # Landed (MILESTONE ON MASTER on the epic): the next tick finishes the row.
        board.comment("E", "MILESTONE ON MASTER\n- master: " + "c" * 40)
        await app["milestone_queue_tick"]()
        got = await (await client.get("/api/fleet/milestone-queue")).json()
        assert got["rows"][0]["status"] == "done"

    _go(_app(board, store), scenario)


def test_a_declined_proposal_fails_the_running_row(home, tmp_path):
    _workspace(tmp_path)
    store = fleet_proposals.FleetProposals()

    async def scenario(client, app):
        body = await (await client.post("/api/fleet/milestone-queue", json={"yaml": _text()})).json()
        store.decline(body["row"]["proposal"], decided_by="web")
        await app["milestone_queue_tick"]()
        got = await (await client.get("/api/fleet/milestone-queue")).json()
        assert got["rows"][0]["status"] == "failed"
        assert "declined" in got["rows"][0]["error"]

    _go(_app(_board(tmp_path), store), scenario)


def test_queue_routes_refuse_an_agent_and_a_bad_spec(home, tmp_path):
    _workspace(tmp_path)

    async def scenario(client, app):
        agent = {"X-Claunch-Actor": "agent:s1"}
        r = await client.post("/api/fleet/milestone-queue", json={"yaml": _text()}, headers=agent)
        assert r.status == 403
        r = await client.post("/api/fleet/milestone-queue", json={"yaml": "spec: 1\nname: x\n"})
        assert r.status == 400
        got = await (await client.get("/api/fleet/milestone-queue")).json()
        assert got["rows"] == []

    _go(_app(_board(tmp_path), fleet_proposals.FleetProposals()), scenario)


def test_the_enqueue_route_refuses_a_spec_that_would_spawn(home, tmp_path):
    # Reviewer @ 52e970ccd: an ``agents`` spec, or one with no ``leader``
    # block (workspec defaults it to ``ask``), must be refused at upload --
    # 400, no row, and the backend never spawns or joins anything.
    _workspace(tmp_path)
    backend = FakeBackend()
    app = web.Application()
    fleet_api.install(app, backend=lambda *a, **k: backend,
                      proposals=fleet_proposals.FleetProposals(),
                      board=lambda _d: _board(tmp_path), http_probe=_ok_http, planner_probe=_ok_planner,
                      queue_timer=False)
    with_agent = yaml.safe_load(_text())
    with_agent["agents"] = [{"id": "w1", "role": "worker", "task": "x", "parent": "none"}]
    no_leader = yaml.safe_load(_text())
    no_leader.pop("leader", None)

    async def scenario(client, app):
        for doc, says in ((with_agent, "must not declare agents"),
                          (no_leader, "leader.mode: none")):
            r = await client.post("/api/fleet/milestone-queue",
                                  json={"yaml": yaml.safe_dump(doc, sort_keys=False)})
            body = await r.json()
            assert r.status == 400 and says in str(body), body
        await app["milestone_queue_tick"]()
        got = await (await client.get("/api/fleet/milestone-queue")).json()
        assert got["rows"] == []
        assert not [c for c in backend.calls if c[0] in ("spawn", "join")], backend.calls

    _go(app, scenario)


def test_move_remove_and_next_routes(home, tmp_path):
    _workspace(tmp_path)
    board = _board(tmp_path)
    store = fleet_proposals.FleetProposals()

    async def scenario(client, app):
        for n in ("shelter-m1", "b-m1", "c-m1"):
            r = await client.post("/api/fleet/milestone-queue", json={"yaml": _text(n)})
            assert r.status == 200, await r.json()
        rows = (await (await client.get("/api/fleet/milestone-queue")).json())["rows"]
        assert [x["status"] for x in rows] == ["running", "queued", "queued"]
        ids = {x["name"]: x["id"] for x in rows}
        r = await client.post(f"/api/fleet/milestone-queue/{ids['c-m1']}/move", json={"to": "up"})
        assert [x["name"] for x in (await r.json())["rows"]] == ["shelter-m1", "c-m1", "b-m1"]
        r = await client.post(f"/api/fleet/milestone-queue/{ids['shelter-m1']}/move", json={"to": "down"})
        assert r.status == 409
        r = await client.delete(f"/api/fleet/milestone-queue/{ids['shelter-m1']}")
        assert r.status == 409
        r = await client.delete(f"/api/fleet/milestone-queue/{ids['b-m1']}")
        assert [x["name"] for x in (await r.json())["rows"]] == ["shelter-m1", "c-m1"]
        # 「다음 시작」: c-m1 gets the turn; its epic is not on the fake board,
        # so its proposal is refused and the row fails with the reason.
        r = await client.post("/api/fleet/milestone-queue/next", json={})
        body = await r.json()
        assert body["ended"]["name"] == "shelter-m1"
        assert [x["status"] for x in body["rows"]] == ["done", "failed"]
        assert body["rows"][1]["error"]

    _go(_app(board, store), scenario)
