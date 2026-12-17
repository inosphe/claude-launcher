"""The work-board interest pin tools (claunch-7oy1d).

``work_pin`` / ``work_unpin`` / ``work_pins`` are thin doors to the daemon's
``/api/work/pins`` routes: they carry the calling session from
``$CLAUNCH_SESSION``. The store and the board's use of pins are tested in
tests/test_workboard.py.
"""

from __future__ import annotations

import argparse
import importlib

import pytest

from claude_launcher import cli, work_mcp


class FakeClient:
    def __init__(self):
        self.calls = []

    def post(self, path, body=None, **kwargs):
        self.calls.append(("POST", path, body))
        return {"pin": {"session": body["session"], "issue": body["issue"],
                        "note": body.get("note") or "", "at": 1.0}}

    def request(self, method, path, body=None, **kw):
        self.calls.append((method, path, body))
        return {"removed": method == "DELETE", "session": "s9", "issue": "c-1"}

    def get(self, path, **kw):
        self.calls.append(("GET", path, None))
        return {"pins": [{"session": "s9", "issue": "c-1", "note": "", "at": 1.0}]}


@pytest.fixture
def client(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(
        work_mcp.daemon_client, "connect_with_diagnosis", lambda: (fake, None))
    monkeypatch.setenv("CLAUNCH_SESSION", "s9")
    return fake


def test_the_tools_are_named_and_take_the_issue():
    tools = {t["name"]: t for t in work_mcp.TOOLS}
    assert set(tools) == {"work_pin", "work_unpin", "work_pins"}
    assert tools["work_pin"]["inputSchema"]["required"] == ["issue"]
    assert tools["work_unpin"]["inputSchema"]["required"] == ["issue"]
    assert set(tools["work_pins"]["inputSchema"]["properties"]) == {"session", "all"}


def test_pin_posts_as_the_calling_session(client):
    got = work_mcp.call_tool("work_pin", {"issue": "c-1", "note": "why"})
    assert client.calls == [("POST", "/api/work/pins",
                             {"session": "s9", "issue": "c-1", "note": "why"})]
    assert got["pin"]["issue"] == "c-1"


def test_unpin_deletes_only_the_calling_sessions_pin(client):
    work_mcp.call_tool("work_unpin", {"issue": "c-1"})
    assert client.calls == [("DELETE", "/api/work/pins/c-1?session=s9", None)]


def test_pins_lists_this_session_by_default_and_all_when_asked(client):
    work_mcp.call_tool("work_pins", {})
    work_mcp.call_tool("work_pins", {"all": True})
    assert client.calls == [("GET", "/api/work/pins?session=s9", None),
                            ("GET", "/api/work/pins", None)]


def test_refuses_without_a_session(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    with pytest.raises(work_mcp.WorkMcpError, match="CLAUNCH_SESSION"):
        work_mcp.call_tool("work_pin", {"issue": "c-1"})


def test_refuses_a_missing_issue(client):
    with pytest.raises(work_mcp.WorkMcpError, match="issue"):
        work_mcp.call_tool("work_pin", {"issue": "  "})
    assert client.calls == []


def test_refuses_an_unknown_tool(client):
    with pytest.raises(work_mcp.WorkMcpError, match="unknown tool"):
        work_mcp.call_tool("work_pins_x", {})


def test_the_merged_server_offers_the_tools():
    from claude_launcher import mcp_server

    names = {t["name"] for t in mcp_server.TOOLS}
    assert {"work_pin", "work_unpin", "work_pins"} <= names
    assert "'mcp-work'" in mcp_server.SERVER.instructions


def test_cli_work_pin_unpin_and_pins(monkeypatch):
    from claude_launcher import cli_work

    fake = FakeClient()
    monkeypatch.setattr(
        cli_work.daemon_client, "connect_with_diagnosis", lambda: (fake, None))
    monkeypatch.setenv("CLAUNCH_SESSION", "s9")
    parser = cli.build_parser()
    args = parser.parse_args(["work", "pin", "c-1", "--note", "why"])
    assert args.func(args) == 0
    args = parser.parse_args(["work", "unpin", "c-1"])
    assert args.func(args) == 0
    args = parser.parse_args(["work", "pins"])
    assert args.func(args) == 0
    assert fake.calls == [
        ("POST", "/api/work/pins", {"session": "s9", "issue": "c-1", "note": "why"}),
        ("DELETE", "/api/work/pins/c-1?session=s9", None),
        ("GET", "/api/work/pins?session=s9", None),
    ]


def test_cli_work_pin_needs_a_session(monkeypatch, capsys):
    from claude_launcher import cli_work

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    importlib.import_module("claude_launcher.cli_work").register(sub)
    args = parser.parse_args(["work", "pin", "c-1"])
    assert args.func(args) == 2
    assert "session" in capsys.readouterr().err
