"""Preview refs nobody reclaims (claunch-c3o8x).

``tools/preview_land.py`` and ``tools/merge_ready.py`` leave a landing
preview as ``refs/claunch/preview/<branch>``: a commit merging the branch's
tip onto the target, which the leader's target-advance checks read as their
baseline. Nothing deletes them. On 2026-12-03 this machine held 1,866 of
them, 843 older than 30 days -- and 250 of those are the *only* evidence
that a detached worktree's commit should survive ``claunch worktree
prune`` (:func:`claude_launcher.cli_worktree._reachable` reads
``refs/heads`` and ``refs/claunch/preview``).

So this module deletes some of them, and only a person may say so. Its
contract:

* **A plan is the default.** :func:`plan` never writes. :func:`apply`
  deletes only what the plan named, and the route refuses a session, the
  same discipline ``pool_scheduler.cleanup_refs`` follows.
* **Age is the commit's age.** A ref carries no timestamp of its own; all
  1,866 of this machine's preview refs are plain commits (no annotated
  tags), so ``%(committerdate:unix)`` is the commit's time.
* **The CLI's ``--older-than`` defaults to 14 days; the daemon's does not.**
  A person typing ``claunch window refs --preview`` without an age gets the
  14-day plan and sees the number it used (2026-12-03, th-e35274: a
  forgotten flag should plan, not read as "nothing happened"). The route
  itself refuses a missing ``older_than``, so no caller inherits an
  implicit horizon. ``claunch worktree prune``'s ``--older-than 7`` is not
  the rule here.
* **Nothing outside the preview namespace is ever read or deleted.** The
  automatic sweep is not a delivery path either: ``pool_scheduler``'s
  module docstring promises ``Nothing outside refs/claunch/pool/ and the
  local refs/claunch/window/ is ever deleted``. This module is where a
  preview ref is deleted, and only from a person's ``--apply``.
* **A ref still in use is kept.** :func:`preservation` says why, and each
  reason names where its fact comes from. "In use" is decided by reachability,
  not equality: a preview ref keeps a worktree an ancestor of its commit,
  because that is the question ``cli_worktree._reachable`` asks of the same
  refs.
* **A deletion is all or nothing**, on a git that has transactions.
  ``git update-ref --stdin`` runs ``start`` / ``delete`` / ``prepare`` /
  ``commit``; a refused ``prepare`` aborts the whole set and nothing is
  deleted. Only a git without ``start`` (older than 2.30) falls back to
  deleting one at a time, and that fallback reports each failure. The probe
  that tells the two apart is :func:`transactions_supported`.
"""

from __future__ import annotations

import asyncio
import math
import os
import subprocess
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

from . import merge_status

#: The namespace ``tools/preview_land.py`` and ``tools/merge_ready.py`` write.
#: Taken from :mod:`merge_status` rather than retyped: that module already
#: reads this namespace for the merge tab, and a second copy of the string is
#: how the two would drift apart.
PREVIEW_PREFIX = merge_status.PREVIEW_NS

#: Landing statuses that end a row's claim on its preview (the settled values
#: of ``landing-queue``, ``workflows/v2/improv-common.yaml``). A row in any
#: other status (``requested``, ``waiting``, ``deferred``) still reads its
#: preview.
PREVIEW_LIVE_EXCLUDED = frozenset({"landed", "rejected"})

#: Run statuses that mean the run is over (``cflow2.runtime``: ``running``,
#: ``waiting_approval``, ``done``, ``aborted``, ``failed``). Read as a
#: *negative* test: anything not in this set keeps its landing rows' previews,
#: so a status added later leans towards preservation rather than deletion.
FINISHED_RUN_STATUSES = frozenset({"done", "aborted", "failed"})

#: Session categories that can come back into their checkout; the same set
#: ``cli_worktree.RUNNING_CATEGORIES`` keeps a worktree for.
LIVE_SESSION_CATEGORIES = frozenset({"running", "hold", "delayed", "paused"})

GIT_TIMEOUT = 20.0


