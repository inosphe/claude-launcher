"""``claunch terminal`` -- remote terminals (claunch-supqt, docs/remote-terminal.md).

On the remote PC (no session involved):

    claunch terminal add-daemon URL [--name KEY] [--no-verify-tls] [--replace]
    claunch terminal add-daemon --relay WS_URL --relay-token T --backend B [--name KEY]
    claunch terminal daemons [--json]          the daemons and the enrolment state
    claunch terminal remove-daemon KEY
    claunch terminal run [--name NAME]         enrol, heartbeat, run jobs

The person decides in the dashboard only (user decision d-approve-path): the
daemon takes an enrolment verdict or a grant decision only from a request
that carries the dashboard's login cookie. These verbs send nothing; they say
where to click ('claunch web' opens the dashboard):

    claunch terminal list [--json]             terminals, requests and grants
    claunch terminal approve|reject|revoke TERMINAL_ID     a terminal's enrolment
    claunch terminal grant REQUEST_ID --for 1h|session|forever
    claunch terminal deny REQUEST_ID
    claunch terminal revoke-grant GRANT_ID

A session (the same as the MCP terminal_* tools):

    claunch terminal request TERMINAL [--reason TEXT]
    claunch terminal exec TERMINAL [--cwd DIR] [--shell S] [--timeout SEC] [--wait SEC] -- CMD...
    claunch terminal output JOB_ID [--offset N] [--wait SEC]
    claunch terminal cancel JOB_ID
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shlex
import sys
from typing import Optional
from urllib.parse import quote, urlsplit

from . import daemon_client
from . import terminal_config as tc

EXIT_OK, EXIT_REFUSED, EXIT_NO_DAEMON = 0, 1, 2
EXPIRIES = ("1h", "session", "forever")


def _client():
    client, report = daemon_client.connect_with_diagnosis()
    if client is None:
        print(f"cannot reach the daemon: {daemon_client.unreachable_reason(report)}",
              file=sys.stderr)
    return client


#: Where each person's verb is clicked in the dashboard.
_DASHBOARD_PLACE = {
    "approve": "the Terminals page (#/terminals) or the enrolment notice card",
    "reject": "the Terminals page (#/terminals) or the enrolment notice card",
    "revoke": "the Terminals page (#/terminals)",
    "grant": "the Terminals page (#/terminals), the requesting session's terminal line, "
             "or the notice card",
    "deny": "the Terminals page (#/terminals), the requesting session's terminal line, "
            "or the notice card",
    "revoke-grant": "the Terminals page (#/terminals) or the session's terminal line",
}


def _dashboard_only(verb: str, target: str) -> int:
    """A person's verb is the dashboard's (d-approve-path): say where, send nothing.

    The daemon refuses these routes to every bearer request, so a shell --
    a session's with CLAUNCH_SESSION unset included -- cannot decide them."""
    place = _DASHBOARD_PLACE.get(verb, "the dashboard")
    print(f"'claunch terminal {verb} {target}' is decided in the dashboard only: open it "
          f"('claunch web') and use {place}. The daemon takes terminal approvals only "
          f"from the dashboard's login, never from a shell.", file=sys.stderr)
    return EXIT_REFUSED


def _session() -> Optional[str]:
    session = os.environ.get("CLAUNCH_SESSION")
    if not session:
        print("this command is a session's: run it inside a managed claunch session "
              "($CLAUNCH_SESSION is not set)", file=sys.stderr)
    return session or None


def _send(method: str, path: str, body: Optional[dict] = None, *, timeout: float = 30.0):
    client = _client()
    if client is None:
        return EXIT_NO_DAEMON, None
    try:
        return EXIT_OK, client.request(method, path, body, timeout=timeout)
    except daemon_client.DaemonClientError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED, None


def _print(doc, as_json: bool = True) -> None:
    print(json.dumps(doc, indent=2, ensure_ascii=False))


# ---- the remote PC ------------------------------------------------------ #


