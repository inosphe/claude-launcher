"""``claunch lock`` -- the locks (잠금) of the sync primitives (claunch-0fm1r.1).

A thin client over the mesh lease (``daemon/mesh_ops.LeaseRegistry``, judged
by each mesh's authority daemon):

- ``ls`` reads every mesh's locks, queues and the window holders
  (``GET /api/locks``), and warns when one key is held in two meshes at
  once -- each mesh has its own lock table, so they do not exclude each
  other;
- ``acquire`` / ``renew`` / ``release`` / ``check`` act as the calling
  session (``--session`` or ``$CLAUNCH_SESSION``), the same call as
  ``claunch mesh lease`` and the MCP ``lease`` tool;
- ``force-release`` takes a key from its holder: inside a session only the
  holder's parent may; outside one it is a person's call.

Exit codes: ``0`` done (held, queued, released, token valid), ``2`` refused
(held by somebody else, stale or invalid token), ``1`` a usage or daemon
error.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Optional
from urllib.parse import quote

from . import daemon_client, request_context


def _session(args: argparse.Namespace) -> Optional[str]:
    return getattr(args, "session", None) or request_context.getenv("CLAUNCH_SESSION")


def _left(seconds) -> str:
    if seconds is None:
        return "-"
    seconds = int(seconds)
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 5400:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


def _print(result: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    state = result.get("state") or ("ok" if result.get("ok") else "refused")
    print(f"{state}: {result.get('next') or result.get('error') or ''}".rstrip())


def _cmd_ls(args: argparse.Namespace) -> int:
    client = daemon_client.ensure_running()
    path = "/api/locks"
    if args.key:
        path += "/" + quote(args.key, safe=":@/")
    view = client.get(path)
    if args.json:
        print(json.dumps(view, ensure_ascii=False, indent=2))
        return 0
    locks = view.get("locks") or []
    if not locks:
        print("no locks")
    for row in locks:
        waiters = ",".join(w["holder"] for w in row.get("waiters") or []) or "-"
        owner = f"@{row['owner']}" if row.get("owner") else ""
        alive = {True: "alive", False: "gone", None: ""}.get(row.get("alive"), "")
        print(f"{row['key']:<36} {row['mesh']:<12} {str(row.get('holder') or '-'):<14} "
              f"{row.get('state') or '-':<8} {_left(row.get('expires_in')):>6}  "
              f"token {row.get('token') or '-'}  {row.get('on_expire') or '-'}  "
              f"queue {waiters}{('  ' + alive) if alive else ''}{('  ' + owner) if owner else ''}")
    for warning in view.get("warnings") or []:
        print(f"warning: {warning}")
    for err in view.get("errors") or []:
        print(f"warning: mesh {err['mesh']}: {err['error']}")
    holders = (view.get("window") or {}).get("holders") or []
    if holders:
        print("window holders: " + ", ".join(
            f"{h.get('session') or '?'}({h.get('cls') or '?'} {h.get('grant_id')})"
            for h in holders))
    missed = view.get("undelivered") or []
    if missed:
        print(f"undelivered notices: {len(missed)} (members on other daemons; see --json)")
    return 0


def _cmd_op(args: argparse.Namespace) -> int:
    session = _session(args)
    if not session:
        print("error: no session -- pass --session, or run inside a claunch "
              "session (where $CLAUNCH_SESSION is set)", file=sys.stderr)
        return 1
    op = args.lock_command.replace("-", "_")
    payload: dict = {"actor": session, "op": op, "key": args.key}
    if getattr(args, "ttl", None):
        payload["ttl"] = args.ttl
    if getattr(args, "note", None):
        payload["note"] = args.note
    if getattr(args, "wait", False):
        payload["wait"] = True
    if getattr(args, "wait_ttl", None):
        payload["wait_ttl"] = args.wait_ttl
    if getattr(args, "on_expire", None):
        payload["on_expire"] = args.on_expire
    if getattr(args, "token", None) is not None:
        payload["token"] = args.token
    if getattr(args, "reason", None):
        payload["reason"] = args.reason
    if getattr(args, "bind_window_grant", None):
        payload["bind"] = {"window_grant": args.bind_window_grant}
    elif getattr(args, "bind_pid", None):
        bind: dict = {"pid": args.bind_pid}
        from .daemon import window as window_mod

        start = window_mod.pid_start(args.bind_pid)
        if start is not None:
            bind["pid_start"] = str(start)
        payload["bind"] = bind
    client = daemon_client.ensure_running()
    result = client.post(f"/api/mesh/{args.mesh}/leases", payload)
    _print(result, args.json)
    if op == "check":
        return 0 if result.get("valid") else 2
    return 0 if result.get("ok") else 2


def _cmd_force(args: argparse.Namespace) -> int:
    if _session(args):
        return _cmd_op(args)
    client = daemon_client.ensure_running()
    result = client.post("/api/locks/force-release",
                         {"mesh": args.mesh, "key": args.key, "reason": args.reason or ""})
    _print(result, args.json)
    return 0 if result.get("ok") else 2


def register(sub) -> None:
    p_lock = sub.add_parser(
        "lock",
        help="locks (잠금) shared by a mesh's members: who holds, who waits",
        description="A lock is a key a mesh's authority daemon grants to one "
                    "member at a time, with a FIFO queue, a fencing token and "
                    "an expiry policy. Each mesh has its own lock table.",
    )
    lsub = p_lock.add_subparsers(dest="lock_command", required=True)

    p = lsub.add_parser("ls", help="every mesh's locks, queues and the window holders")
    p.add_argument("key", nargs="?", default="", help="only this key")
    p.add_argument("--json", action="store_true", help="print the raw reply")
    p.set_defaults(func=_cmd_ls)

    def common(p, *, session: bool = True) -> None:
        p.add_argument("mesh")
        p.add_argument("key", help="e.g. ue-heavy@<machine>, integration:<branch>, path:<file>")
        p.add_argument("--json", action="store_true", help="print the raw reply")
        if session:
            p.add_argument("--session", help="who is asking (default: $CLAUNCH_SESSION)")

    p = lsub.add_parser("acquire", help="take a key (exit 2 = held by somebody else)")
    common(p)
    p.add_argument("--ttl", type=float, default=0, help="seconds until expiry (default 900, max 3600)")
    p.add_argument("--note", default="", help="what you are doing under it")
    p.add_argument("--wait", action="store_true", help="join the queue if the key is held")
    p.add_argument("--wait-ttl", type=float, default=0, help="seconds to stay queued (max 3600)")
    p.add_argument("--on-expire", choices=["release", "stall"], default=None)
    p.add_argument("--bind-pid", type=int, default=0, help="the process doing the work")
    p.add_argument("--bind-window-grant", default="", help="a window grant doing the work")
    p.set_defaults(func=_cmd_op)

    p = lsub.add_parser("renew", help="push your lock's deadline out")
    common(p)
    p.add_argument("--ttl", type=float, default=0)
    p.add_argument("--token", type=int, default=None)
    p.set_defaults(func=_cmd_op)

    p = lsub.add_parser("release", help="give your lock back (or leave its queue)")
    common(p)
    p.add_argument("--token", type=int, default=None)
    p.set_defaults(func=_cmd_op)

    p = lsub.add_parser("check", help="is TOKEN still the key's current grant? (exit 2 = no)")
    common(p)
    p.add_argument("--token", type=int, required=True)
    p.set_defaults(func=_cmd_op)

    p = lsub.add_parser(
        "force-release",
        help="take a key from its holder (the holder's parent, or a person)",
    )
    common(p)
    p.add_argument("--reason", default="", help="why (shown to the holder)")
    p.set_defaults(func=_cmd_force)
