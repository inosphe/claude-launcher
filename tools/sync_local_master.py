"""Bring the local base branch and its remote level before a leader's batch.

improv-leader-v2 runs this before integrate-preflight (claunch-0qg16). A local
master that is ahead of origin used to stop the batch behind a user question
(round 704: 22 commits other sessions had merged locally, 3 landings held for
about 9 hours). The measurement and the push are mechanical, so they live here
and the leader reads one JSON object. Two modes, because the push waits behind
an approval gate that times out into approval:

    --check   measure; never pushes (``action "ahead"`` when a push is due)
    --push    measure again and push (what runs once the gate has passed)

The table below is the measurement; ``--check`` stops where it says "pushed"
and reports ``"ahead"`` instead.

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
      N M  diverged: nothing is pushed or moved   exit 1  action "diverged"

Exit 3 means git itself failed (fetch, a missing branch). The checkout and its
uncommitted changes are never switched, stashed or reset: every path above
works on refs.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional

TRAILER = "Claunch-Session"
LIST_CAP = 50
NO_SESSION = "(no trailer)"
_FS, _RS = "\x1f", "\x1e"

EXIT_OK, EXIT_STOP, EXIT_MANAGED, EXIT_GIT = 0, 1, 2, 3


class GitError(Exception):
    pass


def _git(repo: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {(proc.stderr or proc.stdout).strip()}")
    return proc


def lookup_pr_only(repo: str) -> Optional[bool]:
    """The target's PR-only policy from ``claunch cflow2 pr-preflight``, or None
    when it cannot be read (the caller then holds: a failed lookup is a hold)."""
    try:
        proc = subprocess.run(
            ["claunch", "cflow2", "pr-preflight", "--compact", "--cwd", repo],
            capture_output=True, text=True, timeout=120)
        value = json.loads(proc.stdout.strip().splitlines()[-1]).get("pr_only")
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None
    return value if isinstance(value, bool) else None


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


def sync(repo: str, remote: str = "origin", base: str = "master",
         policy: Callable[[str], Optional[bool]] = lookup_pr_only,
         push: bool = False) -> tuple[int, dict]:
    report: dict = {"repo": repo, "remote": remote, "base": base, "action": None,
                    "ahead": 0, "behind": 0, "mode": "push" if push else "check"}
    try:
        _git(repo, "fetch", remote)
        counts = _git(repo, "rev-list", "--left-right", "--count",
                      f"{base}...{remote}/{base}").stdout.split()
        ahead, behind = int(counts[0]), int(counts[1])
        report.update(ahead=ahead, behind=behind)
        if ahead == 0 and behind == 0:
            report["action"] = "none"
            return EXIT_OK, report
        if ahead and behind:
            report.update(action="diverged", **ahead_commits(repo, remote, base),
                          reason=f"{base} and {remote}/{base} diverged ({ahead} ahead, "
                                 f"{behind} behind): nothing was pushed or moved")
            return EXIT_STOP, report
        if behind:
            return _update_behind(repo, remote, base, report)
        pr_only = policy(repo)
        report["pr_only"] = pr_only
        if pr_only is None:
            report.update(action="policy-unknown", reason="the PR-only policy could not be "
                          "read: a failed lookup holds the push")
            return EXIT_MANAGED, report
        if pr_only:
            report.update(action="managed", reason="the repository is PR-only: no direct "
                          f"push of {base}; use the recovery PR path")
            return EXIT_MANAGED, report
        report.update(ahead_commits(repo, remote, base))
        if not push:
            report["action"] = "ahead"
            return EXIT_OK, report
        proc = _git(repo, "push", remote, f"{base}:refs/heads/{base}", check=False)
        if proc.returncode != 0:
            report.update(action="push-rejected",
                          reason=(proc.stderr or proc.stdout).strip()[-500:])
            return EXIT_STOP, report
        report["action"] = "pushed"
        return EXIT_OK, report
    except (GitError, ValueError, IndexError) as exc:
        report.update(action="error", reason=str(exc))
        return EXIT_GIT, report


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


def main(argv: Optional[list] = None,
         policy: Callable[[str], Optional[bool]] = lookup_pr_only) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", default=".", help="the repository (default: here)")
    ap.add_argument("--remote", default="origin")
    ap.add_argument("--base", default="master")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="measure only; never pushes")
    mode.add_argument("--push", action="store_true", help="measure again and push")
    args = ap.parse_args(argv)
    repo = str(Path(args.repo).resolve())
    code, report = sync(repo, args.remote, args.base, policy, push=args.push)
    print(json.dumps(report, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
