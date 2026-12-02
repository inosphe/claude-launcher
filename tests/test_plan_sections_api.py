"""HTTP routes and MCP tools for the plan's invariant and stance sections
(claunch-sq0g4.1): the user's ruling and level change reach the session as
[claunch plan] blocks, the plan-wait gate wakes on a ruling, and the MCP tools
forward the two sections."""

from test_plan_api import run
from claude_launcher import plan_mcp
from claude_launcher.daemon import plan_api

INV = [{"id": "i-obv", "title": "the public API keeps its signatures", "class": "obvious"},
       {"id": "i-jdg", "title": "no data is migrated in place", "class": "judgment"}]
PLAN = {"session": "s1", "by": "s1", "revision": 0, "title": "Ship X", "invariants": INV,
        "stance": {"risk": {"level": "conservative", "why": "shared daemon"}}}


class Clock:
    def __init__(self):
        self.passes = []

    def request_pass(self, session):
        self.passes.append(session)


def test_write_read_and_the_rail_counts(tmp_path):
    async def scenario(req, mgr):
        p = (await req("POST", "/api/plan", PLAN))["plan"]
        assert p["summary"]["waiting_decisions"] == 1 and p["summary"]["waiting_invariants"] == 1
        got = (await req("GET", "/api/plan?session=s1"))["plan"]
        assert {n["id"]: n["state"] for n in got["invariants"]} == {"i-obv": "adopted", "i-jdg": "pending"}
        assert got["stance"]["risk"]["level"] == "conservative"
        rail = (await req("GET", "/api/plan/rail"))["sessions"]["s1"]
        assert (rail["invariants"], rail["waiting_invariants"], rail["stance"]) == (2, 1, {"risk": "conservative"})
        # a plan_set that leaves the sections out keeps them
        again = (await req("POST", "/api/plan", {"session": "s1", "by": "s1", "revision": 1,
                                                 "title": "Ship X"}))["plan"]
        assert [n["id"] for n in again["invariants"]] == ["i-obv", "i-jdg"]
    run(tmp_path, scenario)


def test_each_ruling_is_typed_into_the_session_and_agree_wakes_the_gate(tmp_path):
    clock = Clock()

    async def scenario(req, mgr):
        await req("POST", "/api/plan", PLAN)
        res = await req("POST", "/api/plan/node/i-jdg/decide", {"session": "s1", "rev": 1, "ruling": "agree",
                                                                 "note": "ok"})
        assert res["delivered"] is True and res["plan"]["summary"]["waiting_decisions"] == 0
        block = mgr.sessions["s1"].delivered[-1]
        assert block.startswith(plan_api.PREFIX) and "agreed to your plan's invariant i-jdg" in block
        assert "> ok" in block and "reopen" in block
        assert clock.passes == ["s1"]

        res = await req("POST", "/api/plan/node/i-obv/decide", {"session": "s1", "rev": 1, "ruling": "exclude"})
        block = mgr.sessions["s1"].delivered[-1]
        assert "EXCLUDED your plan's invariant i-obv" in block and "another id is refused" in block
        listed = (await req("GET", "/api/plan?session=s1"))["plan"]
        assert {n["id"]: n["state"] for n in listed["invariants"]} == {"i-obv": "exclude", "i-jdg": "agree"}
        assert listed["invariants"][0]["delivery"]["state"] == "delivered"
    run(tmp_path, scenario, clock=clock)


def test_revise_is_typed_with_the_note_and_keeps_the_gate_closed(tmp_path):
    async def scenario(req, mgr):
        await req("POST", "/api/plan", PLAN)
        await req("POST", "/api/plan/node/i-jdg/decide", {"session": "s1", "rev": 1, "ruling": "revise"},
                  status=400)                                             # a revise needs its note
        res = await req("POST", "/api/plan/node/i-jdg/decide", {"session": "s1", "rev": 1, "ruling": "revise",
                                                                 "note": "name the data"})
        assert res["plan"]["summary"]["waiting_decisions"] == 1
        block = mgr.sessions["s1"].delivered[-1]
        assert "asked you to REVISE your plan's invariant i-jdg" in block and "> name the data" in block
        assert "no reopen is needed" in block
        # the session rewords it through plan_node, and no reopen is asked for
        out = await req("POST", "/api/plan/node/i-jdg", {"session": "s1", "by": "s1",
                                                          "title": "no stored data is migrated in place"})
        assert out["node"]["revised_from"]["note"] == "name the data"
        # a session cannot make the ruled item go away
        await req("POST", "/api/plan/node/i-jdg/decide", {"session": "s1", "rev": 2, "ruling": "agree"})
        await req("POST", "/api/plan/node/i-jdg", {"session": "s1", "by": "s1", "title": "again"}, status=400)
        await req("POST", "/api/plan/node/i-jdg", {"session": "s1", "by": "s1", "title": "again",
                                                    "reopen": "scope changed"})
    run(tmp_path, scenario)


