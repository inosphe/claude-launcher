"""``claunch milestone ...`` -- the milestone scheduler's board and merge steps.

The verbs of :mod:`claude_launcher.milestone`, for the
``milestone-scheduler-v2`` workflow (``docs/milestone.md``). Each prints one
JSON object with ``--json``, else a short line. Exit 0 on success, 1 when the
step refuses (no epic, not a scope, not ready, a failed candidate), 2 on a
usage or board error.

There is no verb that answers a planner decision: the answer is a person's,
on the planner's own screen. ``hold`` and ``adopt`` record what the scheduler
asked the user and what the user approved; they answer nothing either.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from . import milestone


def _board(args) -> "milestone.CliBoard":
    return milestone.CliBoard(args.board or os.getcwd())


def _emit(args, value: dict, line: str) -> None:
    if args.json:
        print(json.dumps(value, ensure_ascii=False, indent=2))
    else:
        print(line)


def _run(func):
    def wrapped(args) -> int:
        try:
            return func(args)
        except milestone.MilestoneError as exc:
            if getattr(args, "json", False):
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            print(f"error: {exc}", file=sys.stderr)
            return 1
    return wrapped


@_run
def _cmd_epic(args) -> int:
    board = _board(args)
    epic = milestone.find_epic(board, args.spec)
    planner = milestone.planner_of(board, epic["id"])
    _emit(args, {"ok": True, "epic": epic["id"], "title": epic.get("title"),
                 "planner": planner}, f"{epic['id']} {epic.get('title') or ''}")
    return 0


@_run
def _cmd_state(args) -> int:
    st = milestone.state(_board(args), args.spec, concurrency=args.concurrency)
    _emit(args, {"ok": True, **st},
          f"{st['next']}: ready {st['ready']} active {st['active']} "
          f"decision {st['decision']} held {st['held']} deferred {st['deferred']} "
          f"blocked {st['blocked']} closed {len(st['closed'])}/{st['scopes']}")
    return 0


@_run
def _cmd_ready(args) -> int:
    rows = milestone.ready(_board(args), args.spec)
    _emit(args, {"ok": True, "ready": [r["id"] for r in rows]},
          "\n".join(f"{r['id']} {r.get('title') or ''}" for r in rows) or "(none)")
    return 0


@_run
def _cmd_assign(args) -> int:
    out = milestone.assign(_board(args), args.spec, args.scope, args.to,
                           concurrency=args.concurrency, by=args.by)
    _emit(args, {"ok": True, **out}, f"{args.scope} -> {args.to}")
    return 0


@_run
def _cmd_integrate(args) -> int:
    board = _board(args)
    epic = milestone.find_epic(board, args.spec)
    planner = milestone.planner_of(board, epic["id"])
    test = args.test or str(planner.get("candidate_test") or "")
    if not test:
        raise milestone.MilestoneError(
            "no candidate test: pass --test or record candidate_test in the "
            "spec's planner block")
    out = milestone.integrate(
        board, args.spec, args.scope, worktree=args.worktree,
        branch=args.branch or str(planner.get("integration_branch") or ""),
        worker_sha=args.worker_sha, base_sha=args.base_sha, test_cmd=test,
        scratch=os.environ.get("CLAUNCH_SCRATCH") or None, partial=args.partial,
        limit=args.limit, timeout=args.timeout)
    _emit(args, {"ok": out["result"] == "merged", **out},
          f"{args.scope}: {out['result']}"
          + (f" {out.get('merge')}" if out.get("merge") else "")
          + (f" ({out.get('why')})" if out.get("why") else ""))
    return 0 if out["result"] == "merged" else 1


@_run
def _cmd_fail(args) -> int:
    out = milestone.record_failure(_board(args), args.spec, args.scope, args.kind,
                                   args.detail, limit=args.limit)
    _emit(args, {"ok": True, **out},
          f"{args.scope}: {out['counted']}/{out['limit']} counted, "
          f"{out['unreachable']} unreachable"
          + (" -> deferred" if out["deferred"] else ""))
    return 0


@_run
def _cmd_decision(args) -> int:
    out = milestone.mark_decision(_board(args), args.spec, args.scope, args.url,
                                  clear=args.clear, reason=args.reason)
    _emit(args, {"ok": True, **out},
          f"{args.scope}: {'decision wait' if out['decision'] else 'cleared'}")
    return 0


@_run
def _cmd_hold(args) -> int:
    out = milestone.hold(_board(args), args.spec, args.scope, args.reason,
                         release=args.release, by=args.by)
    _emit(args, {"ok": True, **out},
          f"{args.scope}: {'held' if out['held'] else 'released'}"
          + ("" if out["changed"] else " (unchanged)"))
    return 0


@_run
def _cmd_adopt(args) -> int:
    commits = [c for part in args.commits for c in part.replace(",", " ").split()]
    out = milestone.adopt(_board(args), args.spec, args.scope, commits, by=args.by)
    _emit(args, {"ok": True, **out},
          f"{args.scope}: adopt {' '.join(out['adopted'])} (by {out['by']})")
    return 0


@_run
def _cmd_confirm(args) -> int:
    out = milestone.request_confirm(_board(args), args.spec, args.head)
    _emit(args, {"ok": True, **out},
          f"{out['check']}: " + ("requested" if out["requested"] else "already requested"))
    return 0


@_run
def _cmd_worktree(args) -> int:
    board = _board(args)
    epic = milestone.find_epic(board, args.spec)
    out = milestone.ensure_worktree(milestone.planner_of(board, epic["id"]), args.dir)
    _emit(args, {"ok": True, **out}, f"{out['worktree']} {out['branch']} {out['head']}")
    return 0


def register(sub) -> None:
    p = sub.add_parser(
        "milestone",
        help="the milestone scheduler's board and merge steps (docs/milestone.md)")
    msub = p.add_subparsers(dest="milestone_cmd", required=True)

    def verb(name, func, helptext):
        s = msub.add_parser(name, help=helptext)
        s.add_argument("--spec", required=True,
                       help="the milestone spec's name (its epic is spec:<name>:milestone)")
        s.add_argument("--board", default="",
                       help="a directory inside the repository whose board holds "
                            "the milestone (default: the current directory)")
        s.add_argument("--json", action="store_true")
        s.set_defaults(func=func)
        return s

    verb("epic", _cmd_epic, "the milestone epic and its recorded planner block")
    s = verb("state", _cmd_state, "what the scheduler does next: assign, wait, "
                                  "confirm or done")
    s.add_argument("--concurrency", type=int, default=milestone.DEFAULT_CONCURRENCY)
    verb("ready", _cmd_ready, "the fixed ready query (direct children only)")
    s = verb("assign", _cmd_assign, "give one ready scope to one worker")
    s.add_argument("scope")
    s.add_argument("--to", required=True, help="the worker session")
    s.add_argument("--by", default=os.environ.get("CLAUNCH_SESSION", ""))
    s.add_argument("--concurrency", type=int, default=milestone.DEFAULT_CONCURRENCY)
    s = verb("integrate", _cmd_integrate,
             "test integration HEAD + a worker result; merge and close only on pass")
    s.add_argument("scope")
    s.add_argument("--worktree", required=True,
                   help="the scheduler's worktree of the integration branch")
    s.add_argument("--branch", default="",
                   help="the integration branch (default: the planner's)")
    s.add_argument("--worker-sha", required=True)
    s.add_argument("--base-sha", required=True,
                   help="the commit the worker's design started from")
    s.add_argument("--test", default="",
                   help="the candidate's test command (default: planner candidate_test)")
    s.add_argument("--partial", action="store_true",
                   help="the worker finished only part of the scope: hold, never close")
    s.add_argument("--limit", type=int, default=milestone.DEFAULT_FAIL_LIMIT)
    s.add_argument("--timeout", type=int, default=3600)
    s = verb("fail", _cmd_fail, "record one failure; defer at the limit")
    s.add_argument("scope")
    s.add_argument("--kind", required=True, choices=sorted(milestone.FAILURE_KINDS))
    s.add_argument("--detail", default="")
    s.add_argument("--limit", type=int, default=milestone.DEFAULT_FAIL_LIMIT)
    s = verb("decision", _cmd_decision,
             "mark a scope as waiting on a planner decision (or --clear it)")
    s.add_argument("scope")
    s.add_argument("--url", default="", help="the planner's design screen")
    s.add_argument("--reason", default="",
                   help="what waits when it is not a planner question: a refused "
                        "design start (gds6-worker exit 6) or a packet on another base")
    s.add_argument("--clear", action="store_true")
    s = verb("hold", _cmd_hold,
             "hold a scope while a question to the user about it is open "
             "(no merge, close or assignment), or --release it")
    s.add_argument("scope")
    s.add_argument("--reason", default="", help="what the user is asked (required to hold)")
    s.add_argument("--release", action="store_true")
    s.add_argument("--by", default=os.environ.get("CLAUNCH_SESSION", ""))
    s = verb("adopt", _cmd_adopt,
             "record the user's approval to adopt commits made before the assignment")
    s.add_argument("scope")
    s.add_argument("--commits", nargs="+", required=True,
                   help="the approved commit SHAs (space or comma separated)")
    s.add_argument("--by", required=True, help="the person who approved")
    s = verb("confirm", _cmd_confirm,
             "request the human check once every scope is closed")
    s.add_argument("--head", default="", help="the integration HEAD to confirm")
    s = verb("worktree", _cmd_worktree,
             "create (or reuse) the scheduler's worktree of the integration branch")
    s.add_argument("--dir", required=True)
