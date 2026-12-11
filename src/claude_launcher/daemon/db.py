"""SQLite-backed session registry — the durable store behind restore-on-restart.

This replaces the single ``sessions.json`` file that :meth:`SessionManager.persist`
rewrote whole on every registry change. That file was the one daemon record
written without the atomic rename every other record already uses (see
:mod:`claude_launcher.daemon.atomic`): a plain ``write_text`` truncates the file
and then writes the new bytes, so a reader — or a second daemon that overlapped
the first because a restart raced the port — could see the file mid-write, and a
crash or an empty in-memory set in that window left it ``[]``. The whole fleet,
gone with one truncating write. That is exactly how the 2026-09-07 loss happened.

A SQLite database closes that window. Every write is a transaction, so a reader
sees the whole old state or the whole new one and never a torn file; WAL keeps
the committed rows durable across a crash; and a change touches one row instead
of rewriting the lot. Two daemons that briefly overlap serialize on the database
lock rather than clobbering a shared file.

The record shape is unchanged. Each session's :meth:`persist` entry — its
``def`` plus the lifecycle fields (``was_running``, ``paused_at``,
``exited_at`` …) — is stored as a JSON blob in one row keyed by the session
name, so :meth:`SessionDef.from_dict` and the restore path read exactly what
they read out of the JSON file before. Only the container changed.

The one behaviour that is *new* is the empty-snapshot guard in :meth:`save`: a
prune that would delete every row for an empty write is refused unless the caller
says an explicit clear asked for it. A session only leaves the manager's set on a
user action (``remove``/``clear``) or while a restore is still filling it; a
persist that finds the set unexpectedly empty is a bug, not an instruction to
erase the fleet, and this store will not act on it.
"""

from __future__ import annotations

import itertools
import json
import logging
import threading
import uuid
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from .. import sqlite_shared
from . import paths

log = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    name       TEXT PRIMARY KEY,
    data       TEXT NOT NULL,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

#: Marker in ``meta`` recording that the one-time ``sessions.json`` import has
#: run. Set the first time a store is opened, whether or not there was a file to
#: import, so a legacy file left on disk is never read a second time — not even
#: if the table is later emptied by a genuine clear.
_MIGRATED_KEY = "migrated_sessions_json"

#: Key in ``meta`` naming the store object that wrote the table last (see
#: :meth:`SessionStore.save`). A save finding someone else's token there
#: cannot trust what it remembers writing, and writes every row.
_WRITER_KEY = "last_writer"

#: A save that cannot trust what it remembers and so writes at least this
#: many rows logs a warning naming why (claunch-l2jh0.2): one such save of the
#: 13,210-row registry wrote 54,571 pages in one transaction.
FULL_REWRITE_WARN_ROWS = 100


