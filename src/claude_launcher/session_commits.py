"""What a session actually committed, read back out of the repository.

A round leaves three things behind. The cflow journal says what each step
reported, :mod:`claude_launcher.reports` keeps the one HTML page the round
was written up on, and the third — the commits — had nowhere to be read.
``git log`` holds them, but every agent in a fleet commits under the one
human's name, so the log alone cannot answer "what did *that* session do".

It can, though, because ``commit-stamp`` already put the answer in the
message: :mod:`claude_launcher.commit_stamp` makes every agent end its
commits with ``Claunch-Session:`` and (in a linked worktree)
``Claunch-Worktree:`` trailers, and names the exact query this module runs.
So this is a *reader*, not a registry:

* **Nothing is written.** The commit is the record. There is no file to keep
  in sync, nothing to miss when a session is killed mid-round, and no way for
  the list to disagree with the history it describes — the same reason
  :mod:`claude_launcher.reports` makes a directory listing be its own index.
* **The trailer is checked, not just grepped.** ``--grep`` narrows the walk,
  but a session named ``s19`` must not collect ``s191``'s work, so the
  trailer read off each commit is compared exactly before it counts.
* **Every branch, not just the checked-out one.** A worker's commits live on
  its feature branch, which is usually not what the daemon's read of the
  repository has checked out, so the walk starts from all refs.

The daemon serves the result inside ``/api/sessions/<name>/meta`` and
``claunch commits`` prints the same thing; both call :func:`for_session`, so
the dashboard and the terminal cannot drift apart.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple, Union

#: Trailer keys, spelled as ``commit-stamp`` teaches them. Changing either
#: spelling here without changing it there silently empties every list.
LOG = logging.getLogger(__name__)

SESSION_TRAILER = "Claunch-Session"
WORKTREE_TRAILER = "Claunch-Worktree"

#: How many commits a caller gets when it does not say. A round is a handful
#: of commits; this is high enough that a long one is still whole and low
#: enough that a session detail panel stays a panel.
DEFAULT_LIMIT = 50

#: Seconds before the walk is abandoned and an empty list returned. The
#: daemon calls this on a request path, so a pathological repository must
#: cost a slow panel, never a hung one.
TIMEOUT = 10

#: Record and field separators. ASCII 0x1e/0x1f cannot appear in a subject or
#: a trailer value, so no quoting question arises.
_RS = "\x1e"
_FS = "\x1f"

_FORMAT = _FS.join(
    [
        "%H",
        "%h",
        "%cI",
        "%s",
        f"%(trailers:key={SESSION_TRAILER},valueonly)",
        f"%(trailers:key={WORKTREE_TRAILER},valueonly)",
    ]
) + _RS


def _first_line(value: str) -> str:
    """The first non-empty line of a trailer atom's (newline-joined) value."""
    for line in value.splitlines():
        line = line.strip()
        if line:
            return line
    return ""


def _parse(out: str, session: str, limit: int) -> List[Dict[str, str]]:
    commits: List[Dict[str, str]] = []
    for record in out.split(_RS):
        record = record.strip("\n")
        if not record:
            continue
        fields = record.split(_FS)
        if len(fields) < 6:
            continue
        sha, short, when, subject, stamped, worktree = fields[:6]
        # The exact check the module docstring promises: ``--grep`` is a
        # filter on the walk, this is the one that decides membership.
        if _first_line(stamped) != session:
            continue
        entry = {
            "sha": sha,
            "short": short,
            "committed_at": when,
            "subject": subject,
            "session": session,
        }
        wt = _first_line(worktree)
        if wt:
            entry["worktree"] = wt
        commits.append(entry)
        if len(commits) >= limit:
            break
    return commits


#: (common dir, session, scan limit) -> {"stamp", "expires", "value"}.
#: One walk per repository per refs state, like the rail's snapshot below:
#: the detail panel polls ``/api/sessions/<name>/meta`` every two seconds, and
#: this walk over every ref was ~440ms of that poll (s7468 measurement,
#: 2026-11-27). ``_SESSION_TTL`` (defined with ``RAIL_TTL`` below) is the
#: backstop for a commit on a detached HEAD, which moves no ref.
_session_snaps: Dict[Tuple[str, str, int], Dict[str, object]] = {}


def for_session(
    cwd: Optional[str | Path],
    session: str,
    *,
    limit: int = DEFAULT_LIMIT,
) -> List[Dict[str, str]]:
    """The commits ``session`` made in the repository at ``cwd``, newest first.

    Returns ``[]`` — never raises — when there is no directory, no git, no
    repository, when the walk timed out, or when nothing was stamped: every
    caller here is describing a session rather than gating on it, and a detail
    panel that 500s because a session's directory was pruned is worse than one
    that shows no commits.

    **The consequence, which every caller has to carry:** those are five
    different facts arriving as one value, and only the last of them is "this
    session made no commits". A pruned worktree answers empty for a session
    that committed twenty times. So nothing built on this may say the SESSION
    committed nothing — only that no stamped commit was *found*, which is a
    statement about the reading. Both callers here are worded that way on
    purpose, and :func:`claude_launcher.daemon.api.h_session_meta` reports
    ``None`` rather than an empty summary for a session with no directory, so
    that one of the five stops making any claim at all. Making the rest of the
    distinction available instead of merely avoided is ``claunch-j5kp``.
    """
    session = (session or "").strip()
    if not session or not cwd:
        return []
    path = Path(cwd)
    if not path.is_dir():
        return []
    # ``-n`` is applied by git to the *grepped* set, and the exact-trailer
    # check below can still drop rows from it, so ask for more than we mean
    # to return rather than handing back a short list built from a full one.
    scan = max(limit * 2, limit + 20)
    # One walk per repository per refs state, like :func:`rail` and
    # :func:`by_issue`. The refs are the change signal: a commit, fetch, merge
    # or push moves one, and a snapshot taken before that move would answer
    # with the list the panel already drew. ``_refs`` is one ``for-each-ref``;
    # the walk it replaces is a ``git log --all`` over every stamped commit.
    common = _common_dir(str(path))
    # One ``for-each-ref`` per repository per build, shared by every session
    # that works in it (claunch-4n9mr): the refs are a property of the
    # repository, not of the checkout the session happens to stand in.
    refs = _poll_refs_of(common) if common else None
    stamp = hash(tuple(sorted(refs.items()))) if refs is not None else None
    key = (common or "", session, scan)
    now = time.monotonic()
    if stamp is not None:
        with _rail_lock:
            hit = _session_snaps.get(key)
            if hit and hit["stamp"] == stamp and hit["expires"] > now:
                return [dict(row) for row in hit["value"]]
    out = _git(
        str(path),
        "log",
        "--all",
        "--no-notes",
        f"--max-count={scan}",
        "--extended-regexp",
        f"--grep=^{SESSION_TRAILER}:[ \t]*{session}[ \t]*$",
        f"--format={_FORMAT}",
    )
    if out is None:
        return []
    rows = _parse(out, session, limit)
    if stamp is not None:
        with _rail_lock:
            if len(_session_snaps) >= 4096:
                _session_snaps.clear()
            _session_snaps[key] = {
                "stamp": stamp,
                "expires": time.monotonic() + _SESSION_TTL,
                "value": rows,
            }
    return [dict(row) for row in rows]