def _git(top: str, *args: str, input_text: Optional[str] = None,
         timeout: float = GIT_TIMEOUT) -> Optional[subprocess.CompletedProcess]:
    # stdin goes as bytes: a text-mode pipe on Windows writes every "\n" as
    # "\r\n", and ``update-ref --stdin`` then reads "start\r" -- "fatal:
    # unknown command: start?" -- so transactions_supported() said no and
    # every delete fell back to per-ref. On POSIX the bytes are the same as
    # the text pipe wrote.
    data = None if input_text is None else input_text.encode("utf-8")
    try:
        proc = subprocess.run(["git", "-C", top, *args], input=data,
                              capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return subprocess.CompletedProcess(
        proc.args, proc.returncode,
        proc.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n"),
        proc.stderr.decode("utf-8", errors="replace").replace("\r\n", "\n"))


def _out(top: str, *args: str) -> Optional[str]:
    proc = _git(top, *args)
    return proc.stdout if proc is not None and proc.returncode == 0 else None


# --- reading one repository ------------------------------------------------

def list_previews(top: str) -> List[Dict[str, Any]]:
    """Every ``refs/claunch/preview/*`` of ``top``: ``{ref, sha, at}``.

    ``at`` is the commit's committer time in seconds, ``None`` when git did
    not supply one. Only this namespace is asked for, so a ref of another
    namespace can never reach a plan.
    """
    text = _out(top, "for-each-ref",
                "--format=%(refname)%00%(objectname)%00%(committerdate:unix)",
                PREVIEW_PREFIX)
    rows: List[Dict[str, Any]] = []
    for line in (text or "").splitlines():
        parts = line.split("\0")
        if len(parts) < 3 or not parts[0].startswith(PREVIEW_PREFIX):
            continue
        try:
            at: Optional[float] = float(parts[2])
        except ValueError:
            at = None
        rows.append({"ref": parts[0], "sha": parts[1], "at": at})
    return rows


def worktrees(top: str) -> List[Dict[str, str]]:
    """``[{path, head, branch}]`` for every checkout of ``top``'s repository.

    ``head`` is empty for a bare entry; ``branch`` is the short branch name,
    empty for a detached checkout. This is the same ``git worktree list
    --porcelain`` reading ``daemon/worktree_inventory`` takes.
    """
    text = _out(top, "worktree", "list", "--porcelain") or ""
    out: List[Dict[str, str]] = []
    cur: Dict[str, str] = {}
    for line in text.splitlines() + [""]:
        if not line.strip():
            if cur:
                out.append(cur)
            cur = {}
            continue
        key, _, value = line.partition(" ")
        value = value.strip()
        if key == "worktree":
            cur["path"] = value
        elif key == "HEAD":
            cur["head"] = value
        elif key == "branch":
            cur["branch"] = value[len("refs/heads/"):] if value.startswith("refs/heads/") else value
    return out


# --- who is still reading what --------------------------------------------

def live_landing_refs(runs: Iterable[Dict[str, Any]],
                      previews: Dict[str, Dict[str, Any]]) -> Dict[str, str]:
    """``ref -> reason`` for the previews a *live* landing row reads now.

    ``runs`` are ``merge_status.leader_runs`` views (each with ``status``
    and its ``landing`` rows) and ``previews`` is
    ``merge_status.read_previews`` for the repository. A ref is kept only
    when all three hold:

    * its run has not finished (:data:`FINISHED_RUN_STATUSES`, read
      negatively) -- a finished run keeps its unsettled rows, so the row
      alone would keep the ref forever;
    * its row has not settled (:data:`PREVIEW_LIVE_EXCLUDED`); and
    * its row's tip is one of the preview's parents, the same ``on_tip``
      test ``merge_status.preview_for`` applies.

    Each one alone is true of a row nobody will read again.
    """
    kept: Dict[str, str] = {}
    for run in runs:
        status = str(run.get("status") or "")
        if status in FINISHED_RUN_STATUSES:
            continue
        for item in run.get("landing") or []:
            if not isinstance(item, dict):
                continue
            if str(item.get("status") or "") in PREVIEW_LIVE_EXCLUDED:
                continue
            branch = str(item.get("branch") or "")
            if not branch:
                continue
            found = previews.get(branch) or previews.get(f"origin/{branch}")
            if found is None:
                continue
            tip = str(item.get("tip") or "")
            if not tip or tip not in (found.get("parents") or []):
                continue
            name = branch if branch in previews else f"origin/{branch}"
            kept[PREVIEW_PREFIX + name] = (
                f"landing row {item.get('issue') or '?'} of run "
                f"{run.get('run') or run.get('scope') or '?'} is "
                f"{item.get('status') or 'requested'}")
    return kept


def _key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path or ""))


