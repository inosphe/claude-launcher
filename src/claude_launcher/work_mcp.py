"""MCP tools for the work board's interest pins (claunch-7oy1d).

A session pins a beads issue when the work it is doing belongs to that
issue's progress even though it is not its own ``sdef.issue`` -- a related
follow-up, an epic it contributes to, an issue it watches. The board
(``GET /api/workboard``, the ``#/work`` dashboard) reads the pins to put the
row first and mark it; a pin does not change ``assignee`` and does not add
an edge to the issue graph.

The tools are thin clients of ``/api/work/pins``. Every call carries
``$CLAUNCH_SESSION``: a session pins as itself, and unpins only its own pin.
"""

from __future__ import annotations

import urllib.parse

from . import daemon_client, mcp_rpc
from claude_launcher import request_context

INSTRUCTIONS = """\
Work board (work_* tools): work_pin marks your interest in a beads issue.
Guide: 'mcp-work' pack."""

TOOLS = [
    {
        "name": "work_pin",
        "description": (
            "Pin a beads issue as this session's interest on the user's work "
            "board (#/work). Use it when the work you are doing contributes "
            "to an issue's progress even though the issue is not your own "
            "sdef.issue (an epic you contribute to, a related follow-up, an "
            "issue you watch): the dashboard then sorts that issue's row "
            "first and marks the pin, and the pin itself is an event on the "
            "row. A pin is a weak relation -- it does not change assignee or "
            "the issue graph, and you may hold several (at most 50). `issue` "
            "is the beads issue id; `note` is one short line telling the user "
            "why. Calling it again for the same issue refreshes the note."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "issue": {"type": "string", "description": "the beads issue id"},
                "note": {"type": "string",
                         "description": "one line: why this issue is your interest (optional)"},
            },
            "required": ["issue"],
            "additionalProperties": False,
        },
    },
    {
        "name": "work_unpin",
        "description": (
            "Remove this session's work_pin on a beads issue. Returns "
            "`removed` (false when this session had no pin on it)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "issue": {"type": "string", "description": "the beads issue id"},
            },
            "required": ["issue"],
            "additionalProperties": False,
        },
    },
    {
        "name": "work_pins",
        "description": (
            "List the work-board interest pins: `session`, `issue`, `note` "
            "and `at`. Omit `session` for this session's pins; give `session` "
            "(or `all`: true) to read every session's pins."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {"type": "string",
                            "description": "another session's pins (default: this session)"},
                "all": {"type": "boolean",
                        "description": "every session's pins"},
            },
            "additionalProperties": False,
        },
    },
]


class WorkMcpError(Exception):
    pass


def _client():
    client, why = daemon_client.connect_with_diagnosis()
    if client is None:
        raise WorkMcpError(
            f"cannot reach the claunch daemon: {daemon_client.unreachable_reason(why)}"
        )
    return client


def _session() -> str:
    session = request_context.getenv("CLAUNCH_SESSION")
    if not session:
        raise WorkMcpError("no $CLAUNCH_SESSION -- a pin belongs to one managed session")
    return session


def call_tool(name: str, args: dict) -> dict:
    me = _session()
    c = _client()
    if name == "work_pin":
        issue = str(args.get("issue") or "").strip()
        if not issue:
            raise WorkMcpError("issue is required")
        body = {"session": me, "issue": issue}
        if args.get("note"):
            body["note"] = str(args["note"])
        return c.post("/api/work/pins", body)
    if name == "work_unpin":
        issue = str(args.get("issue") or "").strip()
        if not issue:
            raise WorkMcpError("issue is required")
        return c.request(
            "DELETE",
            f"/api/work/pins/{urllib.parse.quote(issue, safe='')}?session={urllib.parse.quote(me, safe='')}",
        )
    if name == "work_pins":
        q = {}
        if args.get("session") and not args.get("all"):
            q["session"] = str(args["session"])
        elif not args.get("all"):
            q["session"] = me
        suffix = ("?" + urllib.parse.urlencode(q)) if q else ""
        return c.get(f"/api/work/pins{suffix}")
    raise WorkMcpError(f"unknown tool {name!r}")


SERVER = mcp_rpc.Server(
    name="claunch-work",
    tools=tuple(TOOLS),
    dispatch=call_tool,
    errors=(WorkMcpError, daemon_client.DaemonClientError),
    instructions=INSTRUCTIONS,
)
