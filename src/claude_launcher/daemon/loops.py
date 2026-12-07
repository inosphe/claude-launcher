"""Open loops: what a session is waiting on, kept where a reset cannot lose it.

A re-briefing (:mod:`rebrief`) restores everything the daemon can re-derive
— roster, run position, children, the opening task. What it could not
restore was the half that only ever lived in the agent's context: *I am
waiting for s501's inbox to drain so I can re-send the assignment*, *I asked
w2 a question and its answer changes what I merge*. After a compaction that
knowledge is gone, the agent resumes from a summary that may or may not have
kept it, and the thing it was waiting on is simply never picked up again.
Observed on mesh-0826, 2026-09-10: a leader's re-send of two board
assignments, held back by a full inbox, survived only as a sentence in its
own conversation summary.

This module is the ledger for that half. One JSON file per session
(``<session dir>/loops.json``), each entry saying what is waited on, since
when, what would resume it, and what to do then. Three writers:

* the agent, through the ``loop_add`` / ``loop_close`` MCP tools and
  ``claunch loops``;
* the mesh, on the two events it can see and the agent cannot re-derive: a
  send refused for a full inbox (:meth:`MeshManager._send_core` — the
  message *does not exist* afterwards, so the intent to re-send has no other
  home), closed again by the next send that reaches that member;
* nobody, for reply-waits: those are read straight off the mesh's response
  watches (:func:`reply_waits`) — a delivered ask already has a record that
  a threaded reply clears, and a second copy of it here would only drift.
  Closing one by hand goes the same way (:func:`close_reply_wait`): it
  deletes the watch, because that watch is the only record the wait has.

Entries expire. An open loop nobody closed is not proof the wait is still
real, so past ``expires_at`` a re-briefing marks it *stale* rather than
serving it as current — the agent decides whether to close or renew it.
Nothing here is deleted automatically: a closed entry stays on file, so a
ledger read after the fact still shows what was waited on and when it
resolved.
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .. import atomic
from . import paths

log = logging.getLogger(__name__)

#: A wait with no stated horizon is presumed real for this long. Six hours
#: covers a working shift; a loop older than that was either forgotten or
#: is worth restating with a horizon of its own.
DEFAULT_TTL_SECS = 6 * 3600

#: Lines a re-briefing spends on this ledger. Past the cap it says how many
#: more there are and points at the tool — the block has a hard budget and
#: the opening task must still fit after it.
REBRIEF_LIMIT = 10

#: How much of a ``what`` a one-line rendering keeps.
_LINE_WHAT = 120

_FIELDS = (
    "id", "kind", "key", "what", "since", "resume_when", "then", "refs",
    "expires_at", "closed_at", "closed_note",
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _parse(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def ledger_file(session: str) -> Path:
    return paths.session_dir(session) / "loops.json"


def _read_doc(session: str) -> dict:
    """The whole ledger document. ``watch`` rides in it too (cflow_watch):
    the session already owns this file, and a second ledger beside it is the
    kind of pair that drifts (docs/cflow-subscription.md, 2.2)."""
    path = ledger_file(session)
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        log.warning("loops: cannot read %s: %s", path, exc)
        return {}
    return doc if isinstance(doc, dict) else {}


def _load(session: str) -> List[dict]:
    rows = _read_doc(session).get("loops")
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


#: One lock per session's ledger: ``loops`` and ``watch`` share the file and
#: each write is a read, a change and a write of the whole document, so two
#: writers on different threads (the cflow watch store thread and a loop
#: entry written from a request) would otherwise drop each other's key.
#: Every read-modify-write of ``loops`` (add, close, close_where) holds it
#: from its read to its write, since those run both on the loop and on
#: worker threads; re-entrant so their inner :func:`_save` takes it again.
_doc_locks: Dict[str, threading.RLock] = {}
_doc_locks_guard = threading.Lock()


def _doc_lock(session: str) -> threading.RLock:
    with _doc_locks_guard:
        lock = _doc_locks.get(session)
        if lock is None:
            lock = _doc_locks[session] = threading.RLock()
        return lock


def _write_doc(session: str, doc: dict) -> None:
    path = ledger_file(session)
    text = json.dumps(doc, ensure_ascii=False, indent=1)
    with atomic.scratch(path) as tmp:
        tmp.write_text(text, encoding="utf-8")
        atomic.replace(tmp, path)


def _save(session: str, rows: List[dict]) -> None:
    with _doc_lock(session):
        doc = _read_doc(session)
        doc["loops"] = rows
        _write_doc(session, doc)


def watch_rows(session: str) -> List[dict]:
    """This session's cflow watch subscriptions (see :mod:`.cflow_watch`)."""
    rows = _read_doc(session).get("watch")
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def save_watch(session: str, rows: List[dict]) -> None:
    with _doc_lock(session):
        doc = _read_doc(session)
        doc["watch"] = rows
        _write_doc(session, doc)


