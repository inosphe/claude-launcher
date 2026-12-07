"""Where a session is actually working, when that is not where it was started.

The daemon records a session's directory once, at creation (``sdef.cwd``), and
only an operator ``migrate`` changes it. A session started at a repository's
main checkout that then moves into a worktree -- Claude Code's own worktree
tool, or a ``git worktree add`` the workflow told it to make -- keeps that
record pointing at the main checkout for the rest of its life. Everything that
asks the daemon "where does this session stand" then measures the main
checkout, which is on the integration branch:

* the ``enqueue-landing`` push recorded ``branch=master`` and master's tip as
  the session's landing request, and the leader's queue marked it landed 13
  seconds later because that tip was already in master (claunch-4zc51.1.2);
* ``tools/landed_check.py`` and ``tools/merge_ready.py`` resolve the session's
  checkout through :func:`claude_launcher.cflow.checkout.own_checkout` and
  answered "cannot tell: this checkout is on master, the integration target
  itself" on every visit (claunch-mesh-drop-batch-to-8lqg1.1).

The fact that is missing is not a guess: Claude writes the working directory
into every transcript entry (``"cwd"``), and that value follows the session
into a worktree. Measured on the session that hit the defect: its first entry
carries the main checkout, every entry after the move carries the worktree.
So the newest entry that names a directory is where the session works now.

The answer is taken only when it is a checkout of the *same repository* as the
recorded directory (equal ``git rev-parse --git-common-dir``). A session that
``cd``-s into another repository to read something has not moved its work
there, and reading it as if it had would point every gate at a repository its
round never touched. Anything that cannot be measured -- not a Claude session,
no transcript yet, a directory that no longer exists, git not answering --
answers ``None``, which leaves the caller on the recorded directory exactly as
before this module existed.

What this module answers is a *display* value since claunch-fnu6g F: the
occupancy judgement (``workspace_check.occupancy_axis``) places sessions by
their location record and counts writers by the access record, and never
reads ``work_cwd``. The branch inference below (``by_branch``/``_own_branch``)
is what made a parent's tree look occupied by its child's branch; a judge that
asked it again would bring that misjudgement back.
"""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple

from .. import worktree as worktree_mod
from ..cflow import landing as cflow_landing
from . import ctxsize, paths
from .harness import CLAUDE_HARNESS

#: Branches a round is never worked on: the integration branch itself, and
#: the trunks generally. A checkout on one of them is not a round's work even
#: when its name matches the session's -- ``landing_refusal`` refuses a
#: request measured there anyway, so taking it would only move the failure.
TRUNKS = ("master", "main")

#: The field the session list carries the answer in. Absent when the session
#: works where it was started (or nothing could be measured), so a reader that
#: falls back to ``cwd`` needs no special case.
FIELD = "work_cwd"

#: path -> (mtime, size, newest cwd). Same identity rule as ``ctxsize._reads``:
#: an unchanged transcript costs one stat.
_reads: Dict[str, Tuple[float, int, Optional[str]]] = {}

#: normalized directory -> (common dir or None, when it was asked). A
#: directory's repository does not change, but a failed answer (git busy, a
#: worktree mid-creation) must expire.
_repos: Dict[str, Tuple[Optional[str], float]] = {}
REPO_MISS_TTL = 30.0

@dataclass
class _RepoRead:
    """What one repository's two git reads answered, and the repository state
    they answered for (claunch-8atql).

    ``checkouts`` is ``git worktree list`` as ``(path, branch)``, main first;
    ``heads`` is every local branch's committer time from one
    ``for-each-ref refs/heads/``. Each is read the first time something asks
    and kept while its half of :func:`repo_signature` is unchanged, up to
    :data:`CHECKOUTS_TTL`.

    The two halves are kept apart (claunch-lrt95.21): ``sig`` is the
    worktree half and ``when`` its time, ``ref_sig``/``ref_when`` the ref
    half. A ref moves every few seconds on a machine with dozens of
    sessions committing and fetching, and a ref move does not change which
    branch a checkout has out -- yet it threw the worktree list away with
    the branch times, and the next row paid ``git worktree list`` again
    (0.12 s for 2,379 entries quiet, seconds under load).
    """

    sig: Optional[tuple]
    when: float
    checkouts: Optional[List[Tuple[str, Optional[str]]]] = None
    heads: Optional[Dict[str, float]] = None
    #: ``checkouts`` indexed once for :func:`by_branch` (claunch-lrt95.14.1):
    #: see :func:`_checkout_index`.
    index: Optional["_CheckoutIndex"] = None
    ref_sig: Optional[tuple] = None
    ref_when: float = 0.0
    #: Linked checkout entry name -> ``(HEAD mtime, path, branch)``, what
    #: :func:`_listed` read off that entry's files; handed to the next entry
    #: when only the worktree half moved, so a new checkout or one branch
    #: switch reads one entry's two files instead of listing every checkout.
    entries: Optional[Dict[str, Tuple[int, str, Optional[str]]]] = None


