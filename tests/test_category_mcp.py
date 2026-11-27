import os
from urllib.parse import parse_qs, urlsplit

import pytest

from claude_launcher import category_mcp, mcp_server


class Client:
    def __init__(self):
        self.calls = []

    def get(self, path):
        self.calls.append(("GET", path))
        return {"cwd": "/registered/repo/.claude/worktrees/w"} if path.startswith("/api/sessions/") else {}

    def post(self, path, body):
        self.calls.append(("POST", path, body))
        return {"path": ["web"]}


@pytest.fixture
def client(monkeypatch):
    c = Client()
    monkeypatch.setattr(category_mcp, "_client", lambda: c)
    return c


def test_tools_are_registered_and_offer_no_review():
    names = {t["name"] for t in mcp_server.TOOLS}
    assert {"category_tree", "category_search", "category_items", "category_assign"} <= names
    # Accepting a new category is a person's: no review tool for agents.
    assert all("review" not in t["name"] and "accept" not in t["name"] for t in category_mcp.TOOLS)


def test_reads_default_to_the_registered_session_cwd(client, monkeypatch):
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    category_mcp.call_tool("category_tree", {})
    assert client.calls[0] == ("GET", "/api/sessions/s1")
    assert parse_qs(urlsplit(client.calls[1][1]).query)["cwd"] == ["/registered/repo/.claude/worktrees/w"]
    category_mcp.call_tool("category_search", {"workspace": "alpha", "query": "탭", "limit": 3})
    assert parse_qs(urlsplit(client.calls[2][1]).query) == {"workspace": ["alpha"], "q": ["탭"], "limit": ["3"]}
    category_mcp.call_tool("category_items", {"workspace": "alpha", "node_id": "n1", "descendants": False})
    path = urlsplit(client.calls[3][1])
    assert path.path == "/api/category/nodes/n1/items"
    assert parse_qs(path.query)["descendants"] == ["0"]


def test_assign_posts_as_the_calling_session(client, monkeypatch):
    monkeypatch.setenv("CLAUNCH_SESSION", "s1-cat1")
    category_mcp.call_tool("category_assign", {"node_id": "n1", "reason": "UI"})
    assert client.calls[0] == ("POST", "/api/category/agent-assign",
                               {"node_id": "n1", "reason": "UI", "session": "s1-cat1"})
    category_mcp.call_tool("category_assign", {"new": {"label": "tabs"}, "reason": "r"})
    assert client.calls[1][2]["new"] == {"label": "tabs"}


def test_the_proposal_flag_is_forwarded_and_off_by_default(client, monkeypatch):
    monkeypatch.setenv("CLAUNCH_SESSION", "s1-cat1")
    category_mcp.call_tool("category_assign", {"new": {"label": "tabs"}, "reason": "r",
                                               "proposal": True})
    assert client.calls[0][2]["proposal"] is True
    # Omitted: the daemon creates the node now (no review card).
    category_mcp.call_tool("category_assign", {"new": {"label": "panes"}, "reason": "r"})
    assert "proposal" not in client.calls[1][2]