def is_open(entry: dict) -> bool:
    return not entry.get("closed_at")


def is_stale(entry: dict, now: Optional[datetime] = None) -> bool:
    """Open, and past the horizon it was given."""
    if not is_open(entry):
        return False
    exp = _parse(entry.get("expires_at"))
    return exp is not None and exp <= (now or utcnow())


def add(
    session: str,
    what: str,
    *,
    resume_when: str = "",
    then: str = "",
    refs: Optional[dict] = None,
    kind: str = "manual",
    key: Optional[str] = None,
    expires_in: Optional[float] = None,
) -> dict:
    """Record one open loop for ``session`` and return it.

    ``key`` makes an entry idempotent: a second ``add`` with the same key
    while the first is still open updates that entry in place (fresh
    ``what``, fresh horizon) instead of stacking a duplicate — the mesh
    writes one per (mesh, recipient) and a sender refused three times has
    ONE re-send to do, not three. ``expires_in`` is seconds from now;
    omitted, :data:`DEFAULT_TTL_SECS` applies.
    """
    what = " ".join(str(what or "").split())
    if not what:
        raise ValueError("'what' is required")
    now = utcnow()
    ttl = float(expires_in) if expires_in is not None else DEFAULT_TTL_SECS
    if ttl <= 0:
        raise ValueError("'expires_in' must be a positive number of seconds")
    with _doc_lock(session):
        return _add_locked(session, what, now, ttl, resume_when, then, refs,
                           kind, key)


def _add_locked(session: str, what: str, now: datetime, ttl: float,
                resume_when: str, then: str, refs: Optional[dict], kind: str,
                key: Optional[str]) -> dict:
    rows = _load(session)
    entry: Optional[dict] = None
    if key:
        entry = next(
            (r for r in rows if r.get("key") == key and is_open(r)), None
        )
    if entry is None:
        entry = {
            "id": "loop-" + uuid.uuid4().hex[:8],
            "kind": str(kind or "manual"),
            "key": key or None,
            "since": _iso(now),
            "closed_at": None,
            "closed_note": "",
        }
        rows.append(entry)
    entry.update(
        {
            "what": what,
            "resume_when": " ".join(str(resume_when or "").split()),
            "then": " ".join(str(then or "").split()),
            "refs": dict(refs) if isinstance(refs, dict) else {},
            "expires_at": _iso(now + timedelta(seconds=ttl)),
        }
    )
    _save(session, rows)
    return dict(entry)


def close(session: str, loop_id: str, note: str = "") -> Optional[dict]:
    """Close one entry by id. ``None`` when there is no such open entry."""
    with _doc_lock(session):
        rows = _load(session)
        for entry in rows:
            if entry.get("id") == loop_id and is_open(entry):
                entry["closed_at"] = _iso(utcnow())
                entry["closed_note"] = " ".join(str(note or "").split())
                _save(session, rows)
                return dict(entry)
    return None


def close_where(
    session: str, predicate: Callable[[dict], bool], note: str = ""
) -> List[dict]:
    """Close every open entry ``predicate`` accepts; returns what was closed."""
    with _doc_lock(session):
        rows = _load(session)
        closed: List[dict] = []
        stamp = _iso(utcnow())
        for entry in rows:
            if is_open(entry) and predicate(entry):
                entry["closed_at"] = stamp
                entry["closed_note"] = " ".join(str(note or "").split())
                closed.append(dict(entry))
        if closed:
            _save(session, rows)
    return closed


def close_key(session: str, key: str, note: str = "") -> List[dict]:
    return close_where(session, lambda e: e.get("key") == key, note)


def open_entries(session: str) -> List[dict]:
    """This session's open loops, oldest first, each flagged ``stale``."""
    now = utcnow()
    rows = [dict(r) for r in _load(session) if is_open(r)]
    for r in rows:
        r["stale"] = is_stale(r, now)
    rows.sort(key=lambda r: str(r.get("since") or ""))
    return rows


def all_entries(session: str) -> List[dict]:
    now = utcnow()
    rows = [dict(r) for r in _load(session)]
    for r in rows:
        r["stale"] = is_stale(r, now)
    rows.sort(key=lambda r: str(r.get("since") or ""))
    return rows