@dataclass
class _CheckoutIndex:
    """One repository's worktree list arranged for the per-row question
    "which checkouts hold a branch this session may own".

    ``main`` is the main checkout's normalized path. ``by_prefix`` maps every
    name a branch could belong to -- the branch itself and each part before a
    ``-`` -- to the checkouts carrying that branch, in list order, as
    ``(path, branch, normalized path)``. :func:`by_branch` asked this once per
    session row by normalizing all 2,371 paths of this machine's list and
    testing each branch against every known session name: 70% of the rail
    build's ``row.live.work`` in a replay of the 56 live rows (claunch-lrt95.14.1).
    """

    main: str
    by_prefix: Dict[str, List[Tuple[str, str, str]]]
    #: normalized checkout path -> the branch it has out (None: detached).
    #: The worktree half of the signature carries every checkout's ``HEAD``,
    #: so this is current whenever the index is, and :func:`_branch_at`
    #: answers a listed checkout from it instead of forking git once per
    #: row every :data:`BRANCH_TTL` (claunch-lrt95.21).
    branch_of: Dict[str, Optional[str]] = field(default_factory=dict)


#: common dir -> :class:`_RepoRead`. A repository's worktree list changes when
#: someone cuts or removes a checkout or switches one's branch, and its branch
#: times change when a ref moves; each of those moves a modification time
#: :func:`repo_signature` reads, so an unchanged signature is an unchanged answer.
#: The rail build asked both reads again every build (about every 5 s, once
#: per repository for the worktree list and once per *row* for the branch
#: times): 24 of 38 stack samples of the build thread were in them on
#: 2026-12-03 (claunch-8atql), when this cache expired after 5 s.
_checkout_cache: Dict[str, _RepoRead] = {}

#: The longest a :class:`_RepoRead` is kept even when the signature is
#: unchanged, in seconds: the bound on what a signature cannot see (a
#: checkout directory removed without ``git worktree prune``, a clock that
#: stepped back). A stale entry costs a branch-section miss, never a wrong
#: checkout, because the caller re-reads the branch's HEAD before using it.
CHECKOUTS_TTL = 60.0

#: sessions root -> (session names, the root's mtime when listed, when
#: last checked, when listed). The names decide which session a round branch belongs to when
#: names share a prefix (:func:`_own_branch`); :func:`attach` asks once per
#: row. Within :data:`NAMES_TTL` the answer is reused as is; after it one
#: ``stat`` of the root decides whether to list again, because adding or
#: removing a session directory changes the root's mtime. Listing is the
#: cost that matters: ``scandir`` gives the GIL up for every entry, and on a
#: GIL build with busy threads each entry waits for it again -- 10,048
#: entries took 2-17 s with 16 busy threads at a 1-5 ms switch interval,
#: and the ended rail page listed the root again for every row
#: (claunch-ipbux).
_names_cache: Dict[str, Tuple[FrozenSet[str], int, float, float]] = {}
NAMES_TTL = 5.0
#: The longest a listing is reused on an unchanged mtime alone, in seconds:
#: the bound on an entry made in the same mtime tick right after the listing.
NAMES_MAX_AGE = 300.0


def _cwd_of(entry: dict) -> Optional[str]:
    """The working directory one Claude transcript entry records, or None.
    Sidechain entries are a subagent's and say nothing about the session."""
    if not isinstance(entry, dict) or entry.get("isSidechain"):
        return None
    value = entry.get("cwd")
    return value if isinstance(value, str) and value.strip() else None


def last_cwd(path: Optional[Path]) -> Optional[str]:
    """The newest ``cwd`` recorded in the transcript at ``path``, or None."""
    if path is None:
        return None
    try:
        stat = path.stat()
    except OSError:
        return None
    key = str(path)
    hit = _reads.get(key)
    if hit is not None and hit[0] == stat.st_mtime and hit[1] == stat.st_size:
        return hit[2]
    where = ctxsize.read_tail(path, _cwd_of)
    _reads[key] = (stat.st_mtime, stat.st_size, where)
    return where


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def _repo(path: str) -> Optional[str]:
    key = _norm(path)
    hit = _repos.get(key)
    now = time.monotonic()
    if hit is not None and (hit[0] is not None or now - hit[1] < REPO_MISS_TTL):
        return hit[0]
    with _span("repo"):
        found = cflow_landing.common_dir(path)
    _repos[key] = (found, now)
    return found


def resolve(home: str, where: Optional[str]) -> Optional[str]:
    """``where`` when it is a different checkout of ``home``'s repository,
    else None. ``home`` is the recorded directory, ``where`` the measured one."""
    if not home or not where:
        return None
    if _norm(home) == _norm(where):
        return None
    if not os.path.isdir(where):
        return None
    mine = _repo(home)
    if mine is None or _repo(where) != mine:
        return None
    return os.path.abspath(where)


def _git(cwd: str, *args: str):
    """One read-only git call, or None when git could not be run."""
    return cflow_landing._git(cwd, *args)


def _mtime(path: str) -> int:
    """``path``'s modification time in nanoseconds, or -1 when it is absent."""
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return -1


