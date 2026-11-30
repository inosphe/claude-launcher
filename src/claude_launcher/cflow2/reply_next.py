"""What the driver does next, at the head of every ``flow_*`` reply
(claunch-1uvx5.1).

``next`` (:func:`next_of`; the MCP layer follows a callee or caller run) is an object at a fixed place -- the reply's first
key -- and it is there whether the rest of the reply is whole or a delta
(:mod:`.reply_delta`). It names the one thing the run waits on now:

* ``do: report`` -- an open task: ``instance``, ``label``, its ``returns``
  schema (the report's value fields per outcome) and whether it carries a
  ``call_result``; more open tasks are listed in ``also``;
* ``do: select`` -- the driver's choice: ``instance``, ``options`` (names);
* ``do: person`` -- a person (or the parent) answers: brief them, end the turn;
* ``do: wait`` -- nothing is the driver's: ``on`` (what is open), ``ends``
  (what ends it) and ``call: false`` -- the daemon types a notice into the
  session when the run waits on it again, so no ``flow_status`` call is due;
* ``do: delegate`` -- run the pending sub-agent delegations;
* ``do: done`` -- the run ended (``start`` -- no run here).

The runtime's hint string that ``next`` used to be stays inside it as
``hint``, without the parts its own fields say.

Measured before this change (26 worker sessions, 2026-11-28..30): of 225
``flow_status`` calls made right after a flow_report/flow_call/flow_select
with no message in between, 76 followed a report that finished a callee run
(the driver then read the calling run for its task), 58 followed an inline
``flow_call`` (the driver then read the callee for its first task), and 54
followed a reply whose hint said "call flow_status again later" (a verify, a
wait or a delegation). So ``next`` follows the run the driver acts on next:
a finished callee's reply names the calling run's task (``scope``), an
inline call's reply carries the callee's first task whole, and a report
whose verify finishes within :data:`VERIFY_WAIT` seconds answers after it
(in the measured runs every workspace-restore-check verify took under 1 s).
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from . import ir

#: Seconds a report's reply waits for a verify it started (runtime runs it on
#: a background thread of this process) before answering ``verifying``.
VERIFY_WAIT = 30.0

#: How often that wait reads the run.
VERIFY_POLL = 0.2

#: A live run's statuses (runtime ``LIVE_STATUSES``; pinned by the tests, not
#: imported, as :mod:`.reply_delta` does).
LIVE = ("running", "waiting_approval")

#: Open entries a ``next`` lists past the first.
ALSO_MAX = 4

#: A ``returns`` schema longer than this (as JSON) goes out as its outcome
#: names only; the task in ``tasks`` carries it whole.
RETURNS_MAX = 600

#: The parts of the runtime hint that told the driver to poll: ``next``
#: replaces them with ``call: false``.
POLL_PHRASE = "call flow_status again later"

#: Hint parts ``next``'s own fields say (do/instance/action): left out of ``hint``.
SAID_BY_NEXT = ("do each task, then flow_report", "pick with flow_select",
                "waits fire on their own", "verify commands are running")

WAIT_ENDS = "end your turn: a notice is typed here when the run waits on you again"


def _size(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False))


def _returns(task: dict) -> Any:
    ret = task.get("returns")
    if not isinstance(ret, dict):
        return None
    if _size(ret) > RETURNS_MAX:
        return {"outcomes": list(ret), "whole": "the task's returns in tasks"}
    return ret


def _hint(payload: dict) -> Optional[str]:
    text = payload.get("next")
    if not isinstance(text, str) or not text:
        return None
    kept = [p for p in text.split("; ")
            if POLL_PHRASE not in p and not p.startswith(SAID_BY_NEXT)]
    return "; ".join(kept) or None


def _agent_choice(c: dict) -> bool:
    return (ir.CHOOSER_AGENT in set(c.get("choosers") or [c.get("chooser")])
            and not c.get("held"))


def _task_entry(t: dict) -> Dict[str, Any]:
    out: Dict[str, Any] = {"instance": t.get("instance"), "label": t.get("label")}
    ret = _returns(t)
    if ret is not None:
        out["returns"] = ret
    if t.get("call_result") is not None:
        out["call_result"] = True
    if t.get("calls") and t.get("call_result") is None:
        out["calls"] = t["calls"]
    if t.get("last_verify"):
        out["last_verify"] = True
    return out


def next_of(payload: Any) -> Optional[Dict[str, Any]]:
    """``next`` for one run's status payload (whole or brief)."""
    if not isinstance(payload, dict) or "run" not in payload and "status" not in payload:
        return None
    status = payload.get("status")
    if status == "idle":
        return {"do": "start", "action": payload.get("note") or "no run here"}
    if status not in LIVE:
        # status, outcome and the note are the reply's own fields
        return {"do": "done"}
    hint = _hint(payload)
    held = bool(payload.get("halted")) or (
        isinstance(payload.get("move_request"), dict)
        and not payload["move_request"].get("decision"))
    tasks = [t for t in payload.get("tasks") or [] if isinstance(t, dict)]
    work = [t for t in tasks if not t.get("standby")]
    choices = [c for c in payload.get("choices") or [] if isinstance(c, dict)]
    mine = [c for c in choices if _agent_choice(c) and not c.get("quiet")]
    out = {}
    if held:
        out = {"do": "person", "action": hint or "the run is held for a person"}
    elif work:
        first = work[0]
        out = {"do": "report", **_task_entry(first),
               "action": "flow_report(node=instance, outcome, value per returns[outcome])"}
        rest = [_task_entry(t)["instance"] for t in work[1:]]
        rest += [c.get("instance") for c in mine]
        if rest:
            out["also"] = rest[:ALSO_MAX]
    elif mine:
        c = mine[0]
        out = {"do": "select", "instance": c.get("instance"), "label": c.get("label"),
               "options": [o.get("name") for o in c.get("options") or [] if isinstance(o, dict)],
               "action": "flow_select(node=instance, option, reason)"}
        if len(mine) > 1:
            out["also"] = [x.get("instance") for x in mine[1:ALSO_MAX + 1]]
    elif (payload.get("asks") or payload.get("loop_limits") or payload.get("visit_limits")
          or any(not _agent_choice(c) for c in choices)):
        out = {"do": "person", "on": _open_ids(payload),
               "action": hint or "a person answers; brief them and end your turn"}
    elif any((d or {}).get("status") == "pending" and (d or {}).get("executor") == ir.EXEC_SUBAGENT
             for d in payload.get("delegations") or []):
        out = {"do": "delegate",
               "action": "run each pending delegation's brief in a sub-agent, then "
                         "flow_delegate(delegation, outcome, value)"}
    elif tasks:
        out = {"do": "wait", "on": [t.get("instance") for t in tasks],
               "ends": "a message for the standing task", "call": False,
               "action": "nothing to do until a message arrives; end your turn"}
    else:
        on = _open_ids(payload)
        out = {"do": "wait", "on": on, "ends": _ends(payload), "call": False,
               "action": WAIT_ENDS}
    if hint and out.get("action") != hint and out["do"] not in ("wait",):
        out["hint"] = hint
    return out


