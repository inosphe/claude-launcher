"""A time-bounded hold on the workflow restarts of the daemon (claunch-uvm1o).

A merge to master makes the leader's ``reflect`` step restart the live
daemon through the RestartClock (``tools/restart_live.py``), and the restart
takes every attached session's turn down with it. Sometimes a session is in
the middle of something that must not be cut -- a measurement, a long
integration chain -- and the person said so: "do not restart until <time>"
(th-fb4789 m-681a71fa, m-9b7a7104). This module is that hold.

``claunch daemon restart-hold --until <time> --reason "..."`` puts one up.
Any session may, and any number of sessions may at once; the hold that
counts is the latest ``until``, but never past :func:`max_minutes` after the
first hold of the series (``first_hold_at``), so holds stacked one after
another cannot keep the daemon on old code for longer than the cap.

While a hold stands:

* the RestartClock (v1 and v2) does not run a claimed restart command; it
  waits for the hold to end (:func:`run_after_hold`) and records the wait as
  a *deferral*, so the card can say how many deployments are waiting;
* ``tools/restart_live.py`` does not run ``claunch daemon restart`` and exits
  :data:`HOLD_EXIT` (the race where a hold went up after the clock checked);
* the approval gate refuses a new agent request and does not let its
  unanswered-timeout approve one (``restart_gate``).

When the hold's time comes the deferred restarts go out one at a time
(:func:`release_lock`): the first restarts the daemon and carries every merge
that piled up, the others find the daemon serving and do nothing.

Only the end time ends a hold. A person may also end it early from the
dashboard card ("무시하고 지금 재기동", :func:`override`) -- that is a
person's restart, and no agent path to it exists. ``--release`` removes the
caller's own holds; only a person removes somebody else's.

The record is a file (``<daemon dir>/restart-hold.json``), read again by
every judgement: a hold must survive the very restarts it is about, and the
CLI writes it directly when no daemon is running.

``first_hold_at`` is reset only when no hold is active **and** no deferred
restart is waiting. A hold that expires with restarts still deferred keeps
the series open, so a second hold put up the moment the first ends cannot
start the cap again from zero while the restart it postponed has not gone
out yet (decided by s1433, msg-9673b36543c9).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

FILE = "restart-hold.json"

#: ``daemon.restart_hold_max`` when the config holds no usable value: how far
#: ahead of now, and of the first hold of the series, a hold may reach.
DEFAULT_MAX_MINUTES = 120.0
#: The bounds a configured cap is read within.
MIN_MAX_MINUTES, MAX_MAX_MINUTES = 1.0, 1440.0

#: ``tools/restart_live.py``'s exit status when a hold stopped the restart.
HOLD_EXIT = 5

#: How often a held restart re-reads the hold.
HOLD_POLL = 30.0

#: The longest reason a hold keeps.
REASON_MAX = 2000

_lock = threading.Lock()


class HoldRefused(Exception):
    """The hold cannot be put up (or removed) as asked."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------- #
# configuration and time
# --------------------------------------------------------------------- #
def max_minutes() -> float:
    """``daemon.restart_hold_max``, read live; out of bounds reads as 120."""
    try:
        from .. import store

        value = float(store.daemon_config().get("restart_hold_max"))
    except Exception:  # noqa: BLE001 -- an unreadable config is not fatal
        return DEFAULT_MAX_MINUTES
    if MIN_MAX_MINUTES <= value <= MAX_MAX_MINUTES:
        return value
    return DEFAULT_MAX_MINUTES


_RELATIVE = re.compile(r"^\+?\s*(\d+(?:\.\d+)?)\s*(m|min|mins|h|hr|hrs)?$", re.I)


def parse_until(text: str, now: Optional[float] = None) -> float:
    """``--until``: ``+90m``, ``+2h``, ``90`` (minutes), or an ISO-8601 time
    (one without a zone is UTC). Returns epoch seconds."""
    now = time.time() if now is None else now
    raw = str(text or "").strip()
    if not raw:
        raise HoldRefused("--until is required")
    match = _RELATIVE.match(raw)
    if match:
        amount = float(match.group(1))
        unit = (match.group(2) or "m").lower()
        return now + amount * (3600.0 if unit.startswith("h") else 60.0)
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise HoldRefused(
            f"cannot read --until {raw!r}: give +<minutes>m, +<hours>h or a "
            "UTC time such as 2026-12-17T03:30:00Z"
        ) from None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


def iso(epoch: Optional[float]) -> Optional[str]:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z")


def _epoch(value) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


# --------------------------------------------------------------------- #
# the file
# --------------------------------------------------------------------- #
def path() -> Path:
    from . import paths

    return paths.daemon_dir() / FILE


def _empty() -> Dict[str, Any]:
    return {"holds": [], "first_hold_at": None, "deferred": []}