def repo_signature(common: str, *, entry_files: Tuple[str, ...] = ("HEAD",),
                   ref_tops: Tuple[str, ...] = ("heads", "remotes")
                   ) -> Optional[tuple]:
    """The modification times that move whenever a :class:`_RepoRead` of the
    repository whose common git directory is ``common`` would answer
    differently, or None when the directory cannot be read.

    ``entry_files`` are the files read in each ``worktrees/<x>/`` entry and
    ``ref_tops`` the directories under ``refs/`` walked; the defaults are what
    :class:`_RepoRead` depends on. The Worktrees page's reading
    (:mod:`worktree_inventory`) asks for more of each entry -- its ``locked``
    and ``gitdir`` files -- and for local branches only.

    Two halves, ``(worktrees, refs)``: the first moves when the worktree
    list would answer differently, the second when the branch times would
    (claunch-lrt95.21 -- see :class:`_RepoRead`).

    * ``worktrees/`` gains or loses an entry when a checkout is cut or
      removed, and ``worktrees/<x>/HEAD`` is rewritten when that checkout
      switches branch; ``HEAD`` is the main checkout's.
    * A ref update writes ``<ref>.lock`` and renames it over the ref, which
      moves the modification time of the directory holding it -- every
      directory under ``refs/heads/`` and ``refs/remotes/`` is read, so a
      branch named with a slash (``delayed-sweep/s29/x``) is seen in its own
      subdirectory. ``packed-refs`` moves on a pack or on a deletion.

    Measured on this machine's repository (2,367 worktree entries, 11 ref
    directories): 13.9 ms, against one ``git worktree list`` reading the same
    2,367 entries in a child process.
    """
    try:
        entries = sorted(os.scandir(os.path.join(common, "worktrees")),
                         key=lambda e: e.name)
    except FileNotFoundError:
        entries = []
    except OSError:
        return None
    tree: List[object] = [
        _mtime(os.path.join(common, "HEAD")),
        _mtime(os.path.join(common, "worktrees")),
    ]
    tree.extend((e.name, *(_mtime(os.path.join(e.path, f)) for f in entry_files))
                for e in entries)
    refs: List[object] = [_mtime(os.path.join(common, "packed-refs"))]
    for top in ref_tops:
        for root, _dirs, _files in os.walk(os.path.join(common, "refs", top)):
            refs.append((root, _mtime(root)))
    return (tuple(tree), tuple(refs))


def _repo_read(mine: str) -> _RepoRead:
    """The kept reads of the repository ``mine`` (its common git directory),
    current for its state now.

    Inside a build (:func:`begin_poll` .. :func:`end_poll`) the repository is
    looked at once for the whole build, signature included (claunch-gfm8r):
    the rows of one build see one answer. Outside one, or in the next build,
    the kept entry is reused while :func:`repo_signature` is unchanged and it is
    younger than :data:`CHECKOUTS_TTL`; otherwise a fresh entry starts empty
    and its reads are made when first asked.
    """
    scope = getattr(_poll, "reads", None)
    if scope is not None:
        hit = scope.get(mine)
        if hit is not None:
            return hit
    with _span("sig"):
        sig = repo_signature(mine)
    tree, refs = sig if sig is not None else (None, None)
    now = time.monotonic()
    hit = _checkout_cache.get(mine)
    if hit is None or tree is None or hit.sig != tree or now - hit.when >= CHECKOUTS_TTL:
        # Past the cap nothing is carried: what a signature cannot see (a
        # ``gitdir`` rewritten by ``git worktree move``) is read again whole.
        carried = (hit.entries if hit is not None and tree is not None
                   and now - hit.when < CHECKOUTS_TTL else None)
        hit = _RepoRead(sig=tree, when=now, entries=carried,
                        ref_sig=hit.ref_sig if hit is not None else None,
                        ref_when=hit.ref_when if hit is not None else 0.0,
                        heads=hit.heads if hit is not None else None)
        _checkout_cache[mine] = hit
    if refs is None or hit.ref_sig != refs or now - hit.ref_when >= CHECKOUTS_TTL:
        # A new entry, never the kept one changed in place: another thread's
        # build may be holding the kept one in its scope, and the rows of one
        # build see one answer. The worktree half comes across as it was.
        hit = _RepoRead(sig=hit.sig, when=hit.when, checkouts=hit.checkouts,
                        index=hit.index, entries=hit.entries,
                        ref_sig=refs, ref_when=now)
        _checkout_cache[mine] = hit
    if scope is not None:
        scope[mine] = hit
    return hit


def _checkouts(home: str, *, include_main: bool = False) -> List[Tuple[str, Optional[str]]]:
    """Every linked checkout of ``home``'s repository as ``(path, branch)``.

    The main checkout is left out unless ``include_main``: it is where the
    session was started, and ``resolve`` already refuses it (same directory,
    or the trunk branch). When included it is first, which is the order
    ``git worktree list`` gives.
    ``branch`` is None for a detached checkout, which is never a round's work.

    Kept by repository (:func:`_repo_read`), and the entry holds the
    repository's WHOLE list rather than this caller's slice: :func:`attach`
    asks once per row of a session list, and several of those sessions can be
    in checkouts of one repository. Caching a slice keyed by the repository
    would hand the second session the first one's exclusions.
    """
    mine = _repo(home)
    if mine is None:
        return []
    hit = _repo_read(mine)
    listed = hit.checkouts
    if listed is None:
        with _span("checkouts"):
            listed = _listed(mine, home, hit)
        hit.checkouts = listed
    if include_main:
        return list(listed)
    return [(p, b) for p, b in listed if _norm(p) != _norm(home)]