def summary(commits: List[Dict[str, str]]) -> Dict[str, object]:
    """The shape ``/meta`` carries: the list plus the two facts a rail shows.

    ``latest`` is the newest commit's short hash and ``worktrees`` the distinct
    checkouts the session committed from — one for the usual worker, more when
    a session moved, and none when it only ever worked in the main checkout.
    """
    worktrees: List[str] = []
    for c in commits:
        wt = c.get("worktree")
        if wt and wt not in worktrees:
            worktrees.append(wt)
    return {
        "commits": commits,
        "count": len(commits),
        "latest": commits[0]["short"] if commits else None,
        "worktrees": worktrees,
    }


# ---- the rail card's commit chips -------------------------------------------
#
# The session list polls every few seconds and carries every row, so the card
# cannot afford :func:`for_session`'s one walk per session per poll. Instead
# one walk per *repository* serves every session that works in it: a single
# ``git log --all`` over every stamped commit, grouped by trailer, plus two
# ``rev-list`` calls that say which of those commits a remote has and which
# ``master`` has. The result is kept until the repository's refs change (a
# commit, push, fetch or merge all move a ref), so a quiet repository costs
# nothing per poll.
#
# The list's build pays neither the refs read nor the walk per row: it reads
# every repository's refs once (:func:`begin_poll`), and answers from the
# snapshot it has while a worker thread rebuilds one the refs moved under
# (:func:`_snapshot` with ``wait=False``). The walking and the ``rev-list``
# calls behind it are then off the request path entirely (claunch-4n9mr).

#: Commits a card shows; the rest are counted, and drawn only on the selected
#: card (:func:`rail` with ``everything``).
RAIL_LIMIT = 6

#: Seconds a snapshot is trusted even when the refs did not move (a commit on
#: a detached HEAD moves no ref). Short enough to self-heal, long enough that
#: a fleet of rows in one repository shares one walk.
RAIL_TTL = 60

#: Seconds a session's commit list is trusted even when no ref moved. Same
#: reasoning and same value as :data:`RAIL_TTL`: a new commit moves a ref and
#: the stamp in :func:`for_session` invalidates the snapshot at once, so the
#: TTL only has to cover a commit on a detached HEAD.
_SESSION_TTL = RAIL_TTL

#: The integration branch's names, in the order they are looked for.
_BASE_NAMES = ("master", "main")

_RAIL_FORMAT = _FS.join(
    ["%H", "%h", "%s", f"%(trailers:key={SESSION_TRAILER},valueonly)"]
) + _RS

#: Seconds a *failed* common-dir read is kept before it is asked again. A
#: success does not expire: a path's repository does not change while the
#: path is the same directory, and the daemon reads the same working
#: directories on every session-list build, so re-asking costs a fork and
#: returns the answer it already had. A failure is different — git busy, a
#: directory being created, no repository there yet — so it is retried.
#: Same rule as
#: :data:`claude_launcher.daemon.work_checkout.REPO_MISS_TTL`, which keeps its
#: misses for 30 s; this cache keeps the 60 s it already used, so a broken
#: checkout costs no more than it did before.
COMMON_DIR_MISS_TTL = RAIL_TTL

#: Distinct working directories whose common dir is remembered. Reaching it
#: takes a daemon that has seen 4096 different checkouts in one process; the
#: cap only has to keep a long-lived process bounded.
_RAIL_DIRS_MAX = 4096

_rail_lock = threading.RLock()
#: cwd -> (common dir or None, when it was asked, the directory's identity)
#:
#: The identity is ``(st_dev, st_ino)`` of the cwd at the time it was asked,
#: so a success is answered for the same directory and asked again when the
#: path has been removed and re-cut (a new worktree at a freed path belongs to
#: whatever repository cut it, not to the one that answered before).
#: ``None`` means the path was not a directory when it was asked.
_rail_dirs: Dict[str, Tuple[Optional[str], float, Optional[Tuple[int, int]]]] = {}
#: common dir -> snapshot dict
_rail_snaps: Dict[str, Dict[str, object]] = {}


def _git(cwd: str, *args: str, stdin: Optional[str] = None) -> Optional[str]:
    tally = getattr(_poll_git, "tally", None)
    started = time.perf_counter() if tally is not None else 0.0
    try:
        return _run_git(cwd, args, stdin)
    finally:
        if tally is not None:
            tally[0] += 1
            tally[1] += time.perf_counter() - started


def _run_git(cwd: str, args: Tuple[str, ...],
             stdin: Optional[str]) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
            input=stdin,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _dir_ident(cwd: str) -> Optional[Tuple[int, int]]:
    try:
        st = Path(cwd).stat()
    except OSError:
        return None
    if not stat.S_ISDIR(st.st_mode):
        return None
    return (st.st_dev, st.st_ino)


