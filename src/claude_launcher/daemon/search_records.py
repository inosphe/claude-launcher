"""Durable source records shared by Observer and semantic search.

The SQLite archive survives the Observer's display retention limit. Source IDs
make repeated imports idempotent; updated reports retain their original ID.
"""
from __future__ import annotations

import collections
import hashlib
import json
import sqlite3
import threading
from contextlib import contextmanager
from . import paths

change_hooks = []

_mark_lock = threading.Lock()
_mark_last = 0
#: ``(mark, session name)`` for the latest stamps, oldest first, so a reader
#: holding a mark can ask which sessions were stamped after it
#: (:func:`marked_since`). Bounded: a reader that fell further behind than
#: this is told so and looks at every session.
MARK_LOG = 1 << 16
_mark_log = collections.deque(maxlen=MARK_LOG)


def next_mark(name: str) -> int:
    """A number no earlier call returned, for a record writer to stamp
    ``name``'s records with whenever it saves them (claunch-lrt95.8.2).

    The corpus pass keeps the stamps it wrote under and skips a session whose
    stamps are the same on the next pass. One process-wide counter, so a
    cache entry that is dropped and read back gets a stamp its earlier life
    never had, and a lock because the daemon runs free-threaded. The stamp is
    logged with the session's name, so the pass asks only the sessions
    stamped since its last pass (claunch-lrt95.23.1)."""
    global _mark_last
    with _mark_lock:
        _mark_last += 1
        _mark_log.append((_mark_last, name))
        return _mark_last


def marked_since(cursor: int):
    """``(names, last)``: the sessions stamped after mark ``cursor``, and the
    newest mark to pass as ``cursor`` next time. ``names`` is None when the
    log no longer reaches back to ``cursor``. Reads only the stamps taken
    since ``cursor``."""
    with _mark_lock:
        last = _mark_last
        if cursor >= last:
            return set(), last
        if not _mark_log or _mark_log[0][0] > cursor + 1:
            return None, last
        names = set()
        for mark, name in reversed(_mark_log):
            if mark <= cursor:
                break
            names.add(name)
        return names, last


@contextmanager
def database():
    path = paths.daemon_dir() / "search-records.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS records (session TEXT, id TEXT, at TEXT, payload TEXT, PRIMARY KEY(session,id))")
        _ensure_change_log(db)
        yield db
    finally:
        db.close()


#: Every insert and every real update of ``records`` appends its key here, by
#: trigger, so whatever writes the archive (this module, an older daemon's
#: code) is logged. The corpus pass reads the keys past its cursor instead of
#: every stored payload: 142,268 records and 103 MB fetched and hashed each
#: pass cost 1.7-3.2 s of CPU to find the 0-8 that moved (claunch-lrt95.8).
#: An upsert whose payload is unchanged updates nothing and logs nothing.
_CHANGE_LOG = (
    "CREATE TABLE IF NOT EXISTS record_changes "
    "(seq INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT, id TEXT)",
    "CREATE TRIGGER IF NOT EXISTS records_logged_insert AFTER INSERT ON records "
    "BEGIN INSERT INTO record_changes(session, id) VALUES (new.session, new.id); END",
    "CREATE TRIGGER IF NOT EXISTS records_logged_update AFTER UPDATE ON records "
    "BEGIN INSERT INTO record_changes(session, id) VALUES (new.session, new.id); END",
)


def _ensure_change_log(db):
    for statement in _CHANGE_LOG:
        db.execute(statement)


