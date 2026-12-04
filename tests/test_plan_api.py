"""HTTP routes for session plans (daemon/plan_api.py, claunch-7jzp8): the
caller told by ``by``, the daemon-written context, the 409 that carries the
current plan, and the [claunch plan] block typed into the owning session
when the user decides."""

import asyncio
import json
from types import SimpleNamespace

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.cflow2 import store as cstore
from claude_launcher.daemon import plan_api
from claude_launcher.plan import store as P

from test_qa_api import FakeManager, FakeSession

OPTS = [{"label": "A", "effect": "fast", "risk": "untested", "recommended": True},
        {"label": "B", "effect": "safe", "risk": "slow"}]
PLAN = {"session": "s1", "by": "s1", "revision": 0, "title": "Ship X",
        "steps": [{"id": "d1", "kind": "decision", "title": "storage", "options": OPTS}],
        "closure": [{"id": "v1", "kind": "verify", "title": "open the pane"},
                    {"id": "f1", "kind": "followup", "title": "joint tree"}]}


def run(tmp_path, scenario, cwd="/w/claunch", clock=None):
    s1 = FakeSession("s1")
    s1.sdef = SimpleNamespace(name="s1", project="claunch", cwd=cwd, parent="s29")
    mgr = FakeManager([s1, FakeSession("s2")])
    app = web.Application()
    app["manager"] = mgr
    if clock is not None:
        app["cflow2_clock"] = clock
    plan_api.install(app, P.PlanStore(tmp_path / "plan.sqlite3"))

    async def go():
        async with TestClient(TestServer(app)) as client:
            async def req(method, path, body=None, status=200, headers=None):
                resp = await client.request(method, path, json=body, headers=headers)
                data = await resp.json()
                assert resp.status == status, data
                return data
            # The raw-response reader in the gzip test needs the served base;
            # `req`'s own answers are decoded for it.
            req.base_url = str(client.make_url("")).rstrip("/") + "/"
            await scenario(req, mgr)

    asyncio.run(go())


def test_set_read_decide_and_the_block_the_session_receives(tmp_path):
    async def scenario(req, mgr):
        p = (await req("POST", "/api/plan", PLAN))["plan"]
        assert p["context"] == {"project": "claunch", "cwd": "/w/claunch", "parent": "s29"}
        assert (await req("GET", "/api/plan?session=s1"))["plan"]["revision"] == 1
        assert (await req("GET", "/api/plan?session=s2"))["plan"] is None
        rail = (await req("GET", "/api/plan/rail"))["sessions"]["s1"]
        assert rail["waiting"] == 3 and rail["title"] == "Ship X"

        res = await req("POST", "/api/plan/node/d1/decide", {"session": "s1", "rev": 1, "choice": "B",
                                                              "note": "keep it safe"})
        assert res["delivered"] is True
        block = mgr.sessions["s1"].delivered[-1]
        assert block.startswith(plan_api.PREFIX)
        assert 'chose "B"' in block and "risk: slow" in block and "> keep it safe" in block
        listed = (await req("GET", "/api/plan?session=s1"))["plan"]
        assert listed["steps"][0]["delivery"]["state"] == "delivered"

        await req("POST", "/api/plan/node/v1/decide", {"session": "s1", "rev": 1, "verdict": "failed",
                                                        "note": "blank pane"})
        assert "failed by hand" in mgr.sessions["s1"].delivered[-1]
        await req("POST", "/api/plan/node/f1/decide", {"session": "s1", "rev": 1, "action": "issue"})
        assert "claunch beads create" in mgr.sessions["s1"].delivered[-1]
        assert mgr.sessions["s2"].delivered == []
    run(tmp_path, scenario)


def test_a_note_pick_reaches_the_session_and_gates_nothing(tmp_path):
    """claunch-i0whx: a note's optional 「여기서 진행」/「이슈로 넘김」 is typed
    into the session like a followup's; 버림 is not offered."""
    async def scenario(req, mgr):
        await req("POST", "/api/plan", {**PLAN, "steps": [], "closure": [
            {"id": "n1", "kind": "note", "title": "could also cache X"}]})
        res = await req("POST", "/api/plan/node/n1/decide", {"session": "s1", "rev": 1, "action": "here",
                                                              "note": "this round"})
        assert res["delivered"] is True and res["plan"]["summary"]["closable"] is True
        block = mgr.sessions["s1"].delivered[-1]
        assert "picked up your plan's note n1: here" in block and "> this round" in block
        assert "plan_set" in block
        await req("POST", "/api/plan/node/n1/decide", {"session": "s1", "rev": 1, "action": "issue"})
        block = mgr.sessions["s1"].delivered[-1]
        assert "claunch beads create" in block and "(this replaces an earlier result: here)" in block
        await req("POST", "/api/plan/node/n1/decide", {"session": "s1", "rev": 1, "action": "drop"}, status=400)
    run(tmp_path, scenario)


