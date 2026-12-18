"""``claunch worker`` -- the test worker's machine policy and settings.

    claunch worker config                     show the settings and the decision
    claunch worker config set KEY VALUE ...   change settings (validated)
    claunch worker config daemon-edit NAME on|off
    claunch worker config daemon-verify-tls NAME on|off
    claunch worker settings [--port N]        localhost settings page
    claunch worker run [--name NAME]          serve the configured daemons
    claunch worker add-daemon URL [--name KEY]
    claunch worker add-daemon --relay WS_URL --relay-token T --backend B [--name KEY]
    (add --no-verify-tls to either form to skip TLS certificate verification)
    claunch worker daemons [--json]           the daemons and their state
    claunch worker remove-daemon KEY
    claunch worker workspace add NAME PATH [--clone URL] [--setup CMD] [--python P]
    claunch worker workspace list | remove NAME

Every write goes through ``worker_config.update`` (a lock and a fresh read),
so a running ``worker run`` and these commands never undo each other's
changes. The protocol and the process are docs/test-worker-pool.md and
``worker_process``.
"""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
import webbrowser
from pathlib import Path
from urllib.parse import urlsplit

from . import worker_config as wc
from . import worker_measure as wm
from . import worker_policy as wp
from . import worker_status as ws


def _parse_value(text: str):
    """JSON when it parses (numbers, null, true), the bare text otherwise
    (mode names)."""
    try:
        return json.loads(text)
    except ValueError:
        return text


def _values(pairs) -> dict:
    values: dict = {}
    for key, raw in pairs:
        if key.startswith("budget."):
            values.setdefault("budget", {})[key.split(".", 1)[1]] = _parse_value(raw)
        else:
            values[key] = _parse_value(raw)
    return values


def _cmd_show(args) -> int:
    cfg = wc.load()
    reading = wm.measure(interval=0.3)
    policy = wc.to_policy(cfg)
    running = ws.fresh()
    if running and isinstance(running.get("decision"), dict):
        # The running worker knows its own leases and load (worker_status).
        decision = _Decision(running["decision"])
    else:
        decision = wp.evaluate(policy, reading)
    budget = wp.resolve_budget(policy, reading.cpus)
    if args.json:
        print(json.dumps({
            "config": wc.public(cfg), "decision": decision.to_dict(),
            "worker": {"running": bool(running), **({"pid": running.get("pid"),
                       "active_workers": running.get("active_workers"),
                       "leases": running.get("leases")} if running else {})},
            "budget": {"total": budget.total, "sweep_width": budget.sweep_width,
                       "targeted_width": budget.targeted_width},
        }, indent=2))
        return 0
    print(f"file: {wc.path()}")
    for key in wc.POLICY_FIELDS:
        if key != "budget":
            print(f"  {key}: {cfg[key]}")
        if key == "uv_system_certs":
            print("    (a UV_SYSTEM_CERTS already in the worker's environment takes precedence)")
    print(f"  budget: total {budget.total}, sweep {budget.sweep_width}, "
          f"targeted {budget.targeted_width}"
          + ("" if any(cfg['budget'].values()) else " (derived)"))
    last = cfg["last_change"]
    print("  last change: " + (f"{last['by']} at {last['at']}" if last else "none"))
    for name, entry in sorted(cfg["daemons"].items()):
        print(f"  daemon {name}: remote edit {'on' if entry['remote_edit'] else 'off'}")
    print(("accepting work: " if decision.accept else "not accepting work: ") + decision.reason)
    if running:
        print(f"worker run: pid {running.get('pid')}, {running.get('active_workers') or 0} "
              f"of {budget.total} workers in use, {len(running.get('leases') or [])} lease(s)")
    else:
        print("worker run: not running (this decision leaves out the worker's own leases)")
    if not decision.input_idle_signal:
        print("no input-idle signal on this platform: CPU and memory only")
    return 0


class _Decision:
    """A decision read back from the status file."""

    def __init__(self, doc: dict) -> None:
        self._doc = doc
        self.accept = bool(doc.get("accept"))
        self.reason = str(doc.get("reason") or "")
        self.input_idle_signal = bool(doc.get("input_idle_signal", True))

    def to_dict(self) -> dict:
        return dict(self._doc)