def changed_rows(since):
    """What moved in the archive since cursor ``since``, for a reader that
    keeps the rest from its last read.

    Answers ``(cursor, order, payloads, full, sort)``: ``cursor`` is the
    position to pass next time; ``order`` every record key ``(session, id)`` in
    :func:`raw_rows`' order; ``payloads`` ``{key: stored payload}`` for the
    records that changed after ``since`` -- or for every record when ``full``
    is true, which is the answer when ``since`` is None or the log no longer
    reaches back to it (trimmed by another reader, a replaced file); ``sort``
    ``{key: (at, rowid)}``, what ``order`` is sorted by, so a reader can place
    the records :func:`changes_since` names later without reading the order
    again. One read transaction, so the order, the payloads and the cursor
    describe one state.

    The log is trimmed up to the cursor afterwards: a second reader whose
    cursor falls behind the trim sees the gap and reads in full.
    """
    with database() as db:
        db.execute("BEGIN")
        row = db.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='record_changes'").fetchone()
        top = row[0] if row else 0
        full = since is None or since > top
        if not full:
            low = db.execute("SELECT min(seq) FROM record_changes").fetchone()[0]
            full = (low is None and top > since) or (low is not None and low > since + 1)
        if full:
            rows = db.execute(
                "SELECT session,id,at,rowid,payload FROM records ORDER BY at DESC,rowid DESC").fetchall()
            rows.reverse()
            order = [(name, rid) for name, rid, *_ in rows]
            sort = {(name, rid): (at, rowid) for name, rid, at, rowid, _ in rows}
            payloads = {(name, rid): payload for name, rid, _, _, payload in rows}
        else:
            rows = db.execute(
                "SELECT session,id,at,rowid FROM records ORDER BY at DESC,rowid DESC").fetchall()
            rows.reverse()
            order = [(name, rid) for name, rid, _, _ in rows]
            sort = {(name, rid): (at, rowid) for name, rid, at, rowid in rows}
            payloads = {}
            for name, rid in db.execute(
                    "SELECT DISTINCT session,id FROM record_changes WHERE seq > ?", (since,)).fetchall():
                hit = db.execute("SELECT payload FROM records WHERE session=? AND id=?",
                                 (name, rid)).fetchone()
                if hit is not None:
                    payloads[(name, rid)] = hit[0]
        db.execute("COMMIT")
        if top:
            db.execute("DELETE FROM record_changes WHERE seq <= ?", (top,))
            db.commit()
    return top, order, payloads, full, sort


def changes_since(since):
    """The records logged since cursor ``since``, without the archive's order.

    Answers ``(cursor, count, rows)``: ``count`` is how many records the
    archive holds and ``rows`` is ``[(session, id, at, rowid, payload)]`` for
    each record logged after ``since``. Answers None when the log no longer
    reaches back to ``since`` (``since`` is None, past the log's top, or
    trimmed by another reader) -- the caller reads in full then.

    :func:`changed_rows` reads every record key in order on every call: 0.16 s
    for 148,141 records when nothing moved (claunch-lrt95.23). A reader that
    keeps the order itself needs only what moved and the count, which tells it
    whether a record left without being logged. The log is trimmed up to the
    cursor afterwards, as :func:`changed_rows` does.
    """
    if since is None:
        return None
    with database() as db:
        db.execute("BEGIN")
        row = db.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='record_changes'").fetchone()
        top = row[0] if row else 0
        if since > top:
            db.execute("COMMIT")
            return None
        low = db.execute("SELECT min(seq) FROM record_changes").fetchone()[0]
        if (low is None and top > since) or (low is not None and low > since + 1):
            db.execute("COMMIT")
            return None
        count = db.execute("SELECT count(*) FROM records").fetchone()[0]
        rows = []
        for name, rid in db.execute(
                "SELECT DISTINCT session,id FROM record_changes WHERE seq > ?", (since,)).fetchall():
            hit = db.execute("SELECT at, rowid, payload FROM records WHERE session=? AND id=?",
                             (name, rid)).fetchone()
            if hit is not None:
                rows.append((name, rid, hit[0], hit[1], hit[2]))
        db.execute("COMMIT")
        if top > since:
            db.execute("DELETE FROM record_changes WHERE seq <= ?", (top,))
            db.commit()
    return top, count, rows


def remember(session, events, *, notify=True):
    return remember_many([(session, events)], notify=notify)


def remember_many(batch, *, notify=True):
    """Write several sessions' events in one connection and one transaction.

    ``batch`` is ``[(session, events), ...]``, applied in order, so a later
    entry for the same record wins exactly as a later :func:`remember` call
    would. The unified corpus writes every registered session on each pass --
    three calls per session, each opening the database, creating the table if
    missing and committing -- and on this machine that was hundreds of
    connections per pass (claunch-lol7h).

    ``notify=False`` leaves the change hooks alone. The corpus pass passes it
    for its own writes: it reads the records back later in the same pass, so
    they are already in what it returns, and the hook would only queue a
    second full pass to find them again. It also keeps this function callable
    from a worker thread, where the hook's ``enqueue`` has no running loop.
    Returns whether any row changed.
    """
    batch = [(session, events) for session, events in batch if events]
    if not batch:
        return False
    changed = False
    with database() as db:
        for session, events in batch:
            for event in events:
                payload = json.dumps(event, ensure_ascii=False, sort_keys=True)
                cursor = db.execute("INSERT INTO records VALUES (?,?,?,?) ON CONFLICT(session,id) DO UPDATE SET at=excluded.at,payload=excluded.payload WHERE records.payload != excluded.payload",
                                    (session, event["id"], event.get("at", ""), payload))
                changed |= bool(cursor.rowcount)
        db.commit()
    if changed and notify:
        run_change_hooks()
    return changed


