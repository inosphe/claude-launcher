"""MCP ``execute_request`` (claunch-8p9oy): ask a person to approve an action
the daemon then runs. The daemon half is ``daemon/execute_gate.py``; the CLI
door is ``claunch execute-request`` (``cli_execute``)."""

from __future__ import annotations

from claude_launcher import request_context

from . import daemon_client, mcp_rpc

TOOLS = [
    {
        "name": "execute_request",
        "description": (
            "Ask a person to approve an action that is a person's by policy (the "
            "permissions table denies it to an agent, e.g. milestone.export). The "
            "request goes to the user's dashboard notification channel as a card with "
            "the exact command and no deadline -- time never approves it. If a person "
            "approves, the daemon runs the command (as the person, with the arguments "
            "fixed now) and types the result into this terminal as a "
            "[claunch execute-request <id>] block: exit code, stdout/stderr head and "
            "tail (the full output in files), and each produced file's path and "
            "sha256. A rejection arrives the same way. Do not poll and do not ask "
            "again: the same action with the same args while pending, or the same "
            "request_id, returns the same request. 'args' takes only the action's "
            "fields (list=true shows the registered actions and their fields); output "
            "paths are the daemon's. withdraw=<id> takes back your pending request."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string",
                           "description": "the registered action id, e.g. milestone.export"},
                "args": {"type": "object",
                         "description": "the action's fields (milestone.export: spec, "
                                        "milestone, server, frames, drop_unincluded)"},
                "reason": {"type": "string",
                           "description": "why the action is needed; shown on the card"},
                "request_id": {"type": "string",
                               "description": "your id for this ask, to tie retries to it"},
                "list": {"type": "boolean",
                         "description": "list this session's requests and the registered "
                                        "actions instead"},
                "withdraw": {"type": "string",
                             "description": "the id of your pending request to take back"},
            },
        },
    },
]


class ExecuteRequestError(Exception):
    pass


def call_tool(name: str, args: dict) -> dict:
    if name != "execute_request":
        raise ExecuteRequestError(f"unknown tool {name!r}")
    args = args or {}
    session = request_context.getenv("CLAUNCH_SESSION", "")
    if not session:
        raise ExecuteRequestError("execute_request works inside a managed claunch session "
                                  "($CLAUNCH_SESSION is not set)")
    client, why = daemon_client.connect_with_diagnosis()
    if client is None:
        raise ExecuteRequestError(
            f"cannot reach the claunch daemon: {daemon_client.unreachable_reason(why)}")
    if args.get("list"):
        body = client.get("/api/execute-requests")
        return {"requests": [r for r in body.get("requests") or []
                             if r.get("session") == session],
                "actions": body.get("actions") or []}
    if args.get("withdraw"):
        rid = str(args["withdraw"]).strip()
        return client.post(f"/api/execute-requests/{rid}/withdraw", {"session": session})
    action = str(args.get("action") or "").strip()
    if not action:
        raise ExecuteRequestError("'action' is required (list=true shows the registered ones)")
    body = {"action": action, "args": args.get("args") or {},
            "reason": str(args.get("reason") or ""),
            "request_id": str(args.get("request_id") or "")}
    return client.post("/api/execute-requests", body)


SERVER = mcp_rpc.Server(
    name="claunch-execute-request",
    tools=tuple(TOOLS),
    dispatch=call_tool,
    errors=(ExecuteRequestError, daemon_client.DaemonClientError),
)
