"""The context summarizer's ledger (claunch-5cijd.1): one SQLite file.

``<daemon dir>/ctxsum.sqlite`` holds what :mod:`ctxsum` produces from a
session's chat messages: exchanges, the segments they are grouped into, each
segment's summary, the session's cumulative summary, every segment judgment
and the per-session read cursor. ``docs/context-summary.md`` is the format's
contract; stage 2 (event quotes) and stage 3 (tree, stack, LRU) read it.

Rows are never deleted. A position in a conversation is ``(session, source,
seq)``: ``source`` is the transcript file and ``seq`` the record index
:mod:`transcript_view` gives it, which restarts when the source changes.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

from .. import sqlite_shared
from . import paths

SCHEMA_VERSION = 1

#: Why a segment was closed.
CLOSED_BY = (
    "jev", "char_cap", "exchange_cap", "age_cap", "idle_cap", "manual",
    "source_change", "session_end",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cursors (
  session      TEXT PRIMARY KEY,
  harness      TEXT NOT NULL DEFAULT '',
  source       TEXT NOT NULL DEFAULT '',
  next_seq     INTEGER NOT NULL DEFAULT 0,
  open_segment INTEGER,
  skip_reason  TEXT NOT NULL DEFAULT '',
  updated_at   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS exchanges (
  id          INTEGER PRIMARY KEY,
  session     TEXT NOT NULL,
  source      TEXT NOT NULL,
  seq_start   INTEGER NOT NULL,
  seq_end     INTEGER NOT NULL,
  ts_start    TEXT NOT NULL DEFAULT '',
  ts_end      TEXT NOT NULL DEFAULT '',
  opener      TEXT NOT NULL,
  family      TEXT NOT NULL DEFAULT '',
  senders     TEXT NOT NULL DEFAULT '[]',
  user_chars  INTEGER NOT NULL DEFAULT 0,
  agent_chars INTEGER NOT NULL DEFAULT 0,
  tools       TEXT NOT NULL DEFAULT '{}',
  digest      TEXT NOT NULL,
  noise       INTEGER NOT NULL DEFAULT 0,
  segment_id  INTEGER NOT NULL,
  created_at  REAL NOT NULL,
  UNIQUE (session, source, seq_start)
);
CREATE INDEX IF NOT EXISTS exchanges_segment ON exchanges (session, segment_id);
CREATE TABLE IF NOT EXISTS segments (
  id             INTEGER PRIMARY KEY,
  session        TEXT NOT NULL,
  ordinal        INTEGER NOT NULL,
  source         TEXT NOT NULL,
  seq_start      INTEGER NOT NULL,
  seq_end        INTEGER NOT NULL,
  ts_start       TEXT NOT NULL DEFAULT '',
  ts_end         TEXT NOT NULL DEFAULT '',
  exchange_count INTEGER NOT NULL DEFAULT 0,
  chars          INTEGER NOT NULL DEFAULT 0,
  status         TEXT NOT NULL,
  closed_by      TEXT NOT NULL DEFAULT '',
  opened_at      REAL NOT NULL,
  touched_at     REAL NOT NULL,
  closed_at      REAL,
  UNIQUE (session, ordinal)
);
CREATE INDEX IF NOT EXISTS segments_status ON segments (session, status);
CREATE TABLE IF NOT EXISTS segment_summaries (
  id         INTEGER PRIMARY KEY,
  segment_id INTEGER NOT NULL,
  session    TEXT NOT NULL,
  format     INTEGER NOT NULL,
  title      TEXT NOT NULL DEFAULT '',
  body       TEXT NOT NULL DEFAULT '',
  fields     TEXT NOT NULL DEFAULT '{}',
  provider   TEXT NOT NULL DEFAULT '',
  model      TEXT NOT NULL DEFAULT '',
  usage      TEXT NOT NULL DEFAULT '{}',
  ok         INTEGER NOT NULL,
  error      TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS segment_summaries_segment ON segment_summaries (segment_id);
CREATE TABLE IF NOT EXISTS session_summaries (
  id              INTEGER PRIMARY KEY,
  session         TEXT NOT NULL,
  revision        INTEGER NOT NULL,
  through_segment INTEGER NOT NULL,
  format          INTEGER NOT NULL,
  body            TEXT NOT NULL DEFAULT '',
  fields          TEXT NOT NULL DEFAULT '{}',
  provider        TEXT NOT NULL DEFAULT '',
  model           TEXT NOT NULL DEFAULT '',
  usage           TEXT NOT NULL DEFAULT '{}',
  ok              INTEGER NOT NULL,
  error           TEXT NOT NULL DEFAULT '',
  created_at      REAL NOT NULL,
  UNIQUE (session, revision)
);
CREATE TABLE IF NOT EXISTS judgments (
  id            INTEGER PRIMARY KEY,
  session       TEXT NOT NULL,
  segment_id    INTEGER,
  exchange_id   INTEGER,
  judge         TEXT NOT NULL,
  action        TEXT NOT NULL,
  choice        TEXT NOT NULL DEFAULT '',
  confidence    REAL,
  probabilities TEXT NOT NULL DEFAULT '{}',
  model         TEXT NOT NULL DEFAULT '',
  usage         TEXT NOT NULL DEFAULT '{}',
  chars         INTEGER NOT NULL DEFAULT 0,
  reason        TEXT NOT NULL DEFAULT '',
  at            REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS judgments_session ON judgments (session, at);
"""