def _cmd_set(args) -> int:
    if len(args.pairs) % 2:
        print("error: expected KEY VALUE pairs", file=sys.stderr)
        return 2
    errors: list = []
    values = _values(zip(args.pairs[::2], args.pairs[1::2]))

    def change(cfg):
        new, refused = wc.apply_local_change(cfg, values)
        errors.extend(refused)
        return None if refused else new

    wc.update(change)
    if errors:
        for line in errors:
            print(f"error: {line['detail']}", file=sys.stderr)
        return 2
    print(f"saved {wc.path()}")
    return 0


def _cmd_daemon_edit(args) -> int:
    missing: list = []

    def change(cfg):
        try:
            return wc.set_remote_edit(cfg, args.name, args.state == "on")
        except KeyError:
            missing.append(args.name)
            return None

    wc.update(change)
    if missing:
        print(f"error: daemon {args.name!r} is not registered with this worker", file=sys.stderr)
        return 2
    print(f"remote edit for {args.name}: {args.state}")
    return 0


def _cmd_daemon_verify_tls(args) -> int:
    missing: list = []

    def change(cfg):
        try:
            return wc.set_verify_tls(cfg, args.name, args.state == "on")
        except KeyError:
            missing.append(args.name)
            return None

    try:
        wc.update(change)
    except wc.ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if missing:
        print(f"error: daemon {args.name!r} is not registered with this worker", file=sys.stderr)
        return 2
    print(f"TLS certificate verification for {args.name}: {args.state}")
    return 0


# ------------------------------------------------------------ daemons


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
    if not wc.NAME_RE.match(key):
        print(f"error: daemon name {key!r}: use --name (1-64 of [A-Za-z0-9._-])", file=sys.stderr)
        return 2
    exists: list = []

    def change(cfg):
        if key in cfg["daemons"] and not args.replace:
            exists.append(key)
            return None
        entry = {"remote_edit": cfg["daemons"].get(key, {}).get("remote_edit", True)}
        if args.url:
            entry["url"] = args.url.rstrip("/")
        else:
            entry["relay"] = {"url": args.relay, "token": args.relay_token, "backend": args.backend}
        if args.no_verify_tls:
            # The field the transport reads: relay.verify_tls on a relay entry,
            # verify_tls on a LAN entry (worker_config.effective_verify_tls).
            if args.url:
                entry["verify_tls"] = False
            else:
                entry["relay"]["verify_tls"] = False
        cfg["daemons"][key] = entry
        return cfg

    try:
        wc.update(change)
    except wc.ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if exists:
        print(f"error: daemon {key!r} is already configured (--replace to start over)", file=sys.stderr)
        return 2
    print(f"added daemon {key}; 'claunch worker run' registers with it and waits "
          "for a person to approve this worker on that daemon")
    if args.no_verify_tls:
        print(f"warning: TLS certificate verification is OFF for daemon {key}; "
              "a man-in-the-middle can impersonate the daemon "
              f"(re-enable: claunch worker config daemon-verify-tls {key} on)", file=sys.stderr)
    return 0


def _cmd_remove_daemon(args) -> int:
    missing: list = []

    def change(cfg):
        if args.name not in cfg["daemons"]:
            missing.append(args.name)
            return None
        del cfg["daemons"][args.name]
        return cfg

    wc.update(change)
    if missing:
        print(f"error: daemon {args.name!r} is not configured", file=sys.stderr)
        return 2
    print(f"removed daemon {args.name}")
    return 0


def _cmd_daemons(args) -> int:
    cfg = wc.public(wc.load())
    running = ws.fresh() or {}
    live = running.get("daemons") or {}
    rows = []
    for key, entry in sorted(cfg["daemons"].items()):
        where = entry.get("url") or (
            f"relay {entry['relay'].get('url')} -> {entry['relay'].get('backend')}"
            if isinstance(entry.get("relay"), dict) else "(no connection)")
        state = live.get(key) or {}
        rows.append({"name": key, "address": where,
                     "status": state.get("status") or entry.get("status") or "new",
                     "error": state.get("error"), "worker_id": entry.get("worker_id"),
                     "remote_edit": entry.get("remote_edit", True),
                     "verify_tls": wc.effective_verify_tls(entry)})
    if args.json:
        print(json.dumps({"running": bool(running), "daemons": rows}, indent=2))
        return 0
    if not rows:
        print("no daemons; add one with 'claunch worker add-daemon <url>'")
    for row in rows:
        line = f"{row['name']}: {row['address']}  {row['status']}"
        if not row["verify_tls"]:
            line += "  TLS NOT VERIFIED"
        if row["error"]:
            line += f"  ({row['error']})"
        print(line)
    if rows and not running:
        print("(worker run is not running: states are as last saved)")
    return 0


