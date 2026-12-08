"""Daemon-local Y/N status-check presets and agent-reported session values."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import List

from .. import atomic
from . import paths

log = logging.getLogger(__name__)


class StatusCheckError(Exception):
    """The status-check file could not be read or written."""


#: What an agent is asked when somebody wants its Y/N answers re-taken. Two
#: callers type it: the operator's button (``POST
#: /api/sessions/{name}/status-checks/refresh``) and a workflow's ``triggers:
#: [{do: checks}]`` (:class:`..daemon.cflow_clock.TriggerClock`). One spelling
#: for both, because the second exists to replace prose in a workflow file
#: that said the same thing in its own words.
REFRESH_PROMPT = (
    "[claunch status-check refresh]\n"
    "Read the current user-configured Y/N checks with MCP tool `status_checks`. "
    "Verify their current values from your work, then call `report_status_checks` "
    "with every enabled ID and a yes/no answer. The list is editable; do not use "
    "IDs remembered from an earlier request."
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clean_presets(rows) -> List[dict]:
    if not isinstance(rows, list):
        return []
    clean = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        # Older files stored only ``question``.  Keep them useful after the
        # label was introduced by using that sentence as their visible name.
        question = str(row.get("question") or "").strip()
        name = str(row.get("name") or question).strip()
        if name and question:
            clean.append({
                "id": str(row.get("id") or uuid.uuid4()),
                "name": name,
                "question": question,
                "enabled": row.get("enabled", True) is not False,
            })
    return clean


def _clean_reports(rows) -> dict:
    if not isinstance(rows, dict):
        return {}
    clean = {}
    for session, reports in rows.items():
        if not isinstance(reports, dict):
            continue
        session_reports = {}
        for preset_id, report in reports.items():
            if not isinstance(report, dict):
                continue
            answer = str(report.get("answer") or "").lower()
            if answer not in ("yes", "no"):
                continue
            session_reports[str(preset_id)] = {
                "answer": answer,
                "reported_at": str(report.get("reported_at") or ""),
                "source": "agent",
            }
        if session_reports:
            clean[str(session)] = session_reports
    return clean


#: Serializes the read-modify-write of the status-check file. ``report`` and
#: ``set_entries`` both rewrite the whole document from a snapshot they read
#: first, so one lock has to span both. ``briefing._write_lock`` is the same
#: shape; here a second writer is not merely wasteful -- the later
#: ``atomic.replace`` drops the other writer's changes. While ``report`` ran
#: on the event loop the two writers could not overlap; it now runs in a
#: worker thread (claunch-0ephi.16), so without this lock two concurrent
#: reports each keep their own snapshot and one session's answers silently
#: disappear. Readers (``entries``/``session_entries``/``digests``) stay
#: lock-free: ``atomic.replace`` swaps the file in whole, so they never see
#: a half-written document.
_write_lock = threading.Lock()


def _read() -> dict:
    """Read the document the way :func:`_write` replaces it.

    ``_write`` swaps the whole file in with ``atomic.replace``, and on Windows
    a reader opening the destination inside that rename's window is refused --
    ``WinError 5``/``32``, or a bare ``EACCES`` when the C runtime reports it.
    ``atomic.read_text`` retries exactly that refusal; every other module here
    that reads a file it also replaces already went through it
    (``profile_keys``, ``worker_pool``, ``pool_scheduler``, ``tree_access``,
    ``hold_until_clock``, ``credentials`` and more). This one did not, so a
    writer's replace reached a concurrent caller as
    ``StatusCheckError: cannot read status checks ... Permission denied``
    (claunch-67um8.1): three writers and three readers on one home produced 11
    such failures in eight seconds, and none once this call was routed through
    ``atomic.read_text``. A writer and a reader of one document have to agree
    on the same primitive, or the writer's atomicity is the reader's error.

    ``PermissionError`` from a real ACL refusal is still raised after the
    bounded retry, so nothing about a genuine refusal is hidden -- only the
    fraction of a second a rename holds the name.
    """
    path = paths.status_checks_json()
    try:
        if not path.is_file():
            return {"presets": [], "reports": {}}
        data = json.loads(atomic.read_text(path))
        if not isinstance(data, dict):
            raise ValueError("the status-check file must contain an object")
        return {
            "presets": _clean_presets(data.get("presets")),
            "reports": _clean_reports(data.get("reports")),
        }
    except (OSError, ValueError) as exc:
        raise StatusCheckError(f"cannot read status checks {path}: {exc}") from exc


def _write(data: dict) -> dict:
    clean = {
        "presets": _clean_presets(data.get("presets")),
        "reports": _clean_reports(data.get("reports")),
    }
    path = paths.status_checks_json()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with atomic.scratch(path) as tmp:
            tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
            atomic.replace(tmp, path)
    except OSError as exc:
        raise StatusCheckError(f"cannot write status checks {path}: {exc}") from exc
    return clean


def entries() -> List[dict]:
    return _read()["presets"]


def set_entries(rows) -> List[dict]:
    with _write_lock:
        data = _read()
        data["presets"] = rows
        return _write(data)["presets"]


def session_entries(session: str, *, enabled_only: bool = False) -> List[dict]:
    data = _read()
    reports = data["reports"].get(session, {})
    return [
        {**preset, **({"report": reports[preset["id"]]} if preset["id"] in reports else {})}
        for preset in data["presets"]
        if not enabled_only or preset["enabled"]
    ]


def _index_answers(session: str, presets: dict, incoming: dict, at: str, *, notify: bool = True) -> None:
    """Mirror one report's answers into the search index, never raising.

    The index is a derived store, and this runs *after* ``_write`` has put the
    user's answers on disk. So whatever arrives here, the answer the agent
    reported is already saved: raising would turn "I recorded your answer"
    into a 500 that the user reads as "not recorded", which is the same cost
    ``Reports.answer`` paid before claunch-remember-callers-guard.

    ``search_records.database()`` opens SQLite, creates the table and commits,
    so the failure that arrives is a ``sqlite3.Error`` (a locked database, a
    full disk) -- not an ``OSError``, which is what the file write would raise.
    ``sqlite3.Error`` is not an ``OSError`` subclass (MRO: OperationalError ->
    DatabaseError -> Error -> Exception), so a plain ``except OSError`` lets it
    through. The guard is this wide on purpose and matches
    ``session_events.record`` (claunch-mxar3) and the observer's callers
    (claunch-remember-callers-guard).
    """
    from . import search_records

    try:
        search_records.capture(session, "checks", [
            {**presets[key], "answer": answer, "reported_at": at}
            for key, answer in incoming.items()
        ], at, notify=notify)
    except (OSError, sqlite3.Error):
        log.exception("could not index the status-check answers for %s", session)


def report(session: str, answers: list, *, notify: bool = True) -> List[dict]:
    """Record one agent's current Y/N answers for enabled presets."""
    with _write_lock:
        data = _read()
        enabled = {row["id"] for row in data["presets"] if row["enabled"]}
        incoming = {}
        for item in answers:
            if not isinstance(item, dict):
                raise ValueError("each status-check answer must be an object")
            preset_id = str(item.get("id") or "").strip()
            answer = str(item.get("answer") or "").lower()
            if preset_id not in enabled:
                raise ValueError(f"no enabled status check named {preset_id!r}")
            if answer not in ("yes", "no"):
                raise ValueError("a status-check answer must be 'yes' or 'no'")
            incoming[preset_id] = answer
        if not incoming:
            raise ValueError("at least one status-check answer is required")
        reports = data["reports"].setdefault(session, {})
        at = _now()
        for preset_id, answer in incoming.items():
            reports[preset_id] = {"answer": answer, "reported_at": at, "source": "agent"}
        _write(data)
        presets = {p["id"]: p for p in data["presets"]}
    # Indexing opens SQLite, which is slow; it runs after the document lock
    # is released (it is a derived store and already swallows its failures).
    _index_answers(session, presets, incoming, at, notify=notify)
    return session_entries(session, enabled_only=True)


