"""Reclaim a session's pytest basetemps once the session has ended.

The gate tools root every run's ``--basetemp`` under one directory
(:mod:`claude_launcher.pytest_basetemp`, ``C:/t`` on Windows) and name it
after the session that ran it:

* ``<session>c<MMDDHHMMSS>`` -- ``tools/changed_tests.py`` (one per run),
* ``train-<tid>c<MMDDHHMMSS>`` -- the same tool inside a merge train
  (``merge_train.tool_env``; no session of this name exists, so this
  reaper never owns one -- the trains prune each other),
* ``<session>w`` -- ``tools/sweep.py``,
* ``<session>-<anything>`` -- a basetemp a session pinned by hand,
* ``<session>`` (the bare name) -- the session's general test directory
  (``$CLAUNCH_TEST_DIR``), non-pytest artifacts included.

``changed_tests.prune_basetemps`` keeps the newest eight of an identity's own
line (a session's, or the whole ``train-*`` family's) while it is still
running, and never touches one something has written to within the last hour
(a live run, whatever its name -- claunch-sav1d).
Nothing reclaimed them after it ended,
and a fleet of sessions each leaving eight 200MB trees behind filled C: to
264MB free (claunch-4zc51). This module is that reclaim: the manager's exit
funnel calls :meth:`BasetempReaper.session_exited`, and the boot calls
:meth:`BasetempReaper.reap_ended` once for the sessions that ended while no
daemon was there to see it.

For every directory that goes, one line describing it is appended to
``basetemp-history.jsonl`` in the daemon directory: which session, when the
run started and ended (from file mtimes), how many xdist workers it used
(``popen-gw*``), its size, and -- when the run left one -- the
``claunch-run.json`` summary ``changed_tests`` writes (tree, exit code,
counts). The numbers are counted by the walk that deletes the files, so a
tree is walked once. Lines older than :data:`HISTORY_RETENTION_DAYS` are
dropped.

A directory is renamed to ``.reaping-<id>-<name>`` before anything inside
it is deleted, and the walk rests every :data:`STEP_ENTRIES` entries. A
daemon stopped in the middle leaves that tombstone; the next boot pass
finishes it first (:meth:`BasetempReaper._resume`) and writes the row the
interrupted erase did not, keyed by ``reap_id`` so no tree is counted twice.

Ownership is decided by name, and names nest: ``s99`` is a prefix of
``s995``, and ``s995-*`` also matches ``s995-rev2c1011...``. A directory
therefore belongs to the *longest* known session name that matches it, and a
session reaps only what belongs to it -- never what belongs to a session
that is still running.

A daemon shutdown is not an ending: the manager does not run exit hooks for
it, and :meth:`reap_ended` skips every session that is still running or held,
so a restart deletes nothing a live session is using.

Two kinds of tree outlive every exit hook, and :meth:`reap_ended` sweeps them
at boot: those of sessions whose records ended while no daemon was up (they
reach :meth:`BasetempReaper.reap` through the registry) and those whose session
is in no registry at all -- an instance that was cleared, a record that never
came back from a restart. The second kind is attributed by the name alone:
only a directory shaped like a session's basetemp, claimed by no registry and
without a write for :data:`ORPHAN_AGE` days, is removed. ``claunch basetemp
prune`` is the same selection on demand, adding ended sessions and defaulting
to a dry run.

Held sessions are kept by both: ``held_at`` reads as running, in this
instance's registry and in every other one (claunch-2hnyf).

Names are only unique within one daemon instance -- each named instance
(``<base home>/daemons/<name>``) hands out its own ``sN`` -- while the
Windows root is one ``C:/t`` for the whole machine. So before anything goes,
:func:`foreign_live` reads every *other* instance's registry, and a name that
is running or held there is skipped: an ``s1`` that ended here must not take
the trees of the ``s1`` still running under ``local2``.

Boot and the exit funnel only see a session *end*, so a leader that swept
several times between two handoffs kept every generation until the next one
(claunch-ssroc: four trees, ~375k inodes and 2.0GB on 2026-10-22). The
periodic pass, :meth:`BasetempReaper.reap_live` on
:class:`BasetempClock`, closes that while sessions are still running:

* a live session's sweep generations (``<session>w``, ``<session>w<number>``,
  and the ``<session>-<label>w`` a run from a differently-named worktree
  leaves) -- the newest one is kept, and of the rest only those whose
  directory was last written ``basetemp_sweep_hours`` ago (default 6);
* a name no session of this instance owns (``sweepw``, ``dfv2-*``,
  ``s1162tree*``) -- once it is ``basetemp_orphan_days`` old (default 7).

Both branches read their keys from the config on every pass, and 0 turns the
branch off. A session holding a measurement-window grant is skipped whole:
its run is writing into its basetemp right now and the grant does not say
which directory that is. So a leader that sweeps for an hour holds the
grant for an hour and nothing of its own is reaped meanwhile -- the next
pass after the release takes it (329 trees under s29 on 2026-10-22). If a
person ever asks why a live root is not shrinking, this is the reason to
check first: ``claunch window status``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import queue
import re
import sqlite3
import stat
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Tuple

from .. import atomic, pytest_basetemp
from ..worktree_clone import links
from . import paths

log = logging.getLogger(__name__)

HISTORY_NAME = "basetemp-history.jsonl"
HISTORY_RETENTION_DAYS = 30
HISTORY_RETENTION = HISTORY_RETENTION_DAYS * 86400.0

#: How old a basetemp whose owner no registry lists must be before the boot
#: sweep (and ``claunch basetemp prune`` with its default) removes it. The
#: gate tools write into a tree for as long as a run lasts, so a name with no
#: live owner and no write for days is not a run anything is using. It is the
#: age :func:`newest_mtime` measures, one level deep.
ORPHAN_AGE_DAYS = 3
ORPHAN_AGE = ORPHAN_AGE_DAYS * 86400.0

#: The summary ``tools/changed_tests.py`` leaves in a basetemp it ran in.
RUN_SUMMARY = "claunch-run.json"

#: Defaults for the periodic pass; live values are ``basetemp_sweep_hours``
#: and ``basetemp_orphan_days`` in ``store.DAEMON_DEFAULTS``. 0 turns the
#: branch off.
SWEEP_HOURS = 6.0
ORPHAN_DAYS = 7.0

#: Seconds between periodic passes. A generation is hours old before it goes
#: and an orphan days, so an hour costs nothing and keeps the root scan off a
#: busy machine's back.
TICK = 3600.0

#: What the boot pass waits for before it starts (claunch-d18v8.4): the first
#: minute of a daemon is when every browser, terminal and session reconnects,
#: and the trees it reclaims have waited since the previous run anyway.
BOOT_DELAY = 60.0

#: Seconds a reaping run rests between two directories, so a long list of
#: large trees leaves the disk and the interpreter free for requests in between.
DIR_PAUSE = 0.2

#: Inside one tree the erase removes at most :data:`STEP_ENTRIES` entries and
#: then sleeps :data:`STEP_PAUSE` seconds (claunch-k2u7a). A 25,000-file
#: tree used to be described and then removed in two uninterrupted walks; on
#: this host one walk of 1,000 files costs about 35 ms of CPU, so a step is
#: ~7 ms of work against 50 ms of rest. Constants, not daemon settings: no
#: Settings page edits them.
STEP_ENTRIES = 200
STEP_PAUSE = 0.05

#: A tree whose own mtime or ``popen-gw*`` mtime is younger than this is
#: treated as a run that is still writing, and is left for a later pass
#: (checked right before the tree is renamed, not once per pass). An xdist
#: run creates a test directory under its gateway for every test, so ten
#: minutes without one is not a run in progress.
LIVE_WINDOW = 600.0

#: A tree being erased is first renamed to ``.reaping-<id>-<name>`` in the same
#: root. The rename is atomic, so after a crash a directory is either still
#: under its own name (judged again from scratch) or under this prefix
#: (finished by the next boot, :meth:`BasetempReaper.resume`). No session name
#: starts with a dot, so no ownership rule ever matches one.
TOMBSTONE = ".reaping-"

_STAMP = re.compile(r"c\d{10}")
#: ``tools/sweep.py``'s basetemp under the root: ``<session>w``, the numbered
#: generations a fixed name leaves behind when a later run cannot reuse it
#: (``<session>w2``, ``<session>w15``), and the ``-``-labelled form a run
#: from a differently-named worktree leaves (``<session>-<label>w``).
_SWEEP = re.compile(r"(?:-.+)?w\d*")
#: The same, stamped: ``<session>-<label>t<MMDDHHMMSS>``. Seen on this host as
#: ``s29-egr6yt1014051949`` -- a sweep run whose basetemp carries a run stamp
#: instead of the bare ``w``.
_STAMPED_SWEEP = re.compile(r"-.+t\d{10}")
#: ``popen-gw<N>``: the directory xdist puts under a basetemp for each worker.
_XDIST_WORKER = "popen-gw"
_TRAILING_STAMP = re.compile(r"c\d{10}$")
#: A session name, in the shapes the loop hands out (``s995``) and the
#: suffixes a reused session adds (``s995-rev2``).
SESSION_NAME = re.compile(r"s\d+(?:-[A-Za-z0-9._-]+)?")


def default_root() -> Path:
    """The directory reaped when none is given: the gate tools' root."""
    return pytest_basetemp.root()