# --------------------------------------------------------- workspaces


def _cmd_workspace_add(args) -> int:
    path = Path(args.path).expanduser().resolve()
    if not path.exists():
        if not args.clone:
            print(f"error: {path} does not exist; give --clone URL to clone it", file=sys.stderr)
            return 2
        done = subprocess.run(["git", "clone", args.clone, str(path)])
        if done.returncode != 0:
            print(f"error: git clone {args.clone} failed", file=sys.stderr)
            return 2
    if not (path / ".git").exists():
        print(f"error: {path} is not a git clone", file=sys.stderr)
        return 2
    entry = {"path": str(path)}
    if args.clone:
        entry["clone_url"] = args.clone
    if args.setup:
        entry["setup"] = shlex.split(args.setup)
    if args.python:
        entry["python"] = args.python
    if args.remote:
        entry["remote"] = args.remote
    try:
        entry = wc.validate_workspace(args.name, entry)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    def change(cfg):
        cfg["workspaces"][args.name] = entry
        return cfg

    wc.update(change)
    print(f"workspace {args.name}: {path}")
    return 0


def _cmd_workspace_list(args) -> int:
    cfg = wc.load()
    if args.json:
        print(json.dumps(cfg["workspaces"], indent=2))
        return 0
    if not cfg["workspaces"]:
        print("no workspaces; add one with 'claunch worker workspace add NAME PATH'")
    for name, entry in sorted(cfg["workspaces"].items()):
        extra = f"  setup: {' '.join(entry['setup'])}" if entry.get("setup") else ""
        print(f"{name}: {entry['path']}{extra}")
    return 0


def _cmd_workspace_remove(args) -> int:
    missing: list = []

    def change(cfg):
        if args.name not in cfg["workspaces"]:
            missing.append(args.name)
            return None
        del cfg["workspaces"][args.name]
        return cfg

    wc.update(change)
    if missing:
        print(f"error: workspace {args.name!r} is not configured", file=sys.stderr)
        return 2
    print(f"removed workspace {args.name}")
    from . import worker_slots

    count = worker_slots.remove_workspace(
        args.name, lambda line: print(f"warning: {line}", file=sys.stderr))
    if count:
        print(f"removed {count} checkout slot(s) of workspace {args.name}")
    return 0


# ---------------------------------------------------------------- run


def _cmd_run(args) -> int:
    import asyncio
    import logging
    import signal

    from . import worker_process, worker_stop_reason

    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO),
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if args.name:
        if not wc.NAME_RE.match(args.name):
            print("error: --name: 1-64 of [A-Za-z0-9._-]", file=sys.stderr)
            return 2

        def change(cfg):
            cfg["name"] = args.name
            return cfg
        wc.update(change)
    cfg = wc.load()
    name = wc.worker_name(cfg)
    if not any(e.get("url") or e.get("relay") for e in cfg["daemons"].values()):
        print("error: no daemons configured; 'claunch worker add-daemon <url>' first", file=sys.stderr)
        return 2
    proc = worker_process.WorkerProcess(name)
    reasons = worker_stop_reason.StopReasons()
    # Kept referenced: ctypes frees a callback that nothing holds.
    console_handler = worker_stop_reason.install_console_handler(reasons)

    def stop_on(sig) -> None:
        reasons.signal(sig)
        proc.stop()

    async def main() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop_on, sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass  # Windows: KeyboardInterrupt below
        await proc.run()

    print(f"worker {name}: serving {len(cfg['daemons'])} daemon(s); Ctrl-C to stop", flush=True)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        reasons.keyboard_interrupt()
    del console_handler
    logging.getLogger("claude_launcher.worker.stop").warning(
        "worker %s exiting: %s", name, reasons.summary())
    return 0


