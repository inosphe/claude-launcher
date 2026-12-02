#!/usr/bin/env python3
"""Price the queues view's lane ordering at this fleet's size (claunch-udhfx).

The warmed ``/api/beads/queues`` build was ~0.96 s on the live daemon, and
stack sampling put 36 of 42 in-build samples on one line of
``Board.queues_view``: ``if s.sdef.name not in names`` -- a list membership
scan once per board member, then the same scan again per active row. The
claunch board carries 6,602 sessions.

This measures :func:`beads.lane_names` (the set-based version the view now
calls) against the list scan it replaced, on the same inputs, so the change
can be re-checked without the daemon:

    uv run --no-sync python tools/queues_build_bench.py
    uv run --no-sync python tools/queues_build_bench.py --members 8000 --rows 2000
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from claude_launcher.daemon.beads import lane_names  # noqa: E402


class _Sdef:
    __slots__ = ("name",)

    def __init__(self, name: str) -> None:
        self.name = name


class _Member:
    """What ``lane_names`` asks a member for: its definition's name."""

    __slots__ = ("sdef",)

    def __init__(self, name: str) -> None:
        self.sdef = _Sdef(name)


def _old_scan(members, active):
    """The list membership scan ``lane_names`` replaced, kept for the ratio."""
    names: list[str] = []
    for s in members:
        if s.sdef.name not in names:
            names.append(s.sdef.name)
    others = sorted({
        str(r.get("assignee")) for r in active
        if r.get("assignee") and str(r.get("assignee")) not in names
    })
    return names, others


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--members", type=int, default=6602,
                    help="sessions on the board (live claunch board: 6602)")
    ap.add_argument("--rows", type=int, default=1762,
                    help="active rows (live claunch board: 1762 assigned)")
    ap.add_argument("--repeat", type=int, default=3)
    args = ap.parse_args()

    members = [_Member("session-%05d" % i) for i in range(args.members)]
    active = [
        {"status": "open", "assignee": "session-%05d" % (i % args.members)}
        if i % 7 else {"status": "open"}
        for i in range(args.rows)
    ]

    def timed(fn):
        best = None
        for _ in range(args.repeat):
            started = time.perf_counter()
            got = fn(members, active)
            elapsed = time.perf_counter() - started
            best = elapsed if best is None else min(best, elapsed)
        return best, got

    old_s, old = timed(_old_scan)
    new_s, new = timed(lane_names)
    print("members %d, active rows %d" % (args.members, args.rows))
    print("list scan (replaced): %.4f s" % old_s)
    print("lane_names (now):     %.4f s" % new_s)
    print("speedup: %.1fx" % (old_s / new_s if new_s else float("inf")))
    same = old[0] == new[0] and old[1] == new[1]
    print("same answer: %s" % ("yes" if same else "NO -- the orders differ"))
    return 0 if same else 1


if __name__ == "__main__":
    raise SystemExit(main())
