"""The read model: one SQLite file of normalized events (the Query side).

Collectors (``collect.py``) are the only writers of ``events`` and the
reference tables; the command side (``commands.py``) is the only writer of
``commands``. The projection (``projection.py``) only reads.

An event is one thing that happened in one session at one time:

``kind``
    ``decision`` -- something only a person settles (a gate, a QA question, a
    thread ask, an approval request). These and only these go on the main
    timeline (claunch-al7b9 D1).
    ``report`` -- what an agent told the user (an assistant text block in its
    transcript, a thread message). Lane only.
    ``life`` -- a session started or ended. Lane only.
    ``landing`` -- a leader's landing-queue record changed status (requested,
    waiting, deferred, landed, rejected). Lane only; nobody answers it.
    ``span`` -- an interval: one session waiting for, or holding, the
    machine's test window. ``t``..``t_close``; ``t_close`` NULL while the
    interval is still open. Lane only.

``state`` (decisions)
    ``open`` -- waiting on a person.
    ``user`` -- closed, and there is evidence a person closed it (the answer
    record names the user, or the timeline sent the command).
    ``other`` -- closed with no such evidence (an agent, a timeout, a run that
    ended, a session archived). The record says which when it can (``closer``).
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  key      TEXT PRIMARY KEY,
  kind     TEXT NOT NULL,
  source   TEXT NOT NULL,
  session  TEXT NOT NULL DEFAULT '',
  t        TEXT NOT NULL,
  t_close  TEXT,
  state    TEXT,
  closer   TEXT,
  title    TEXT NOT NULL DEFAULT '',
  body     TEXT NOT NULL DEFAULT '',
  payload  TEXT NOT NULL DEFAULT '{}',
  updated  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS events_t ON events(t);
CREATE INDEX IF NOT EXISTS events_session ON events(session);
CREATE TABLE IF NOT EXISTS sessions (
  name TEXT PRIMARY KEY, doc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS issues (
  id TEXT PRIMARY KEY, doc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS refs (
  name TEXT PRIMARY KEY, doc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ignored (
  key TEXT PRIMARY KEY,
  at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE IF NOT EXISTS commands (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  command TEXT NOT NULL,
  target TEXT NOT NULL,
  event_key TEXT,
  body TEXT NOT NULL,
  ok INTEGER NOT NULL,
  response TEXT NOT NULL
);
"""


def _format_ms(ms: int) -> str:
    """Epoch milliseconds in the ``updated`` column's format
    (``strftime('%Y-%m-%dT%H:%M:%fZ')``)."""
    dt = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + ".%03dZ" % (ms % 1000)


def _parse_ms(s: str) -> int:
    """The inverse of :func:`_format_ms`; 0 for a value it cannot read."""
    try:
        dt = datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return 0
    return int(dt.timestamp() * 1000 + 0.5)