class SessionStore:
    """The durable session registry, one row per session keyed by name."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level "" keeps sqlite3's implicit BEGIN before a write,
        # which the commit()/rollback() calls below are written against.
        self._db = sqlite_shared.SharedConnection(self._path, isolation_level="")
        self._init_db()
        #: What this object last committed for each name, read back from the
        #: JSON it wrote (so it shares nothing with the caller's objects).
        #: :meth:`save` writes only the rows whose entry differs: the manager
        #: persists the whole fleet on every change, and serialising and
        #: rewriting 574 unchanged rows per relaunch held the event loop for
        #: seconds after a restart (claunch-7l7b7). Anything JSON does not
        #: round-trip (a tuple, a non-string key) compares unequal and is
        #: written again, which is the safe direction. Valid only while
        #: :attr:`_token` is still the table's last writer.
        self._written: Dict[str, dict] = {}
        self._token_base = uuid.uuid4().hex
        self._token_seq = itertools.count(1)
        self._token: Optional[str] = None
        #: Writes are serialised: the manager persists from the loop and,
        #: for the model-reconcile clock, from a worker thread, and two saves
        #: interleaving their reads of :attr:`_written` with their commits
        #: could leave it naming a row the other one changed.
        self._lock = threading.Lock()

    # -- connection ---------------------------------------------------- #

    def _connect(self):
        # The store's one connection, held by this thread for the block. It is
        # opened once: opening and closing a WAL file on different threads at
        # once deadlocks inside SQLite 3.51.0 (claude_launcher/sqlite_shared.py).
        # A block that ends with its transaction still open is rolled back,
        # which is what closing a per-operation connection did. ``busy_timeout``
        # is what makes two overlapping daemons wait for each other's write
        # instead of raising.
        return self._db.use()

    def close_connection(self) -> None:
        self._db.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            conn.commit()

    # -- reads --------------------------------------------------------- #

    def load_all(self, *, remember: bool = False) -> List[dict]:
        """Every session record, oldest row first (insertion order).

        With ``remember`` -- the store that will go on to :meth:`save` these
        records, i.e. the daemon's restore -- the rows read here also become
        what :meth:`save` compares against when nothing has been saved yet:
        they are what is on disk under the writer token read with them, so
        they seed :attr:`_written` (claunch-1o4bz.1). A read-only caller
        (the routing auth fallback) leaves it off and does not pay the second
        parse the seed costs.
        Without that, the first save after a restart found nothing remembered
        and rewrote every row -- the whole 60MB registry, serialised and
        committed on the event loop by the first session created after the
        boot (a 22s stall). A save by anyone else in between changes the
        token, and the seed is then discarded exactly as a remembered write
        would be.
        """
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT name, data FROM sessions ORDER BY rowid"
                ).fetchall()
                token_row = conn.execute(
                    "SELECT value FROM meta WHERE key=?", (_WRITER_KEY,)
                ).fetchone()
            out: List[dict] = []
            seed: Dict[str, dict] = {}
            for name, data in rows:
                try:
                    entry = json.loads(data)
                except (ValueError, TypeError):
                    log.warning("skipping an unreadable session row")
                    continue
                if isinstance(entry, dict):
                    out.append(entry)
                    if not remember:
                        continue
                    # A second parse, not the caller's object: the caller may
                    # change what it was handed, and the seed must stay what
                    # the row says.
                    seed[name] = json.loads(data)
            if remember and self._token is None and token_row is not None:
                self._written = seed
                self._token = token_row[0]
        return out

    def count(self) -> int:
        with self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])

    # -- writes -------------------------------------------------------- #

    def save(
        self,
        entries: List[dict],
        *,
        prune: bool = True,
        allow_empty: bool = False,
    ) -> None:
        """Write the current fleet; see :meth:`_save`."""
        with self._lock:
            self._save(entries, prune=prune, allow_empty=allow_empty)

    def _save(
        self,
        entries: List[dict],
        *,
        prune: bool,
        allow_empty: bool,
    ) -> None:
        """Write the current fleet in one transaction.

        Upserts every entry, then — when ``prune`` — deletes the rows for
        sessions no longer present, so a forgotten session's row goes with it.

        The prune is refused, and a warning logged, when ``entries`` is empty
        while the table is not, unless ``allow_empty`` says an explicit clear
        asked for it. That is the guard against the empty-snapshot clobber:
        upserts still land, but nothing is erased on an empty write nobody asked
        for. ``prune`` itself is passed False while a restore is still filling
        the set (each per-session persist would otherwise delete the records not
        loaded yet) and left True in steady state.

        Only the rows whose entry differs from what this object last committed
        are serialised and written (claunch-7l7b7). That memory is trusted only while the
        ``meta`` writer token is still the one this object wrote; any other
        writer in between, or a failed save, and every row is written again.
        Nothing is committed when nothing changed.
        """
        rows = [(self._name_of(e), e) for e in entries]
        rows = [(n, e) for (n, e) in rows if n]
        names = {n for (n, _e) in rows}
        written = dict(self._written)
        with self._connect() as conn:
            try:
                existing = int(
                    conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
                )
                if prune and not names and existing and not allow_empty:
                    log.warning(
                        "refusing to clear %d session record(s) for an empty "
                        "snapshot nobody asked for; keeping them",
                        existing,
                    )
                    prune = False
                row = conn.execute(
                    "SELECT value FROM meta WHERE key=?", (_WRITER_KEY,)
                ).fetchone()
                full_why = None
                if self._token is None or (row[0] if row else None) != self._token:
                    # Another writer (an overlapping daemon, a second store on
                    # the same file) may have changed rows this object remembers:
                    # nothing remembered is evidence of what is on disk now.
                    if self._token is None:
                        full_why = "nothing saved or seeded yet, or the last save failed"
                    else:
                        full_why = "another writer's token is on the table"
                    written = {}
                changed = False
                for name, entry in rows:
                    if written.get(name) == entry:
                        continue
                    blob = json.dumps(entry, ensure_ascii=False)
                    conn.execute(
                        "INSERT INTO sessions(name, data, updated_at) "
                        "VALUES(?,?,datetime('now')) "
                        "ON CONFLICT(name) DO UPDATE SET "
                        "data=excluded.data, updated_at=excluded.updated_at",
                        (name, blob),
                    )
                    written[name] = json.loads(blob)
                    changed = True
                if prune:
                    have = [r[0] for r in conn.execute("SELECT name FROM sessions")]
                    for n in have:
                        if n not in names:
                            conn.execute("DELETE FROM sessions WHERE name=?", (n,))
                            written.pop(n, None)
                            changed = True
                if full_why is not None and len(rows) >= FULL_REWRITE_WARN_ROWS:
                    # Every row goes out in this one transaction, and the WAL
                    # file grows by about the whole table (claunch-l2jh0.2).
                    log.warning(
                        "session store: writing all %d row(s) again (%s)",
                        len(rows),
                        full_why,
                    )
                if changed:
                    token = f"{self._token_base}:{next(self._token_seq)}"
                    conn.execute(
                        "INSERT INTO meta(key, value) VALUES(?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (_WRITER_KEY, token),
                    )
                    conn.commit()
                    self._token = token
                else:
                    conn.rollback()
                self._written = written
            except BaseException:
                # What was committed is unknown: the next save writes every row.
                self._written = {}
                self._token = None
                raise

    def delete(self, names: Iterable[str]) -> None:
        """Remove the named rows (a no-op for names not present)."""
        with self._lock:
            self._delete(names)

    def _delete(self, names: Iterable[str]) -> None:
        try:
            with self._connect() as conn:
                for name in names:
                    conn.execute("DELETE FROM sessions WHERE name=?", (name,))
                # Not a save: mark the table as written by nobody, so every
                # store's next save (this one's too) writes all its rows.
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (_WRITER_KEY, uuid.uuid4().hex),
                )
                conn.commit()
        finally:
            self._written = {}
            self._token = None

    # -- migration ----------------------------------------------------- #

    def migrate_from_json(self, json_path: Path) -> int:
        """Import a legacy ``sessions.json`` once, into an empty store.

        Returns the number of records imported (0 when there is nothing to do).
        Guarded by a marker in ``meta`` so it runs at most once for the life of
        the database: a legacy file left on disk is never read again, not even
        after a genuine clear empties the table. The file is left in place as a
        backup; the marker, not its absence, is what stops the re-read.
        """
        if self._meta_get(_MIGRATED_KEY):
            return 0
        imported = 0
        if self.count() == 0 and Path(json_path).is_file():
            try:
                entries = json.loads(Path(json_path).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                entries = None
            if isinstance(entries, list) and entries:
                self.save(entries, prune=False)
                imported = len(entries)
        self._meta_set(_MIGRATED_KEY, "1")
        return imported

    # -- meta ---------------------------------------------------------- #

    def _meta_get(self, key: str) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM meta WHERE key=?", (key,)
            ).fetchone()
        return row[0] if row else None

    def _meta_set(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
            conn.commit()

    # -- helpers ------------------------------------------------------- #

    @staticmethod
    def _name_of(entry: dict) -> Optional[str]:
        if not isinstance(entry, dict):
            return None
        sdef = entry.get("def")
        if isinstance(sdef, dict):
            name = sdef.get("name")
            return str(name) if name else None
        return None


def open_default() -> SessionStore:
    """The store at this daemon instance's :func:`paths.sessions_db`."""
    return SessionStore(paths.sessions_db())
