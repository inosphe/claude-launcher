"""The per-row reads of an exited session's list row, done once (claunch-0gysk).

The session list (``h_sessions_list``) hangs five readings on every row it
does not skip: the context reading and recent tool calls (:mod:`ctxsize`),
the token spend (:mod:`tokenusage`), the checkout the session moved into
(:mod:`work_checkout`) and its recorded PRs (:mod:`session_prs`). Each module
caches its parse against its file's identity, but answering "is the cache
still good" is itself a path lookup, several stats, a glob of the subagent
folder and a run-store construction per row -- on a list where 524 of 574
rows were exited sessions whose transcript no longer grows, that was the
largest share of the list's worker time (py-spy, s430, 2026-10-14).

So an exited row is computed once after the exit, kept here, and handed back
on later polls for as long as the files it was read from are unchanged:

* the transcript (mtime, size) -- context, tool calls, spend, work checkout;
* its ``subagents`` folder (mtime) -- a new subagent file is spend;
* ``prs.json`` and the session's cflow2 state and checkpoint -- the PRs;
* whether the recorded ``work_cwd`` directory still exists.

A change to any of them, a new exit (``exited_at``) or a change to what the
record points at (harness, profile, conversation, directory) reads the row
again. Looking at the files is itself a handful of stats per row, which on
590 exited rows was 3,000 stats a poll (claunch-lcwv3); so a kept row is
handed back without looking for :data:`CHECK_TTL` seconds (spread by
:data:`CHECK_SPREAD`, so rows filled by one poll do not all fall due on the
same later one). A change to what the record points at is seen at once, as
it takes no stat; a PR the wizard records here calls :func:`expire`; the
run state and the transcript are seen within the TTL. A spend reading still
being caught up (``partial``) is not kept.
The tool-call count is time-dependent: the times are kept and counted
against the clock at every poll, as :func:`ctxsize.tool_calls_for_session`
does. The context reading is kept as read off the transcript, and the windows
the configuration declares (``compact_window``, ``model_context_window``) are
hung on it at every poll (:func:`ctxsize.context_of`), so a profile or
provider change reaches an exited row as fast as a live one. ``tps`` (:mod:`metering`) is not here: the list reads it off one shared
snapshot, with no per-row file read, and its ``idle`` answer moves with the
clock.

The row itself is kept on disk too, in the session's directory
(``exited-row.json`` beside ``meta.json``), so the first list after a daemon
restart answers an exited row from a stat check and a small JSON read instead
of reading its transcript again: on this machine the first build after a
restart read 2,740 ended sessions' transcripts (claunch-67mtx). The file
holds the readings, the stamps the memory copy is checked against, and the
``skipped`` set it was built with, so a caller that wants a reading the cached
row dropped reads the row again. Its format version is stored with it
(:data:`ROW_VERSION`): a release that changes what is kept bumps the version
and every cache the older code wrote is discarded on its first read. A record
that does not match (another exit, another profile or directory, any stamp
changed, an older version) is read again and rewritten. Removing or archiving
a session removes its directory, so the file goes with the record it
describes -- nothing here has to clean it up.

The card's commit chips (``rail_commits``) are kept the same way, in the
session's own directory (``rail-commits.json`` beside ``meta.json``), so
they outlive a daemon restart and the session's worktree (claunch-ork3b).
They are read once per exit and then only brought up to date
(:func:`session_commits.kept_rail`): a record whose commits are all merged
costs no git. A first reading walks the repository, so a poll makes at most
:data:`FILL_LIMIT` of them per :data:`FILL_WINDOW` seconds -- the hundreds of
exited sessions a daemon has before its first poll fill in over a few polls.
"""

from __future__ import annotations

import copy
import json
import os
import random
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, List, Optional, Tuple

from .. import atomic, session_commits
from . import (
    ctxsize, kept_table, paths, rail_superseded, session_prs, tokenusage,
    work_checkout,
)
from .harness import CLAUDE_HARNESS

#: The row keys this module keeps as they were read. ``context`` is kept as
#: its transcript reading and annotated at every poll; ``tool_calls`` is
#: counted at every poll.
FIELDS = (tokenusage.INFO_KEY, work_checkout.FIELD, "prs")

