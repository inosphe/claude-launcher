"""Bounded mechanical event history, independent of observer/model state.

Only completed control operations are recorded. Kill/pause describe the stop
request; exit describes process termination. Names reused after removal get a
new history through the session's creation timestamp. No credentials or full
session definitions belong in this store.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import queue
import sqlite3
import threading
import uuid
from datetime import datetime, timezone

from .. import atomic

log = logging.getLogger(__name__)
LIMIT = 200


def _next_mark(name):
    from . import search_records
    return search_records.next_mark(name)


def timestamp(value):
    """Compare ISO timestamps by instant, including differing UTC offsets."""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, AttributeError, OverflowError):
        return 0


class Events:
    """Event rows per session, cached in memory and mirrored to one file each.

    **Two threads reach this in the daemon, and the first write to a session is
    where they collide** (claunch-tn2wo). The loop records control events
    through :mod:`manager`, while ``spawn_events`` reports a refused session
    creation from the ``pools.background`` worker (``cflow2_exec.spawn_session``
    and ``_spawn_fork``). Both call :meth:`record` with the same session.

    The hazard is the cache miss, not the append. :meth:`rows` reads the file
    and installs a *new* list when the key is absent; two threads missing at
    once each read the file, each get their own list, and whichever writes
    second writes a list that does not contain the other's row -- so the
    earlier event is dropped from the file. Once both hold the same cached
    list, ``list.append`` is atomic under the GIL and needs no lock of its own.

    ``_lock`` therefore spans **the miss and the write together**. The miss is
    what the test below pins: with the lock replaced by a no-op the second
    writer's file drops the first writer's row, and with the lock back both
    survive. Holding it across the write as well is for a second, untested
    hazard -- ``json.dumps(rows)`` walks the list, so an append from another
    thread during the dump would serialize a list that is changing underneath
    it. That one is not reachable deterministically from here, so no test
    claims it: guarding *only* the lookup leaves the tests green, and saying
    otherwise would be reading more into them than they measure. It is a
    reentrant lock because :meth:`record` reads through :meth:`rows` -- the
    same thread takes it twice, and a plain ``Lock`` would deadlock there.

    **The file rewrite and the index mirror run on one writer thread**
    (claunch-0ephi.3): ``record`` appends to the cache under ``_lock`` and
    returns, so the event loop does no disk or SQLite call here. File rewrites
    coalesce (the writer dumps the newest cache once); index writes do not --
    one ``remember`` per record, in the order recorded. :meth:`flush` waits for
    the queue (tests, and anything that must read its own write back) and
    :meth:`close` drains it at shutdown.

    The lock **ends before the index mirror** (claunch-tsmqd).
    :func:`search_records.remember` opens SQLite and commits, and that is the
    dominant cost of a ``record`` call -- on this host the index write alone
    measured 21 ms against 43 ms for the whole call, and 230 ms against 227 ms
    when the write was slowed to 200 ms. :meth:`rows` is what the event loop
    calls for its observer snapshot, so holding the lock across that write
    parks the loop behind a worker thread's disk I/O. By the time the index
    write starts the row is already in the cache and in the file, so a reader
    sees it immediately.

    Losing an index write costs more than "the next event re-delivers it": the
    next :meth:`record` for that session sends only its *own* row, so a dropped
    row stays out of the index until something rewrites it. That is why the
    index guard logs (``could not index session event``) rather than passing
    silently, and why the guard is narrower than the row's: the row is the
    record of what happened, the index is a searchable copy of it.

    ``rows`` still returns the cached list itself. Callers read it; one that
    appended to it outside this class would bypass both the bound and the
    write, which is why :meth:`record` is the only supported writer.
    """

    def __init__(self, root):
        self.root = root / "session-events"
        self.cache = {}
        #: Each key's stamp, taken under ``_lock`` when its rows are read in or
        #: a row is recorded (:meth:`record` is the only writer), so the corpus
        #: pass can skip a session whose rows did not move (claunch-lrt95.8.2).
        self.marks = {}
        self._lock = threading.RLock()
        # One writer thread owns every disk and SQLite write this class makes
        # (claunch-0ephi.3): ``record`` may run on the event loop, so the file
        # rewrite and the index mirror move behind a FIFO queue. A single
        # consumer keeps the index writes in the order they were recorded.
        self._jobs = queue.Queue()
        self._writer = None
        self._start_lock = threading.Lock()
        self._dirty = set()

    def _key(self, session):
        return (session.sdef.name, getattr(session, "created_at", None))

    def _path(self, key):
        digest = hashlib.sha256(json.dumps(key).encode()).hexdigest()
        return self.root / (digest + ".json")

    def _read(self, key):
        try:
            rows = json.loads(self._path(key).read_text(encoding="utf-8"))
            if not isinstance(rows, list):
                raise ValueError("invalid event history")
            return [r for r in rows if isinstance(r, dict)][-LIMIT:]
        except (OSError, ValueError):
            return []

    def rows(self, session):
        key = self._key(session)
        with self._lock:
            if key not in self.cache:
                self.cache[key] = self._read(key)
                self.marks[key] = _next_mark(key[0])
            return self.cache[key]

    def mark(self, session):
        """The stamp of ``session``'s rows as they are now (see ``marks``)."""
        with self._lock:
            return self.marks.get(self._key(session))

    def record(self, session, action, text, **details):
        event = {"id": uuid.uuid4().hex, "origin": "daemon", "kind": action,
                 "text": text, "at": datetime.now(timezone.utc).isoformat(),
                 "needs_action": False, "source": "session:" + session.sdef.name,
                 "details": details}
        key = self._key(session)
        with self._lock:
            rows = self.rows(session)
            rows.append(event)
            del rows[:-LIMIT]
            self.marks[key] = _next_mark(key[0])
            # The cache is current from here, so a reader sees the row at once.
            # The file and the index are written by the writer thread.
            first = key not in self._dirty
            self._dirty.add(key)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        self._ensure_writer()
        if first:
            self._jobs.put(("file", key))
        self._jobs.put(("index", session.sdef.name, event, loop))
        return event

    # -- writer thread ------------------------------------------------------

    def _ensure_writer(self):
        with self._start_lock:
            if self._writer is None or not self._writer.is_alive():
                self._writer = threading.Thread(target=self._drain, name="session-events-writer",
                                                daemon=True)
                self._writer.start()

    def _drain(self):
        while True:
            job = self._jobs.get()
            try:
                if job[0] == "stop":
                    return
                if job[0] == "file":
                    self._write_file(job[1])
                elif job[0] == "index":
                    self._index(job[1], job[2], job[3])
                elif job[0] == "flush":
                    job[1].set()
            except Exception:
                # An exception must not end the thread: every later event of
                # every session would then stay out of its file and the index.
                log.exception("session events writer failed on %s", job[0])
            finally:
                self._jobs.task_done()

    def _write_file(self, key):
        # Coalesced: every record since the last write is in the cache, so one
        # rewrite carries them all. The dump runs under the lock, because an
        # append from another thread during ``json.dumps`` would serialize a
        # list that is changing underneath it; the disk write runs outside it.
        with self._lock:
            self._dirty.discard(key)
            text = json.dumps(self.cache[key], ensure_ascii=False)
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            path = self._path(key)
            with atomic.scratch(path) as tmp:
                tmp.write_text(text, encoding="utf-8")
                atomic.replace(tmp, path)
        except OSError:
            # A successful control operation must not appear to fail because
            # its history could not be persisted (which would invite retries).
            log.exception("could not persist session event for %s", key[0])

    def _index(self, name, event, loop):
        # One call per record, in the order recorded: ``remember`` sends only
        # the row it is given, so merging calls would drop rows from the index.
        try:
            from . import search_records
            search_records.remember(name, [event])
        except (OSError, sqlite3.Error):
            # The index is a mirror, so losing one write costs only an entry
            # until something rewrites it -- and it must not turn a completed
            # control operation into a failure. ``sqlite3.Error`` is not an
            # ``OSError`` (its MRO is OperationalError -> DatabaseError ->
            # Error -> Exception), so a locked or full index database would
            # escape an ``OSError``-only guard (claunch-mxar3).
            log.exception("could not index session event for %s", name)
            return
        if loop is not None:
            # The change hooks queue work on the event loop (``enqueue`` returns
            # at once with no running loop, so ``remember``'s own call from this
            # thread does nothing); a new event is always a change.
            try:
                loop.call_soon_threadsafe(_notify)
            except RuntimeError:
                pass

    def flush(self, timeout=None):
        """Wait until every write queued so far is on disk and in the index."""
        if self._writer is None or not self._writer.is_alive():
            return True
        done = threading.Event()
        self._jobs.put(("flush", done))
        return done.wait(timeout)

    def close(self, timeout=5.0):
        """Drain the queue and stop the writer (daemon shutdown)."""
        writer = self._writer
        if writer is None or not writer.is_alive():
            return True
        self._jobs.put(("stop",))
        writer.join(timeout)
        return not writer.is_alive()


def _notify():
    from . import search_records
    for hook in list(search_records.change_hooks):
        hook()