def _common_dir(cwd: str) -> Optional[str]:
    now = time.monotonic()
    ident = _dir_ident(cwd)
    with _rail_lock:
        hit = _rail_dirs.get(cwd)
        if (
            hit is not None
            and hit[2] == ident
            and (hit[0] is not None or now - hit[1] < COMMON_DIR_MISS_TTL)
        ):
            return hit[0]
    found: Optional[str] = None
    if ident is not None:
        out = _git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
        found = out.strip() or None if out else None
    with _rail_lock:
        if len(_rail_dirs) >= _RAIL_DIRS_MAX:
            # A miss is cheap to lose (one fork buys the answer back); a
            # success is what the cache is for, so the cap drops misses first
            # and the oldest remembered directories only if that is not enough.
            for key in [k for k, v in _rail_dirs.items()
                        if v[0] is None and now - v[1] >= COMMON_DIR_MISS_TTL]:
                del _rail_dirs[key]
            if len(_rail_dirs) >= _RAIL_DIRS_MAX:
                oldest = sorted(_rail_dirs, key=lambda k: _rail_dirs[k][1])
                for key in oldest[: len(oldest) // 4 + 1]:
                    del _rail_dirs[key]
        _rail_dirs[cwd] = (found, now, ident)
    return found


def _refs(cwd: str) -> Optional[Dict[str, str]]:
    out = _git(cwd, "for-each-ref", "--format=%(objectname) %(refname)")
    if out is None:
        return None
    refs: Dict[str, str] = {}
    for line in out.splitlines():
        sha, _, name = line.partition(" ")
        if name:
            refs[name] = sha
    return refs


class _RefIndex:
    """One refs reading, indexed by the branch name each ref goes by.

    ``by_branch`` maps a name to the sorted refs that carry it:
    ``refs/heads/<name>`` and every ``refs/remotes/<remote>/<name>``.
    ``remotes`` is every remote-tracking ref, sorted.
    """

    __slots__ = ("refs", "size", "by_branch", "remotes")

    def __init__(self, refs: Dict[str, str]) -> None:
        by_branch: Dict[str, List[str]] = {}
        remotes: List[str] = []
        for r in refs:
            if r.startswith("refs/heads/"):
                name = r[len("refs/heads/"):]
            elif r.startswith("refs/remotes/"):
                remotes.append(r)
                if r.count("/") < 3:
                    continue
                name = r.split("/", 3)[-1]
            else:
                continue
            by_branch.setdefault(name, []).append(r)
        for names in by_branch.values():
            names.sort()
        remotes.sort()
        self.refs = refs
        self.size = len(refs)
        self.by_branch = by_branch
        self.remotes = remotes


#: id(refs) -> index of that refs reading. A session list asks every row's PRs
#: for their head and base refs, and each ask walked the repository's whole
#: refs list (8,000+ on this machine): 717,396 ``startswith`` calls in two
#: replayed builds (claunch-lrt95.14.1.1). A refs reading is a dict built once
#: by :func:`_refs` and shared by a build or a ``_kept_refs`` window, so the
#: index is built once per reading. The entry holds the dict itself, so its id
#: cannot be reused while the entry lives, and a fresh reading of moved refs is
#: a new dict with a new index.
_REF_INDEX_MAX = 16
_ref_indexes: Dict[int, _RefIndex] = {}
_ref_index_lock = threading.Lock()


def _ref_index(refs: Dict[str, str]) -> _RefIndex:
    key = id(refs)
    with _ref_index_lock:
        hit = _ref_indexes.get(key)
    if hit is not None and hit.refs is refs and hit.size == len(refs):
        return hit
    index = _RefIndex(refs)
    with _ref_index_lock:
        if len(_ref_indexes) >= _REF_INDEX_MAX:
            _ref_indexes.clear()
        _ref_indexes[key] = index
    return index


def _base_refs(refs: Dict[str, str]) -> List[str]:
    """``master``'s refs (local and ``refs/remotes/<remote>/master``), else ``main``'s."""
    by_branch = _ref_index(refs).by_branch
    for base in _BASE_NAMES:
        found = [r for r in by_branch.get(base, ())
                 if r.startswith("refs/heads/") or r.count("/") == 3]
        if found:
            return found
    return []


def _branch_refs(refs: Dict[str, str], branch: str) -> List[str]:
    """The local and remote-tracking refs a PR's head branch goes by."""
    if not branch:
        return []
    return list(_ref_index(refs).by_branch.get(branch, ()))


def _remote_refs(refs: Dict[str, str]) -> List[str]:
    return list(_ref_index(refs).remotes)


def _not_reachable(cwd: str, shas: List[str], refs: List[str]) -> Optional[set]:
    """Which of ``shas`` no ref in ``refs`` reaches (all of them when no refs)."""
    if not shas:
        return set()
    if not refs:
        return set(shas)
    # Every revision goes through stdin, negations included, so a fleet's
    # worth of commits never meets the argv length limit.
    feed = "\n".join(shas + [f"^{r}" for r in refs]) + "\n"
    out = _git(cwd, "rev-list", "--stdin", stdin=feed)
    if out is None:
        return None
    return set(shas) & set(out.split())


def _pr_refs(refs: Dict[str, str], head: str,
             base: str) -> Tuple[List[str], List[str]]:
    """The refs a PR's head and base go by; a cache keys on the shas they hold."""
    heads = _branch_refs(refs, head)
    bases = _branch_refs(refs, base) if base else []
    return heads, bases or _base_refs(refs)


def _pr_commits_walk(cwd: str, refs: Dict[str, str], heads: List[str],
                     bases: List[str]) -> Tuple[frozenset, bool]:
    """``(commits, settled)`` for a PR from ``heads`` into ``bases``.

    ``settled`` says the head is already on the base, which is the answer
    that never changes for these refs: the walk had to go back to the merge
    that brought the head in, or found none (a fast-forward or a squash
    merge) and answered empty. Either way the head carries nothing the base
    lacks, so :func:`_owners` keeps that answer for the process
    (claunch-c82uc).

    A git call that failed is never ``settled``: ``_git`` folds a timeout, an
    OSError and a non-zero exit into ``None``, and keeping that as an answer
    would leave the PR at zero commits until a ref moved (claunch-c82uc).

    Open: what the head branch has that the base does not. Merged with a
    merge commit: the base no longer lacks anything, so the PR's commits are
    the ones that merge brought in — reachable from the head, not from the
    merge's first parent. A fast-forward or squash merge leaves nothing to
    tell the PR's commits from the base's, and an unknown or deleted head
    branch nothing to start from: both answer empty, and the card draws the
    PR's frame without commits in it rather than guess.
    """
    if not heads or not bases:
        return frozenset(), False
    out = _git(cwd, "rev-list", *heads, "--not", *bases)
    if out is None:
        return frozenset(), False
    own = set(out.split())
    if own:
        return frozenset(own), False
    # Every head commit is on the base. Walk the base back to the merge that
    # brought the (remote, when there is one) head in.
    remote = [r for r in heads if r.startswith("refs/remotes/")]
    tip = refs[(remote or heads)[0]]
    base_ref = ([r for r in bases if r.startswith("refs/remotes/")] or bases)[0]
    merges = _git(cwd, "rev-list", "--ancestry-path", "--merges", "--reverse",
                  f"{tip}..{base_ref}")
    if merges is None:
        return frozenset(), False
    first = merges.split()
    if not first:
        return frozenset(), True
    out = _git(cwd, "rev-list", tip, f"^{first[0]}^1")
    if out is None:
        return frozenset(), False
    return frozenset(out.split()), True


def _states_of(cwd: str, refs: Dict[str, str],
               shas: List[str]) -> Optional[Dict[str, str]]:
    """``sha -> state`` for every sha, in one pair of ``rev-list`` calls.

    ``None`` when git could not answer, or answered only half the question
    (one of the two reachability reads failed). That is the signal the
    batched settle uses to fall back to the per-record path: a batch that
    cannot answer must not be read as "everything merged".
    """
    if not shas:
        return {}
    unpushed = _not_reachable(
        cwd, shas, _remote_refs(refs))
    unmerged = _not_reachable(cwd, shas, _base_refs(refs))
    if unpushed is None or unmerged is None:
        return None
    # master first: a local landing is merged before anyone pushes.
    return {sha: ("merged" if sha not in unmerged
                  else "local" if sha in unpushed else "pushed")
            for sha in shas}


def _mark_states(cwd: str, refs: Dict[str, str], rows: List[Dict[str, str]]) -> bool:
    """Set ``state`` on each of ``rows`` that has none; False when git failed."""
    rows = [c for c in rows if "state" not in c]
    if not rows:
        return True
    states = _states_of(cwd, refs, [c["sha"] for c in rows])
    if states is None:
        return False
    with _rail_lock:
        for c in rows:
            c["state"] = states[c["sha"]]
    return True


def _owners(
    cwd: str,
    refs: Dict[str, str],
    prs: Optional[List[Dict[str, object]]],
    shas: set,
    members: Optional[Dict[Tuple, frozenset]] = None,
) -> Dict[str, Tuple[int, int]]:
    """sha -> (size, number) of the recorded PR that carries it.

    A commit two stacked PRs both carry belongs to the one whose branch
    carries fewer commits — the lower layer of the stack. ``members`` caches
    each PR's commits for as long as the refs it was read against hold, keyed
    by the (ref, sha) pairs the head and base resolved to -- not by the branch
    names -- so a rebuilt snapshot can keep the entries whose shas did not
    move (claunch-4n9mr).

    A walk whose head was already on its base is kept past the build, under
    the same key: that answer is fixed for those shas, and 89 % of a build's
    walks are of that kind (claunch-c82uc).
    """
    owner: Dict[str, Tuple[int, int]] = {}
    for pr in prs or []:
        if not isinstance(pr, dict) or not pr.get("number"):
            continue
        heads, bases = _pr_refs(
            refs, str(pr.get("branch") or ""), str(pr.get("base") or ""))
        key = (tuple((r, refs[r]) for r in heads if r in refs),
               tuple((r, refs[r]) for r in bases if r in refs))
        with _rail_lock:
            inside = members.get(key) if members is not None else None
            if inside is None:
                inside = _merged_members.get(key)
        if inside is None:
            inside, settled = _pr_commits_walk(cwd, refs, heads, bases)
            if settled:
                with _rail_lock:
                    if len(_merged_members) >= _MERGED_MEMBERS_MAX:
                        _merged_members.clear()
                    _merged_members[key] = inside
            elif members is not None:
                with _rail_lock:
                    members[key] = inside
        for sha in inside & shas:
            if sha not in owner or len(inside) < owner[sha][0]:
                owner[sha] = (len(inside), int(pr["number"]))
    return owner


def _snapshot(cwd: str, common: str, wait: bool = True
              ) -> Optional[Dict[str, object]]:
    """The repository's stamped commits.

    ``wait`` chooses what a stale snapshot costs its caller: with it (the
    default, and every single-session route), the caller rebuilds and waits,
    as before -- a commit made a second ago is on the next reading. Without
    it (the session list, which calls this for every row), the caller is
    answered at once from the snapshot it has and a worker thread brings it
    up to date; a chip can then lag one poll. A repository with no snapshot
    at all is built synchronously either way -- that is once per repository
    after a restart, not once per row (claunch-4n9mr).

    A rebuild that fails (git refuses) leaves the old snapshot in place and
    its state is served past ``expires``; :data:`REFRESH_HOLD` spaces the
    retries so a broken repository does not start a walk on every poll. The
    next attempt happens at the first call after the hold, so the row
    recovers on its own once git answers again.
    """
    refs = _poll_refs_of(common)
    if refs is None:
        return None
    stamp = hash(tuple(sorted(refs.items())))
    now = time.monotonic()
    with _rail_lock:
        snap = _rail_snaps.get(common)
        if snap and snap["stamp"] == stamp and snap["expires"] > now:
            return snap
        busy = common in _snapshot_refreshing
        # One attempt per :data:`REFRESH_HOLD` while a rebuild keeps failing:
        # the old snapshot is then served past its expiry (a chip looks a
        # little stale) instead of a walk being started on every poll.
        due = (snap is not None and not busy
               and now - float(snap.get("attempted") or 0.0) >= REFRESH_HOLD)
        if due:
            snap["attempted"] = now
    if snap is not None and not wait:
        if due:
            _refresh_snapshot(cwd, common)
        return snap
    return _build_snapshot(cwd, common, refs)


#: Seconds between two rebuild attempts of the same repository's snapshot,
#: so a failing walk is retried rather than run on every poll.
REFRESH_HOLD = 5.0

#: Repositories whose snapshot a worker is rebuilding right now.
_snapshot_refreshing: set = set()


def _refresh_snapshot(cwd: str, common: str) -> None:
    """Rebuild ``common``'s snapshot on a worker thread (never on the build)."""
    with _rail_lock:
        if common in _snapshot_refreshing:
            return
        _snapshot_refreshing.add(common)

    def work() -> None:
        try:
            _build_snapshot(cwd, common)
        except Exception:  # noqa: BLE001 - a background refresh has no caller
            LOG.warning("rail snapshot refresh failed for %s", common,
                        exc_info=True)
        finally:
            with _rail_lock:
                _snapshot_refreshing.discard(common)

    try:
        _start_worker(work, "rail-snapshot")
    except RuntimeError:  # pragma: no cover - thread creation refused
        with _rail_lock:
            _snapshot_refreshing.discard(common)


def _start_worker(target, name: str) -> None:
    """Run ``target`` on a daemon thread (a seam: tests run it inline)."""
    threading.Thread(target=target, name=name, daemon=True).start()


def _build_snapshot(cwd: str, common: str,
                    refs: Optional[Dict[str, str]] = None
                    ) -> Optional[Dict[str, object]]:
    if refs is None:
        refs = _refs(common)
    if refs is None:
        return None
    stamp = hash(tuple(sorted(refs.items())))
    out = _git(
        # --topo-order: a child before its parent even when both were made
        # in the same second on different branches, where date order ties.
        cwd, "log", "--all", "--topo-order", "--no-notes", "--extended-regexp",
        f"--grep=^{SESSION_TRAILER}:", f"--format={_RAIL_FORMAT}",
    )
    if out is None:
        return None
    by_session: Dict[str, List[Dict[str, str]]] = {}
    counts: Dict[str, int] = {}
    for record in out.split(_RS):
        fields = record.strip("\n").split(_FS)
        if len(fields) < 4:
            continue
        sha, short, subject, stamped = fields[:4]
        who = _first_line(stamped)
        if not who:
            continue
        counts[who] = counts.get(who, 0) + 1
        # Every row is kept (a selected card shows them all, claunch-7myrv);
        # only the ones a card shows by default get their state now.
        by_session.setdefault(who, []).append(
            {"sha": sha, "short": short, "subject": subject})
    if not _mark_states(cwd, refs, [c for rows in by_session.values()
                                    for c in rows[:RAIL_LIMIT]]):
        return None
    with _rail_lock:
        old = _rail_snaps.get(common)
    # The PR frames this repository already resolved, for every PR whose head
    # and base shas did not move: a refresh replaces the rows but not the
    # rev-list answers behind them (claunch-4n9mr).
    members: Dict[Tuple, frozenset] = {}
    for key, inside in ((old or {}).get("members") or {}).items():
        if all(refs.get(ref) == sha for pair in key for ref, sha in pair):
            members[key] = inside
    snap = {"stamp": stamp, "expires": time.monotonic() + RAIL_TTL, "refs": refs,
            "sessions": by_session, "counts": counts, "members": members}
    with _rail_lock:
        if len(_rail_snaps) >= 256:
            _rail_snaps.clear()
        _rail_snaps[common] = snap
    return snap


def rail(
    cwd: Optional[str],
    session: str,
    prs: Optional[List[Dict[str, object]]] = None,
    everything: bool = False,
    wait: bool = True,
) -> Optional[Dict[str, object]]:
    """The session's newest commits for its rail card, or ``None``.

    The newest ``RAIL_LIMIT`` rows, as the list poll wants them; with
    ``everything`` all of them, for the selected card that unfolds its ``+N``
    (claunch-7myrv).

    Each row is ``{short, subject, state, pr?}``: ``state`` is ``merged``
    (``master`` or a remote's ``master`` reaches it), ``pushed`` (some
    remote-tracking ref reaches it) or ``local``; ``pr`` is the number of the
    recorded PR (``prs``, the rows :mod:`claude_launcher.daemon.session_prs`
    serves) whose head branch carries the commit. A commit two stacked PRs both
    carry belongs to the one whose branch carries fewer of this session's
    commits — the lower layer of the stack. ``more`` counts the commits past
    the shown ones.

    ``None`` — never an empty list — when nothing was found, for the reason
    :func:`for_session` gives: an empty reading is not evidence that the
    session committed nothing, so the card draws no line rather than a claim.

    ``wait`` is passed on to :func:`_snapshot`: the session list answers from
    the snapshot it has and lets a worker bring it up to date, so its build
    pays no log walk (claunch-4n9mr).
    """
    session = (session or "").strip()
    if not session or not cwd:
        return None
    common = _common_dir(str(cwd))
    if not common:
        return None
    snap = _snapshot(str(cwd), common, wait=wait)
    if not snap:
        return None
    rows = snap["sessions"].get(session) or []
    if not rows:
        return None
    rows = rows if everything else rows[:RAIL_LIMIT]
    if not _mark_states(str(cwd), snap["refs"], rows):
        return None
    owner = _owners(str(cwd), snap["refs"], prs, {c["sha"] for c in rows},
                    snap["members"])
    out = []
    for c in rows:
        # ``sha`` is what the chip's link to the commit page names: a short
        # hash unique today can stop being unique as the repository grows.
        row = {"sha": c["sha"], "short": c["short"], "subject": c["subject"],
               "state": c["state"]}
        if c["sha"] in owner:
            row["pr"] = owner[c["sha"]][1]
        out.append(row)
    return {"commits": out, "more": max(0, snap["counts"].get(session, 0) - len(out))}


# ---- an issue's commits, for the session's Beads panel (claunch-bsije) ------
#
# The rail answers "what did this session commit". The Beads panel asks the
# same history a different question — "what is on THIS issue" — and that is
# wider than one session: the rounds that opened the issue live under other
# sessions' ``Claunch-Session`` trailers. So this walk is by issue id over the
# whole message (git's own ``-F --grep`` would narrow it, but a body is where
# most issue ids sit and one walk over every ref is what the rail already
# pays for), and its rows carry the very same marks and PR number the rail's
# chips do: the two lines are read side by side, so a mark must not mean two
# things.

#: Commits shown per issue; the rest are counted (``more``).
ISSUE_LIMIT = 6

#: Seconds an issue map is trusted even when no ref moved. Same reasoning as
#: :data:`RAIL_TTL`, and the same value: the map is invalidated by a ref move,
#: so a quiet repository costs one ``for-each-ref`` per poll. The key carries
#: the issue set, so one walk serves one panel's issues — not the whole
#: repository the way the rail's snapshot does (a follow-up, claunch-bsije).
_ISSUE_TTL = RAIL_TTL

_ISSUE_FORMAT = _FS.join(["%H", "%h", "%s", "%B"]) + _RS

#: (common dir, ids, prs key) -> snapshot dict.
_issue_snaps: Dict[Tuple[str, Tuple[str, ...], str], Dict[str, object]] = {}


def _issue_walk(cwd: str, ids: List[str]) -> Optional[Dict[str, List[Dict[str, str]]]]:
    """issue id -> the commits whose message names it, newest first.

    ``None`` when git failed, so a caller can tell "nothing names it" from
    "could not read"; ids are matched as whole tokens, because a substring
    filter would let ``claunch-ab`` collect ``claunch-abc``'s work — and a
    board's dotted sub-issues (``claunch-1u6u6.3``) are the same trap one
    level down: the parent must not swallow the child's commits.

    A dot ends a token only when a digit follows it. A board's sub-issue is
    ``<parent>.<n>``, so ``.`` plus a digit is the whole of that trap, while
    any other dot is punctuation: ``see claunch-1u6u6.`` at the end of a
    sentence names the parent, and reading it as "no commits" would draw an
    issue with work behind it as an issue with none.
    """
    alt = "|".join(re.escape(i) for i in sorted(ids, key=len, reverse=True))
    pattern = re.compile(
        r"(?<![A-Za-z0-9_.-])(" + alt + r")(?![A-Za-z0-9_-])(?!\.[0-9])")
    out = _git(cwd, "log", "--all", "--topo-order", "--no-notes",
               f"--format={_ISSUE_FORMAT}")
    if out is None:
        return None
    found: Dict[str, List[Dict[str, str]]] = {i: [] for i in ids}
    for record in out.split(_RS):
        record = record.strip("\n")
        if not record:
            continue
        fields = record.split(_FS)
        if len(fields) < 4:
            continue
        sha, short, subject, body = fields[:4]
        hit = {m.group(1) for m in pattern.finditer(body)}
        if not hit:
            continue
        for issue_id in hit:
            found[issue_id].append(
                {"sha": sha, "short": short, "subject": subject})
    return found


def by_issue(
    cwd: Optional[str],
    issues: Optional[List[str]],
    prs: Optional[List[Dict[str, object]]] = None,
    *,
    limit: Optional[int] = None,
) -> Dict[str, Dict[str, object]]:
    """Each issue's newest commits, keyed by issue id, or ``{}``.

    A row is ``{sha, short, subject, state, pr?}`` — exactly what
    :func:`rail` gives a session's card, so the Beads panel can draw it with
    the same chip and frame. ``more`` counts this issue's commits past the
    shown ones. An issue no commit names has no key: the panel draws nothing
    for it rather than an empty line claiming there is nothing to find.

    ``limit`` is read at call time rather than bound as a default, so the
    panel's number stays :data:`ISSUE_LIMIT` and a test can move it.
    """
    if limit is None:
        limit = ISSUE_LIMIT
    ids = sorted({str(i).strip() for i in (issues or []) if str(i or "").strip()})
    if not cwd or not ids:
        return {}
    common = _common_dir(str(cwd))
    if not common:
        return {}
    refs = _poll_refs_of(common)
    if refs is None:
        return {}
    stamp = hash(tuple(sorted(refs.items())))
    now = time.monotonic()
    key = (common, tuple(ids), _prs_key(prs) or "")
    with _rail_lock:
        hit = _issue_snaps.get(key)
        if hit and hit["stamp"] == stamp and hit["expires"] > now:
            return dict(hit["value"])
    found = _issue_walk(str(cwd), ids)
    if found is None:
        return {}
    shown = {i: rows[:limit] for i, rows in found.items() if rows}
    marked = [c for rows in shown.values() for c in rows]
    if marked and not _mark_states(str(cwd), refs, marked):
        return {}
    owner = _owners(str(cwd), refs, prs, {c["sha"] for c in marked})
    out: Dict[str, Dict[str, object]] = {}
    for issue_id, rows in shown.items():
        entries = []
        for c in rows:
            row = {"sha": c["sha"], "short": c["short"], "subject": c["subject"],
                   "state": c.get("state", "local")}
            if c["sha"] in owner:
                row["pr"] = owner[c["sha"]][1]
            entries.append(row)
        out[issue_id] = {"commits": entries,
                         "more": max(0, len(found[issue_id]) - len(rows))}
    with _rail_lock:
        if len(_issue_snaps) >= 256:
            _issue_snaps.clear()
        _issue_snaps[key] = {"stamp": stamp, "expires": now + _ISSUE_TTL,
                             "value": out}
    return dict(out)


# ---- an exited session's chips, kept (claunch-ork3b) ------------------------
#
# An exited session commits nothing more, so the commits one reading found are
# its commits for good: the caller keeps the record :func:`kept_rail` returns
# (the daemon writes it beside the session's meta.json) and this never walks
# for them again. What can still move is where each commit has got to and
# which PR carries it -- and only for a commit that is not merged yet, since
# master having it is final. So a record whose commits are all merged costs
# no git at all; one with a local or pushed commit costs one ``for-each-ref``
# per repository per ``RAIL_TTL`` (shared by every record in it) and a re-mark
# only when those refs moved. The git runs in the repository's common
# directory, which outlives the session's worktree.

#: The record's shape; a record of another version is read again.
KEPT_VERSION = 1

#: common dir -> (expires, refs or None)
_kept_refs: Dict[str, Tuple[float, Optional[Dict[str, str]]]] = {}


def _refs_of(common: str) -> Optional[Dict[str, str]]:
    now = time.monotonic()
    with _rail_lock:
        hit = _kept_refs.get(common)
        if hit and hit[0] > now:
            return hit[1]
    refs = _refs(common) if Path(common).is_dir() else None
    with _rail_lock:
        if len(_kept_refs) >= 256:
            _kept_refs.clear()
        _kept_refs[common] = (now + RAIL_TTL, refs)
    return refs


#: One build's refs, per repository, on the thread that build runs on. A
#: session list answers hundreds of rows that stand in a handful of
#: repositories; reading ``for-each-ref`` once per row was 31 subprocesses of
#: a 106-call, 8 s git layer (claunch-4n9mr). The cache lives for one build
#: (:func:`begin_poll` -- :func:`end_poll`) so a ref that moves between two
#: polls is seen on the next one, which the long ``_kept_refs`` window above
#: would hide.
_poll_refs = threading.local()

#: One build's refs stamp per repository, on the build's thread. The stamp is
#: a sort and a sha1 over every ref (8,340 on this machine), and the kept
#: settle used to compute it once per ended record (claunch-9d4ll). The build
#: reads one repository's refs once (:func:`_poll_refs_of`), so its stamp is
#: fixed for the build too; outside a build it is recomputed each call, which
#: is what a single-session route expects.
_poll_stamps = threading.local()

#: One build's PR-membership cache per repository (:func:`_owners`). A
#: repository's PR heads/bases do not move inside a build, so every record in
#: it can share the commits each PR carries instead of walking them again.
_poll_members = threading.local()

#: The git calls this thread made since :func:`begin_poll`: ``[calls,
#: seconds]``, read by :func:`poll_git`. The session list times its prime
#: apart from the rest of a build, and a prime that took seconds has to say
#: whether git was where they went (claunch-lrt95.27).
_poll_git = threading.local()

#: PR walks whose answer cannot change again, for the process's lifetime.
#:
#: A head that is already on its base stays there, and the set of commits its
#: merge brought in is fixed by the two shas the key holds -- so the answer is
#: a function of the key alone, and the next build would only re-derive it.
#: Measured on this machine: 89 % (56/63) of the walks a build makes take that
#: settled path, three ``rev-list`` calls each, and they were re-derived on
#: every build because :func:`end_poll` drops the per-build cache
#: (claunch-c82uc). An OPEN PR is not kept here: its head moves, and outside a
#: build every caller is meant to read for itself.
#:
#: Keyed like ``members`` -- the (ref, sha) pairs the head and base resolved
#: to -- so a moved ref takes a new key and the branch is read again. Bounded
#: like the repository caches: reaching the cap clears it, and an entry that
#: was cleared costs one walk and answers the same.
_MERGED_MEMBERS_MAX = 4096
_merged_members: Dict[Tuple, frozenset] = {}


def begin_poll() -> None:
    """Read every repository's refs once for the work that follows.

    The session list's build calls this on the thread it assembles rows on;
    :func:`end_poll` clears it. Outside a build nothing is cached and every
    call reads the refs it needs.
    """
    _poll_refs.refs = {}
    _poll_stamps.stamps = {}
    _poll_members.members = {}
    _poll_git.tally = [0, 0.0]


def end_poll() -> None:
    _poll_refs.refs = None
    _poll_stamps.stamps = None
    _poll_members.members = None
    _poll_git.tally = None


def poll_git() -> Tuple[int, float]:
    """``(calls, seconds)`` of the git this thread ran since :func:`begin_poll`;
    ``(0, 0.0)`` outside a build."""
    tally = getattr(_poll_git, "tally", None)
    return (tally[0], tally[1]) if tally is not None else (0, 0.0)


def _poll_refs_of(common: str) -> Optional[Dict[str, str]]:
    """``common``'s refs, shared inside one build.

    The cache is thread-local and exists only between :func:`begin_poll` and
    :func:`end_poll` on the thread that called them (the session list's
    build). Every other caller -- another request, the snapshot refresher, a
    test -- reads git again, so no thread ever sees another's snapshot and
    nothing outside a build serves a cached refs reading.
    """
    cache = getattr(_poll_refs, "refs", None)
    if cache is None:
        return _refs(common) if Path(common).is_dir() else None
    if common not in cache:
        cache[common] = _refs(common) if Path(common).is_dir() else None
    return cache[common]


def _refs_stamp(refs: Dict[str, str]) -> str:
    # Written to disk and compared after a restart, so not ``hash()``: that
    # is salted per process.
    text = "\n".join(f"{sha} {name}" for name, sha in sorted(refs.items()))
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _stamp_of(common: str, refs: Dict[str, str]) -> str:
    """``common``'s refs stamp, shared inside one build.

    The stamp is the kept record's invalidation key: a record whose ``stamp``
    equals this one is not re-marked, and a record whose stamp differs is
    re-marked against these refs. Inside a build the answer is kept per
    repository (the refs were read once, so the stamp cannot move until the
    next build); outside one it is computed for the caller, as before.
    """
    cache = getattr(_poll_stamps, "stamps", None)
    if cache is not None and common in cache:
        return cache[common]
    stamp = _refs_stamp(refs)
    if cache is not None:
        cache[common] = stamp
    return stamp


def _members_of(common: str) -> Optional[Dict[Tuple, frozenset]]:
    """``common``'s PR-membership cache for this build, or ``None``.

    ``None`` means no build is running, and :func:`_owners` then reads each
    open PR's commits for the caller alone. A settled PR does not reach that
    reading at all: its answer is kept for the process (:data:`_merged_members`).
    """
    cache = getattr(_poll_members, "members", None)
    if cache is None:
        return None
    return cache.setdefault(common, {})


def _settle_refs(common: str) -> Optional[Dict[str, str]]:
    """``common``'s refs for a settle, fresh inside a build.

    Inside a build the refs are read once per repository per build
    (:func:`_poll_refs_of`): the settle decides whether a record's stamp
    moved, so it has to see the refs as they are now, and the 60 s
    ``_kept_refs`` window below would hide a merge for four builds. Outside
    a build (a single-session route) that window stays, as it was.
    """
    if getattr(_poll_refs, "refs", None) is not None:
        return _poll_refs_of(common)
    return _refs_of(common)


def _prs_key(prs: Optional[List[Dict[str, object]]]) -> str:
    keys = sorted(
        [int(p["number"]), str(p.get("branch") or ""), str(p.get("base") or "")]
        for p in prs or [] if isinstance(p, dict) and p.get("number")
    )
    return json.dumps(keys)


def kept_current(record: Optional[dict], session: str, created_at: Optional[str],
                 exited_at: Optional[str]) -> bool:
    """Whether ``record`` is this session's for this exit, so that settling
    it reads no commits (it may still re-mark states)."""
    return (
        isinstance(record, dict)
        and record.get("v") == KEPT_VERSION
        and record.get("session") == session
        and record.get("created_at") == created_at
        and record.get("exited_at") == exited_at
    )


def kept_view(record: Optional[dict]) -> Optional[Dict[str, object]]:
    """The chips a kept record shows, in :func:`rail`'s shape; ``None`` when
    it holds no commits."""
    rows = (record or {}).get("rows") or []
    if not rows:
        return None
    shown = [dict(r) for r in rows[:RAIL_LIMIT]]
    return {"commits": shown, "more": max(0, len(rows) - len(shown))}


def _read_kept(session: str, cwds: List[Optional[str]], prs, created_at,
               exited_at, prior: Optional[dict],
               allow: Callable[[], bool]) -> Optional[dict]:
    for cwd in cwds:
        if not cwd:
            continue
        common = _common_dir(str(cwd))
        if not common:
            continue
        # The budget is spent on a repository found, never on a directory
        # that is gone: a row with nothing to read would otherwise take a
        # slot on every poll and starve the readable rows behind it.
        if not allow():
            return None
        found = rail(str(cwd), session, prs, everything=True)
        with _rail_lock:
            snap = _rail_snaps.get(common)
        if snap is None:
            continue
        if found is None:
            if session in snap["sessions"]:
                continue  # found, but git failed to mark them: not a reading
            rows: List[Dict[str, object]] = []
        else:
            rows = found["commits"]
        if prior:
            # Only added to: what an earlier exit kept stays, and a commit
            # it saw merged stays merged.
            old = {r["sha"]: r for r in prior.get("rows") or []}
            for r in rows:
                was = old.get(r["sha"])
                if was and was.get("state") == "merged":
                    r["state"] = "merged"
                if was and "pr" in was and "pr" not in r:
                    r["pr"] = was["pr"]
            seen = {r["sha"] for r in rows}
            rows = rows + [dict(r) for r in prior.get("rows") or [] if r["sha"] not in seen]
        return {
            "v": KEPT_VERSION, "session": session, "created_at": created_at,
            "exited_at": exited_at, "common": common,
            "stamp": _refs_stamp(snap["refs"]), "prs": _prs_key(prs), "rows": rows,
        }
    return None


def _settle(record: dict, prs) -> Tuple[dict, bool]:
    rows = record.get("rows") or []
    key = _prs_key(prs)
    prs_moved = record.get("prs") != key
    if not prs_moved and all(r.get("state") == "merged" for r in rows):
        return record, False
    common = record.get("common")
    refs = _settle_refs(common) if common else None
    if refs is None:
        return record, False
    stamp = _stamp_of(common, refs)
    stale = stamp != record.get("stamp")
    # A current stamp means the states were marked against these refs --
    # possibly by :func:`settle_batch` -- so only a moved stamp re-marks
    # them; a moved PR record still re-reads the owners below.
    if not stale and not prs_moved:
        return record, False
    new = [dict(r) for r in rows]
    if stale:
        redo = [r for r in new if r.get("state") != "merged"]
        probe: List[Dict[str, str]] = [{"sha": r["sha"]} for r in redo]
        if probe and not _mark_states(common, refs, probe):
            return record, False
        for r, p in zip(redo, probe):
            r["state"] = p["state"]
    ask = {r["sha"] for r in new
           if prs_moved or r.get("state") != "merged" or "pr" not in r}
    if stale:
        # A sha re-marked in this pass is asked for its PR frame again, as it
        # was before batching: a landing can carry the frame with it.
        ask |= {r["sha"] for r in redo}
    owner = _owners(common, refs, prs, ask, members=_members_of(common))
    for r in new:
        # A PR once found stays: a deleted head branch must not empty a frame.
        if r["sha"] in owner:
            r["pr"] = owner[r["sha"]][1]
    return dict(record, rows=new, stamp=stamp, prs=key), True


def _prs_from_key(key: Optional[str]) -> List[Dict[str, object]]:
    """The ``prs`` list behind a kept record's ``prs`` key.

    ``_prs_key`` writes ``[number, branch, base]`` per PR, which is exactly
    what :func:`_owners` reads, so the batched settle can rebuild the list
    without the row's live ``prs`` reading.
    """
    try:
        items = json.loads(key or "[]")
    except (TypeError, ValueError):
        return []
    out: List[Dict[str, object]] = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, list) and len(item) == 3 and item[0]:
            out.append({"number": item[0], "branch": item[1], "base": item[2]})
    return out


