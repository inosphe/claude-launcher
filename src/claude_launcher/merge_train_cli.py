"""``claunch merge-train <action>``: read the merge train's shadow verdicts.

``status`` lists each repository's candidates in queue order (issue, tip,
pos, state, base, measured_tree, receipt, note) and its recent trains;
``ready`` lists the green run of the queue on the target's current tip -- the
list the leader's integrate reads instead of integrate-preflight from P2 on
(claunch-ary2g.1 DESIGN §3.4). Rows whose verdict is already in (red,
conflict) are stepped over and named in each row's ``skipped_prefix``; a row
still waiting for a verdict stops the list (claunch-memfz). ``events`` is the
transition record the V3 aggregation reads. ``run-one`` is the daemon's runner
for one train (``python -m claude_launcher.merge_train_cli run-one ...``), not
a command a person types.

Shadow mode (claunch-ary2g.1.2): nothing here merges or tells a worker
anything.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import List, Optional

from . import merge_train


def _short(sha: Optional[str]) -> str:
    return (sha or "-")[:12]


class UnknownRepository(ValueError):
    """``--repo`` named a path that is not a git repository (claunch-naian)."""


def _repo_key(repo: Optional[str]) -> Optional[str]:
    """The store's repository key for ``--repo``: the git common dir of the
    path given, so a checkout path and its ``.git`` answer the same rows
    (claunch-naian). ``None`` means every repository: ``--repo`` was not
    given.

    A path that is not a git repository is an error, not every repository's
    empty list -- the rows are keyed by the common dir, and it used to be
    compared as typed, so ``--repo <checkout>`` silently answered ``[]``
    while ``--repo <checkout>/.git`` answered the rows."""
    if not repo:
        return None
    from .cflow import landing as cflow_landing

    key = cflow_landing.common_dir(repo)
    if not key:
        raise UnknownRepository(repo)
    return key


def _unknown_repo(exc: UnknownRepository) -> int:
    print(f"error: {exc} is not a git repository; --repo takes a checkout "
          f"path or its git common dir", file=sys.stderr)
    return 2


def _status(args) -> int:
    try:
        repo = _repo_key(args.repo)
    except UnknownRepository as exc:
        return _unknown_repo(exc)
    store = merge_train.Store(args.database)
    body = store.status(repo)
    rows = [{"repo": c["repo"], "issue": c["issue"], "tip": c["tip"], "pos": c["pos"],
             "state": c["state"], "base": c["base"], "measured_tree": c["tree"],
             "train_ref": c["ref"], "receipt": c["receipt"], "note": c["note"],
             "row_status": c["row_status"], "leader": c["leader"], "branch": c["branch"]}
            for c in body["candidates"]]
    if args.json:
        print(json.dumps({"candidates": rows, "trains": body["trains"],
                          "repos": body["repos"], "shadow": True}, indent=1))
        return 0
    if not rows and not body["repos"]:
        print("merge train: no candidates (shadow mode; the daemon records verdicts only)")
        return 0
    for repo in body["repos"]:
        print(f"repo {repo['repo']}  target {repo['target']} @ {_short(repo['base'])}"
              + (f"  note: {repo['note']}" if repo["note"] else ""))
    for r in rows:
        print(f"  {r['pos']:>3} {r['state']:<9} {r['issue']:<22} {_short(r['tip'])} "
              f"base {_short(r['base'])} tree {_short(r['measured_tree'])}  {r['note']}")
    for t in body["trains"][:5]:
        print(f"  train {t['id']} {t['status']} exit {t['exit']} on {_short(t['base'])}: "
              + ", ".join(m["issue"] for m in t["members"]))
    return 0


def _ready(args) -> int:
    try:
        repo = _repo_key(args.repo)
    except UnknownRepository as exc:
        return _unknown_repo(exc)
    store = merge_train.Store(args.database)
    rows = store.ready(repo)
    if args.json:
        print(json.dumps(rows, indent=1))
        return 0
    if not rows:
        print("merge train: no green prefix on the current target tip")
    for r in rows:
        skipped = ", ".join(f"{s['issue']} {s['state']}" for s in r.get("skipped_prefix") or [])
        print(f"{r['issue']} {r['tip']} {r['train_ref']} tree {r['tree']} base {r['base']}"
              + (f"  (past {skipped})" if skipped else ""))
    return 0


def _events(args) -> int:
    try:
        repo = _repo_key(args.repo)
    except UnknownRepository as exc:
        return _unknown_repo(exc)
    store = merge_train.Store(args.database)
    rows = store.events(repo, args.limit)
    if args.json:
        print(json.dumps(rows, indent=1))
        return 0
    for e in rows:
        print(f"{e['at']:.0f} {e['state']:<9} {e['issue']:<22} {_short(e['tip'])} "
              f"base {_short(e['base'])} {e['note']}")
    return 0


def _run_one(args) -> int:
    store = merge_train.Store(args.database)
    command = json.loads(args.command) if args.command else list(merge_train.DEFAULT_COMMAND)
    receipt = merge_train.run_train(store, args.train, args.scratch, command=command,
                                    timeout=args.timeout, workers=args.workers,
                                    window_wait=args.window_wait)
    print(json.dumps({"train": args.train, "exit": receipt["exit"]}))
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="claunch merge-train", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="action", required=True)

    def common(sp, repo=True):
        sp.add_argument("--database", default=None,
                        help="the train store (default <base home>/daemon/merge-train.sqlite3)")
        if repo:
            sp.add_argument("--repo", default=None,
                            help="one repository: a checkout path or its git common dir "
                                 "(default: every repository)")
            sp.add_argument("--json", action="store_true")

    s = sub.add_parser("status", help="candidates in queue order and recent trains")
    common(s)
    s.set_defaults(func=_status)
    r = sub.add_parser("ready", help="the green run of the queue on the target's "
                                     "current tip, past red/conflict rows")
    common(r)
    r.set_defaults(func=_ready)
    e = sub.add_parser("events", help="the transition record (newest first)")
    common(e)
    e.add_argument("--limit", type=int, default=200)
    e.set_defaults(func=_events)
    o = sub.add_parser("run-one", help="(daemon) measure one train")
    common(o, repo=False)
    o.add_argument("--train", required=True)
    o.add_argument("--scratch", required=True)
    o.add_argument("--command", default="", help="the tool command as a JSON list")
    o.add_argument("--timeout", type=float, default=merge_train.TOOL_TIMEOUT)
    o.add_argument("--workers", type=int, default=merge_train.WORKERS,
                   help="pytest width the measurement asks its window grant for")
    o.add_argument("--window-wait", type=float, default=None,
                   help="how long the measurement may wait for its window grant "
                        "(default: the tool's own bound)")
    o.set_defaults(func=_run_one)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = parser().parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
