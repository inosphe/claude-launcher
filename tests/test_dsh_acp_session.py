"""The dsh-acp session driver: ACP stdio JSON-RPC against a fake server."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import textwrap

import pytest

from claude_launcher.daemon import dsh_acp_session
from claude_launcher.daemon.dsh_acp_session import (
    AcpClient,
    AcpError,
    DshAcpSession,
    acp_mcp_servers,
    format_update,
)
from claude_launcher.daemon.harness import SessionDef


FAKE_SERVER = textwrap.dedent(
    """
    import json, sys

    log_path = sys.argv[1]
    session_id = "session-test-1"
    config_options = [
        {
            "id": "model", "name": "Model", "category": "model",
            "type": "select", "currentValue": "model-a",
            "options": [
                {"value": "model-a", "name": "Model A"},
                {"value": "model-b", "name": "Model B"},
            ],
        },
        {
            "id": "reasoning_effort", "name": "Reasoning effort",
            "category": "thought_level", "type": "select",
            "currentValue": "medium",
            "options": [
                {"value": "low", "name": "low"},
                {"value": "medium", "name": "medium"},
                {"value": "high", "name": "high"},
            ],
        },
    ]

    def log(message):
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(message, ensure_ascii=False) + "\\n")

    def send(message):
        sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\\n")
        sys.stdout.flush()

    def update(payload):
        send({"jsonrpc": "2.0", "method": "session/update",
              "params": {"sessionId": session_id, "update": payload}})

    pending_permission = None
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        message = json.loads(raw)
        log(message)
        if "id" in message and "method" not in message and pending_permission is not None:
            pending_permission = message
            outcome = (message.get("result") or {}).get("outcome") or {}
            update({"sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "perm:" + str(outcome.get("outcome"))}})
            send({"jsonrpc": "2.0", "id": current_prompt_id,
                  "result": {"stopReason": "end_turn"}})
            pending_permission = None
            continue
        method = message.get("method")
        mid = message.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": 1,
                "agentCapabilities": {"sessionCapabilities": {"resume": {}}},
            }})
        elif method == "session/new":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "sessionId": session_id, "configOptions": config_options,
            }})
        elif method == "session/resume":
            session_id = message.get("params", {}).get("sessionId", session_id)
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "configOptions": config_options,
            }})
        elif method == "session/set_config_option":
            params = message.get("params") or {}
            for option in config_options:
                if option["id"] == params.get("configId"):
                    option["currentValue"] = params.get("value")
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "configOptions": config_options,
            }})
        elif method == "session/prompt":
            params = message.get("params") or {}
            prompt = params.get("prompt") or []
            text = "".join(
                str(block.get("text", "")) for block in prompt
                if isinstance(block, dict)
            )
            if text == "perm":
                current_prompt_id = mid
                pending_permission = True
                send({"jsonrpc": "2.0", "id": 900, "method": "session/request_permission",
                      "params": {"sessionId": session_id, "toolCall": {"title": "edit"},
                                 "options": [
                                     {"optionId": "allow-1", "name": "Allow once",
                                      "kind": "allow_once"},
                                     {"optionId": "reject-1", "name": "Reject",
                                      "kind": "reject_once"},
                                 ]}})
                continue
            update({"sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "echo:" + text}})
            update({"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "bash"})
            send({"jsonrpc": "2.0", "id": mid,
                  "result": {"stopReason": "end_turn"}})
        elif method == "session/cancel":
            pass
        elif method == "session/close":
            send({"jsonrpc": "2.0", "id": mid, "result": {}})
        elif mid is not None and method is not None:
            send({"jsonrpc": "2.0", "id": mid,
                  "error": {"code": -32601, "message": "unknown method"}})
    """
)


def _server(tmp_path):
    path = tmp_path / "fake_acp_server.py"
    path.write_text(FAKE_SERVER, encoding="utf-8")
    log_path = tmp_path / "acp-server.jsonl"
    return path, log_path


def _log_messages(log_path):
    if not log_path.is_file():
        return []
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_format_update_renders_agent_text_and_tools():
    assert format_update({
        "sessionUpdate": "agent_message_chunk",
        "content": {"type": "text", "text": "hello"},
    }) == "hello"
    assert format_update({
        "sessionUpdate": "tool_call", "toolCallId": "t1", "title": "read",
    }) == "\n[tool] read\n"
    assert format_update({"sessionUpdate": "usage_update", "used": 10, "size": 20}) == ""


def test_acp_mcp_servers_uses_claunch_bridge_and_session_env(monkeypatch):
    server = acp_mcp_servers({"CLAUNCH_SESSION": "s1", "CLAUNCH_PROJECT": "p"})
    assert len(server) == 1
    entry = server[0]
    assert entry["name"] == "claunch"
    assert entry["command"]
    assert isinstance(entry["args"], list)
    names = {item["name"] for item in entry["env"]}
    assert "CLAUNCH_SESSION" in names
    assert "CLAUNCH_PROJECT" in names


def test_acp_client_creates_prompts_selects_and_handles_permissions(tmp_path, home):
    server, log_path = _server(tmp_path)
    cwd = str(tmp_path)

    async def scenario():
        client = AcpClient(
            [sys.executable, str(server), str(log_path)],
            os.environ.copy(),
            cwd,
            on_permission=lambda params: {
                "outcome": "selected", "optionId": "allow-1",
            },
        )
        try:
            await client.start()
            await client.initialize()
            result = await client.new_session(cwd, [{"name": "x", "command": "y", "args": [], "env": []}])
            assert result["sessionId"] == "session-test-1"
            assert client.session_id == "session-test-1"
            assert client.select_option("model")["id"] == "model"
            assert client.select_option("effort")["id"] == "reasoning_effort"

            seen = []
            client.on_update = lambda update: seen.append(update)
            reply = await client.prompt("hello")
            assert reply["stopReason"] == "end_turn"
            assert any(
                update.get("content", {}).get("text") == "echo:hello"
                for update in seen
            )

            updated = await client.select_model("model-b")
            assert updated["configOptions"][0]["currentValue"] == "model-b"
            await client.select_effort("high")
            assert client.config_option("reasoning_effort")["currentValue"] == "high"

            await client.prompt("perm")
            assert any(
                update.get("content", {}).get("text") == "perm:selected"
                for update in seen
            )
            await client.cancel()
        finally:
            await client.aclose()

    asyncio.run(scenario())
    messages = _log_messages(log_path)
    methods = [m.get("method") for m in messages if m.get("method")]
    assert "initialize" in methods
    assert "session/new" in methods
    assert "session/prompt" in methods
    assert "session/set_config_option" in methods
    assert "session/cancel" in methods
    new_call = next(m for m in messages if m.get("method") == "session/new")
    assert new_call["params"]["mcpServers"][0]["name"] == "x"
    permission_reply = [
        m for m in messages
        if "id" in m and m.get("id") == 900 and "method" not in m
    ]
    assert permission_reply[0]["result"] == {
        "outcome": {"outcome": "selected", "optionId": "allow-1"}
    }


def test_acp_client_resume_sends_session_resume(tmp_path, home):
    server, log_path = _server(tmp_path)

    async def scenario():
        client = AcpClient(
            [sys.executable, str(server), str(log_path)],
            os.environ.copy(),
            str(tmp_path),
        )
        try:
            await client.start()
            await client.initialize()
            result = await client.resume_session("session-test-1", str(tmp_path), [])
            assert result["configOptions"]
            assert client.session_id == "session-test-1"
        finally:
            await client.aclose()

    asyncio.run(scenario())
    messages = _log_messages(log_path)
    resume = next(m for m in messages if m.get("method") == "session/resume")
    assert resume["params"]["sessionId"] == "session-test-1"


def test_acp_client_reports_a_protocol_error(tmp_path, home):
    server, log_path = _server(tmp_path)

    async def scenario():
        client = AcpClient(
            [sys.executable, str(server), str(log_path)],
            os.environ.copy(),
            str(tmp_path),
        )
        try:
            await client.start()
            await client.initialize()
            with pytest.raises(AcpError):
                await client.select_model("model-b")  # no session active yet
        finally:
            await client.aclose()

    asyncio.run(scenario())


def test_dsh_acp_session_starts_delivers_selects_and_shuts_down(tmp_path, home):
    server, log_path = _server(tmp_path)
    cwd = str(tmp_path)

    async def scenario():
        sdef = SessionDef(
            name="dshacp1", harness="dsh-acp", profile="p:dsh-acp", cwd=cwd
        )
        session = DshAcpSession(sdef, idle_threshold=60.0, scrollback=100)
        env = os.environ.copy()
        env["CLAUNCH_SESSION"] = "dshacp1"
        await session.start_async(
            [sys.executable, str(server), str(log_path)], env, cwd
        )
        try:
            assert session.sdef.conversation_id == "session-test-1"
            assert session.pid
            assert session._compute_status(60.0) != "exited"
            assert [o["id"] for o in session.config_options] == [
                "model", "reasoning_effort",
            ]
            assert await session.deliver("hello") is True
            for _ in range(100):
                if session.last_stop_reason == "end_turn":
                    break
                await asyncio.sleep(0.02)
            assert session.last_stop_reason == "end_turn"
            assert "echo:hello" in session._log_path.read_text(encoding="utf-8")
            await session.select_model("model-b")
            await session.select_effort("high")
            assert session._acp.config_option("model")["currentValue"] == "model-b"
        finally:
            await session.shutdown(grace=1.0)
        assert session.exited

    asyncio.run(scenario())


def test_dsh_acp_session_cancels_permission_by_default_and_allows_when_asked(tmp_path, home):
    server, log_path = _server(tmp_path)
    cwd = str(tmp_path)

    async def scenario():
        sdef = SessionDef(
            name="dshacp2", harness="dsh-acp", profile="p:dsh-acp", cwd=cwd
        )
        session = DshAcpSession(sdef, idle_threshold=60.0, scrollback=100)
        await session.start_async(
            [sys.executable, str(server), str(log_path)],
            os.environ.copy(),
            cwd,
        )
        try:
            assert await session.deliver("perm") is True
            for _ in range(100):
                if session.permission_requests:
                    break
                await asyncio.sleep(0.02)
            assert session.permission_requests
            assert session.permission_requests[0]["options"][0]["kind"] == "allow_once"
            for _ in range(100):
                if session.last_stop_reason == "end_turn":
                    break
                await asyncio.sleep(0.02)
            assert "perm:cancelled" in session._log_path.read_text(encoding="utf-8")
            session.permission_policy = "allow"
            session.last_stop_reason = None
            assert await session.deliver("perm") is True
            for _ in range(100):
                if session.last_stop_reason == "end_turn":
                    break
                await asyncio.sleep(0.02)
            assert "perm:selected" in session._log_path.read_text(encoding="utf-8")
        finally:
            await session.shutdown(grace=1.0)

    asyncio.run(scenario())


def test_dsh_acp_session_resumes_an_existing_conversation(tmp_path, home):
    server, log_path = _server(tmp_path)
    cwd = str(tmp_path)

    async def scenario():
        sdef = SessionDef(
            name="dshacp3", harness="dsh-acp", profile="p:dsh-acp", cwd=cwd,
            conversation_id="session-test-1",
        )
        session = DshAcpSession(sdef, idle_threshold=60.0, scrollback=100)
        await session.start_async(
            [sys.executable, str(server), str(log_path)],
            os.environ.copy(),
            cwd,
        )
        try:
            assert session.sdef.conversation_id == "session-test-1"
        finally:
            await session.shutdown(grace=1.0)

    asyncio.run(scenario())
    methods = [m.get("method") for m in _log_messages(log_path) if m.get("method")]
    assert "session/resume" in methods
    assert "session/new" not in methods


def test_acp_model_option_value_matches_grouped_route_pairs():
    from claude_launcher.daemon.dsh_acp_session import (
        effort_option_value,
        model_option_value,
    )

    models = [
        {
            "id": "model",
            "category": "model",
            "type": "select",
            "options": [
                {
                    "group": "deepseek-official",
                    "name": "DeepSeek",
                    "options": [
                        {"value": json.dumps(["deepseek-official", "deepseek-flash"])},
                    ],
                },
                {
                    "group": "claunch-profile",
                    "name": "claunch profile",
                    "options": [
                        {
                            "value": json.dumps(
                                ["claunch-profile", "accounts/fireworks/models/deepseek-v4p1-pro"]
                            ),
                            "name": "deepseek-v4p1-pro",
                        },
                    ],
                },
            ],
        },
        {
            "id": "reasoning_effort",
            "category": "thought_level",
            "type": "select",
            "options": [
                {"value": "low", "name": "low"},
                {"value": "high", "name": "high"},
            ],
        },
    ]
    value = model_option_value(
        models, "accounts/fireworks/models/deepseek-v4p1-pro"
    )
    assert json.loads(value) == [
        "claunch-profile",
        "accounts/fireworks/models/deepseek-v4p1-pro",
    ]
    assert model_option_value(models, "missing-model") is None
    assert effort_option_value(models, "high") == "high"
    assert effort_option_value(models, "max") is None


def test_dsh_acp_session_applies_initial_model_and_effort_selection(tmp_path, home, monkeypatch):
    server, log_path = _server(tmp_path)
    cwd = str(tmp_path)
    monkeypatch.setattr(
        dsh_acp_session.dsh_provider,
        "model_for_role",
        lambda sdef, role: "model-b" if role == "large" else None,
    )

    async def scenario():
        sdef = SessionDef(
            name="dshacp4",
            harness="dsh-acp",
            profile="p:dsh-acp",
            cwd=cwd,
            model="large",
            effort="high",
        )
        session = DshAcpSession(sdef, idle_threshold=60.0, scrollback=100)
        await session.start_async(
            [sys.executable, str(server), str(log_path)],
            os.environ.copy(),
            cwd,
        )
        try:
            assert session.config_options[0]["currentValue"] == "model-b"
            assert session.config_options[1]["currentValue"] == "high"
            assert session.selection_warnings == []
        finally:
            await session.shutdown(grace=1.0)

    asyncio.run(scenario())
    log = _log_messages(log_path)
    set_calls = [
        m for m in log if m.get("method") == "session/set_config_option"
    ]
    assert [c["params"]["configId"] for c in set_calls] == [
        "model", "reasoning_effort",
    ]
    assert set_calls[0]["params"]["value"] == "model-b"
    assert set_calls[1]["params"]["value"] == "high"


def test_dsh_acp_full_auto_session_approves_the_permission_ask(tmp_path, home):
    from claude_launcher import dsh_provider

    server, log_path = _server(tmp_path)
    cwd = str(tmp_path)

    async def scenario():
        sdef = SessionDef(
            name="dshacp5",
            harness="dsh-acp",
            profile="p:dsh-acp",
            cwd=cwd,
            args=(dsh_provider.FULL_ACCESS_ARG,),
        )
        session = DshAcpSession(sdef, idle_threshold=60.0, scrollback=100)
        assert session.permission_policy == "allow"
        await session.start_async(
            [sys.executable, str(server), str(log_path)],
            os.environ.copy(),
            cwd,
        )
        try:
            assert await session.deliver("perm") is True
            for _ in range(100):
                if session.last_stop_reason == "end_turn":
                    break
                await asyncio.sleep(0.02)
            assert "perm:selected" in session._log_path.read_text(encoding="utf-8")
            assert session.permission_requests
        finally:
            await session.shutdown(grace=1.0)

    asyncio.run(scenario())