def settle_batch(records: Iterable[Tuple[str, dict]]) -> Dict[str, dict]:
    """Settle kept records per repository in one git pass each (claunch-9d4ll).

    ``records`` is ``[(name, record)]`` -- the kept rail records a build is
    about to show. For every repository whose refs stamp moved, the unmerged
    shas of all its current records are marked in ONE ``rev-list --stdin``
    pair instead of one pair per record. That pair walks the repository's refs
    (8,340 on this machine), and the per-record cost was that walk repeated
    for every ended row -- 22.3 s of one build, measured.

    The returned ``{name: record}`` carries the records that changed (states
    marked, stamp advanced, PR frames filled from the record's own ``prs``
    key); the caller saves them. The per-row :func:`kept_rail` that follows
    then finds the stamp current and runs no git.

    The frames are asked for exactly as :func:`_settle` asks: every sha this
    pass marks is re-read even when it lands merged with a frame already on
    it, because a landing can carry the frame with it. Asking only for the
    shas still unmerged left such a row with its old frame, and the per-row
    path that follows answers "stamp current" and never fills it.

    A repository whose batched read fails (``_states_of`` returns None, the
    half-answer case) is left untouched -- no stamp is advanced -- and the
    per-record :func:`_settle` that follows tries it again. The batched path
    can therefore only skip work, never decide a state the per-record path
    would not: the fallback is the same code that ran before batching.
    """
    by_common: Dict[str, List[Tuple[str, dict]]] = {}
    for name, record in records:
        if not isinstance(record, dict):
            continue
        common = record.get("common")
        if common:
            by_common.setdefault(common, []).append((name, record))
    changed: Dict[str, dict] = {}
    for common, items in by_common.items():
        refs = _settle_refs(common)
        if refs is None:
            continue
        stamp = _stamp_of(common, refs)
        todo: List[Tuple[str, dict]] = []
        shas: List[str] = []
        for name, record in items:
            rows = record.get("rows") or []
            if all(r.get("state") == "merged" for r in rows):
                continue
            if stamp == record.get("stamp"):
                continue
            probe = [r for r in rows if r.get("state") != "merged"]
            if not probe:
                continue
            todo.append((name, record))
            shas.extend(r["sha"] for r in probe)
        if not todo:
            continue
        states = _states_of(common, refs, list(dict.fromkeys(shas)))
        if states is None:
            continue
        for name, record in todo:
            new = [dict(r) for r in record["rows"]]
            # The rows this pass marks, taken before the states move: the
            # per-record settle asks for these shas' PR frames again, because
            # a landing can carry the frame with it (``_settle``). A batch
            # that asked only for what is still unmerged would leave a row it
            # just turned merged with the frame it was read with.
            redo = {r["sha"] for r in new if r.get("state") != "merged"}
            for r in new:
                if r.get("state") != "merged" and r["sha"] in states:
                    r["state"] = states[r["sha"]]
            ask = {r["sha"] for r in new
                   if r.get("state") != "merged" or "pr" not in r}
            ask |= redo
            owner = _owners(common, refs, _prs_from_key(record.get("prs")), ask,
                            members=_members_of(common))
            for r in new:
                if r["sha"] in owner:
                    r["pr"] = owner[r["sha"]][1]
            changed[name] = dict(record, rows=new, stamp=stamp)
    return changed