def _checkout_index(home: str) -> Optional[_CheckoutIndex]:
    """:class:`_CheckoutIndex` of ``home``'s repository, kept with its
    worktree list (:func:`_repo_read`), or None when there is no list."""
    mine = _repo(home)
    if mine is None:
        return None
    hit = _repo_read(mine)
    if hit.index is not None:
        return hit.index
    listed = hit.checkouts
    if listed is None:
        with _span("checkouts"):
            listed = _listed(mine, home, hit)
        hit.checkouts = listed
    if not listed:
        return None
    by_prefix: Dict[str, List[Tuple[str, str, str]]] = {}
    branch_of: Dict[str, Optional[str]] = {}
    for path, branch in listed:
        norm = _norm(path)
        branch_of.setdefault(norm, branch)
        if not branch:
            continue
        entry = (path, branch, norm)
        names = {branch}
        names.update(branch[:i] for i, ch in enumerate(branch) if ch == "-")
        for name in names:
            by_prefix.setdefault(name, []).append(entry)
    hit.index = _CheckoutIndex(main=_norm(listed[0][0]), by_prefix=by_prefix,
                               branch_of=branch_of)
    return hit.index


def _heads(home: str) -> Optional[Dict[str, float]]:
    """Every local branch of ``home``'s repository -> its committer time, or
    None when git does not answer.

    One ``for-each-ref`` per repository, kept with the worktree list
    (:func:`_repo_read`): :func:`by_branch` used to run it once per session
    row and filter that session's branches out of the whole namespace.
    """
    mine = _repo(home)
    if mine is None:
        return None
    hit = _repo_read(mine)
    if hit.heads is not None:
        return hit.heads
    with _span("heads"):
        done = _git(home, "for-each-ref",
                    "--format=%(refname) %(committerdate:unix)",
                    "refs/heads/")
    if done is None or done.returncode != 0:
        return None
    prefix = "refs/heads/"
    out: Dict[str, float] = {}
    for line in (done.stdout or "").splitlines():
        name, _, when = line.rpartition(" ")
        name = name.strip()
        if not name.startswith(prefix):
            continue
        try:
            out[name[len(prefix):]] = float(when)
        except ValueError:
            out[name[len(prefix):]] = 0.0
    hit.heads = out
    return out


def _head_branch(path: str) -> Optional[str]:
    """The branch a ``HEAD`` file names, as ``git worktree list`` prints it
    (``refs/heads/`` dropped; an unborn branch is still named), or None for
    a detached or unreadable one. The file is read by
    :func:`claude_launcher.worktree.head_ref`, the reading
    ``worktree.current_branch`` uses."""
    ref = worktree_mod.head_ref(Path(path))
    return ref.removeprefix("refs/heads/") or None if ref else None


def _listed(mine: str, home: str, hit: _RepoRead) -> List[Tuple[str, Optional[str]]]:
    """The answer of :func:`_read_checkouts` read off the repository's own
    files, entry by entry (claunch-lrt95.21).

    ``git worktree list`` prints the main checkout (the directory holding
    the common ``.git``, real path) and then every ``worktrees/<x>`` entry
    whose ``gitdir`` is readable -- its path is that file without the
    trailing ``/.git`` -- sorted by path, each with the branch its ``HEAD``
    names. This reads those files. It reads an entry again only when its
    ``HEAD`` modification time differs from the one the previous answer
    kept (``hit.entries``), so the build after a new checkout or one branch
    switch reads that entry's two files and not 2,379 checkouts: the git
    call took 0.12-0.17 s here, a full read of the files 0.06 s, both equal
    on all 2,380 entries of this machine's repository.

    A repository whose common directory is not ``<main>/.git`` (bare, a
    separate git dir) or whose signature could not be read is listed by git
    as before.
    """
    tree = hit.sig
    if tree is None or os.path.basename(mine) != ".git":
        return _read_checkouts(home)
    previous = hit.entries or {}
    entries: Dict[str, Tuple[int, str, Optional[str]]] = {}
    base = os.path.join(mine, "worktrees")
    for part in tree[2:]:
        name, stamp = part
        kept = previous.get(name)
        if kept is not None and kept[0] == stamp and stamp != -1:
            entries[name] = kept
            continue
        entry = os.path.join(base, name)
        try:
            with open(os.path.join(entry, "gitdir"), encoding="utf-8",
                      errors="replace") as stream:
                gitdir = stream.read().strip()
        except OSError:
            continue
        if not gitdir:
            continue
        if not os.path.isabs(gitdir):
            gitdir = os.path.normpath(os.path.join(entry, gitdir))
        path = gitdir[:-len("/.git")] if gitdir.endswith("/.git") else gitdir
        entries[name] = (stamp, path, _head_branch(os.path.join(entry, "HEAD")))
    hit.entries = entries
    # git prints the main checkout as the real path of the directory holding
    # the common ``.git``, with ``/`` on Windows too (``mine`` is normcased).
    top = os.path.realpath(os.path.dirname(mine))
    if os.sep != "/":
        top = top.replace(os.sep, "/")
    main = (top, _head_branch(os.path.join(mine, "HEAD")))
    return [main] + sorted(((path, branch) for _s, path, branch in entries.values()),
                           key=lambda item: item[0])


