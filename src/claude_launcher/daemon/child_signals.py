"""Parent-child signals (claunch-0d6c2): one default implementation in
:mod:`session_state`, specialized by a workflow's ``to_parent`` and
``from_children`` declarations.

A child run's ``to_parent`` says what it tells its parent session -- the
signals (``stalled``, ``error``, ``gone``, ``restarted``, ``result-ready``,
``window-reclaimed``), the stalled threshold and how it is measured, and what
is suppressed (issue labels, waiting nodes). A parent run's ``from_children``
says which signals it receives and where they go: typed into the parent's
terminal, or recorded as an event for a named task (``deliver: task``).

The declarations live in the run's snapshot ``chart.json`` (``ir.Chart``
fields, written by the frontend and by ``runtime.update_definition``), and are
read again on every tick: a definition update that adds or changes one takes
effect on the next pass. A run whose snapshot has no declaration (a run that
was started before the declarations existed, or a workflow that writes none)
gets the default: signals error/gone/stalled, stalled after
``session_stall_after`` seconds at one run wait, terminal delivery.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from typing import Any, Dict, List, Optional, Tuple

from ..cflow2 import frontend

log = logging.getLogger(__name__)

DEFAULT_TO_PARENT_SIGNALS = tuple(frontend.DEFAULT_TO_PARENT_SIGNALS)
DEFAULT_FROM_CHILDREN_SIGNALS = tuple(frontend.DEFAULT_FROM_CHILDREN_SIGNALS)
DEFAULT_SUPPRESS_LABELS = tuple(frontend.DEFAULT_SUPPRESS_LABELS)

#: (path, mtime_ns, size) -> (to_parent, from_children, issue) of a snapshot.
_CACHE: Dict[Tuple[str, int, int], Tuple[dict, dict, str]] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_MAX = 512


def snapshot_decl(cwd: str, scope: str) -> Tuple[dict, dict, str]:
    """``(to_parent, from_children, issue)`` of the run ``(cwd, scope)``'s
    snapshot chart; ``({}, {}, "")`` when there is no run or no snapshot."""
    if not cwd or not scope:
        return {}, {}, ""
    try:
        from ..cflow2.store import RunStore

        path = RunStore(cwd, scope).chart_path
        st = os.stat(path)
    except Exception:  # noqa: BLE001 - no run, no snapshot
        return {}, {}, ""
    key = (str(path), st.st_mtime_ns, st.st_size)
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
    if hit is None:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}, {}, ""
        hit = (dict(raw.get("to_parent") or {}), dict(raw.get("from_children") or {}), "")
        with _CACHE_LOCK:
            _CACHE[key] = hit
            while len(_CACHE) > _CACHE_MAX:
                _CACHE.pop(next(iter(_CACHE)))
    return hit


def issue_of(cwd: str, scope: str) -> str:
    """The issue a run works on: a called procedure's ``issue`` param, else
    the run's ``issue`` start input (read from the run state)."""
    if not cwd or not scope:
        return ""
    try:
        from ..cflow2.store import RunStore

        st = RunStore(cwd, scope).load_state()
    except Exception:  # noqa: BLE001 - no run, unreadable state
        return ""
    params = st.get("params") if isinstance(st.get("params"), dict) else {}
    if params.get("issue"):
        return str(params["issue"])
    data = st.get("data") if isinstance(st.get("data"), dict) else {}
    inputs = data.get("inputs") if isinstance(data.get("inputs"), dict) else {}
    return str(inputs.get("issue") or "")


def to_parent_of(cwd: str, scope: str) -> dict:
    """The ``to_parent`` declaration of run ``(cwd, scope)``; ``{}`` when
    none. A called run without its own declaration takes the driver
    session's main run declaration (the main run's scope is the session)."""
    decl, _, _ = snapshot_decl(cwd, scope)
    if decl:
        return decl
    main = _main_scope(scope)
    if main and main != scope:
        decl, _, _ = snapshot_decl(cwd, main)
        return decl
    return {}


def from_children_of(cwd: str, session: str) -> dict:
    """The ``from_children`` declaration a parent session's main run carries;
    ``{}`` when none."""
    _, decl, _ = snapshot_decl(cwd, session)
    return decl


def _main_scope(scope: str) -> str:
    try:
        from ..cflow2 import store as cstore

        return cstore.session_of(scope)
    except Exception:  # noqa: BLE001
        return scope.split("~", 1)[0]


def stalled_after(decl: dict, config_value: float) -> float:
    """The stalled threshold for a child with ``to_parent`` ``decl``."""
    st = decl.get("stalled") or {}
    after = st.get("after") if isinstance(st, dict) else None
    return float(after) if after is not None else float(config_value)


def sender_policy(decl: dict) -> Dict[str, Any]:
    """What a child declaring ``decl`` (or ``{}`` for the default) sends."""
    if not decl:
        return {"declared": False, "signals": list(DEFAULT_TO_PARENT_SIGNALS),
                "after": None, "measure": "run-wait", "deepest_call": True,
                "ignore_screen_only": True,
                "suppress": {"labels": list(DEFAULT_SUPPRESS_LABELS),
                             "nodes": [], "on_waits": []}}
    st = decl.get("stalled") or {}
    sup = st.get("suppress") or {}
    return {"declared": True,
            "signals": list(decl.get("signals") or DEFAULT_TO_PARENT_SIGNALS),
            "after": st.get("after"), "measure": st.get("measure") or "run-wait",
            "deepest_call": bool(st.get("deepest_call", True)),
            "ignore_screen_only": bool(st.get("ignore_screen_only", True)),
            "suppress": {"labels": list(sup.get("labels") or []),
                         "nodes": list(sup.get("nodes") or []),
                         "on_waits": list(sup.get("on_waits") or [])}}


