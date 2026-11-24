"""The attention event log (claunch-5cijd.11): where the person looked, in order.

``<daemon dir>/attention.sqlite`` sits next to the context summarizer's
ledger (``ctxsum.sqlite``) and holds one table, ``events``, that is only ever
appended to: a trigger refuses ``UPDATE`` and ``DELETE``. A row is
``{at, kind, session, pane, ref, refs, src}``:

``at``
    epoch seconds the thing happened (the dashboard's clock for its events,
    the source record's for a merged one).
``kind``
    one of :data:`ATTN_KINDS` -- ``docs/context-summary.md`` 「주의 사건 로그」
    carries the same table.
``session`` / ``pane`` / ``ref``
    the session it concerns (may be empty), the part of the screen or the
    source it came from, and the target's id as the sender named it.
``refs``
    the ids the daemon read off that target when it filed the row (the
    session's issue and parent); the dashboard never sends them.
``src``
    who reported it: ``dashboard``, ``terminal``, ``timeline`` or ``daemon``.

Three writers feed it. The dashboard posts its own events
(``POST /api/attention/events``); the terminal input path files one row per
burst of typing (:func:`note_terminal_input`); a pass every
:data:`MERGE_POLL` seconds copies session start/end from the session records
and the person's answers from the decision timeline's ledger. Those two
sources are only read. ``GET /api/attention/events`` returns a time range in
order.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from aiohttp import web

from .. import sqlite_shared
from . import ledger_push, paths

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1

#: Every event kind: ``kind -> (src, what it records)``. The one place in code
#: the kinds are listed; ``docs/context-summary.md`` 「주의 사건 로그」 has the
#: same table and ``tests/test_attention_log.py`` holds the two equal.
ATTN_KINDS: Dict[str, Tuple[str, str]] = {
    "session.open": ("dashboard", "세션 페이지(카드 상세)를 열었다"),
    "session.focus": ("dashboard", "열려 있던 세션 페이지의 터미널에 포커스가 들어왔다"),
    "tile.focus": ("dashboard", "canvas 타일에 키보드 포커스가 들어왔다"),
    "tile.click": ("dashboard", "canvas 타일을 눌렀다"),
    "tile.maximize": ("dashboard", "canvas 타일을 최대화했다"),
    "panel.open": ("dashboard", "패널(thread·QA·plan·run 등)을 열었다"),
    "panel.focus": ("dashboard", "열려 있던 패널에 포커스가 들어왔다"),
    "notice.click": ("dashboard", "알림 카드를 눌렀다"),
    "notice.dismiss": ("dashboard", "알림 카드를 닫았다"),
    "terminal.input": ("terminal", "세션 터미널에 사람이 입력했다(입력 묶음 하나에 한 행)"),
    "respond": ("timeline", "사람이 게이트·QA·thread·승인 요청에 답했다"),
    "session.spawn": ("daemon", "세션이 시작됐다"),
    "session.exit": ("daemon", "세션이 끝났다"),
}
#: The sources a row may name.
SOURCES = ("dashboard", "terminal", "timeline", "daemon")
#: The kinds the dashboard may post; the others are the daemon's own.
DASHBOARD_KINDS = tuple(k for k, (src, _) in ATTN_KINDS.items() if src == "dashboard")

#: Seconds within which a repeat of the same ``(kind, session, pane, ref)`` is
#: dropped. The dashboard debounces too; this holds when two tabs are open.
DEBOUNCE = 2.0
#: Seconds of typing that count as one ``terminal.input`` row per session.
INPUT_BURST = 60.0
#: Seconds between merge passes (session start/end, timeline answers).
MERGE_POLL = 30.0
#: The most rows one ``GET`` returns.
MAX_LIMIT = 5000
#: The most events one ``POST`` may carry.
MAX_POST = 100
#: Longest ``session``/``pane``/``ref`` text kept.
MAX_TEXT = 300

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  id         INTEGER PRIMARY KEY,
  at         REAL NOT NULL,
  kind       TEXT NOT NULL,
  session    TEXT NOT NULL DEFAULT '',
  pane       TEXT NOT NULL DEFAULT '',
  ref        TEXT NOT NULL DEFAULT '',
  refs       TEXT NOT NULL DEFAULT '[]',
  src        TEXT NOT NULL,
  key        TEXT UNIQUE,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS events_at ON events (at, id);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'attention events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'attention events are append-only'); END;
"""