def _read_checkouts(home: str) -> List[Tuple[str, Optional[str]]]:
    """``git worktree list --porcelain`` as ``(path, branch)``, main first."""
    done = _git(home, "worktree", "list", "--porcelain")
    out: List[Tuple[str, Optional[str]]] = []
    if done is not None and done.returncode == 0:
        path, branch = "", None
        for line in (done.stdout or "").splitlines() + [""]:
            if not line.strip():
                if path:
                    out.append((path, branch))
                path, branch = "", None
                continue
            key, _, value = line.partition(" ")
            if key == "worktree":
                path = value.strip()
            elif key == "branch":
                # refs/heads/<name> -> <name>
                branch = value.strip().removeprefix("refs/heads/") or None
    return out


@contextmanager
def _span(name: str):
    """Time a part of :func:`attach` into the profiler it was handed, as
    ``row.live.work.<name>`` (claunch-lrt95.21). Without one (every call
    outside a profiled session-list build) it costs an attribute read."""
    prof = getattr(_poll, "prof", None)
    if prof is None or getattr(_poll, "depth", 0):
        # Off, or inside another part: the outer part already counts it, and
        # the parts must not overlap for ``rest`` to be what none covers.
        yield
        return
    _poll.depth = 1
    started = time.perf_counter_ns()
    try:
        yield
    finally:
        _poll.depth = 0
        seconds = (time.perf_counter_ns() - started) / 1e9
        prof.add(f"{PROFILE_SECTION}.{name}", seconds)
        _poll.spent = getattr(_poll, "spent", 0.0) + seconds


#: The session list's section for :func:`attach` (``list_profile``); the
#: parts are ``<section>.<part>`` and what no part covers is
#: ``<section>.rest``.
PROFILE_SECTION = "row.live.work"


#: One list build's repository reads (claunch-gfm8r): repository common dir
#: -> :class:`_RepoRead`, held from :func:`begin_poll` to :func:`end_poll` so
#: every row of one build sees one answer and the signature is computed once
#: per repository per build.
_poll = threading.local()


def begin_poll() -> None:
    """Open a list build's scope (called where the build assembles its rows)."""
    _poll.reads = {}
    _poll.branches = {}


def end_poll() -> None:
    """Close it; the kept entries are the answer again."""
    _poll.reads = None
    _poll.branches = None


#: How long a directory's checked-out branch is reused outside a build. A
#: worktree is cut once and an agent switches branches at most a few times a
#: turn, while :func:`by_branch` asks for the same handful of directories once
#: per row of every session list: measured 20.6 ms per call here (a ``git``
#: fork), which is the dominant per-row cost of the rail's build
#: (claunch-igq4t, 2026-11-30).
BRANCH_TTL = 30.0
_branches: Dict[str, Tuple[Optional[str], float]] = {}


def _branch_at(path: str, index: Optional["_CheckoutIndex"] = None) -> Optional[str]:
    """The branch checked out at ``path``, read at most once per build.

    A checkout the repository's worktree list names is answered from that
    list (``index.branch_of``) with no git call: the list is kept current by
    the worktree half of :func:`repo_signature`, which carries every checkout's
    ``HEAD``, so a branch switch replaces it (claunch-lrt95.21). The fork
    below cost 5 ms quiet per row and was taken by every row of a build
    once :data:`BRANCH_TTL` ran out.

    Any other directory (a subdirectory of a checkout, a path the list
    spells differently): inside a build (:func:`begin_poll`) the reading is
    kept for the whole build, however many rows ask -- the branches a build
    sees cannot move under it without a git write, and one was never
    observed mid-build. Outside one the :data:`BRANCH_TTL` cache answers; a
    miss forks git, as before.
    """
    key = _norm(path)
    if index is not None and key in index.branch_of:
        return index.branch_of[key]
    poll = getattr(_poll, "branches", None)
    if poll is not None and key in poll:
        return poll[key]
    now = time.monotonic()
    hit = _branches.get(key)
    if hit is not None and now - hit[1] < BRANCH_TTL:
        value = hit[0]
    else:
        with _span("branch_at"):
            value = cflow_landing.branch(path)
        _branches[key] = (value, now)
    if poll is not None:
        poll[key] = value
    return value


def _own_branch(branch: Optional[str], session: str,
                sessions: Iterable[str] = ()) -> bool:
    """Whether ``branch`` is one this session cut for a round.

    ``branch-setup`` names every round branch ``<session>-<gist>``, so the
    session's own name followed by a separator is the mark. The separator is
    what makes it the session's: without it a session ``s2`` would claim the
    round branch of ``s2-something`` only, but a session ``s2-r`` would take
    ``s2-round`` by plain string prefix, which is a different session's round.

    The separator alone is not enough when session names themselves share a
    prefix: a child ``s6451-qf5-10`` of ``s6451-qf5`` cuts
    ``s6451-qf5-10-<gist>``, which also starts with ``s6451-qf5-``
    (claunch-uw23d). ``sessions`` are the other session names known; the
    longest one that matches the branch owns it, so a longer name that
    extends ``session`` and also matches takes the branch away from it.
    With no names (none passed, or the directory unreadable) the separator
    rule is the whole answer, as before.
    """
    if not branch or not session:
        return False
    if branch in TRUNKS:
        return False
    if not (branch == session or branch.startswith(session + "-")):
        return False
    # A longer name that owns the branch is the branch itself or a part of it
    # ending before a ``-``, past ``session + "-"``: looked up in the set
    # instead of walking every known name (claunch-lrt95.14.1).
    known = sessions if isinstance(sessions, (set, frozenset)) else set(sessions)
    if not known:
        return True
    if branch != session and branch in known:
        return False
    for i in range(len(session) + 1, len(branch)):
        if branch[i] == "-" and branch[:i] in known:
            return False
    return True


