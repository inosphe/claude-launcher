"""MCP access to a session's state summary (claunch-hco3e).

``waiting_on`` declares what this session waits on, so its parent and the
session list read ``waiting`` (with the target checked by the daemon)
instead of ``stalled``. The declaration is kept by the daemon in a file and
survives a restart. ``session_state`` reads the summary back.
"""

from __future__ import annotations

import urllib.parse

from . import daemon_client, mcp_rpc
from claude_launcher import request_context


TOOLS = [
    {
        "name": "waiting_on",
        "description": (
            "Declare what this session is waiting on, as \"<kind>:<id>\" with "
            "kind one of shell, thread, session, issue, gds6, window (e.g. "
            "\"issue:claunch-abc12\", \"session:s12-w1\", \"window:<grant id>\"). "
            "While the target stands your state reads 'waiting' to your parent "
            "and the session list; when the daemon finds it gone your parent is "
            "told. An empty 'on' clears the declaration. Kept across daemon "
            "restarts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "on": {"type": "string", "description": "<kind>:<id>, or empty to clear"},
                "note": {"type": "string", "description": "one line: why"},
            },
            "required": ["on"],
        },
    },
    {
        "name": "session_state",
        "description": (
            "Read a session's state summary: state (working, job, person, asleep, "
            "waiting, holding-result, stalled, error), what it waits on and "
            "whether that target still stands. Defaults to this session."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"session": {"type": "string"}},
        },
    },
]


class SessionStateMcpError(Exception):
    pass


def _client():
    client, why = daemon_client.connect_with_diagnosis()
    if client is None:
        raise SessionStateMcpError(
            f"cannot reach the daemon: {daemon_client.unreachable_reason(why)}"
        )
    return client


def _session() -> str:
    session = request_context.getenv("CLAUNCH_SESSION")
    if not session:
        raise SessionStateMcpError(
            "no $CLAUNCH_SESSION — this tool only works inside a managed claunch session"
        )
    return session


def call_tool(name: str, args: dict) -> dict:
    if name == "waiting_on":
        session = _session()
        return _client().post(
            f"/api/sessions/{urllib.parse.quote(session, safe='')}/on",
            {"on": str(args.get("on") or ""), "note": str(args.get("note") or "")},
        )
    if name == "session_state":
        session = str(args.get("session") or "") or _session()
        return _client().get(f"/api/sessions/{urllib.parse.quote(session, safe='')}/state")
    raise SessionStateMcpError(f"unknown tool {name!r}")


SERVER = mcp_rpc.Server(
    name="claunch-session-state",
    tools=tuple(TOOLS),
    dispatch=call_tool,
    errors=(SessionStateMcpError, daemon_client.DaemonClientError),
)
