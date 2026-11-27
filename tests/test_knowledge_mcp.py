from urllib.parse import parse_qs, urlsplit

import pytest

from claude_launcher import knowledge_mcp, mcp_server


class Client:
    def __init__(self):
        self.calls = []

    def get(self, path):
        self.calls.append(("GET", path))
        return {"cwd": "/repo/.claude/worktrees/w"} if path.startswith("/api/sessions/") else {"records": []}

    def post(self, path, body):
        self.calls.append(("POST", path, body))
        return {"record": {"id": "r1"}}


def test_tools_are_registered():
    names = {t["name"] for t in mcp_server.TOOLS}
    assert {"knowledge_search", "knowledge_record", "knowledge_history"} <= names


def test_record_uses_session_workspace_and_author(monkeypatch):
    client = Client()
    monkeypatch.setattr(knowledge_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    knowledge_mcp.call_tool("knowledge_record", {"kind": "need", "title": "t", "body": "b",
                                                 "refs": ["claunch-1"]})
    assert client.calls[0] == ("GET", "/api/sessions/s7")
    method, path, body = client.calls[1]
    assert (method, path) == ("POST", "/api/knowledge")
    assert body["author"] == "s7" and body["cwd"].endswith("/w") and body["refs"] == ["claunch-1"]


def test_search_with_explicit_workspace(monkeypatch):
    client = Client()
    monkeypatch.setattr(knowledge_mcp, "_client", lambda: client)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    knowledge_mcp.call_tool("knowledge_search", {"workspace": "alpha", "query": "착지", "kind": "decision"})
    params = parse_qs(urlsplit(client.calls[0][1]).query)
    assert params == {"workspace": ["alpha"], "q": ["착지"], "kind": ["decision"], "limit": ["10"]}
    with pytest.raises(knowledge_mcp.KnowledgeMcpError):
        knowledge_mcp.call_tool("knowledge_delete", {})


def test_search_passes_the_given_limit(monkeypatch):
    client = Client()
    monkeypatch.setattr(knowledge_mcp, "_client", lambda: client)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    knowledge_mcp.call_tool("knowledge_search", {"workspace": "alpha", "query": "착지", "limit": 3})
    assert parse_qs(urlsplit(client.calls[0][1]).query)["limit"] == ["3"]


def test_history_reads_the_record_versions_path(monkeypatch):
    client = Client()
    monkeypatch.setattr(knowledge_mcp, "_client", lambda: client)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    knowledge_mcp.call_tool("knowledge_history", {"workspace": "alpha", "id": "md:v", "limit": 5})
    method, path = client.calls[0]
    assert method == "GET" and urlsplit(path).path == "/api/knowledge/md%3Av/history"
    assert parse_qs(urlsplit(path).query) == {"workspace": ["alpha"], "limit": ["5"]}
    with pytest.raises(knowledge_mcp.KnowledgeMcpError):
        knowledge_mcp.call_tool("knowledge_history", {"workspace": "alpha"})


class _Records(Client):
    """A daemon that answers a search with the given records."""

    def __init__(self, records):
        super().__init__()
        self.records = records

    def get(self, path):
        if path.startswith("/api/sessions/"):
            return super().get(path)
        self.calls.append(("GET", path))
        return {"workspace": "alpha", "records": self.records}


def _search(monkeypatch, records, **args):
    client = _Records(records)
    monkeypatch.setattr(knowledge_mcp, "_client", lambda: client)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    return knowledge_mcp.call_tool("knowledge_search", {"workspace": "alpha", "query": "q", **args})


def test_search_cuts_long_bodies_and_names_the_whole_length(monkeypatch):
    long_body = "가" * 1500
    records = [{"id": "r1", "title": "t", "body": long_body, "tags": ["a"]},
               {"id": "r2", "title": "short", "body": "x" * knowledge_mcp.BODY_BRIEF}]
    out = _search(monkeypatch, records)
    first, second = out["records"]
    assert first["body"] == "가" * knowledge_mcp.BODY_BRIEF + "…" and first["body_chars"] == 1500
    assert first["id"] == "r1" and first["tags"] == ["a"]
    # a body at the cap is whole: no marker, no length
    assert second == records[1]
    assert "full=true" in out["note"] and out["note"].startswith("1 body")


def test_search_full_returns_the_daemon_answer_unchanged(monkeypatch):
    records = [{"id": "r1", "title": "t", "body": "가" * 1500}]
    out = _search(monkeypatch, records, full=True)
    assert out == {"workspace": "alpha", "records": records}


def test_search_with_only_short_bodies_adds_nothing(monkeypatch):
    records = [{"id": "r1", "title": "t", "body": "short"}]
    assert _search(monkeypatch, records) == {"workspace": "alpha", "records": records}


def test_search_brief_answer_is_smaller_than_the_full_one(monkeypatch):
    import json
    records = [{"id": f"r{i}", "title": "t", "body": "가" * 1461, "tags": [], "refs": []} for i in range(20)]
    brief = len(json.dumps(_search(monkeypatch, records), ensure_ascii=False))
    whole = len(json.dumps(_search(monkeypatch, records, full=True), ensure_ascii=False))
    assert brief < whole / 3


def test_search_tool_declares_full():
    tool = next(t for t in knowledge_mcp.TOOLS if t["name"] == "knowledge_search")
    assert tool["inputSchema"]["properties"]["full"]["type"] == "boolean"
