"""The context summarizer's ledger (claunch-5cijd.1, .2): one SQLite file.

``<daemon dir>/ctxsum.sqlite`` holds what :mod:`ctxsum` produces from a
session's chat messages: exchanges, the segments they are grouped into, each
segment's summary, the session's cumulative summary, every segment judgment
and the per-session read cursor. Stage 2 (claunch-5cijd.2) adds ``events``:
the structured events between the user and the session (thread messages,
thread asks, QA questions, plan decisions, cflow2 gates) that
:mod:`ctxsum_events` reads from their own stores, each attached to a segment
by its time. Stage 3 (claunch-5cijd.3, :mod:`ctxsum_tree`) adds where each
session sits in the unified tree (``tree_nodes``, ``tree_groups``), the
person's touches (``touches``), the attention stack (``stack_entries``), the
group summaries (``bundle_summaries``) and a key/value ``tree_state``.
``docs/context-summary.md`` is the format's contract.

Rows are never deleted. A position in a conversation is ``(session, source,
seq)``: ``source`` is the transcript file and ``seq`` the record index
:mod:`transcript_view` gives it, which restarts when the source changes.
"""

from __future__ import annotations

import functools
import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .. import sqlite_shared
from . import ledger_push, llm_usage, paths

SCHEMA_VERSION = 5