def kept_rail(
    record: Optional[dict],
    session: str,
    *,
    created_at: Optional[str],
    exited_at: Optional[str],
    cwds: List[Optional[str]],
    prs: Optional[List[Dict[str, object]]] = None,
    read: Union[bool, Callable[[], bool]] = True,
) -> Tuple[Optional[dict], bool]:
    """An exited session's kept chips: ``(record, changed)``.

    ``record`` is what an earlier call returned (or ``None``). It is used as
    it is while it belongs to this session, this creation (``created_at`` --
    a reused name is another session) and this exit; then only the states of
    its unmerged commits and its PR numbers are brought up to date, as the
    module comment above says. Otherwise -- no record, or the session ran
    again since (``exited_at`` moved) -- the commits are read from the first
    of ``cwds`` that answers, and an earlier record's commits are kept beside
    them. ``read=False`` forbids that reading (the caller's budget); the old
    record, or ``None``, comes back unchanged; a callable is asked only once
    a repository is found to read. A reading that failed gives
    no record: an unreadable repository is not "no commits" (claunch-j5kp).
    ``changed`` says the caller should keep the new record.
    """
    session = (session or "").strip()
    if not session:
        return None, False
    if not (isinstance(record, dict) and record.get("v") == KEPT_VERSION
            and record.get("session") == session
            and record.get("created_at") == created_at):
        record = None
    if kept_current(record, session, created_at, exited_at):
        return _settle(record, prs)
    if read is False:
        return record, False
    allow = read if callable(read) else (lambda: True)
    fresh = _read_kept(session, cwds, prs, created_at, exited_at, record, allow)
    if fresh is None:
        return record, False
    return fresh, True


