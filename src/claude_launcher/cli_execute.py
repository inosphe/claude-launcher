"""``claunch execute-request``: an agent asks for a person's action
(claunch-8p9oy, :mod:`claude_launcher.daemon.execute_gate`).

From a managed session's shell (``CLAUNCH_SESSION`` set) the request goes to
the daemon's execute gate and the command returns at once: the request waits,
with no deadline, for a person's answer on the web UI's notification card, and
an approved action is run by the daemon, whose result is typed into this
session's terminal as a ``[claunch execute-request <id>]`` block.

A person's own shell has nothing to ask: it runs the action directly (the
command is printed).
"""

from __future__ import annotations

import argparse
import json
import sys

from claude_launcher import request_context


def _parse_args(pairs) -> dict:
    out = {}
    for pair in pairs or []:
        key, sep, value = str(pair).partition("=")
        if not sep or not key.strip():
            raise ValueError(f"--arg takes KEY=VALUE (got {pair!r})")
        out[key.strip()] = value
    return out


def _client():
    from .daemon_client import ensure_running

    return ensure_running()


def _cmd(args: argparse.Namespace) -> int:
    from .daemon_client import DaemonClientError

    session = request_context.getenv("CLAUNCH_SESSION", "")
    if args.list:
        try:
            body = _client().get("/api/execute-requests")
        except DaemonClientError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        rows = [r for r in body.get("requests") or []
                if not session or r.get("session") == session]
        if args.json:
            print(json.dumps({"requests": rows, "actions": body.get("actions") or []},
                             ensure_ascii=False, indent=2))
            return 0
        for r in rows:
            print(f"{r.get('id')}  {r.get('status'):<9} {r.get('action')}  {r.get('command')}")
        if not rows:
            print("no execute requests")
        return 0
    if args.withdraw:
        try:
            body = _client().post(f"/api/execute-requests/{args.withdraw}/withdraw",
                                  {"session": session})
        except DaemonClientError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"withdrawn: {args.withdraw}")
        return 0
    if not args.action:
        print("error: name the action (claunch execute-request --list shows them)",
              file=sys.stderr)
        return 64
    if not session:
        print("error: execute-request is a managed session's ask for a person's action; "
              "in your own shell, run the action directly", file=sys.stderr)
        return 64
    try:
        payload = {"action": args.action, "args": _parse_args(args.arg),
                   "reason": args.reason, "request_id": args.request_id}
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 64
    try:
        body = _client().post("/api/execute-requests", payload)
    except DaemonClientError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(body, ensure_ascii=False, indent=2))
        return 0
    rec = body.get("request") or {}
    state = "already filed" if body.get("existing") else "filed"
    print(f"{state}: execute request {rec.get('id')} ({rec.get('status')})")
    print(f"command: {rec.get('command')}")
    print(body.get("note") or "")
    return 0


def register(sub) -> None:
    p = sub.add_parser(
        "execute-request",
        help="ask a person to approve an action the daemon then runs "
             "(a managed session's door to a person's action)")
    p.add_argument("action", nargs="?", default="",
                   help="the registered action, e.g. milestone.export")
    p.add_argument("--arg", action="append", default=[], metavar="KEY=VALUE",
                   help="one of the action's fields (repeat); a key the action does "
                        "not declare is refused")
    p.add_argument("--reason", default="", help="why the action is needed (shown on the card)")
    p.add_argument("--request-id", default="",
                   help="your id for this ask: asking again with it returns the same request")
    p.add_argument("--list", action="store_true",
                   help="this session's execute requests and the registered actions")
    p.add_argument("--withdraw", default="", metavar="ID",
                   help="take back a pending request of this session")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd)