def matches(name: str, session: str) -> bool:
    """Whether directory ``name`` has one of ``session``'s shapes under the root.

    The bare ``<session>`` name is the session's general test directory
    (``$CLAUNCH_TEST_DIR``, pytest_basetemp.session_test_dir): non-pytest
    artifacts a session writes there are reaped at its exit exactly like
    its basetemps. It was nobody's shape before that directory existed,
    so claiming it breaks no existing attribution.
    """
    if not session or not name.startswith(session):
        return False
    rest = name[len(session):]
    return rest == "" or bool(_SWEEP.fullmatch(rest)) or bool(_STAMP.fullmatch(rest)) or (
        rest.startswith("-") and len(rest) > 1
    )


def stamped_run(name: str, session: str) -> bool:
    """Whether ``name`` is a ``<session>c<MMDDHHMMSS>`` run basetemp.

    The shape ``tools/changed_tests.py`` writes, one per run. Callers that
    label basetemps for a person (the Artifacts page) read the kind from
    here rather than matching the stamp themselves, so two lists of the same
    root cannot disagree about which directories are a run's.
    """
    if not session or not name.startswith(session):
        return False
    return bool(_STAMP.fullmatch(name[len(session):]))


def sweep_generation(name: str, session: str) -> bool:
    """Whether ``name`` is one of ``session``'s sweep basetemps.

    The shapes ``tools/sweep.py`` writes: the bare ``w``, the numbered
    ``w<digits>``, and the ``-``-labelled ``<label>w`` a run started from a
    differently-named worktree leaves, because the tool names the basetemp
    after ``$CLAUNCH_SESSION`` and that session is the worktree's. Those
    labels are generated (``s29-07cd9bfd7e2cbe0dfc551b74w``), and once the
    worktree session is gone from the registry ``owner()`` collapses the name
    to the base session -- which is alive, so neither this branch nor the
    orphan branch ever reaches them (claunch-9gpqk: 339 such trees under s29
    on 2026-10-22, ~49M inodes by sample).

    A ``-``-labelled name that does *not* end in ``w`` or a run stamp is a
    basetemp a session pinned by hand (``s1160-ctrlj-treeiso``) and is not a
    swept run; the bare ``<session>`` directory is the general test directory.
    Both are left to the exit funnel. ``matches`` keeps answering True for
    them -- only this predicate is the narrower one.

    The name alone cannot settle it: a hand-pinned basetemp may end in ``w``
    (``s677-narrow``, ``s90-ipo2q-preview`` on this host), and a sweep may
    not (``<session>-<label>t<MMDDHHMMSS>``). So the shape is only the gate;
    :func:`is_sweep_tree` reads the content that does settle it, and
    :meth:`BasetempReaper._reap_generations` requires both.
    """
    if not session or not name.startswith(session):
        return False
    rest = name[len(session):]
    return bool(_SWEEP.fullmatch(rest) or _STAMPED_SWEEP.fullmatch(rest))


def is_sweep_tree(path: Path) -> bool:
    """Whether ``path`` holds an xdist run's worker directories.

    ``popen-gw<N>`` is what xdist creates under the basetemp for each worker,
    and it is the one signal that separates a sweep tree from a basetemp a
    session pinned by hand (claunch-9gpqk). One ``scandir`` per candidate,
    stopping at the first match: a serial run leaves none and is left to the
    exit funnel.
    """
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.name.startswith(_XDIST_WORKER) and entry.is_dir():
                    return True
    except OSError:
        return False
    return False


def settings() -> Tuple[float, float]:
    """``(sweep_hours, orphan_days)`` from the daemon config, read now.

    Read on every pass, like the auto-archive keys, so an edit takes effect
    without a restart. ``store`` is imported here rather than at module level:
    it pulls in ``yaml``, and the gate tools import this package under
    ``python -S`` where that import fails (see :mod:`..pytest_basetemp`).
    """
    try:
        from .. import store

        cfg = store.daemon_config()
    except Exception:  # noqa: BLE001 - no config is the defaults, not an error
        return SWEEP_HOURS, ORPHAN_DAYS

    def number(key: str, default: float) -> float:
        try:
            return max(float(cfg.get(key, default)), 0.0)
        except (TypeError, ValueError):
            return default

    return number("basetemp_sweep_hours", SWEEP_HOURS), number(
        "basetemp_orphan_days", ORPHAN_DAYS
    )


def owner(name: str, sessions: Iterable[str]) -> Optional[str]:
    """The longest of ``sessions`` whose shape ``name`` has, or ``None``.

    A session ``name`` matches is a prefix of it, so the candidates are
    ``name``'s own prefixes, longest first, looked up in a set: the cost
    follows the name's length, not the registry's size. Scanning every
    session for every directory held the GIL for minutes at boot with 2563
    sessions and 1047 root entries (claunch-2r7vj). Callers judging many
    names pass a set; any other iterable is copied into one per call.
    """
    known = sessions if isinstance(sessions, (set, frozenset)) else set(sessions)
    for end in range(len(name), 0, -1):
        session = name[:end]
        if session in known and matches(name, session):
            return session
    return None