#: Event kinds (``events.kind``), one per source record type.
EVENT_KINDS = ("thread", "thread_ask", "qa", "plan", "gate")
#: Who wrote an event or its answer: the person, the session itself, or
#: another session (a thread guest, a responder of a run's ask).
AUTHORS = ("user", "agent", "session")
#: ``events.status`` values of a question nobody has answered yet. ``stale``
#: is a QA question the session changed after it was answered.
UNANSWERED = ("open", "stale")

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
CREATE TABLE IF NOT EXISTS events (
  id               INTEGER PRIMARY KEY,
  session          TEXT NOT NULL,
  kind             TEXT NOT NULL,
  key              TEXT NOT NULL,
  ref              TEXT NOT NULL DEFAULT '',
  container        TEXT NOT NULL DEFAULT '',
  author           TEXT NOT NULL,
  author_name      TEXT NOT NULL DEFAULT '',
  ts               REAL NOT NULL,
  ts_text          TEXT NOT NULL DEFAULT '',
  title            TEXT NOT NULL DEFAULT '',
  quote            TEXT NOT NULL DEFAULT '',
  needs_answer     INTEGER NOT NULL DEFAULT 0,
  status           TEXT NOT NULL DEFAULT '',
  answer           TEXT NOT NULL DEFAULT '',
  answered_by      TEXT NOT NULL DEFAULT '',
  answered_by_name TEXT NOT NULL DEFAULT '',
  answered_at      REAL,
  segment_id       INTEGER,
  data             TEXT NOT NULL DEFAULT '{}',
  created_at       REAL NOT NULL,
  updated_at       REAL NOT NULL,
  UNIQUE (session, kind, key)
);
CREATE INDEX IF NOT EXISTS events_segment ON events (session, segment_id);
CREATE INDEX IF NOT EXISTS events_open ON events (session, needs_answer, status);
CREATE TABLE IF NOT EXISTS event_cursors (
  session    TEXT NOT NULL,
  source     TEXT NOT NULL,
  position   TEXT NOT NULL DEFAULT '',
  updated_at REAL NOT NULL,
  PRIMARY KEY (session, source)
);
CREATE TABLE IF NOT EXISTS tree_nodes (
  session      TEXT PRIMARY KEY,
  parent       TEXT NOT NULL DEFAULT '',
  rule         TEXT NOT NULL,
  issue        TEXT NOT NULL DEFAULT '',
  spawn_parent TEXT NOT NULL DEFAULT '',
  auto_parent  TEXT NOT NULL DEFAULT '',
  auto_rule    TEXT NOT NULL DEFAULT '',
  data         TEXT NOT NULL DEFAULT '{}',
  placed_at    REAL NOT NULL,
  moved_at     REAL
);
CREATE TABLE IF NOT EXISTS tree_groups (
  id         TEXT PRIMARY KEY,
  kind       TEXT NOT NULL,
  label      TEXT NOT NULL DEFAULT '',
  parent     TEXT,
  created_by TEXT NOT NULL,
  seed       TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS touches (
  id         INTEGER PRIMARY KEY,
  session    TEXT NOT NULL,
  kind       TEXT NOT NULL,
  ref        TEXT NOT NULL,
  at         REAL NOT NULL,
  focus      INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  UNIQUE (session, kind, ref)
);
CREATE INDEX IF NOT EXISTS touches_session ON touches (session, at);
CREATE TABLE IF NOT EXISTS stack_entries (
  id          INTEGER PRIMARY KEY,
  session     TEXT NOT NULL,
  stopped_at  REAL NOT NULL,
  left_for    TEXT NOT NULL DEFAULT '',
  gist        TEXT NOT NULL DEFAULT '',
  gist_source TEXT NOT NULL DEFAULT '',
  waiting     TEXT NOT NULL DEFAULT '[]',
  pushed_at   REAL NOT NULL,
  removed_at  REAL,
  removed_by  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS stack_entries_session ON stack_entries (session, removed_at);
CREATE TABLE IF NOT EXISTS bundle_summaries (
  id         INTEGER PRIMARY KEY,
  view       TEXT NOT NULL,
  node       TEXT NOT NULL,
  members    TEXT NOT NULL DEFAULT '[]',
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
CREATE INDEX IF NOT EXISTS bundle_summaries_node ON bundle_summaries (view, node);
CREATE TABLE IF NOT EXISTS tree_state (
  key        TEXT PRIMARY KEY,
  value      TEXT NOT NULL DEFAULT 'null',
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS spend (
  id        INTEGER PRIMARY KEY,
  at        REAL NOT NULL,
  kind      TEXT NOT NULL,
  session   TEXT NOT NULL DEFAULT '',
  tokens    INTEGER NOT NULL,
  estimated INTEGER NOT NULL DEFAULT 0,
  prompt_tokens INTEGER,
  cached_tokens INTEGER
);
CREATE INDEX IF NOT EXISTS spend_at ON spend (at);
"""

_JSON_COLUMNS = ("senders", "tools", "fields", "usage", "probabilities", "data",
                 "waiting", "members")

#: How a session got its place in the unified tree (``tree_nodes.rule``).
TREE_RULES = ("issue", "spawn", "topic", "user")
#: Stored groups (``tree_groups.kind``). ``issue`` rows only carry a person's
#: move of an issue group; the group itself is derived from issue ids.
GROUP_KINDS = ("topic", "user", "issue")
#: What a touch was (``touches.kind``).
TOUCH_KINDS = ("input", "thread", "answer", "visit", "open", "panel")
#: Why a stack entry left the stack (``stack_entries.removed_by``).
STACK_REMOVED_BY = ("returned", "session_end", "resolved", "cap", "manual")

#: The columns of an event a later read of its source may change. ``ts``,
#: ``segment_id`` and ``created_at`` are set once: an answer that arrives
#: after the segment closed updates the row where it is.
_EVENT_MUTABLE = ("ref", "container", "author", "author_name", "title", "quote",
                  "needs_answer", "status", "answer", "answered_by",
                  "answered_by_name", "answered_at", "data")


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


# --------------------------------------------------------------------------- #
# spend and budget (claunch-5cijd.4)
# --------------------------------------------------------------------------- #
#: The calls the budget counts (``spend.kind``): the two Jev judgments and the
#: three summaries.
SPEND_JEV_SEGMENT, SPEND_JEV_TOPIC = "jev_segment", "jev_topic"
SPEND_SEGMENT, SPEND_SESSION, SPEND_BUNDLE = "segment", "session", "bundle"
SPEND_KINDS = (SPEND_JEV_SEGMENT, SPEND_JEV_TOPIC, SPEND_SEGMENT, SPEND_SESSION,
               SPEND_BUNDLE)
JEV_KINDS = (SPEND_JEV_SEGMENT, SPEND_JEV_TOPIC)
#: Seconds the budget looks back over.
BUDGET_WINDOW = 86400.0
#: Seconds a spend row is kept (the budget reads only the window).
SPEND_KEEP = 7 * 86400.0
#: Characters per token when a call's input tokens are not reported back and
#: are estimated from its prompt (the summary calls: ``briefing.LlmAnswer``
#: carries the completion tokens only). The same value
#: ``megathread_route.CHARS_PER_TOKEN`` estimates with.
CHARS_PER_TOKEN = 3
#: ``tree_state`` key prefixes: a session whose summaries wait for the budget,
#: and how far an out-of-scope session's transcript was scanned.
DEFERRED_PREFIX = "summary_deferred:"
SCOPE_SCAN_PREFIX = "scope_scan:"


def budget_policy(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """``ctxsum_budget_tokens`` (0: no limit) and the share of it the Jev
    judgments may use (``ctxsum_budget_jev_share``)."""
    def num(key: str, default: float) -> float:
        try:
            return float(cfg.get(key))
        except (TypeError, ValueError):
            return default
    return {
        "budget_tokens": max(0, int(num("ctxsum_budget_tokens", 5_000_000))),
        "budget_jev_share": min(1.0, max(0.0, num("ctxsum_budget_jev_share", 0.8))),
    }


#: Seconds one summary call (segment, session, bundle) may take when
#: ``ctxsum_llm_timeout`` is unset or unreadable, and the range the setting
#: is held to. ``briefing.LLM_TIMEOUT`` (60 s) fits a briefing card; a
#: cumulative session summary of several thousand completion tokens ran past
#: it (claunch-5cijd.6).
LLM_TIMEOUT = 180.0
LLM_TIMEOUT_MIN = 10.0
LLM_TIMEOUT_MAX = 1800.0


def llm_timeout(cfg: Dict[str, Any]) -> float:
    """``ctxsum_llm_timeout``: the time limit of one summary call."""
    try:
        value = float(cfg.get("ctxsum_llm_timeout"))
    except (TypeError, ValueError):
        return LLM_TIMEOUT
    if value != value:                          # NaN
        return LLM_TIMEOUT
    return min(LLM_TIMEOUT_MAX, max(LLM_TIMEOUT_MIN, value))


def tokens_of(usage: Any = None, *, prompt_chars: int = 0,
              completion_tokens: Optional[int] = None) -> Tuple[int, bool]:
    """``(tokens, estimated)`` of one call. A provider ``usage`` object that
    reports tokens is counted as reported; otherwise the input is estimated
    from the prompt's length and the reported completion tokens are added."""
    parts = llm_usage.parts_of(usage)
    if parts is not None:
        return sum(parts.values()), False
    return (max(0, int(prompt_chars)) // CHARS_PER_TOKEN
            + max(0, int(completion_tokens or 0))), True


def cache_of(usage: Any) -> Tuple[Optional[int], Optional[int]]:
    """``(prompt tokens, cached tokens)`` of one call, each ``None`` when the
    provider's ``usage`` does not report it. The prompt tokens are the whole
    input, the cached part included. ``None`` is "not reported", which is not
    the same as 0: an endpoint that names its cache counter and sends 0 says
    nothing was read from the cache, one that sends no counter says nothing
    at all (claunch-5cijd.8).

    The three shapes :func:`llm_usage.parts_of` knows: Anthropic counts the
    cached input apart (``cache_read_input_tokens``, beside ``input_tokens``
    and ``cache_creation_input_tokens``); OpenAI reports it inside the prompt
    (``prompt_tokens_details.cached_tokens``); DeepSeek names it
    ``prompt_cache_hit_tokens``."""
    if not isinstance(usage, dict):
        return None, None

    def num(value: Any) -> Optional[int]:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return max(0, int(value))

    if "input_tokens" in usage or "cache_read_input_tokens" in usage:
        cached = num(usage.get("cache_read_input_tokens"))
        fresh = num(usage.get("input_tokens"))
        written = num(usage.get("cache_creation_input_tokens"))
        if fresh is None:
            return None, cached
        return fresh + (cached or 0) + (written or 0), cached
    prompt = num(usage.get("prompt_tokens"))
    cached = num(usage.get("prompt_cache_hit_tokens"))
    if cached is None:
        details = usage.get("prompt_tokens_details")
        if isinstance(details, dict):
            cached = num(details.get("cached_tokens"))
    return prompt, cached


# The writes the dashboard is told about (claunch-5cijd.19, ledger_push): a
# segment opened, a summary filed, a touch or an event citation filed or
# changed. Each says "ledger" once it has returned; a write that filed
# nothing new says nothing.
def _always(_out: Any) -> bool:
    return True


def _filed(out: Any) -> bool:
    return bool(out)


def _moved(out: Any) -> bool:
    return out != "same"


def _tells(changed):
    def wrap(fn):
        @functools.wraps(fn)
        def inner(*args, **kwargs):
            out = fn(*args, **kwargs)
            if changed(out):
                ledger_push.bump("ledger")
            return out
        return inner
    return wrap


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
            # version 5 (claunch-5cijd.8): what the provider said about its
            # prompt cache. A file written before it has the table without
            # the two columns; NULL in them is "not reported".
            have = {row[1] for row in db.execute("PRAGMA table_info(spend)")}
            for column in ("prompt_tokens", "cached_tokens"):
                if column not in have:
                    db.execute(f"ALTER TABLE spend ADD COLUMN {column} INTEGER")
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

    @_tells(_always)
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
    @_tells(_always)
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

    @_tells(_always)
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

    # events (claunch-5cijd.2) --------------------------------------------- #
    @_tells(_moved)
    def upsert_event(self, session: str, event: Dict[str, Any], *, now: float) -> str:
        """File one event, or update the row it already has.

        The row is found by ``(session, kind, key)``. Returns ``"new"``,
        ``"updated"`` (a mutable column differs: an answer arrived, the
        question was reworded) or ``"same"``. ``ts`` and ``segment_id`` of an
        existing row are kept."""
        values = {
            "ref": str(event.get("ref") or ""),
            "container": str(event.get("container") or ""),
            "author": str(event.get("author") or "agent"),
            "author_name": str(event.get("author_name") or ""),
            "title": str(event.get("title") or ""),
            "quote": str(event.get("quote") or ""),
            "needs_answer": 1 if event.get("needs_answer") else 0,
            "status": str(event.get("status") or ""),
            "answer": str(event.get("answer") or ""),
            "answered_by": str(event.get("answered_by") or ""),
            "answered_by_name": str(event.get("answered_by_name") or ""),
            "answered_at": event.get("answered_at"),
            "data": json.dumps(event.get("data") or {}, ensure_ascii=False, sort_keys=True),
        }
        kind, key = str(event["kind"]), str(event["key"])
        with self._db.write() as db:
            old = db.execute(
                "SELECT * FROM events WHERE session = ? AND kind = ? AND key = ?",
                (session, kind, key)).fetchone()
            if old is None:
                cols = ", ".join(values)
                marks = ", ".join("?" for _ in values)
                db.execute(
                    f"INSERT INTO events (session, kind, key, ts, ts_text, {cols}, "
                    f"created_at, updated_at) VALUES (?, ?, ?, ?, ?, {marks}, ?, ?)",
                    (session, kind, key, float(event.get("ts") or now),
                     str(event.get("ts_text") or ""), *values.values(), now, now))
                return "new"
            changed = {k: v for k, v in values.items() if old[k] != v}
            if not changed:
                return "same"
            sets = ", ".join(f"{k} = ?" for k in changed)
            db.execute(f"UPDATE events SET {sets}, updated_at = ? WHERE id = ?",
                       (*changed.values(), now, old["id"]))
            return "updated"

    def event(self, session: str, kind: str, key: str) -> Optional[Dict[str, Any]]:
        with self._db.use() as db:
            return _row(db.execute(
                "SELECT * FROM events WHERE session = ? AND kind = ? AND key = ?",
                (session, kind, key)).fetchone())

    def events(self, session: str, *, segment_id: Optional[int] = None,
               limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """The session's events in time order (the newest ``limit`` when
        given, still oldest first), or one segment's."""
        sql, args = "SELECT * FROM events WHERE session = ?", [session]
        if segment_id is not None:
            sql += " AND segment_id = ?"
            args.append(int(segment_id))
        if limit:
            sql = f"SELECT * FROM ({sql} ORDER BY ts DESC, id DESC LIMIT ?) ORDER BY ts, id"
            args.append(max(1, int(limit)))
        else:
            sql += " ORDER BY ts, id"
        with self._db.use() as db:
            return [_row(r) for r in db.execute(sql, args)]

    def unanswered_events(self, session: str,
                          kinds: Optional[tuple] = None) -> List[Dict[str, Any]]:
        """Questions of the session nobody has answered, oldest first."""
        marks = ", ".join("?" for _ in UNANSWERED)
        sql = ("SELECT * FROM events WHERE session = ? AND needs_answer = 1 "
               f"AND status IN ({marks})")
        args: List[Any] = [session, *UNANSWERED]
        if kinds:
            sql += " AND kind IN (%s)" % ", ".join("?" for _ in kinds)
            args.extend(kinds)
        with self._db.use() as db:
            return [_row(r) for r in db.execute(sql + " ORDER BY ts, id", args)]

    def unattached_events(self, session: str) -> List[Dict[str, Any]]:
        with self._db.use() as db:
            return [_row(r) for r in db.execute(
                "SELECT * FROM events WHERE session = ? AND segment_id IS NULL "
                "ORDER BY ts, id", (session,))]

    def attach_event(self, event_id: int, segment_id: int, now: float) -> None:
        """Set an event's segment once; a row that has one keeps it."""
        with self._db.write() as db:
            db.execute(
                "UPDATE events SET segment_id = ?, updated_at = ? "
                "WHERE id = ? AND segment_id IS NULL", (int(segment_id), now, int(event_id)))

    def event_cursor(self, session: str, source: str) -> str:
        with self._db.use() as db:
            row = db.execute(
                "SELECT position FROM event_cursors WHERE session = ? AND source = ?",
                (session, source)).fetchone()
            return str(row[0]) if row else ""

    def set_event_cursor(self, session: str, source: str, position: Any,
                         now: float) -> None:
        with self._db.write() as db:
            db.execute(
                "INSERT INTO event_cursors (session, source, position, updated_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT (session, source) DO UPDATE SET "
                "position = excluded.position, updated_at = excluded.updated_at",
                (session, source, str(position), now))

    # the tree (claunch-5cijd.3) ------------------------------------------- #
    def tree_node(self, session: str) -> Optional[Dict[str, Any]]:
        with self._db.use() as db:
            return _row(db.execute(
                "SELECT * FROM tree_nodes WHERE session = ?", (session,)).fetchone())

    def tree_nodes(self) -> List[Dict[str, Any]]:
        with self._db.use() as db:
            return [_row(r) for r in db.execute(
                "SELECT * FROM tree_nodes ORDER BY placed_at, session")]

    def place(self, session: str, parent: str, rule: str, *, now: float,
              issue: str = "", spawn_parent: str = "",
              data: Optional[dict] = None) -> bool:
        """File the session's place once. ``False`` when it already has one:
        a place is never recomputed (a person's :meth:`move` changes it)."""
        with self._db.write() as db:
            cur = db.execute(
                "INSERT OR IGNORE INTO tree_nodes (session, parent, rule, issue, "
                "spawn_parent, auto_parent, auto_rule, data, placed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (session, parent, rule, issue, spawn_parent, parent, rule,
                 _dump(data), now))
            return cur.rowcount > 0

    def move(self, session: str, parent: str, *, now: float) -> bool:
        """A person's move: the row keeps what the rules had decided in
        ``auto_parent``/``auto_rule``. ``False`` when the session has no row."""
        with self._db.write() as db:
            cur = db.execute(
                "UPDATE tree_nodes SET parent = ?, rule = 'user', moved_at = ? "
                "WHERE session = ?", (parent, now, session))
            return cur.rowcount > 0

    def tree_groups(self) -> List[Dict[str, Any]]:
        with self._db.use() as db:
            return [_row(r) for r in db.execute(
                "SELECT * FROM tree_groups ORDER BY created_at, id")]

    def tree_group(self, group_id: str) -> Optional[Dict[str, Any]]:
        with self._db.use() as db:
            return _row(db.execute(
                "SELECT * FROM tree_groups WHERE id = ?", (group_id,)).fetchone())

    def new_group(self, kind: str, label: str, *, created_by: str, now: float,
                  seed: str = "", parent: Optional[str] = "") -> str:
        """A stored group with the next id of its kind: ``g:<kind>:<n>``."""
        with self._db.write() as db:
            n = db.execute(
                "SELECT COUNT(*) + 1 FROM tree_groups WHERE kind = ?", (kind,)).fetchone()[0]
            while db.execute("SELECT 1 FROM tree_groups WHERE id = ?",
                             (f"g:{kind}:{n}",)).fetchone():
                n += 1
            group_id = f"g:{kind}:{n}"
            db.execute(
                "INSERT INTO tree_groups (id, kind, label, parent, created_by, seed, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (group_id, kind, label, parent, created_by, seed, now, now))
            return group_id

    def set_group(self, group_id: str, *, now: float, kind: str = "issue",
                  parent: Optional[str] = None, label: Optional[str] = None) -> None:
        """Change a stored group's parent or label; a derived group (an issue
        group) gets its row here, which then carries the person's move."""
        with self._db.write() as db:
            db.execute(
                "INSERT OR IGNORE INTO tree_groups (id, kind, label, parent, created_by, "
                "created_at, updated_at) VALUES (?, ?, '', NULL, 'user', ?, ?)",
                (group_id, kind, now, now))
            if parent is not None:
                db.execute("UPDATE tree_groups SET parent = ?, updated_at = ? WHERE id = ?",
                           (parent, now, group_id))
            if label is not None:
                db.execute("UPDATE tree_groups SET label = ?, updated_at = ? WHERE id = ?",
                           (label, now, group_id))

    def state(self, key: str, default: Any = None) -> Any:
        with self._db.use() as db:
            row = db.execute("SELECT value FROM tree_state WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row[0])
        except ValueError:
            return default

    def set_state(self, key: str, value: Any, now: float) -> None:
        with self._db.write() as db:
            db.execute(
                "INSERT INTO tree_state (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value, "
                "updated_at = excluded.updated_at",
                (key, json.dumps(value, ensure_ascii=False), now))

    # spend and budget ----------------------------------------------------- #
    def add_spend(self, kind: str, tokens: int, *, now: float, session: str = "",
                  estimated: bool = False, usage: Any = None) -> None:
        """One answered call's tokens. ``usage`` is the provider's object as
        it came: what it says about the prompt cache (:func:`cache_of`) is
        filed beside the total, NULL where it says nothing. Rows older than
        :data:`SPEND_KEEP` are dropped on the way."""
        prompt_tokens, cached_tokens = cache_of(usage)
        with self._db.write() as db:
            db.execute(
                "INSERT INTO spend (at, kind, session, tokens, estimated, "
                "prompt_tokens, cached_tokens) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (now, kind, session, max(0, int(tokens)), 1 if estimated else 0,
                 prompt_tokens, cached_tokens))
            db.execute("DELETE FROM spend WHERE at < ?", (now - SPEND_KEEP,))

    def spend_since(self, since: float) -> Dict[str, Any]:
        """Tokens and calls filed at or after ``since``, in all and by kind."""
        with self._db.use() as db:
            rows = db.execute(
                "SELECT kind, COUNT(*), COALESCE(SUM(tokens), 0), "
                "COALESCE(SUM(estimated), 0) FROM spend WHERE at >= ? GROUP BY kind",
                (since,)).fetchall()
        by_kind = {str(r[0]): {"calls": int(r[1]), "tokens": int(r[2]),
                               "estimated_calls": int(r[3])} for r in rows}
        return {"tokens": sum(k["tokens"] for k in by_kind.values()),
                "calls": sum(k["calls"] for k in by_kind.values()),
                "by_kind": by_kind}

    def cache_since(self, since: float) -> Dict[str, Any]:
        """What the calls filed at or after ``since`` read from the provider's
        prompt cache, in all and by kind. Only a call whose ``usage`` named
        both its prompt tokens and its cached tokens is counted
        (``reported_calls``); ``hit_ratio`` is cached over prompt tokens of
        those calls, and ``None`` when there is none: not known, which is
        not 0."""
        with self._db.use() as db:
            rows = db.execute(
                "SELECT kind, COUNT(*), "
                "SUM(CASE WHEN prompt_tokens IS NOT NULL AND cached_tokens IS NOT NULL "
                "THEN 1 ELSE 0 END), "
                "COALESCE(SUM(CASE WHEN cached_tokens IS NOT NULL THEN prompt_tokens END), 0), "
                "COALESCE(SUM(CASE WHEN prompt_tokens IS NOT NULL THEN cached_tokens END), 0) "
                "FROM spend WHERE at >= ? GROUP BY kind", (since,)).fetchall()

        def entry(calls: int, reported: int, prompt: int, cached: int) -> Dict[str, Any]:
            return {"calls": calls, "reported_calls": reported,
                    "prompt_tokens": prompt if reported else None,
                    "cached_tokens": cached if reported else None,
                    "hit_ratio": (cached / prompt) if reported and prompt else None}

        by_kind = {str(r[0]): entry(int(r[1]), int(r[2] or 0), int(r[3]), int(r[4]))
                   for r in rows}
        total = entry(sum(k["calls"] for k in by_kind.values()),
                      sum(k["reported_calls"] for k in by_kind.values()),
                      sum(k["prompt_tokens"] or 0 for k in by_kind.values()),
                      sum(k["cached_tokens"] or 0 for k in by_kind.values()))
        return {**total, "by_kind": by_kind}

    def budget(self, cfg: Dict[str, Any], now: Optional[float] = None) -> Dict[str, Any]:
        """Where the rolling budget stands: the limits, what the last
        :data:`BUDGET_WINDOW` seconds used, and which calls may still be
        made. ``jev_exceeded`` stops the Jev judgments, ``exceeded`` the
        summaries; with no limit neither is ever set."""
        pol = budget_policy(cfg)
        now = time.time() if now is None else now
        used = self.spend_since(now - BUDGET_WINDOW)
        limit = pol["budget_tokens"]
        jev_limit = int(limit * pol["budget_jev_share"])
        return {
            "limit_tokens": limit, "jev_limit_tokens": jev_limit,
            "jev_share": pol["budget_jev_share"], "window": BUDGET_WINDOW,
            "used_tokens": used["tokens"], "calls": used["calls"],
            "by_kind": used["by_kind"],
            "exceeded": bool(limit) and used["tokens"] >= limit,
            "jev_exceeded": bool(limit) and used["tokens"] >= jev_limit,
            "cache": self.cache_since(now - BUDGET_WINDOW),
        }

    def has_opener(self, session: str, opener: str) -> bool:
        """Whether an exchange with that opener is on file for the session."""
        with self._db.use() as db:
            return db.execute(
                "SELECT 1 FROM exchanges WHERE session = ? AND opener = ? LIMIT 1",
                (session, opener)).fetchone() is not None

    def states(self, prefix: str) -> Dict[str, Any]:
        """Every ``tree_state`` value whose key starts with ``prefix``, by the
        rest of the key, oldest write first."""
        with self._db.use() as db:
            rows = db.execute(
                "SELECT key, value FROM tree_state WHERE substr(key, 1, ?) = ? "
                "ORDER BY updated_at, key", (len(prefix), prefix)).fetchall()
        out: Dict[str, Any] = {}
        for key, value in rows:
            try:
                out[str(key)[len(prefix):]] = json.loads(value)
            except ValueError:
                out[str(key)[len(prefix):]] = None
        return out

    def delete_state(self, key: str) -> None:
        with self._db.write() as db:
            db.execute("DELETE FROM tree_state WHERE key = ?", (key,))

    # touches -------------------------------------------------------------- #
    @_tells(_filed)
    def add_touch(self, session: str, kind: str, ref: str, at: float, *,
                  now: float, focus: bool = True) -> Optional[int]:
        """File one touch; ``None`` when ``(session, kind, ref)`` is on file."""
        with self._db.write() as db:
            cur = db.execute(
                "INSERT OR IGNORE INTO touches (session, kind, ref, at, focus, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (session, kind, str(ref), float(at), 1 if focus else 0, now))
            return int(cur.lastrowid) if cur.rowcount > 0 else None

    @_tells(_filed)
    def add_touches(self, rows: Sequence[Tuple[str, str, str, float, bool]], *,
                    now: float) -> int:
        """File several touches ``(session, kind, ref, at, focus)`` in one
        transaction; returns how many were new. The pass that reads every
        session record files two stamps a session, and one transaction a
        stamp is what made that pass slow on thousands of records."""
        if not rows:
            return 0
        with self._db.write() as db:
            before = db.total_changes
            db.executemany(
                "INSERT OR IGNORE INTO touches (session, kind, ref, at, focus, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [(session, kind, str(ref), float(at), 1 if focus else 0, now)
                 for session, kind, ref, at, focus in rows])
            return int(db.total_changes - before)

    def touch_counts(self, since: float) -> Dict[str, int]:
        """How many touches each session has at or after ``since``."""
        with self._db.use() as db:
            rows = db.execute(
                "SELECT session, COUNT(*) AS n FROM touches WHERE at >= ? "
                "GROUP BY session", (float(since),)).fetchall()
        return {r["session"]: int(r["n"]) for r in rows}

    def summary_failures(self) -> Dict[str, Dict[str, Any]]:
        """Each session whose latest summary attempt (a segment's or the
        cumulative one) was not usable: ``{session: {error, at, stage}}``.
        A session whose latest attempt of both kinds was usable is absent."""
        out: Dict[str, Dict[str, Any]] = {}
        with self._db.use() as db:
            for stage, table in (("segment", "segment_summaries"),
                                 ("session", "session_summaries")):
                rows = db.execute(
                    f"SELECT t.session, t.ok, t.error, t.created_at FROM {table} t "
                    f"JOIN (SELECT session, MAX(id) AS id FROM {table} GROUP BY session) m "
                    "ON m.id = t.id WHERE t.ok = 0").fetchall()
                for r in rows:
                    known = out.get(r["session"])
                    if known is None or float(r["created_at"]) > known["at"]:
                        out[r["session"]] = {"error": r["error"] or "",
                                             "at": float(r["created_at"]), "stage": stage}
        return out

    def touches_after(self, touch_id: int) -> List[Dict[str, Any]]:
        """Touches filed after ``touch_id``, in the order they happened."""
        with self._db.use() as db:
            return [_row(r) for r in db.execute(
                "SELECT * FROM touches WHERE id > ? ORDER BY at, id", (int(touch_id),))]

    def touches(self, session: str, limit: int = 50) -> List[Dict[str, Any]]:
        with self._db.use() as db:
            return [_row(r) for r in db.execute(
                "SELECT * FROM touches WHERE session = ? ORDER BY at DESC, id DESC LIMIT ?",
                (session, max(1, int(limit))))]

    def last_touches(self) -> Dict[str, Dict[str, Any]]:
        """Each session's latest touch: ``{session: {at, kind}}``."""
        with self._db.use() as db:
            rows = db.execute(
                "SELECT t.session, t.at, t.kind FROM touches t JOIN (SELECT session, "
                "MAX(at) AS at FROM touches GROUP BY session) m "
                "ON m.session = t.session AND m.at = t.at ORDER BY t.id").fetchall()
        return {r["session"]: {"at": r["at"], "kind": r["kind"]} for r in rows}

    def exchanges_after(self, exchange_id: int) -> List[Dict[str, Any]]:
        with self._db.use() as db:
            return [_row(r) for r in db.execute(
                "SELECT id, session, ts_start, opener, family, senders, created_at "
                "FROM exchanges WHERE id > ? ORDER BY id", (int(exchange_id),))]

    def events_updated_since(self, since: float) -> List[Dict[str, Any]]:
        with self._db.use() as db:
            return [_row(r) for r in db.execute(
                "SELECT * FROM events WHERE updated_at >= ? ORDER BY updated_at, id",
                (float(since),))]

    # the stack ------------------------------------------------------------ #
    def stack(self) -> List[Dict[str, Any]]:
        """The entries on the stack, the place left last first."""
        with self._db.use() as db:
            return [_row(r) for r in db.execute(
                "SELECT * FROM stack_entries WHERE removed_at IS NULL "
                "ORDER BY stopped_at DESC, id DESC")]

    def stack_entry(self, session: str) -> Optional[Dict[str, Any]]:
        with self._db.use() as db:
            return _row(db.execute(
                "SELECT * FROM stack_entries WHERE session = ? AND removed_at IS NULL "
                "ORDER BY id DESC LIMIT 1", (session,)).fetchone())

    def stack_history(self, session: Optional[str] = None,
                      limit: int = 50) -> List[Dict[str, Any]]:
        """Entries that left the stack, the latest removal first."""
        sql, args = "SELECT * FROM stack_entries WHERE removed_at IS NOT NULL", []
        if session:
            sql += " AND session = ?"
            args.append(session)
        with self._db.use() as db:
            return [_row(r) for r in db.execute(
                sql + " ORDER BY removed_at DESC, id DESC LIMIT ?",
                (*args, max(1, int(limit))))]

    def last_stop(self, session: str) -> Optional[float]:
        """The latest ``stopped_at`` any entry of the session has had."""
        with self._db.use() as db:
            return db.execute("SELECT MAX(stopped_at) FROM stack_entries WHERE session = ?",
                              (session,)).fetchone()[0]

    def push_stack(self, session: str, stopped_at: float, *, now: float,
                   left_for: str = "", gist: str = "", gist_source: str = "",
                   waiting: Optional[list] = None) -> int:
        """Put the session on the stack, or refresh the entry it has."""
        with self._db.write() as db:
            old = db.execute(
                "SELECT id FROM stack_entries WHERE session = ? AND removed_at IS NULL",
                (session,)).fetchone()
            if old is not None:
                db.execute(
                    "UPDATE stack_entries SET stopped_at = MAX(stopped_at, ?), left_for = ?, "
                    "gist = ?, gist_source = ?, waiting = ? WHERE id = ?",
                    (stopped_at, left_for, gist, gist_source,
                     json.dumps(waiting or [], ensure_ascii=False), old["id"]))
                return int(old["id"])
            cur = db.execute(
                "INSERT INTO stack_entries (session, stopped_at, left_for, gist, "
                "gist_source, waiting, pushed_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (session, stopped_at, left_for, gist, gist_source,
                 json.dumps(waiting or [], ensure_ascii=False), now))
            return int(cur.lastrowid)

    def set_stack_stop(self, entry_id: int, stopped_at: float) -> None:
        with self._db.write() as db:
            db.execute("UPDATE stack_entries SET stopped_at = MAX(stopped_at, ?) WHERE id = ?",
                       (stopped_at, int(entry_id)))

    def remove_stack(self, entry_id: int, removed_by: str, now: float) -> bool:
        with self._db.write() as db:
            cur = db.execute(
                "UPDATE stack_entries SET removed_at = ?, removed_by = ? "
                "WHERE id = ? AND removed_at IS NULL", (now, removed_by, int(entry_id)))
            return cur.rowcount > 0

    # reads the tree view batches ------------------------------------------ #
    def session_summaries(self) -> Dict[str, Dict[str, Any]]:
        """Every session's current cumulative summary, by session."""
        with self._db.use() as db:
            rows = db.execute(
                "SELECT s.* FROM session_summaries s JOIN (SELECT session, MAX(revision) "
                "AS revision FROM session_summaries WHERE ok = 1 GROUP BY session) m "
                "ON m.session = s.session AND m.revision = s.revision").fetchall()
        return {r["session"]: _row(r) for r in rows}

    def unanswered_by_session(self) -> Dict[str, List[Dict[str, Any]]]:
        marks = ", ".join("?" for _ in UNANSWERED)
        out: Dict[str, List[Dict[str, Any]]] = {}
        with self._db.use() as db:
            for r in db.execute(
                    "SELECT * FROM events WHERE needs_answer = 1 "
                    f"AND status IN ({marks}) ORDER BY ts, id", UNANSWERED):
                out.setdefault(r["session"], []).append(_row(r))
        return out

    def latest_titles(self) -> Dict[str, str]:
        """The title of each session's latest summarized segment."""
        with self._db.use() as db:
            rows = db.execute(
                "SELECT m.session, m.title FROM segment_summaries m JOIN (SELECT session, "
                "MAX(id) AS id FROM segment_summaries WHERE ok = 1 GROUP BY session) x "
                "ON x.id = m.id").fetchall()
        return {r["session"]: r["title"] for r in rows}

    def last_exchange(self, session: str) -> Optional[Dict[str, Any]]:
        with self._db.use() as db:
            return _row(db.execute(
                "SELECT * FROM exchanges WHERE session = ? AND noise = 0 "
                "ORDER BY id DESC LIMIT 1", (session,)).fetchone())

    # group summaries ------------------------------------------------------ #
    def add_bundle_summary(self, view: str, node: str, members: list, *, fmt: int,
                           ok: bool, now: float, title: str = "", body: str = "",
                           fields: Optional[dict] = None, provider: str = "",
                           model: str = "", usage: Optional[dict] = None,
                           error: str = "") -> int:
        with self._db.write() as db:
            cur = db.execute(
                "INSERT INTO bundle_summaries (view, node, members, format, title, body, "
                "fields, provider, model, usage, ok, error, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (view, node, json.dumps(members, ensure_ascii=False), fmt, title, body,
                 _dump(fields), provider, model, _dump(usage), 1 if ok else 0, error, now))
            return int(cur.lastrowid)

    def bundle_summaries(self, view: str) -> Dict[str, Dict[str, Any]]:
        """Each group's latest usable summary in ``view``, by node id."""
        with self._db.use() as db:
            rows = db.execute(
                "SELECT b.* FROM bundle_summaries b JOIN (SELECT node, MAX(id) AS id "
                "FROM bundle_summaries WHERE view = ? AND ok = 1 GROUP BY node) x "
                "ON x.id = b.id", (view,)).fetchall()
        return {r["node"]: _row(r) for r in rows}

    def bundle_attempts(self, view: str) -> Dict[str, float]:
        """When each group's summary was last tried in ``view`` (failures too)."""
        with self._db.use() as db:
            rows = db.execute(
                "SELECT node, MAX(created_at) AS at FROM bundle_summaries "
                "WHERE view = ? GROUP BY node", (view,)).fetchall()
        return {r["node"]: r["at"] for r in rows}
