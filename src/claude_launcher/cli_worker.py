"""``claunch worker`` -- the test worker's machine policy and settings.

    claunch worker config                     show the settings and the decision
    claunch worker config set KEY VALUE ...   change settings (validated)
    claunch worker config daemon-edit NAME on|off
    claunch worker settings [--port N]        localhost settings page

``worker run`` and ``worker add-daemon`` belong to the worker process work and
are added to this file's ``register`` by that change.
"""

from __future__ import annotations

import argparse
import json
import sys
import webbrowser

from . import worker_config as wc
from . import worker_measure as wm
from . import worker_policy as wp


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
    decision = wp.evaluate(policy, reading)
    budget = wp.resolve_budget(policy, reading.cpus)
    if args.json:
        print(json.dumps({
            "config": cfg, "decision": decision.to_dict(),
            "budget": {"total": budget.total, "sweep_width": budget.sweep_width,
                       "targeted_width": budget.targeted_width},
        }, indent=2))
        return 0
    print(f"file: {wc.path()}")
    for key in wc.POLICY_FIELDS:
        if key != "budget":
            print(f"  {key}: {cfg[key]}")
    print(f"  budget: total {budget.total}, sweep {budget.sweep_width}, "
          f"targeted {budget.targeted_width}"
          + ("" if any(cfg['budget'].values()) else " (derived)"))
    last = cfg["last_change"]
    print("  last change: " + (f"{last['by']} at {last['at']}" if last else "none"))
    for name, entry in sorted(cfg["daemons"].items()):
        print(f"  daemon {name}: remote edit {'on' if entry['remote_edit'] else 'off'}")
    print(("accepting work: " if decision.accept else "not accepting work: ") + decision.reason)
    if not decision.input_idle_signal:
        print("no input-idle signal on this platform: CPU and memory only")
    return 0


def _cmd_set(args) -> int:
    if len(args.pairs) % 2:
        print("error: expected KEY VALUE pairs", file=sys.stderr)
        return 2
    cfg = wc.load()
    new, errors = wc.apply_local_change(
        cfg, _values(zip(args.pairs[::2], args.pairs[1::2]))
    )
    if errors:
        for line in errors:
            print(f"error: {line['detail']}", file=sys.stderr)
        return 2
    wc.save(new)
    print(f"saved {wc.path()}")
    return 0


def _cmd_daemon_edit(args) -> int:
    cfg = wc.load()
    try:
        new = wc.set_remote_edit(cfg, args.name, args.state == "on")
    except KeyError:
        print(f"error: daemon {args.name!r} is not registered with this worker", file=sys.stderr)
        return 2
    wc.save(new)
    print(f"remote edit for {args.name}: {args.state}")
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
    parser = sub.add_parser("worker", help="test worker: machine policy and settings")
    inner = parser.add_subparsers(dest="worker_command", required=True)

    cfg = inner.add_parser("config", help="show or change the worker settings")
    cfg.add_argument("--json", action="store_true", help="machine-readable output")
    cfg.set_defaults(func=_cmd_show)
    cfg_sub = cfg.add_subparsers(dest="config_command")
    setp = cfg_sub.add_parser(
        "set", help="KEY VALUE ...: mode, min_idle_seconds, min_free_memory_mb, "
        "min_free_cpu_pct, cpu_count, cpu_multiplier, budget.total|sweep_width|targeted_width"
    )
    setp.add_argument("pairs", nargs="+", metavar="KEY VALUE")
    setp.set_defaults(func=_cmd_set)
    edit = cfg_sub.add_parser("daemon-edit", help="allow or refuse remote edits from a daemon")
    edit.add_argument("name")
    edit.add_argument("state", choices=("on", "off"))
    edit.set_defaults(func=_cmd_daemon_edit)

    settings = inner.add_parser("settings", help="open the localhost settings page")
    settings.add_argument("--port", type=int, default=0, help="port on 127.0.0.1 (default: any free port)")
    settings.add_argument("--no-open", action="store_true", help="print the URL only")
    settings.set_defaults(func=_cmd_settings)