class Ledger:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.lock = threading.Lock()
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        # The read side gets its own connection (claunch-0ephi.11): WAL lets a
        # reader read the last committed state while the writer commits, so a
        # request handler's read (``h_event`` and the projection) no longer
        # waits behind a collector's write batch on ``self.lock``.
        self.rlock = threading.Lock()
        self.rdb = sqlite3.connect(str(path), check_same_thread=False)
        self.rdb.row_factory = sqlite3.Row
        self.rdb.execute("PRAGMA journal_mode=WAL")
        # Writes run on one dedicated thread, off the event loop, in the order
        # they were submitted. Batches therefore commit in submission order
        # while the loop keeps serving the page.
        self.writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ledger-write")
        self.version = 0  # bumped on every write; the page polls it
        # ``updated`` stamps come from :meth:`_stamp`, never from SQLite's
        # ``'now'`` (claunch-v79fo): the column has millisecond resolution, so
        # a pass's ``since`` and the previous pass's writes could carry the
        # same value, and ``close_missing`` (``updated < since``) then left a
        # request the source no longer listed open. The stamp is strictly
        # increasing per ledger, starting past what the file already holds.
        self.clock = lambda: time.time_ns() // 1_000_000  # epoch ms; tests pin it
        row = self.db.execute("SELECT MAX(updated) AS m FROM events").fetchone()
        self._last_ms = _parse_ms(row["m"]) if row and row["m"] else 0

    def _stamp(self) -> str:
        """The next ``updated`` value: the clock, or one millisecond past the
        previous stamp when the clock has not moved on. Callers hold
        ``self.lock``, so stamps are issued in write order."""
        self._last_ms = max(int(self.clock()), self._last_ms + 1)
        return _format_ms(self._last_ms)

    def close(self) -> None:
        """Wait for the writer thread's queue, then close both connections.

        ``wait=True``: a write handed to the thread before shutdown must
        finish before ``db`` closes under it, or the last batch of a stopping
        collector raises on a closed connection (claunch-0ephi.11 review)."""
        self.writer.shutdown(wait=True)
        for db in (self.rdb, self.db):
            try:
                db.close()
            except Exception:  # noqa: BLE001 - closing twice is not an error
                pass

    # -- writes (collectors) -------------------------------------------------
    def upsert_events(self, rows: Iterable[Dict[str, Any]]) -> int:
        n = 0
        with self.lock, self.db:
            stamp = None  # one stamp per batch: it commits as one transaction
            for r in rows:
                payload = json.dumps(r.get("payload") or {}, ensure_ascii=False)
                cur = self.db.execute(
                    "SELECT kind,t,t_close,state,closer,title,body,payload FROM events WHERE key=?",
                    (r["key"],)).fetchone()
                new = (r["kind"], r["t"], r.get("t_close"), r.get("state"), r.get("closer"),
                       r.get("title") or "", r.get("body") or "", payload)
                if cur is not None and tuple(cur) == new:
                    continue
                # A decision once closed by the user stays 'user' even when a
                # later read of its source no longer carries that evidence.
                # (also against 'open': a timeline-only close such as thread.ack has no
                # trace at the source, and a just-sent answer lags the source)
                if cur is not None and cur["state"] == "user" and r.get("state") in ("other", "open"):
                    new = new[:2] + (cur["t_close"] or new[2], "user", cur["closer"]) + new[5:]
                    if tuple(cur) == new:
                        continue
                self.db.execute(
                    "INSERT INTO events(key,kind,source,session,t,t_close,state,closer,title,body,payload,updated)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET"
                    " kind=excluded.kind, t=excluded.t, t_close=excluded.t_close,"
                    " state=excluded.state, closer=excluded.closer, title=excluded.title,"
                    " body=excluded.body, payload=excluded.payload,"
                    " updated=excluded.updated",
                    # ``new``, not ``r``: it carries the kept 'user' close above
                    (r["key"], r["kind"], r["source"], r.get("session") or "", r["t"],
                     new[2], new[3], new[4],
                     r.get("title") or "", r.get("body") or "", payload, stamp or (stamp := self._stamp())))
                n += 1
            if n:
                self.version += 1
        return n

    def now(self) -> str:
        """A stamp in the ``updated`` column's format, strictly after every
        write already made and strictly before every later one.

        A collector takes this before it reads a source, then hands it to
        :meth:`close_missing` as ``since``: only rows untouched since then
        belong to the view it read (claunch-rcl3h). The strict order on both
        sides is what keeps a row written in the same millisecond as ``since``
        on the right side of it (claunch-v79fo)."""
        with self.lock:
            return self._stamp()

    def close_missing(self, source: str, seen_keys: set, t_close: str, closer: str,
                      since: Optional[str] = None) -> int:
        """Open decisions of ``source`` no longer listed by it are closed as 'other'.

        ``since`` is the moment the caller read the source. A row updated at
        or after it was not in the read (a request reopened or created while
        the pass was in flight) and is left open — closing it would answer a
        request the pass never saw, and the caller's own reopen would lose
        the race (claunch-rcl3h)."""
        n = 0
        with self.lock, self.db:
            sql = ("SELECT key FROM events WHERE source=? AND kind='decision' AND state='open'"
                   + (" AND updated < ?" if since else ""))
            args = (source, since) if since else (source,)
            rows = self.db.execute(sql, args).fetchall()
            stamp = None
            for row in rows:
                if row["key"] not in seen_keys:
                    self.db.execute(
                        "UPDATE events SET state='other', t_close=?, closer=?,"
                        " updated=? WHERE key=?",
                        (t_close, closer, stamp or (stamp := self._stamp()), row["key"]))
                    n += 1
            if n:
                self.version += 1
        return n

    # -- the same writes, on the ledger's own thread -------------------------
    # The collector awaits these instead of calling the sync form: the batch
    # then commits on ``writer`` while the event loop keeps serving the page
    # (claunch-0ephi.11).
    async def a_upsert_events(self, rows: Iterable[Dict[str, Any]]) -> int:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.writer, self.upsert_events, list(rows))

    async def a_now(self) -> str:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.writer, self.now)

    async def a_close_missing(self, source: str, seen_keys: set, t_close: str,
                              closer: str, since: Optional[str] = None) -> int:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self.writer, self.close_missing, source, set(seen_keys), t_close, closer, since)

    async def a_log_command(self, command: str, target: str, event_key: Optional[str],
                            body: dict, ok: bool, response: Any) -> int:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self.writer, self.log_command, command, target, event_key, body, ok, response)

    def _put_ref(self, table: str, key: str, doc: Any) -> bool:
        col = "id" if table == "issues" else "name"
        text = json.dumps(doc, ensure_ascii=False, sort_keys=True)
        cur = self.db.execute(f"SELECT doc FROM {table} WHERE {col}=?", (key,)).fetchone()
        if cur is not None and cur["doc"] == text:
            return False
        self.db.execute(f"INSERT INTO {table}({col},doc) VALUES(?,?) ON CONFLICT({col})"
                        f" DO UPDATE SET doc=excluded.doc", (key, text))
        self.version += 1
        return True

    def put_ref(self, table: str, key: str, doc: Any) -> None:
        assert table in ("sessions", "issues", "refs")
        with self.lock, self.db:
            self._put_ref(table, key, doc)

    def put_refs(self, table: str, items: Iterable[Tuple[str, Any]]) -> int:
        """Many ref rows in one lock and one commit. Returns how many changed."""
        assert table in ("sessions", "issues", "refs")
        n = 0
        with self.lock, self.db:
            for key, doc in items:
                n += self._put_ref(table, key, doc)
        return n

    async def a_put_refs(self, table: str, items: Iterable[Tuple[str, Any]]) -> int:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.writer, self.put_refs, table, list(items))

    def set_ignored(self, key: str, ignored: bool) -> bool:
        """Mark a decision ignored, or clear that mark (user, 2026-11-15
        th-e526d4: an ignored decision keeps its place on the canvas but leaves
        the waiting walk). The decision's state does not change — this is a
        view preference, kept here so it survives a reload and a second tab."""
        with self.lock, self.db:
            if ignored:
                cur = self.db.execute("INSERT OR IGNORE INTO ignored(key) VALUES(?)", (key,))
            else:
                cur = self.db.execute("DELETE FROM ignored WHERE key=?", (key,))
            changed = cur.rowcount > 0
            if changed:
                self.version += 1
        return changed

    def ignored_keys(self) -> set:
        with self.rlock:
            return {r["key"] for r in self.rdb.execute("SELECT key FROM ignored").fetchall()}

    # -- writes (command side) -----------------------------------------------
    def log_command(self, command: str, target: str, event_key: Optional[str],
                    body: dict, ok: bool, response: Any) -> int:
        with self.lock, self.db:
            cur = self.db.execute(
                "INSERT INTO commands(command,target,event_key,body,ok,response) VALUES(?,?,?,?,?,?)",
                (command, target, event_key, json.dumps(body, ensure_ascii=False), int(ok),
                 json.dumps(response, ensure_ascii=False)[:4000]))
            if ok and event_key:
                self.db.execute(
                    "UPDATE events SET state='user', closer='타임라인에서 사용자가 응답',"
                    " t_close=COALESCE(t_close, strftime('%Y-%m-%dT%H:%M:%SZ','now')),"
                    " updated=?"
                    " WHERE key=? AND kind='decision'", (self._stamp(), event_key))
            self.version += 1
            return int(cur.lastrowid)

    # -- reads (projection) --------------------------------------------------
    def events_since(self, t_from: str) -> List[sqlite3.Row]:
        with self.rlock:
            return self.rdb.execute(
                "SELECT * FROM events WHERE t >= ?"
                " OR (kind='decision' AND state='open')"
                # an interval that started before the range and is still going
                # (a test window held across the boundary) is in the view too
                " OR (kind='span' AND t_close IS NULL)"
                " ORDER BY t, key", (t_from,)).fetchall()

    def open_decisions(self) -> List[sqlite3.Row]:
        """Every open decision, whatever its time: the part of
        :meth:`events_since` the attention path's waits list reads."""
        with self.rlock:
            return self.rdb.execute(
                "SELECT key,kind,source,session,t,t_close,state,title,payload FROM events"
                " WHERE kind='decision' AND state='open' ORDER BY t, key").fetchall()

    def session_events(self, name: str, limit: int = 60) -> List[sqlite3.Row]:
        """The newest ``limit`` events of one session, newest first."""
        with self.rlock:
            return self.rdb.execute(
                "SELECT key,kind,source,t,title,body,state FROM events WHERE session=?"
                " ORDER BY t DESC LIMIT ?", (name, limit)).fetchall()

    def open_decision_sessions(self) -> set:
        """Every session an open decision still waits on: those are kept in
        the collector's session map past the horizon."""
        with self.rlock:
            return {r[0] for r in self.rdb.execute(
                "SELECT DISTINCT session FROM events WHERE kind='decision' AND state='open'")}

    def user_waits(self, t_from: str) -> List[sqlite3.Row]:
        """Every person's thread message no agent has answered yet, whatever
        its time, and the ones an agent answered written since ``t_from``: the
        waits list's other direction, the person waiting on an agent
        (claunch-5cijd.27, SCOPE ADD: the answered ones stay, dimmed). Not a
        decision -- nobody is asked to pick -- so the decision counts and the
        bands never see it."""
        with self.rlock:
            return self.rdb.execute(
                "SELECT key,kind,source,session,t,t_close,state,title,body,payload FROM events"
                " WHERE kind='user' AND (state='open' OR (state='agent' AND t>=?)) ORDER BY t, key",
                (t_from,)).fetchall()

    def event(self, key: str) -> Optional[sqlite3.Row]:
        with self.rlock:
            return self.rdb.execute("SELECT * FROM events WHERE key=?", (key,)).fetchone()

    def refs(self, table: str) -> Dict[str, Any]:
        col = "id" if table == "issues" else "name"
        with self.rlock:
            return {r[0]: json.loads(r[1]) for r in
                    self.rdb.execute(f"SELECT {col}, doc FROM {table}").fetchall()}

    def ref(self, name: str, default=None) -> Any:
        with self.rlock:
            r = self.rdb.execute("SELECT doc FROM refs WHERE name=?", (name,)).fetchone()
        return json.loads(r[0]) if r else default

    def commands(self, limit: int = 50) -> List[dict]:
        with self.rlock:
            rows = self.rdb.execute("SELECT * FROM commands ORDER BY seq DESC LIMIT ?",
                                   (limit,)).fetchall()
        return [dict(r) for r in rows]

    def commanded_keys(self) -> set:
        with self.rlock:
            return {r[0] for r in self.rdb.execute(
                "SELECT DISTINCT event_key FROM commands WHERE ok=1 AND event_key IS NOT NULL")}