def load(where: Optional[Path] = None) -> Dict[str, Any]:
    """The record as the file holds it; an absent or unreadable file is an
    empty record (no hold)."""
    target = where or path()
    try:
        doc = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty()
    if not isinstance(doc, dict):
        return _empty()
    out = _empty()
    out["holds"] = [h for h in doc.get("holds") or [] if isinstance(h, dict)]
    out["first_hold_at"] = doc.get("first_hold_at")
    out["deferred"] = [d for d in doc.get("deferred") or [] if isinstance(d, dict)]
    return out


def save(doc: Dict[str, Any], where: Optional[Path] = None) -> None:
    """Write atomically (a temporary file renamed over the record); an empty
    record removes the file."""
    target = where or path()
    if not doc.get("holds") and not doc.get("deferred") and not doc.get("first_hold_at"):
        try:
            target.unlink()
        except FileNotFoundError:
            pass
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".restart-hold-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --------------------------------------------------------------------- #
# the judgement
# --------------------------------------------------------------------- #
def cap_at(doc: Dict[str, Any], cap_minutes: Optional[float] = None) -> Optional[float]:
    """When the series that ``first_hold_at`` started must end."""
    first = _epoch(doc.get("first_hold_at"))
    if first is None:
        return None
    return first + (max_minutes() if cap_minutes is None else cap_minutes) * 60.0


def effective_until(doc: Dict[str, Any], now: Optional[float] = None,
                    cap_minutes: Optional[float] = None) -> Optional[float]:
    """The end of the hold that stands at ``now``, or None: the latest
    ``until`` of the holds, cut at the series cap; None once it has passed."""
    now = time.time() if now is None else now
    ends = [e for e in (_epoch(h.get("until")) for h in doc.get("holds") or []) if e is not None]
    if not ends:
        return None
    end = max(ends)
    cap = cap_at(doc, cap_minutes)
    if cap is not None:
        end = min(end, cap)
    return end if end > now else None


def hold_until(now: Optional[float] = None, where: Optional[Path] = None) -> Optional[float]:
    """The one judgement every caller makes: the epoch the standing hold ends
    at, or None when no hold stands. Reads the file every time."""
    return effective_until(load(where), now)


def _normalize(doc: Dict[str, Any], now: float) -> Dict[str, Any]:
    """Drop holds that have ended; close the series when nothing is held and
    nothing is deferred (the ``first_hold_at`` rule of the module docstring)."""
    if effective_until(doc, now) is None:
        doc["holds"] = []
        if not doc.get("deferred"):
            doc["first_hold_at"] = None
    return doc


def status(now: Optional[float] = None, where: Optional[Path] = None) -> Dict[str, Any]:
    """The record as the CLI, the API and the card show it."""
    now = time.time() if now is None else now
    doc = load(where)
    end = effective_until(doc, now)
    holds = (doc.get("holds") or []) if end is not None else []
    latest = None
    if holds:
        latest = max(holds, key=lambda h: _epoch(h.get("until")) or 0.0)
    return {
        "active": end is not None,
        "until": iso(end),
        "until_epoch": end,
        "first_hold_at": iso(_epoch(doc.get("first_hold_at"))),
        "cap_at": iso(cap_at(doc)),
        "max_minutes": max_minutes(),
        "id": str(doc.get("first_hold_at") or "") or None,
        "session": (latest or {}).get("session") or "",
        "reason": (latest or {}).get("reason") or "",
        "holds": [dict(h) for h in holds],
        "deferred": len(doc.get("deferred") or []),
    }


def add(until: float, reason: str, session: str = "", *, now: Optional[float] = None,
        where: Optional[Path] = None) -> Dict[str, Any]:
    """Put up one hold; returns :func:`status` after it. Refuses an ``until``
    that is not ahead of now or that is past now + the cap, and a hold that
    the open series' cap leaves no time for."""
    now = time.time() if now is None else now
    cap_minutes = max_minutes()
    if until <= now:
        raise HoldRefused(f"--until {iso(until)} is not in the future")
    if until > now + cap_minutes * 60.0 + 1.0:
        raise HoldRefused(
            f"--until {iso(until)} is more than daemon.restart_hold_max "
            f"({cap_minutes:g} minutes) from now; the latest allowed is "
            f"{iso(now + cap_minutes * 60.0)}"
        )
    with _lock:
        doc = _normalize(load(where), now)
        if doc.get("first_hold_at") is None:
            doc["first_hold_at"] = now
        cap = cap_at(doc, cap_minutes)
        if cap is not None and cap <= now:
            raise HoldRefused(
                f"the hold series that began at {iso(_epoch(doc['first_hold_at']))} "
                f"reached its {cap_minutes:g}-minute cap at {iso(cap)} and its "
                f"deferred restart has not gone out yet; a new hold cannot "
                f"start until it has", status=409,
            )
        text = str(reason or "").strip()
        if len(text) > REASON_MAX:
            text = text[:REASON_MAX].rstrip() + " ...(truncated)"
        doc["holds"].append({
            "id": secrets.token_hex(4),
            "until": iso(until),
            "reason": text,
            "session": session or "",
            "created_at": iso(now),
        })
        save(doc, where)
    return status(now, where)


