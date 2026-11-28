"""MCP access to waiting for the daemon to restart (claunch-2ybw3.4).

A session that knows a restart is coming (it asked for one through its
workflow, or the user said so) has had two ways to find out that it happened:
poll the daemon, or end its turn and be typed into by the resume nudge. Both
spend turns. This tool is one call that returns when a *different* daemon
answers, or says it did not at the timeout.

It only waits. Restarting and stopping the daemon are the user's commands
(AGENTS.md), and nothing here starts either.

How it knows: ``/api/health`` carries ``boot_id``, a value each daemon start
draws anew. The call registers with the daemon first
(``POST /api/sessions/<name>/restart-wait``, :mod:`.daemon.restart_wait`),
which answers the current ``boot_id``, the timeout to use
(``daemon.restart_wait_timeout`` unless the call names one) and whether the
call can outlive a restart at all. This process is a child of the harness, so
it lives through a restart only when the session's PTY is held by the PTY
host; when it is not, the tool says so at once instead of waiting for a
restart that would end it. The registration is also what keeps the next
daemon's resume nudge from typing the restart into a session that is about to
read it as this call's result.

While it waits it sends ``notifications/progress``: Claude Code ends a stdio
tool call that has sent no response and no progress for 1800 seconds
(``CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT``), which is this tool's default timeout.
"""

from __future__ import annotations

import json
import math
import time
import urllib.error
import urllib.request
from numbers import Real
from typing import Optional

from . import daemon_client, mcp_rpc
from .daemon import runtime_state
from claude_launcher import request_context

TOOL = "await_daemon_restart"

MIN_TIMEOUT = 30
MAX_TIMEOUT = 86400

#: Seconds between two looks at the daemon.
POLL = 5.0
#: Seconds between two progress notifications: far inside the host's 1800 s
#: idle limit, and rare enough to be no traffic.
PROGRESS_EVERY = 60.0
#: Timeout of one health probe. Longer than the CLI's one second: a miss here
#: only costs one poll, and a daemon restoring its sessions answers slowly.
PROBE_TIMEOUT = 3.0


TOOLS = [
    {
        "name": TOOL,
        "description": (
            "Wait until the claunch daemon has restarted, then return. It "
            "only waits: restarting or stopping the daemon is the user's "
            "command and this tool starts neither. Returns `restarted: true` "
            "with the new daemon's `boot_id` and start time once a different "
            "daemon answers and has finished restoring its sessions, or "
            "`restarted: false` with `reason: \"timeout\"` when none did "
            "within the timeout. `timeout` is 30 to 86400 seconds; omit it "
            "to use the configured default (daemon.restart_wait_timeout, "
            "1800). A session whose process a restart would end gets "
            "`supported: false` with the reason at once, without waiting: "
            "there the restart reaches the session as the daemon's resume "
            "notice instead. A session that waits here is not sent that "
            "notice. Use it when you know a restart is coming and have "
            "nothing to do until it has happened; do not call it to find out "
            "whether one is planned."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "timeout": {
                    "type": "number",
                    "minimum": MIN_TIMEOUT,
                    "maximum": MAX_TIMEOUT,
                    "description": (
                        "How long to wait, in seconds. Omit for the "
                        "configured default."
                    ),
                }
            },
            "additionalProperties": False,
        },
    },
]


class RestartWaitMcpError(Exception):
    pass


def _timeout(args: dict) -> Optional[float]:
    value = args.get("timeout")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, Real) or not math.isfinite(value):
        raise RestartWaitMcpError(
            f"timeout must be a finite number from {MIN_TIMEOUT} to {MAX_TIMEOUT}"
        )
    value = float(value)
    if not MIN_TIMEOUT <= value <= MAX_TIMEOUT:
        raise RestartWaitMcpError(
            f"timeout must be from {MIN_TIMEOUT} to {MAX_TIMEOUT} seconds inclusive"
        )
    return value


def _session() -> str:
    session = request_context.getenv("CLAUNCH_SESSION")
    if not session:
        raise RestartWaitMcpError(
            "no $CLAUNCH_SESSION — only a managed session can wait for its daemon"
        )
    return session


def _probe() -> Optional[dict]:
    """What ``/api/health`` says right now, or None when no daemon is serving.

    A daemon that is going down answers 503 (``status: stopping``); that and
    every transport failure read as None. The address is read from the
    daemon's announcement each time, because the next daemon writes a new one.
    """
    doc = runtime_state.read_daemon_json()
    if not doc:
        return None
    try:
        url = daemon_client._base_url(doc) + "/api/health"
        with urllib.request.urlopen(urllib.request.Request(url), timeout=PROBE_TIMEOUT) as resp:
            if resp.status != 200:
                return None
            health = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None
    if not isinstance(health, dict) or health.get("status") != "ok":
        return None
    return health