def receiver_policy(decl: dict) -> Dict[str, Any]:
    """What a parent declaring ``decl`` (or ``{}`` for the default) receives."""
    if not decl:
        return {"declared": False, "signals": list(DEFAULT_FROM_CHILDREN_SIGNALS),
                "deliver": "terminal", "task": "", "group_restarts": True}
    return {"declared": True,
            "signals": list(decl.get("signals") or DEFAULT_FROM_CHILDREN_SIGNALS),
            "deliver": decl.get("deliver") or "terminal",
            "task": str(decl.get("task") or ""),
            "group_restarts": bool(decl.get("group_restarts", True))}


def allowed(signal: str, child_decl: dict, parent_decl: dict) -> bool:
    """Whether ``signal`` from a child with ``child_decl`` reaches a parent
    with ``parent_decl``: both sides must name it (the defaults stand in for
    a side that declares nothing)."""
    return (signal in sender_policy(child_decl)["signals"]
            and signal in receiver_policy(parent_decl)["signals"])


def run_wait_reset(name: str) -> Optional[float]:
    """The time a ``window-reclaimed`` signal asked the stalled clock of
    ``name`` to start over, popped once so the cflow2 clock restarts its
    idle count for the same wait (claunch-0d6c2: no second notice for the
    same event)."""
    from . import session_state

    return session_state.take_run_wait_reset(name)


def deliver_tasks(parent_cwd: str, parent: str, task: str,
                  items: List[Dict[str, str]]) -> bool:
    """Record each signal on the parent's run and end the named task with
    them (``from_children.deliver: task``). Each item carries ``signal``,
    ``child``, ``on``, ``issue`` and ``line``. The task's ``event`` value is
    the one line of each item (joined when a daemon-restart group sends
    several at once). True when the task was ended -- the parent's driver
    reads the event lines from the task result and the journal notes, and
    no terminal text is typed. False when the task is not active now or the
    report is refused: the caller types the terminal block instead, so a
    signal is never lost."""
    if not parent_cwd or not parent or not task or not items:
        return False
    try:
        from ..cflow2 import runtime

        for it in items:
            runtime.note("children_signal", cwd=parent_cwd, scope=parent,
                         child=it.get("child") or "", signal=it.get("signal") or "",
                         on=it.get("on") or "-", issue=it.get("issue") or "",
                         task=task, line=it.get("line") or "")
    except Exception:  # noqa: BLE001 - the report below still tries
        log.debug("child_signals: recording the events for %r failed", parent,
                  exc_info=True)
    try:
        from ..cflow2 import runtime

        event = "\n".join(it.get("line") or "" for it in items)
        runtime.report(task, "ok", {"event": event}, cwd=parent_cwd, scope=parent)
        return True
    except Exception as exc:  # noqa: BLE001 - task busy/absent: terminal fallback
        log.debug("child_signals: reporting to %r on %r failed (%s); "
                  "terminal notice instead", parent, task, exc)
        return False


def deliver_task(parent_cwd: str, parent: str, task: str, signal: str, child: str, *,
                 on: str = "", issue: str = "", line: str) -> bool:
    """:func:`deliver_tasks` for one signal."""
    return deliver_tasks(parent_cwd, parent, task,
                         [{"signal": signal, "child": child, "on": on,
                           "issue": issue, "line": line}])


def run_wait_line(wait_names: List[str], scope: str = "") -> str:
    """The ``on: run:<wait>`` value of a wait: its labels, else its scope."""
    name = ", ".join(str(x) for x in wait_names if x) or scope or "-"
    return f"run:{name}"


def signal_summary_line(signal: str, child: str, on: str = "", issue: str = "") -> str:
    """The one line every child signal carries (sched th-e8db67 m-13eace91,
    order per m-33bc4b39): ``signal · issue · child · on``. All four fields
    are always present (``issue: -`` / ``on: -`` when empty), so a reader can
    act on the line without asking again."""
    return " · ".join([f"signal: {signal}", f"issue: {issue or '-'}",
                       f"child: {child}", f"on: {on or '-'}"])


def signal_block(signal: str, child: str, *, on: str = "", issue: str = "",
                 extra: Optional[List[str]] = None, task: str = "",
                 protocol: str = "") -> str:
    """A child signal as the parent's terminal reads it: the one line
    :func:`signal_summary_line`, then any detail lines."""
    lines = [
        "---",
        f"# claunch: child-{signal} -- machine-generated, not typed by the user",
        f"event: child-{signal}",
        signal_summary_line(signal, child, on, issue),
    ]
    if task:
        lines.append(f"task: {task}")
    lines += [str(x) for x in (extra or [])]
    lines += [
        protocol or ("protocol: your child session sent this signal; the daemon "
                     "sends it once per wait/turn. Check on it (a mesh message, "
                     "`children`) or tell the user."),
        "---",
    ]
    return "\n".join(lines)