def test_who_may_write(tmp_path):
    async def scenario(req, mgr):
        await req("POST", "/api/plan", {**PLAN, "by": "s2"}, status=403)       # another session's plan
        await req("POST", "/api/plan", {**PLAN, "by": None}, status=403)       # the user does not write it
        await req("POST", "/api/plan", {**PLAN, "by": "ghost", "session": "ghost"}, status=404)
        await req("POST", "/api/plan", PLAN)
        await req("POST", "/api/plan/node/d1/decide", {"session": "s1", "by": "s1", "rev": 1, "choice": "A"},
                  status=403)
        await req("POST", "/api/plan/node/d1", {"title": "x"}, status=400)     # no session named
    run(tmp_path, scenario)


def test_conflicts_carry_the_current_plan(tmp_path):
    async def scenario(req, mgr):
        await req("POST", "/api/plan", PLAN)
        await req("POST", "/api/plan/node/d1/decide", {"session": "s1", "rev": 1, "choice": "A"})
        res = await req("POST", "/api/plan", {**PLAN, "revision": 1}, status=409)
        assert res["current"]["revision"] == 2
        await req("POST", "/api/plan/node/d1", {"session": "s1", "by": "s1", "detail": "reworded"}, status=400)
        await req("POST", "/api/plan/node/d1", {"session": "s1", "by": "s1", "detail": "reworded",
                                                "reopen": "asked again"})
        res = await req("POST", "/api/plan/node/d1/decide", {"session": "s1", "rev": 1, "choice": "B"},
                        status=409)
        assert res["current"]["steps"][0]["rev"] == 2
    run(tmp_path, scenario)


def test_the_rediscuss_choice_is_offered_and_settles_nothing(tmp_path):
    """claunch-fiv0g: a decision carries the store's 「결정 불가 - 재논의 요망」
    next to the session's options. Picking it leaves the decision waiting on
    the user and types a rework request into the session."""
    async def scenario(req, mgr):
        await req("POST", "/api/plan", PLAN)
        listed = (await req("GET", "/api/plan?session=s1"))["plan"]
        assert listed["steps"][0]["rediscuss"]["label"] == P.REDISCUSS
        assert listed["steps"][0]["rediscuss"]["description"]

        res = await req("POST", "/api/plan/node/d1/decide",
                        {"session": "s1", "rev": 1, "choice": P.REDISCUSS, "note": "both look wrong"})
        assert res["delivered"] is True
        assert res["node"]["result"] is None and res["node"]["rediscussed"]["note"] == "both look wrong"
        block = mgr.sessions["s1"].delivered[-1]
        assert block.startswith(plan_api.PREFIX) and "could NOT decide" in block
        assert P.REDISCUSS in block and "> both look wrong" in block and "stays open" in block
        # the session is told how to answer: rewrite it, and do not pick one itself
        assert "Rework it with plan_set" in block and "do not pick one yourself" in block
        current = (await req("GET", "/api/plan?session=s1"))["plan"]
        assert current["steps"][0]["rediscussed"]["note"] == "both look wrong"
        assert current["summary"]["waiting_decisions"] == 1

        # the session's rewrite clears the request and asks the user again
        await req("POST", "/api/plan/node/d1", {
            "session": "s1", "by": "s1",
            "options": [{"label": "A", "effect": "fast", "risk": "untested", "recommended": True},
                        {"label": "C", "effect": "compromise", "risk": "more work"}]})
        after = (await req("GET", "/api/plan?session=s1"))["plan"]["steps"][0]
        assert "rediscussed" not in after and after["rev"] == 2
    run(tmp_path, scenario)


def test_feedback_is_typed_into_the_session(tmp_path):
    async def scenario(req, mgr):
        await req("POST", "/api/plan", PLAN)
        res = await req("POST", "/api/plan/feedback", {"session": "s1", "text": "split d1", "node": "d1"})
        assert res["delivered"] is True
        block = mgr.sessions["s1"].delivered[-1]
        assert "commented on step d1" in block and "> split d1" in block
        await req("POST", "/api/plan/feedback", {"session": "s1", "text": ""}, status=400)
    run(tmp_path, scenario)