class LogError(Exception):
    """The log file cannot be used, or a request is malformed."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def log_path() -> Path:
    return paths.daemon_dir() / "attention.sqlite"


def _text(value: Any) -> str:
    return "" if value is None else str(value)[:MAX_TEXT]


class AttentionLog:
    """The file, opened once. ``append`` is the only write."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path is not None else log_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite_shared.SharedConnection(
            self.path, row_factory=sqlite3.Row, pragmas=sqlite_shared.WAL_PRAGMAS)
        with self._db.use() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise LogError(f"{self.path} has schema version {version}; "
                               f"this claunch knows {SCHEMA_VERSION}", 500)
            db.executescript(_SCHEMA)
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def close(self) -> None:
        self._db.close()

    def append(self, rows: Iterable[Dict[str, Any]], *, now: Optional[float] = None) -> int:
        """File rows; a row whose ``key`` is on file is skipped (a merge pass
        that reads the same source record twice). Returns how many were new."""
        now = time.time() if now is None else float(now)
        values = []
        for r in rows:
            kind = r["kind"]
            if kind not in ATTN_KINDS:
                raise LogError(f"unknown kind {kind!r}")
            src = r.get("src") or ATTN_KINDS[kind][0]
            if src not in SOURCES:
                raise LogError(f"unknown src {src!r}")
            values.append((float(r["at"]), kind, _text(r.get("session")),
                           _text(r.get("pane")), _text(r.get("ref")),
                           json.dumps(list(r.get("refs") or []), ensure_ascii=False),
                           src, r.get("key"), now))
        if not values:
            return 0
        with self._db.write() as db:
            before = db.total_changes
            db.executemany(
                "INSERT OR IGNORE INTO events "
                "(at, kind, session, pane, ref, refs, src, key, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", values)
            added = int(db.total_changes - before)
        if added:
            ledger_push.bump("events")
        return added

    def range(self, since: float, until: Optional[float] = None, *,
              kinds: Optional[Iterable[str]] = None, session: Optional[str] = None,
              limit: int = 1000) -> List[Dict[str, Any]]:
        """Rows with ``since <= at < until``, oldest first."""
        sql = "SELECT id, at, kind, session, pane, ref, refs, src FROM events WHERE at >= ?"
        args: List[Any] = [float(since)]
        if until is not None:
            sql += " AND at < ?"
            args.append(float(until))
        kinds = [k for k in (kinds or []) if k]
        if kinds:
            sql += f" AND kind IN ({','.join('?' * len(kinds))})"
            args.extend(kinds)
        if session:
            sql += " AND session = ?"
            args.append(session)
        sql += " ORDER BY at, id LIMIT ?"
        args.append(max(1, min(int(limit), MAX_LIMIT)))
        with self._db.use() as db:
            rows = db.execute(sql, args).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["refs"] = json.loads(item["refs"] or "[]")
            out.append(item)
        return out

    def counts(self, since: float, until: Optional[float] = None) -> Dict[str, int]:
        """Rows per kind in the range (the measurement the issue asks for)."""
        sql = "SELECT kind, COUNT(*) AS n FROM events WHERE at >= ?"
        args: List[Any] = [float(since)]
        if until is not None:
            sql += " AND at < ?"
            args.append(float(until))
        with self._db.use() as db:
            rows = db.execute(sql + " GROUP BY kind", args).fetchall()
        return {r["kind"]: int(r["n"]) for r in rows}


# --------------------------------------------------------------------------- #
# the service: debounce, refs, the merge pass
# --------------------------------------------------------------------------- #
def iso_epoch(value: Any) -> Optional[float]:
    from .ctxsum_events import to_epoch
    return to_epoch(value)


def _session_refs(info: Optional[Dict[str, Any]]) -> List[str]:
    if not info:
        return []
    out = []
    if info.get("issue"):
        out.append(f"issue:{info['issue']}")
    if info.get("parent"):
        out.append(f"parent:{info['parent']}")
    return out


def timeline_ledger_path() -> Path:
    """The decision timeline's ledger (``timeline/service.ledger_path``),
    named here without creating its directory: the merge only reads it."""
    return paths.daemon_dir() / "timeline" / "ledger.sqlite3"