def _session_names(*, fresh: bool = False) -> FrozenSet[str]:
    """The names of the sessions this daemon knows: the directories under
    :func:`paths.sessions_root`. An exited session keeps its directory; an
    archived one or one cleared with ``clear-sessions --logs`` does not, so
    its branches fall back to the separator rule. Unreadable is empty."""
    root = paths.sessions_root()
    key = str(root)
    hit = None if fresh else _names_cache.get(key)
    if hit is not None and time.monotonic() - hit[2] < NAMES_TTL:
        return hit[0]
    try:
        mtime = os.stat(root).st_mtime_ns
    except OSError:
        now = time.monotonic()
        _names_cache[key] = (frozenset(), -1, now, now)
        return frozenset()
    if (hit is not None and hit[1] == mtime
            and time.monotonic() - hit[3] < NAMES_MAX_AGE):
        _names_cache[key] = (hit[0], mtime, time.monotonic(), hit[3])
        return hit[0]
    # The mtime is read before the listing, so a directory made while it
    # runs moves the mtime past the one stored and the next check lists
    # again. The times are taken after it: a listing slower than the TTL
    # must still serve the calls after it (claunch-ipbux).
    try:
        with os.scandir(root) as entries:
            names = frozenset(e.name for e in entries if e.is_dir())
    except OSError:
        names = frozenset()
    now = time.monotonic()
    _names_cache[key] = (names, mtime, now, now)
    return names


def by_branch(home: str, session: str) -> Optional[str]:
    """The checkout of ``home``'s repository that holds a round branch this
    session cut, or None.

    This is the answer for the move the transcript does not record. A worker
    spawned into its parent's checkout inherits that directory as its
    ``cwd``, and if it reaches its own worktree with ``git -C`` rather than
    by standing there, no transcript entry says so -- :func:`resolve` then
    has nothing to accept and the caller measures the inherited directory,
    which is the parent's round (claunch-1o6cs: the landing request carried
    the parent's branch and tip, and the leader held the merge).

    An inference, and it is only used where the transcript had no answer:
    a recorded ``cd`` is what the session stood in, this is a read of what it
    cut. Several candidates are possible (a session's earlier rounds leave
    their checkouts behind); the one whose branch was committed to last is the
    round being worked, which is the one a landing request is about. The
    times come from one ``for-each-ref`` over ``refs/heads/``, and a
    checkout's branch tip is its HEAD. Ties keep ``worktree list`` order,
    which is the order the checkouts were made in.
    """
    if not home or not session:
        return None
    mine = _repo(home)
    if mine is None:
        return None
    # The directory the session was started in, when it is already standing on
    # one of its own round branches, IS where it works -- searching further
    # would answer with an older round's checkout left behind by a previous
    # round of this same session.
    with _span("names"):
        names = _session_names()
    index = _checkout_index(home)
    if _own_branch(_branch_at(home, index), session, names):
        return None
    # Only a session that inherited ANOTHER checkout is searched for. A session
    # started at the repository's main checkout works there until a recorded
    # move says otherwise, and a round branch of the same name lying in a
    # worktree is then either an earlier round's leftover or another session
    # recycled onto this name -- `worktree.child_name` records that names are
    # reused after `clear-sessions`, so adopting one would wake a new worker on
    # someone else's branch. The inherited case is the one with no answer
    # otherwise: the parent's checkout is not a trunk, so `resolve` refuses it
    # and the caller would measure the parent's round.
    if index is None:
        return None
    here = _norm(home)
    if here == index.main:
        return None
    candidates = [(path, branch) for path, branch, norm in index.by_prefix.get(session, ())
                  if norm != here and _own_branch(branch, session, names)]
    if not candidates:
        return None
    # One read for every candidate's commit time (claunch-gfm8r): the call
    # this used to make per candidate -- ``head`` then ``log -1`` -- is two
    # child processes each, and a populated machine has enough round
    # checkouts that the read is most of ``by_branch``'s cost.
    stamps = _branch_stamps(home, session, names)
    if stamps is None:
        return None
    best: Optional[Tuple[float, str]] = None
    for path, branch in candidates:
        if _repo(path) != mine:
            continue
        stamp = stamps.get(branch)
        if stamp is None:
            # The branch list did not carry it, so its tip is not readable
            # here -- the same answer ``head`` gave when it came back empty.
            continue
        if best is None or stamp >= best[0]:
            best = (stamp, path)
    return os.path.abspath(best[1]) if best else None