def looks_like_session(name: str) -> bool:
    """Whether ``name`` has the shape of a session name.

    Only such names are attributed to a session no registry lists: a
    directory called ``logs-2026`` also matches a hand-pinned basetemp shape
    (``logs``), and sweeping that from a root the tests share would be
    guessing about somebody else's data.
    """
    return bool(SESSION_NAME.fullmatch(name))


def derived_owner(name: str) -> Optional[str]:
    """The longest session-shaped prefix a basetemp directory name carries.

    The three shapes nest: ``s995-rev2w`` is ``s995-rev2``'s sweep tree, and
    ``s995`` matches it too as a hand-pinned one. The longest prefix is the
    owner, so a tree shaped like ``s995-rev2``'s is not attributed to
    ``s995`` -- the same rule :func:`owner` applies over registry names.
    """
    candidates = []
    if len(name) > 1 and name.endswith("w"):
        candidates.append(name[:-1])
    stamp = _TRAILING_STAMP.search(name)
    if stamp and stamp.start() > 0:
        candidates.append(name[:stamp.start()])
    dash = name.find("-")
    if dash > 0:
        candidates.append(name[:dash])
    found = [c for c in candidates if matches(name, c)]
    return max(found, key=len) if found else None


def newest_mtime(path: Path) -> Optional[float]:
    """The newest mtime one level into ``path``, or ``None`` when unreadable.

    One level answers the age question for these trees: the tools create the
    ``popen-gw*`` trees while a run is going and pytest creates test
    directories under them, and creating an entry moves its parent's mtime.
    Walking all 25,000 files of every tree just to decide it is old would
    defeat the sweep's purpose.
    """
    try:
        newest = path.stat().st_mtime
    except OSError:
        return None
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    newest = max(newest, entry.stat().st_mtime)
                except OSError:
                    continue
    except OSError:
        pass
    return newest


def live_name(entry: dict) -> Optional[str]:
    """The name of a registry record that is running or held, else ``None``.

    A held session's program has ended but the session has not
    (``Session.held_at``), so it reads as live: resuming it must find its
    basetemps where it left them.
    """
    sdef = entry.get("def") if isinstance(entry.get("def"), dict) else {}
    name = sdef.get("name")
    if name and (entry.get("was_running") or entry.get("held_at")):
        return str(name)
    return None


#: The old spelling, kept for this module's own call sites.
_live = live_name