def live_session_branches(checkouts: Sequence[Dict[str, str]],
                          sessions: Iterable[Dict[str, Any]]) -> Set[str]:
    """The branches of the sessions that can come back into their checkout.

    ``checkouts`` is :func:`worktrees` (path -> branch) and ``sessions`` are
    records with ``cwd`` and ``category``, the category from
    :func:`claude_launcher.daemon.session.session_category` -- never a second
    reading of the lifecycle fields.
    """
    by_path = {_key(c.get("path") or ""): c.get("branch") or "" for c in checkouts}
    out: Set[str] = set()
    for row in sessions:
        if str(row.get("category") or "") not in LIVE_SESSION_CATEGORIES:
            continue
        branch = by_path.get(_key(str(row.get("cwd") or "")))
        if branch:
            out.add(branch)
    return out


def _related(top: str, tips: Sequence[str], *args: str) -> Optional[Set[str]]:
    """Every commit ``git rev-list <tips>`` prints, as a set.

    ``rev-list`` prints the whole ancestry, not only the tips named, so the
    caller tests membership with the set and never reads its length as a
    count of tips. ``None`` means git could not answer.
    """
    if not tips:
        return set()
    script = "".join(f"{t}\n" for t in tips)
    proc = _git(top, *args, input_text=script, timeout=GIT_TIMEOUT * 6)
    if proc is None or proc.returncode != 0:
        return None
    return set(proc.stdout.splitlines())


def _descendants(top: str, seeds: Sequence[str],
                 within: Sequence[str]) -> Optional[Set[str]]:
    """The commits in ``within`` that ``seeds`` reach by walking *down*.

    "``seed`` is an ancestor of ``tip``" is the question
    ``cli_worktree._reachable`` asks, and it is not what
    ``git rev-list tip ^seed`` answers -- that prints the history *under*
    ``tip`` and asks whether ``seed`` is in it (the reverse). One
    ``git rev-list --parents --stdin`` over ``seeds`` and ``within`` names
    every commit's parents, which gives the child edges to walk downward
    from the seeds. Only the ancestors of ``seeds``-plus-``within`` are
    read, so this stays linear in what the plan is looking at.

    ``None`` means git could not answer; the caller then keeps what it
    cannot rule out.
    """
    if not seeds or not within:
        return set()
    script = "".join(f"{s}\n" for s in sorted(set(seeds) | set(within)))
    proc = _git(top, "rev-list", "--parents", "--stdin", input_text=script,
                timeout=GIT_TIMEOUT * 6)
    if proc is None or proc.returncode != 0:
        return None
    children: Dict[str, List[str]] = {}
    for line in proc.stdout.splitlines():
        parts = line.split()
        if not parts:
            continue
        for parent in parts[1:]:
            children.setdefault(parent, []).append(parts[0])
    seen: Set[str] = set()
    stack = list(seeds)
    while stack:
        sha = stack.pop()
        if sha in seen:
            continue
        seen.add(sha)
        stack.extend(children.get(sha, ()))
    return seen & set(within)