# --------------------------------------------------------------------------- #
# the mesh's two automatic writers
# --------------------------------------------------------------------------- #
def resend_key(mesh: str, handle: str) -> str:
    return f"resend:{mesh}:{handle}"


def note_refused_send(
    session: str, mesh: str, deferred: List[dict], body: str
) -> None:
    """A send bounced for a full inbox: the intent to re-send is the loop.

    One entry per refused recipient, keyed so repeats fold into it. Never
    raises — the send's own outcome is what the caller must report, and a
    ledger that cannot be written is a warning in the daemon log.
    """
    head = " ".join(str(body or "").split())
    if len(head) > _LINE_WHAT:
        head = head[:_LINE_WHAT] + "..."
    for entry in deferred:
        handle = str(entry.get("handle") or "")
        if not handle:
            continue
        try:
            add(
                session,
                f"re-send to {handle} in mesh {mesh}: {head}",
                kind="resend",
                key=resend_key(mesh, handle),
                resume_when=(
                    f"{handle}'s inbox drains ({entry.get('queued')} waiting, "
                    f"cap {entry.get('inbox_max')}) -- the mesh refused this "
                    "and queued nothing"
                ),
                then=f"claunch mesh send {mesh} {handle} \"...\" again",
                refs={"mesh": mesh, "handle": handle},
            )
        except Exception as exc:  # noqa: BLE001 — never fail the send for this
            log.warning("loops: cannot record refused send for %r: %s", session, exc)


