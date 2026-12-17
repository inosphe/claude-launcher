"""``claunch deploy`` -- read-only answers about what a merge needs to be served.

``claunch deploy plan`` grades the changes between the commit the daemon
booted on and the branch tip against ``.claunch/deploy.yaml``
(:mod:`claude_launcher.deploy_decl`). It reads git and ``daemon.json`` and
changes nothing: no restart, no reload, no record.

Exit codes: 0 a plan was made (the grade is in the output, not in the code --
callers that act on it import the module); 2 it could not be made (a commit or
the daemon's boot commit is unknown).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import deploy_decl


def _cmd_plan(args: argparse.Namespace) -> int:
    decl_text = None
    decl_source = None
    if args.decl is not None:
        try:
            decl_text = Path(args.decl).read_text(encoding="utf-8")
        except OSError as exc:
            print(f"cannot tell: {exc}", file=sys.stderr)
            return 2
        decl_source = str(args.decl)
    try:
        result = deploy_decl.plan(
            Path(args.repo),
            target=args.target,
            base=args.base,
            tip=args.tip,
            decl_text=decl_text,
            decl_source=decl_source,
            daemon_json=args.daemon_json,
        )
    except LookupError as exc:
        print(f"cannot tell: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result.to_json(), indent=2, ensure_ascii=False))
        return 0
    print(f"target:  {result.target}")
    print(f"base:    {result.base[:12]}")
    print(f"tip:     {result.tip[:12]}")
    print(f"declared by: {result.source}")
    if result.refused:
        print(f"refused: {result.refused}")
    width = max((len(p.grade) for p in result.paths), default=0)
    for p in result.paths:
        print(f"  {p.grade:<{width}}  {p.status}  {p.path}  ({p.why})")
    if not result.paths:
        print("  (no changed paths)")
    print(f"grade:   {result.grade}")
    return 0


def register(sub) -> None:
    p = sub.add_parser(
        "deploy",
        help="what a merge needs to be served (restart | reload | none), read-only",
        description=(
            "Read-only answers from the repository's .claunch/deploy.yaml. "
            "Nothing is restarted or reloaded."
        ),
    )
    dsub = p.add_subparsers(dest="deploy_command", metavar="<command>")
    dsub.required = True
    plan = dsub.add_parser(
        "plan",
        help="grade the changes from the daemon's boot commit to the branch tip",
        description=(
            "Grade every path changed between BASE (default: the commit the "
            "running daemon booted on, daemon.json code.head) and TIP "
            "(default: the target's branch) against .claunch/deploy.yaml as "
            "it stands in TIP. A path takes the highest grade of the rules "
            "that match it, or the target's default; the plan takes the "
            "highest grade of its paths. No declaration, or one that is not "
            "fully understood, grades every path restart. Exit 0 = a plan, "
            "2 = cannot tell."
        ),
    )
    plan.add_argument("--repo", default=".", help="a checkout of the repository (default: .)")
    plan.add_argument("--target", default="daemon", help="the declared target (default: daemon)")
    plan.add_argument("--base", default=None, help="the served commit (default: daemon.json code.head)")
    plan.add_argument("--tip", default=None, help="the commit to serve (default: the target's branch)")
    plan.add_argument("--decl", default=None,
                      help="judge with this declaration file instead of TIP's")
    plan.add_argument("--daemon-json", type=Path, default=None,
                      help="override the daemon.json location")
    plan.add_argument("--json", action="store_true", help="print the plan as JSON")
    plan.set_defaults(func=_cmd_plan)