# ---- a rebased-away commit, marked superseded (claunch-rqtpe) ---------------
#
# A rebase leaves the old hash on the pushed branch, so the card showed it as
# pushed-not-merged although master has the same change under the new hash
# (s623's b48ce17, landed as 7ab01a5). Such a commit is marked ``superseded``
# by the merged commit that carries its change. The candidates are only the
# same session's merged commits with the same subject -- a rebase and a
# cherry-pick keep both -- so no walk of master is needed. "The same change"
# is a diff with its context left out: ``git patch-id`` hashes the hunk
# headers' context too, so a function renamed on master changes it although
# the commit did not change (claunch-patchid-context-drift-68mu).
#
# Both facts are fixed once found: a commit's diff never changes, and a
# commit superseded by a merged one stays so. The caller keeps the record
# :func:`supersede` returns (the daemon writes it beside the session's
# meta.json), so each commit's diff is read at most once.

#: The record's shape; a record of another version is started again.
SUPERSEDED_VERSION = 1


def _fingerprint(cwd: str, sha: str) -> Optional[str]:
    """A hash of what ``sha`` changes, its context left out; ``""`` when it
    changes nothing a diff shows (a merge commit, an empty commit) and
    ``None`` when git failed."""
    out = _git(cwd, "diff-tree", "-p", "--unified=0", "--no-color",
               "--no-ext-diff", "--no-renames", "--root", "--format=", sha)
    if out is None:
        return None
    lines = [line for line in out.splitlines()
             if not line.startswith(("@@", "index "))]
    if not lines:
        return ""
    return hashlib.sha1("\n".join(lines).encode("utf-8")).hexdigest()