def test_joint_tree_reads_the_live_parent(tmp_path):
    async def scenario(req, mgr):
        await req("POST", "/api/plan", PLAN)
        mgr.sessions["s2"].sdef.parent = "s1"
        await req("POST", "/api/plan", {**PLAN, "session": "s2", "by": "s2", "issue": "claunch-x.1"})
        g = (await req("GET", "/api/plan/joint?session=s2"))["group"]
        # s1's own spawn parent s29 has no plan (and no record here): drawn from s1's context
        assert [(m["session"], m["via"], m["has_plan"]) for m in g["members"]] == [
            ("s29", None, False), ("s1", "spawn", True), ("s2", "spawn", True)]
        assert g["waiting"] == 6
        assert (await req("GET", "/api/plan/joint?session=ghost"))["group"] is None
        assert len((await req("GET", "/api/plan/joint"))["groups"]) == 1
        assert "tree" not in g["members"][1]                                  # only when asked for

        await req("POST", "/api/plan/node/d1/decide", {"session": "s1", "rev": 1, "choice": "B"})
        g, = (await req("GET", "/api/plan/joint?steps=1"))["groups"]
        s29, s1, s2 = g["members"]
        assert "tree" not in s29                                              # no plan, nothing to draw
        d1, = s1["tree"]
        assert (d1["kind"], d1["choice"], [o["label"] for o in d1["options"]]) == ("decision", "B", ["A", "B"])
        assert d1["children"] == [] and "rev" not in d1 and "result" not in d1
        assert "choice" not in s2["tree"][0]                                  # s2 has not decided
        one = (await req("GET", "/api/plan/joint?session=s2&steps=1"))["group"]
        assert one["members"][1]["tree"][0]["choice"] == "B"
    run(tmp_path, scenario)


def test_joint_live_keeps_the_trees_the_page_draws(tmp_path):
    """claunch-az31y.2.1: ``live=1`` drops the trees whose sessions have all
    ended -- the plan page draws none of them, and their step trees were
    most of the 4 MB answer it waited for."""
    async def scenario(req, mgr):
        await req("POST", "/api/plan", PLAN)
        await req("POST", "/api/plan", {**PLAN, "session": "s2", "by": "s2"})
        both = (await req("GET", "/api/plan/joint?steps=1"))["groups"]
        assert sorted(g["root"] for g in both) == ["s2", "s29"]   # s1 hangs under its parent s29
        mgr.sessions["s2"].exited = True
        live = (await req("GET", "/api/plan/joint?steps=1&live=1"))["groups"]
        assert [g["root"] for g in live] == ["s29"]
        assert live[0]["members"][-1]["tree"][0]["id"] == "d1"
        assert len((await req("GET", "/api/plan/joint?steps=1"))["groups"]) == 2
    run(tmp_path, scenario)


def test_rounds_open_seal_list_and_read(tmp_path):
    """claunch-r3j1o.1: POST /api/plan/round, GET /api/plan/rounds and
    GET /api/plan?round=."""
    async def scenario(req, mgr):
        opened = await req("POST", "/api/plan/round", {"session": "s1", "by": "s1", "run": "r1", "round": 1})
        assert opened["opened"] is True and opened["plan"]["context"]["project"] == "claunch"
        await req("POST", "/api/plan", {**PLAN, "revision": opened["plan"]["revision"]})
        again = await req("POST", "/api/plan/round", {"session": "s1", "by": "s1", "run": "r1", "round": 1})
        assert again["opened"] is False
        # v1 and f1 are still owed: require_disposed refuses and seals nothing
        await req("POST", "/api/plan/round", {"session": "s1", "by": "s1", "run": "r1", "round": 2,
                                              "leftover": "require_disposed"}, status=409)
        await req("POST", "/api/plan/round", {"session": "s1", "by": "s1", "run": "r1", "round": 2,
                                              "leftover": "bogus"}, status=400)
        assert (await req("GET", "/api/plan/rounds?session=s1"))["rounds"] == []
        nxt = await req("POST", "/api/plan/round", {"session": "s1", "by": "s1", "run": "r1", "round": 2})
        assert nxt["sealed"]["key"] == "r1/1" and set(nxt["carried"]) == {"v1", "f1"}
        listed = await req("GET", "/api/plan/rounds?session=s1")
        assert [r["key"] for r in listed["rounds"]] == ["r1/1"] and listed["current"]["round"] == 2
        old = await req("GET", "/api/plan?session=s1&round=r1/1")
        assert old["plan"]["sealed"] is True and old["plan"]["steps"][0]["id"] == "d1"
        assert (await req("GET", "/api/plan?session=s1&round=r1/7"))["plan"] is None
        await req("GET", "/api/plan?session=s1&round=bad", status=400)
        await req("POST", "/api/plan/round", {"session": "s1", "run": "r1", "round": 3}, status=403)
    run(tmp_path, scenario)