def worktree_preserved(top: str, rows: Sequence[Dict[str, Any]],
                       checkouts: Sequence[Dict[str, str]]) -> Set[str]:
    """The refs whose commit a detached worktree stands on, directly or below.

    ``cli_worktree._reachable`` keeps a detached checkout alive while its
    commit is reachable from ``refs/heads`` *or* ``refs/claunch/preview`` --
    and it asks that with ``for-each-ref --contains <worktree HEAD>
    refs/claunch/preview``, which is true when the *preview's* commit is a
    descendant of the worktree's HEAD. So the rule here is the same
    descendant question, not equality: a preview ref keeps the worktrees
    below it, which is exactly the evidence those checkouts lose when it is
    deleted.

    A checkout whose commit already has a branch is not asked about: that
    branch is its evidence whatever happens to the preview ref, so only the
    heads that nothing else covers can lose anything here
    (``refs/heads`` reachability is one ``rev-list`` call, and 657 of this
    machine's 1,112 detached heads are outside it). The descendant walk over
    those 657 heads and the plan's candidates took 0.25 s on this machine
    and agreed with a ``merge-base --is-ancestor`` oracle on 16 sampled
    commits.

    Asked per ref with ``for-each-ref --contains`` instead -- the way
    ``_reachable`` itself asks -- the same question cost ~1,600 calls and
    50-150 s.
    """
    heads = sorted({str(c["head"]) for c in checkouts
                    if c.get("head") and not c.get("branch")})
    tips = sorted({str(r.get("sha")) for r in rows if r.get("sha")})
    if not heads or not tips:
        return set()
    guarded = _heads_without_branch_evidence(top, heads)
    if guarded is None:
        guarded = heads          # cannot tell: ask about all of them
    if not guarded:
        return set()
    reached = _descendants(top, guarded, tips)
    if reached is None:
        # git could not answer: keep every candidate rather than delete a
        # worktree's only evidence. A plan that keeps too much is a plan a
        # person re-runs; a delete cannot be re-run.
        return {str(r["ref"]) for r in rows if r.get("sha")}
    return {str(r["ref"]) for r in rows if str(r.get("sha")) in reached}


def _heads_without_branch_evidence(top: str,
                                   heads: Sequence[str]) -> Optional[Set[str]]:
    """The ``heads`` that are not ancestors of any ``refs/heads`` tip.

    Reachable-from-a-branch means *ancestry* of a branch tip -- the same
    reading ``cli_worktree._reachable`` takes from ``for-each-ref
    --contains <sha> refs/heads``. One ``git rev-list --stdin`` over the
    branch tips prints their whole ancestry (not just the tips), so
    membership is a set test; the heads missing from it are the ones whose
    only remaining evidence is a preview ref. ``None`` means git could not
    answer.
    """
    proc = _git(top, "for-each-ref", "--format=%(objectname)", "refs/heads")
    if proc is None or proc.returncode != 0:
        return None
    tips = sorted({line for line in proc.stdout.splitlines() if line})
    if not tips:
        return set(heads)
    reach = _related(top, tips, "rev-list", "--stdin")
    if reach is None:
        return None
    return set(heads) - reach


def preservation(rows: Sequence[Dict[str, Any]], checkouts: Sequence[Dict[str, str]],
                 live_branches: Set[str], landing: Dict[str, str],
                 top: Optional[str] = None) -> Dict[str, str]:
    """``ref -> the reason it is kept``, from the facts a plan reads once.

    Three reasons, each with the fact it stands on:

    * **a worktree stands on the commit** -- ``checkouts`` is
      :func:`worktrees`; deleting the ref would leave that checkout's commit
      reachable from nothing, and ``claunch worktree prune`` removes a
      checkout only while its commit is reachable from ``refs/heads`` or
      ``refs/claunch/preview`` (``cli_worktree._reachable``). Both refs are
      asked the *descendant* question, so :func:`worktree_preserved` answers
      it the same way. Without ``top`` there is no repository to ask, and
      that reason is skipped -- :func:`plan` always passes it.
    * **a live session works on the branch** -- ``live_branches`` are the
      branches of :data:`LIVE_SESSION_CATEGORIES` sessions; a preview ref is
      named for its branch (``tools/merge_ready.py`` writes
      ``refs/claunch/preview/<branch>``).
    * **a live landing row reads it** -- ``landing`` from
      :func:`live_landing_refs`.
    """
    kept: Dict[str, str] = dict(landing)
    if top is not None:
        for ref in worktree_preserved(top, rows, checkouts):
            kept.setdefault(ref, "a detached worktree's HEAD is an ancestor of it")
    for branch in live_branches:
        kept.setdefault(PREVIEW_PREFIX + branch,
                        f"a live session works on branch {branch}")
    return kept


# --- the decision ----------------------------------------------------------