def _cmd_settings(args) -> int:
    from . import worker_settings

    server = worker_settings.make_server(port=args.port)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"worker settings: {url}  (Ctrl-C to stop)", flush=True)
    if not args.no_open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def register(sub) -> None:
    parser = sub.add_parser("worker", help="test worker: daemons, workspaces, policy, run")
    inner = parser.add_subparsers(dest="worker_command", required=True)

    cfg = inner.add_parser("config", help="show or change the worker settings")
    cfg.add_argument("--json", action="store_true", help="machine-readable output")
    cfg.set_defaults(func=_cmd_show)
    cfg_sub = cfg.add_subparsers(dest="config_command")
    setp = cfg_sub.add_parser(
        "set", help="KEY VALUE ...: mode, min_idle_seconds, min_free_memory_mb, "
        "min_free_cpu_pct, min_free_disk_mb, slot_idle_days, cpu_count, cpu_multiplier, uv_system_certs (true|false), "
        "allow_commands (true|false: whether this worker runs commands that are not pytest), "
        "budget.total|sweep_width|targeted_width"
    )
    setp.add_argument("pairs", nargs="+", metavar="KEY VALUE")
    setp.set_defaults(func=_cmd_set)
    edit = cfg_sub.add_parser("daemon-edit", help="allow or refuse remote edits from a daemon")
    edit.add_argument("name")
    edit.add_argument("state", choices=("on", "off"))
    edit.set_defaults(func=_cmd_daemon_edit)
    tls = cfg_sub.add_parser("daemon-verify-tls", help="verify or skip a daemon's TLS certificate (local only)")
    tls.add_argument("name")
    tls.add_argument("state", choices=("on", "off"))
    tls.set_defaults(func=_cmd_daemon_verify_tls)

    settings = inner.add_parser("settings", help="open the localhost settings page")
    settings.add_argument("--port", type=int, default=0, help="port on 127.0.0.1 (default: any free port)")
    settings.add_argument("--no-open", action="store_true", help="print the URL only")
    settings.set_defaults(func=_cmd_settings)

    run = inner.add_parser("run", help="serve the configured daemons: register, heartbeat, run leases")
    run.add_argument("--name", help="this worker's name on the daemons (saved; default: the host name)")
    run.add_argument("--log-level", default="info", help="debug, info, warning (default info)")
    run.set_defaults(func=_cmd_run)

    add = inner.add_parser("add-daemon", help="connect this worker to a daemon (LAN URL or relay)")
    add.add_argument("url", nargs="?", help="the daemon's address, http(s)://host:port")
    add.add_argument("--name", help="what this worker calls the daemon (default: from the address)")
    add.add_argument("--relay", help="relay WebSocket URL (instead of a LAN URL)")
    add.add_argument("--relay-token", help="the relay's backend token")
    add.add_argument("--backend", help="the daemon's backend name on the relay")
    add.add_argument("--no-verify-tls", action="store_true",
                     help="do not verify the daemon's TLS certificate (self-signed relay or LAN https); "
                          "a man-in-the-middle can then impersonate the daemon")
    add.add_argument("--replace", action="store_true", help="replace an existing entry (registers again)")
    add.set_defaults(func=_cmd_add_daemon)

    lst = inner.add_parser("daemons", help="list the daemons and their connection state")
    lst.add_argument("--json", action="store_true")
    lst.set_defaults(func=_cmd_daemons)

    rm = inner.add_parser("remove-daemon", help="disconnect this worker from a daemon")
    rm.add_argument("name")
    rm.set_defaults(func=_cmd_remove_daemon)

    wsp = inner.add_parser("workspace", help="workspace name -> local clone")
    wsp_sub = wsp.add_subparsers(dest="workspace_command", required=True)
    wadd = wsp_sub.add_parser("add", help="NAME PATH: the clone leases of NAME run in")
    wadd.add_argument("name")
    wadd.add_argument("path")
    wadd.add_argument("--clone", help="clone this URL into PATH when it does not exist")
    wadd.add_argument("--setup", help="the command that prepares a checkout (default: uv sync [--extra test])")
    wadd.add_argument("--python", help="interpreter for pytest (default: the checkout's .venv)")
    wadd.add_argument("--remote", help="the git remote to fetch from (default: origin)")
    wadd.set_defaults(func=_cmd_workspace_add)
    wls = wsp_sub.add_parser("list", help="the configured workspaces")
    wls.add_argument("--json", action="store_true")
    wls.set_defaults(func=_cmd_workspace_list)
    wrm = wsp_sub.add_parser("remove", help="forget a workspace (the clone stays)")
    wrm.add_argument("name")
    wrm.set_defaults(func=_cmd_workspace_remove)
