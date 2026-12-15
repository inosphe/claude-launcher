"""What the driver does next, at the head of every ``flow_*`` reply
(claunch-1uvx5.1), and rejections that carry their own correction
(claunch-1uvx5.2).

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

A rejection of ``flow_report``/``flow_select``/``flow_call`` for a wrong
instance, a value that does not match the task's ``returns``, an unknown
option or a missing call parameter keeps its message and adds a ``fix:``
line (:func:`correction`): ``retry`` (the tool and arguments to send, with
the right instance filled from the run and ``<type>`` placeholders where a
value is the driver's to supply), ``expect`` (the schema) and ``open``
(this run's ``next``).
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional

from . import ir

#: Seconds a report's reply waits for a verify it started (runtime runs it on
#: a background thread of this process) before answering ``verifying``. Kept
#: short: the call holds a worker of the daemon's shared MCP pool
#: (``daemon/mcp_endpoint``) while it waits, and every measured verify ended
#: within 1 s.
VERIFY_WAIT = 5.0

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


# ── rejections (claunch-1uvx5.2) ──

_NO_ACTIVE = re.compile(r"^no active (task|choice) '([^']*)'")


def _node_of(ref: str) -> str:
    return ref.rsplit("@", 1)[0] if "@" in ref else ref


def _same_node(items: List[dict], ref: str) -> List[dict]:
    base = _node_of(ref)
    base = base.split("#", 1)[0]
    hits = []
    for t in items:
        node = str(t.get("node") or "")
        if base in (node, node.split("#", 1)[0], str(t.get("label") or "")):
            hits.append(t)
    return hits


def _placeholder(ftype: str) -> str:
    return f"<{ftype}>"


#: What a ``returns`` type name checks (runtime ``_TYPES``), for placeholders.
_CHECKS = {
    "str": lambda v: isinstance(v, str),
    "int": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "float": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "bool": lambda v: isinstance(v, bool),
    "list": lambda v: isinstance(v, list),
    "dict": lambda v: isinstance(v, dict),
    "object": lambda v: isinstance(v, dict),
    "commit": lambda v: isinstance(v, str),
}


def report_fix(args: dict, task: dict) -> Dict[str, Any]:
    """The corrected ``flow_report`` for ``task``: the instance, the outcome,
    and the value with every required field that is missing or of the wrong
    type set to a ``<type>`` placeholder (the driver's to fill)."""
    returns = task.get("returns") if isinstance(task.get("returns"), dict) else {ir.OUTCOME_OK: {}}
    outcome = str(args.get("outcome") or ir.OUTCOME_OK)
    out: Dict[str, Any] = {"expect": returns}
    if outcome not in returns and outcome != ir.OUTCOME_FAIL:
        out["why"] = f"outcome {outcome!r} is not declared: one of {', '.join(returns)} (or fail)"
        return out
    fields = returns.get(outcome) or {}
    value = args.get("value")
    value = dict(value) if isinstance(value, dict) else {}
    fill = []
    for name, ftype in fields.items():
        ftype = str(ftype)
        optional = ftype.endswith("?")
        base = ftype[:-1] if optional else ftype
        have = value.get(name)
        if have is None:
            if not optional:
                value[name] = _placeholder(ftype)
                fill.append(name)
            continue
        check = _CHECKS.get(base)
        if check is not None and not check(have):
            value[name] = _placeholder(ftype)
            fill.append(name)
    retry: Dict[str, Any] = {"node": task.get("instance"), "outcome": outcome, "value": value}
    for k in ("scope", "cwd", "side"):
        if args.get(k):
            retry[k] = args[k]
    out["retry"] = {"tool": "flow_report", "args": retry}
    if args.get("text"):
        out["retry"]["keep"] = ["text"]
    if fill:
        out["fill"] = fill
    out["expect"] = {outcome: fields}
    return out


def correction(tool: str, args: dict, message: str, payload: Optional[dict], *,
               callee_params: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """The ``fix`` a rejection carries, or None when nothing more can be said.

    ``payload`` is the run's status as it stands after the rejection
    (read without a tick); ``callee_params`` the declared params of the
    procedure a refused ``flow_call`` named."""
    if not isinstance(payload, dict):
        return None
    tasks = [t for t in payload.get("tasks") or [] if isinstance(t, dict)]
    choices = [c for c in payload.get("choices") or [] if isinstance(c, dict)]
    ref = str(args.get("node") or "").strip()
    fix: Dict[str, Any] = {}
    m = _NO_ACTIVE.match(message)
    if tool == "flow_report":
        if m or message.startswith(("no task is active", "several tasks are active")):
            hits = _same_node(tasks, ref) if ref else (tasks if len(tasks) == 1 else [])
            if len(hits) == 1:
                fixed = report_fix(args, hits[0])
                fix["why"] = (f"{ref or 'no node'} is not the open instance; the same node is "
                              f"open as {hits[0].get('instance')}") if ref else \
                    f"name the instance: {hits[0].get('instance')}"
                fix["retry"] = fixed.get("retry")
                if fixed.get("fill"):
                    fix["fill"] = fixed["fill"]
                    fix["expect"] = fixed.get("expect")
                if fix["retry"] and args.get("text"):
                    fix["retry"]["keep"] = ["text"]
            elif _same_node(choices, ref):
                c = _same_node(choices, ref)[0]
                fix["why"] = f"{ref} is a choice now: flow_select"
                fix["retry"] = {"tool": "flow_select", "args": {
                    "node": c.get("instance"), "option": "<one of options>",
                    "reason": "<why>"}}
                fix["expect"] = {"options": [o.get("name") for o in c.get("options") or []
                                             if isinstance(o, dict)]}
        elif message.startswith("report for ") and "refused:" in message:
            exact = [t for t in tasks if t.get("instance") == ref]
            hits = exact or (_same_node(tasks, ref) if ref else tasks[:1])
            if len(hits) == 1:
                fix.update(report_fix(args, hits[0]))
                if not fix.get("fill"):
                    # nothing this layer can fill (a question field's shape):
                    # the schema says what the value needs, a retry would not
                    fix.pop("retry", None)
    elif tool == "flow_select":
        if m:
            hits = _same_node(choices, ref)
            if len(hits) == 1:
                fix["why"] = f"{ref} is not the open instance; the same choice is open as " \
                             f"{hits[0].get('instance')}"
                fix["retry"] = {"tool": "flow_select", "args": {**args, "node": hits[0].get("instance")}}
        elif message.startswith("no option "):
            hits = _same_node(choices, ref) if ref else choices[:1]
            if len(hits) == 1:
                fix["expect"] = {"options": [o.get("name") for o in hits[0].get("options") or []
                                             if isinstance(o, dict)]}
                fix["retry"] = {"tool": "flow_select", "args": {
                    **args, "node": hits[0].get("instance"), "option": "<one of options>"}}
    elif tool == "flow_call":
        if message.startswith("missing required param") and callee_params:
            given = args.get("with") if isinstance(args.get("with"), dict) else {}
            known = {}
            for src in ((payload.get("data") or {}).get("inputs"), payload.get("inputs"),
                        payload.get("data")):
                if isinstance(src, dict):
                    for k, v in src.items():
                        known.setdefault(k, v)
            with_ = dict(given)
            fill = []
            expect = {}
            for name, decl in callee_params.items():
                decl = decl if isinstance(decl, dict) else {}
                ftype = str(decl.get("type") or "value")
                req = bool(decl.get("required")) and "default" not in decl
                expect[name] = ftype if req else f"{ftype}?"
                if decl.get("description"):
                    expect[name] += f" -- {str(decl['description'])[:80]}"
                if req and with_.get(name) is None:
                    if known.get(name) not in (None, ""):
                        with_[name] = known[name]
                    else:
                        with_[name] = _placeholder(ftype)
                        fill.append(name)
            fix["retry"] = {"tool": "flow_call", "args": {**args, "with": with_}}
            fix["expect"] = {"with": expect}
            if fill:
                fix["fill"] = fill
    stale = bool(m) or message.startswith(("no task is active", "several tasks are active",
                                           "no choice is active", "several choices are active"))
    if payload.get("status") not in LIVE or not (fix or stale):
        return fix or None
    nxt = next_of(payload)
    if nxt is not None:
        fix["open"] = nxt
    return fix


def fix_line(fix: Dict[str, Any]) -> str:
    """The line a rejection adds: compact JSON after ``fix:``. Placeholders
    ``<type>`` (listed in ``fill``) are the driver's to replace; ``keep``
    names arguments to send again as they were."""
    return "fix: " + json.dumps(fix, ensure_ascii=False, separators=(",", ":"))
