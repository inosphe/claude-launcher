"""``claunch fastsh install|uninstall|status`` -- fastsh in a Claude profile.

fastsh is an external MCP shell runner; see :mod:`claude_launcher.fastsh` for
what lands in the profile. The target profile defaults to the one this shell
runs in (``CLAUDE_CONFIG_DIR``), and is named with ``--profile`` otherwise.

  claunch fastsh install [--profile NAME] [--binary PATH] [--no-hooks] [--dry-run]
  claunch fastsh uninstall [--profile NAME] [--dry-run]
  claunch fastsh status [--profile NAME] [--json]

Exit codes: ``0`` done, ``1`` refused or fastsh executable not found.
"""

from __future__ import annotations

import argparse
import json
import sys

from . import fastsh, fsplan


def _cmd_install(args: argparse.Namespace) -> int:
    try:
        target = fastsh.resolve_profile(args.profile)
        binary = fastsh.resolve_binary(args.binary)
        if args.dry_run:
            with fsplan.dry_run() as plan:
                lines = fastsh.install(target, binary, hooks=not args.no_hooks)
            print(f"dry run: profile {target.name!r} ({target.config_dir})")
            for change in plan.changes:
                print(f"  would {change.kind}: {change.path}")
            for line in lines:
                print(f"  {line}")
            return 0
        lines = fastsh.install(target, binary, hooks=not args.no_hooks)
    except fastsh.FastshError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"profile {target.name!r} ({target.config_dir}), binary {binary}:")
    for line in lines:
        print(f"installed: {line}")
    print("note: restart active agent sessions for the fastsh MCP server and hook to be picked up")
    return 0


def _cmd_uninstall(args: argparse.Namespace) -> int:
    try:
        target = fastsh.resolve_profile(args.profile)
        if args.dry_run:
            with fsplan.dry_run() as plan:
                lines = fastsh.uninstall(target)
            print(f"dry run: profile {target.name!r} ({target.config_dir})")
            for change in plan.changes:
                print(f"  would {change.kind}: {change.path}")
            for line in lines:
                print(f"  {line}")
            return 0
        lines = fastsh.uninstall(target)
    except fastsh.FastshError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"profile {target.name!r} ({target.config_dir}):")
    if lines:
        for line in lines:
            print(f"removed: {line}")
    else:
        print("nothing installed")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    try:
        target = fastsh.resolve_profile(args.profile)
        state = fastsh.status(target)
    except fastsh.FastshError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(state, indent=2, ensure_ascii=False))
    else:
        print(f"profile {state['profile']!r} ({state['config_dir']}):")
        mcp = state["mcp"]
        if isinstance(mcp, dict):
            print(f"  mcp server: {mcp.get('command', '')} {' '.join(mcp.get('args') or [])}")
        else:
            print("  mcp server: missing")
        if state["hooks"]:
            for command in state["hooks"]:
                print(f"  hook: {command}")
        else:
            print("  hook: missing")
        print(f"  permission allow mcp__fastsh: {'present' if state['allowed'] else 'missing'}")
        print(f"  rule: {'present' if state['rule'] else 'missing'}")
    installed = bool(state["mcp"] or state["hooks"] or state["rule"])
    return 0 if installed else 1


def register(sub) -> None:
    p = sub.add_parser(
        "fastsh",
        help="register fastsh (MCP shell runner + Bash|PowerShell hook) in a Claude Code profile",
    )
    fsub = p.add_subparsers(dest="fastsh_command", required=True)

    p_install = fsub.add_parser(
        "install",
        help="write the fastsh MCP server, PreToolUse hook, allow rule and rule file",
    )
    p_install.add_argument(
        "--profile", metavar="NAME",
        help="target profile (default: the profile this shell runs in)",
    )
    p_install.add_argument(
        "--binary", metavar="PATH",
        help="fastsh executable (default: FASTSH_EXE, PATH, then "
        "%%LOCALAPPDATA%%\\fastsh\\fastsh.exe)",
    )
    p_install.add_argument(
        "--no-hooks", action="store_true",
        help="skip the PreToolUse Bash|PowerShell hook",
    )
    p_install.add_argument(
        "--dry-run", action="store_true",
        help="preview the file changes without writing them",
    )
    p_install.set_defaults(func=_cmd_install)

    p_uninstall = fsub.add_parser(
        "uninstall",
        help="remove the fastsh MCP server, hook, allow rule and rule file",
    )
    p_uninstall.add_argument(
        "--profile", metavar="NAME",
        help="target profile (default: the profile this shell runs in)",
    )
    p_uninstall.add_argument(
        "--dry-run", action="store_true",
        help="preview the file changes without writing them",
    )
    p_uninstall.set_defaults(func=_cmd_uninstall)

    p_status = fsub.add_parser(
        "status", help="show which fastsh pieces a profile holds",
    )
    p_status.add_argument(
        "--profile", metavar="NAME",
        help="target profile (default: the profile this shell runs in)",
    )
    p_status.add_argument("--json", action="store_true", help="JSON output")
    p_status.set_defaults(func=_cmd_status)
