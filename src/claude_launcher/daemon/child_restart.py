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


def _compose_parts(name: str, cwd: str, why: str) -> Optional[Dict[str, Any]]:
    """The structured notice for ``name``, or None when it drives no live v2
    run: the one signal line (child, signal, on the run wait, issue), the
    detail lines (why, run, called, wait) and where the wait is."""
    runs = live_runs(cwd, name)
    if not runs:
        return None
    main_scope, main = runs[0]
    inner_scope, inner = runs[-1]
    from . import child_signals

    wait_names = _wait_of(inner)
    on = child_signals.run_wait_line(wait_names, inner_scope)
    issue = (child_signals.issue_of(cwd, inner_scope)
             or child_signals.issue_of(cwd, main_scope))
    line = child_signals.signal_summary_line("restarted", name, on, issue)
    detail = [f"session: {name}", f"why: {why}",
              f"run: {main_scope} ({main.get('workflow')}, {main.get('run')})"]
    if inner_scope != main_scope:
        detail.append(f"called: {inner_scope} ({inner.get('workflow')})")
    detail.append(f"wait: {', '.join(wait_names) or '-'}")
    if issue:
        detail.append(f"issue: {issue}")
    return {"name": name, "why": why, "on": on, "issue": issue, "line": line,
            "detail": detail, "wait": wait_names, "main_scope": main_scope}


def compose(name: str, cwd: str, why: str) -> Optional[str]:
    """The notice for ``name`` (terminal text), or None when it drives no
    live v2 run."""
    parts = _compose_parts(name, cwd, why)
    if parts is None:
        return None
    from . import child_signals

    return child_signals.signal_block(
        "restarted", name, on=parts["on"], issue=parts["issue"],
        extra=[x for x in parts["detail"] if not x.startswith("session: ")],
        protocol=(
            "your child session restarted and picks its run up from flow_status; "
            "nothing is lost. Note it; if it stays silent, the child-stalled "
            "notice follows."))


def compose_group(items: List[Dict[str, Any]]) -> str:
    """One block for several children of one parent restarted by the same
    daemon boot (claunch-0d6c2): one ``child: ...`` line per child, then
    each child's detail lines."""
    from . import child_signals

    lines = ["---",
             "# claunch: child-restarted -- machine-generated, not typed by the user",
             "event: child-restarted",
             f"children: {len(items)}"]
    lines += [it["line"] for it in items]
    lines.append(f"why: {items[0].get('why') or WHY_DAEMON_RESTART}")
    for it in items:
        for d in it.get("detail") or []:
            if not d.startswith("session: "):
                lines.append(f"{it['name']}: {d}")
    lines += [
        "protocol: your child sessions restarted together with the daemon and pick "
        "their runs up from flow_status; nothing is lost. Note them; if one stays "
        "silent, the child-stalled notice follows.",
        "---"]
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


def _found(manager: Any, name: str, why: str) -> Optional[Dict[str, Any]]:
    """The notice record for session ``name``, or None when nobody is owed
    one: no such session, not running now, no parent, no live v2 run, the
    parent's or child's declarations exclude ``restarted``, or parent
    notices are switched off."""
    from . import child_signals, session_state

    try:
        session = manager.get(name)
    except Exception:  # noqa: BLE001
        return None
    if getattr(session, "exited", False):
        return None
    sdef = getattr(session, "sdef", None)
    parent = str(getattr(sdef, "parent", "") or "")
    cwd = str(getattr(sdef, "cwd", "") or "")
    if not parent or not cwd or not session_state.notify_enabled(sdef):
        return None
    try:
        parent_sess = manager.get(parent)
    except Exception:  # noqa: BLE001
        return None
    parent_sdef = getattr(parent_sess, "sdef", None)
    parent_cwd = str(getattr(parent_sdef, "cwd", "") or "")
    if not session_state.notify_enabled(parent_sdef):
        return None
    child_decl = child_signals.to_parent_of(cwd, name)
    parent_decl = child_signals.from_children_of(parent_cwd, parent) if parent_cwd else {}
    if not child_signals.allowed("restarted", child_decl, parent_decl):
        return None
    parts = _compose_parts(name, cwd, why)
    if parts is None:
        return None
    policy = child_signals.receiver_policy(parent_decl)
    text = child_signals.signal_block(
        "restarted", name, on=parts["on"], issue=parts["issue"],
        extra=[x for x in parts["detail"] if not x.startswith("session: ")],
        task=policy["task"] if policy["deliver"] == "task" else "",
        protocol=("your child session restarted and picks its run up from flow_status; "
                  "nothing is lost. Note it; if it stays silent, the child-stalled "
                  "notice follows."))
    return {**parts, "parent": parent, "session": session, "text": text,
            "parent_cwd": parent_cwd, "policy": policy}


def notice_for(manager: Any, name: str, why: str) -> Optional[Tuple[str, str]]:
    """``(parent, text)`` for session ``name``, or None when nobody is owed
    one (no such session, not running now, no parent, no live v2 run)."""
    found = _found(manager, name, why)
    return None if found is None else (found["parent"], found["text"])


def _deliver_item(manager: Any, item: Dict[str, Any]) -> bool:
    """Deliver one notice: with ``deliver: task`` it records the event on the
    parent's run and ends the named task (no terminal text); when the task
    is not active or the report is refused, the terminal text is typed."""
    policy = item.get("policy") or {}
    log.info("child-restarted: %r (%s) -> parent %r", item["name"],
             item.get("why"), item["parent"])
    if policy.get("deliver") == "task":
        from . import child_signals

        if child_signals.deliver_task(
                item.get("parent_cwd") or "", item["parent"], policy.get("task") or "",
                "restarted", item["name"], on=item.get("on") or "",
                issue=item.get("issue") or "", line=item["line"]):
            return True
    return _deliver(manager, item["parent"], item["text"])