async def report_offloop(session: str, answers: list) -> List[dict]:
    """:func:`report` for the event loop: both writes run in a worker thread.

    ``report`` rewrites the status-check JSON (``atomic.replace``) and mirrors
    the answers into the search index (``search_records``: SQLite connect,
    ``CREATE TABLE IF NOT EXISTS``, upsert, commit). Both are synchronous and
    were called straight from the request handler, so the loop stalled for
    their duration (claunch-0ephi.16: three stall samples at 1.4-1.8 s under
    load, all through ``search_records.remember_many``/``atomic.replace``).

    The index write runs with ``notify=False`` and the change hooks are fired
    here afterwards: those hooks ask the RAG queue for a corpus sync, and
    ``enqueue`` needs a running loop, so a hook run inside the worker would be
    dropped. The queue joins a key that is already pending, so firing after a
    write that changed nothing costs a dictionary lookup.
    """
    from . import search_records

    rows = await asyncio.to_thread(report, session, answers, notify=False)
    search_records.run_change_hooks()
    return rows


def digests(sessions: List[str]) -> dict:
    """Compact enabled values for a session-list poll with one file read."""
    data = _read()
    presets = [row for row in data["presets"] if row["enabled"]]
    return {
        session: [
            {
                "id": preset["id"],
                "name": preset["name"],
                "question": preset["question"],
                **data["reports"].get(session, {}).get(preset["id"], {}),
            }
            for preset in presets
        ]
        for session in sessions
    }
