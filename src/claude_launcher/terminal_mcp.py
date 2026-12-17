"""MCP ``terminal_*`` (claunch-supqt): a session asks the user for a remote
terminal and runs one-shot commands there. The daemon half is
``daemon/terminal_hub.py``; the CLI door is ``claunch terminal`` and the
protocol docs/remote-terminal.md."""

from __future__ import annotations

from urllib.parse import quote

from claude_launcher import request_context

from . import daemon_client, mcp_rpc

#: No server instructions: the merged text has a budget (tests/
#: test_mcp_instructions_packs.py) and these tools explain themselves. The
#: guidance is prompt pack 'mcp-terminal', named in terminal_request.

TOOLS = [
    {
        "name": "terminal_list",
        "description": (
            "List the remote terminals enrolled with the daemon (name, OS, online, whether "
            "the PC's pool worker is on a lease), your pending requests and your live "
            "grants, and your recent jobs."),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "terminal_request",
        "description": (
            "Ask the user for access to one remote terminal. The request goes to the "
            "dashboard as a notification card and to your session panel's header line; the "
            "user picks a limit (1 hour, until this session ends, or none) or rejects. The "
            "answer is typed into this terminal as a [claunch terminal] block: do not poll "
            "and do not ask again while it is pending (the same request is returned). If "
            "you already hold a grant, it is returned instead. Guidance: prompt pack "
            "'mcp-terminal' (rebrief pack=mcp-terminal)."),
        "inputSchema": {
            "type": "object",
            "required": ["terminal"],
            "properties": {
                "terminal": {"type": "string", "description": "the terminal's name or id"},
                "reason": {"type": "string",
                           "description": "what you need to run there and why; shown to the user"},
            },
        },
    },
    {
        "name": "terminal_exec",
        "description": (
            "Run one command on a remote terminal you hold a grant on. One-shot, not "
            "interactive (stdin is empty): no password prompts, editors or pagers. Waits "
            "up to 'wait' seconds (default 30, max 120): a command that ends by then "
            "returns its exit code and output; a longer one returns its job id and the "
            "output so far -- read on with terminal_output, stop it with terminal_cancel. "
            "Default shell: PowerShell on Windows, bash elsewhere. Default cwd: the remote "
            "user's home. 'pool_lease_active' / 'in_lease_slot' in the answer say the PC's "
            "pool worker is running a lease / your cwd is inside its slot directory: "
            "avoid heavy work and writes there."),
        "inputSchema": {
            "type": "object",
            "required": ["terminal", "command"],
            "properties": {
                "terminal": {"type": "string", "description": "the terminal's name or id"},
                "command": {"type": "string", "description": "the command line, in the shell's syntax"},
                "cwd": {"type": "string", "description": "the working directory on the remote PC"},
                "shell": {"type": "string",
                          "enum": ["powershell", "pwsh", "cmd", "bash", "sh", "zsh"]},
                "timeout": {"type": "integer",
                            "description": "seconds before the command is killed (default 600, max 21600)"},
                "wait": {"type": "number", "description": "seconds to wait for the end (0-120)"},
            },
        },
    },
    {
        "name": "terminal_output",
        "description": (
            "Read a job's output from 'offset' (the next_offset of the last answer), waiting "
            "up to 'wait' seconds for new output or the end."),
        "inputSchema": {
            "type": "object",
            "required": ["job_id"],
            "properties": {
                "job_id": {"type": "string"},
                "offset": {"type": "integer", "description": "byte offset to read from (default 0)"},
                "wait": {"type": "number", "description": "seconds to wait (0-120, default 0)"},
            },
        },
    },
    {
        "name": "terminal_cancel",
        "description": "Stop one of your jobs (its whole process tree on the remote PC).",
        "inputSchema": {
            "type": "object",
            "required": ["job_id"],
            "properties": {"job_id": {"type": "string"}},
        },
    },
]

TOOL_NAMES = tuple(t["name"] for t in TOOLS)


class TerminalToolError(Exception):
    pass


def _clip(value, lo: float, hi: float, default: float) -> float:
    try:
        return max(lo, min(float(value), hi))
    except (TypeError, ValueError):
        return default


def call_tool(name: str, args: dict) -> dict:
    if name not in TOOL_NAMES:
        raise TerminalToolError(f"unknown tool {name!r}")
    args = args or {}
    session = request_context.getenv("CLAUNCH_SESSION", "")
    if not session:
        raise TerminalToolError("terminal tools work inside a managed claunch session "
                                "($CLAUNCH_SESSION is not set)")
    client, why = daemon_client.connect_with_diagnosis()
    if client is None:
        raise TerminalToolError(
            f"cannot reach the claunch daemon: {daemon_client.unreachable_reason(why)}")
    if name == "terminal_list":
        return client.get(f"/api/terminal-mine?session={quote(session)}")
    if name == "terminal_request":
        return client.post("/api/terminal-requests", {
            "session": session, "terminal": str(args.get("terminal") or ""),
            "reason": str(args.get("reason") or "")})
    if name == "terminal_exec":
        wait = _clip(args.get("wait"), 0, 120, 30)
        body = {"session": session, "command": str(args.get("command") or ""),
                "cwd": args.get("cwd"), "shell": args.get("shell"),
                "timeout": args.get("timeout"), "wait": wait}
        terminal = quote(str(args.get("terminal") or ""), safe="")
        return client.request("POST", f"/api/terminals/{terminal}/exec", body, timeout=wait + 30)
    job = quote(str(args.get("job_id") or ""), safe="")
    if name == "terminal_output":
        wait = _clip(args.get("wait"), 0, 120, 0)
        offset = int(_clip(args.get("offset"), 0, 1 << 40, 0))
        return client.request(
            "GET", f"/api/terminal-jobs/{job}?session={quote(session)}&offset={offset}"
                   f"&wait={wait}&until=output", None, timeout=wait + 30)
    return client.post(f"/api/terminal-jobs/{job}/cancel", {"session": session})


SERVER = mcp_rpc.Server(
    name="claunch-terminal",
    tools=tuple(TOOLS),
    dispatch=call_tool,
    errors=(TerminalToolError, daemon_client.DaemonClientError),
)