def _send(manager: Any, item: Dict[str, Any]) -> bool:
    """Deliver one composed notice unless this incarnation was told already."""
    name, why = item["name"], item["why"]
    if not _claim(manager, name, item["session"]):
        log.info("child-restarted: %r (%s) already told for this incarnation; skipped",
                 name, why)
        return False
    if _deliver_item(manager, item):
        return True
    _unclaim(manager, name, item["session"])
    return False


#: Daemon-restart items waiting for the settle window (per parent): a boot
#: restores children in batches (the restore list, then the delayed queue),
#: and one parent hears of all of them in one block (claunch-0d6c2).
_PENDING: List[Dict[str, Any]] = []
_GROUP_TIMER: Any = None
_GROUP_LOOP: Any = None
_GROUP_LOCK = threading.Lock()


def _group_window() -> float:
    """Seconds a daemon-restart notice waits so the boot's restores gather
    into one block per parent (``child_restart_group_window``, default 10)."""
    try:
        from .. import store

        return max(0.0, float(store.daemon_config().get("child_restart_group_window", 10.0)))
    except Exception:  # noqa: BLE001
        return 10.0


def _flush(manager: Any) -> int:
    """Send what the settle window gathered: one block per parent for its
    restarted children (or each item alone when its policy does not group).
    Other signals (error/gone/stalled) never pass through here -- the
    session_state clock sends them at once, so the window delays nothing
    but the restart notices themselves."""
    global _GROUP_TIMER, _GROUP_LOOP
    with _GROUP_LOCK:
        items, _PENDING[:] = list(_PENDING), []
        _GROUP_TIMER = None
        _GROUP_LOOP = None
    by_parent: Dict[Any, List[Dict[str, Any]]] = {}
    for it in items:
        key = it["parent"] if (it.get("policy") or {}).get("group_restarts", True) else (it["parent"], id(it))
        by_parent.setdefault(key, []).append(it)
    sent = 0
    for group in by_parent.values():
        policy = group[0].get("policy") or {}
        if policy.get("deliver") == "task" and len(group) > 1 \
                and group[0].get("parent_cwd"):
            from . import child_signals

            items = [{"signal": "restarted", "child": it["name"],
                      "on": it.get("on") or "", "issue": it.get("issue") or "",
                      "line": it["line"]} for it in group]
            if child_signals.deliver_tasks(group[0]["parent_cwd"], group[0]["parent"],
                                           policy.get("task") or "", items):
                sent += len(group)
                continue
            for it in group:
                if _deliver(manager, it["parent"], it["text"]):
                    sent += 1
                else:
                    _unclaim(manager, it["name"], it["session"])
            continue
        if len(group) > 1:
            if _deliver(manager, group[0]["parent"], compose_group(group)):
                sent += len(group)
            else:
                for it in group:
                    _unclaim(manager, it["name"], it["session"])
        else:
            for it in group:
                if _deliver_item(manager, it):
                    sent += 1
                else:
                    _unclaim(manager, it["name"], it["session"])
    return sent


def _queue_or_send(manager: Any, item: Dict[str, Any]) -> bool:
    """A daemon-restart notice that groups waits for the settle window (when
    an event loop is running, as in the daemon); everything else goes now."""
    import asyncio

    group = (item["why"] == WHY_DAEMON_RESTART
             and (item.get("policy") or {}).get("group_restarts", True))
    if not group:
        return _send(manager, item)
    if not _claim(manager, item["name"], item["session"]):
        log.info("child-restarted: %r (%s) already told for this incarnation; skipped",
                 item["name"], item["why"])
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    global _GROUP_TIMER, _GROUP_LOOP
    with _GROUP_LOCK:
        _PENDING.append(item)
        if loop is not None and (
                _GROUP_TIMER is None or _GROUP_LOOP is not loop
                or bool(getattr(_GROUP_TIMER, "cancelled", lambda: False)())
                or bool(getattr(loop, "is_closed", lambda: False)())):
            _GROUP_LOOP = loop
            _GROUP_TIMER = loop.call_later(
                _group_window(), lambda: _flush(manager))
    if loop is None:
        return bool(_flush(manager))
    return True


def tell(manager: Any, name: str, why: str) -> bool:
    """Compose and deliver the notice for ``name``; whether one was accepted
    (queued for the settle window on a daemon restart, delivered now
    otherwise)."""
    found = _found(manager, name, why)
    if found is None:
        return False
    return _queue_or_send(manager, found)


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
    on the background pool, the notices queued on the event loop. A daemon
    restart stays in the settle window so the restore list and the delayed
    queue of this same boot arrive together (one block per parent)."""
    from . import pools

    def read() -> List[Dict[str, Any]]:
        found = []
        for name in dict.fromkeys(names):
            try:
                hit = _found(manager, name, why)
            except Exception:  # noqa: BLE001
                log.exception("child-restarted for %r failed", name)
                continue
            if hit is not None:
                found.append(hit)
        return found

    sent = 0
    for item in await pools.background(read):
        sent += bool(_queue_or_send(manager, item))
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
    filed as delayed started now -- a daemon restart for its parent (it
    joins the settle window's block when the window is still open)."""
    def hook(session: Any) -> None:
        tell(manager, session.sdef.name, WHY_DAEMON_RESTART)
    return hook


__all__ = ["WHY_DAEMON_RESTART", "WHY_RESPAWN", "compose", "compose_group", "live_runs",
           "notice_for", "tell", "tell_many", "announce", "respawn_hook", "delayed_hook",
           "_flush"]
