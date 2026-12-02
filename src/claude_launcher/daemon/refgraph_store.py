"""The reference graph's file (claunch-5cijd.15): append-only edge rows.

One row is one edge as it was recorded::

    {at, from, rel, to, src, evidence, conf, quote}

- ``from`` / ``to`` are node strings ``kind:id`` (:mod:`refgraph` lists the
  kinds).
- ``src`` is ``code`` (a deterministic extractor read it from a store) or
  ``model`` (the context summary's segment pass proposed it).
- ``evidence`` is the record the edge was read from: a message id, a commit,
  ``segment:<n>`` and so on.
- ``conf`` is set on model edges only; ``quote`` is the model's quote of the
  source text.

Rows are never changed. Recording the same edge again from the same evidence
is a no-op (the unique index), and a retraction is a new row with ``rel``
``retract:<rel>`` -- readers drop an edge whose latest row of that
``(from, rel, to, src)`` is a retraction.

Strings an extractor found but could not confirm in their own store are not
edges; they are counted per kind and day in ``unresolved``. Each distinct
string counts once a day (``unresolved_seen`` holds the strings already
counted), because a pass reads most sources whole again.

``cursors`` holds each extractor's place (a timestamp, a commit, an offset)
so a pass reads only what is new.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import weakref
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .. import sqlite_shared
from . import ledger_push, paths

SCHEMA_VERSION = 1
SRC_CODE = "code"
SRC_MODEL = "model"
SOURCES = (SRC_CODE, SRC_MODEL)
RETRACT = "retract:"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    src_node TEXT NOT NULL,
    rel TEXT NOT NULL,
    dst_node TEXT NOT NULL,
    src TEXT NOT NULL,
    evidence TEXT NOT NULL DEFAULT '',
    conf REAL,
    quote TEXT NOT NULL DEFAULT '',
    recorded_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS edges_once
    ON edges (src_node, rel, dst_node, src, evidence);
CREATE INDEX IF NOT EXISTS edges_from ON edges (src_node);
CREATE INDEX IF NOT EXISTS edges_to ON edges (dst_node);
CREATE INDEX IF NOT EXISTS edges_at ON edges (at);
CREATE TABLE IF NOT EXISTS unresolved (
    day TEXT NOT NULL,
    src TEXT NOT NULL,
    kind TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    sample TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (day, src, kind)
);
CREATE TABLE IF NOT EXISTS unresolved_seen (
    day TEXT NOT NULL,
    src TEXT NOT NULL,
    kind TEXT NOT NULL,
    raw TEXT NOT NULL,
    PRIMARY KEY (day, src, kind, raw)
);
CREATE TABLE IF NOT EXISTS cursors (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);
"""


class GraphError(Exception):
    """The graph file cannot be used (written by a newer claunch)."""


def graph_path() -> Path:
    return paths.daemon_dir() / "refgraph.sqlite"


