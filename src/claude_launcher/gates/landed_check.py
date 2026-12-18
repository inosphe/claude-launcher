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

A *local* medium's merge is asked of the local branch the record's base names
(``origin/master`` -> ``master``), because a local landing never pushes. That
comparison is one-way, so the record's own base is kept as a second ref and
asked when the first does not hold the merge: a checkout whose local branch is
behind the remote (another machine landed the same work, or this clone only
fetched) has the merge on ``origin/master`` and nothing on ``master``, and
answering from the local ref alone reported "not here" as "nowhere"
(claunch-ustcm.2). The verdict names the ref it found the merge on.

``--landing`` (the v2 run's ``data.landing``) also says *which repository*
the question is about. When the checkout resolved here is a different one --
its ``<remote>`` URL is not the record's ``repo``, or the record's ``tip`` is
not a commit here -- the gate asks the question in a checkout of the record's
own repository instead of answering 2 (gds6-zvwm.3.1): the record's
``worktree`` when it names one, else the worktree the daemon's inventory
reports for that repository at that tip, else the worktree this session
stands in among that repository's. Before that lookup existed, a session
standing in one repository whose branch lives in another read "not yet" until
the wait's 24-hour clock ran out (1 never turns undecidable), or -- once
``--landing`` was compared against the checkout -- answered 2 on every poll
and stopped the round at a person's question even though git had the landing
(gds6-zvwm.1, gds6-zvwm.3.1). Only when no such checkout can be found does the
answer stay 2, and the sentence then says what was searched.

``--tip`` asks the question about a commit the caller names rather than about
this checkout's HEAD. It exists for the one place the workflow asks *an agent*
whether a round already landed: ``improv-worker-v2``'s ``no-target`` branch,
where nobody would take the landing request and the agent may report the
round as ``landed`` only if the commit it names is already in the target
(claunch-gukrf). Naming the commit is what makes that a machine answer
instead of an agent's recollection: a tip this checkout does not have is
``cannot tell`` (2), never ``not yet`` and never ``landed``. The rest of the
question -- merge-parent scan, fast-forward reading, ``--target``/``--fetch``
-- is unchanged, so the agent's answer and the workflow's own ``landed-wait``
probe cannot disagree about what "landed" means.

``--target`` narrows the question to one branch and asks plain ancestry
instead, which is what a nested worker wants (its target is the parent's
branch, not master). Left off, the merge-parent scan runs over every other
local branch and the fast-forward check runs against master: the check has to
be correct from a static ``verify`` string that cannot know whether this
particular run reports to the leader or to a middle worker.

Ancestry is reflexive, so ``--target`` naming the branch this checkout stands
on is not a question with an answer: it is trivially true. That makes the one
reading this whole module refuses -- "landed" for a branch nobody merged --
the *default* answer for a checkout standing on the integration target. The
guard against it compares the target against the branch HEAD is on, and it
compared them as spelled, so ``--target origin/master`` -- the spelling the
workflow's own probes use -- walked past it and answered ``landed:
origin/master contains <that checkout's own tip>`` for a round whose branch
had not landed at all (claunch-landed-check-wrong-checkout-og8ts). Every
spelling that resolves to a local branch is read as that branch now.

That defect had a second half, and it is why the sentence changed too: the
verdict named the target and the commit but never the checkout it measured,
so a worker reading it could not tell that the answer was about a different
tree's HEAD than the branch it had frozen. Every verdict line now ends with
``-- asked in <checkout> (<how>) about <tip>``.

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
    except Exception as exc:
        from ..config import RealHomeInTest
        from ..daemon.work_location import WorkLocationError
        if isinstance(exc, (WorkLocationError, RealHomeInTest)):
            raise
        # No package, no daemon, no managed session: the answer every caller
        # gave before this existed.
        return Path(explicit or ".").resolve(), "named" if explicit else "run cwd"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    # git writes UTF-8 (Korean subjects on this board); the locale codec would
    # kill the reader thread and leave partial output behind an exit code of 0
    # (claunch-gds6-subprocess-decode-cp949-ja5ih).
    # Strict UTF-8, no ``errors="replace"`` (claunch-sw8kg): U+FFFD in a ref
    # or a path parses and then names something git never said. Output that
    # cannot be decoded comes back as a failed call (127, the code a missing
    # git gives) with the reason in stderr, so every caller's
    # ``returncode`` check reads it as "could not ask" -- never as an answer.
    argv = ["git", "-C", str(repo), *args]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              encoding="utf-8")
    except UnicodeDecodeError as exc:  # POSIX decodes in communicate()
        return subprocess.CompletedProcess(
            argv, 127, "", f"git output is not utf-8: {exc}")
    if proc.stdout is None or proc.stderr is None:  # Windows: reader died
        tail = (proc.stderr or "").strip().splitlines()[-1:] or [""]
        return subprocess.CompletedProcess(
            argv, 127, "",
            f"git output is not utf-8 (exit {proc.returncode}): {tail[0]}")
    return proc


