"""``claunch thread mute|unmute <id>`` -- turn a thread's notice cards off or on.

The shell form of the dashboard thread header's mute button and the
``thread_mute`` MCP tool (claunch-1a6ol). A muted thread's messages put up
no notice card for the person (a thread_ask question and a message naming
``@user`` still do); the thread, its list row and its unread marks stay as
they are. Inside a managed session the call is that session's, so only its
own threads are accepted; in the person's shell it is the person's.

Exit codes: ``0`` done, ``1`` refused by the daemon, ``2`` the daemon could
not be asked.
"""

from __future__ import annotations

import os
import sys

from . import daemon_client


def _cmd_mute(args) -> int:
    client, report = daemon_client.connect_with_diagnosis()
    if client is None:
        print(f"cannot ask the daemon: {daemon_client.unreachable_reason(report)}",
              file=sys.stderr)
        return 2
    verb = "mute" if args.thread_command == "mute" else "unmute"
    body = {}
    session = os.environ.get("CLAUNCH_SESSION", "")
    if session:
        body["session"] = session
    try:
        res = client.post(f"/api/threads/{args.id}/{verb}", body)
    except daemon_client.DaemonClientError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    thread = (res or {}).get("thread") or {}
    state = "muted" if thread.get("muted") else "not muted"
    print(f"{thread.get('id') or args.id}: {state}")
    return 0


def register(sub) -> None:
    p = sub.add_parser("thread", help="session threads: mute or unmute a thread's notice cards")
    tsub = p.add_subparsers(dest="thread_command", required=True)
    for verb, text in (("mute", "stop notice cards for this thread's messages"),
                       ("unmute", "notice cards for this thread's messages again")):
        c = tsub.add_parser(verb, help=text)
        c.add_argument("id", help="the thread id (th-xxxxxx)")
        c.set_defaults(func=_cmd_mute)