# ── 라운드 막바지 plan 게이트의 pause (claunch-umf88.1.1) ──────────────────
# 판정 함수(`cflow2_pause.scope_paused`)는 `test_cflow2_improv_worker`가 덮는다.
# 여기서 덮는 것은 그 함수를 부르는 **호출부**(`plan_api._paused_in_plan_gate`)다:
# pause 동안 `[claunch plan]` 블록이 세션 터미널에 타이핑되지 않는가.

def _pause_run(cwd, session="s1", node="round/settle/closure-pause-wait"):
    """A v2 run slot whose active instance is the gate's pause wait.

    Written to the file the guard reads (`state.json` in the slot), not
    through a helper: the assertion is about this file reaching the handler.
    """
    store = cstore.RunStore(str(cwd), session)
    store.dir.mkdir(parents=True, exist_ok=True)
    store.state_path.write_text(
        json.dumps({"active": ["i1"], "inst": {"i1": {"node": node}}}), encoding="utf-8")
    return store


def _unpause_run(cwd, session="s1"):
    store = cstore.RunStore(str(cwd), session)
    store.state_path.unlink(missing_ok=True)


def test_a_paused_session_gets_no_plan_block_and_the_decision_still_lands(tmp_path):
    """pause는 데몬이 보내는 블록만 멈춘다 — 결정은 plan에 저장되고 세션은
    pause에서 깨어날 때 `plan_get`으로 읽는다(사용자 지시: 에이전트에게
    넛지되지 않게, 세션 상태는 held로 바꾸지 않는다)."""
    async def scenario(req, mgr):
        await req("POST", "/api/plan", PLAN)
        _pause_run(tmp_path)

        res = await req("POST", "/api/plan/node/d1/decide",
                        {"session": "s1", "rev": 1, "choice": "B", "note": "keep it safe"})
        assert res["delivered"] is False
        assert res["delivery"] == {"state": "deferred", "queued_at": None, "settled_at": None,
                                   "forced": False, "kind": "decide"}
        assert mgr.sessions["s1"].delivered == []            # 한 글자도 타이핑되지 않았다
        listed = (await req("GET", "/api/plan?session=s1"))["plan"]
        assert listed["steps"][0]["result"]["choice"] == "B"  # 결정 자체는 남는다

        # feedback도 같은 규칙이다
        res = await req("POST", "/api/plan/feedback",
                        {"session": "s1", "text": "split d1", "node": "d1"})
        assert res["delivered"] is False and res["delivery"]["kind"] == "feedback"
        assert mgr.sessions["s1"].delivered == []

        # pause가 끝나면(런이 그 wait를 떠나면) 지금대로 보낸다
        _unpause_run(tmp_path)
        res = await req("POST", "/api/plan/feedback",
                        {"session": "s1", "text": "split d1", "node": "d1"})
        assert res["delivered"] is True
        assert mgr.sessions["s1"].delivered[-1].startswith(plan_api.PREFIX)
        assert "> split d1" in mgr.sessions["s1"].delivered[-1]

        # 다른 노드를 타는 런은 pause가 아니다
        _pause_run(tmp_path, node="round/item/work")
        res = await req("POST", "/api/plan/feedback", {"session": "s1", "text": "still running"})
        assert res["delivered"] is True and len(mgr.sessions["s1"].delivered) == 2
    run(tmp_path, scenario, cwd=str(tmp_path))


def test_the_writer_is_the_body_by_and_never_the_plans_owner(tmp_path):
    """claunch-ra1vt.1: ``by`` names the writer and ``session`` whose plan it
    is. A header-less call that names another session's plan is refused --
    reading ``session`` as the actor would file it as that session's own
    write."""
    async def scenario(req, mgr):
        await req("POST", "/api/plan", {**PLAN, "session": "s2", "by": "s1"}, status=403)
        assert (await req("GET", "/api/plan?session=s2"))["plan"] is None
        await req("POST", "/api/plan", {**PLAN, "session": "s1", "by": "s1"})
        assert (await req("GET", "/api/plan?session=s1"))["plan"]["revision"] == 1
    run(tmp_path, scenario)