def _branch_stamps(home: str, session: str,
                   sessions: Iterable[str] = ()) -> Optional[Dict[str, float]]:
    """Round branch -> committer time, or None.

    Picked out of :func:`_heads` -- the whole ``refs/heads/`` namespace read
    once per repository with the full refname. A ``refs/heads/<session>-*``
    pattern matches with ``FNM_PATHNAME``, so ``*`` stops at ``/`` and a round
    branch whose gist contains one (``s2-fix/part``) is absent from that
    answer; ``%(refname:short)`` prints ``heads/<name>`` when a tag shares the
    branch's short name, which misses the same lookup. Either way a checkout
    this session cut comes back unowned and the caller falls to the recorded
    directory -- the inference this module exists to make.

    The keys are the same branch strings ``worktree list`` reports, and the
    ownership filter is :func:`_own_branch` with the same ``sessions``: the
    prefix is not ownership (``s2`` vs ``s2-r``), and ``session`` itself is a
    name a round branch can have.
    """
    heads = _heads(home)
    if heads is None:
        return None
    return {name: when for name, when in heads.items()
            if _own_branch(name, session, sessions)}


def current_repository(run_cwd: Any) -> Optional[str]:
    """The repository a ``new-worktree`` answer with no path means
    (claunch-wulwa): the main checkout of the repository ``run_cwd`` belongs
    to -- the first ``worktree`` entry of ``git worktree list --porcelain``
    (the bare directory for a bare repository). ``run_cwd`` is the directory
    the run is stored in; when it is a linked worktree (``.claude/worktrees/x``)
    the answer is still the main checkout, never that worktree. None when
    ``run_cwd`` is not a directory in a git repository or git does not answer.

    Read without :data:`_checkout_cache`: the move is validated against what
    git says now (see :func:`approved_move`)."""
    where = str(run_cwd or "").strip()
    if not where or not os.path.isdir(where):
        return None
    done = _git(where, "worktree", "list", "--porcelain")
    if done is None or done.returncode != 0:
        return None
    for line in (done.stdout or "").splitlines():
        key, _, value = line.partition(" ")
        if key == "worktree" and value.strip():
            path = value.strip()
            return os.path.abspath(path) if os.path.isdir(path) else None
    return None


def selected_repository(reason: Any, run_cwd: Any = None) -> str:
    """The repository path a person typed as the reason of a ``new-worktree``
    answer, as the move reads it: surrounding whitespace dropped and a leading
    ``~`` / ``~user`` expanded to that home (claunch-9wghc -- an answer of
    ``~/works/claunch`` used to fail ``os.path.isabs`` and stop the move after
    the worktree was already made). Anything else is left as typed, so a
    relative path still fails the absolute-path check.

    An empty reason means the current repository (claunch-wulwa):
    :func:`current_repository` of ``run_cwd``, or ``""`` when that cannot be
    measured (or no ``run_cwd`` is given), which no check accepts."""
    text = str(reason or "").strip()
    if not text:
        return (current_repository(run_cwd) or "") if run_cwd else ""
    return os.path.expanduser(text) if text.startswith("~") else text


#: The workspace-gate options that move the run into a new checkout
#: (claunch-fnu6g E). ``new-worktree`` leaves uncommitted changes behind as a
#: patch (D2); ``new-worktree-copy`` applies that patch in the new tree.
MOVE_DECISIONS = frozenset({"new-worktree", "new-worktree-copy"})


def _answered_at_the_gate(state: dict, answer: dict) -> bool:
    """Whether ``answer`` is a real workspace-gate answer, not a hand-written
    value in ``state``.

    A person's answer (``by: user``) is taken as it stands. Any other
    answerer -- notably the tree owner the gate is delegated to (claunch-fnu6g
    E, D7) -- must point at an answered ask the run recorded
    (``answer["ask"]``, set by ``runtime._ask_resolve``) whose decision is the
    same. That keeps a caller from minting a move by writing a ``by`` value
    into run data; the engine's own answer is the only other door."""
    if answer.get("by") == "user":
        return True
    ask_id = str(answer.get("ask") or "").strip()
    if not ask_id:
        return False
    rec = (state.get("asks") or {}).get(ask_id)
    if not isinstance(rec, dict) or rec.get("status") != "answered":
        return False
    recorded = (rec.get("answer") or {}).get("decision")
    return str(recorded or "").casefold() == str(answer.get("decision") or "").casefold()


def approved_move(state: dict, home: str) -> Optional[str]:
    """Validate the current run's gate-selected checkout against Git.

    A tree is returned only when the workspace gate actually chose a move
    (claunch-fnu6g E): the run is live, ``data.workspace_move`` records this
    directory as its ``run_cwd`` (or the session already stands in the
    recorded ``worktree`` -- a retry after the move), and
    ``result['workspace-gate']`` carries a ``new-worktree`` /
    ``new-worktree-copy`` answer. Who answered matters only for provenance: a
    person's answer stands on ``by: user``; an owner's answer must resolve to
    the answered ask (:func:`_answered_at_the_gate`)."""
    if state.get("status") in ("done", "aborted", "failed"):
        return None
    move = (state.get("data") or {}).get("workspace_move") or {}
    answer = ((state.get("result") or {}).get("workspace-gate") or {}).get("value") or {}
    if not isinstance(move, dict) or not isinstance(answer, dict):
        return None
    if not move.get("run_cwd"):
        return None
    if _norm(str(move["run_cwd"])) != _norm(home) \
            and _norm(str(move.get("worktree") or "")) != _norm(home):
        # ``run_cwd`` is the directory the gate was asked in; ``worktree`` is
        # where it sent the session. A verify retry runs in the latter, and the
        # record is the same run's -- not a stale one from another directory.
        return None
    if answer.get("decision") not in MOVE_DECISIONS or not _answered_at_the_gate(state, answer):
        return None
    tree = str(move.get("worktree") or "")
    repository = str(move.get("repository") or "")
    # run_cwd was checked equal to home above: an empty reason is home's
    # repository (claunch-wulwa).
    selected = selected_repository(answer.get("reason"), home)
    if not all(os.path.isabs(p) and os.path.isdir(p) for p in (tree, repository, selected)):
        return None
    # Re-read the repository identity here: these paths may have been removed
    # and recreated since approval, whereas _repo caches successful lookups.
    repo = cflow_landing.common_dir(repository)
    if (not repo or cflow_landing.common_dir(tree) != repo or
            cflow_landing.common_dir(selected) != repo):
        return None
    branch = str(move.get("branch") or "")
    top = _git(tree, "rev-parse", "--show-toplevel")
    head = _git(tree, "symbolic-ref", "--quiet", "--short", "HEAD")
    if (not branch or not os.path.isfile(os.path.join(tree, ".git")) or
            top is None or top.returncode != 0 or
            _norm(top.stdout.strip()) != _norm(tree) or
            head is None or head.returncode != 0 or head.stdout.strip() != branch):
        return None
    return os.path.abspath(tree)