def note_delivered_send(session: str, mesh: str, recipients: List[str]) -> None:
    """A send reached these members: any re-send loop toward them is done."""
    for handle in recipients:
        try:
            close_key(
                session, resend_key(mesh, handle),
                note=f"a later send to {handle} was accepted",
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("loops: cannot close resend loop for %r: %s", session, exc)


# The mesh calls the two writers above from ``MeshManager._send_core``, which
# is synchronous and runs on the event loop. Each is a read, a change and a
# write of the sender's ledger under its doc lock, so a slow disk -- or a cflow
# watch save holding that lock -- stalled the loop for as long
# (claunch-lrt95.6.1.1). The mesh queues them instead, on one thread
# (:func:`pools.loops_ledger`) that runs them in the order the sends made them,
# and an async send waits for them off the loop (:func:`ledger_barrier`) before
# it answers.
_queue_lock = threading.Lock()
#: Ledger writes queued and not yet finished.
_queued = 0


def _queue(func: Callable[..., None], *args) -> None:
    global _queued
    from . import pools

    def job() -> None:
        global _queued
        try:
            func(*args)
        finally:
            with _queue_lock:
                _queued -= 1

    with _queue_lock:
        _queued += 1
    try:
        pools.loops_ledger().submit(job)
    except RuntimeError:  # the pool is shut down: the daemon is stopping
        job()


def queue_refused_send(
    session: str, mesh: str, deferred: List[dict], body: str
) -> None:
    """:func:`note_refused_send` on the ledger thread, without waiting."""
    _queue(note_refused_send, session, mesh, [dict(e) for e in deferred], body)


def queue_delivered_send(session: str, mesh: str, recipients: List[str]) -> None:
    """:func:`note_delivered_send` on the ledger thread, without waiting."""
    _queue(note_delivered_send, session, mesh, list(recipients))


async def ledger_barrier() -> None:
    """Return once every ledger write queued before this call has run.

    The ledger thread runs its jobs in order, so an empty job queued behind
    them finishes after them. Waits off the loop; returns at once when
    nothing is queued.
    """
    with _queue_lock:
        if _queued == 0:
            return
    from . import pools

    await pools.on(pools.loops_ledger(), lambda: None)


def reply_waits(session: str, mesh_mgr) -> List[dict]:
    """Replies this session is owed, read off the mesh's response watches.

    Derived, not stored: a watch is opened when a reply-expecting message of
    this session's is DELIVERED and cleared by a threaded reply
    (:meth:`MeshManager._settle_response_watch`), which is exactly the
    lifetime a reply-wait loop would have — so the watch IS the loop, and
    the ledger keeps no second copy to fall out of step with it.
    """
    out: List[dict] = []
    if mesh_mgr is None:
        return out
    try:
        rows = mesh_mgr.meshes_for_session(session)
    except Exception:  # noqa: BLE001
        return out
    for row in rows:
        try:
            mesh = mesh_mgr.get(row["mesh"])
            member = mesh_mgr.member_for_session(mesh, session)
        except Exception:  # noqa: BLE001
            continue
        if member is None:
            continue
        for watch in mesh.response_watches.values():
            if str(watch.get("from") or "") != member.handle:
                continue
            if watch.get("kind") == "receipt":
                continue  # waits for a delivery, not a reply (mesh._watch_receipts)
            out.append(
                {
                    "id": f"reply:{watch.get('id')}",
                    "kind": "reply",
                    "what": (
                        f"reply from {watch.get('to')} to your message "
                        f"{watch.get('id')} in mesh {mesh.name}"
                    ),
                    "since": str(watch.get("delivered_at") or ""),
                    "resume_when": f"{watch.get('to')} answers with --reply-to",
                    "then": "act on the answer",
                    "refs": {
                        "mesh": mesh.name, "message": watch.get("id"),
                        "handle": watch.get("to"),
                    },
                    "stale": False,
                    "derived": True,
                }
            )
    out.sort(key=lambda r: str(r.get("since") or ""))
    return out


#: The id prefix :func:`reply_waits` gives the derived kind.
REPLY_PREFIX = "reply:"


def close_reply_wait(
    session: str, loop_id: str, mesh_mgr, note: str = ""
) -> Optional[dict]:
    """Close a derived ``reply:`` wait by the id a listing prints.

    These rows have no stored line -- :func:`reply_waits` reads them off the
    mesh's response watches -- so closing one deletes the watch, through the
    mesh's own settle path. A ``reply:`` id a listing printed could not be
    closed before this existed: :func:`close` scans the stored rows, found
    nothing, and the watch kept driving the response nudge.

    ``None`` when the id is not a reply-wait or names no watch of this
    session's. ``note`` has no row to be stored on and is logged.
    """
    ident = str(loop_id or "")
    if not ident.startswith(REPLY_PREFIX):
        return None
    settle = getattr(mesh_mgr, "settle_response_watch_for", None)
    if settle is None:
        return None
    try:
        watch = settle(session, ident[len(REPLY_PREFIX):])
    except Exception as exc:  # noqa: BLE001 — a mesh that cannot answer is a miss
        log.warning("loops: cannot close reply wait %r: %s", ident, exc)
        return None
    if watch is None:
        return None
    closed_note = " ".join(str(note or "").split())
    if closed_note:
        log.info("loops: %s closed reply wait %r: %s", session, ident, closed_note)
    return {
        "id": ident,
        "kind": "reply",
        "what": (
            f"reply from {watch.get('to')} to your message "
            f"{watch.get('id')} in mesh {watch.get('mesh')}"
        ),
        "since": str(watch.get("delivered_at") or ""),
        "resume_when": f"{watch.get('to')} answers with --reply-to",
        "then": "act on the answer",
        "refs": {
            "mesh": watch.get("mesh"), "message": watch.get("id"),
            "handle": watch.get("to"),
        },
        "closed_at": _iso(utcnow()),
        "closed_note": closed_note,
        "derived": True,
    }


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #
def line(entry: dict) -> str:
    what = str(entry.get("what") or "")
    if len(what) > _LINE_WHAT:
        what = what[:_LINE_WHAT] + "..."
    tag = "STALE " if entry.get("stale") else ""
    since = str(entry.get("since") or "?")
    text = f"- {tag}[{entry.get('id')}] {what} (since {since})"
    if entry.get("resume_when"):
        text += f"; resumes when: {entry['resume_when']}"
    if entry.get("then"):
        text += f"; then: {entry['then']}"
    return text


def rebrief_section(session: str, mesh_mgr=None) -> str:
    """The block a re-briefing carries, or ``""`` when nothing is open."""
    rows = open_entries(session) + reply_waits(session, mesh_mgr)
    if not rows:
        return ""
    shown = rows[:REBRIEF_LIMIT]
    stale = sum(1 for r in rows if r.get("stale"))
    lines = [
        "---",
        "# claunch loops: what you were waiting on -- machine-generated",
        f"open: {len(rows)}" + (f" ({stale} stale)" if stale else ""),
    ]
    lines.extend(line(r) for r in shown)
    if len(rows) > len(shown):
        lines.append(
            f"[... {len(rows) - len(shown)} more -- the 'loops' tool lists them]"
        )
    lines.append(
        "note: a STALE loop passed its horizon unclosed -- decide whether it "
        "is still real (loop_add renews it) or done (loop_close). Close a loop "
        "when its wait ends; a reply: entry closes itself when the answer "
        "arrives threaded."
    )
    lines.append("---")
    return "\n".join(lines)


def summary(session: str, mesh_mgr=None) -> Dict[str, object]:
    stored = open_entries(session)
    derived = reply_waits(session, mesh_mgr)
    return {
        "session": session,
        "open": stored + derived,
        "stale": sum(1 for r in stored if r.get("stale")),
    }
