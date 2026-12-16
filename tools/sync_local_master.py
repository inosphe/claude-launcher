"""Bring the local base branch and its remotes level for a leader's batch.

improv-leader-v2 runs this before integrate-preflight (claunch-0qg16) and, with
its ``remote_sync`` input, at round start and after a batch (claunch-z4yqk). A
local master that is ahead of origin used to stop the batch behind a user
question (round 704: 22 commits other sessions had merged locally, 3 landings
held for about 9 hours). The measurement and the push are mechanical, so they
live here and the leader reads one JSON object. Three modes, because the push of
unreviewed commits waits behind an approval gate that times out into approval:

    --check      measure and pull; never pushes to the PR remote
    --push       measure and pull again, then push (once the gate has passed)
    --push-only  push what the leader just merged; never pulls or rewrites

The PR remote is ``--remote``; without it, the ``remote`` that
``claunch cflow2 pr-preflight`` reports (the remote pull requests go to), and
origin when that cannot be read. The table below is the measurement against it;
``--check`` stops where it says "pushed" and reports ``"ahead"`` instead.

    git fetch <remote>, then ``master...<remote>/master`` as ``ahead behind``
      0 0  nothing to do                          exit 0  action "none"
      N 0  PR-only policy is looked up first; a managed repository is left alone
           (exit 2, "managed"); a failed lookup is a hold too (exit 2,
           "policy-unknown"); otherwise the ahead commits are listed with a
           per-``Claunch-Session`` count and pushed fast-forward only
           (``git push <remote> master:refs/heads/master``, never ``--force``)
                                                  exit 0  action "pushed"
                                                  exit 1  action "push-rejected"
      0 M  ``git fetch <remote> master:master`` (fast-forward only; when that
           branch is the checkout, ``git merge --ff-only`` on a clean tree)
                                                  exit 0  action "updated"
      N M  without ``--rebase``: nothing is pushed or moved
                                                  exit 1  action "diverged"
           with ``--rebase``: the local-only commits are replayed on
           ``<remote>/master`` (below), then it is the N 0 row; the report
           carries ``rebased``. A PR-only repository is not rewritten
           (exit 2, "managed").

``--push-only`` (after a batch) treats a remote that moved meanwhile (0 M, N M)
as a stop: exit 1, action "remote-moved", nothing pushed or moved.

Replay (``--rebase``) is ``git pull --rebase=merges`` that keeps landed tips.
``git rebase --rebase-merges`` re-creates the merged branches' own commits too,
so a worker tip that master contained is no longer an ancestor of master and its
landing can no longer be proven. The replay walks the first-parent line of
``<remote>/master..master`` on top of ``<remote>/master`` in a temporary
detached worktree: a merge is merged again from the same second parent(s)
(``--no-ff``, original message and author), any other commit is
cherry-picked. It refuses (exit 1, nothing moved) when a commit it would rewrite
is a recorded delayed-sweep merge (``refs/heads/delayed-sweep/*``: the queue
and its pauses are keyed by that SHA, "recorded"), when a step conflicts
("replay-conflict"), or when a merged tip would be lost ("tips-lost"). The
branch moves only after that check: by ``update-ref`` with the old value, or by
``reset --keep`` in the worktree that has it checked out, if that tree is clean.

``--remotes all`` adds every other remote (a mirror) after the PR remote: a
mirror whose master is ahead of local by fast-forward is pulled into local (it
then counts as ahead of the PR remote and goes through the gate), a mirror
behind is pushed the PR remote's published tip, a diverged or missing mirror is
reported in ``mirrors`` and skipped. A mirror never makes the exit code worse.

A repository with no such remote configured (``git init`` without ``remote
add``; with ``--remotes all`` the same applies, since mirrors are only visited
after the PR remote) reports ``no-remote`` with exit 0 and touches nothing:
there is nothing to keep level. A remote that is configured but unreachable
(network, authentication, a bad URL) is still exit 3.

Exit 3 means git itself failed (fetch, a missing branch). The checkout and its
uncommitted changes are never switched or stashed: every path above works on
refs, a temporary worktree, or a clean checkout of the branch itself.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional

# worktree.create / worktree_remove from this checkout's own src, the way
# changed_tests.py reads it: tools and src are always one commit.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

TRAILER = "Claunch-Session"
LIST_CAP = 50
NO_SESSION = "(no trailer)"
RECORDED_REFS = "refs/heads/delayed-sweep"
_FS, _RS = "\x1f", "\x1e"

EXIT_OK, EXIT_STOP, EXIT_MANAGED, EXIT_GIT = 0, 1, 2, 3
REMOTES = ("pr", "all")


class GitError(Exception):
    pass


def _git(repo: str, *args: str, check: bool = True,
         env: Optional[dict] = None) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True,
                          env=None if env is None else {**os.environ, **env})
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {(proc.stderr or proc.stdout).strip()}")
    return proc


def _preflight(repo: str) -> Optional[dict]:
    try:
        proc = subprocess.run(
            ["claunch", "cflow2", "pr-preflight", "--compact", "--cwd", repo],
            capture_output=True, text=True, timeout=120)
        value = json.loads(proc.stdout.strip().splitlines()[-1])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None
    return value if isinstance(value, dict) else None


def lookup_pr_only(repo: str) -> Optional[bool]:
    """The target's PR-only policy from ``claunch cflow2 pr-preflight``, or None
    when it cannot be read (the caller then holds: a failed lookup is a hold)."""
    value = (_preflight(repo) or {}).get("pr_only")
    return value if isinstance(value, bool) else None


def lookup_pr_remote(repo: str) -> Optional[str]:
    """The remote pull requests go to (``pr-preflight``'s ``remote``), or None."""
    value = (_preflight(repo) or {}).get("remote")
    return value if isinstance(value, str) and value else None


def ahead_commits(repo: str, remote: str, base: str) -> dict:
    fmt = _FS.join(["%h", "%an", "%s", f"%(trailers:key={TRAILER},valueonly,separator=%x2c)"]) + _RS
    out = _git(repo, "log", f"--format={fmt}", f"{remote}/{base}..{base}").stdout
    commits, sessions = [], {}
    for rec in out.split(_RS):
        rec = rec.strip("\n")
        if not rec:
            continue
        short, author, subject, trailers = (rec.split(_FS) + ["", "", "", ""])[:4]
        names = [t.strip() for t in trailers.replace("\n", ",").split(",") if t.strip()]
        for name in names or [NO_SESSION]:
            sessions[name] = sessions.get(name, 0) + 1
        commits.append({"hash": short, "author": author, "subject": subject})
    return {"count": len(commits), "commits": commits[:LIST_CAP],
            "truncated": max(0, len(commits) - LIST_CAP), "sessions": sessions}


def _counts(repo: str, left: str, right: str) -> tuple[int, int]:
    out = _git(repo, "rev-list", "--left-right", "--count", f"{left}...{right}").stdout.split()
    return int(out[0]), int(out[1])


def _rev(repo: str, ref: str) -> Optional[str]:
    proc = _git(repo, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}", check=False)
    return proc.stdout.strip() or None


def _is_ancestor(repo: str, a: str, b: str) -> bool:
    return _git(repo, "merge-base", "--is-ancestor", a, b, check=False).returncode == 0


def sync(repo: str, remote: str = "origin", base: str = "master",
         policy: Callable[[str], Optional[bool]] = lookup_pr_only,
         push: bool = False, *, rebase: bool = False, remotes: str = "pr",
         push_only: bool = False) -> tuple[int, dict]:
    mode = "push-only" if push_only else ("push" if push else "check")
    report: dict = {"repo": repo, "remote": remote, "base": base, "action": None,
                    "ahead": 0, "behind": 0, "mode": mode, "remotes": remotes}
    cache: dict = {}

    def pr_only() -> Optional[bool]:
        if "v" not in cache:
            cache["v"] = policy(repo)
        report["pr_only"] = cache["v"]
        return cache["v"]

    try:
        configured = _git(repo, "remote").stdout.split()
        if remote not in configured:
            report.update(action="no-remote", configured=configured,
                          reason=f"remote {remote!r} is not configured in this repository "
                                 f"({', '.join(configured) or 'no remotes'}): there is "
                                 f"nothing to sync, nothing was fetched, pushed or moved"
                                 + ("; if the PR remote has another name here, pass "
                                    "--remote <name>" if configured else ""))
            return EXIT_OK, report
        _git(repo, "fetch", remote)
        ahead, behind = _counts(repo, base, f"{remote}/{base}")
        report.update(ahead=ahead, behind=behind)
        if behind and push_only:
            report.update(action="remote-moved",
                          reason=f"{remote}/{base} moved during the batch ({behind} commits "
                                 f"not in local {base}): nothing was pushed or moved")
            return EXIT_STOP, report
        if ahead and behind:
            if not rebase:
                report.update(action="diverged", **ahead_commits(repo, remote, base),
                              reason=f"{base} and {remote}/{base} diverged ({ahead} ahead, "
                                     f"{behind} behind): nothing was pushed or moved")
                return EXIT_STOP, report
            held = _policy_hold(pr_only(), report, base, rewrite=True)
            if held is not None:
                return held, report
            code = _replay(repo, remote, base, report)
            if code:
                return code, report
            ahead, behind = _counts(repo, base, f"{remote}/{base}")
        elif behind:
            code, report = _update_behind(repo, remote, base, report)
            if code:
                return code, report
            ahead = 0
        mirrors = []
        if remotes == "all":
            mirrors = _pull_mirrors(repo, remote, base, pull=not push_only)
            report["mirrors"] = mirrors
            ahead = _counts(repo, base, f"{remote}/{base}")[0]
        if not ahead:
            report["action"] = report["action"] or "none"
            _push_mirrors(repo, remote, base, mirrors, push=True)
            return EXIT_OK, report
        held = _policy_hold(pr_only(), report, base)
        if held is not None:
            return held, report
        report.update(ahead_commits(repo, remote, base))
        if not (push or push_only):
            report["action"] = "ahead"
            _push_mirrors(repo, remote, base, mirrors, push=True)
            return EXIT_OK, report
        proc = _git(repo, "push", remote, f"{base}:refs/heads/{base}", check=False)
        if proc.returncode != 0:
            report.update(action="push-rejected",
                          reason=(proc.stderr or proc.stdout).strip()[-500:])
            return EXIT_STOP, report
        report["action"] = "pushed"
        _push_mirrors(repo, remote, base, mirrors, push=True)
        return EXIT_OK, report
    except (GitError, ValueError, IndexError) as exc:
        report.update(action="error", reason=str(exc))
        return EXIT_GIT, report


def _policy_hold(pr_only: Optional[bool], report: dict, base: str,
                 rewrite: bool = False) -> Optional[int]:
    if pr_only is None:
        report.update(action="policy-unknown", reason="the PR-only policy could not be "
                      "read: a failed lookup holds the push")
        return EXIT_MANAGED
    if pr_only:
        what = "rewrite of local-only commits" if rewrite else "push"
        report.update(action="managed", reason=f"the repository is PR-only: no direct {what} "
                      f"of {base}; use the recovery PR path")
        return EXIT_MANAGED
    return None


def _update_behind(repo: str, remote: str, base: str, report: dict) -> tuple[int, dict]:
    proc = _git(repo, "fetch", remote, f"{base}:{base}", check=False)
    if proc.returncode != 0:
        # that branch is the checkout: a clean tree can fast-forward in place
        head = _git(repo, "symbolic-ref", "--short", "-q", "HEAD", check=False).stdout.strip()
        dirty = _git(repo, "status", "--porcelain").stdout.strip()
        if head != base or dirty:
            report.update(action="error", reason=(proc.stderr or proc.stdout).strip()[-500:]
                          + ("; the checkout has uncommitted changes" if dirty else ""))
            return EXIT_GIT, report
        _git(repo, "merge", "--ff-only", f"{remote}/{base}")
    report["action"] = "updated"
    return EXIT_OK, report


# ---------------------------------------------------------------- mirrors

def _mirror_names(repo: str, remote: str) -> list:
    return [r for r in _git(repo, "remote").stdout.split() if r != remote]


def _pull_mirrors(repo: str, remote: str, base: str, pull: bool) -> list:
    rows = []
    for name in _mirror_names(repo, remote):
        row: dict = {"remote": name}
        rows.append(row)
        if _git(repo, "fetch", name, check=False).returncode != 0:
            row.update(action="error", reason="fetch failed")
            continue
        if not _rev(repo, f"{name}/{base}"):
            row.update(action="no-base", reason=f"{name} has no {base}: not created")
            continue
        ahead, behind = _counts(repo, base, f"{name}/{base}")
        row.update(ahead=ahead, behind=behind)
        if behind and ahead:
            row.update(action="diverged", reason=f"{name}/{base} diverged from {base}: skipped")
        elif behind and pull:
            sub: dict = {}
            code, _ = _update_behind(repo, name, base, sub)
            row.update(action="pulled" if code == 0 else "error",
                       **({} if code == 0 else {"reason": sub.get("reason", "")}))
        elif behind:
            row.update(action="ahead-of-local", reason="not pulled after a batch")
        else:
            row["action"] = "behind" if ahead else "none"
    return rows


def _push_mirrors(repo: str, remote: str, base: str, rows: list, push: bool) -> None:
    """Fast-forward each mirror to the PR remote's published tip: only commits
    already on the PR remote reach a mirror, so no gate is skipped."""
    published = _rev(repo, f"{remote}/{base}") if rows else None
    for row in rows:
        if row.get("action") not in ("behind", "none", "pulled") or not published:
            continue
        theirs = _rev(repo, f"{row['remote']}/{base}")
        if not theirs or theirs == published or _is_ancestor(repo, published, theirs):
            continue  # level with, or ahead of, what the PR remote has published
        if not _is_ancestor(repo, theirs, published):
            row.update(action="skipped", reason=f"{row['remote']}/{base} is not behind "
                       f"{remote}/{base}")
            continue
        if not push:
            continue
        proc = _git(repo, "push", row["remote"], f"{published}:refs/heads/{base}", check=False)
        row.update(action="pushed" if proc.returncode == 0 else "push-rejected",
                   **({"to": published} if proc.returncode == 0
                      else {"reason": (proc.stderr or proc.stdout).strip()[-300:]}))


# ---------------------------------------------------------------- replay

def _checkout_of(repo: str, base: str) -> Optional[str]:
    out = _git(repo, "worktree", "list", "--porcelain").stdout
    path = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
        elif line == f"branch refs/heads/{base}":
            return path
    return None


def _ident(repo: str, sha: str) -> dict:
    an, ae, ad, cn, ce = _git(repo, "log", "-1", "--format=%an%x1f%ae%x1f%aI%x1f%cn%x1f%ce",
                              sha).stdout.strip("\n").split(_FS)
    return {"GIT_AUTHOR_NAME": an, "GIT_AUTHOR_EMAIL": ae, "GIT_AUTHOR_DATE": ad,
            "GIT_COMMITTER_NAME": cn, "GIT_COMMITTER_EMAIL": ce}


def _replay(repo: str, remote: str, base: str, report: dict) -> int:
    upstream = f"{remote}/{base}"
    old, onto = _rev(repo, base), _rev(repo, upstream)
    if not old or not onto:
        raise GitError(f"cannot resolve {base} or {upstream}")
    rewrite = _git(repo, "rev-list", f"{upstream}..{base}").stdout.split()
    recorded = set(_git(repo, "for-each-ref", "--format=%(objectname)",
                        RECORDED_REFS).stdout.split())
    hit = [c for c in rewrite if c in recorded]
    if hit:
        report.update(action="recorded", recorded=hit[:LIST_CAP],
                      **ahead_commits(repo, remote, base),
                      reason=f"{len(hit)} commit(s) to rewrite are recorded delayed-sweep "
                             f"merges ({RECORDED_REFS}/*): nothing was moved")
        return EXIT_STOP
    chain = _git(repo, "rev-list", "--first-parent", "--reverse",
                 f"{upstream}..{base}").stdout.split()
    tips: list = []
    from claude_launcher import worktree as worktree_mod
    from claude_launcher import worktree_remove

    top = Path(worktree_mod.repo_root(repo) or repo)
    tree = ""
    try:
        # through worktree.create (claunch-t9ska.14) at <worktrees_dir>/t:
        # git worktree add only, a temp record naming this process for the
        # temp reaper
        try:
            tree, _ = worktree_mod.temp_path(top, "sr")
            worktree_mod.create(top, Path(tree).name, path=Path(tree), start=onto,
                                detach=True, plain=True, purpose=worktree_mod.PURPOSE_TEMP)
        except worktree_mod.WorktreeError as exc:
            raise GitError(f"cannot check out {upstream}: {exc}") from None
        for sha in chain:
            parents = _git(repo, "rev-list", "--parents", "-n", "1", sha).stdout.split()[1:]
            env = _ident(repo, sha)
            if len(parents) > 1:
                tips.extend(p for p in parents[1:] if p not in tips)
                msg = _git(repo, "log", "-1", "--format=%B", sha).stdout
                proc = _git(tree, "merge", "--no-ff", "--no-verify", "-m", msg, *parents[1:],
                            check=False, env=env)
                abort = ("merge", "--abort")
            else:
                proc = _git(tree, "cherry-pick", "--allow-empty", "--keep-redundant-commits",
                            sha, check=False, env=env)
                abort = ("cherry-pick", "--abort")
            if proc.returncode != 0:
                _git(tree, *abort, check=False)
                report.update(action="replay-conflict", at=sha,
                              **ahead_commits(repo, remote, base),
                              reason=f"replaying {sha[:12]} on {upstream} failed: "
                                     + (proc.stderr or proc.stdout).strip()[-300:]
                                     + "; nothing was moved")
                return EXIT_STOP
        new = _rev(tree, "HEAD")
        lost = [t for t in tips if not _is_ancestor(repo, t, new)]
        if lost or not _is_ancestor(repo, onto, new):
            report.update(action="tips-lost", lost=lost,
                          reason="the replay would drop merged tips from "
                                 f"{base}: nothing was moved")
            return EXIT_STOP
        checkout = _checkout_of(repo, base)
        if checkout:
            if _git(checkout, "status", "--porcelain").stdout.strip():
                report.update(action="error", reason=f"{base} is checked out at {checkout} "
                              "with uncommitted changes: nothing was moved")
                return EXIT_GIT
            if _rev(checkout, "HEAD") != old:
                raise GitError(f"{base} moved during the replay")
            _git(checkout, "reset", "-q", "--keep", new)
        else:
            _git(repo, "update-ref", f"refs/heads/{base}", new, old)
    finally:
        # the one removal (claunch-t9ska.4): a link inside goes as itself
        if tree:
            worktree_remove.remove(repo, tree, explicit=True, force=True)
    report["rebased"] = {"from": old, "onto": onto, "to": new,
                         "replayed": len(chain), "tips": tips[:LIST_CAP]}
    return EXIT_OK


def main(argv: Optional[list] = None,
         policy: Callable[[str], Optional[bool]] = lookup_pr_only,
         target: Callable[[str], Optional[str]] = lookup_pr_remote) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", default=".", help="the repository (default: here)")
    ap.add_argument("--remote", default=None,
                    help="the PR remote (default: pr-preflight's remote, else origin)")
    ap.add_argument("--base", default="master")
    ap.add_argument("--rebase", action="store_true",
                    help="replay diverged local-only commits on the remote (keeps merged tips)")
    ap.add_argument("--remotes", choices=REMOTES, default="pr",
                    help="pr: the PR remote only; all: every remote (mirrors fast-forward only)")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="measure and pull; never pushes")
    mode.add_argument("--push", action="store_true", help="measure and pull again, then push")
    mode.add_argument("--push-only", action="store_true",
                      help="push after a batch; a remote that moved is a stop")
    args = ap.parse_args(argv)
    repo = str(Path(args.repo).resolve())
    remote = args.remote or target(repo) or "origin"
    code, report = sync(repo, remote, args.base, policy, push=args.push,
                        rebase=args.rebase and not args.push_only, remotes=args.remotes,
                        push_only=args.push_only)
    print(json.dumps(report, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