def _register(session: str, timeout: Optional[float]) -> Optional[dict]:
    """The daemon's answer to this wait, or None when no daemon answers.

    No daemon is not a failure here: a session may call this exactly because
    the daemon is already down, and then the wait is for it to come back.
    """
    client = daemon_client.connect()
    if client is None:
        return None
    body = {} if timeout is None else {"timeout": timeout}
    try:
        return client.post(f"/api/sessions/{session}/restart-wait", body)
    except daemon_client.DaemonClientError as exc:
        if getattr(exc, "status", None) is None:
            return None  # it stopped answering between the probe and the post
        raise


def _clear(session: str) -> None:
    """Best effort: tell the daemon this wait is over without a restart."""
    try:
        client = daemon_client.connect()
        if client is not None:
            client.delete(f"/api/sessions/{session}/restart-wait")
    except daemon_client.DaemonClientError:
        pass


def _ready(health: dict) -> bool:
    boot = health.get("boot")
    return not isinstance(boot, dict) or boot.get("phase", "ready") == "ready"


def call_tool(name: str, args: dict) -> dict:
    if name != TOOL:
        raise RestartWaitMcpError(f"unknown tool {name!r}")
    asked = _timeout(args)
    session = _session()
    if request_context.mode() == request_context.DAEMON and request_context.in_call_scope():
        # On the HTTP transport (claunch-2tt2r.2) this call runs inside the
        # daemon it would wait out: the restart ends the call with the daemon,
        # so say so now instead of registering a wait nothing can finish.
        # The call scope is what says the daemon is running *this* call -- the
        # MCP endpoint enters it around every call it serves
        # (daemon/mcp_endpoint.execute). Daemon mode alone is a property of the
        # process, and one it keeps: a test that boots ``daemon.__main__.main``
        # in-process leaves it set (claunch-trh9f.16.2), and any other caller in
        # that process is not a call the restart would end.
        return {
            "restarted": False,
            "supported": False,
            "reason": ("this session reaches MCP over HTTP (daemon.mcp_transport: http): the "
                       "call runs in the daemon and ends when it stops. End the turn instead; "
                       "after the restart the resume nudge says so"),
            "boot_id": None,
            "waited_seconds": 0.0,
        }
    registered = _register(session, asked)
    if registered is not None and registered.get("supported") is False:
        return {
            "restarted": False,
            "supported": False,
            "reason": registered.get("reason") or "this session's process does not outlive a restart",
            "boot_id": registered.get("boot_id"),
            "waited_seconds": 0.0,
        }
    if registered is None:
        # Nothing to compare against, so any serving daemon is the answer.
        before = None
        timeout = asked if asked is not None else _default_timeout()
    else:
        before = registered.get("boot_id")
        timeout = float(registered.get("timeout") or asked or _default_timeout())

    cancel = mcp_rpc.cancel_event()
    started = time.monotonic()
    last_progress = started
    seen: Optional[dict] = None  # the new daemon, once it has answered
    cancelled = False
    while True:
        elapsed = time.monotonic() - started
        health = _probe()
        if health is not None and (before is None or health.get("boot_id") != before):
            seen = health
            if _ready(health):
                break
        if elapsed >= timeout:
            break
        if cancel.wait(min(POLL, timeout - elapsed)):
            cancelled = True
            break
        now = time.monotonic()
        if now - last_progress >= PROGRESS_EVERY:
            last_progress = now
            mcp_rpc.progress(
                round(now - started), timeout,
                "the daemon has restarted and is restoring its sessions" if seen
                else "waiting for the daemon to restart",
            )

    waited = round(time.monotonic() - started, 3)
    if seen is not None:
        result = {
            "restarted": True,
            "boot_id_before": before,
            "boot_id": seen.get("boot_id"),
            "started_at": seen.get("started_at"),
            "boot": seen.get("boot"),
            "waited_seconds": waited,
            "timeout_seconds": timeout,
        }
        if before is None:
            result["note"] = (
                "no daemon was answering when this call began, so there was no "
                "boot_id to compare against; a daemon is serving now"
            )
        return result
    if registered is not None:
        _clear(session)
    result = {
        "restarted": False,
        "reason": "cancelled" if cancelled else "timeout",
        "boot_id": before,
        "daemon": "serving" if health is not None else "not answering",
        "waited_seconds": waited,
        "timeout_seconds": timeout,
    }
    if cancelled:
        result["cancelled"] = True
    return result


def _default_timeout() -> float:
    from .daemon import restart_wait

    return restart_wait.default_timeout()


SERVER = mcp_rpc.Server(
    name="claunch-restart-wait",
    tools=tuple(TOOLS),
    dispatch=call_tool,
    errors=(RestartWaitMcpError, daemon_client.DaemonClientError),
)