def release(session: Optional[str] = None, *, now: Optional[float] = None,
            where: Optional[Path] = None) -> int:
    """Remove holds: ``session``'s own, or every hold when ``session`` is
    None (a person). Returns how many were removed."""
    now = time.time() if now is None else now
    with _lock:
        doc = load(where)
        before = list(doc.get("holds") or [])
        if session is None:
            kept: List[dict] = []
        else:
            kept = [h for h in before if (h.get("session") or "") != session]
        doc["holds"] = kept
        save(_normalize(doc, now), where)
    return len(before) - len(kept)


def holders(now: Optional[float] = None, where: Optional[Path] = None) -> List[str]:
    """The sessions whose holds stand now."""
    doc = load(where)
    if effective_until(doc, now) is None:
        return []
    return sorted({str(h.get("session") or "") for h in doc.get("holds") or []})


def override(where: Optional[Path] = None) -> None:
    """A person's "restart now": every hold and every deferral goes, and the
    series closes (``first_hold_at`` with it)."""
    with _lock:
        save(_empty(), where)


def note_deferred(key: str, *, now: Optional[float] = None,
                  where: Optional[Path] = None) -> int:
    """Record that the restart ``key`` is waiting on the hold; returns how
    many are waiting."""
    now = time.time() if now is None else now
    with _lock:
        doc = load(where)
        deferred = doc.get("deferred") or []
        if not any(d.get("key") == key for d in deferred):
            deferred.append({"key": key, "at": iso(now)})
            doc["deferred"] = deferred
            if doc.get("first_hold_at") is None:
                doc["first_hold_at"] = now
            save(doc, where)
        return len(deferred)


def clear_deferred(key: str, *, now: Optional[float] = None,
                   where: Optional[Path] = None) -> None:
    """The deferred restart ``key`` went out (or found nothing to do)."""
    now = time.time() if now is None else now
    with _lock:
        doc = load(where)
        doc["deferred"] = [d for d in doc.get("deferred") or [] if d.get("key") != key]
        save(_normalize(doc, now), where)


def on_boot(*, now: Optional[float] = None, where: Optional[Path] = None) -> Dict[str, Any]:
    """A daemon booted: whatever restart was deferred has happened (that boot
    is it), so the deferrals go; holds that still stand stay."""
    now = time.time() if now is None else now
    with _lock:
        doc = load(where)
        doc["deferred"] = []
        save(_normalize(doc, now), where)
    return status(now, where)


# --------------------------------------------------------------------- #
# the clocks' side
# --------------------------------------------------------------------- #
_release_locks: Dict[int, asyncio.Lock] = {}


def release_lock() -> asyncio.Lock:
    """One lock per event loop: restarts released by a hold's end go out one
    at a time, so the first restarts the daemon and the rest, if the daemon
    is still here, find it serving."""
    loop = asyncio.get_running_loop()
    key = id(loop)
    lock = _release_locks.get(key)
    if lock is None:
        lock = _release_locks[key] = asyncio.Lock()
    return lock


async def run_after_hold(key: str, execute: Callable[[], Awaitable[dict]], *,
                         poll: float = HOLD_POLL,
                         held: Callable[[], Optional[float]] = hold_until,
                         note: Callable[[str], Any] = note_deferred,
                         clear: Callable[[str], Any] = clear_deferred,
                         on_hold: Optional[Callable[[float], Any]] = None,
                         sleep=asyncio.sleep) -> dict:
    """Run one claimed restart once no hold stands.

    The wait is an ``await`` on the event loop, never a blocked worker
    thread, so a two-hour hold costs the clock nothing: every other run's
    restart and every other tick go on. ``execute`` runs the command (in a
    thread, as the clocks always did). A command that came back with
    :data:`HOLD_EXIT` while a hold stands -- the hold went up after this
    check -- waits again and runs again.
    """
    told = False
    while True:
        end = held()
        if end is not None:
            note(key)
            if on_hold is not None and not told:
                told = True
                try:
                    on_hold(end)
                except Exception:  # noqa: BLE001 -- a notice never stops a restart
                    pass
            await sleep(poll)
            continue
        async with release_lock():
            if held() is not None:
                continue
            result = await execute()
        if result.get("exit_code") == HOLD_EXIT and held() is not None:
            continue
        clear(key)
        return result


def hold_block(action: dict, until: float) -> str:
    """Typed into the driving session when its restart waits on a hold."""
    return "\n".join([
        "---", "# claunch cflow: restart held -- machine-generated, not typed by the user",
        f"workflow: {action.get('workflow')}",
        f"step: {action.get('step') or action.get('node')!r}",
        f"event: a restart hold stands until {iso(until)} (claunch daemon restart-hold); "
        "the daemon runs this step's restart command once the hold ends",
        "protocol: do not run the restart yourself; the checklist remains the deployment gate.",
        "---",
    ])