def _daemon_key(args) -> str:
    if args.name:
        return args.name
    if args.relay:
        return args.backend
    parts = urlsplit(args.url)
    return parts.hostname + (f"-{parts.port}" if parts.port else "") if parts.hostname else args.url


def _cmd_add_daemon(args) -> int:
    if bool(args.url) == bool(args.relay):
        print("error: give a daemon URL, or --relay with --relay-token and --backend", file=sys.stderr)
        return 2
    if args.relay and not (args.relay_token and args.backend):
        print("error: --relay needs --relay-token and --backend", file=sys.stderr)
        return 2
    if args.url and urlsplit(args.url).scheme not in ("http", "https"):
        print("error: the daemon URL must be http:// or https://", file=sys.stderr)
        return 2
    key = _daemon_key(args)
    if not tc.NAME_RE.match(key):
        print(f"error: daemon name {key!r}: use --name (1-64 of [A-Za-z0-9._-])", file=sys.stderr)
        return 2
    exists: list = []

    def change(cfg):
        if key in cfg["daemons"] and not args.replace:
            exists.append(key)
            return None
        entry: dict = {}
        if args.url:
            entry["url"] = args.url.rstrip("/")
            if args.no_verify_tls:
                entry["verify_tls"] = False
        else:
            entry["relay"] = {"url": args.relay, "token": args.relay_token, "backend": args.backend}
            if args.no_verify_tls:
                entry["relay"]["verify_tls"] = False
        cfg["daemons"][key] = entry
        return cfg

    try:
        tc.update(change)
    except tc.ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if exists:
        print(f"error: daemon {key!r} is already configured (--replace to start over)", file=sys.stderr)
        return 2
    print(f"added daemon {key}; 'claunch terminal run' registers with it and waits "
          "for a person to approve this terminal on that daemon")
    if args.no_verify_tls:
        print(f"warning: TLS certificate verification is OFF for daemon {key}", file=sys.stderr)
    return 0


def _cmd_remove_daemon(args) -> int:
    gone: list = []

    def change(cfg):
        if cfg["daemons"].pop(args.key, None) is None:
            return None
        gone.append(args.key)
        return cfg

    try:
        tc.update(change)
    except tc.ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not gone:
        print(f"error: no daemon {args.key!r} is configured", file=sys.stderr)
        return 2
    print(f"removed daemon {args.key}")
    return 0


def _cmd_daemons(args) -> int:
    try:
        cfg = tc.load()
    except tc.ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    view = tc.public(cfg)
    if args.json:
        _print(view)
        return 0
    if not view["daemons"]:
        print("no daemon configured ('claunch terminal add-daemon URL')")
        return 0
    print(f"terminal name: {tc.terminal_name(cfg)}")
    for key, entry in sorted(view["daemons"].items()):
        where = entry.get("url") or (entry.get("relay") or {}).get("url")
        print(f"  {key}: {where} -- {entry.get('status') or 'not registered'}"
              + (f" ({entry['terminal_id']})" if entry.get("terminal_id") else ""))
    return 0


def _cmd_run(args) -> int:
    from .terminal_process import TerminalProcess

    try:
        cfg = tc.load()
    except tc.ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.name:
        if not tc.NAME_RE.match(args.name):
            print("error: --name must be 1-64 of [A-Za-z0-9._-]", file=sys.stderr)
            return 2
        cfg["name"] = args.name
        tc.update(lambda c: {**c, "name": args.name})
    if not cfg["daemons"]:
        print("error: no daemon is configured: 'claunch terminal add-daemon URL' first", file=sys.stderr)
        return 2
    proc = TerminalProcess(cfg)
    print(f"terminal {proc.name}: serving {', '.join(sorted(proc.conns))} (Ctrl-C to stop)")
    try:
        asyncio.run(proc.run())
    except KeyboardInterrupt:
        print("terminal: stopped")
    return 0


# ---- the person ----------------------------------------------------------- #