def supersede(
    cwd: Optional[str],
    rows: List[Dict[str, object]],
    pool: List[Dict[str, object]],
    record: Optional[dict],
    refs: Optional[Dict[str, str]] = None,
) -> Tuple[dict, bool]:
    """Mark each unmerged row of ``rows`` that a merged row of ``pool`` (the
    same session's commits) supersedes: ``(record, changed)``.

    A superseded row gets ``superseded: {sha, short}``, the merged commit
    that carries its change. ``record`` is what an earlier call returned
    (or ``None``); ``changed`` says the caller should keep the new one.
    ``refs`` lets a pool row with no ``state`` yet be marked; without it
    such a row is not a candidate.
    """
    if not (isinstance(record, dict) and record.get("v") == SUPERSEDED_VERSION):
        record = {"v": SUPERSEDED_VERSION, "fp": {}, "by": {}}
    fp: Dict[str, str] = dict(record.get("fp") or {})
    by: Dict[str, Dict[str, str]] = dict(record.get("by") or {})
    changed = False
    for row in rows:
        sha = str(row.get("sha") or "")
        if not sha or row.get("state") == "merged":
            continue
        if sha not in by and cwd:
            cands = [p for p in pool
                     if p.get("subject") == row.get("subject") and p.get("sha") != sha]
            unstated = [p for p in cands if "state" not in p]
            if unstated and refs is not None:
                _mark_states(cwd, refs, unstated)
            cands = [p for p in cands if p.get("state") == "merged"]
            # No merged commit of the same subject: nothing to read.
            for one in ([sha] + [str(p["sha"]) for p in cands]) if cands else []:
                if one not in fp:
                    got = _fingerprint(cwd, one)
                    if got is not None:
                        fp[one] = got
                        changed = True
            mine = fp.get(sha)
            for p in cands:
                if mine and fp.get(str(p["sha"])) == mine:
                    by[sha] = {"sha": str(p["sha"]), "short": str(p.get("short") or "")}
                    changed = True
                    break
        if sha in by:
            row["superseded"] = dict(by[sha])
    if changed:
        record = {"v": SUPERSEDED_VERSION, "fp": fp, "by": by}
    return record, changed


def rail_superseded(
    cwd: Optional[str], session: str, chips: Optional[Dict[str, object]],
    record: Optional[dict],
) -> Tuple[Optional[dict], bool]:
    """:func:`supersede` for the chips :func:`rail` just returned, its pool
    the session's commits off the same walk."""
    if not chips or not cwd:
        return record, False
    common = _common_dir(str(cwd))
    with _rail_lock:
        snap = _rail_snaps.get(common) if common else None
    if not snap:
        return record, False
    pool = snap["sessions"].get((session or "").strip()) or []
    return supersede(str(cwd), chips["commits"], pool, record, snap["refs"])
