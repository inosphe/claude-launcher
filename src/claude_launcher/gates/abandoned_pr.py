"""Does this branch carry commits of a pull request that was closed unmerged?

``improv-worker-v2`` decided landing from the work report alone: a round whose
work reported ``ok`` with no files went on to test-decision, commit and land
on whatever the branch tip held. When the tip was the head of a pull request a
person had closed without merging (the round before chose to throw that work
away), the landing path carried the thrown-away commits to the queue again
(claunch-az237.13, case s7073-t / PR #110). The work report cannot tell that
shape from a hold resume that comes back only to land -- both have no new
change and earlier commits -- so the question is answered from the branch: the
commit set ``merge-base(<base>, HEAD)..HEAD`` and the state of the pull
requests whose head is this branch.

The verdict, in the order the rules apply (claunch-az237.13 SCOPE REFINE 1-2):

* ``skip`` -- a closed-unmerged PR's head is the tip: the branch is exactly the
  thrown-away work, nothing new on it. Case (a).
* ``confirm`` -- a closed-unmerged PR's head is inside the range but is not the
  tip: newer commits sit on top of thrown-away ones, so landing would carry
  both. This holds whether or not a newer PR is open on the branch (case (e)
  is checked before (d)) and whether or not a later commit reverts the old
  ones (case (f): a revert leaves the original in the range; only a rebase
  takes it out). A person decides. Case (c).
* ``land`` -- no closed-unmerged head is in the range: the PRs are open, merged
  or absent, or a closed one's commits were rebased out (case (d): a newer PR
  wins). Case (b).

Exit codes. The workflow reads this as a ``wait`` probe, where 0 holds and
anything but 0 or 1 is "could not tell" (``cflow2/runtime.py``), so every
verdict this gate can give exits **0** and names itself on the first line of
stdout (``verdict: land`` / ``verdict: skip`` / ``verdict: confirm``); the
workflow branches on that line. **2** is "could not tell" (no checkout, no
``gh``, ``gh`` failed): the wait asks again and gives up after its
``undecided_max``, and the workflow asks a person with a question of its own.
1 is never used -- a wait reads 1 as "not yet" and would poll it forever.

``--record-head`` answers the other half of the same question: the HEAD the
work starts from, printed as the bare SHA with no newline and exit 0 (the workflow renders
the wait's output, unstripped, into a ``git`` range, so nothing else is printed). The worker binds it
before calling work so that a failed work counts only the commits it made
(``<that sha>..HEAD``) -- not the commits an earlier round left on the branch.

Where the range starts (claunch-05d2q): ``--base`` when given, otherwise the
shared rule :func:`claude_launcher.gates.integration_target.integration_target`
-- the branch's upstream, ``master`` when there is none -- the same target
``tools/merge_ready.py`` reads on the same branch state. Before this the
default was the literal ``@{upstream}``, so a branch with no upstream made
``git merge-base`` fail with ``fatal: no upstream configured`` and the wait
asked a person after three "cannot tell"s. One step further than merge_ready:
an upstream that is the branch's own remote copy (``origin/<branch>``, left by
``git push -u``) also falls back to ``master`` -- measured from its own pushed
tip the range is empty, and an empty range is a false ``land``. The output names
the base and how it was chosen (``given`` / ``upstream`` / ``default`` /
``self-tracking``). A branch that was never pushed and has no pull request
lands: the range has no closed-unmerged head in it.

Where the pull requests come from: ``--prs`` takes the list as JSON (``-`` for
stdin) -- objects with ``number``, ``state`` (``OPEN``/``CLOSED``/``MERGED``),
``headRefOid`` and ``url``, the shape ``gh pr list --json`` prints -- which is
how the tests give a forge without a network. Otherwise the gate runs ``gh pr
list --head <branch> --state all`` (``-R <repo>`` when given). Like every gate
here it holds the standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from . import integration_target

#: Exit code of every verdict -- the verdict itself is on stdout.
DECIDED = 0
#: The branch or the forge could not be read.
CANNOT_TELL = 2

LAND = "land"
SKIP = "skip"
CONFIRM = "confirm"

#: ``gh pr list --json`` fields the verdict reads.
PR_FIELDS = "number,state,headRefOid,url"


def closed_unmerged(prs: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The pull requests closed without a merge. ``gh`` spells a merged PR's
    state ``MERGED``, so ``CLOSED`` alone is the thrown-away shape."""
    return [p for p in prs if str(p.get("state") or "").upper() == "CLOSED"]


