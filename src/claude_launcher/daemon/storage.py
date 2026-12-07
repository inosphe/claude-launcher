"""How much a session's scratch directory holds, measured off the loop and kept.

The dashboard wants one number on a session's card and a breakdown behind it,
and the rail that draws those cards polls once a second. A walk over a scratch
directory is not something to put on that path: the sessions on this machine
routinely hold 8,000 to 13,000 files there, and the walk costs hundreds of
milliseconds to seconds (the same measurement that made
``artifact_cleanup._snapshot`` carry a deadline). Paid once a second per
session it would spend the whole event loop -- the daemon serves every request
of every session from one loop, so the poll would stall the terminal as well.

So the walk runs in a worker thread (``asyncio.to_thread``), the answer is
kept per session for :data:`TTL` seconds, and the rail reads only the cached
number (a dict lookup). ``?refresh=1`` -- the panel's button -- measures again
now; overlapping asks for one session share a single walk
(:meth:`Storage.measure`), because two open tabs must not double the cost of
exactly the request a person made because the number looked stale.

The walk follows ``artifact_cleanup._snapshot`` in the one decision that
matters for correctness: **links are never followed**. A session's scratch
holds preview worktrees and junctions to other trees, and following one would
count another tree's bytes as this session's (and a junction can loop). A
link itself is counted as zero bytes. Beyond that this walk answers a weaker
question than the cleanup's fingerprint -- bytes, files, dirs, and the total
per top-level entry -- under a time and depth budget (:data:`MAX_SECONDS`,
:data:`MAX_DEPTH`) that sets ``truncated`` rather than presenting a partial
walk as a total.

Most trees have not changed since their last walk, and the walker revisits
every running session each :data:`TTL`. So each walk keeps its listing of
every directory (:class:`_Dir`) for the next one: a directory whose
``(inode, mtime)`` still match is not read again, and only its subdirectories
are ``lstat``-ed to check their own signatures. On the trees these sessions
hold, that is 2.6 s -> 0.27 s for 435k files in 47k directories
(claunch-lrt95.26). The one change the signature cannot see -- a file resized
in place -- is bounded by :data:`FULL_TTL`.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import stat
import threading
import time

from . import paths

log = logging.getLogger(__name__)

#: How long a measurement stands before the panel's next open walks again.
TTL = 60.0

#: Wall-clock budget for one walk. Past it the answer is a partial one and
#: says so; a scratch on a slow disk must not hold a worker thread open for a
#: minute while the panel waits.
MAX_SECONDS = 8.0

#: Directory depth past which the walk stops descending. Deep enough for the
#: worktrees that live under a scratch, shallow enough that a pathological
#: tree cannot keep a thread busy.
MAX_DEPTH = 24

#: How long a directory's listing is reused before the directory is read again.
#: A listing is reused while the directory's ``(inode, mtime)`` are unchanged,
#: which catches every name created, deleted or renamed in it. A file that
#: changes size in place does not move its directory's mtime, so its bytes can
#: be this many seconds stale -- the bound on what the reuse can miss.
FULL_TTL = 600.0

#: A directory changed within this many nanoseconds before it was listed is
#: listed again next time: a change landing in the same mtime tick as the
#: listing would leave the mtime equal and be missed (git's "racy" index
#: entries, for the same reason). Two seconds covers the coarsest common
#: timestamp resolution.
RACY_NS = 2_000_000_000

#: Per session: (root listing, when it was last walked, root path). The next
#: walk of that session reuses the listings that still hold.
_TREES: dict[str, tuple] = {}
_TREES_LOCK = threading.Lock()

#: A session whose tree has not been walked for this long drops its listings:
#: the background walker revisits a running session every :data:`TTL`, and a
#: session that has exited is never walked again.
TREE_IDLE = 600.0


def _is_link(st) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _empty(name: str, root: Path) -> dict:
    return {
        "session": name,
        "root": str(root),
        "bytes": 0,
        "files": 0,
        "dirs": 0,
        "scanned_at": _now(),
        "stale": False,
        "truncated": False,
        "error": None,
        "entries": [],
    }


def scan(name: str) -> dict:
    """Measure ``name``'s scratch directory. Runs in a worker thread.

    ``root`` is ``paths.session_scratch_dir(name)``. A directory that is not
    there answers zeros rather than an error -- a session that never wrote
    anything is an ordinary session, not a broken one. A walk that could not
    read part of the tree reports ``truncated`` and carries the first refusal
    in ``error``: the total is then a lower bound and the caller can say so
    instead of presenting it as exact.
    """
    root = Path(paths.session_scratch_dir(name))
    doc = _empty(name, root)
    try:
        st = os.lstat(root)
    except FileNotFoundError:
        return doc
    except OSError as exc:
        doc["error"] = f"{type(exc).__name__}: {exc}"
        return doc
    if _is_link(st):
        # Measuring through it would count a tree this session may not own.
        doc["error"] = "scratch directory is a link; not followed"
        return doc
    if not stat.S_ISDIR(st.st_mode):
        doc["error"] = "scratch path is not a directory"
        return doc

    base = os.fspath(root)
    totals: dict[str, dict] = {}
    errors: list[str] = []
    with _TREES_LOCK:
        held = _TREES.get(name)
    prior = held[0] if held is not None and held[2] == base else None
    tree = _walk(base, st, prior, doc, totals, errors)
    now = time.monotonic()
    with _TREES_LOCK:
        if tree is not None:
            _TREES[name] = (tree, now, base)
        for other in [k for k, v in _TREES.items() if now - v[1] > TREE_IDLE]:
            del _TREES[other]

    doc["entries"] = sorted(totals.values(), key=lambda r: (-r["bytes"], r["path"]))
    if errors:
        doc["error"] = errors[0]
        doc["truncated"] = True
    return doc


def _walk(base: str, root_st, prior: "_Dir | None", doc: dict,
          totals: dict[str, dict], errors: list[str]) -> "_Dir | None":
    """Walk the tree under ``base`` into ``doc``/``totals``; return its listings.

    A directory whose listing in ``prior`` still holds (:meth:`_Dir.holds`)
    is not read: its file counts are taken from the listing and only its
    subdirectories are ``lstat``-ed, to check their own signatures. Every
    directory is still visited -- a change deep in the tree moves only the
    mtime of the directory it happened in, never its parents', so no
    directory can vouch for what is below it.

    The walk is depth-first in name order, the order ``os.walk`` took, so the
    time budget reaches the same directories it used to. When the budget runs
    out, the listings of directories the walk did not reach are carried over
    unchanged: the next walk reuses what this one read and goes further, so a
    tree too large for one budget is finished over a few walks instead of
    being cut at the same place every time.
    """
    deadline = time.monotonic() + MAX_SECONDS
    now = time.time_ns()
    root: _Dir | None = None
    # (path, top-level entry, depth, lstat, prior listing, parent, index in parent)
    stack: list[tuple] = [(base, "", 0, root_st, prior, None, 0)]
    while stack:
        path, top, depth, st, old, parent, idx = stack.pop()
        if time.monotonic() > deadline:
            doc["truncated"] = True
            for *_, kept, owner, at in [(path, top, depth, st, old, parent, idx), *stack]:
                if owner is not None:
                    owner.children[at] = kept
            break
        stats = old.holds(path, st, now) if old is not None else None
        if stats is not None:
            node = old.again()
            olds = old.children
        else:
            listed = _list(path, st, depth == 0, errors)
            if listed is None:
                continue
            node, stats = listed
            by_name = dict(zip(old.names, old.children)) if old is not None else {}
            olds = [by_name.get(n) for n in node.names]
        if parent is None:
            root = node
        else:
            parent.children[idx] = node

        doc["files"] += node.files
        doc["bytes"] += node.bytes
        if depth == 0:
            for name_, size in node.rows:
                totals[name_] = {"path": name_, "bytes": size, "files": 1}
        elif node.files:
            row = totals.get(top)
            if row is None:
                row = totals[top] = {"path": top, "bytes": 0, "files": 0}
            row["bytes"] += node.bytes
            row["files"] += node.files

        if depth >= MAX_DEPTH:
            # Same cut os.walk made: the directory's files count, its
            # subdirectories are neither counted nor entered.
            doc["truncated"] = True
            continue
        doc["dirs"] += len(node.names)
        for i in range(len(node.names) - 1, -1, -1):
            child = node.names[i]
            stack.append((os.path.join(path, child), top or child, depth + 1,
                          stats[i], olds[i], node, i))
    return root


class _Dir:
    """One directory as a walk listed it, kept for the next walk.

    ``ino``/``mtime`` are the directory's own ``lstat`` when it was listed.
    Creating, deleting or renaming anything directly inside a directory moves
    its mtime, so a directory whose ``(ino, mtime)`` still match has the same
    names in it and its listing can be reused without reading it or
    ``lstat``-ing its files. What the signature cannot see is a file that
    grows or shrinks in place (an appended log leaves its directory's mtime
    alone): :data:`FULL_TTL` bounds how long a listing is reused before the
    directory is read again, and so how stale such a file's bytes can be.

    ``files``/``bytes`` count the regular files directly inside. ``rows`` is
    their ``(name, size)`` pairs, kept only for the root, where each file is
    its own top-level entry. ``names`` are the real subdirectories in name
    order (links are not followed, so they are not here) and ``children`` the
    listing of each, ``None`` where no walk has reached it.
    """

    __slots__ = ("ino", "mtime", "listed", "trusted", "files", "bytes", "rows",
                 "names", "children")

    def __init__(self, ino, mtime, listed, trusted, files, nbytes, rows, names):
        self.ino = ino
        self.mtime = mtime
        self.listed = listed
        self.trusted = trusted
        self.files = files
        self.bytes = nbytes
        self.rows = rows
        self.names = names
        self.children: list[_Dir | None] = [None] * len(names)

    def holds(self, path: str, st, now: int) -> list | None:
        """The ``lstat`` of each subdirectory if this listing may be reused.

        ``None`` means read the directory again: its signature moved, the
        listing is past :data:`FULL_TTL`, it was taken too close to the
        directory's last change to be trusted, or a subdirectory is no longer
        the directory it was (which its parent's mtime would normally have
        shown; a listing that cannot be checked is not reused).
        """
        if (not self.trusted or st.st_ino != self.ino or st.st_mtime_ns != self.mtime
                or now - self.listed > FULL_TTL * 1e9):
            return None
        stats = []
        for name_ in self.names:
            try:
                child = os.lstat(os.path.join(path, name_))
            except OSError:
                return None
            if _is_link(child) or not stat.S_ISDIR(child.st_mode):
                return None
            stats.append(child)
        return stats

    def again(self) -> "_Dir":
        """The same listing for a new walk, with its children still to visit."""
        return _Dir(self.ino, self.mtime, self.listed, self.trusted,
                    self.files, self.bytes, self.rows, self.names)


def _list(path: str, st, root: bool, errors: list[str]):
    """Read one directory: ``lstat`` every name in it.

    Returns ``(listing, subdirectory lstats)``, or ``None`` when the directory
    cannot be read at all (the error is in ``errors``). A name that cannot be
    ``lstat``-ed is recorded in ``errors`` and leaves the listing untrusted,
    so the next walk reads the directory again.
    """
    listed = time.time_ns()
    try:
        names = sorted(os.listdir(path))
    except OSError as exc:
        # A subdirectory the walk cannot enter still has to be visible: the
        # caller's number is a lower bound from here on.
        errors.append(f"{type(exc).__name__}: {exc}")
        return None
    trusted = st.st_mtime_ns < listed - RACY_NS
    files = 0
    nbytes = 0
    rows: list | None = [] if root else None
    subdirs: list[str] = []
    stats: list = []
    for name_ in names:
        try:
            item_st = os.lstat(os.path.join(path, name_))
        except OSError as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
            trusted = False
            continue
        if _is_link(item_st):
            # Not followed and not descended into; a Windows junction is a
            # directory to os.walk unless it is pruned here.
            continue
        if stat.S_ISDIR(item_st.st_mode):
            subdirs.append(name_)
            stats.append(item_st)
        elif stat.S_ISREG(item_st.st_mode):
            files += 1
            nbytes += item_st.st_size
            if rows is not None:
                rows.append((name_, item_st.st_size))
        # Special files contribute nothing but are not an error here: a
        # socket in a scratch tree has no size to report.
    listing = _Dir(st.st_ino, st.st_mtime_ns, listed, trusted, files, nbytes,
                   tuple(rows) if rows is not None else None, tuple(subdirs))
    return listing, stats


class Storage:
    """Per-session measurements, kept for :data:`TTL` seconds.

    One instance lives for the daemon's lifetime (``STORAGE`` below). The
    fields are plain dicts so the session-list worker can read a number
    without awaiting anything.
    """

    def __init__(self, ttl: float = TTL) -> None:
        self.ttl = ttl
        self._rows: dict[str, dict] = {}
        self._at: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._queue: list[str] = []
        self._worker: asyncio.Task | None = None

    # -- reads -------------------------------------------------------------

    def cached(self, name: str) -> dict | None:
        return self._rows.get(name)

    def cached_bytes(self, name: str) -> int | None:
        row = self._rows.get(name)
        return None if row is None else int(row.get("bytes") or 0)

    def age(self, name: str) -> float | None:
        at = self._at.get(name)
        return None if at is None else time.monotonic() - at

    def fresh(self, name: str) -> bool:
        age = self.age(name)
        return age is not None and age <= self.ttl

    def reset(self) -> None:
        """Forget every measurement. Tests and nothing else."""
        self._rows.clear()
        self._at.clear()
        with _TREES_LOCK:
            _TREES.clear()
        self._locks.clear()
        self._queue.clear()

    # -- measurements ------------------------------------------------------

    async def measure(self, name: str, *, refresh: bool = False) -> dict:
        """The measurement for ``name``, walking only when it is needed.

        Single-flight: a caller that arrives while another walk for the same
        session is running waits for that walk and takes its answer, so N
        simultaneous asks cost one traversal. ``refresh`` only means "do not
        accept the standing value" -- a walk that finished while this caller
        waited is still this caller's answer.
        """
        started = time.monotonic()
        lock = self._locks.get(name)
        if lock is None:
            lock = self._locks[name] = asyncio.Lock()
        async with lock:
            row = self._rows.get(name)
            if row is not None:
                at = self._at.get(name, 0.0)
                if at >= started:
                    return row
                if not refresh and (time.monotonic() - at) <= self.ttl:
                    return row
            doc = await asyncio.to_thread(scan, name)
            self._rows[name] = doc
            self._at[name] = time.monotonic()
            return doc

    async def read(self, name: str, *, refresh: bool = False) -> dict:
        """What ``/api/sessions/{name}/storage`` answers.

        A standing measurement is returned at once with ``stale`` saying
        whether it has outlived :data:`TTL`; the walk that refreshes it is
        queued behind the answer rather than in front of it. ``refresh``
        waits for a new walk.
        """
        if refresh:
            doc = await self.measure(name, refresh=True)
            return dict(doc, stale=False)
        row = self._rows.get(name)
        if row is None:
            doc = await self.measure(name)
            return dict(doc, stale=False)
        stale = (time.monotonic() - self._at.get(name, 0.0)) > self.ttl
        if stale:
            self.prefetch([name])
        return dict(row, stale=stale)

    # -- background refresh ------------------------------------------------

    def prefetch(self, names) -> None:
        """Queue a background walk for names with no standing measurement.

        Called from the session list, which polls: it must never wait for a
        walk, and it must not queue one per poll either. A name already queued
        or already being walked is skipped, so the queue holds each session at
        most once regardless of how often the rail asks.
        """
        for name in names:
            walking = name in self._locks and self._locks[name].locked()
            if not name or name in self._queue or walking:
                continue
            if self.fresh(name):
                continue
            self._queue.append(name)
        if self._queue and (self._worker is None or self._worker.done()):
            try:
                self._worker = asyncio.create_task(self._drain())
            except RuntimeError:  # no running loop: nothing to schedule on
                self._worker = None

    async def _drain(self) -> None:
        """Walk queued sessions one at a time.

        One at a time on purpose: this is a background chore, and several
        parallel walks would each hold a thread and a slice of the disk while
        the daemon's real work waits on both.
        """
        try:
            while self._queue:
                name = self._queue.pop(0)
                try:
                    await self.measure(name)
                except Exception:  # noqa: BLE001 - one session's tree is not the daemon's
                    log.warning("storage: cannot measure %s", name, exc_info=True)
        finally:
            self._worker = None


#: The daemon's single measurement cache. Module scope so ``api`` can attach a
#: number to a session row in a worker thread without passing anything round.
STORAGE = Storage()


def attach(row: dict, name: str) -> bool:
    """Put the cached measurement on a session row; say whether one is missing.

    Returns True when the row needs a walk -- the caller collects those and
    hands them to :meth:`Storage.prefetch` once the poll's own work is done.
    Only the cached values ride the poll: this function never walks.
    """
    doc = STORAGE.cached(name)
    if doc is None:
        return True
    row["storage"] = {
        "bytes": int(doc.get("bytes") or 0),
        "files": int(doc.get("files") or 0),
        "scanned_at": doc.get("scanned_at"),
    }
    return not STORAGE.fresh(name)