_JSON_COLUMNS = ("senders", "tools", "fields", "usage", "probabilities")


class LedgerError(Exception):
    """The ledger file cannot be used (written by a newer claunch)."""


def ledger_path() -> Path:
    return paths.daemon_dir() / "ctxsum.sqlite"


def _dump(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False)


def _row(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    out = dict(row)
    for key in _JSON_COLUMNS:
        if key in out:
            try:
                out[key] = json.loads(out[key] or "null")
            except ValueError:
                out[key] = None
    return out


class Ledger:
    """The file, opened once (:mod:`sqlite_shared` says why it stays open)."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path is not None else ledger_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite_shared.SharedConnection(
            self.path, row_factory=sqlite3.Row, pragmas=sqlite_shared.WAL_PRAGMAS)
        with self._db.use() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise LedgerError(
                    f"{self.path} has schema version {version}; "
                    f"this claunch knows {SCHEMA_VERSION}")
            db.executescript(_SCHEMA)
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def close(self) -> None:
        self._db.close()

    # cursors ------------------------------------------------------------ #
    def cursor(self, session: str) -> Optional[Dict[str, Any]]:
        with self._db.use() as db:
            return _row(db.execute(
                "SELECT * FROM cursors WHERE session = ?", (session,)).fetchone())

    def set_cursor(self, session: str, *, now: float, **fields: Any) -> None:
        """Create the session's cursor or change the given columns."""
        allowed = ("harness", "source", "next_seq", "open_segment", "skip_reason")
        fields = {k: v for k, v in fields.items() if k in allowed}
        with self._db.write() as db:
            db.execute(
                "INSERT OR IGNORE INTO cursors (session, updated_at) VALUES (?, ?)",
                (session, now))
            sets = ", ".join(f"{k} = ?" for k in fields)
            db.execute(
                f"UPDATE cursors SET {sets + ', ' if sets else ''}updated_at = ? "
                "WHERE session = ?", (*fields.values(), now, session))

    def cursors(self) -> List[Dict[str, Any]]:
        with self._db.use() as db:
            return [_row(r) for r in db.execute(
                "SELECT * FROM cursors ORDER BY session")]

    # segments ----------------------------------------------------------- #
    def segment(self, segment_id: int) -> Optional[Dict[str, Any]]:
        with self._db.use() as db:
            return _row(db.execute(
                "SELECT * FROM segments WHERE id = ?", (segment_id,)).fetchone())

    def open_segment(self, session: str) -> Optional[Dict[str, Any]]:
        with self._db.use() as db:
            return _row(db.execute(
                "SELECT * FROM segments WHERE session = ? AND status = 'open' "
                "ORDER BY ordinal DESC LIMIT 1", (session,)).fetchone())

    def open_segments(self) -> List[Dict[str, Any]]:
        with self._db.use() as db:
            return [_row(r) for r in db.execute(
                "SELECT * FROM segments WHERE status = 'open' ORDER BY session")]

    def segments(self, session: str) -> List[Dict[str, Any]]:
        with self._db.use() as db:
            return [_row(r) for r in db.execute(
                "SELECT * FROM segments WHERE session = ? ORDER BY ordinal",
                (session,))]

    def new_segment(self, session: str, source: str, seq_start: int,
                    ts_start: str, now: float) -> int:
        with self._db.write() as db:
            ordinal = db.execute(
                "SELECT COALESCE(MAX(ordinal), 0) + 1 FROM segments WHERE session = ?",
                (session,)).fetchone()[0]
            cur = db.execute(
                "INSERT INTO segments (session, ordinal, source, seq_start, seq_end, "
                "ts_start, status, opened_at, touched_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?)",
                (session, ordinal, source, seq_start, seq_start, ts_start, now, now))
            segment_id = int(cur.lastrowid)
            db.execute(
                "INSERT OR IGNORE INTO cursors (session, updated_at) VALUES (?, ?)",
                (session, now))
            db.execute(
                "UPDATE cursors SET open_segment = ?, updated_at = ? WHERE session = ?",
                (segment_id, now, session))
            return segment_id

    def close_segment(self, segment_id: int, closed_by: str, now: float) -> str:
        """Close it and return its status: ``closed``, or ``empty`` when it
        holds no exchange worth summarizing."""
        with self._db.write() as db:
            kept = db.execute(
                "SELECT COUNT(*) FROM exchanges WHERE segment_id = ? AND noise = 0",
                (segment_id,)).fetchone()[0]
            status = "closed" if kept else "empty"
            db.execute(
                "UPDATE segments SET status = ?, closed_by = ?, closed_at = ? "
                "WHERE id = ? AND status = 'open'",
                (status, closed_by, now, segment_id))
            db.execute(
                "UPDATE cursors SET open_segment = NULL, updated_at = ? "
                "WHERE open_segment = ?", (now, segment_id))
            return status

    # exchanges ---------------------------------------------------------- #
    def add_exchange(self, segment_id: int, session: str, source: str,
                     exchange: Dict[str, Any], *, noise: bool, now: float) -> Optional[int]:
        """File one exchange under a segment; ``None`` when that position is
        already on file (the same turn read twice)."""
        digest = str(exchange.get("digest") or "")
        with self._db.write() as db:
            try:
                cur = db.execute(
                    "INSERT INTO exchanges (session, source, seq_start, seq_end, "
                    "ts_start, ts_end, opener, family, senders, user_chars, "
                    "agent_chars, tools, digest, noise, segment_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (session, source, int(exchange["seq_start"]), int(exchange["seq_end"]),
                     str(exchange.get("ts_start") or ""), str(exchange.get("ts_end") or ""),
                     str(exchange.get("opener") or "none"), str(exchange.get("family") or ""),
                     _dump(exchange.get("senders") or []),
                     int(exchange.get("user_chars") or 0),
                     int(exchange.get("agent_chars") or 0),
                     _dump(exchange.get("tools") or {}), digest,
                     1 if noise else 0, segment_id, now))
            except sqlite3.IntegrityError:
                return None
            db.execute(
                "UPDATE segments SET seq_end = MAX(seq_end, ?), ts_end = ?, "
                "exchange_count = exchange_count + 1, chars = chars + ?, "
                "touched_at = ? WHERE id = ?",
                (int(exchange["seq_end"]), str(exchange.get("ts_end") or ""),
                 0 if noise else len(digest), now, segment_id))
            return int(cur.lastrowid)

    def exchanges(self, segment_id: int) -> List[Dict[str, Any]]:
        with self._db.use() as db:
            return [_row(r) for r in db.execute(
                "SELECT * FROM exchanges WHERE segment_id = ? ORDER BY seq_start",
                (segment_id,))]

    # summaries ---------------------------------------------------------- #
    def add_segment_summary(self, segment_id: int, session: str, *, fmt: int,
                            ok: bool, now: float, title: str = "", body: str = "",
                            fields: Optional[dict] = None, provider: str = "",
                            model: str = "", usage: Optional[dict] = None,
                            error: str = "") -> int:
        with self._db.write() as db:
            cur = db.execute(
                "INSERT INTO segment_summaries (segment_id, session, format, title, "
                "body, fields, provider, model, usage, ok, error, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (segment_id, session, fmt, title, body, _dump(fields), provider,
                 model, _dump(usage), 1 if ok else 0, error, now))
            return int(cur.lastrowid)

    def segment_summary(self, segment_id: int) -> Optional[Dict[str, Any]]:
        """The segment's latest usable summary."""
        with self._db.use() as db:
            return _row(db.execute(
                "SELECT * FROM segment_summaries WHERE segment_id = ? AND ok = 1 "
                "ORDER BY id DESC LIMIT 1", (segment_id,)).fetchone())

    def unsummarized(self, session: str) -> List[Dict[str, Any]]:
        """Closed segments with no usable summary yet, oldest first."""
        with self._db.use() as db:
            return [_row(r) for r in db.execute(
                "SELECT s.* FROM segments s WHERE s.session = ? AND s.status = 'closed' "
                "AND NOT EXISTS (SELECT 1 FROM segment_summaries m "
                "WHERE m.segment_id = s.id AND m.ok = 1) ORDER BY s.ordinal",
                (session,))]

    def add_session_summary(self, session: str, through_segment: int, *, fmt: int,
                            ok: bool, now: float, body: str = "",
                            fields: Optional[dict] = None, provider: str = "",
                            model: str = "", usage: Optional[dict] = None,
                            error: str = "") -> int:
        with self._db.write() as db:
            revision = db.execute(
                "SELECT COALESCE(MAX(revision), 0) + 1 FROM session_summaries "
                "WHERE session = ?", (session,)).fetchone()[0]
            db.execute(
                "INSERT INTO session_summaries (session, revision, through_segment, "
                "format, body, fields, provider, model, usage, ok, error, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (session, revision, through_segment, fmt, body, _dump(fields),
                 provider, model, _dump(usage), 1 if ok else 0, error, now))
            return int(revision)

    def session_summary(self, session: str) -> Optional[Dict[str, Any]]:
        """The session's current cumulative summary: its latest usable revision."""
        with self._db.use() as db:
            return _row(db.execute(
                "SELECT * FROM session_summaries WHERE session = ? AND ok = 1 "
                "ORDER BY revision DESC LIMIT 1", (session,)).fetchone())

    def unfolded(self, session: str) -> List[Dict[str, Any]]:
        """Summarized segments the cumulative summary does not cover yet,
        oldest first."""
        current = self.session_summary(session)
        through = 0
        if current is not None:
            seg = self.segment(int(current["through_segment"]))
            through = int(seg["ordinal"]) if seg else 0
        with self._db.use() as db:
            return [_row(r) for r in db.execute(
                "SELECT s.* FROM segments s WHERE s.session = ? AND s.status = 'closed' "
                "AND s.ordinal > ? AND EXISTS (SELECT 1 FROM segment_summaries m "
                "WHERE m.segment_id = s.id AND m.ok = 1) ORDER BY s.ordinal",
                (session, through))]

    # judgments ---------------------------------------------------------- #
    def add_judgment(self, session: str, *, judge: str, action: str, now: float,
                     segment_id: Optional[int] = None, exchange_id: Optional[int] = None,
                     choice: str = "", confidence: Optional[float] = None,
                     probabilities: Optional[dict] = None, model: str = "",
                     usage: Optional[dict] = None, chars: int = 0,
                     reason: str = "") -> int:
        with self._db.write() as db:
            cur = db.execute(
                "INSERT INTO judgments (session, segment_id, exchange_id, judge, action, "
                "choice, confidence, probabilities, model, usage, chars, reason, at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (session, segment_id, exchange_id, judge, action, choice, confidence,
                 _dump(probabilities), model, _dump(usage), chars, reason, now))
            return int(cur.lastrowid)

    def set_judgment_exchange(self, judgment_id: int, exchange_id: int,
                              segment_id: int) -> None:
        with self._db.write() as db:
            db.execute(
                "UPDATE judgments SET exchange_id = ?, segment_id = ? WHERE id = ?",
                (exchange_id, segment_id, judgment_id))

    def judgments(self, session: str, limit: int = 50) -> List[Dict[str, Any]]:
        with self._db.use() as db:
            return [_row(r) for r in db.execute(
                "SELECT * FROM judgments WHERE session = ? ORDER BY id DESC LIMIT ?",
                (session, max(1, int(limit))))]
