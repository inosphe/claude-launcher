"""``claunch work pin|unpin|pins`` -- the work board's interest pins
(claunch-7oy1d).

The shell form of the ``work_pin`` / ``work_unpin`` / ``work_pins`` MCP
tools. Inside a managed session the call is that session's, so only its own
pins are written and removed; in the person's shell a pin names the session
with ``--session`` (or pins nothing and says so).

Exit codes: ``0`` done, ``1`` refused by the daemon, ``2`` the daemon could
not be asked or no session was named.
"""

from __future__ import annotations

import os
import sys
import urllib.parse

from . import daemon_client


def _client():
    client, report = daemon_client.connect_with_diagnosis()
    if client is None:
        print(f"cannot ask the daemon: {daemon_client.unreachable_reason(report)}",
              file=sys.stderr)
    return client


def _session(args) -> str:
    return str(getattr(args, "session", "") or os.environ.get("CLAUNCH_SESSION", "")).strip()


def _cmd_pin(args) -> int:
    session = _session(args)
    if not session:
        print("error: name the session with --session or run inside a managed session",
              file=sys.stderr)
        return 2
    client = _client()
    if client is None:
        return 2
    body = {"session": session, "issue": args.issue}
    if getattr(args, "note", None):
        body["note"] = args.note
    try:
        res = client.post("/api/work/pins", body)
    except daemon_client.DaemonClientError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    pin = (res or {}).get("pin") or {}
    note = f" -- {pin['note']}" if pin.get("note") else ""
    print(f"{pin.get('session') or session} pinned {pin.get('issue') or args.issue}{note}")
    return 0


def _cmd_unpin(args) -> int:
    session = _session(args)
    if not session:
        print("error: name the session with --session or run inside a managed session",
              file=sys.stderr)
        return 2
    client = _client()
    if client is None:
        return 2
    q = urllib.parse.urlencode({"session": session})
    try:
        res = client.request(
            "DELETE", f"/api/work/pins/{urllib.parse.quote(args.issue, safe='')}?{q}")
    except daemon_client.DaemonClientError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    if (res or {}).get("removed"):
        print(f"{session} unpinned {args.issue}")
    else:
        print(f"{session} had no pin on {args.issue}")
    return 0


def _cmd_pins(args) -> int:
    client = _client()
    if client is None:
        return 2
    session = str(getattr(args, "session", "") or os.environ.get("CLAUNCH_SESSION", "")).strip()
    q = {"session": session} if session and not getattr(args, "all", False) else {}
    suffix = ("?" + urllib.parse.urlencode(q)) if q else ""
    try:
        res = client.get(f"/api/work/pins{suffix}")
    except daemon_client.DaemonClientError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    pins = (res or {}).get("pins") or []
    if not pins:
        print("no pins")
        return 0
    for p in pins:
        note = f" -- {p['note']}" if p.get("note") else ""
        print(f"{p.get('issue')}  {p.get('session')}{note}")
    return 0


def register(sub) -> None:
    p = sub.add_parser("work", help="work board: pin a beads issue as this session's interest")
    wsub = p.add_subparsers(dest="work_command", required=True)
    pin = wsub.add_parser("pin", help="pin an issue as your interest on #/work")
    pin.add_argument("issue", help="the beads issue id")
    pin.add_argument("--note", default="", help="one line: why this issue is your interest")
    pin.add_argument("--session", default="", help="the session (default: $CLAUNCH_SESSION)")
    pin.set_defaults(func=_cmd_pin)
    unpin = wsub.add_parser("unpin", help="remove your pin on an issue")
    unpin.add_argument("issue", help="the beads issue id")
    unpin.add_argument("--session", default="", help="the session (default: $CLAUNCH_SESSION)")
    unpin.set_defaults(func=_cmd_unpin)
    pins = wsub.add_parser("pins", help="list pins")
    pins.add_argument("--session", default="", help="only this session's pins")
    pins.add_argument("--all", action="store_true", help="every session's pins")
    pins.set_defaults(func=_cmd_pins)