def judge(tip: str, commits: Set[str], prs: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """The verdict for a branch at ``tip`` whose range ``merge-base..HEAD``
    holds ``commits`` (full SHAs), given its pull requests. Pure: the tests
    hold the rules here, the CLI only gathers the inputs."""
    tip = tip.strip()
    inside = [p for p in closed_unmerged(prs)
              if str(p.get("headRefOid") or "").strip() in commits]
    at_tip = [p for p in inside if str(p.get("headRefOid") or "").strip() == tip]
    if at_tip:
        return {"verdict": SKIP, "prs": at_tip,
                "why": "a closed-unmerged pull request's head is the branch tip"}
    if inside:
        return {"verdict": CONFIRM, "prs": inside,
                "why": "commits of a closed-unmerged pull request are in the landing "
                       "range under newer commits"}
    return {"verdict": LAND, "prs": [],
            "why": "no closed-unmerged pull request's head is in the landing range"}


def _git(cwd: str, *args: str) -> str:
    """One read-only git call, decoded as utf-8 (claunch-sw8kg).

    ``text=True`` without ``encoding`` decodes with the process locale -- cp949
    on this machine -- so a commit subject in UTF-8 killed the reader thread and
    left ``stdout`` None, and the ``.strip()`` below raised AttributeError
    instead of the ``CalledProcessError``/``ValueError`` main() knows how to read.
    """
    out = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True,
                         encoding="utf-8", check=True)
    if out.stdout is None:
        # The reader thread died decoding; its exception went with it, so the
        # reason is assembled here. This is "could not read", which main()
        # turns into CANNOT_TELL -- never an empty string, which would read as
        # "git said nothing" to every caller below.
        why = (out.stderr or "").strip().splitlines()[-1:] or [""]
        raise ValueError(f"git output could not be decoded as utf-8 "
                         f"(exit {out.returncode}): {why[0]}")
    return out.stdout.strip()


#: ``how`` of a base the caller named with ``--base``.
GIVEN = "given"
#: ``how`` of an upstream that is the branch's own remote copy, replaced by
#: the default target.
SELF_TRACKING = "self-tracking"


def resolve_base(cwd: str, branch: str, given: Optional[str]) -> Tuple[str, str]:
    """``(ref, how)`` the range starts from. ``given`` wins; otherwise the shared
    rule, with an upstream that is ``branch``'s own remote copy replaced by the
    default target (see the module docstring)."""
    if given:
        return given, GIVEN
    target, how = integration_target.integration_target(cwd, branch)
    if how == integration_target.UPSTREAM and branch != "HEAD" \
            and integration_target.same_branch(branch, target):
        return integration_target.DEFAULT_TARGET, SELF_TRACKING
    return target, how


def _gh_prs(cwd: str, branch: str, repo: Optional[str]) -> List[Dict[str, Any]]:
    """The branch's pull requests, as ``gh`` prints them (claunch-sw8kg).

    ``encoding="utf-8"`` is on the call because the branch name and the PR
    titles go through the child's stdout, and cp949 is this machine's locale.

    The ``or "[]"`` this used to carry was the worst fold in the gate: a reader
    thread that died left ``stdout`` None, None became an empty list, and
    ``judge`` read "no pull request of a closed-unmerged head is in the range"
    as ``land``. An unread answer that turns into a definite verdict is the
    failure this gate exists to prevent, so None raises here and main() reports
    CANNOT_TELL.
    """
    cmd = ["gh", "pr", "list", "--head", branch, "--state", "all", "--limit", "100",
           "--json", PR_FIELDS]
    if repo:
        cmd += ["-R", repo]
    out = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                         encoding="utf-8", check=True, timeout=60)
    if out.stdout is None:
        why = (out.stderr or "").strip().splitlines()[-1:] or [""]
        raise ValueError(f"gh output could not be decoded as utf-8 "
                         f"(exit {out.returncode}): {why[0]}")
    data = json.loads(out.stdout or "[]")
    if not isinstance(data, list):
        raise ValueError(f"gh pr list printed {type(data).__name__}, not a list")
    return data