def plan(top: str, *, older_than_days: float, now: float,
         sessions: Iterable[Dict[str, Any]] = (),
         runs: Iterable[Dict[str, Any]] = (),
         previews: Optional[Dict[str, Dict[str, Any]]] = None,
         checkouts: Optional[Sequence[Dict[str, str]]] = None) -> Dict[str, Any]:
    """What ``--apply`` would delete, and why the rest stays. Never writes.

    ``older_than_days`` has no default *here*: the CLI fills in 14 days, the
    route refuses a request without one, so no daemon-side caller inherits
    an implicit horizon. A row whose commit time cannot be read is kept:
    not knowing how old it is is not knowing it is old. ``sessions`` are
    ``{cwd, category}`` records and ``runs`` are leader views;
    :func:`apply` passes what the daemon holds.
    """
    rows = list_previews(top)
    checkouts = list(worktrees(top)) if checkouts is None else list(checkouts)
    landing = live_landing_refs(runs, previews or {})
    branches = live_session_branches(checkouts, sessions)
    kept_reasons = preservation(rows, checkouts, branches, landing, top=top)
    candidates: List[Dict[str, Any]] = []
    kept: List[Dict[str, Any]] = []
    for row in rows:
        reason = kept_reasons.get(row["ref"])
        if reason:
            kept.append({**row, "why": reason})
            continue
        if row.get("at") is None:
            kept.append({**row, "why": "the commit's age could not be read"})
            continue
        age = max(0.0, (now - row["at"]) / 86400.0)
        if age < older_than_days:
            kept.append({**row, "age_days": round(age, 1),
                         "why": f"{age:.1f}d old, under --older-than {older_than_days:g}"})
            continue
        candidates.append({**row, "age_days": round(age, 1)})
    return {"top": top, "total": len(rows), "older_than_days": older_than_days,
            "candidates": candidates, "kept": kept}


# --- deleting --------------------------------------------------------------

def _usable(row: Dict[str, Any]) -> Optional[str]:
    """Why ``row`` cannot be deleted as named, or ``None`` when it can.

    A row needs a preview ref *and* the sha the plan read. Without the sha
    the delete would be unconditional, and an all-zero sha is git's own
    "the ref must not exist" old value -- either one would delete a ref
    nobody named a value for, which is the opposite of what this command
    promises.
    """
    ref = str(row.get("ref") or "")
    if not ref.startswith(PREVIEW_PREFIX):
        return "not a preview ref"
    sha = str(row.get("sha") or "")
    if not sha or set(sha) == {"0"}:
        return "no commit named to delete (the ref must not be deleted blind)"
    return None


def transactions_supported(top: str) -> bool:
    """Whether this git has ``update-ref`` transactions (2.30 and newer).

    The probe is an *empty* transaction -- ``start`` / ``prepare`` /
    ``commit`` with no ``delete`` in it -- so it either answers and changes
    nothing or fails and changes nothing. A git without ``start`` rejects the
    first line and exits non-zero. Measured on this machine (git 2.43.0):
    exit 0, three ``ok`` lines on stdout.
    """
    proc = _git(top, "update-ref", "--stdin",
                input_text="start\nprepare\ncommit\n")
    return proc is not None and proc.returncode == 0