def of(sdef: Any, *, infer: bool = True) -> Optional[str]:
    """Where the session with definition ``sdef`` works, when that differs
    from ``sdef.cwd``; None otherwise (see the module docstring).

    ``infer=False`` stops after the two recorded answers (the saved work
    location and the transcript's newest ``cwd``) and never runs
    :func:`by_branch`, the read that walks a repository's checkouts with git
    per candidate. The session list's ``?cwd=`` filter asks this of exited
    rows the list has not read yet (claunch-pxir7.2): measured over 1,073
    rows, the full answer cost 4.5s and 1,016 git calls warm, this one 0.04s
    and 4.

    Two reads, in that order: the newest ``cwd`` the transcript records (the
    move that was made by standing somewhere), and -- only when that answers
    nothing -- the checkout holding a round branch named for this session
    (:func:`by_branch`). The second is what a spawned worker needs: it is
    handed its parent's directory and its own work is in a checkout the
    transcript never names.
    """
    if sdef is None:
        return None
    from . import work_location
    with _span("saved"):
        saved = work_location.validated(str(getattr(sdef, "name", "") or ""),
                                        str(getattr(sdef, "cwd", "") or ""))
    if saved:
        return saved
    if str(getattr(sdef, "harness", None) or CLAUDE_HARNESS) != CLAUDE_HARNESS:
        return None
    home = str(getattr(sdef, "cwd", "") or "")
    try:
        with _span("transcript"):
            where = last_cwd(ctxsize.transcript_of(sdef))
    except Exception:  # noqa: BLE001 - a lookup never fails its caller
        return None
    with _span("resolve"):
        moved = resolve(home, where)
    if moved or not infer:
        return moved
    return by_branch(home, str(getattr(sdef, "name", "") or ""))


def of_session(manager: Any, name: Optional[str]) -> Optional[str]:
    """:func:`of` for the session called ``name``, alive or not; None when the
    manager does not know it."""
    if not name:
        return None
    try:
        session = manager.get(name)
    except Exception:  # noqa: BLE001
        return None
    return of(getattr(session, "sdef", None))


def attach(info: dict, sdef: Any, prof: Any = None) -> dict:
    """Add :data:`FIELD` to a session row when the session works elsewhere.

    ``prof`` is the session list's profiler (``list_profile``) when it is on:
    the parts of this call are added to it as ``row.live.work.<part>`` and
    what they do not cover as ``row.live.work.rest`` (claunch-lrt95.21), so
    a slow ``row.live.work`` names the step that spent it.
    """
    if prof is None or not getattr(prof, "enabled", False):
        return _attach(info, sdef)
    _poll.prof, _poll.spent = prof, 0.0
    started = time.perf_counter_ns()
    try:
        return _attach(info, sdef)
    finally:
        total = (time.perf_counter_ns() - started) / 1e9
        prof.add(f"{PROFILE_SECTION}.rest", max(0.0, total - _poll.spent))
        _poll.prof = None


def _attach(info: dict, sdef: Any) -> dict:
    from . import work_location
    try:
        where = of(sdef)
        with _span("record"):
            record = work_location.read(str(getattr(sdef, "name", "") or "")) if where else None
        if record:
            from .. import cli_beads
            try:
                with _span("board"):
                    ref = cli_beads.resolve(record["board_cwd"])
            except (OSError, ValueError) as exc:
                raise work_location.WorkLocationError(f"cannot resolve original board: {exc}") from exc
            current = os.path.normcase(os.path.abspath(ref.db)) if ref else ""
            saved = os.path.normcase(os.path.abspath(record["board_db"])) if record["board_db"] else ""
            if current != saved:
                raise work_location.WorkLocationError("original board now resolves to a different database")
    except work_location.WorkLocationError as exc:
        info["work_cwd_error"] = str(exc)
        return info
    if where:
        info[FIELD] = where
        if record and _norm(record["worktree"]) == _norm(where):
            info["work_cwd_issue"] = record.get("issue", "")
            info["work_board_cwd"] = record["board_cwd"]
            info["work_board_db"] = record["board_db"]
    return info
