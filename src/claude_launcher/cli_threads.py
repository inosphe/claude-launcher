"""``claunch thread mute|unmute <id>`` -- turn a thread's notice cards off or on;
``claunch thread reporting [<session>] [--on|--off]`` -- a session's thread
reporting mode (claunch-4bm7l).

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
from urllib.parse import quote

from . import daemon_client

#: The prompt pack the thread reporting mode is 1:1 with
#: (``daemon.session_packs.THREAD_REPORTING``; not imported, the daemon
#: package is heavy for a CLI call).
THREAD_REPORTING = "thread-reporting"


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


def _state_line(name: str, state: dict) -> str:
    why = {"opening": "the opening carried the pack", "sent": "the pack was sent and is held",
           "off": "the opening's pack was turned off", "absent": "the session does not have the pack"}
    on = "on" if state.get("on") else "off"
    return f"{name}: thread reporting {on} ({why.get(state.get('why'), state.get('why'))})"


def _cmd_reporting(args) -> int:
    """The same calls the Packs pane and the detail panel's toggle make:
    ``--on`` sends the pack (typed once, held), ``--off`` is the pane's
    DELETE, no flag reads the state. One state source: session_packs."""
    name = args.session or os.environ.get("CLAUNCH_SESSION", "")
    if not name:
        print("error: no session: name one, or run this inside a managed session",
              file=sys.stderr)
        return 2
    client, report = daemon_client.connect_with_diagnosis()
    if client is None:
        print(f"cannot ask the daemon: {daemon_client.unreachable_reason(report)}",
              file=sys.stderr)
        return 2
    base = f"/api/sessions/{quote(name, safe='')}/packs"
    try:
        if args.on:
            res = client.post(base, {"pack": THREAD_REPORTING})
            if not (res or {}).get("delivered"):
                print(f"{name}: the pack was not delivered (the session did not take input); "
                      "thread reporting is unchanged", file=sys.stderr)
                print(_state_line(name, (res or {}).get("thread_reporting") or {}))
                return 1
        elif args.off:
            res = client.delete(f"{base}?pack={THREAD_REPORTING}")
        else:
            res = client.get(base)
    except daemon_client.DaemonClientError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    state = (res or {}).get("thread_reporting") or {}
    print(_state_line(name, state))
    return 0


def register(sub) -> None:
    p = sub.add_parser("thread", help="session threads: mute or unmute a thread's notice "
                                      "cards; a session's thread reporting mode")
    tsub = p.add_subparsers(dest="thread_command", required=True)
    for verb, text in (("mute", "stop notice cards for this thread's messages"),
                       ("unmute", "notice cards for this thread's messages again")):
        c = tsub.add_parser(verb, help=text)
        c.add_argument("id", help="the thread id (th-xxxxxx)")
        c.set_defaults(func=_cmd_mute)
    r = tsub.add_parser(
        "reporting",
        help="a session's thread reporting mode (the thread-reporting prompt pack): "
             "show it, or turn it on or off",
        description="On sends the thread-reporting pack (typed once and held, as the "
                    "Packs pane's send); off is the Packs pane's drop, which for a pack "
                    "the opening carried records an off mark. While on, every session "
                    "reminder carries a Thread reporting section and a long report left "
                    "only in the terminal gets one nudge.")
    r.add_argument("session", nargs="?", default="",
                   help="the session (default: $CLAUNCH_SESSION)")
    g = r.add_mutually_exclusive_group()
    g.add_argument("--on", action="store_true", help="send and hold the pack")
    g.add_argument("--off", action="store_true", help="drop the pack")
    r.set_defaults(func=_cmd_reporting)