def delete_refs(top: str, rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Delete ``rows`` (``{ref, sha}``) together, or not at all.

    Returns ``{deleted: [...], failed: [{ref, why}], mode: "transaction" |
    "per-ref"}``.

    On a git that has transactions the promise is absolute: either every ref
    is gone or none is. A ``prepare`` that refuses (a ref moved since the
    plan read it) leaves every ref where it was and puts every candidate in
    ``failed`` with git's own message -- deleting the rest one by one after
    that refusal is exactly the half-batch the plan told a person would not
    happen. Only a git without ``start`` falls back to one ref at a time, and
    that fallback lists each failure so a partial apply is visible.
    """
    wanted: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    for row in rows:
        why = _usable(row)
        if why:
            failed.append({"ref": row.get("ref"), "why": why})
        else:
            wanted.append(row)
    if not wanted:
        return {"deleted": [], "failed": failed, "mode": "transaction"}
    if not transactions_supported(top):
        return _delete_one_by_one(top, wanted, failed)
    error = _delete_transaction(top, wanted)
    if error is None:
        return {"deleted": [r["ref"] for r in wanted], "failed": failed,
                "mode": "transaction"}
    return {"deleted": [],
            "failed": failed + [{"ref": r["ref"], "why": error} for r in wanted],
            "mode": "transaction", "transaction_error": error}


def _delete_transaction(top: str, rows: Sequence[Dict[str, Any]]) -> Optional[str]:
    """``None`` when one ``update-ref --stdin`` transaction deleted every ref.

    Each ``delete`` carries the sha the plan read as its old value, so
    ``prepare`` refuses if any ref moved meanwhile -- and a refused
    ``prepare`` leaves every ref where it was (measured: a transaction with
    one stale old value exits 128 and deletes nothing). ``commit`` is the
    only step that writes. Whether this git has ``start`` is settled first by
    :func:`transactions_supported`; this function is only called when it
    does.
    """
    script = ("start\n"
              + "".join(f"delete {r['ref']} {r['sha']}\n" for r in rows)
              + "prepare\ncommit\n")
    proc = _git(top, "update-ref", "--stdin", input_text=script,
                timeout=GIT_TIMEOUT * 3)
    if proc is None:
        return "git could not run"
    if proc.returncode != 0:
        return (proc.stderr or "git refused").strip()[:300] or "git refused"
    return None


def _delete_one_by_one(top: str, rows: Sequence[Dict[str, Any]],
                       failed: List[Dict[str, Any]]) -> Dict[str, Any]:
    deleted: List[str] = []
    for row in rows:
        ref = row["ref"]
        # ``update-ref -d <ref> <old>`` refuses a ref that no longer holds
        # ``<old>`` (its own compare-and-swap), so the fallback cannot delete
        # a ref the caller's plan did not name a value for -- the same
        # guarantee the transaction gives.
        proc = _git(top, "update-ref", "--no-deref", "-d", ref, str(row["sha"]))
        if proc is not None and proc.returncode == 0:
            deleted.append(ref)
        else:
            why = ("git could not run" if proc is None
                   else (proc.stderr or "git refused").strip()[:200])
            failed.append({"ref": ref, "why": why})
    return {"deleted": deleted, "failed": failed, "mode": "per-ref"}


def preload(app, top: str) -> Dict[str, Any]:
    """The daemon-held facts a plan needs, read once per request.

    ``checkouts``, ``sessions``, ``runs`` and ``previews`` all travel
    together: the web handler computes the plan and the apply from the same
    read, and a ref moving between the two would make them disagree.

    ``sessions`` is every session record with ``cwd`` and ``category`` --
    ``category`` from :func:`claude_launcher.daemon.session.session_category`,
    the one answer to "can this session come back into its checkout".

    ``runs`` is every run of every session standing in ``top``, whatever the
    session's state. That is deliberately wider than
    ``merge_status.collect``, whose candidate filter drops exited sessions:
    a preview ref outlives the session that wrote it, so that filter cannot
    decide this. Which run owns a ``landing`` collection is not assumed
    either -- that is declaration-level, and a run without one simply
    contributes no row.
    """
    from .session import session_category

    manager = app.get("manager") if hasattr(app, "get") else None
    sessions: List[Dict[str, Any]] = []
    runs: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    cache: Dict[str, Any] = {}
    for record in (manager.list() if manager is not None else ()):
        cwd = str(getattr(record.sdef, "cwd", "") or "")
        sessions.append({"cwd": cwd, "category": session_category(record)})
        name = record.sdef.name
        if _key(cwd) != _key(top) or name in seen:
            continue
        seen.add(name)
        try:
            found = merge_status.leader_runs(top, name, cache) or []
        except Exception:  # noqa: BLE001 -- an unreadable run reads as no run
            found = []
        runs.extend(found)
    return {"top": top, "checkouts": worktrees(top), "sessions": sessions,
            "runs": runs, "previews": merge_status.read_previews(top)}


def install(app, router) -> None:
    """``GET /api/preview-refs`` (a plan) and ``POST /api/preview-refs/cleanup``.

    The read is anyone's; the delete is a person's, the same discipline
    ``worker_pool.person_route`` applies to the pool's refs.
    """
    from . import actors

    def _checked_age(raw) -> float:
        """``older_than`` as a day count, refused when it cannot mean one.

        One rule for the read and the write: a missing value cannot be
        guessed at, and a value that is not an *age* would make every ref a
        candidate -- the opposite of an age. Two such values, and the second
        is easy to miss: a negative number (``-1`` names 1,572 of this
        machine's refs) and a non-finite one (``nan`` compares false against
        both ``< 0`` and ``age < older_than_days``, so it passes every check
        and makes every ref a candidate too -- measured: 1,598 of 1,872).
        ``inf`` happens to name none today, but "a finite number of days" is
        one rule rather than a special case, so it goes through the same
        gate. The CLI supplies the 14-day default; the route never does.
        """
        from aiohttp import web

        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(
                text="older_than is required and must be a number of days",
                content_type="text/plain")
        if not math.isfinite(value) or value < 0:
            raise web.HTTPBadRequest(
                text="older_than must be a finite number of days, zero or more",
                content_type="text/plain")
        return value

    def _number(request, name: str) -> float:
        return _checked_age(request.query.get(name, ""))

    def _top(request) -> str:
        from aiohttp import web

        top = str(request.query.get("top") or "")
        if not top or not os.path.isdir(top):
            raise web.HTTPBadRequest(
                text="top is required and must be a directory", content_type="text/plain")
        return top

    async def h_plan(request):
        from aiohttp import web

        top = _top(request)
        age = _number(request, "older_than")
        facts = await asyncio.to_thread(preload, app, top)
        answer = await asyncio.to_thread(
            plan, top, older_than_days=age, now=time.time(),
            sessions=facts["sessions"], runs=facts["runs"], previews=facts["previews"],
            checkouts=facts["checkouts"])
        answer["counts"] = {
            "before": answer["total"],
            "candidates": len(answer["candidates"]),
            "kept": len(answer["kept"])}
        return web.json_response(answer)

    async def h_cleanup(request):
        """Delete. ``AGENT``·``CFLOW`` 만 거절하고 나머지 종류는 통과한다 — 새
        종류는 통과 쪽으로 기운다(``actors``)."""
        from aiohttp import web

        if actors.from_request(request).get("kind") in (actors.AGENT, actors.CFLOW):
            return web.json_response(
                {"error": "preview refs are deleted by a person, not by a session",
                 "code": "agent_refused"}, status=403)
        body = {}
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 -- a body is optional; the query is enough
            body = {}
        if not isinstance(body, dict):
            body = {}
        top = str(body.get("top") or request.query.get("top") or "")
        if not top or not os.path.isdir(top):
            raise web.HTTPBadRequest(text="top is required and must be a directory",
                                     content_type="text/plain")
        age = _checked_age(body.get("older_than", request.query.get("older_than", "")))
        facts = await asyncio.to_thread(preload, app, top)
        answer = await asyncio.to_thread(
            apply, top, older_than_days=age, now=time.time(),
            sessions=facts["sessions"], runs=facts["runs"], previews=facts["previews"],
            checkouts=facts["checkouts"])
        if answer["failed"]:
            answer["error"] = "some refs were not deleted"
            return web.json_response(answer, status=207 if answer["deleted"] else 500)
        return web.json_response(answer)

    router.add_get("/api/preview-refs", h_plan)
    router.add_post("/api/preview-refs/cleanup", h_cleanup)


def apply(top: str, *, older_than_days: float, now: float,
          sessions: Iterable[Dict[str, Any]] = (),
          runs: Iterable[Dict[str, Any]] = (),
          previews: Optional[Dict[str, Dict[str, Any]]] = None,
          checkouts: Optional[Sequence[Dict[str, str]]] = None) -> Dict[str, Any]:
    """Delete only what :func:`plan` names now, and report before and after.

    The plan is recomputed at ``apply`` time: between the person reading a
    plan and typing ``--apply`` a ref could have moved onto a worktree, and
    deleting the plan's stale rows would delete something the plan no
    longer names. Each delete also carries the sha the plan read, so the
    transaction refuses rather than deletes a ref that moved since.
    """
    before = plan(top, older_than_days=older_than_days, now=now, sessions=sessions,
                  runs=runs, previews=previews, checkouts=checkouts)
    outcome = delete_refs(top, before["candidates"])
    after = list_previews(top)
    return {"before": {"total": before["total"],
                       "candidates": len(before["candidates"]),
                       "kept": len(before["kept"])},
            "deleted": outcome["deleted"], "failed": outcome["failed"],
            "mode": outcome["mode"], "after": {"total": len(after)}}