def run_change_hooks() -> None:
    """Tell every registered hook the records changed.

    A caller that moved its write into a worker thread (``asyncio.to_thread``)
    runs this itself on the loop afterwards with ``notify=False``: the RAG
    hook asks for a corpus sync, and ``RagService.enqueue`` answers ``False``
    when the calling thread has no running loop, so a hook fired in the worker
    would be dropped without a word (claunch-0ephi.16).
    """
    for hook in list(change_hooks):
        hook()


#: The opening task is one record per session, not one per write: the id is
#: fixed so a task edited after creation replaces the old row instead of
#: leaving two records of the same session's job.
OPENING_TASK_ID = "opening-task"


def capture_task(session, task, at="", *, notify=True):
    """Archive a session's opening task so it outlives the registry entry.

    The task is already searchable while the session is registered, because
    the unified corpus reads it off the definition. That is exactly what ends
    when the session is cleared: the definition goes with it, and the opening
    task is the part a reader searches for by memory months later. Stored
    here it is kept beside the Observer records, which already survive that
    removal.

    The text is stored raw rather than as a JSON payload the way
    :func:`capture` stores structured snapshots -- embedding and the result
    excerpt both read this field, and JSON quoting would put escaped newlines
    in front of the reader.

    ``notify=False`` is for a caller that hands the write to a worker thread
    and runs :func:`run_change_hooks` itself on the loop afterwards -- the
    same split as :func:`remember_many` (claunch-0ephi.21).
    """
    event = task_event(task, at)
    if event is not None:
        remember(session, [event], notify=notify)
    return event


def task_event(task, at=""):
    """The record :func:`capture_task` stores, without storing it; None for
    an empty task. Split out so a caller batching many sessions' writes into
    one :func:`remember_many` builds the same row."""
    text = str(task or "").strip()
    if not text:
        return None
    return {"id": OPENING_TASK_ID, "kind": "opening-task", "origin": "record",
            "at": at or "", "text": text, "source": "opening-task", "needs_action": False}


def capture(session, kind, payload, at, *, notify=True):
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    event_id = kind + "-" + hashlib.sha256((session + at + text).encode()).hexdigest()[:24]
    event = {"id": event_id, "kind": kind, "origin": "record", "at": at,
             "text": text, "source": kind, "evidence": payload, "needs_action": False}
    remember(session, [event], notify=notify)
    return event


def rows(session=None, *, kinds=None, limit=None):
    return [{**json.loads(payload), "session": name}
            for name, payload in raw_rows(session, kinds=kinds, limit=limit)]


def raw_rows(session=None, *, kinds=None, limit=None):
    """:func:`rows` before decoding: ``(session, payload)`` pairs in the same
    order, the payload as stored. The unified corpus keys its per-record
    documents by a digest of the stored text, so an unchanged record is neither decoded
    nor chunked again on the next pass (claunch-1jy63.4)."""
    with database() as db:
        clauses, args = [], []
        if session is not None:
            clauses.append("session=?")
            args.append(session)
        if kinds:
            clauses.append("json_extract(payload,'$.kind') IN (" + ",".join("?" for _ in kinds) + ")")
            args.extend(kinds)
        sql = "SELECT session,payload FROM records"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY at DESC,rowid DESC"
        if limit is not None:
            sql += " LIMIT ?"
            args.append(limit)
        return list(reversed(db.execute(sql, args).fetchall()))


def find(session, event_id):
    with database() as db:
        row = db.execute("SELECT payload FROM records WHERE session=? AND id=?", (session, event_id)).fetchone()
    return json.loads(row[0]) if row else None


