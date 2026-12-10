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
"""

from __future__ import annotations

import logging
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


def _wait_of(payload: Dict[str, Any]) -> List[str]:
    return [str(t.get("label") or t.get("instance") or "")
            for t in payload.get("tasks") or [] if not t.get("standby")] + [
        str(c.get("label") or c.get("instance") or "")
        for c in payload.get("choices") or []]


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
        f"wait: {', '.join(w for w in _wait_of(inner) if w) or '-'}",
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


def notice_for(manager: Any, name: str, why: str) -> Optional[Tuple[str, str]]:
    """``(parent, text)`` for session ``name``, or None when nobody is owed
    one (no such session, no parent, no live v2 run)."""
    try:
        session = manager.get(name)
    except Exception:  # noqa: BLE001
        return None
    sdef = getattr(session, "sdef", None)
    parent = str(getattr(sdef, "parent", "") or "")
    cwd = str(getattr(sdef, "cwd", "") or "")
    if not parent or not cwd:
        return None
    text = compose(name, cwd, why)
    if text is None:
        return None
    return parent, text


def tell(manager: Any, name: str, why: str) -> bool:
    """Compose and deliver the notice for ``name``; whether one went out."""
    found = notice_for(manager, name, why)
    if found is None:
        return False
    parent, text = found
    log.info("child-restarted: %r (%s) -> parent %r", name, why, parent)
    return _deliver(manager, parent, text)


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

    def read() -> List[Tuple[str, str]]:
        found = []
        for name in dict.fromkeys(names):
            try:
                hit = notice_for(manager, name, why)
            except Exception:  # noqa: BLE001
                log.exception("child-restarted for %r failed", name)
                continue
            if hit is not None:
                found.append(hit)
        return found

    sent = 0
    for parent, text in await pools.background(read):
        sent += bool(_deliver(manager, parent, text))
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
