"""``claunch merge-train <action>``: the merge train's shadow verdicts
(claunch-ary2g.1.2). Every argument after the command name passes through to
:mod:`claude_launcher.merge_train_cli`, and so does its exit code."""

from __future__ import annotations

import argparse
from typing import List


def _cmd_merge_train(args: argparse.Namespace) -> int:
    from .merge_train_cli import main

    rest: List[str] = list(args.merge_train_args or [])
    if rest[:1] == ["--"]:
        rest = rest[1:]
    return int(main(rest) or 0)


def register(sub) -> None:
    p = sub.add_parser(
        "merge-train",
        help="read the merge train's shadow verdicts (status, ready, events)",
        description=(
            "Read the daemon's merge train store: 'status [--json] [--repo R]' lists the "
            "candidates in queue order and recent trains, 'ready [--json]' the green run "
            "of the queue on the target's current tip (red/conflict rows stepped over, a "
            "row still waiting for a verdict stops it), 'events' the transition record. "
            "Shadow mode: "
            "verdicts are recorded only; nothing merges or notifies. Put the action first; "
            "its options follow."
        ),
    )
    p.add_argument("merge_train_args", nargs=argparse.REMAINDER,
                   help="the action and its arguments, passed through unchanged")
    p.set_defaults(func=_cmd_merge_train)