def test_a_declared_header_is_not_read_as_the_person(tmp_path):
    """The issue's reproduction: a request that declares its session in
    X-Claunch-Actor and leaves ``by`` out was judged the user -- ``plan_set``
    answered 403 (the user cannot write a plan) and ``decide`` accepted it.
    The header now wins both ways."""
    async def scenario(req, mgr):
        hdr = {"X-Claunch-Actor": "agent:s1"}
        body = {k: v for k, v in PLAN.items() if k != "by"}
        await req("POST", "/api/plan", body, headers=hdr)
        assert (await req("GET", "/api/plan?session=s1"))["plan"]["revision"] == 1
        # the user alone decides; an agent that says who it is is refused
        await req("POST", "/api/plan/node/d1/decide",
                  {"session": "s1", "rev": 1, "choice": "A"}, status=403, headers=hdr)
    run(tmp_path, scenario)


class _Clock:
    """The daemon's cflow2 clock, as the plan routes see it."""

    def __init__(self):
        self.requests = []

    def request_pass(self, session):
        self.requests.append(session)
        return True


def test_a_decision_wakes_the_clock_for_that_run(tmp_path):
    """claunch-1uvx5.11: a decision is exactly what the plan wait polls for,
    and its poll is 30 seconds -- so the save asks the clock to measure that
    run's wait now. The request carries the session's directory, not the
    request's."""
    clock = _Clock()

    async def scenario(req, mgr):
        await req("POST", "/api/plan", PLAN)
        assert clock.requests == [], "writing the plan settles nothing"
        await req("POST", "/api/plan/node/d1/decide", {"session": "s1", "rev": 1, "choice": "B"})
        assert clock.requests == ["s1"]
    run(tmp_path, scenario, clock=clock)


def test_a_rediscuss_settles_nothing_and_wakes_nothing(tmp_path):
    """「결정 불가 - 재논의 요망」 leaves the decision unchosen, so the gate it
    polls is still waiting -- nothing to measure early."""
    clock = _Clock()

    async def scenario(req, mgr):
        await req("POST", "/api/plan", PLAN)
        await req("POST", "/api/plan/node/d1/decide",
                  {"session": "s1", "rev": 1, "choice": P.REDISCUSS})
        assert clock.requests == []
    run(tmp_path, scenario, clock=clock)


def test_a_decision_the_session_answers_as_its_default_wakes_the_clock(tmp_path):
    """The session may take a plain decision itself (``default``,
    claunch-vmcg7). That save closes the gate too, so it wakes the clock the
    same way the user's pick does."""
    clock = _Clock()

    async def scenario(req, mgr):
        await req("POST", "/api/plan", PLAN)
        await req("POST", "/api/plan/node/d1",
                  {"session": "s1", "by": "s1", "options": [
                      {"label": "A", "effect": "fast", "risk": "untested", "default": True},
                      {"label": "B", "effect": "safe", "risk": "slow"}]})
        assert clock.requests == ["s1"]
    run(tmp_path, scenario, clock=clock)


def test_the_plan_rail_is_gzipped_when_the_client_accepts_it(tmp_path, monkeypatch):
    """claunch-d5yp4.1: ``GET /api/plan/rail`` answered through
    ``web.json_response`` -- 413 KB encoded on the loop and sent raw on every
    dashboard tick. It now goes through the daemon's JSON answer path, so it
    is compressed when the client accepts it and encoded off the loop.

    ``JSON_GZIP_MIN`` is lowered so a small test plan crosses the size the
    daemon compresses above (the real 413 KB answer carries far more than a
    fixture can); the property under test is that this route reaches the
    compressing helper at all. The decoded body is the same answer either
    way."""
    from claude_launcher.daemon import api as api_mod
    monkeypatch.setattr(api_mod, "JSON_GZIP_MIN", 0)

    async def scenario(req, mgr):
        await req("POST", "/api/plan", PLAN)

        import gzip as _gzip
        async with ClientSession(auto_decompress=False) as raw:
            gz = await raw.get(req.base_url + "api/plan/rail",
                               headers={"Accept-Encoding": "gzip"})
            assert gz.status == 200
            assert gz.headers.get("Content-Encoding") == "gzip"
            gz_body = await gz.read()

            # An explicit `identity`: aiohttp's default Accept-Encoding asks
            # for gzip, so a plain GET would be compressed too.
            plain = await raw.get(req.base_url + "api/plan/rail",
                                  headers={"Accept-Encoding": "identity"})
            assert plain.status == 200
            assert plain.headers.get("Content-Encoding") in (None, "identity")
            plain_body = await plain.read()

        assert gz_body != plain_body
        gz_doc, plain_doc = json.loads(_gzip.decompress(gz_body)), json.loads(plain_body)
        assert gz_doc == plain_doc
        assert gz_doc["sessions"]["s1"]["title"] == "Ship X"
    run(tmp_path, scenario)