def _open_ids(payload: dict) -> List[Any]:
    ids: List[Any] = []
    for field in ("verifying", "waits", "asks"):
        for e in payload.get(field) or []:
            if isinstance(e, dict):
                ids.append(e.get("instance") or e.get("ask"))
    for c in payload.get("choices") or []:
        if isinstance(c, dict):
            ids.append(c.get("instance"))
    for d in payload.get("delegations") or []:
        if isinstance(d, dict) and d.get("status") in ("pending", "queued", "running"):
            ids.append(d.get("id"))
    for c in payload.get("calls") or []:
        if isinstance(c, dict) and c.get("status") == "running":
            ids.append(c.get("id"))
    return [i for i in ids if i][:ALSO_MAX + 1]


def _ends(payload: dict) -> str:
    parts = []
    if payload.get("verifying"):
        parts.append("the verify command exits (pass: the report applies; fail: the task "
                     "comes back with last_verify)")
    for w in payload.get("waits") or []:
        if isinstance(w, dict):
            what = w.get("describe") or w.get("probe") or w.get("kind")
            parts.append(f"{w.get('instance')}: {what}" if what else str(w.get("instance")))
    if any(isinstance(d, dict) and d.get("status") in ("queued", "running")
           for d in payload.get("delegations") or []):
        parts.append("the child session submits its delegation")
    if any(isinstance(c, dict) and c.get("status") == "running"
           for c in payload.get("calls") or []):
        parts.append("the open call's callee run ends")
    if payload.get("waiting_window"):
        parts.append("a held choice's window opens")
    return "; ".join(parts[:ALSO_MAX + 1]) or "the daemon's clock moves the run"


def put_first(out: Any, nxt: Optional[Dict[str, Any]]) -> Any:
    """``out`` with ``nxt`` as its first key (the runtime's hint string it
    replaces is kept inside it as ``hint``)."""
    if not isinstance(out, dict) or nxt is None:
        return out
    return {"next": nxt, **{k: v for k, v in out.items() if k != "next"}}
