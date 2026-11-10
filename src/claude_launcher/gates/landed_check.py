"""Did this worker's branch actually land, or is it only *asked* to land?

``improv-worker`` used to end a round the moment the request was filed.
``integration-request`` froze the branch, sent the parent a nudge, and went
straight to ``wrapup`` -- which then told the session to kill itself. The
round was ``done`` while the branch was still sitting in somebody else's
queue, and ``wrapup`` said so out loud: "착지 확인은 이 회차의 완료 조건이
아니다". So a round could be filed as finished and the work never reach the
integration target at all -- a rejected request, a rebase asked for and never
answered, a leader that swept the batch and dropped this one branch. Nothing
noticed, because the session that would have noticed was already dead.

This is the machine half of closing that hole. The fact is already in git.

"Some other branch contains my tip" is the obvious question and it is the
wrong one -- measured, on a live mesh: worker s133 froze ``1a7b9dd`` with
nothing landed, and its own child s140 was stacked on top of it, so a
containment test answered "landed". A branch that *descends from* this tip has
integrated nothing; in a nested arrangement, children stacked on a parent are
the normal shape rather than an edge case, so that reading is false green
exactly where the workflow is most complicated.

The contract this workflow states everywhere is a ``--no-ff`` merge, and that
is what makes the question exact: a merge took this branch in iff some
**merge commit** on another branch lists this tip among its parents. A child
stacked on the tip adds an ordinary single-parent commit and is excluded.

    git rev-list --parents --merges <my tip>..<B>   ->  a parent == <my tip>?

A leader does still fast-forward now and then (``8337cd2e`` was landed that
way), and a fast-forward leaves no merge commit. So the same no-argument form
also reads the one landing a stacked child cannot fake: the local
``master`` (:data:`DEFAULT_TARGET`) contains the tip. A child stacked on the
tip is on its own branch, not on master, so it stays "not yet"; a nested
worker's landing is a ``--no-ff`` merge on its parent's branch and is found by
the scan. The target is not pinned, so this does not reintroduce the
master-only reading ``merge_ready.py`` was cured of.

Exit code 0 = landed, 1 = not yet, 2 = could not tell.

``--landing`` (the v2 run's ``data.landing``) also says *which repository*
the question is about. When the checkout resolved here is a different one --
its ``<remote>`` URL is not the record's ``repo``, or the record's ``tip`` is
not a commit here -- the answer is 2, not 1: a session standing in one
repository whose branch lives in another would otherwise read "not yet" until
the wait's 24-hour clock ran out, because "not yet" never turns undecidable
(gds6-zvwm.1).

``--target`` narrows the question to one branch and asks plain ancestry
instead, which is what a nested worker wants (its target is the parent's
branch, not master). Left off, the merge-parent scan runs over every other
local branch and the fast-forward check runs against master: the check has to
be correct from a static ``verify`` string that cannot know whether this
particular run reports to the leader or to a middle worker.

A branch that never got a commit of its own has its tip inside master from the
start, which is indistinguishable in the graph from a fast-forward landing.
The reflog tells them apart: if the branch has never moved off the commit it
was created at, the fast-forward reading is refused (exit 2). Where the reflog
is gone (a fresh clone, an expired log) that guard cannot run and a tip
contained in master reads as landed -- the exposure is a round with no
commits, which ``rebase`` already ends with "nothing to land".

What this does NOT prove, kept honest in the same spirit as
``deploy_check.py``: that what landed is what was *reviewed*. A leader who
merges and then reverts still leaves the merge in history. A squash or a
rewrite lands the same change under a different sha and reads here as "not
yet" -- the worker then has a rewritten history to explain, which is exactly
the case the step's ``done_when`` asks it to spell out by hand. What this
closes is the cheaper failure, the one that kept happening: the round ends
with the branch nowhere.

It lives in the package, not under this repository's ``tools/``, because the
workflow that asks it ships to every repository. ``improv-worker-v2``'s
landed-wait probe used to name ``tools/landed_check.py`` by relative path, and
in a repository without that file python exited 2 -- the same code as "could
not tell" -- so every round elsewhere ended at the landed-unclear question
(claunch-eyajw, claunch-bxxji). The probe now runs ``claunch gate
landed-check`` (:mod:`claude_launcher.cli_gate`); ``tools/landed_check.py``
stays as the checkout's entry point for this repository's own gates.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Tuple

CANNOT_TELL = 2


#: The integration target assumed when ``--target`` is not named. Used for one
#: purpose only: recognising a checkout standing ON the target, where the
#: question this gate asks has no answer. ``merge_ready.py`` spells the same
#: default for the same reason.
DEFAULT_TARGET = "master"


def _resolve_repo(explicit: Optional[str]) -> Tuple[Path, str]:
    """Which checkout to ask about, and how we came to think so.

    ``--repo`` wins outright, so tests and hand-runs are never at the mercy of
    a daemon; that precedence lives in ``own_checkout`` so all three answers
    are decided in one place. With it omitted the run's directory is no
    longer assumed to be this session's own tree: :func:`claude_launcher.cflow.checkout.own_checkout`
    asks the daemon where the session stands. Any failure -- no package, no
    daemon, an unmanaged session -- falls back to the working directory, which
    is what this always did, so nothing that worked stops.
    """
    try:
        from ..cflow import checkout

        where, how = checkout.own_checkout(explicit)
        return Path(where), how
    except Exception:
        # No package, no daemon, no managed session: the answer every caller
        # gave before this existed.
        return Path(explicit or ".").resolve(), "named" if explicit else "run cwd"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    # git writes UTF-8 (Korean subjects on this board); the locale codec would
    # kill the reader thread and leave partial output behind an exit code of 0
    # (claunch-gds6-subprocess-decode-cp949-ja5ih).
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )


def _own_branch(repo: Path) -> Optional[str]:
    """The branch HEAD is on, or None when HEAD is detached."""
    proc = _git(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _containing_branches(repo: Path, tip: str) -> List[str]:
    """Every local branch whose history includes ``tip``."""
    proc = _git(
        repo, "branch", "--contains", tip, "--format=%(refname:short)"
    )
    if proc.returncode != 0:
        raise LookupError(
            f"git could not list branches containing {tip!r}: "
            f"{proc.stderr.strip() or 'unknown error'}"
        )
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _merged_by(repo: Path, tip: str, branch: str) -> bool:
    """Does ``branch`` carry a merge commit that took ``tip`` in?

    The range is ``tip..branch``, so this reads only what ``branch`` added
    beyond this tip -- and a merge that took us in is in there by definition.
    A child branch stacked on ``tip`` adds single-parent commits, which
    ``--merges`` drops, which is the whole point of asking it this way.
    """
    proc = _git(
        repo, "rev-list", "--parents", "--merges", f"{tip}..{branch}"
    )
    if proc.returncode != 0:
        raise LookupError(
            f"git could not walk {tip}..{branch}: "
            f"{proc.stderr.strip() or 'unknown error'}"
        )
    for line in proc.stdout.splitlines():
        # "<commit> <parent1> <parent2> ..." -- we are a parent, not the commit
        if tip in line.split()[1:]:
            return True
    return False


def _never_advanced(repo: Path, branch: str, tip: str) -> bool:
    """True when ``branch`` still stands on the commit it was created at.

    The oldest reflog entry is the branch's creation point; if it is the tip,
    the branch has no commit of its own. An unreadable or empty reflog is
    "not known", answered False so the caller falls back to the plain reading.
    """
    proc = _git(repo, "reflog", "show", "--format=%H", f"refs/heads/{branch}")
    if proc.returncode != 0:
        return False
    hashes = [h.strip() for h in proc.stdout.splitlines() if h.strip()]
    return bool(hashes) and hashes[-1] == tip


def _fetch_target(repo: Path, target: str) -> Tuple[Optional[str], str]:
    """Fetch the remote that ``target`` tracks, so the answer is current.

    A landing that happened as a pull request lives on the remote base and is
    not in this repository until fetched -- a gate that asked the stale
    remote-tracking ref would answer "not yet" forever, on a clock, in an
    idle session. ``target`` may be spelled ``@{upstream}``; git expands it to
    ``<remote>/<branch>`` and the remote is the prefix that names one of this
    repository's remotes (longest first: a remote may itself contain ``/``).

    Returns ``(remote, expanded name)`` on success and ``(None, why)`` when
    there is nothing to fetch -- a local-only target is not an error of the
    fetch but a wrong question, and the caller reports it as "cannot tell"
    rather than quietly measuring a ref nobody refreshed.
    """
    full = _git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", target)
    name = full.stdout.strip() if full.returncode == 0 and full.stdout.strip() else target
    remotes = _git(repo, "remote")
    if remotes.returncode != 0:
        return None, f"git could not list remotes: {remotes.stderr.strip() or 'unknown error'}"
    names = sorted((r.strip() for r in remotes.stdout.splitlines() if r.strip()), key=len, reverse=True)
    for remote in names:
        if name.startswith(remote + "/"):
            proc = _git(repo, "fetch", "-q", remote)
            if proc.returncode != 0:
                return None, f"git fetch {remote} failed: {proc.stderr.strip() or 'unknown error'}"
            return remote, name
    return None, (
        f"{target!r} ({name}) is not a remote-tracking branch of this repository "
        f"(remotes: {', '.join(names) or 'none'}), so --fetch has nothing to fetch"
    )


#: The probe environment variable that carries ``data.landing`` (cflow v2
#: probes get top-level data as ``CFLOW_DATA_<NAME>``, maps as JSON).
LANDING_ENV = "CFLOW_DATA_LANDING"
#: ``--landing`` given without a value: read :data:`LANDING_ENV`.
LANDING_FROM_ENV = object()


def _parse_landing(text: object) -> Tuple[Optional[dict], Optional[str]]:
    """``(record, why)`` from ``--landing``'s value: the record (or None when
    there is none) and why it cannot be read."""
    if text is LANDING_FROM_ENV:
        text = os.environ.get(LANDING_ENV, "")
    text = (str(text or "")).strip()
    if not text or text == "null":
        return None, None
    try:
        rec = json.loads(text)
    except ValueError as exc:
        return None, f"--landing is not JSON: {exc}"
    if rec is None:
        return None, None
    if not isinstance(rec, dict):
        return None, f"--landing must be a JSON object, got {type(rec).__name__}"
    return rec, None


def _repo_slug(url: str) -> Optional[str]:
    """``host/owner/repo`` (lowercase) for a remote URL, the spelling
    ``pr-preflight`` records as ``data.landing.repo``; None for a local path
    remote, which names no repository to compare."""
    try:
        from ..ghcli import parse_remote_url
    except Exception:
        return None
    host, path = parse_remote_url(url)
    if not host or not path:
        return None
    return f"{host}/{path}".strip("/").lower()


def _landing_mismatch(repo: Path, how: str, rec: dict) -> Optional[str]:
    """Why ``repo`` is not the repository the landing record is about, or None.

    The probe asks about the checkout it resolves (the session's own, or the
    run's directory), and the record says where the branch was published.
    When a session stands in one repository and its branch lives in another
    (gds6-zvwm.1: a gds6 session landing a claunch branch), the question
    "does <remote>/<base> contain my HEAD" is asked of the wrong HEAD and
    answers "not yet" forever -- 1, not 2, so the wait never turns
    undecidable and the round sits out its 24-hour clock. Each fact below
    that contradicts the record makes the answer "cannot tell" instead.
    A fact that cannot be read (no ``repo`` in the record, a local-path
    remote) is no contradiction: the check stays as it was.
    """
    want = str(rec.get("repo") or "").strip().strip("/").lower()
    remote = str(rec.get("remote") or "").strip()
    if want and remote:
        proc = _git(repo, "remote", "get-url", remote)
        if proc.returncode != 0:
            return (f"the landing record names remote {remote!r} of {want}, "
                    f"and this checkout ({repo}, {how}) has no such remote")
        have = _repo_slug(proc.stdout.strip())
        if have is not None and have != want:
            return (f"this checkout ({repo}, {how}) is {have}, but the landing "
                    f"record is about {want} -- the branch lives in another "
                    f"repository. Run the check there (--repo <that worktree>)")
    tip = str(rec.get("tip") or "").strip()
    if tip and _git(repo, "cat-file", "-e", f"{tip}^{{commit}}").returncode != 0:
        return (f"the landing record's tip {tip[:12]} is not a commit in this "
                f"checkout ({repo}, {how}) -- the branch lives in another "
                f"repository. Run the check there (--repo <that worktree>)")
    return None


def _apply_landing(args: argparse.Namespace) -> Optional[str]:
    """Turn ``--landing`` (the v2 run's ``data.landing`` as JSON) into the
    question to ask. A PR landing is merged on the remote base -- the merge
    commit is not here until fetched, and the local default question would
    read "not yet" forever -- so it asks ``<remote>/<base>`` with a fetch.
    Returns why it cannot tell, or None."""
    rec, why = _parse_landing(args.landing)
    if why or rec is None:
        return why
    if rec.get("medium") != "pr" or args.target:
        return None
    remote, base = rec.get("remote"), rec.get("base")
    if not remote or not base:
        return (f"the landing record says medium 'pr' but names no remote/base "
                f"(remote={remote!r}, base={base!r})")
    args.target = f"{remote}/{base}"
    args.fetch = True
    return None


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo",
        default=None,
        help=(
            "repository to ask about. Omitted: this session's own checkout as "
            "the daemon records it, falling back to the working directory"
        ),
    )
    parser.add_argument(
        "--target",
        default=None,
        help=(
            "the integration target this branch was requested into "
            "(a nested worker's is its parent's branch, not master). "
            "Omitted: any branch but this one counts."
        ),
    )
    parser.add_argument(
        "--fetch",
        action="store_true",
        help=(
            "fetch the remote --target tracks before asking. For a landing "
            "that happens as a pull request on the remote base (--target "
            "@{upstream} in improv-worker-remote): the merge commit is not in "
            "this repository until fetched, and a static checklist command "
            "has no other way to refresh it. Requires --target naming a "
            "remote-tracking branch; anything else cannot tell."
        ),
    )
    parser.add_argument(
        "--landing",
        nargs="?",
        const=LANDING_FROM_ENV,
        default=None,
        help=(
            "the run's landing record as JSON ({medium, remote, base, ...}). "
            "Given with no value it is read from the environment variable "
            f"{LANDING_ENV}, which a v2 wait probe carries -- improv-worker-v2 "
            "passes it that way so no shell has to expand it (cmd.exe does "
            "not read $VAR). medium 'pr' means "
            "the leader merged the pull request on the remote base, so the "
            "question becomes --target <remote>/<base> --fetch; any other "
            "medium (or null) leaves the local question as it is. An explicit "
            "--target wins over the record. When the record names a repo "
            "(host/owner/repo) its remote here does not point at, or a tip "
            "this checkout does not have, the answer is 2 (cannot tell): the "
            "branch lives in another repository (gds6-zvwm.1)."
        ),
    )
    args = parser.parse_args(argv)
    if args.landing is not None:
        why = _apply_landing(args)
        if why:
            print(f"cannot tell: {why}", file=sys.stderr)
            return CANNOT_TELL
    repo, how = _resolve_repo(args.repo)
    if args.landing is not None:
        rec, _ = _parse_landing(args.landing)
        why = _landing_mismatch(repo, how, rec) if rec else None
        if why:
            print(f"cannot tell: {why}", file=sys.stderr)
            return CANNOT_TELL

    if args.fetch:
        if not args.target:
            print("--fetch needs --target <remote-tracking branch>", file=sys.stderr)
            return CANNOT_TELL
        remote, why = _fetch_target(repo, args.target)
        if remote is None:
            print(f"cannot tell: {why}", file=sys.stderr)
            return CANNOT_TELL

    tip_proc = _git(repo, "rev-parse", "HEAD")
    if tip_proc.returncode != 0:
        print(
            f"could not read HEAD in {repo}: "
            f"{tip_proc.stderr.strip() or 'not a repository?'}",
            file=sys.stderr,
        )
        return CANNOT_TELL
    tip = tip_proc.stdout.strip()
    mine = _own_branch(repo)

    # The question has no answer when this checkout IS the integration target:
    # nothing merges master into anything, so the merge-parent scan below finds
    # no holder and says "not yet", and the --target path says "landed" because
    # a branch trivially contains itself. Both are confident and both are
    # wrong, and the cost of that is measured -- a worker whose branch had in
    # fact landed (774c964, ^2 b847cb7) read "not yet" and spent a round
    # looking for the fault in its own branch. Naming the real cause is worth
    # more here than either verdict.
    target_name = args.target or DEFAULT_TARGET
    if mine is not None and mine == target_name:
        print(
            f"cannot tell: this checkout ({repo}, {how}) is on {mine}, which "
            f"is the integration target itself -- 'did it land' has no answer "
            f"for the branch everything lands INTO. Ask about the candidate "
            f"branch: run this in that branch's worktree, or pass --repo "
            f"<that worktree>.",
            file=sys.stderr,
        )
        return CANNOT_TELL

    if args.target:
        probe = _git(
            repo, "merge-base", "--is-ancestor", tip, args.target
        )
        if probe.returncode == 0:
            print(f"landed: {args.target} contains {tip[:12]}")
            return 0
        # An unreadable target is not the answer "not yet".
        if _git(repo, "rev-parse", "--verify", args.target).returncode != 0:
            print(
                f"no such branch {args.target!r} in {repo} — cannot tell "
                "whether it landed",
                file=sys.stderr,
            )
            return CANNOT_TELL
        print(f"not yet: {args.target} does not contain {tip[:12]}")
        return 1

    try:
        candidates = [b for b in _containing_branches(repo, tip) if b != mine]
        holders = [b for b in candidates if _merged_by(repo, tip, b)]
    except LookupError as exc:
        print(str(exc), file=sys.stderr)
        return CANNOT_TELL

    if not holders and _git(repo, "rev-parse", "--verify", "--quiet", DEFAULT_TARGET).returncode == 0:
        if _git(repo, "merge-base", "--is-ancestor", tip, DEFAULT_TARGET).returncode == 0:
            if mine is not None and _never_advanced(repo, mine, tip):
                print(
                    f"cannot tell: {mine} has no commit of its own -- {tip[:12]} "
                    f"is in {DEFAULT_TARGET} because the branch was cut from it, "
                    f"which is not a landing",
                    file=sys.stderr,
                )
                return CANNOT_TELL
            print(f"landed: {DEFAULT_TARGET} contains {tip[:12]} (fast-forward)")
            return 0

    if holders:
        # Every branch rebased onto the landing carries that merge too, so the
        # list can run long; the fact is the first one, not the census.
        shown = ", ".join(holders[:3])
        rest = f" (+{len(holders) - 3} more)" if len(holders) > 3 else ""
        print(f"landed: {tip[:12]} was merged into {shown}{rest}")
        return 0
    where = f"branch {mine}" if mine else "detached HEAD"
    detail = ""
    if candidates:
        # Worth naming: these are the stacked children that made the naive
        # containment test answer "landed" when nothing had.
        detail = (
            f" ({len(candidates)} branch(es) descend from it without merging "
            f"it: {', '.join(candidates)})"
        )
    print(f"not yet: no merge on any branch but {where} took {tip[:12]} in{detail}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