def day_of(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def _edge(row: sqlite3.Row) -> Dict[str, Any]:
    return {"id": row["id"], "at": row["at"], "from": row["src_node"],
            "rel": row["rel"], "to": row["dst_node"], "src": row["src"],
            "evidence": row["evidence"], "conf": row["conf"],
            "quote": row["quote"]}


def live(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """``rows`` (oldest first) without the edges a later row retracted, and
    without the retraction rows themselves."""
    rows = list(rows)
    retracted_at: Dict[Tuple[str, str, str, str], int] = {}
    for r in rows:
        if r["rel"].startswith(RETRACT):
            key = (r["from"], r["rel"][len(RETRACT):], r["to"], r["src"])
            retracted_at[key] = max(retracted_at.get(key, 0), r["id"])
    return [r for r in rows if not r["rel"].startswith(RETRACT)
            and r["id"] > retracted_at.get((r["from"], r["rel"], r["to"], r["src"]), 0)]


class Graph:
    """The file, opened once."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path is not None else graph_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite_shared.SharedConnection(
            self.path, row_factory=sqlite3.Row, pragmas=sqlite_shared.WAL_PRAGMAS)
        with self._db.use() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise GraphError(f"{self.path} has schema version {version}; "
                                 f"this claunch knows {SCHEMA_VERSION}")
            db.executescript(_SCHEMA)
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        #: the read connection :meth:`joined` uses -- see that method.
        self._read_lock = threading.RLock()
        self._reader: Optional[sqlite3.Connection] = None
        self._closed = False

    def close(self) -> None:
        with self._read_lock:
            self._closed = True
            reader, self._reader = self._reader, None
        if reader is not None:
            reader.close()
        self._db.close()

    def _reader_conn(self) -> sqlite3.Connection:
        """A second, long-lived connection for :meth:`joined`.

        WAL lets a reader run while this store's writer holds the shared
        connection, so the call does not queue behind a scan's ``add``
        transaction. It is opened once and kept (the module docstring's
        reason: a store that opens and closes per operation can meet the
        VFS lock inversion)."""
        with self._read_lock:
            if self._closed:
                raise sqlite3.ProgrammingError(f"{self.path}: the store is closed")
            if self._reader is None:
                conn = sqlite3.connect(self.path, timeout=30.0, isolation_level=None,
                                       check_same_thread=False)
                try:
                    conn.row_factory = sqlite3.Row
                    for pragma in sqlite_shared.WAL_PRAGMAS:
                        conn.execute(pragma)
                except BaseException:
                    conn.close()
                    raise
                # A store dropped without close() still closes this one too.
                self._reader_finalizer = weakref.finalize(self, conn.close)
                self._reader = conn
            return self._reader

    # writes ------------------------------------------------------------- #
    def add(self, edges: Sequence[Dict[str, Any]], *, now: Optional[float] = None) -> int:
        """Append ``edges``; returns how many were new. An edge needs
        ``from``, ``rel``, ``to`` and ``src``; one recorded before from the
        same evidence is skipped. ``conf`` is kept on model edges only."""
        now = time.time() if now is None else now
        added = 0
        with self._db.write() as db:
            for e in edges:
                src = e.get("src")
                if src not in SOURCES or not e.get("from") or not e.get("to") or not e.get("rel"):
                    raise ValueError(f"not an edge: {e!r}")
                conf = e.get("conf") if src == SRC_MODEL else None
                cur = db.execute(
                    "INSERT OR IGNORE INTO edges (at, src_node, rel, dst_node, src, "
                    "evidence, conf, quote, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (float(e.get("at") or now), e["from"], e["rel"], e["to"], src,
                     str(e.get("evidence") or ""),
                     None if conf is None else float(conf),
                     str(e.get("quote") or "") if src == SRC_MODEL else "", now))
                added += cur.rowcount
        if added:
            ledger_push.bump("edges")
        return added

    def retract(self, edge: Dict[str, Any], *, evidence: str, now: Optional[float] = None) -> int:
        """Append the row that withdraws ``edge`` (its ``from``/``rel``/``to``/``src``)."""
        return self.add([{**edge, "rel": RETRACT + edge["rel"], "evidence": evidence,
                          "at": now}], now=now)

    def count_unresolved(self, raws: Dict[str, Iterable[str]], *, src: str, now: float,
                         samples: Optional[Dict[str, str]] = None) -> Dict[str, int]:
        """Add the strings in ``raws`` (kind -> unresolved strings) to the
        day's tally, each distinct string once a day. Returns how many were
        new per kind."""
        day = day_of(now)
        samples = samples or {}
        added: Dict[str, int] = {}
        with self._db.write() as db:
            for kind, items in raws.items():
                n = 0
                for raw in set(str(r) for r in items):
                    n += db.execute(
                        "INSERT OR IGNORE INTO unresolved_seen (day, src, kind, raw) "
                        "VALUES (?, ?, ?, ?)", (day, src, kind, raw)).rowcount
                if n <= 0:
                    continue
                added[kind] = n
                db.execute(
                    "INSERT INTO unresolved (day, src, kind, count, sample) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(day, src, kind) DO UPDATE SET count = count + excluded.count, "
                    "sample = CASE WHEN sample = '' THEN excluded.sample ELSE sample END",
                    (day, src, kind, n, str(samples.get(kind) or "")[:120]))
        return added

    # cursors ------------------------------------------------------------ #
    def cursor(self, name: str) -> Any:
        with self._db.use() as db:
            row = db.execute("SELECT value FROM cursors WHERE name = ?", (name,)).fetchone()
        return None if row is None else json.loads(row["value"])

    def set_cursor(self, name: str, value: Any, *, now: Optional[float] = None) -> None:
        with self._db.write() as db:
            db.execute("INSERT INTO cursors (name, value, updated_at) VALUES (?, ?, ?) "
                       "ON CONFLICT(name) DO UPDATE SET value = excluded.value, "
                       "updated_at = excluded.updated_at",
                       (name, json.dumps(value), time.time() if now is None else now))

    # reads -------------------------------------------------------------- #
    def neighbors(self, node: str, *, direction: str = "both",
                  src: Optional[str] = None, limit: int = 500) -> List[Dict[str, Any]]:
        """Live edges touching ``node``: ``out`` (from it), ``in`` (to it) or both."""
        where, args = [], []
        if direction in ("out", "both"):
            where.append("src_node = ?")
            args.append(node)
        if direction in ("in", "both"):
            where.append("dst_node = ?")
            args.append(node)
        if not where:
            raise ValueError(f"direction: {direction!r}")
        sql = f"SELECT * FROM edges WHERE ({' OR '.join(where)})"
        if src:
            sql += " AND src = ?"
            args.append(src)
        with self._db.use() as db:
            rows = [_edge(r) for r in db.execute(sql + " ORDER BY id", args)]
        return live(rows)[-limit:]

    def joined(self, a: str, b: str, *, src: str = SRC_CODE) -> bool:
        """Whether a live ``src`` edge joins ``a`` and ``b``, either way.

        The model pass calls this once per candidate pair on the event loop
        (:func:`refgraph.model_edges`'s ``has_code``), so it reads on its own
        connection: under WAL a reader does not wait for the writer, and
        this call no longer queues behind a scan's ``add`` transaction
        (claunch-0ephi.19 -- the shared connection's lock was the stall)."""
        with self._read_lock:
            rows = [_edge(r) for r in self._reader_conn().execute(
                "SELECT * FROM edges WHERE src = ? AND ((src_node = ? AND dst_node = ?) "
                "OR (src_node = ? AND dst_node = ?)) ORDER BY id", (src, a, b, b, a))]
        return bool(live(rows))

    def between(self, start: float, end: float, *, src: Optional[str] = None,
                rel: Optional[str] = None, limit: int = 2000) -> List[Dict[str, Any]]:
        """Live edges whose ``at`` falls in ``[start, end)``."""
        sql, args = "SELECT * FROM edges WHERE at >= ? AND at < ?", [start, end]
        if src:
            sql += " AND src = ?"
            args.append(src)
        with self._db.use() as db:
            rows = [_edge(r) for r in db.execute(sql + " ORDER BY id", args)]
        rows = live(rows)
        if rel:
            rows = [r for r in rows if r["rel"] == rel]
        return rows[:limit]

    def stats(self, start: float, end: float) -> Dict[str, Any]:
        """Edge counts by src and rel and the unresolved tally for the days
        of ``[start, end)`` -- the measurement the issue asks for."""
        by: Dict[str, Dict[str, int]] = {}
        for e in self.between(start, end, limit=10 ** 9):
            by.setdefault(e["src"], {}).setdefault(e["rel"], 0)
            by[e["src"]][e["rel"]] += 1
        days = sorted({day_of(start), day_of(max(start, end - 1))})
        with self._db.use() as db:
            rows = db.execute(
                "SELECT * FROM unresolved WHERE day >= ? AND day <= ? ORDER BY day, src, kind",
                (days[0], days[-1])).fetchall()
        return {"edges": by,
                "total": sum(sum(v.values()) for v in by.values()),
                "unresolved": [dict(r) for r in rows]}