def _own_checkout() -> str:
    """The session's own tree, resolved as the other gates resolve it."""
    try:
        from ..cflow import checkout

        return checkout.own_checkout(None)[0]
    except Exception as exc:  # noqa: BLE001 - no package, no daemon, no session
        from ..config import RealHomeInTest
        from ..daemon.work_location import WorkLocationError
        if isinstance(exc, (WorkLocationError, RealHomeInTest)):
            raise
        return os.getcwd()


def _read_prs(arg: str) -> List[Dict[str, Any]]:
    text = sys.stdin.read() if arg == "-" else open(arg, encoding="utf-8").read()
    data = json.loads(text or "[]")
    if not isinstance(data, list):
        raise ValueError("--prs must hold a JSON list")
    return data


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="claunch gate abandoned-pr",
        description="Does this branch carry commits of a closed-unmerged pull request?")
    parser.add_argument("--repo", help="the checkout to read (default: the session's own)")
    parser.add_argument("--base", default=None,
                        help="the integration target the range starts from "
                             "(default: the branch's upstream, master when there "
                             "is none or it is the branch's own remote copy)")
    parser.add_argument("--branch", help="the PR head branch (default: the checkout's)")
    parser.add_argument("-R", "--gh-repo", dest="gh_repo",
                        help="<host>/<owner>/<repo> for gh (default: gh's own choice)")
    parser.add_argument("--prs", help="the pull requests as JSON ('-' for stdin) "
                                      "instead of asking gh")
    parser.add_argument("--record-head", action="store_true",
                        help="print the checkout's HEAD SHA and exit 0")
    parser.add_argument("--json", action="store_true", help="print the answer as JSON")
    args = parser.parse_args(argv)

    try:
        cwd = args.repo or _own_checkout()
        tip = _git(cwd, "rev-parse", "HEAD")
    except Exception as exc:  # noqa: BLE001 - every failure here is "cannot tell"
        print(f"cannot tell: {exc}", file=sys.stderr)
        return CANNOT_TELL
    if args.record_head:
        # no newline: the wait keeps stdout as it is and the workflow splices
        # it into ``<sha>..HEAD`` (cflow2/runtime.default_probe_runner)
        sys.stdout.write(tip)
        sys.stdout.flush()
        return DECIDED
    try:
        branch = args.branch or _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
        base_ref, base_how = resolve_base(cwd, branch, args.base)
        base = _git(cwd, "merge-base", base_ref, "HEAD")
        listed = _git(cwd, "rev-list", f"{base}..HEAD")
        commits = {line.strip() for line in listed.splitlines() if line.strip()}
        prs = _read_prs(args.prs) if args.prs else _gh_prs(cwd, branch, args.gh_repo)
    except Exception as exc:  # noqa: BLE001
        why = exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError) \
            and exc.stderr else str(exc)
        print(f"cannot tell: {why}", file=sys.stderr)
        return CANNOT_TELL
    answer = judge(tip, commits, prs)
    answer.update({"tip": tip, "base": base, "base_ref": base_ref, "base_how": base_how,
                   "branch": branch, "range": len(commits)})
    print(f"verdict: {answer['verdict']}")
    if args.json:
        print(json.dumps(answer, ensure_ascii=False))
    else:
        print(answer["why"])
        print(f"base: {base_ref} ({base_how}) merge-base {base}, {len(commits)} commit(s)")
        for p in answer["prs"]:
            print(f"  #{p.get('number')} {p.get('state')} head {p.get('headRefOid')} "
                  f"{p.get('url') or ''}".rstrip())
    return DECIDED


if __name__ == "__main__":
    raise SystemExit(main())