def test_assign_outside_a_session_and_unknown_tools_are_refused(client, monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    with pytest.raises(category_mcp.CategoryMcpError):
        category_mcp.call_tool("category_assign", {"node_id": "n1"})
    with pytest.raises(category_mcp.CategoryMcpError):
        category_mcp.call_tool("category_review", {})
    category_mcp.call_tool("category_tree", {})
    assert parse_qs(urlsplit(client.calls[0][1]).query)["cwd"] == [os.getcwd()]


def test_fold_and_split_reach_the_agent_route(client, monkeypatch):
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    category_mcp.call_tool("category_assign", {
        "fold": {"label": "pages", "nodes": ["n1", "n2"]}, "reason": "flat"})
    body = client.calls[-1][2]
    assert body["fold"] == {"label": "pages", "nodes": ["n1", "n2"]}
    assert body["session"] == "s1"
    category_mcp.call_tool("category_assign", {
        "split": {"parts": [{"label": "a"}, {"label": "b"}]}, "reason": "two"})
    assert client.calls[-1][2]["split"]["parts"] == [{"label": "a"}, {"label": "b"}]
    category_mcp.call_tool("category_assign", {
        "group": {"label": "pages", "nodes": ["n1", "n2"], "place": "n1"}, "reason": "siblings"})
    assert client.calls[-1][2]["group"] == {"label": "pages", "nodes": ["n1", "n2"], "place": "n1"}


def test_the_tools_name_fold_and_split(client, monkeypatch):
    assign = next(t for t in category_mcp.TOOLS if t["name"] == "category_assign")
    props = assign["inputSchema"]["properties"]
    assert {"fold", "split", "group"} <= set(props)
    assert props["group"]["required"] == ["label", "nodes"]
    assert props["group"]["properties"]["across"]["type"] == "boolean"
    assert assign["inputSchema"]["properties"]["fold"]["required"] == ["label", "nodes"]
    assert assign["inputSchema"]["properties"]["split"]["required"] == ["parts"]


def _items(n, reason="x" * 400):
    return [{"kind": "session" if i % 2 else "issue", "ref": f"r{i}", "node_id": "n1",
             "reason": reason, "assigned_at": f"2026-11-27T00:00:{i % 60:02d}"} for i in range(n)]


def _details(items):
    return {f"{it['kind']}:{it['ref']}": {"status": "idle"} for it in items}


class _ItemsClient(Client):
    def __init__(self, items):
        super().__init__()
        self.items = items

    def get(self, path):
        if "/items" in path:
            self.calls.append(("GET", path))
            return {"workspace": "alpha", "items": self.items, "details": _details(self.items)}
        return super().get(path)


def _read_items(monkeypatch, items, **args):
    c = _ItemsClient(items)
    monkeypatch.setattr(category_mcp, "_client", lambda: c)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    return category_mcp.call_tool("category_items", {"workspace": "alpha", "node_id": "n1", **args})


def test_items_default_caps_the_list_and_cuts_reasons(monkeypatch):
    items = _items(80)
    out = _read_items(monkeypatch, items)
    assert len(out["items"]) == category_mcp.ITEMS_DEFAULT
    assert out["total"] == 80 and out["omitted"] == 80 - category_mcp.ITEMS_DEFAULT
    assert [i["ref"] for i in out["items"]] == [i["ref"] for i in items[:category_mcp.ITEMS_DEFAULT]]
    first = out["items"][0]
    assert first["reason"] == "x" * category_mcp.REASON_BRIEF + "…" and first["reason_chars"] == 400
    # details follow the kept items only
    assert set(out["details"]) == {f"{i['kind']}:{i['ref']}" for i in items[:category_mcp.ITEMS_DEFAULT]}
    assert "full=true" in out["note"]


def test_items_full_restores_every_item_and_whole_reasons(monkeypatch):
    items = _items(80)
    out = _read_items(monkeypatch, items, full=True)
    assert out["items"] == items and out["details"] == _details(items) and out["total"] == 80
    assert "omitted" not in out and "note" not in out


def test_items_limit_sets_the_page_and_full_without_limit_has_none(monkeypatch):
    items = _items(80)
    assert len(_read_items(monkeypatch, items, limit=70)["items"]) == 70
    assert len(_read_items(monkeypatch, items, full=True, limit=5)["items"]) == 5
    # an invalid limit falls back to the default
    assert len(_read_items(monkeypatch, items, limit=0)["items"]) == category_mcp.ITEMS_DEFAULT


def test_items_that_fit_are_answered_whole_apart_from_the_total(monkeypatch):
    items = _items(3, reason="short")
    out = _read_items(monkeypatch, items)
    assert out["items"] == items and out["total"] == 3 and "omitted" not in out and "note" not in out


def test_items_brief_answer_is_smaller_than_the_full_one(monkeypatch):
    import json
    items = _items(60, reason="r" * 750)
    brief = len(json.dumps(_read_items(monkeypatch, items), ensure_ascii=False))
    whole = len(json.dumps(_read_items(monkeypatch, items, full=True), ensure_ascii=False))
    assert brief < whole / 2