def test_the_user_changes_a_stance_level_and_the_session_is_told(tmp_path):
    async def scenario(req, mgr):
        await req("POST", "/api/plan", PLAN)
        res = await req("POST", "/api/plan/stance/risk", {"session": "s1", "rev": 1, "level": "aggressive",
                                                           "note": "throwaway tool"})
        assert res["node"]["level"] == "aggressive" and res["delivered"] is True
        block = mgr.sessions["s1"].delivered[-1]
        assert block.startswith(plan_api.PREFIX) and 'CHANGED your plan\'s stance risk: "conservative" -> "aggressive"' in block
        assert "> throwaway tool" in block and "shared daemon" in block
        listed = (await req("GET", "/api/plan?session=s1"))["plan"]
        assert listed["stance"]["risk"]["delivery"]["state"] == "delivered"
        # the session cannot write another level over the user's, but may restate it
        await req("POST", "/api/plan", {**PLAN, "revision": 2, "stance": {
            "risk": {"level": "standard", "why": "no"}}}, status=400)
        await req("POST", "/api/plan", {**PLAN, "revision": 2, "stance": {
            "risk": {"level": "aggressive", "why": "agreed"}}})
        # stale rev, unknown axis, bad level, unplanned axis
        await req("POST", "/api/plan/stance/risk", {"session": "s1", "rev": 1, "level": "standard"}, status=409)
        await req("POST", "/api/plan/stance/speed", {"session": "s1", "rev": 1, "level": "standard"}, status=400)
        await req("POST", "/api/plan/stance/risk", {"session": "s1", "rev": 2, "level": "wild"}, status=400)
        await req("POST", "/api/plan/stance/refactor", {"session": "s1", "rev": 1, "level": "standard"},
                  status=404)
        await req("POST", "/api/plan/stance/risk", {"session": "s1", "by": "s1", "rev": 2, "level": "standard"},
                  status=403)                                             # only the user changes a level
    run(tmp_path, scenario)


def test_a_confirmed_level_is_typed_as_a_confirmation(tmp_path):
    async def scenario(req, mgr):
        await req("POST", "/api/plan", PLAN)
        await req("POST", "/api/plan/stance/risk", {"session": "s1", "rev": 1, "level": "conservative"})
        assert 'confirmed your plan\'s stance risk: "conservative"' in mgr.sessions["s1"].delivered[-1]
    run(tmp_path, scenario)


def test_mcp_forwards_the_two_sections_and_the_class():
    class Client:
        def __init__(self):
            self.calls = []

        def post(self, path, body):
            self.calls.append((path, body))
            return {"plan": {}}

    import pytest
    client = Client()
    mp = pytest.MonkeyPatch()
    mp.setattr(plan_mcp, "_client", lambda: client)
    mp.setenv("CLAUNCH_SESSION", "s7")
    try:
        plan_mcp.call_tool("plan_set", {"revision": 0, "title": "T", "invariants": INV,
                                        "stance": {"risk": {"level": "standard", "why": "w"}}})
        path, body = client.calls[-1]
        assert path == "/api/plan" and body["invariants"] == INV and body["stance"]["risk"]["level"] == "standard"
        plan_mcp.call_tool("plan_node", {"id": "i-jdg", "class": "obvious", "reopen": "r"})
        path, body = client.calls[-1]
        assert path == "/api/plan/node/i-jdg" and body["class"] == "obvious" and body["reopen"] == "r"
        plan_mcp.call_tool("plan_set", {"revision": 1, "title": "T"})
        assert "invariants" not in client.calls[-1][1] and "stance" not in client.calls[-1][1]
    finally:
        mp.undo()


def test_the_tool_schemas_name_the_two_sections():
    tools = {t["name"]: t for t in plan_mcp.TOOLS}
    props = tools["plan_set"]["inputSchema"]["properties"]
    assert props["invariants"]["items"]["properties"]["class"]["enum"] == ["obvious", "judgment"]
    assert set(props["stance"]["properties"]) == {"risk", "exploration", "refactor"}
    assert props["stance"]["properties"]["risk"]["properties"]["level"]["enum"] == [
        "conservative", "standard", "aggressive"]
    assert "class" in tools["plan_node"]["inputSchema"]["properties"]
