"""MCP tools for session plans (plan_mcp.py, claunch-7jzp8): every write is
the calling session's own plan, and plan_get reads any session's."""

from claude_launcher import mcp_server, plan_mcp


class Client:
    def __init__(self):
        self.calls = []

    def get(self, path):
        self.calls.append(("GET", path))
        return {"plan": None}

    def post(self, path, body):
        self.calls.append(("POST", path, body))
        return {"plan": {}}


def test_tools_are_registered_and_deciding_is_not_one():
    names = {t["name"] for t in mcp_server.TOOLS}
    assert set(plan_mcp.TOOL_NAMES) <= names
    assert "plan_decide" not in names   # deciding is the user's


def test_calls_carry_the_session(monkeypatch):
    client = Client()
    monkeypatch.setattr(plan_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    plan_mcp.call_tool("plan_set", {"revision": 0, "title": "T", "steps": [{"title": "a"}]})
    assert client.calls[-1] == ("POST", "/api/plan", {"revision": 0, "title": "T", "steps": [{"title": "a"}],
                                                      "session": "s7", "by": "s7"})
    plan_mcp.call_tool("plan_node", {"id": "s 1", "status": "done"})
    assert client.calls[-1] == ("POST", "/api/plan/node/s%201", {"status": "done", "session": "s7", "by": "s7"})
    plan_mcp.call_tool("plan_get", {})
    assert client.calls[-1] == ("GET", "/api/plan?session=s7")
    plan_mcp.call_tool("plan_get", {"session": "s9"})
    assert client.calls[-1] == ("GET", "/api/plan?session=s9")
    plan_mcp.call_tool("plan_get", {"joint": True})
    assert client.calls[-1] == ("GET", "/api/plan/joint?session=s7")
    plan_mcp.call_tool("plan_overview", {})
    assert client.calls[-1] == ("GET", "/api/plan/overview")
    plan_mcp.call_tool("plan_overview", {"project": "claunch", "all": True})
    assert client.calls[-1] == ("GET", "/api/plan/overview?project=claunch&all=1")
    plan_mcp.call_tool("plan_clear", {"revision": 3})
    assert client.calls[-1] == ("POST", "/api/plan/clear", {"revision": 3, "session": "s7", "by": "s7"})


def test_writing_tools_ask_for_korean_text():
    """claunch-lp7c6: every tool that writes text into the plan pane says to write it in Korean."""
    by_name = {t["name"]: t for t in plan_mcp.TOOLS}
    for name in ("plan_set", "plan_node"):
        assert plan_mcp.LANGUAGE in by_name[name]["description"]
    assert "Korean" in plan_mcp.LANGUAGE


def test_the_tool_text_names_the_stores_rediscuss_choice():
    """claunch-fiv0g: a session reading plan_get/plan_set knows the reserved
    「결정 불가 - 재논의 요망」 choice is the store's and how to answer it."""
    by_name = {t["name"]: t for t in plan_mcp.TOOLS}
    from claude_launcher.plan import store as P
    assert P.REDISCUSS in by_name["plan_set"]["description"]
    assert P.REDISCUSS in by_name["plan_get"]["description"]
    assert P.REDISCUSS in by_name["plan_node"]["description"]
    assert "reserved" in by_name["plan_set"]["description"]


def test_round_tools_call_the_round_routes(monkeypatch):
    """claunch-r3j1o.1: opening a round, listing the sealed ones, reading one."""
    client = Client()
    monkeypatch.setattr(plan_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    plan_mcp.call_tool("plan_new_round", {"run": "r1", "round": 2, "issue": "c-1"})
    assert client.calls[-1] == ("POST", "/api/plan/round", {"run": "r1", "round": 2, "issue": "c-1",
                                                            "session": "s7", "by": "s7"})
    plan_mcp.call_tool("plan_new_round", {"run": "r1", "round": 3, "leftover": "require_disposed"})
    assert client.calls[-1][2]["leftover"] == "require_disposed"
    plan_mcp.call_tool("plan_rounds", {})
    assert client.calls[-1] == ("GET", "/api/plan/rounds?session=s7")
    plan_mcp.call_tool("plan_get", {"round": "r1/1", "session": "s9"})
    assert client.calls[-1] == ("GET", "/api/plan?session=s9&round=r1%2F1")


def test_writes_answer_with_the_summary_not_the_whole_plan(monkeypatch):
    """claunch-2ybw3.5: plan_set and plan_node echo the revision, title and
    summary (and the changed node), not every step back; full=true does."""
    plan = {"session": "s7", "revision": 4, "title": "T", "goal": "g", "issue": "c-1", "run": "r", "round": 1,
            "steps": [{"id": f"s{i}", "title": "x" * 300, "children": []} for i in range(30)],
            "closure": [{"id": "n1", "kind": "note", "title": "n"}],
            "summary": {"waiting_decisions": 0, "closable": False, "blockers": []}}
    node = {"id": "s3", "title": "x", "status": "done"}

    class Writes(Client):
        def post(self, path, body):
            self.calls.append(("POST", path, body))
            return {"plan": dict(plan), "node": node} if "/node/" in path else {"plan": dict(plan)}

    monkeypatch.setattr(plan_mcp, "_client", lambda: Writes())
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    out = plan_mcp.call_tool("plan_set", {"revision": 3, "title": "T"})
    assert out["plan"]["revision"] == 4 and out["plan"]["summary"]["waiting_decisions"] == 0
    assert "steps" not in out["plan"] and "closure" not in out["plan"]
    out = plan_mcp.call_tool("plan_node", {"id": "s3", "status": "done"})
    assert out["node"] == node and "steps" not in out["plan"] and out["plan"]["revision"] == 4
    full = plan_mcp.call_tool("plan_node", {"id": "s3", "status": "done", "full": True})
    assert len(full["plan"]["steps"]) == 30
    full = plan_mcp.call_tool("plan_set", {"revision": 3, "title": "T", "full": True})
    assert len(full["plan"]["steps"]) == 30
    tools = {t["name"]: t for t in plan_mcp.TOOLS}
    assert "full" in tools["plan_set"]["inputSchema"]["properties"]
    assert "full" in tools["plan_node"]["inputSchema"]["properties"]