#: The record kind :func:`briefing_one_lines` reads. ``briefing.capture``
#: writes one row per composition, with the summariser's answer as the
#: evidence, so a session's rows are the history of the one-line it showed.
BRIEFING_KIND = "briefing"


def briefing_one_lines(names, cap=6):
    """Each named session's newest briefing one-lines, newest first.

    ``{session: (line, ...)}`` with at most ``cap`` distinct lines per
    session, empty/whitespace entries skipped, and the workspace's own
    rewriting of a repeat folded out (two rows written from the same phrasing
    would otherwise both ride the rail). A session with no briefing row is
    absent, not an empty tuple.

    Read here rather than off the live cache because the cache keeps only
    the last composition: the earlier ones are what makes a session still
    findable by the words it used to describe itself (claunch-pnwwn). The
    whole fleet is asked in one connection -- one query per name, against
    the ``(session, id)`` key -- and the caller batches its names, so this
    is a per-poll-at-most read of a few hundred rows, not per row.
    """
    found = {}
    wanted = [n for n in dict.fromkeys(names or []) if n]
    if not wanted:
        return found
    sql = (
        "SELECT json_extract(payload,'$.evidence.\"one-line-job-description\"') "
        "FROM records WHERE session=? AND id>=? AND id<? "
        "ORDER BY at DESC,rowid DESC"
    )
    with database() as db:
        for name in wanted:
            lines = []
            for (line,) in db.execute(sql, (name, BRIEFING_KIND + "-", BRIEFING_KIND + ".")):
                text = " ".join(str(line or "").split())
                if text and text not in lines:
                    lines.append(text)
                if len(lines) >= cap:
                    break
            if lines:
                found[name] = tuple(lines)
    return found


def kinds_present(pairs):
    """Which ``(session, kind)`` pairs already have a record.

    Asked one pair at a time through the ``(session, id)`` key: a record
    :func:`capture` wrote has the id ``<kind>-<hash>``, so the key narrows
    each lookup to that prefix and the payload is decoded only for the rows
    in it. :func:`import_current` used to answer this by reading every record
    and decoding every payload -- 20610 rows and 22 MB on this machine, 0.6 s
    of event loop on the first Observer snapshot after a daemon start
    (claunch-fh8u1).
    """
    found = set()
    with database() as db:
        for session, kind in dict.fromkeys(pairs):
            if db.execute("SELECT 1 FROM records WHERE session=? AND id>=? AND id<? AND json_extract(payload,'$.kind')=? LIMIT 1",
                          (session, kind + "-", kind + ".", kind)).fetchone():
                found.add((session, kind))
    return found


#: Whether :func:`import_current` already ran in this process. The import is a
#: one-time migration -- it asks whether each surviving briefing/checks pair
#: already has a record and writes the ones that do not -- so a second run
#: only repeats 2,684 SQLite lookups. The flag lived on ``Corpus`` and on the
#: Observer before; each object ran the import once in its own lifetime, which
#: is once per object rather than once per process (claunch-0ephi.18).
_imported = False
_import_lock = threading.Lock()


def import_current_once() -> bool:
    """Run :func:`import_current` at most once per process; True if it ran.

    Safe from any thread: the lock makes two callers race to one run, and the
    second one waits for the first rather than starting its own. Callers that
    must not block the event loop run this in a worker
    (:meth:`..daemon.search_anything.Corpus.docs`).
    """
    global _imported
    if _imported:
        return False
    with _import_lock:
        if _imported:
            return False
        import_current()
        _imported = True
        return True


def import_current():
    """Import surviving pre-upgrade briefing/check snapshots once per source."""
    from . import briefing, status_checks
    briefing._restore_cache()
    briefings = list(briefing._cache.items())
    data = status_checks._read()
    existing = kinds_present([(name, "briefing") for name, _ in briefings]
                             + [(name, "checks") for name in data["reports"]])
    for name, (_, result) in briefings:
        if (name, "briefing") not in existing:
            capture(name, "briefing", result.get("briefing") or {"raw": result.get("raw")}, result.get("generated_at", ""))
    presets = {p["id"]: p for p in data["presets"]}
    for name, reports in data["reports"].items():
        if (name, "checks") not in existing:
            for key, report in reports.items():
                capture(name, "checks", {**presets.get(key, {"id": key}), **report}, report.get("reported_at", ""))