#: The tables' starting bound. Past it a table sheds the rows no build asked
#: for since it last filled (records removed from the daemon leave theirs
#: behind) and grows to twice what remained (:class:`kept_table.KeptTable`):
#: emptying it instead made every build re-read each ended row's file once
#: the ended rows outnumbered it (claunch-zb4uy).
MAX_ROWS = 4096

#: Seconds a kept row is handed back before its files are looked at again,
#: as the list's branch lookup (``api._BRANCH_TTL``) and the other miss TTLs.
CHECK_TTL = 30.0

#: Each row's wait is ``CHECK_TTL`` stretched by up to this fraction, drawn
#: per check.
CHECK_SPREAD = 0.5

#: First readings of an exited session's commits allowed per
#: :data:`FILL_WINDOW` seconds; past it a row shows no chips until a later
#: poll.
FILL_LIMIT = 16
FILL_WINDOW = 5.0

#: The name of the file a session's kept chips live in, in its directory.
RAIL_FILE = "rail-commits.json"

#: The name of the file an exited session's kept readings live in, in its
#: directory (beside ``meta.json`` and ``rail-commits.json``).
ROW_FILE = "exited-row.json"

#: The format version stored in :data:`ROW_FILE`. Bump it when what is kept
#: or how it is read changes: every cache an older release wrote then fails
#: the version check on its first read and is discarded, so a deploy does not
#: have to find and delete them.
ROW_VERSION = 1

_now = time.monotonic


@dataclass
class _Row:
    ident: Tuple
    transcript: Optional[Path]
    watch: List[Path]
    work_cwd: Optional[str]
    stamps: Tuple
    tool_times: Optional[List[float]]
    reading: Optional[dict]
    fields: dict
    #: The readings this row was built without because its first reader said
    #: it would discard them (``attach``'s ``skip``). A later caller that
    #: wants one of them reads the row again instead of taking this one.
    skipped: frozenset = frozenset()
    due: float = 0.0


_rows = kept_table.KeptTable(MAX_ROWS)
_lock = threading.Lock()
#: name -> kept commit record (or None), read off disk once.
_rails = kept_table.KeptTable(MAX_ROWS)
_fills: List[float] = []


def forget() -> None:
    """Drop every kept row. For tests: a :data:`MAX_ROWS` the test set is the
    tables' bound from here on."""
    with _lock:
        _rows.floor = _rails.floor = MAX_ROWS
        _rows.clear()
        _rails.clear()
        _fills.clear()


def _due() -> float:
    return _now() + CHECK_TTL * (1.0 + CHECK_SPREAD * random.random())


def kept_work_cwd(session: Any) -> Tuple[bool, Optional[str]]:
    """``(True, work_cwd)`` when this module keeps a current row for
    ``session``, else ``(False, None)``.

    The value is the one the list's row carries for an exited session; the
    session list's ``?cwd=`` filter reads it instead of reading the session
    again (claunch-pxir7.2). A row kept for an earlier exit or another
    directory is not current and answers ``(False, None)``.
    """
    name = str(getattr(getattr(session, "sdef", None), "name", "") or "")
    with _lock:
        row = _rows.get(name)
    if row is None or row.ident != _ident(session):
        return False, None
    return True, row.work_cwd


def expire(name: str) -> None:
    """Look at ``name``'s files on its next poll, whatever its wait.

    For a writer in this process that changed one of them (the PR wizard's
    ``prs.json``) and should not wait :data:`CHECK_TTL` to be seen.
    """
    with _lock:
        row = _rows.get(name)
        if row is not None:
            row.due = 0.0


def _ident(session: Any) -> Tuple:
    sdef = getattr(session, "sdef", None)
    return (
        getattr(session, "exited_at", None),
        str(getattr(sdef, "harness", None) or CLAUDE_HARNESS),
        str(getattr(sdef, "profile", "") or ""),
        str(getattr(sdef, "conversation_id", "") or ""),
        str(getattr(sdef, "cwd", "") or ""),
    )


def _stat(path: Path) -> Optional[Tuple[int, int]]:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _stamps(transcript: Optional[Path], watch: List[Path],
            work_cwd: Optional[str]) -> Tuple:
    return (
        _stat(transcript) if transcript is not None else None,
        tuple(_stat(p) for p in watch),
        os.path.isdir(work_cwd) if work_cwd else None,
    )