def _cmd_list(args) -> int:
    code, doc = _send("GET", "/api/terminals")
    if doc is None:
        return code
    if args.json:
        _print(doc)
        return 0
    terms = {t["terminal_id"]: t for t in doc.get("terminals") or []}
    if not terms:
        print("no terminal has enrolled ('claunch terminal add-daemon' + 'run' on the remote PC)")
    for t in terms.values():
        plat = t.get("platform") or {}
        flags = [t["status"], "online" if t.get("online") else "offline"]
        if t.get("pool_lease_active"):
            flags.append("pool lease in progress")
        print(f"{t['terminal_id']}  {t['name']}  {plat.get('os', '?')}"
              f"{' (wsl)' if plat.get('wsl') else ''}  [{', '.join(flags)}]")
    for r in doc.get("requests") or []:
        if r.get("status") == "pending":
            print(f"request {r['id']}: {r['session']} asks for {r.get('terminal')}"
                  f" -- {r.get('reason') or '(no reason)'}")
    for g in doc.get("grants") or []:
        until = g.get("expires_at_iso") or ("session end" if g.get("expiry") == "session" else "no limit")
        print(f"grant {g['id']}: {g['session']} on {g.get('terminal')} until {until}")
    return 0


def _cmd_terminal_verdict(args) -> int:
    return _dashboard_only(args.terminal_command, args.terminal_id)


def _cmd_grant(args) -> int:
    return _dashboard_only("grant", f"{args.request_id} --for {args.for_}")


def _cmd_deny(args) -> int:
    return _dashboard_only("deny", args.request_id)


def _cmd_revoke_grant(args) -> int:
    return _dashboard_only("revoke-grant", args.grant_id)


# ---- a session ------------------------------------------------------------ #


def _show_job(job: dict) -> int:
    sys.stdout.write(job.get("output") or "")
    if job.get("output") and not job["output"].endswith("\n"):
        sys.stdout.write("\n")
    marks = []
    if job.get("pool_lease_active"):
        marks.append("pool lease in progress on this PC")
    if job.get("in_lease_slot"):
        marks.append("cwd is inside a pool lease slot")
    tail = f" [{'; '.join(marks)}]" if marks else ""
    if job.get("finished"):
        print(f"-- job {job['job_id']} {job['state']} exit {job.get('exit_code')}"
              + (f": {job['error']}" if job.get("error") else "") + tail, file=sys.stderr)
        return 0 if job.get("state") == "done" and job.get("exit_code") == 0 else 1
    print(f"-- job {job['job_id']} still {job['state']}; read on with "
          f"'claunch terminal output {job['job_id']} --offset {job['next_offset']} --wait 60'"
          + tail, file=sys.stderr)
    return 0


def _cmd_request(args) -> int:
    session = _session()
    if not session:
        return EXIT_REFUSED
    code, doc = _send("POST", "/api/terminal-requests",
                      {"session": session, "terminal": args.terminal, "reason": args.reason or ""})
    if doc is not None:
        _print(doc)
        if doc.get("status") == "pending":
            print("waiting for the person: the answer is typed into this terminal as a "
                  "[claunch terminal] block; do not ask again", file=sys.stderr)
    return code


def _cmd_exec(args) -> int:
    session = _session()
    if not session:
        return EXIT_REFUSED
    words = list(args.command or [])
    if words and words[0] == "--":
        words = words[1:]
    if not words:
        print("error: give the command after --", file=sys.stderr)
        return 2
    command = words[0] if len(words) == 1 else shlex.join(words)
    body = {"session": session, "command": command, "cwd": args.cwd, "shell": args.shell,
            "timeout": args.timeout, "wait": args.wait}
    code, doc = _send("POST", f"/api/terminals/{quote(args.terminal, safe='')}/exec", body,
                      timeout=(args.wait or 30) + 30)
    if doc is None:
        return code
    return _show_job(doc["job"])


