"""A run start that failed in a session left without a live run (claunch-jlr6m).

A driver whose run reached ``done`` starts its next run itself (the worker's
``new-task`` end: this run done, then ``flow_start`` in the same turn). When
that start fails -- the definition does not compile, an input is refused --
the session is left holding a finished run and nothing else, which is exactly
the daemon's kill-on-end condition. s7098 (2026-11-18) was ended three minutes
after ``flow_start`` refused ``improv-worker-v2.yaml:255: unknown precheck
'fork'``, and the only trace was the agent's own terminal and ``daemon.log``.

This module is the durable half of the fix: the failed start is written into
the slot it was meant for (``start-failure.json`` beside the run's state), so
the daemon's kill-on-end reads it beside its kill
(:func:`claude_launcher.daemon.cflow_clock._v2_start_failure`) and holds the
end, and the dashboard card the MCP tool raises
(:meth:`claude_launcher.daemon.flow_nudge.NudgeBoard.start_failure`) has the
same sentence behind it.

A record is current only while the slot still holds the run it was written
after (``after_run``): a later start that succeeded put a new run id there,
and the old failure says nothing about it. So nothing has to clear the file.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, Optional

from .. import atomic
from . import store as store_mod

FILE = "start-failure.json"

#: The longest error sentence kept. A compile error is one line; a traceback
#: is not what the person needs on the card.
MAX_ERROR = 1000


def _path(st: "store_mod.RunStore"):
    return st.dir / FILE


def _current_run(st: "store_mod.RunStore") -> Dict[str, Any]:
    try:
        return st.load_state() if st.state_path.exists() else {}
    except Exception:  # noqa: BLE001 -- an unreadable slot holds no run we know
        return {}


def record(cwd: Optional[str], scope: Optional[str], *, workflow: str, error: Any,
           session: str = "", live_statuses=()) -> Optional[Dict[str, Any]]:
    """Write the failed start of ``workflow`` into ``(cwd, scope)``.

    Returns the record, or ``None`` when nothing was written: the slot still
    holds a live run (``status`` in ``live_statuses``), so the session is not
    left runless and there is no ending to hold off.
    """
    st = store_mod.RunStore(cwd, scope)
    state = _current_run(st)
    if state and state.get("status") in tuple(live_statuses or ()):
        return None
    text = " ".join(str(error or "").split()) or type(error).__name__
    if len(text) > MAX_ERROR:
        text = text[:MAX_ERROR - 1] + "…"
    rec = {
        "workflow": str(workflow or "?"),
        "error": text,
        "at": time.time(),
        "after_run": str(state.get("run_id") or "") or None,
        "after_status": state.get("status"),
        "session": session or "",
    }
    path = _path(st)
    path.parent.mkdir(parents=True, exist_ok=True)
    # A pid names a process, not a writer: two threads of one process (one
    # daemon serving many sessions, claunch-2tt2r) would share it.
    with atomic.scratch(path) as tmp:
        tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
        atomic.replace(tmp, path)
    return rec


def current(cwd: Optional[str], scope: Optional[str],
            run_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The failed start recorded in ``(cwd, scope)`` that still stands, or None.

    It stands while the slot holds the run it was written after. With
    ``run_id`` it must also be that run (the kill-on-end of run X asks about
    a start that failed after X).
    """
    st = store_mod.RunStore(cwd, scope)
    try:
        rec = json.loads(_path(st).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict):
        return None
    now_run = str(_current_run(st).get("run_id") or "") or None
    if rec.get("after_run") != now_run:
        return None
    if run_id is not None and rec.get("after_run") != run_id:
        return None
    return rec