def registry(directory: Path) -> List[dict]:
    """The session records an instance directory holds, read-only.

    ``sessions.db`` when there is one (opened ``mode=ro`` so a reader never
    creates or migrates another daemon's database), else the legacy
    ``sessions.json`` an instance that predates the database still has.
    """
    db = directory / "sessions.db"
    if db.is_file():
        try:
            conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=5.0)
            try:
                rows = conn.execute("SELECT data FROM sessions").fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            return []
        out = []
        for (data,) in rows:
            try:
                entry = json.loads(data)
            except (ValueError, TypeError):
                continue
            if isinstance(entry, dict):
                out.append(entry)
        return out
    try:
        entries = json.loads((directory / "sessions.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []


def registry_dirs() -> List[Path]:
    """Every directory that may hold a session registry.

    The base is :func:`paths.base_home`, not the launcher home: a named
    instance may run under its own home while its registry stays in the
    base (claunch-llmi1, and the reason ``foreign_live`` reads it too).
    """
    base = paths.base_home()
    dirs = [base / "daemon"]
    try:
        dirs += [p for p in (base / "daemons").iterdir() if p.is_dir()]
    except OSError:
        pass
    return dirs


def foreign_live() -> set:
    """Names running or held in any daemon instance other than this one."""
    own = paths.daemon_dir().resolve()
    names: set = set()
    for directory in registry_dirs():
        try:
            if not directory.is_dir() or directory.resolve() == own:
                continue
        except OSError:
            continue
        names.update(n for n in map(_live, registry(directory)) if n)
    return names


def registry_snapshot(directory: Optional[Path] = None) -> List[tuple]:
    """``(name, ended)`` for this daemon instance's registry, read-only.

    The same judgement :func:`registry_view` makes from live ``Session``
    objects, for callers that have no manager: ``was_running`` is what
    :meth:`SessionManager.persist` writes for a session whose program is up,
    and a held session (``held_at``) reads as running so its basetemps stay.
    """
    base = Path(directory) if directory is not None else paths.daemon_dir()
    out: List[tuple] = []
    for entry in registry(base):
        sdef = entry.get("def") if isinstance(entry.get("def"), dict) else {}
        name = sdef.get("name")
        if not name:
            continue
        live = bool(entry.get("was_running") or entry.get("held_at"))
        out.append((str(name), not live))
    return out


def describe(path: Path) -> dict:
    """Start, end, worker count, file count and size of one basetemp.

    One ``scandir`` per directory and one ``stat`` per file, with the times
    reduced to a minimum and a maximum as the walk goes rather than collected
    into a list that holds a float for every file of a 55,000-file tree.
    """
    first = last = None
    files = size = 0
    workers = 0
    stack = [os.fspath(path)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        # A junction answers is_dir(follow_symlinks=False)
                        # True; links.classify reads the entry's own reparse
                        # attribute, so a link is counted, never walked into.
                        st = entry.stat(follow_symlinks=False)
                        if links.classify(entry.path, st) == links.DIR:
                            if entry.name.startswith(_XDIST_WORKER):
                                workers += 1
                            stack.append(entry.path)
                            continue
                    except OSError:
                        continue
                    if first is None or st.st_mtime < first:
                        first = st.st_mtime
                    if last is None or st.st_mtime > last:
                        last = st.st_mtime
                    files += 1
                    size += st.st_size
        except OSError:
            continue
    times: List[float] = [] if first is None else [first, last]
    if not times:
        try:
            times = [path.stat().st_mtime]
        except OSError:
            times = []
    row: dict = {"workers": workers, "files": files, "bytes": size}
    if times:
        row["started_at"] = _iso(min(times))
        row["ended_at"] = _iso(max(times))
        row["seconds"] = round(max(times) - min(times), 1)
    try:
        summary = json.loads((path / RUN_SUMMARY).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        summary = None
    if isinstance(summary, dict):
        row["run"] = summary
    return row


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def _add_mode(path: str, bits: int) -> None:
    """Add ``bits`` to ``path``'s mode; never assign (claunch-ersj2)."""
    try:
        os.chmod(path, stat.S_IMODE(os.lstat(path).st_mode) | bits)
    except OSError:
        pass


def _scan(path: str) -> list:
    """The entries of ``path``; tests replace this to simulate a failure."""
    with os.scandir(path) as entries:
        return list(entries)


def _unlink(path: str) -> None:
    os.unlink(path)


def _rmdir(path: str) -> None:
    os.rmdir(path)


def _retrying(op: Callable[[str], None], path: str) -> bool:
    """Run ``op(path)``; on refusal add the write bits and try once more.

    Windows refuses to unlink a read-only file (git's ``.git/objects``,
    claunch-4zc51.3); POSIX refuses when the parent lost its write or search
    bit. Both get the bits added and one retry. A path that is already gone
    counts as done: a second reaper (another instance, ``claunch basetemp
    prune``) may be erasing the same tombstone.
    """
    try:
        op(path)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        pass
    _add_mode(os.path.dirname(path), stat.S_IRWXU)
    _add_mode(path, stat.S_IWRITE)
    try:
        op(path)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


class _Erase:
    """One walk that records a tree and removes it, in paced steps.

    ``describe`` followed by ``rmtree`` walked every tree twice: one ``stat``
    per file to write the history row, then rmtree's own listing and unlink
    (two walks per tree, measured as 46 ``scandir`` calls for a 23-directory
    tree). This walk takes the row's numbers from the same ``scandir`` that
    finds the entries it removes, and after every ``step`` removals calls
    ``rest()`` -- the only place a long tree yields to the rest of the daemon.

    Symlinks are removed, never followed. A directory that cannot be listed
    gets read and search back and is listed again (claunch-zbu54: 0200 trees);
    whatever still fails is in ``failed`` and the tree is reported locked.
    """

    def __init__(self, step: int, rest: Callable[[], None]) -> None:
        self.step = max(1, int(step))
        self.rest = rest
        self.failed: List[str] = []
        self.first: Optional[float] = None
        self.last: Optional[float] = None
        self.files = self.size = self.workers = 0
        self._done = 0

    def _count(self) -> None:
        self._done += 1
        if self._done % self.step == 0:
            self.rest()

    def _note(self, st) -> None:
        if self.first is None or st.st_mtime < self.first:
            self.first = st.st_mtime
        if self.last is None or st.st_mtime > self.last:
            self.last = st.st_mtime
        self.files += 1
        self.size += st.st_size

    def _list(self, path: str) -> Optional[list]:
        try:
            return _scan(path)
        except FileNotFoundError:
            return []
        except OSError:
            pass
        _add_mode(path, stat.S_IRWXU)
        try:
            return _scan(path)
        except FileNotFoundError:
            return []
        except OSError:
            self.failed.append(path)
            return None

    def _link(self, path: str) -> None:
        """Remove the link ``path`` itself (claunch-t9ska.13); its target
        stays. No mode is added to it: ``chmod`` follows a link and would
        change the target. The parent gets its bits back for the one retry."""
        for attempt in (0, 1):
            try:
                links.remove_link(path)
                return
            except (FileNotFoundError, ValueError):
                return  # gone, or no longer a link: nothing of ours to remove
            except OSError:
                if attempt:
                    self.failed.append(path)
                    return
                _add_mode(os.path.dirname(path), stat.S_IRWXU)

    def contents(self, top: str) -> None:
        """Remove everything under ``top``, leaving ``top`` itself.

        A link is removed as itself and never walked into (claunch-t9ska.13):
        a junction answers ``DirEntry.is_dir(follow_symlinks=False)`` True on
        Windows, and walking it erased the files of its target -- a worktree,
        say, that a test linked into its basetemp. Each entry is judged by
        :func:`links.classify` on its own lstat. ``top`` itself being a link
        (a basetemp root entry that is a junction, renamed to its tombstone)
        is removed as a link and nothing under it is touched."""
        if links.classify(top) in (links.DIR_LINK, links.FILE_LINK):
            self._link(top)
            self._count()
            return
        # Post-order without recursion: a directory is pushed back after its
        # children so it is removed once they are gone.
        stack: List[Tuple[str, bool]] = [(top, False)]
        while stack:
            path, emptied = stack.pop()
            if emptied:
                if path != top and not _retrying(_rmdir, path):
                    self.failed.append(path)
                self._count()
                continue
            entries = self._list(path)
            if entries is None:
                continue
            stack.append((path, True))
            for entry in entries:
                try:
                    st = entry.stat(follow_symlinks=False)
                    kind = links.classify(entry.path, st)
                except OSError:
                    st, kind = None, links.classify(entry.path)
                if kind == links.MISSING:
                    continue
                if kind == links.DIR:
                    if entry.name.startswith(_XDIST_WORKER) and path == top:
                        self.workers += 1
                    stack.append((entry.path, False))
                    continue
                if st is not None:
                    self._note(st)
                if kind in (links.DIR_LINK, links.FILE_LINK):
                    self._link(entry.path)
                elif not _retrying(_unlink, entry.path):
                    self.failed.append(entry.path)
                self._count()

    def row(self, fallback: Optional[float]) -> dict:
        """The history row's numbers, in :func:`describe`'s shape."""
        times = [self.first, self.last] if self.first is not None else (
            [fallback] if fallback is not None else [])
        row: dict = {"workers": self.workers, "files": self.files, "bytes": self.size}
        if times:
            row["started_at"] = _iso(min(times))
            row["ended_at"] = _iso(max(times))
            row["seconds"] = round(max(times) - min(times), 1)
        return row


def recently_written(path: Path, now: float, window: float) -> bool:
    """Whether ``path`` or one of its ``popen-gw*`` moved within ``window``.

    The same two witnesses ``tools/changed_tests.basetemp_is_live`` reads: the
    directory's own mtime and its xdist gateways'. One ``scandir`` of the top
    level; a tree that cannot be read is not called live (the erase reports
    it locked instead).
    """
    if window <= 0:
        return False
    try:
        newest = path.stat().st_mtime
    except OSError:
        return False
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.name.startswith(_XDIST_WORKER):
                    try:
                        newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
                    except OSError:
                        continue
    except OSError:
        pass
    return (now - newest) < window


def _listing(root: Path) -> List[Path]:
    """The root's entries, sorted, without the tombstones being erased."""
    return sorted(p for p in root.iterdir() if not p.name.startswith(TOMBSTONE))


class BasetempReaper:
    """Deletes ended sessions' basetemps and keeps one line per deletion.

    ``sessions`` returns ``(name, ended)`` for every session the registry
    knows. ``background=False`` runs deletions inline (tests); the daemon
    hands them to one thread of the reaper's own (``basetemp-reaper``),
    because a 25,000-file tree takes seconds to remove and the exit funnel is
    called on the event loop. ``boot_delay`` holds the boot pass back and
    ``pause`` is the rest between two trees of one run (claunch-d18v8.4).

    The thread is the reaper's own and the shared background pool
    (:func:`pools.submit_background`) is not used (claunch-2ybw3.14): every
    pass takes ``self._lock``, so an exit burst of N sessions on the pool put
    N threads to sleep on that lock, and five of them were the whole pool --
    the cflow2 clock and every other ``pools.background`` caller then waited
    behind basetemp deletion. :meth:`_submit` only puts the request on a
    :class:`queue.SimpleQueue` and returns, also on the event loop; the
    thread drains the queue, folds the pending exit names into one
    :meth:`reap`, and runs boot requests (:meth:`reap_boot`) on their own.

    The thread is a daemon thread, so the interpreter does not join it at
    exit (the reason :func:`_in_daemon_thread` gives). Requests still queued
    when the daemon exits are dropped. Nothing is lost on disk by that: the
    next boot's :meth:`reap_ended` reaps every ended session the registry
    lists, which includes those.

    That thread is the only one that scans the root or deletes: the periodic
    pass is queued to it too (:class:`BasetempClock`), where it used to run
    on a thread of its own beside the boot pass. Within a tree the erase
    rests every ``step`` entries (``step_pause``), between trees ``pause``;
    a daemon killed at any point leaves either untouched trees or tombstones
    the next boot finishes (:meth:`_reap_one` gives the order).
    """

    def __init__(
        self,
        sessions: Callable[[], List[tuple]],
        *,
        root: Optional[Path] = None,
        history: Optional[Path] = None,
        background: bool = True,
        foreign: Callable[[], set] = foreign_live,
        grants: Optional[Callable[[], set]] = None,
        boot_delay: Optional[float] = None,
        pause: Optional[float] = None,
        step: int = STEP_ENTRIES,
        step_pause: Optional[float] = None,
        live_window: Optional[float] = None,
        sleep: Optional[Callable[[float], None]] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._sessions = sessions
        self._foreign = foreign
        self._grants = grants if grants is not None else (lambda: set())
        self._root = root
        self._history = history
        self._background = background
        self._lock = threading.Lock()
        # Requests for the reaper thread: (kind, names, done). The thread
        # starts with the first request (_submit) and stays for the daemon's
        # life; it is the only thread that scans the root or deletes.
        self._queue: "queue.SimpleQueue[tuple]" = queue.SimpleQueue()
        self._worker: Optional[threading.Thread] = None
        self._worker_lock = threading.Lock()
        # Inline runs (tests, the CLI) neither wait at boot nor rest between
        # trees, and do not hold back a recently written tree.
        self._boot_delay = boot_delay if boot_delay is not None else (BOOT_DELAY if background else 0.0)
        self._pause = pause if pause is not None else (DIR_PAUSE if background else 0.0)
        self._step = step
        self._step_pause = step_pause if step_pause is not None else (STEP_PAUSE if background else 0.0)
        self._live_window = live_window if live_window is not None else (LIVE_WINDOW if background else 0.0)
        self._sleep = sleep
        self._now = clock
        # Ended sessions with a tree that was still being written at delete
        # time; the periodic pass tries them again.
        self._deferred: set = set()
        self._trimmed_at = 0.0

    @property
    def boot_delay(self) -> float:
        return self._boot_delay

    def _rest(self, seconds: float) -> None:
        if seconds > 0:
            (self._sleep or time.sleep)(seconds)

    @property
    def root(self) -> Path:
        return self._root if self._root is not None else default_root()

    @property
    def history_path(self) -> Path:
        return self._history if self._history is not None else paths.daemon_dir() / HISTORY_NAME

    # ---- what belongs to whom -------------------------------------------- #

    def owned(self, session: str) -> List[Path]:
        """``session``'s basetemps under the root, attributed by longest name."""
        return self._owned_by([session]).get(session, [])

    def _owned_by(self, targets: Iterable[str]) -> dict:
        """``{session: [its basetemps]}`` for ``targets``, from one scan.

        One listing of the root serves every target: the boot pass names
        every ended session, and listing the root once per name repeated the
        whole scan thousands of times (claunch-2r7vj). The targets join the
        registry's names, so an exited session the registry no longer lists
        still claims its own directories.
        """
        wanted = set(targets)
        known = {name for name, _ in self._sessions()} | wanted
        try:
            entries = _listing(self.root)
        except OSError:
            return {}
        found: dict = {}
        for path in entries:
            who = owner(path.name, known)
            if who in wanted and path.is_dir():
                found.setdefault(who, []).append(path)
        return found

    # ---- the two entry points -------------------------------------------- #

    def session_exited(self, session) -> None:
        """The manager's exit hook: reap that session's basetemps."""
        self._submit("exit", [session.sdef.name])

    def reap_ended(self) -> None:
        """At boot: reap ended sessions and old session-shaped orphans.

        The pass starts ``boot_delay`` seconds after the call (``BOOT_DELAY``
        in the daemon) and reads the registry then, so a session that ended
        in between is part of it. The ended and orphan selections share one
        root scan.
        """
        def run() -> None:
            self._submit("boot", [name for name, ended in self._sessions() if ended])

        if self._boot_delay > 0:
            timer = threading.Timer(self._boot_delay, run)
            timer.name = "basetemp-boot"
            timer.daemon = True
            timer.start()
            return
        run()

    def reap_live(self, *, now: Optional[float] = None) -> List[dict]:
        """The periodic pass: old sweep generations of live sessions, and
        names no session owns.

        Runs on the reaper thread (the clock queues it, :meth:`submit_live`).
        A session that is running or held in another instance
        (``foreign_live``) is skipped whole, and so is one holding a
        measurement-window grant -- its run is writing into that basetemp at
        this moment. Ended sessions whose tree was still being written when
        the exit pass reached it (:data:`LIVE_WINDOW`) are tried again here.
        """
        now = self._now() if now is None else now
        sweep_hours, orphan_days = settings()
        rows: List[dict] = []
        with self._lock:
            deferred, self._deferred = sorted(self._deferred), set()
            if deferred:
                rows += self._reap_names(deferred)
            sessions = list(self._sessions())
            names = {name for name, _ in sessions}
            elsewhere = self._foreign()
            held = self._grants()
            try:
                entries = [p for p in _listing(self.root) if p.is_dir()]
            except OSError:
                return rows
            # One owner lookup per entry; the generation branch used to test
            # every entry against every session (7,491 x 741 on 2026-11-29).
            by_owner: dict = {}
            for path in entries:
                by_owner.setdefault(owner(path.name, names), []).append(path)
            if sweep_hours > 0:
                rows += self._reap_generations(
                    by_owner, sessions, elsewhere, held,
                    now - sweep_hours * 3600.0,
                )
            if orphan_days > 0:
                rows += self._reap_orphans(
                    by_owner.get(None, []), elsewhere, now - orphan_days * 86400.0
                )
        return rows

    def _reap_generations(
        self,
        by_owner: dict,
        sessions: List[tuple],
        elsewhere: set,
        held: set,
        cutoff: float,
    ) -> List[dict]:
        """Each live session's sweep generations but the newest, aged out.

        The newest is kept whatever its age: it is the one the next run
        would have reused, and keeping it bounds the pile-up without emptying
        the root under a session that is between sweeps.
        """
        rows: List[dict] = []
        for name, ended in sessions:
            # A session holding a window grant is running tests right now, and
            # which directory that run writes into is not in the grant -- so
            # the whole session is left alone until the grant is released.
            # The cost is visible and worth saying: a leader that sweeps for
            # an hour holds the grant for an hour, and the daemon reaps none
            # of its generations until the run ends. The next pass after the
            # release takes them (claunch-9gpqk measured 329 waiting).
            if ended or name in elsewhere or name in held:
                continue
            stamped: List[Tuple[float, Path]] = []
            for path in by_owner.get(name, []):
                if sweep_generation(path.name, name) and is_sweep_tree(path):
                    when = _mtime(path)
                    if when is not None:
                        stamped.append((when, path))
            stamped.sort(key=lambda pair: pair[0], reverse=True)
            for when, path in stamped[1:]:
                if when >= cutoff:
                    continue
                row = self._reap_one(
                    name, path, still=self._generation_check(name, path, cutoff),
                    extra={"reason": "sweep-generation"},
                )
                if row is not None:
                    rows.append(row)
                    self._rest(self._pause)
        return rows

    def _reap_orphans(
        self,
        entries: List[Path],
        elsewhere: set,
        cutoff: float,
    ) -> List[dict]:
        """Directories whose name is no known session's, once they are old.

        ``sweepw`` (a sweep run with no ``CLAUNCH_SESSION``), ``dfv2-*`` and
        ``s1162tree*`` were left by sessions this registry never heard of and
        would otherwise stay forever. Age alone decides: a fresh one may be a
        sessionless sweep writing right now. A name some *other* instance's
        live session answers to is not an orphan, however old: that session's
        tree must not go because this registry never heard the name.
        """
        rows: List[dict] = []
        for path in entries:
            if any(matches(path.name, name) for name in elsewhere):
                continue
            when = _mtime(path)
            if when is None or when >= cutoff:
                continue
            row = self._reap_one(
                None, path, still=self._orphan_check(path, cutoff),
                extra={"orphan": True},
            )
            if row is not None:
                rows.append(row)
                self._rest(self._pause)
        return rows

    # ---- the reaper thread -------------------------------------------------- #

    def submit_live(self, done: Optional[Callable[[Optional[List[dict]]], None]] = None) -> None:
        """Queue one periodic pass; ``done(rows)`` is called on the reaper
        thread when it has run (``None`` if it failed)."""
        self._submit("live", [], done)

    def _submit(self, kind: str, names: List[str], done: Optional[Callable] = None) -> None:
        if kind == "exit" and not names:
            return
        if not self._background:
            self._run(kind, list(names), done)
            return
        self._queue.put((kind, list(names), done))
        self._ensure_worker()

    def _ensure_worker(self) -> None:
        if self._worker is not None:
            return
        with self._worker_lock:
            if self._worker is None:
                worker = threading.Thread(
                    target=self._drain, name="basetemp-reaper", daemon=True
                )
                worker.start()
                self._worker = worker

    def _drain(self) -> None:
        """The reaper thread: run queued requests one at a time, for good.

        Boot passes first, then at most one periodic pass for however many
        the clock queued, then every pending exit folded into one pass.
        """
        while True:
            batch = [self._queue.get()]
            while True:
                try:
                    batch.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            exits: List[str] = []
            boots: list = []
            lives: list = []
            for kind, names, done in batch:
                if kind == "boot":
                    boots.append((names, done))
                elif kind == "live":
                    lives.append(done)
                else:
                    exits.extend(n for n in names if n not in exits)
            for names, done in boots:
                self._run("boot", names, done)
            if lives:
                self._run("live", [], lambda rows: [d(rows) for d in lives if d])
            if exits:
                self._run("exit", exits, None)

    def _run(self, kind: str, names: List[str], done: Optional[Callable]) -> None:
        result = None
        try:
            if kind == "boot":
                result = self.reap_boot(names)
            elif kind == "live":
                result = self.reap_live()
            else:
                result = self.reap(names)
        except Exception:  # the thread must outlive one bad pass
            log.exception("basetemp %s pass failed for %s", kind, names)
        if done is not None:
            try:
                done(result)
            except Exception:  # noqa: BLE001 - a waiter's failure is its own
                log.exception("basetemp: %s pass callback failed", kind)

    def reap_boot(self, names: List[str]) -> List[dict]:
        """Finish interrupted erases, then delete ended sessions and old
        session-shaped orphans in one scan."""
        rows: List[dict] = []
        wanted = set(names)
        with self._lock:
            # One listing serves both: the tombstones to finish and the trees.
            try:
                listed = sorted(self.root.iterdir())
            except OSError:
                return rows
            rows += self._resume(
                [p for p in listed if p.name.startswith(TOMBSTONE)]
            )
            entries = [p for p in listed if not p.name.startswith(TOMBSTONE)]
            known = {name for name, _ended in self._sessions()} | wanted
            elsewhere = self._foreign()
            cutoff = self._now() - ORPHAN_AGE

            for name in wanted & elsewhere:
                log.info(
                    "basetemp: %r is live in another daemon instance; kept",
                    name,
                )

            for path in entries:
                try:
                    if not path.is_dir():
                        continue
                except OSError:
                    continue

                who = owner(path.name, known)
                if who in wanted:
                    if who in elsewhere:
                        continue
                    row = self._reap_one(
                        who, path, still=self._ended_check(who, path), defer=True
                    )
                elif who is None:
                    if owner(path.name, elsewhere) is not None:
                        continue
                    session = derived_owner(path.name)
                    if not session or not looks_like_session(session):
                        continue
                    newest = newest_mtime(path)
                    if newest is None or newest > cutoff:
                        continue
                    row = self._reap_one(
                        session, path, still=self._abandoned_check(path, cutoff)
                    )
                else:
                    continue
                if row is not None:
                    rows.append(row)
                    self._rest(self._pause)
        return rows

    # ---- what no live owner claims ---------------------------------------- #

    def candidates(
        self, *, older_than: float = ORPHAN_AGE, orphans_only: bool = False
    ) -> List[tuple]:
        """``(session, path)`` for the basetemps no live owner claims.

        A directory belongs to the longest registry name that matches it
        (:func:`owner`). The owners that keep one are this instance's running
        and held sessions -- a held session's trees stay on purpose (user
        decision, claunch-2hnyf) -- and every name another instance holds
        live. Everything else is a candidate: an ended session's tree, or,
        when ``orphans_only`` is false, a tree whose owner is in no registry
        at all and whose name has a session's shape (``s42c1011...``).

        ``older_than`` is in seconds and is measured by :func:`newest_mtime`,
        so a run writing into its tree right now keeps it out of the list.
        """
        sessions = list(self._sessions())
        foreign = self._foreign()
        cutoff = self._now() - older_than
        out: List[tuple] = []
        try:
            entries = _listing(self.root)
        except OSError:
            return out
        for path in entries:
            session = self._candidate(path, sessions, foreign, cutoff, orphans_only)
            if session is not None:
                out.append((session, path))
        return out

    @staticmethod
    def _candidate(
        path: Path, sessions: List[tuple], foreign: set, cutoff: float,
        orphans_only: bool,
    ) -> Optional[str]:
        try:
            if not path.is_dir():
                return None
        except OSError:
            return None
        name = path.name
        if owner(name, foreign) is not None:
            return None
        live = {n for n, ended in sessions if not ended}
        own = owner(name, {n for n, _ended in sessions})
        if own is not None:
            if own in live or orphans_only:
                return None
            session = own
        else:
            session = derived_owner(name)
            if not session or not looks_like_session(session):
                return None
        newest = newest_mtime(path)
        if newest is None or newest > cutoff:
            return None
        return session

    def prune(
        self, *, older_than: float = ORPHAN_AGE, apply: bool = False
    ) -> List[dict]:
        """Rows for the removable basetemps; deletes them only with ``apply``.

        The rows are the reaper's history lines. Each tree is judged again
        right before it is renamed to its tombstone; one that stopped being a
        candidate meanwhile is left and has no row. A run that dies in the
        middle of an erase leaves the tombstone, and the daemon's next boot
        finishes it and writes its row (:meth:`_resume`). A tree that could
        not be removed has ``outcome: locked`` naming what stayed behind.
        """
        return self._prune(older_than, apply=apply, orphans_only=False)

    def reap_orphans(self, *, older_than: float = ORPHAN_AGE) -> List[dict]:
        """At boot: remove old basetemps no registry lists at all.

        Ended sessions reach :meth:`reap` through their registry records;
        this takes the ones with no record left to read.
        """
        return self._prune(older_than, apply=True, orphans_only=True)

    def _prune(self, older_than: float, *, apply: bool, orphans_only: bool) -> List[dict]:
        rows: List[dict] = []
        with self._lock:
            for session, path in self.candidates(
                older_than=older_than, orphans_only=orphans_only
            ):
                if not apply:
                    row = self._describe_row(session, path)
                    row["outcome"] = "dry-run"
                    rows.append(row)
                    continue

                def still(path=path) -> bool:
                    return self._candidate(
                        path, list(self._sessions()), self._foreign(),
                        self._now() - older_than, orphans_only,
                    ) is not None

                row = self._reap_one(session, path, still=still)
                if row is not None:
                    rows.append(row)
                    self._rest(self._pause)
        return rows

    # ---- the work --------------------------------------------------------- #

    def reap(self, names: List[str]) -> List[dict]:
        """Delete each named session's basetemps; return the rows written."""
        with self._lock:
            return self._reap_names(names)

    def _reap_names(self, names: List[str]) -> List[dict]:
        rows: List[dict] = []
        elsewhere = self._foreign()
        kept = [name for name in names if name not in elsewhere]
        for name in names:
            if name in elsewhere:
                log.info("basetemp: %r is live in another daemon instance; kept", name)
        owned = self._owned_by(kept) if kept else {}
        for name in kept:
            for path in owned.get(name, []):
                row = self._reap_one(
                    name, path, still=self._ended_check(name, path), defer=True
                )
                if row is not None:
                    rows.append(row)
                    self._rest(self._pause)
        return rows

    # The checks below run right before a tree is renamed, with the registry,
    # the other instances and the window grants read again: a pass over
    # hundreds of trees takes minutes when it rests between them, and the
    # judgement made at its start is that old by the last one.

    def _ended_check(self, who: str, path: Path) -> Callable[[], bool]:
        def check() -> bool:
            sessions = list(self._sessions())
            if any(name == who and not ended for name, ended in sessions):
                return False
            known = {name for name, _ended in sessions} | {who}
            if owner(path.name, known) != who:
                return False
            return who not in self._foreign() and who not in self._grants()
        return check

    def _generation_check(self, who: str, path: Path, cutoff: float) -> Callable[[], bool]:
        def check() -> bool:
            sessions = list(self._sessions())
            if not any(name == who and not ended for name, ended in sessions):
                return False
            if owner(path.name, {name for name, _ in sessions}) != who:
                return False
            if who in self._foreign() or who in self._grants():
                return False
            when = _mtime(path)
            return when is not None and when < cutoff
        return check

    def _orphan_check(self, path: Path, cutoff: float) -> Callable[[], bool]:
        def check() -> bool:
            if owner(path.name, {name for name, _ in self._sessions()}) is not None:
                return False
            if any(matches(path.name, name) for name in self._foreign()):
                return False
            when = _mtime(path)
            return when is not None and when < cutoff
        return check

    def _abandoned_check(self, path: Path, cutoff: float) -> Callable[[], bool]:
        def check() -> bool:
            if owner(path.name, {name for name, _ in self._sessions()}) is not None:
                return False
            if owner(path.name, self._foreign()) is not None:
                return False
            newest = newest_mtime(path)
            return newest is not None and newest <= cutoff
        return check

    def _describe_row(self, session: Optional[str], path: Path) -> dict:
        row = {"session": session, "path": path.as_posix(), **describe(path)}
        row["reaped_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        return row

    def _erase(self, path: Path) -> _Erase:
        erase = _Erase(self._step, lambda: self._rest(self._step_pause))
        erase.contents(os.fspath(path))
        return erase

    def _reap_one(
        self,
        session: Optional[str],
        path: Path,
        *,
        still: Optional[Callable[[], bool]] = None,
        defer: bool = False,
        extra: Optional[dict] = None,
    ) -> Optional[dict]:
        """Erase one tree and write its row; ``None`` when it was left.

        The order is what makes a restart at any point harmless:

        1. ``still()`` and :func:`recently_written` are evaluated now. A tree
           that fails either is left as it is (an ended session's is retried
           by the next periodic pass, ``defer``).
        2. The tree is renamed to ``.reaping-<id>-<name>``. Before this step
           nothing has changed; after it no ownership rule and no gate tool
           sees the directory under a basetemp name any more.
        3. Its contents are erased in paced steps, counted as they go.
        4. The row (with ``reap_id``) is appended.
        5. The empty tombstone is removed.

        A crash in 3 leaves a tombstone without a row; a crash between 4 and
        5 leaves an empty tombstone whose row is written. :meth:`_resume`
        tells the two apart by ``reap_id`` and writes a row only for the
        first, so every erased tree has one row and none has two.

        If the rename is refused (Windows, a handle open inside the tree) the
        erase runs in place, as it always did; whatever stays is judged again
        by the next pass under its own name.
        """
        if still is not None and not still():
            return None
        if recently_written(path, self._now(), self._live_window):
            log.info("basetemp %s: written within %.0fs; left for a later pass",
                     path, self._live_window)
            if defer and session:
                self._deferred.add(session)
            return None
        try:
            fallback: Optional[float] = path.stat().st_mtime
        except FileNotFoundError:
            return None
        except OSError:
            fallback = None
        try:
            summary = json.loads((path / RUN_SUMMARY).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            summary = None
        reap_id = uuid.uuid4().hex[:12]
        grave = path.with_name(f"{TOMBSTONE}{reap_id}-{path.name}")
        try:
            os.rename(path, grave)
        except FileNotFoundError:
            return None
        except OSError:
            grave = path
        erase = self._erase(grave)
        row: dict = {"session": session, "path": path.as_posix(), "reap_id": reap_id}
        row.update(erase.row(fallback))
        if isinstance(summary, dict):
            row["run"] = summary
        row.update(extra or {})
        self._finish(row, grave, erase)
        return row

    def _finish(self, row: dict, grave: Path, erase: _Erase, *, write: bool = True) -> None:
        row["reaped_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if erase.failed:
            # A file another process still holds open: Windows refuses to
            # delete it even once it is writable. Left for the next pass or
            # boot, and said so.
            row["outcome"] = "locked"
            row["locked"] = [Path(p).as_posix() for p in erase.failed[:5]]
            log.warning("basetemp %s: %d entries could not be removed",
                        grave, len(erase.failed))
        else:
            row["outcome"] = "removed"
        if write:
            self._append([row])
        if not erase.failed and not _retrying(_rmdir, os.fspath(grave)):
            log.warning("basetemp %s: the emptied directory could not be removed", grave)

    def _resume(self, graves: List[Path]) -> List[dict]:
        """Finish the erases a previous process left as tombstones.

        A tombstone whose ``reap_id`` already has a ``removed`` row was
        emptied and recorded; only the directory itself is left, and it goes
        without a second row. Any other tombstone was cut off during the
        erase: it is finished and gets the row it never had, marked
        ``resumed`` -- its counts cover what was left, not the whole tree. A
        tombstone that is still locked gets a row only the first time.
        """
        if not graves:
            return []
        recorded = self._recorded_outcomes()
        names = {name for name, _ in self._sessions()}
        rows: List[dict] = []
        for grave in graves:
            reap_id, _, name = grave.name[len(TOMBSTONE):].partition("-")
            prior = recorded.get(reap_id)
            try:
                fallback: Optional[float] = grave.stat().st_mtime
            except OSError:
                continue
            erase = self._erase(grave)
            row: dict = {
                "session": owner(name, names) or derived_owner(name),
                "path": (self.root / (name or grave.name)).as_posix(),
                "reap_id": reap_id,
                "resumed": True,
            }
            row.update(erase.row(fallback))
            write = prior != "removed" and not (prior == "locked" and erase.failed)
            self._finish(row, grave, erase, write=write)
            if write:
                rows.append(row)
            self._rest(self._pause)
        return rows

    def _recorded_outcomes(self) -> dict:
        """``{reap_id: last outcome}`` from the history file."""
        out: dict = {}
        try:
            with open(self.history_path, encoding="utf-8") as fh:
                for line in fh:
                    if '"reap_id"' not in line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict) and row.get("reap_id"):
                        out[str(row["reap_id"])] = row.get("outcome")
        except OSError:
            pass
        return out

    def _append(self, rows: List[dict]) -> None:
        """Append ``rows``; drop lines past retention at most once a tick.

        Every row is appended as soon as its tree is erased, which the
        restart rule in :meth:`_reap_one` needs. Rewriting the whole file for
        each row (7.7 MB on this host on 2026-11-30) would cost more than the
        erase, so only the first write of a process and then one per
        :data:`TICK` rewrites it without the expired lines.
        """
        dest = self.history_path
        lines = [json.dumps(r, ensure_ascii=False) for r in rows]
        now = self._now()
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if now - self._trimmed_at >= TICK:
                self._trimmed_at = now
                self._rewrite(dest, lines, now - HISTORY_RETENTION)
                return
            with open(dest, "a", encoding="utf-8") as fh:
                fh.write("".join(line + "\n" for line in lines))
        except OSError:
            log.exception("basetemp history: could not write %s", dest)

    @staticmethod
    def _rewrite(dest: Path, lines: List[str], cutoff: float) -> None:
        try:
            kept = [
                line for line in dest.read_text(encoding="utf-8").splitlines()
                if _fresh(line, cutoff)
            ]
        except OSError:
            kept = []
        kept += lines
        tmp = dest.with_name(dest.name + ".tmp")
        tmp.write_text("\n".join(kept) + "\n", encoding="utf-8")
        atomic.replace(tmp, dest)


def _mtime(path: Path) -> Optional[float]:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _fresh(line: str, cutoff: float) -> bool:
    try:
        stamp = json.loads(line).get("reaped_at")
        return datetime.fromisoformat(stamp).timestamp() >= cutoff
    except (ValueError, TypeError, AttributeError):
        return False


def window_grants(window) -> Callable[[], set]:
    """The session names holding a measurement-window grant right now.

    A run that holds the window is running tests into its basetemp, so the
    periodic pass must leave that session's generations alone even when the
    directory is old. ``status`` is the documented read (``claunch window
    status``) and takes the state lock, so this is safe from the reap thread.
    ``requested_by`` is included because a delayed sweep drops
    ``CLAUNCH_SESSION`` and names the leader it works for.
    """
    def view() -> set:
        try:
            holders = window.status().get("holders") or []
        except Exception:  # noqa: BLE001 - no window is no exclusion
            return set()
        names: set = set()
        for holder in holders:
            if not isinstance(holder, dict):
                continue
            for key in ("session", "requested_by"):
                name = holder.get(key)
                if name:
                    names.add(str(name))
        return names

    return view


async def _in_daemon_thread(func: Callable[[], List[dict]]) -> List[dict]:
    """Run ``func`` on a daemon thread and await its result.

    The pass walks every directory under the basetemp root, which can take
    minutes where that root holds hundreds of thousands of files. On a
    pool thread (``pools.background``) the interpreter joins that thread at
    exit, so a daemon asked to shut down stays alive until the walk ends --
    ``test_real_daemon_process_runs_under_its_manifest`` timed out on it
    (claunch-weo4k.1). A daemon thread is dropped at exit instead; a pass cut
    short leaves directories the next pass takes.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future = loop.create_future()

    def deliver(setter, value) -> None:
        if not future.done():
            setter(value)

    def work() -> None:
        try:
            result = func()
        except BaseException as exc:  # noqa: BLE001 - handed to the awaiting task
            with contextlib.suppress(RuntimeError):  # loop already closed at exit
                loop.call_soon_threadsafe(deliver, future.set_exception, exc)
        else:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(deliver, future.set_result, result)

    threading.Thread(target=work, name="basetemp-reap", daemon=True).start()
    return await future


class BasetempClock:
    """Runs :meth:`BasetempReaper.reap_live` every :data:`TICK` seconds.

    Boot and the exit funnel only see a session end, so a leader that swept
    several times between handoffs kept every generation until the next one
    (claunch-ssroc). The clock does no file work itself: each tick it queues
    a pass for the reaper's one thread (:meth:`BasetempReaper.submit_live`)
    and waits for it, so the periodic pass, the boot pass and the exit
    funnel never run side by side. The first pass waits ``initial`` seconds
    (the reaper's boot delay by default) so it does not land on a booting
    daemon. A reaper running inline (tests) is run on a daemon thread.
    """

    def __init__(
        self, reaper: BasetempReaper, *, poll: float = TICK,
        initial: Optional[float] = None,
    ) -> None:
        self.reaper = reaper
        self.poll = poll
        self.initial = reaper.boot_delay if initial is None else initial
        self._task: Optional[asyncio.Task] = None
        #: The last pass's rows, for a reader that asks (tests, a console).
        self.last: Optional[List[dict]] = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(
                self._run(), name="basetemp-clock"
            )

    async def shutdown(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _pass(self) -> Optional[List[dict]]:
        if not self.reaper._background:
            return await _in_daemon_thread(self.reaper.reap_live)
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()

        def settle(rows) -> None:
            if not future.done():
                future.set_result(rows)

        def done(rows) -> None:
            with contextlib.suppress(RuntimeError):  # loop already closed
                loop.call_soon_threadsafe(settle, rows)

        self.reaper.submit_live(done)
        return await future

    async def _run(self) -> None:
        if self.initial > 0:
            await asyncio.sleep(self.initial)
        while True:
            try:
                self.last = await self._pass()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one bad pass must not stop the clock
                log.exception("basetemp: periodic reap failed")
            await asyncio.sleep(self.poll)


def registry_view(manager) -> Callable[[], List[tuple]]:
    """``(name, ended)`` for every session in ``manager``.

    A held session's program has ended but the session has not
    (``Session.held_at``), so it reads as running.
    """
    def view() -> List[tuple]:
        out = []
        for session in manager.list():
            ended = bool(getattr(session, "exited", False)) and not getattr(
                session, "held_at", None
            ) and not getattr(session, "ended_by_os", False)
            out.append((session.sdef.name, ended))
        return out

    return view