def _cmd_output(args) -> int:
    session = _session()
    if not session:
        return EXIT_REFUSED
    path = (f"/api/terminal-jobs/{quote(args.job_id, safe='')}?session={quote(session)}"
            f"&offset={args.offset}&wait={args.wait}")
    code, doc = _send("GET", path, timeout=args.wait + 30)
    if doc is None:
        return code
    return _show_job(doc["job"])


def _cmd_cancel(args) -> int:
    session = _session()
    if not session:
        return EXIT_REFUSED
    code, doc = _send("POST", f"/api/terminal-jobs/{quote(args.job_id, safe='')}/cancel",
                      {"session": session})
    if doc is not None:
        _print(doc)
    return code


def register(sub) -> None:
    parser = sub.add_parser("terminal", help="remote terminals: enrol a PC, grant a session, run commands")
    inner = parser.add_subparsers(dest="terminal_command", required=True)

    add = inner.add_parser("add-daemon", help="(remote PC) connect this terminal to a daemon")
    add.add_argument("url", nargs="?")
    add.add_argument("--relay")
    add.add_argument("--relay-token")
    add.add_argument("--backend")
    add.add_argument("--name")
    add.add_argument("--no-verify-tls", action="store_true")
    add.add_argument("--replace", action="store_true")
    add.set_defaults(func=_cmd_add_daemon)
    rm = inner.add_parser("remove-daemon", help="(remote PC) forget a daemon")
    rm.add_argument("key")
    rm.set_defaults(func=_cmd_remove_daemon)
    dm = inner.add_parser("daemons", help="(remote PC) the daemons and the enrolment state")
    dm.add_argument("--json", action="store_true")
    dm.set_defaults(func=_cmd_daemons)
    run = inner.add_parser("run", help="(remote PC) enrol with the daemons and run their jobs")
    run.add_argument("--name")
    run.set_defaults(func=_cmd_run)

    ls = inner.add_parser("list", help="terminals, pending requests and live grants")
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(func=_cmd_list)
    for verb in ("approve", "reject", "revoke"):
        p = inner.add_parser(verb, help=f"(person, dashboard only) {verb} a terminal's enrolment")
        p.add_argument("terminal_id")
        p.set_defaults(func=_cmd_terminal_verdict)
    gr = inner.add_parser("grant", help="(person, dashboard only) approve a session's request for a terminal")
    gr.add_argument("request_id")
    gr.add_argument("--for", dest="for_", choices=EXPIRIES, required=True,
                    help="1h, until the session ends, or with no time limit")
    gr.set_defaults(func=_cmd_grant)
    dn = inner.add_parser("deny", help="(person, dashboard only) reject a session's request for a terminal")
    dn.add_argument("request_id")
    dn.set_defaults(func=_cmd_deny)
    rg = inner.add_parser("revoke-grant", help="(person, dashboard only) end a session's access to a terminal")
    rg.add_argument("grant_id")
    rg.set_defaults(func=_cmd_revoke_grant)

    rq = inner.add_parser("request", help="(session) ask the person for a terminal")
    rq.add_argument("terminal")
    rq.add_argument("--reason")
    rq.set_defaults(func=_cmd_request)
    ex = inner.add_parser("exec", help="(session) run one command on a granted terminal")
    ex.add_argument("terminal")
    ex.add_argument("--cwd")
    ex.add_argument("--shell")
    ex.add_argument("--timeout", type=int)
    ex.add_argument("--wait", type=float, default=30.0)
    ex.add_argument("command", nargs=argparse.REMAINDER)
    ex.set_defaults(func=_cmd_exec)
    out = inner.add_parser("output", help="(session) read a job's output on from an offset")
    out.add_argument("job_id")
    out.add_argument("--offset", type=int, default=0)
    out.add_argument("--wait", type=float, default=0.0)
    out.set_defaults(func=_cmd_output)
    cn = inner.add_parser("cancel", help="(session) stop a job")
    cn.add_argument("job_id")
    cn.set_defaults(func=_cmd_cancel)