def _fresh(row: _Row, sdef: Any) -> bool:
    if row.transcript is None:
        # No transcript when the row was read: one appearing since is a
        # change. The lookup's miss is cached (``ctxsize.MISS_TTL``), so
        # asking again costs what the uncached row asked.
        if ctxsize.transcript_of(sdef) is not None:
            return False
    return _stamps(row.transcript, row.watch, row.work_cwd) == row.stamps


def _take_fill() -> bool:
    now = _now()
    with _lock:
        _fills[:] = [t for t in _fills if now - t < FILL_WINDOW]
        if len(_fills) >= FILL_LIMIT:
            return False
        _fills.append(now)
        return True


def _rail_path(name: str) -> Path:
    return paths.session_dir(name) / RAIL_FILE


def _load_rail(name: str) -> Optional[dict]:
    try:
        record = json.loads(_rail_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _save_rail(name: str, record: dict) -> None:
    path = _rail_path(name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with atomic.scratch(path) as tmp:
            tmp.write_text(json.dumps(record), encoding="utf-8")
            atomic.replace(tmp, path)
    except OSError:
        pass


def _row_path(name: str) -> Path:
    return paths.session_dir(name) / ROW_FILE


def _thaw(value: Any) -> Any:
    """JSON turns the stamp tuples into lists; compare them as tuples."""
    if isinstance(value, list):
        return tuple(_thaw(item) for item in value)
    return value


def _load_row(name: str) -> Optional[dict]:
    """The row kept for ``name``, or None when there is none this release
    can read (no file, unreadable, another :data:`ROW_VERSION`)."""
    try:
        record = json.loads(_row_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("v") != ROW_VERSION:
        return None
    return record


def _save_row(name: str, record: dict) -> None:
    path = _row_path(name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with atomic.scratch(path) as tmp:
            tmp.write_text(json.dumps(record), encoding="utf-8")
            atomic.replace(tmp, path)
    except OSError:
        pass


def _kept_from_disk(session: Any, name: str, ident: Tuple, skip: frozenset,
                    transcript: Optional[Path], watch: List[Path],
                    before: Tuple) -> Optional[_Row]:
    """The row kept on disk for ``name``, when it still answers this caller.

    Answers None when there is no readable cache, when it was kept for another
    record (``ident``), when it was built without a reading this caller wants
    (``skip``), or when any stamp changed -- the same tuple :func:`_fresh`
    compares, plus the ``work_cwd`` existence recorded with the row. The
    caller then reads the row and rewrites the file.
    """
    if not name:
        return None
    record = _load_row(name)
    if record is None:
        return None
    kept_skip = frozenset(record.get("skipped") or ())
    if kept_skip - skip or _thaw(record.get("ident")) != ident:
        return None
    work_cwd = record.get("work_cwd")
    stamps = before[:2] + (os.path.isdir(work_cwd) if work_cwd else None,)
    if stamps != _thaw(record.get("stamps")):
        return None
    return _Row(
        ident=ident, transcript=transcript, watch=watch, work_cwd=work_cwd,
        stamps=stamps, tool_times=record.get("tool_times"),
        reading=record.get("reading"), fields=record.get("fields") or {},
        skipped=kept_skip, due=_due())


def prime_rails(sessions: Iterable[Any], prof: Any = None) -> int:
    """Settle the page's kept rail records once per repository (claunch-9d4ll).

    Returns the number of kept records handed to the batch settle -- the
    ``prime.rows`` the list profile reports beside ``prime``'s seconds, so the
    batch's share of a build is read apart from ``collect.rows`` (the row
    assembly that follows).

    The list shows hundreds of ended rows that stand in a handful of
    repositories. Settling each row's chips on its own ran a pair of
    ``rev-list`` calls over every ref for every row -- the largest share of a
    list build, measured at 22.3 s. This reads the records the rows are about
    to show and settles them per repository in one pass, before any row is
    assembled, so the per-row :func:`_attach_rail` that follows finds the
    stamp current and runs no git.

    Only a record that is current for this session and exit is primed: one
    that was never read, or whose session ran again, is left to the per-row
    path, which reads the repository once and fills the record. A record
    whose repository the batched read could not answer is likewise left to
    that path (:func:`session_commits.settle_batch` never advances a stamp it
    did not mark against).

    ``prof`` (the list's :mod:`list_profile` profiler) gets the prime's own
    parts: ``prime.lock`` (waiting for the module lock), ``prime.load`` with
    ``prime.loaded`` (records read off the disk), ``prime.settle`` (the batch
    settle) with ``prime.git``/``prime.git.calls`` (the git inside it) and
    ``prime.save`` (records written back). A prime of 3.3-3.9 s recurred on
    the live daemon while every part measured offline in milliseconds
    (claunch-lrt95.27); these name the part the next one spends its time in.
    """
    clock = time.perf_counter
    waited = loading = 0.0
    loaded = 0
    pending: List[Tuple[str, dict]] = []
    for s in sessions:
        if not getattr(s, "exited", False):
            continue
        if getattr(s, "archived_at", None):
            continue
        name = str(getattr(getattr(s, "sdef", None), "name", "") or "")
        if not name:
            continue
        started = clock()
        with _lock:
            waited += clock() - started
            known = name in _rails
            record = _rails.get(name)
        if not known:
            # Read off the disk outside the lock: the first build after a
            # restart loads every record, and holding the module lock across
            # those reads serialised the polls queued behind the build
            # (claunch-9d4ll). ``_attach_rail`` reads the same way below.
            started = clock()
            record = _load_rail(name)
            loading += clock() - started
            loaded += 1
            started = clock()
            with _lock:
                waited += clock() - started
                # Kept, so the same build's ``_attach_rail`` does not read the
                # file a second time (claunch-zb4uy) -- unless another thread
                # stored a newer record while this one was reading.
                if name not in _rails:
                    _rails.keep(name, record)
        if not session_commits.kept_current(
                record, name, getattr(s, "created_at", None),
                getattr(s, "exited_at", None)):
            continue
        pending.append((name, record))
    if prof is not None:
        prof.add("prime.lock", waited)
        prof.add("prime.load", loading)
        prof.count("prime.loaded", loaded)
    if not pending:
        return 0
    calls, git_seconds = session_commits.poll_git()
    started = clock()
    changed = session_commits.settle_batch(pending)
    settled = clock() - started
    started = clock()
    for name, record in changed.items():
        _save_rail(name, record)
        with _lock:
            _rails.keep(name, record)
    if prof is not None:
        after_calls, after_seconds = session_commits.poll_git()
        prof.add("prime.settle", settled)
        prof.add("prime.git", after_seconds - git_seconds)
        prof.count("prime.git.calls", after_calls - calls)
        prof.add("prime.save", clock() - started)
    return len(pending)


def _attach_rail(session: Any, info: dict, cwd: str) -> None:
    """Hang the kept commit chips on ``info``: the commits come off the
    worktree the session moved into, else ``cwd``, as the live path reads
    them; the PR frames off the row's ``prs``."""
    name = str(info.get("name") or "")
    if not name:
        return
    with _lock:
        known = name in _rails
        record = _rails.get(name)
    if not known:
        record = _load_rail(name)
    created_at = getattr(session, "created_at", None)
    exited_at = getattr(session, "exited_at", None)
    current = session_commits.kept_current(record, name, created_at, exited_at)
    record, changed = session_commits.kept_rail(
        record, name, created_at=created_at, exited_at=exited_at,
        cwds=[info.get(work_checkout.FIELD), cwd], prs=info.get("prs"),
        # Spent only once a repository is found (session_commits.kept_rail).
        read=True if current else _take_fill,
    )
    if changed:
        _save_rail(name, record)
    with _lock:
        _rails.keep(name, record)
    chips = session_commits.kept_view(record)
    if chips and record:
        # The strike a live card had stays after the exit: the same
        # verdicts, its pool the kept rows (rail_superseded, claunch-rqtpe).
        rail_superseded.mark(name, lambda verdicts: session_commits.supersede(
            record.get("common"), chips["commits"], record.get("rows") or [],
            verdicts))
    if chips:
        info["rail_commits"] = chips


def _answer(session: Any, row: _Row, cwd: str) -> dict:
    info = session.info()
    calls = ctxsize.count_tool_calls(row.tool_times)
    if calls is not None:
        info["tool_calls"] = calls
    # The windows on ``context`` come from the configuration, not the
    # transcript: hung on again here, as the live path does on every poll.
    context = ctxsize.context_of(
        getattr(session, "sdef", None), copy.deepcopy(row.reading))
    if context:
        info["context"] = context
    # Copied: the kept row outlives this response and its readers.
    info.update(copy.deepcopy(row.fields))
    _attach_rail(session, info, cwd)
    return info


def attach(session: Any, spend: tokenusage.Budget, cwd: str,
           *, skip: Any = frozenset()) -> dict:
    """``session.info()`` with the per-row readings of an exited session.

    The same keys the live path attaches (``context``, ``tool_calls``,
    ``token_usage``, ``work_cwd``, ``prs``), read once and kept while their
    files are unchanged, and the card's ``rail_commits`` kept on disk. ``spend`` is the request's read budget, ``cwd`` the
    directory whose cflow2 run holds the session's PRs.

    ``skip`` names readings the caller will throw away (the session list's
    :data:`api.EXITED_ROW_AGGREGATES`). Each costs a transcript read on a
    cold cache, and the list dropped ``token_usage`` and ``context`` from
    every ended row *after* paying for them: on this machine that was 2,740
    rows' full transcripts read on the first build after a restart
    (claunch-md4we). A skipped reading is absent from the row and from the
    kept copy, and a later caller that wants it reads the row again.
    """
    skip = frozenset(skip or ())
    sdef = getattr(session, "sdef", None)
    name = str(getattr(sdef, "name", "") or "")
    ident = _ident(session)
    with _lock:
        row = _rows.get(name)
    if row is not None and row.ident == ident and not (row.skipped - skip):
        due = row.due
        if _now() < due:
            return _answer(session, row, cwd)
        if _fresh(row, sdef):
            with _lock:
                # Unless :func:`expire` ran while the files were looked at.
                if row.due == due:
                    row.due = _due()
            return _answer(session, row, cwd)
    # Stamped before reading: a write that lands during the read is a change
    # the next poll sees.
    transcript = ctxsize.transcript_of(sdef)
    watch: List[Path] = []
    if transcript is not None and ident[1] == CLAUDE_HARNESS:
        watch.append(transcript.parent / transcript.stem / "subagents")
    watch.extend(session_prs.sources(cwd, name))
    before = _stamps(transcript, watch, None)
    # The row this daemon read before a restart, if its stamps still hold:
    # the first list after a restart then costs a stat check and a small
    # read per row instead of its transcript (claunch-67mtx).
    cached = _kept_from_disk(session, name, ident, skip, transcript, watch,
                             before)
    if cached is not None:
        with _lock:
            _rows.keep(name, cached)
        return _answer(session, cached, cwd)
    want_reading = "context" not in skip
    if want_reading:
        info = ctxsize.attach(session)
        tool_times = ctxsize.tool_times_for_session(sdef)
        reading = ctxsize.for_session(sdef)
    else:
        # ``tool_calls`` is the one reading the list keeps: count it the way
        # ``ctxsize.attach`` does, without the transcript read behind the
        # context figure the list drops.
        info = session.info()
        tool_times = ctxsize.tool_times_for_session(sdef)
        calls = ctxsize.count_tool_calls(tool_times)
        if calls is not None:
            info["tool_calls"] = calls
        reading = None
    if tokenusage.INFO_KEY not in skip:
        tokenusage.attach(info, sdef, spend)
    work_checkout.attach(info, sdef)
    info["prs"] = session_prs.for_session(cwd, name)
    _attach_rail(session, info, cwd)
    if (info.get(tokenusage.INFO_KEY) or {}).get("partial"):
        return info
    work_cwd = info.get(work_checkout.FIELD)
    stamps = before[:2] + (os.path.isdir(work_cwd) if work_cwd else None,)
    kept = _Row(
        ident=ident, transcript=transcript, watch=watch, work_cwd=work_cwd,
        stamps=stamps, tool_times=list(tool_times) if tool_times is not None else None,
        reading=copy.deepcopy(reading),
        fields=copy.deepcopy({k: info[k] for k in FIELDS if k in info}),
        skipped=skip,
        due=_due(),
    )
    with _lock:
        _rows.keep(name, kept)
    if name:
        _save_row(name, {
            "v": ROW_VERSION,
            "ident": ident,
            "stamps": stamps,
            "work_cwd": work_cwd,
            "tool_times": kept.tool_times,
            "reading": kept.reading,
            "fields": kept.fields,
            "skipped": sorted(skip),
        })
    return info