class Attention:
    """What the routes, the terminal input path and the merge pass share."""

    def __init__(self, log_: AttentionLog, *,
                 sessions: Callable[[], Dict[str, Dict[str, Any]]] = lambda: {},
                 timeline_path: Optional[Callable[[], Path]] = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.log = log_
        self.sessions = sessions
        self.timeline_path = timeline_path or timeline_ledger_path
        self.clock = clock
        self._lock = threading.Lock()
        self._last: Dict[Tuple[str, str, str, str], float] = {}
        self._typed: Dict[str, float] = {}
        self._life: set = set()
        self._timeline_cursor = ""

    def _fresh(self, key: Tuple[str, str, str, str], at: float, window: float) -> bool:
        with self._lock:
            last = self._last.get(key)
            if last is not None and 0 <= at - last < window:
                return False
            self._last[key] = at
            if len(self._last) > 4096:          # forget the oldest half
                for k, _ in sorted(self._last.items(), key=lambda kv: kv[1])[:2048]:
                    del self._last[k]
            return True

    def post(self, events: List[Dict[str, Any]]) -> Dict[str, Any]:
        """The dashboard's events: validated, debounced, ``refs`` filled."""
        if not isinstance(events, list) or not events:
            raise LogError("'events' must be a non-empty list")
        if len(events) > MAX_POST:
            raise LogError(f"at most {MAX_POST} events per request")
        now = self.clock()
        infos = None
        rows, dropped = [], 0
        for e in events:
            if not isinstance(e, dict):
                raise LogError("each event must be an object")
            kind = e.get("kind")
            if kind not in DASHBOARD_KINDS:
                raise LogError(f"'kind' must be one of {', '.join(DASHBOARD_KINDS)}")
            at = e.get("at", now)
            if isinstance(at, bool) or not isinstance(at, (int, float)):
                raise LogError("'at' must be epoch seconds")
            # A clock far off the daemon's would place the row out of order.
            at = float(at) if abs(float(at) - now) < 3600 else now
            session, pane, ref = _text(e.get("session")), _text(e.get("pane")), _text(e.get("ref"))
            if "refs" in e:
                raise LogError("'refs' is filled by the daemon; send 'ref' only")
            if not self._fresh((kind, session, pane, ref), at, DEBOUNCE):
                dropped += 1
                continue
            if infos is None:
                infos = self.sessions()
            rows.append({"at": at, "kind": kind, "session": session, "pane": pane,
                         "ref": ref, "refs": _session_refs(infos.get(session)),
                         "src": "dashboard"})
        added = self.log.append(rows, now=now)
        return {"added": added, "debounced": dropped}

    def note_terminal_input(self, session: str, at: Optional[float] = None) -> bool:
        """One row per burst of a person's typing in ``session``: the first
        key after :data:`INPUT_BURST` seconds of quiet. True when filed."""
        at = self.clock() if at is None else float(at)
        with self._lock:
            last = self._typed.get(session)
            self._typed[session] = at
            if last is not None and 0 <= at - last < INPUT_BURST:
                return False
        info = self.sessions().get(session)
        try:
            self.log.append([{"at": at, "kind": "terminal.input", "session": session,
                              "pane": "terminal", "ref": f"s:{session}",
                              "refs": _session_refs(info), "src": "terminal"}])
        except (sqlite3.Error, LogError):
            log.exception("attention: terminal input row for %s not filed", session)
            return False
        return True

    # merge ----------------------------------------------------------------- #
    def merge_life(self, infos: Dict[str, Dict[str, Any]]) -> int:
        """Session start/end rows from the session records' stamps."""
        rows = []
        for name, info in infos.items():
            for kind, stamp in (("session.spawn", info.get("created_at")),
                                ("session.exit", info.get("exited_at"))):
                at = iso_epoch(stamp)
                if at is None:
                    continue
                key = f"life:{name}:{kind}:{stamp}"
                if key in self._life:
                    continue
                self._life.add(key)
                rows.append({"at": at, "kind": kind, "session": name, "pane": "session",
                             "ref": f"s:{name}", "refs": _session_refs(info),
                             "src": "daemon", "key": key})
        return self.log.append(rows) if rows else 0

    def merge_timeline(self, infos: Dict[str, Dict[str, Any]]) -> int:
        """The person's answers from the decision timeline's ledger: each
        decision closed with evidence the person closed it (``state =
        'user'``), at its close time, with the closer it records. The ledger
        is opened read-only; a daemon whose timeline never ran has none."""
        path = self.timeline_path()
        if not path.is_file():
            return 0
        try:
            db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        except sqlite3.Error:
            return 0
        try:
            db.row_factory = sqlite3.Row
            got = db.execute(
                "SELECT key, source, session, t_close, closer, updated FROM events "
                "WHERE kind = 'decision' AND state = 'user' AND t_close IS NOT NULL "
                "AND updated > ? ORDER BY updated", (self._timeline_cursor,)).fetchall()
        except sqlite3.Error:
            return 0
        finally:
            db.close()
        rows = []
        for r in got:
            self._timeline_cursor = max(self._timeline_cursor, r["updated"] or "")
            at = iso_epoch(r["t_close"])
            if at is None:
                continue
            refs = _session_refs(infos.get(r["session"]))
            if r["closer"]:
                refs.append(f"by:{r['closer']}")
            rows.append({"at": at, "kind": "respond", "session": r["session"] or "",
                         "pane": r["source"] or "", "ref": r["key"], "refs": refs,
                         "src": "timeline", "key": f"tl:{r['key']}"})
        return self.log.append(rows) if rows else 0

    def merge(self) -> Dict[str, int]:
        infos = self.sessions()
        return {"life": self.merge_life(infos), "respond": self.merge_timeline(infos)}


# --------------------------------------------------------------------------- #
# the terminal input hook
# --------------------------------------------------------------------------- #
_SERVICE: Optional[Attention] = None


def note_terminal_input(session: str) -> None:
    """Called by the session's input path on a person's keystroke. Does
    nothing when no daemon installed the log (tests, the CLI)."""
    service = _SERVICE
    if service is None or not session:
        return
    try:
        service.note_terminal_input(session)
    except Exception:  # noqa: BLE001 - never break typing over a log row
        log.exception("attention: terminal input hook failed")


# --------------------------------------------------------------------------- #
# routes
# --------------------------------------------------------------------------- #
def _error(message: str, status: int = 400) -> web.Response:
    return web.json_response({"error": message}, status=status)


def _num(raw: Optional[str], name: str) -> Optional[float]:
    if raw is None or raw == "":
        return None
    try:
        return float(raw)
    except ValueError:
        from .ctxsum_events import to_epoch
        value = to_epoch(raw)
        if value is None:
            raise LogError(f"'{name}' must be epoch seconds or ISO 8601")
        return value


async def h_get(request: web.Request) -> web.Response:
    service: Attention = request.app["attention"]
    q = request.query
    try:
        since = _num(q.get("since"), "since")
        until = _num(q.get("until"), "until")
        if since is None:
            raise LogError("'since' is required")
        limit = int(q.get("limit") or 1000)
    except (LogError, ValueError) as exc:
        return _error(str(exc))
    kinds = [k for k in (q.get("kind") or "").split(",") if k]
    unknown = [k for k in kinds if k not in ATTN_KINDS]
    if unknown:
        return _error(f"unknown kind {unknown[0]!r}")
    rows = await asyncio.to_thread(service.log.range, since, until, kinds=kinds,
                                   session=q.get("session") or None, limit=limit)
    return web.json_response({"since": since, "until": until, "events": rows,
                              "truncated": len(rows) >= max(1, min(limit, MAX_LIMIT))})


async def h_post(request: web.Request) -> web.Response:
    service: Attention = request.app["attention"]
    try:
        body = await request.json() if request.can_read_body else None
    except (ValueError, UnicodeError):
        body = None
    if not isinstance(body, dict):
        return _error("body must be a JSON object with 'events'")
    try:
        out = await asyncio.to_thread(service.post, body.get("events"))
    except LogError as exc:
        return _error(str(exc), exc.status)
    return web.json_response(out)


async def h_kinds(request: web.Request) -> web.Response:
    return web.json_response({"kinds": [
        {"kind": k, "src": src, "what": what} for k, (src, what) in ATTN_KINDS.items()]})


def install(app, *, path: Optional[Path] = None) -> Attention:
    """Routes, the terminal hook and the merge pass. Needs ``app["manager"]``."""
    def sessions() -> Dict[str, Dict[str, Any]]:
        from .ctxsum_tree import session_info
        out = {}
        for s in app["manager"].list():
            try:
                info = session_info(s)
            except Exception:  # noqa: BLE001 - a session mid-teardown
                continue
            info["exited_at"] = getattr(s, "exited_at", None)
            out[info["name"]] = info
        return out

    service = Attention(AttentionLog(path), sessions=sessions)
    app["attention"] = service
    app.router.add_get("/api/attention/events", h_get)
    app.router.add_post("/api/attention/events", h_post)
    app.router.add_get("/api/attention/kinds", h_kinds)
    task: Dict[str, asyncio.Task] = {}

    async def run() -> None:
        while True:
            try:
                await asyncio.to_thread(service.merge)
            except Exception:  # noqa: BLE001 - one bad pass must not stop the next
                log.exception("attention: merge pass failed")
            await asyncio.sleep(MERGE_POLL)

    async def _start(_app) -> None:
        global _SERVICE
        _SERVICE = service
        task["merge"] = asyncio.create_task(run())

    async def _stop(_app) -> None:
        global _SERVICE
        if _SERVICE is service:
            _SERVICE = None
        t = task.pop("merge", None)
        if t is not None:
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        service.log.close()

    app.on_startup.append(_start)
    app.on_shutdown.append(_stop)
    return service
