"""The ``child-restarted`` notice: tell a session's parent that the session
came back from a restart while it drives a cflow v2 run (claunch-tb1ux).

A milestone scheduler parks on its workers' runs; a worker the daemon
restored after a restart, or one a person respawned or resumed, picks its run
up again on its own (the resume nudge, the rebrief), and the scheduler had no
event telling it that happened. This module composes one notice per such
session and types it into the parent's terminal -- the same door the cflow2
clock and ``POST /api/milestone/wake`` use (``queue_delivery``; a held
parent is woken with the notice).

Two reasons, carried as ``why``:

* ``daemon_restart`` -- restored by the daemon's boot (``restore_all``'s
  resume lists) or started later from the delayed restore queue;
* ``respawn`` -- a person's respawn or resume (``SessionManager.respawn``).

A held session that woke for a notice is the same incarnation's
continuation, not a restart, and is not reported. A session with no parent,
or with no live v2 run in its directory, is not reported either.

One notice per incarnation (claunch-6l6v2). The boot files a delayed record
in its resume lists as well as in the restore queue, so the boot's announce
and the delayed start's hook both saw the same session, and every parent
heard each such child twice. Two rules close it: a session that is not
running now (the boot's dead record of a delayed restore) is not reported --
the start reports it, with its run's wait read then -- and every path records
which incarnation (the session object and its pid) it told the parent of,
so a second path for the same incarnation sends nothing. A person's later
respawn is a new incarnation and is told again.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..cflow2 import runtime

log = logging.getLogger(__name__)

WHY_DAEMON_RESTART = "daemon_restart"
WHY_RESPAWN = "respawn"

#: How deep the notice follows open calls to name the wait (a worker's main
#: run waits on its scope run; that one holds the task).
_CALL_DEPTH = 4

#: ``Session.relaunch_kind`` values (set by ``SessionManager._respawned``)
#: that are restarts a parent hears of. ``held`` (a held session woken for a
#: notice) is left out; ``delayed`` is reported through the delayed wake hook
#: as a daemon restart instead.
RESPAWN_KINDS = ("respawn", "resume")


def _name_of(entry: Dict[str, Any]) -> str:
    """A task, choice, wait or ask's name: its label, else the last segment
    of its node id path, else its instance id."""
    node = str(entry.get("node") or "")
    return str(entry.get("label") or node.rsplit(".", 1)[-1]
               or entry.get("instance") or "")


def _wait_of(payload: Dict[str, Any]) -> List[str]:
    """Where the run stands: its active tasks (standby ones left out), its
    open choices, the conditions it waits on and the asks it waits for. A
    run parked on a wait node or an ask has no task, and naming only tasks
    and choices printed '-' for it (claunch-6l6v2)."""
    out = [_name_of(t) for t in payload.get("tasks") or []
           if isinstance(t, dict) and not t.get("standby")]
    for key in ("choices", "waits", "asks"):
        out += [_name_of(e) for e in payload.get(key) or [] if isinstance(e, dict)]
    return list(dict.fromkeys(w for w in out if w))


def live_runs(cwd: str, name: str) -> List[Tuple[str, Dict[str, Any]]]:
    """``[(scope, payload)]`` of the session's live main run and the open
    calls under it, outermost first; empty when it drives no live run."""
    out: List[Tuple[str, Dict[str, Any]]] = []
    scope: Optional[str] = name
    for _ in range(_CALL_DEPTH + 1):
        if scope is None:
            break
        try:
            payload = runtime.status(cwd=cwd, scope=scope, tick=False)
        except Exception:  # noqa: BLE001 - an unreadable run is no run
            break
        if payload.get("status") not in runtime.LIVE_STATUSES:
            break
        out.append((str(payload.get("scope") or scope), payload))
        scope = next((str(c.get("scope")) for c in payload.get("calls") or []
                      if isinstance(c, dict) and c.get("status") == runtime.CALL_OPEN
                      and c.get("scope")), None)
    return out


def compose(name: str, cwd: str, why: str) -> Optional[str]:
    """The notice for ``name``, or None when it drives no live v2 run."""
    runs = live_runs(cwd, name)
    if not runs:
        return None
    main_scope, main = runs[0]
    inner_scope, inner = runs[-1]
    lines = [
        "---",
        "# claunch cflow2: child-restarted -- machine-generated, not typed by the user",
        "event: child-restarted",
        f"session: {name}",
        f"why: {why}",
        f"run: {main_scope} ({main.get('workflow')}, {main.get('run')})",
    ]
    if inner_scope != main_scope:
        lines.append(f"called: {inner_scope} ({inner.get('workflow')})")
    lines += [
        f"wait: {', '.join(_wait_of(inner)) or '-'}",
        "protocol: your child session restarted and picks its run up from "
        "flow_status; nothing is lost. Note it; if it stays silent, the "
        "child-stalled notice follows.",
        "---",
    ]
    return "\n".join(lines)


def _deliver(manager: Any, parent: str, text: str) -> bool:
    """Type ``text`` into ``parent`` (a held parent is woken with it)."""
    try:
        session = manager.get(parent)
    except Exception:  # noqa: BLE001 - no parent session here
        return False
    if getattr(session, "exited", True):
        if getattr(session, "held_at", None):
            try:
                manager.wake_soon(session.sdef.name, by="cflow2", deliver=text)
            except Exception:  # noqa: BLE001
                log.exception("child-restarted: waking %r failed", parent)
                return False
            return True
        log.info("child-restarted: parent %r is not running; notice dropped", parent)
        return False
    try:
        session.queue_delivery(text)
    except Exception:  # noqa: BLE001
        log.exception("child-restarted: delivery to %r failed", parent)
        return False
    return True


_TOLD_LOCK = threading.Lock()


def _incarnation(session: Any) -> Tuple[Any, Any]:
    return session, getattr(session, "pid", None)


def _claim(manager: Any, name: str, session: Any) -> bool:
    """Record that this incarnation of ``name`` is told; False when a notice
    for it already went out (or is going out) by another path."""
    key = _incarnation(session)
    with _TOLD_LOCK:
        told = getattr(manager, "_child_restart_told", None)
        if told is None:
            told = {}
            try:
                manager._child_restart_told = told
            except Exception:  # noqa: BLE001 - a manager that takes no attribute
                return True
        prev = told.get(name)
        if prev is not None and prev[0] is key[0] and prev[1] == key[1]:
            return False
        told[name] = key
        return True


def _unclaim(manager: Any, name: str, session: Any) -> None:
    """Forget a claim whose notice did not go out, so a later path may try."""
    with _TOLD_LOCK:
        told = getattr(manager, "_child_restart_told", None) or {}
        prev = told.get(name)
        if prev is not None and prev[0] is session:
            told.pop(name, None)


def _found(manager: Any, name: str, why: str) -> Optional[Tuple[str, str, Any]]:
    """``(parent, text, session)`` for session ``name``, or None when
    nobody is owed one: no such session, not running now, no parent, no
    live v2 run."""
    try:
        session = manager.get(name)
    except Exception:  # noqa: BLE001
        return None
    if getattr(session, "exited", False):
        return None
    sdef = getattr(session, "sdef", None)
    parent = str(getattr(sdef, "parent", "") or "")
    cwd = str(getattr(sdef, "cwd", "") or "")
    if not parent or not cwd:
        return None
    text = compose(name, cwd, why)
    if text is None:
        return None
    return parent, text, session


def notice_for(manager: Any, name: str, why: str) -> Optional[Tuple[str, str]]:
    """``(parent, text)`` for session ``name``, or None when nobody is owed
    one (no such session, not running now, no parent, no live v2 run)."""
    found = _found(manager, name, why)
    return None if found is None else found[:2]


def _send(manager: Any, name: str, why: str, parent: str, text: str, session: Any) -> bool:
    """Deliver one composed notice unless this incarnation was told already."""
    if not _claim(manager, name, session):
        log.info("child-restarted: %r (%s) already told for this incarnation; skipped",
                 name, why)
        return False
    log.info("child-restarted: %r (%s) -> parent %r", name, why, parent)
    if _deliver(manager, parent, text):
        return True
    _unclaim(manager, name, session)
    return False


def tell(manager: Any, name: str, why: str) -> bool:
    """Compose and deliver the notice for ``name``; whether one went out."""
    found = _found(manager, name, why)
    if found is None:
        return False
    parent, text, session = found
    return _send(manager, name, why, parent, text, session)


def tell_many(manager: Any, names: Iterable[str], why: str) -> int:
    """:func:`tell` for each name once; how many notices went out."""
    sent = 0
    for name in dict.fromkeys(names):
        try:
            sent += bool(tell(manager, name, why))
        except Exception:  # noqa: BLE001 - one session must not stop the rest
            log.exception("child-restarted for %r failed", name)
    return sent


async def announce(manager: Any, names: Iterable[str], why: str) -> int:
    """:func:`tell_many` for a boot's restored sessions: the runs are read
    on the background pool, the notices typed on the event loop (where the
    clock types its own)."""
    from . import pools

    def read() -> List[Tuple[str, str, str, Any]]:
        found = []
        for name in dict.fromkeys(names):
            try:
                hit = _found(manager, name, why)
            except Exception:  # noqa: BLE001
                log.exception("child-restarted for %r failed", name)
                continue
            if hit is not None:
                found.append((name, *hit))
        return found

    sent = 0
    for name, parent, text, session in await pools.background(read):
        sent += bool(_send(manager, name, why, parent, text, session))
    return sent


def respawn_hook(manager: Any):
    """A ``SessionManager.respawn_hooks`` entry: a person's respawn or
    resume tells the parent; a held wake or a delayed start does not (the
    delayed wake hook reports that one as a daemon restart)."""
    def hook(relaunched: Any) -> None:
        if getattr(relaunched, "relaunch_kind", None) not in RESPAWN_KINDS:
            return
        tell(manager, relaunched.sdef.name, WHY_RESPAWN)
    return hook


def delayed_hook(manager: Any):
    """A ``SessionManager.delayed_wake_hooks`` entry: a record the boot
    filed as delayed started now -- a daemon restart for its parent."""
    def hook(session: Any) -> None:
        tell(manager, session.sdef.name, WHY_DAEMON_RESTART)
    return hook


__all__ = ["WHY_DAEMON_RESTART", "WHY_RESPAWN", "compose", "live_runs", "notice_for", "tell",
           "tell_many", "announce", "respawn_hook", "delayed_hook"]