def _own_branch(repo: Path) -> Optional[str]:
    """The branch HEAD is on, or None when HEAD is detached."""
    proc = _git(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _commit_of(repo: Path, ref: str) -> Optional[str]:
    """The commit ``ref`` names, or None when it names none."""
    if not ref:
        return None
    proc = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _lands_on_target(
    repo: Path, mine: Optional[str], target_ref: str, tip: str, head_tip: str
) -> bool:
    """Does this checkout stand ON the integration target?

    Asked two ways, because the checkout can stand there two ways and only one
    of them has a branch name to compare. Round 8 taught the name half to read
    every spelling (``origin/master``, ``refs/heads/master``, ``@{upstream}``);
    round 9 is the half with no name at all -- a detached HEAD, where the old
    ``mine is not None`` short-circuit skipped this guard entirely and the
    ancestry test below then answered "landed" about the target's own tip
    (claunch-sywjb, measured: ``--target master`` on a detached checkout at the
    target's tip returned exit 0 with ``landed: master contains <that tip>``).

    * attached -- the target ref resolves to the local branch HEAD is on;
    * detached -- HEAD's commit IS the target's commit, which is the only
      evidence a nameless checkout leaves.

    The detached half deliberately tests *commit equality* rather than "the
    target contains HEAD". Containment is true for every commit inside the
    target (a detached checkout at an older master commit answers a real
    question), while equality is true only where the checkout cannot tell its
    own branch from the target's.
    """
    if tip != head_tip:
        # ``--tip`` asks about a commit, not about where this checkout stands
        # (claunch-gukrf), so the guard does not apply.
        return False
    if mine is None:
        return tip == _commit_of(repo, target_ref)
    return mine == target_ref or mine == _local_branch_of(repo, target_ref)


def _local_branch_of(repo: Path, target: str) -> Optional[str]:
    """The local branch ``target`` names, or None when it names none.

    ``--target`` is written the way the caller thinks of the integration
    target, and that is rarely the local branch's bare name: the workflow's
    own probes pass ``origin/master`` and ``@{upstream}``. The "this checkout
    IS the target" guard compares against the branch HEAD is on, so it has to
    read every spelling as the branch it names or it silently does not run --
    which is exactly how ``--target origin/master`` answered "landed" for a
    checkout standing on the target (claunch-landed-check-wrong-checkout-og8ts,
    measured: ``--target master`` refused, ``--target origin/master`` returned
    exit 0 with ``landed: origin/master contains <its own tip>``).

    Conservative on purpose: a spelling this cannot resolve returns None and
    leaves the guard off, which is where it always was for that spelling. The
    guard has no answer to give, so a wrong refusal is the worse failure.
    """
    if not target:
        return None
    has_local = (
        lambda branch: _git(
            repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"
        ).returncode == 0
    )
    # The three spellings a branch name appears in: a bare local name, the
    # same name under ``refs/heads/``, and the remote-tracking form
    # ``<remote>/<branch>``. Expansion below covers the symbolic shorthands
    # (``@{upstream}``, ``@``); these are the literal ones, and a bare
    # ``rev-parse`` of ``refs/heads/master`` answers ``master`` only when the
    # caller leaves ``--abbrev-ref`` off, so both spellings are tried here
    # rather than relying on one expansion to normalise them all.
    for prefix in ("refs/heads/", ""):
        if target.startswith(prefix) and len(target) > len(prefix):
            branch = target[len(prefix):] if prefix else target
            if "/" not in branch and has_local(branch):
                return branch
    # ``@{upstream}``, ``origin/master`` and a bare name all expand here; a
    # local branch expands to itself.
    full = _git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", target)
    name = full.stdout.strip() if full.returncode == 0 else ""
    if not name:
        return None
    if name == target and has_local(name):
        return name
    remotes = _git(repo, "remote")
    if remotes.returncode != 0:
        return None
    # A remote's name may itself contain a slash, so the longest prefix wins.
    for remote in sorted(
        (r.strip() for r in remotes.stdout.splitlines() if r.strip()),
        key=len, reverse=True,
    ):
        if name.startswith(remote + "/"):
            branch = name[len(remote) + 1:]
            return branch if branch and has_local(branch) else None
    return None


def _containing_branches(repo: Path, tip: str) -> List[str]:
    """Every local branch whose history includes ``tip``.

    ``for-each-ref`` rather than ``git branch --contains``: the latter's output
    is for people, and on a detached HEAD it lists a ``(HEAD detached at ...)``
    pseudo-entry among the branch names. Reading that as a branch name sends it
    to ``_merged_by``, whose ``rev-list <tip>..(HEAD detached at ...)`` dies on
    git's own argument parser -- so on a detached checkout this gate answered
    with a git error where it owed a verdict, and the error only looked like
    ``cannot tell`` because that is also exit 2 (claunch-sywjb).
    """
    proc = _git(
        repo, "for-each-ref", f"--contains={tip}",
        "--format=%(refname:short)", "refs/heads/",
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


def _same_repo(have: str, want: str) -> bool:
    """Do ``have`` (a :func:`_repo_slug`, ``host/owner/repo``) and ``want``
    (the record's ``repo``) name one repository?

    ``want`` may leave the host out: ``owner/repo`` is what ``gh -R`` takes
    and what a round reports when it copies the PR's repository by hand, and
    it named github.ncsoft.com/RnIAgentDev/claunch itself when claunch-2cqjp's
    probe called its own checkout another repository three times
    (claunch-qyl62). Only the host may be missing; a different owner or
    repository is still another repository.
    """
    have, want = have.lower(), want.lower()
    if have == want:
        return True
    return want.count("/") == 1 and have.split("/", 1)[-1] == want


def _landing_mismatch(repo: Path, how: str, rec: dict) -> Optional[str]:
    """Why ``repo`` is not the repository the landing record is about, or None.

    The probe asks about the checkout it resolves (the session's own, or the
    run's directory), and the record says where the branch was published.
    When a session stands in one repository and its branch lives in another
    (gds6-zvwm.1: a gds6 session landing a claunch branch), the question
    "does <remote>/<base> contain my HEAD" is asked of the wrong HEAD and
    answers "not yet" forever -- 1, not 2, so the wait never turns
    undecidable and the round sits out its 24-hour clock. Each fact below
    that contradicts the record names that instead of answering, and the
    caller then asks the same question in a checkout of the record's own
    repository (:func:`_checkout_for_record`, gds6-zvwm.3.1).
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
        if have is not None and not _same_repo(have, want):
            return (f"this checkout ({repo}, {how}) is {have}, but the landing "
                    f"record is about {want} -- the branch lives in another "
                    f"repository")
    tip = str(rec.get("tip") or "").strip()
    if tip and _git(repo, "cat-file", "-e", f"{tip}^{{commit}}").returncode != 0:
        return (f"the landing record's tip {tip[:12]} is not a commit in this "
                f"checkout ({repo}, {how}) -- the branch lives in another "
                f"repository")
    return None


#: The daemon route that lists the launcher worktrees of every repository the
#: fleet has touched (:mod:`claude_launcher.daemon.worktree_inventory`). It is
#: how a gate that runs in one repository finds a checkout of another: the
#: daemon is the only holder of that map (gds6-zvwm.3.1).
WORKTREES_PATH = "/api/worktrees"
#: Ceiling on that call. The route walks every repository the fleet has touched
#: (measured at 1.9s for about 560 worktrees of two repositories), so the 3s a
#: status probe uses is not enough for it; this is spent only on the path where
#: the record's repository is not this checkout.
WORKTREES_TIMEOUT = 10.0


#: The probe environment variable that carries ``data.commit`` -- the run's own
#: frozen tip. ``data.landing`` records where and how a landing happens, not
#: which commit it is about (that is this run's ``commit`` step's answer), so a
#: probe searching another repository for the branch needs both.
COMMIT_ENV = "CFLOW_DATA_COMMIT"
#: ``--tip`` given without a value: read the run's commit record
#: (:data:`COMMIT_ENV`). Same reason ``--landing`` has a bare form: a v2 probe
#: carries the map as JSON in the environment instead of an argument no shell
#: has to expand (cmd.exe does not read ``$VAR``).
TIP_FROM_ENV = object()


def _record_tip(rec: dict) -> str:
    """The commit the landing is about: the record's own ``tip``, else the
    run's ``data.commit.tip`` from the probe environment (empty when neither)."""
    tip = str(rec.get("tip") or "").strip()
    if tip:
        return tip
    return commit_tip_from_env()


def commit_tip_from_env() -> str:
    """``data.commit.tip`` from :data:`COMMIT_ENV` (empty when absent or
    unreadable). The workflow's probe environment carries the run's commit
    step result there as JSON."""
    raw = (os.environ.get(COMMIT_ENV) or "").strip()
    if not raw or raw == "null":
        return ""
    try:
        doc = json.loads(raw)
    except ValueError:
        return ""
    return str(doc.get("tip") or "").strip() if isinstance(doc, dict) else ""


def _record_worktrees() -> Tuple[List[dict], str]:
    """Every launcher worktree the daemon knows, flattened to
    ``{root, path, head, branch, sessions}`` rows -- or ``([], why)``.

    Degrades quietly, like every other best-effort lookup in this workflow: no
    daemon, an old daemon without the route, an unreadable answer all leave the
    caller exactly where it was before this existed.
    """
    try:
        from .. import daemon_client
    except Exception:  # noqa: BLE001 - no package, no client
        return [], "the claunch daemon client is not importable"
    client = daemon_client.connect()
    if client is None:
        # connect() answers None both for "nothing is running" and for "it is
        # too busy to answer"; the sentence has to allow for both.
        return [], "the claunch daemon did not answer (not running, or too busy)"
    try:
        doc = client.get(WORKTREES_PATH, timeout=WORKTREES_TIMEOUT) or {}
    except daemon_client.DaemonClientError as exc:
        return [], f"the daemon did not answer ({exc})"
    repos = doc.get("repos") if isinstance(doc, dict) else None
    if not isinstance(repos, list):
        return [], "the daemon's worktree inventory was unreadable"
    rows: List[dict] = []
    for repo in repos:
        if not isinstance(repo, dict):
            continue
        root = str(repo.get("root") or "")
        worktrees = repo.get("worktrees")
        if not root or not isinstance(worktrees, list):
            continue
        for row in worktrees:
            if isinstance(row, dict) and row.get("path"):
                rows.append({**row, "root": root})
    return rows, ""


def _target_refs(rec: dict) -> List[str]:
    """The refs that would hold this record's landing, most likely first."""
    base = str(rec.get("base") or "").strip()
    remote = str(rec.get("remote") or "").strip()
    refs: List[str] = []
    if remote and base:
        refs.append(f"{remote}/{base}")
    if base and base not in refs:
        refs.append(base)
    if DEFAULT_TARGET not in refs:
        refs.append(DEFAULT_TARGET)
    return refs


def _checkout_for_record(rec: dict) -> Tuple[Optional[Path], str]:
    """A checkout of the repository the landing record names, or ``(None, why)``.

    The order is evidence first: the record's own ``worktree`` when a run
    recorded one, then a worktree whose HEAD *carries* the frozen tip (the
    branch this round froze is checked out where it was committed, and after a
    rework its head is a descendant of that tip), then the worktree this
    session stands in among that repository's -- the same session that filed
    the landing is the one asking. A candidate has to be a checkout of the
    record's repository (one of its remote URLs spells the record's ``repo``)
    and to hold the record's tip, so a name collision cannot move the question
    into an unrelated tree.

    A head that *descends* from the tip outranks a head that equals it
    (gds6-bjqm). ``data.landing.tip`` is written when the pull request opens;
    a review rework pushes another commit onto the same branch and never
    rewrites the record, so the stale tip is an ancestor of what was actually
    pushed. Matching only the exact tip missed the branch's own worktree and
    answered "no checkout carrying the tip is known here" (exit 2, a person's
    question) although the landing had happened.

    Descendants are split by whether the integration target already holds
    them, and the ones it does *not* hold are asked first (s6535-rev's review
    of the first cut). Descending from the tip is not the same as being the
    branch: a child cut from the frozen tip and merged into master is also a
    descendant, and if the inventory lists its worktree first an undivided
    "descendants first" read that child's head as the landing -- "landed" for
    a commit nobody merged, while the branch's own head was still unmerged.
    The answer must not depend on the order the daemon happens to list
    worktrees in. A descendant the target already holds is still preferred
    over an exact-tip copy (a preview checkout left at the old commit would
    otherwise read "landed" for a commit nobody merged), and the exact tip
    stays last among the holders of the tip.

    Only rows of the record's own repository are probed: the inventory is a
    fleet-wide list (hundreds of worktrees across repositories), and a
    ``git merge-base`` per row for repositories the record is not about is
    work that cannot change the answer -- 2.48s of it on a live fleet, in a
    probe the workflow polls every 60 seconds. Rows sharing a ``root`` are
    classified once per repository, by the remotes that root carries.
    """
    want = str(rec.get("repo") or "").strip().strip("/").lower()
    tip = _record_tip(rec)
    session = (os.environ.get("CLAUNCH_SESSION") or "").strip()

    def usable(path: Path) -> bool:
        if not path or not str(path) or not path.is_dir():
            return False
        if want and not _is_record_repo(path, want):
            return False
        return not tip or _git(
            path, "cat-file", "-e", f"{tip}^{{commit}}").returncode == 0

    named = str(rec.get("worktree") or "").strip()
    if named and usable(Path(named)):
        return Path(named), "the landing record's worktree"
    rows, why = _record_worktrees()
    if not rows:
        return None, why

    root_ok: dict = {}

    def in_record_repo(row: dict) -> bool:
        if not want:
            return True
        root = str(row.get("root") or "")
        if root not in root_ok:
            path = Path(root)
            root_ok[root] = path.is_dir() and _is_record_repo(path, want)
        return root_ok[root]

    target_refs: List[str] = []

    def held_by_target(path: Path, head: str) -> bool:
        if not target_refs:
            target_refs.extend(
                ref for ref in _target_refs(rec)
                if _git(path, "rev-parse", "--verify", "--quiet",
                        ref).returncode == 0)
        return any(
            _git(path, "merge-base", "--is-ancestor", head, ref).returncode == 0
            for ref in target_refs)

    def stands(row: dict) -> str:
        """``'unlanded'``/``'landed'``/``'exact'`` -- how this HEAD holds the
        tip -- or ``''`` when it does not hold it at all."""
        head = str(row.get("head") or "").strip()
        if not tip or not head:
            return ""
        if head.startswith(tip[:12]):
            return "exact"
        path = Path(str(row.get("path") or ""))
        if not path.is_dir() or not in_record_repo(row):
            return ""
        if _git(path, "merge-base", "--is-ancestor",
                tip, head).returncode != 0:
            return ""
        return "landed" if held_by_target(path, head) else "unlanded"

    groups: dict = {"unlanded": [], "landed": [], "exact": []}
    mine: List[dict] = []
    for row in rows:
        if session and any(isinstance(s, dict) and s.get("name") == session
                           for s in (row.get("sessions") or [])):
            mine.append(row)
        relation = stands(row)
        if relation:
            groups[relation].append(row)
    for row in (groups["unlanded"] + groups["landed"] + groups["exact"] + mine):
        path = Path(str(row.get("path") or ""))
        if usable(path):
            return path, "the daemon's worktree inventory"
    label = want or "the record's repository"
    return None, (
        f"no checkout of {label} carrying the record's tip "
        f"{tip[:12] or '(none named)'} is known here "
        f"({len(rows)} worktree(s) searched)")


#: The ``how`` :func:`_resolve_repo` reports for an explicit ``--repo``
#: (``checkout.NAMED``). A named checkout is the caller's answer and is never
#: moved.
NAMED_HOW = "named"


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def _record_checkout_elsewhere(repo: Path, rec: dict) -> Optional[Tuple[Path, str, str]]:
    """``(checkout, how, why)`` when the record is about this repository but
    another checkout of it, else None (claunch-rr6ij).

    :func:`_landing_mismatch` only catches a record about another
    *repository*. Two worktrees of one repository share their objects, so the
    record's tip is a commit in both and nothing contradicts the record --
    and the question was then asked about the resolved checkout's HEAD. That
    checkout is the run's directory whenever the probe runs without the
    session in its environment (the cflow2 self-extend loop polls from the
    run's store directory, a parent worktree): measured on s7175-qf2, the
    probe read the parent's branch and answered "not yet ee14317311d5"
    (exit 1) for a branch that had landed as a7ecab387776.

    The record says which checkout: its ``worktree`` names it, and its tip
    (or the run's ``data.commit.tip``) is a commit the right HEAD carries.
    So the question moves when the record names a different worktree, or
    when this HEAD neither is nor descends from the tip; it moves only to a
    checkout :func:`_checkout_for_record` vouches for (same repository,
    holds the tip), else it stays where it was.
    """
    named = str(rec.get("worktree") or "").strip()
    elsewhere = bool(named) and not _same_path(Path(named), repo)
    tip = _record_tip(rec)
    if not elsewhere and tip:
        head = _git(repo, "rev-parse", "--verify", "--quiet", "HEAD")
        if head.returncode == 0 and head.stdout.strip():
            elsewhere = _git(repo, "merge-base", "--is-ancestor", tip,
                             head.stdout.strip()).returncode != 0
    if not elsewhere:
        return None
    other, how_other = _checkout_for_record(rec)
    if other is None or _same_path(other, repo):
        return None
    why = (f"the landing record names worktree {named}" if named and
           not _same_path(Path(named), repo) else
           f"HEAD of {repo} does not carry the record's tip {tip[:12]}")
    return other, how_other, why


def _is_record_repo(path: Path, want: str) -> bool:
    """Does ``path`` fetch from the repository ``want`` names?"""
    remotes = _git(path, "remote")
    if remotes.returncode != 0:
        return False
    for remote in (r.strip() for r in remotes.stdout.splitlines()):
        if not remote:
            continue
        url = _git(path, "remote", "get-url", remote)
        if url.returncode != 0:
            continue
        have = _repo_slug(url.stdout.strip())
        if have is not None and _same_repo(have, want):
            return True
    return False


def checkout_holding(branch: str) -> Tuple[Optional[Path], str]:
    """A known checkout whose repository has ``branch``, or ``(None, why)``.

    For the gates that are *told* a branch but resolve a checkout first
    (``tools/merge_ready.py``): when the resolved checkout's repository does
    not have the branch, the branch lives in another repository and no amount
    of looking from here finds it -- git only sees one repository at a time.
    The daemon's worktree inventory is the only map of the rest of the fleet
    (gds6-zvwm.3.1), so this takes the repositories from it and asks git,
    once per repository rather than once per worktree, which of them holds
    ``refs/heads/<branch>``.

    Two repositories holding a branch of the same name is not a case to guess
    at: both are named in the reason and the caller stays where it was. A
    repository is a root, not a worktree, because a branch is usually not
    checked out anywhere and the refs are shared across a repository's
    worktrees.
    """
    rows, why = _record_worktrees()
    if not rows:
        return None, why
    roots: List[Path] = []
    for row in rows:
        root = Path(str(row.get("root") or ""))
        if str(root) and root not in roots and root.is_dir():
            roots.append(root)
    if not roots:
        return None, "the daemon's worktree inventory named no checkout"
    ref = f"refs/heads/{branch}"
    hits = [root for root in roots
            if _git(root, "rev-parse", "--verify", "--quiet", ref).returncode == 0]
    if len(hits) == 1:
        return hits[0], f"the branch lives in another repository; asked {hits[0]}"
    if not hits:
        return None, (f"no repository the daemon knows has a branch {branch!r} "
                      f"({len(roots)} searched)")
    return None, (
        f"two repositories the daemon knows have a branch {branch!r} "
        f"({', '.join(str(h) for h in hits)}) -- name the one to measure "
        f"with --repo")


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
    # claunch-n95vg.1: a stacked record names its parent's branch as the base,
    # but the work can land on the trunk instead -- the PR was retargeted to
    # master, or the stack went straight there. The ``landed`` node asks
    # master and answers "landed" while asking only ``<remote>/<base>`` read
    # "not yet" forever (s7458-n, run 20261130-073915-12b25b). Remember the
    # record's remote default target as a second question; it is answered
    # only when the base does not hold the tip, and never for an explicit
    # --target, which names the ref the caller meant to measure.
    if base != DEFAULT_TARGET:
        args.landing_fallback = f"{remote}/{DEFAULT_TARGET}"
    return None


def _local_landing_target(repo: Path, record: dict, target: Optional[str]) -> Optional[str]:
    """Which ref a *local* medium's merge landed on (claunch-ustcm).

    ``remote-setup`` records ``base`` as the remote-tracking branch a PR would
    target (``origin/master``), but a local medium never pushes: ``self-merge-
    apply`` merges into the local branch of the same name. Comparing the merge
    against ``origin/master`` there reads "not yet" forever -- measured on
    s7091 (merge ``8c8762df6`` landed on ``master`` while ``origin/master`` was
    14 commits behind). The branch is the one the record's base names under an
    actual remote of this repository, and only when this checkout has it as a
    local branch; anything else is left to the caller unchanged, so a base that
    is not ``<remote>/<branch>`` (a stack branch, an explicit name) is asked
    as written.

    ``medium == "pr"`` is not this question: there ``_apply_landing`` has
    already turned the record into ``<remote>/<base>`` plus a fetch, and the
    merge really does land on the remote.
    """
    if record.get("medium") == "pr":
        return None
    if not target or "/" not in target:
        return None
    remotes = _git(repo, "remote").stdout.split()
    remote, _, branch = target.partition("/")
    if remote not in remotes or not branch:
        return None
    if _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
        return None
    return branch


def _merge_target_candidates(record: dict, target: Optional[str],
                             explicit: bool) -> List[str]:
    """The refs to ask about the recorded merge, in the order they are asked.

    The first one is the ref the merge most plausibly landed on; anything
    after it is a second place the same merge can be, asked only because this
    checkout holds the ref. The verdict names whichever ref answered, so a
    reader always sees the evidence it read (claunch-ustcm.2).

    The second place exists because a local landing's comparison is one-way.
    ``_local_landing_target`` moves the question to the local branch, which is
    right for the ordinary shape (the worker merged locally and never
    pushed). The local branch can still be *behind* the remote base -- another
    machine landed the same work, or this checkout only fetched -- and then
    the merge is on ``<remote>/<branch>`` while the local branch has never
    seen it. Answering "not yet" from the local ref alone reports "not here"
    as "nowhere". So the record's own base is kept as a fallback, and only
    when the substitution actually happened: a caller's explicit ``--target``
    is that caller naming the one ref it wants measured.
    """
    primary = target or DEFAULT_TARGET
    refs = [primary]
    raw = str(record.get("base") or "").strip()
    if not explicit and raw and raw != primary and raw not in refs:
        refs.append(raw)
    return refs


def _subject(repo: Path, how: str, tip: str) -> str:
    """The sentence tail that names what the verdict is a fact *about*.

    Every verdict here is a fact about one checkout's one commit, and the
    caller has to be able to tell whether that is the tree it meant. It could
    not: a worktree's gate printed ``landed: origin/master contains
    e0fe3e9369c0`` where that hash was the *main checkout's* HEAD, so a worker
    read its own unmerged branch as landed (claunch-landed-check-wrong-checkout-og8ts).
    The exit code cannot carry the distinction, so the sentence does -- and it
    is a suffix, so every line that was matched by its prefix still matches.
    """
    return f" -- asked in {repo} ({how}) about {tip[:12]}"


def _verdict_on_merge(repo: Path, how: str, merge: str,
                      refs: List[str]) -> int:
    """Did the merge commit the record names reach any of ``refs``?

    The frozen tip is a *proxy* for the landing: what the round needs to know
    is whether the merge that carried its work in is on the integration
    branch. ``self-merge-apply`` names that merge, so when the landing record
    carries it the question is asked of the merge itself -- and stays
    answerable in the one case the proxy cannot answer, a tip a later rebase
    or retip has replaced (gds6-zvwm.3.1, spec 3). A merge this checkout does
    not hold is ``cannot tell`` (2), never "not yet": nothing was measured.

    A ref this checkout lacks is skipped after the first one, with the skip
    said out loud -- a fallback that was never asked must not read as one that
    answered "no". The first ref having no such branch stays ``cannot tell``,
    as it always was: there was nothing of the caller's own naming to measure.
    """
    resolved = _git(repo, "rev-parse", "--verify", "--quiet", f"{merge}^{{commit}}")
    if resolved.returncode != 0 or not resolved.stdout.strip():
        print(
            f"cannot tell: the landing record's merge {merge!r} is not a commit "
            f"in {repo} ({how}), so whether it landed was not measured",
            file=sys.stderr,
        )
        return CANNOT_TELL
    sha = resolved.stdout.strip()
    asked: List[str] = []
    for i, ref in enumerate(refs):
        if _git(repo, "rev-parse", "--verify", "--quiet", ref).returncode != 0:
            if i == 0:
                print(
                    f"cannot tell: no branch {ref!r} in {repo} to compare the merge "
                    f"{sha[:12]} against",
                    file=sys.stderr,
                )
                return CANNOT_TELL
            print(
                f"{ref!r} is not a ref in {repo}, so it was not asked whether it "
                f"holds merge {sha[:12]}",
                file=sys.stderr,
            )
            continue
        asked.append(ref)
        if _git(repo, "merge-base", "--is-ancestor", sha, ref).returncode == 0:
            print(f"landed: {ref} contains merge {sha[:12]}"
                  + _subject(repo, how, sha))
            if i > 0:
                # claunch-ustcm.2.1: the ref that is behind is the first one --
                # the merge was found on ``ref``, so saying ``ref`` "is behind"
                # states the opposite of what was measured.
                print(
                    f"the merge is not on {refs[0]!r}, which this checkout holds, "
                    f"but on {ref!r} -- {refs[0]!r} is behind and the landing "
                    f"happened through the ref that has it",
                    file=sys.stderr,
                )
            elif len(refs) > 1:
                print(
                    f"also asked {', '.join(refs[1:])}; the merge is on {ref!r}",
                    file=sys.stderr,
                )
            return 0
    print(f"not yet: {asked[0]} does not contain merge {sha[:12]}"
          + _subject(repo, how, sha))
    if len(asked) > 1:
        print(
            f"also asked {', '.join(asked[1:])}, which does not contain it either",
            file=sys.stderr,
        )
    return 1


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
        "--tip",
        nargs="?",
        const=TIP_FROM_ENV,
        default=None,
        help=(
            "ask about this commit instead of HEAD (claunch-gukrf: the agent's "
            "answer to the workflow's no-target question names the commit it "
            "claims landed). Given with no value it is read from the run's "
            f"commit record in {COMMIT_ENV} -- the round's own tip, which is "
            "what improv-worker-v2's recheck passes so no shell has to expand "
            "a JSON map. A value this checkout does not hold is 'cannot tell' "
            "(2), never 'not yet' and never 'landed'. Everything else -- "
            "--target, --fetch, the merge-parent scan -- is unchanged."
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
        "--require-clean",
        action="store_true",
        help=(
            "also require the resolved checkout to hold no uncommitted change "
            "to a tracked file (the branch is frozen, so a landing measured "
            "here is a landing of what was reviewed). Done in the checkout the "
            "rest of the question is asked in: the improv-worker-v2 probe used "
            "to run `git diff --quiet` in the shell's directory, which is a "
            "different repository whenever the landing record names one "
            "(gds6-zvwm.3.3)."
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
            "this checkout does not have, the question moves to a checkout of "
            "that repository -- the record's `worktree`, else one the daemon's "
            "worktree inventory reports at that tip -- because the branch "
            "lives in another repository (gds6-zvwm.1, gds6-zvwm.3.1). Only "
            "when none can be found is the answer 2 (cannot tell). A record "
            "carrying a `merge` (the commit self-merge-apply made, written "
            "back by improv-worker-v2's landing-status) is answered against "
            "that commit directly: landed iff the target contains it."
        ),
    )
    args = parser.parse_args(argv)
    if args.landing is not None:
        why = _apply_landing(args)
        if why:
            print(f"cannot tell: {why}", file=sys.stderr)
            return CANNOT_TELL
    try:
        repo, how = _resolve_repo(args.repo)
    except Exception as exc:
        from ..daemon.work_location import WorkLocationError
        if not isinstance(exc, WorkLocationError):
            raise
        print(f"cannot tell: {exc}", file=sys.stderr)
        return CANNOT_TELL
    record = None
    if args.landing is not None:
        rec, _ = _parse_landing(args.landing)
        record = rec
        why = _landing_mismatch(repo, how, rec) if rec else None
        if why:
            # The record is about another repository: ask the question in a
            # checkout of *that* one rather than answering "cannot tell" on a
            # clock (gds6-zvwm.3.1).
            other, how_other = _checkout_for_record(rec)
            if other is None:
                print(
                    f"cannot tell: {why}; {how_other or 'no checkout of it was found'}. "
                    f"Run the check there (--repo <that worktree>)",
                    file=sys.stderr,
                )
                return CANNOT_TELL
            repo, how = other, how_other
        elif rec and how != NAMED_HOW:
            moved = _record_checkout_elsewhere(repo, rec)
            if moved is not None:
                print(f"asking in {moved[0]} ({moved[1]}): {moved[2]}",
                      file=sys.stderr)
                repo, how = moved[0], moved[1]
    if args.require_clean:
        # The frozen half of the landed-wait probe. It belongs in this
        # checkout, not in the shell's directory: the probe's `git diff
        # --quiet` measured whatever tree the run's cwd happened to be, which
        # is a different repository whenever the record names one.
        for what, argv in (("working tree", ("diff", "--quiet")),
                           ("index", ("diff", "--cached", "--quiet"))):
            probe = _git(repo, *argv)
            if probe.returncode == 1:
                print(
                    f"not yet: the {what} of {repo} is not clean -- the branch "
                    f"is not frozen, so a landing measured here would be a "
                    f"landing of something else",
                    file=sys.stderr,
                )
                return 1
            if probe.returncode != 0:
                print(
                    f"cannot tell: git could not read the {what} of {repo}: "
                    f"{probe.stderr.strip()}",
                    file=sys.stderr,
                )
                return CANNOT_TELL
    if args.fetch:
        if not args.target:
            print("--fetch needs --target <remote-tracking branch>", file=sys.stderr)
            return CANNOT_TELL
        remote, why = _fetch_target(repo, args.target)
        if remote is None:
            print(f"cannot tell: {why}", file=sys.stderr)
            return CANNOT_TELL

    # A self-merge round records the merge commit it made (self-merge-apply ->
    # landing-status -> data.landing.merge). That commit is the landing, so
    # the question is answered against it directly instead of through the
    # frozen tip -- a tip a rebase or a retip has since replaced still landed
    # if its merge is on the target (gds6-zvwm.3.1, spec 3). Asked after the
    # fetch: a PR landing's merge is on the remote base until then.
    #
    # The target is the ref that merge actually landed on, which for a local
    # medium is the local branch even when the record's base names its remote
    # -tracking namesake (claunch-ustcm). An explicit --target still wins --
    # the caller named the ref it wanted measured. The sentence below names
    # both refs: a reader who sees "master" in the verdict and "origin/master"
    # in the record has to be told the substitution happened.
    if record and not args.tip:
        named_merge = str(record.get("merge") or "").strip()
        if named_merge:
            target = args.target or str(record.get("base") or "").strip() or None
            if not args.target:
                local = _local_landing_target(repo, record, target)
                if local:
                    print(
                        f"the landing record's base is {target!r}, but a local "
                        f"landing does not push: asking the local branch {local!r}",
                        file=sys.stderr,
                    )
                    target = local
            refs = _merge_target_candidates(record, target, bool(args.target))
            return _verdict_on_merge(repo, how, named_merge, refs)

    tip_proc = _git(repo, "rev-parse", "HEAD")
    if tip_proc.returncode != 0:
        print(
            f"could not read HEAD in {repo}: "
            f"{tip_proc.stderr.strip() or 'not a repository?'}",
            file=sys.stderr,
        )
        return CANNOT_TELL
    tip = tip_proc.stdout.strip()
    head_tip = tip
    if args.tip:
        # claunch-gukrf: the agent names the commit it believes landed. The
        # question is asked about that commit, not about HEAD -- and a value
        # this checkout cannot resolve is "cannot tell", because a missing
        # object would otherwise read as "not yet" (a verdict) from a fact
        # that was never measured. ``--tip`` with no value reads the run's own
        # commit record, which is the tip this round believes it produced; a
        # run with no commit step has none to ask about.
        named = args.tip if args.tip is not TIP_FROM_ENV else commit_tip_from_env()
        if args.tip is TIP_FROM_ENV and not named:
            print(
                f"cannot tell: --tip was given without a value and {COMMIT_ENV} "
                f"names no commit (the run has no commit step result), so "
                f"there is nothing to ask about",
                file=sys.stderr,
            )
            return CANNOT_TELL
        resolved = _git(repo, "rev-parse", "--verify", "--quiet", f"{named}^{{commit}}")
        if resolved.returncode != 0 or not resolved.stdout.strip():
            print(
                f"cannot tell: --tip {named!r} is not a commit in {repo} "
                f"({how}), so whether it landed was not measured",
                file=sys.stderr,
            )
            return CANNOT_TELL
        tip = resolved.stdout.strip()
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
    # The caller names the target the way the workflow does -- ``origin/master``
    # or ``@{upstream}``, not the local branch's bare name -- so comparing the
    # two spellings left the guard unrun for exactly the probes that needed it
    # (claunch-landed-check-wrong-checkout-og8ts). A detached HEAD has no
    # spelling at all, which is the same hole one step further out
    # (claunch-sywjb); ``_lands_on_target`` asks that case about the commit.
    if _lands_on_target(repo, mine, target_name, tip, head_tip):
        upstream = _git(
            repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", f"{mine}@{{upstream}}"
        ) if mine else None
        own_copy = (
            upstream is not None and upstream.returncode == 0
            and upstream.stdout.strip().endswith("/" + mine)
            and mine != DEFAULT_TARGET
        )
        if own_copy:
            # Not standing on the target: the upstream was set to the branch's
            # own remote copy -- what ``git push -u`` does -- so a target read
            # through ``@{upstream}`` is the branch itself (claunch-az237.10).
            print(
                f"cannot tell: {mine}'s upstream is {upstream.stdout.strip()}, "
                f"its own remote copy, so the target {target_name!r} is the "
                f"branch itself. A `git push -u` (or `--set-upstream`) sets "
                f"this. Put the base back: `git branch --set-upstream-to="
                f"<remote>/<base> {mine}` (e.g. origin/{DEFAULT_TARGET}).",
                file=sys.stderr,
            )
            return CANNOT_TELL
        standing = (
            f"branch {mine}" if mine
            else f"a detached HEAD at {tip[:12]}, the commit {target_name} names"
        )
        print(
            f"cannot tell: this checkout ({repo}, {how}) is on {standing} -- it "
            f"is standing on the integration target itself, and 'did it land' "
            f"has no answer "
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
            print(f"landed: {args.target} contains {tip[:12]}"
                  + _subject(repo, how, tip))
            return 0
        # The record's base did not hold the tip. A stacked base can stay
        # behind while the work lands on the trunk, so ask the record's
        # remote default target too -- but only when the record built this
        # target (an explicit --target has no fallback) and only after the
        # same fetch that refreshed the base. Both refs are named: a reader
        # with only the log has to be able to see which one answered.
        fallback = getattr(args, "landing_fallback", None)
        if fallback and _git(repo, "rev-parse", "--verify", "--quiet", fallback).returncode == 0:
            if _git(repo, "merge-base", "--is-ancestor", tip, fallback).returncode == 0:
                print(
                    f"landed via {fallback} (base {args.target} did not contain "
                    f"{tip[:12]})",
                    file=sys.stderr,
                )
                print(
                    f"landed: {fallback} contains {tip[:12]}"
                    + _subject(repo, how, tip)
                )
                return 0
        # An unreadable target is not the answer "not yet".
        if _git(repo, "rev-parse", "--verify", args.target).returncode != 0:
            print(
                f"no such branch {args.target!r} in {repo} — cannot tell "
                "whether it landed",
                file=sys.stderr,
            )
            return CANNOT_TELL
        print(f"not yet: {args.target} does not contain {tip[:12]}"
              + _subject(repo, how, tip))
        return 1

    try:
        candidates = [b for b in _containing_branches(repo, tip) if b != mine]
        holders = [b for b in candidates if _merged_by(repo, tip, b)]
    except LookupError as exc:
        print(str(exc), file=sys.stderr)
        return CANNOT_TELL

    if not holders and _git(repo, "rev-parse", "--verify", "--quiet", DEFAULT_TARGET).returncode == 0:
        if _git(repo, "merge-base", "--is-ancestor", tip, DEFAULT_TARGET).returncode == 0:
            # The reflog guard applies to a named tip too: a commit that is
            # only in the target because it is where this branch was cut from
            # is not a landing, whichever way it was named (claunch-gukrf).
            if mine is not None and _never_advanced(repo, mine, tip):
                print(
                    f"cannot tell: {mine} has no commit of its own -- {tip[:12]} "
                    f"is in {DEFAULT_TARGET} because the branch was cut from it, "
                    f"which is not a landing",
                    file=sys.stderr,
                )
                return CANNOT_TELL
            print(f"landed: {DEFAULT_TARGET} contains {tip[:12]} (fast-forward)"
                  + _subject(repo, how, tip))
            return 0

    if holders:
        # Every branch rebased onto the landing carries that merge too, so the
        # list can run long; the fact is the first one, not the census.
        shown = ", ".join(holders[:3])
        rest = f" (+{len(holders) - 3} more)" if len(holders) > 3 else ""
        print(f"landed: {tip[:12]} was merged into {shown}{rest}"
              + _subject(repo, how, tip))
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
    print(f"not yet: no merge on any branch but {where} took {tip[:12]} in{detail}"
          + _subject(repo, how, tip))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
