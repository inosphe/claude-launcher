"""A cflow v2 run gate posted into a session thread (claunch-1kd6q).

A parent session may post a child's gate as well as its own (claunch-sfyz8):
the child has to be one the parent is already the one to answer -- a live or
held child ``flow_gates`` lists -- and the child's own directory is what the
gate is read from. That is what lets a parent hand its children's pending
questions to the person in one place instead of describing them in prose.

The agent's ``thread_ask`` may name an open gate of its own run instead of
writing a free-form question: ``gate`` is the ask's id (``ask2-...``) or a
``chooser: user`` choice's instance. This module (a) reads that gate out of the
run and turns it into a thread entry -- a short description and the buttons the
run panel or the notification card would show, (b) applies the person's answer
through the same path those surfaces use (``asks.human_approve`` for an ask,
``runtime.select`` with ``CALLER_USER`` for a choice), and (c) tells a reader
whether a gate entry is still open, so a card the person answered in the run
panel does not keep offering buttons here.

The run is the authority, never the entry: the entry keeps a snapshot of the
gate for the pane to draw, and the answer is validated by the run at the moment
the person presses.

Only the two gates a thread can present as question-and-buttons are handled --
an open ask and a ``chooser: user`` choice. A move request, a loop or visit
limit is answered through its own run-page control and is not posted here.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Tuple

from ..cflow2 import asks as cflow_asks
from ..cflow2 import ir as cflow_ir
from ..cflow2 import runtime as cflow_runtime
from ..cflow2 import store as cflow_store
from ..threads import store as thread_store

KIND_ASK = "ask"
KIND_CHOICE = "choice"

#: What is typed into the session when a person answers a gate from its thread.
NUDGE_ANSWERED = (
    "cflow2: a person answered this run's gate in a session thread "
    "({what}) -- call flow_status and continue"
)


def _error(message: str) -> thread_store.ThreadError:
    """The thread layer's own error type: the route maps it (and only it) to a
    JSON status, so a run-side refusal must arrive as one of these or it would
    leave the handler as a 500."""
    return thread_store.ThreadError(message)


def _run_status(cwd: str, scope: str) -> Dict[str, Any]:
    try:
        return cflow_runtime.status(cwd=cwd, scope=scope, tick=False)
    except (cflow_runtime.FlowError, cflow_store.StoreError) as exc:
        raise _error(f"cannot read the run at {scope!r}: {exc}") from None


def _find_ask(payload: Dict[str, Any], wanted: str) -> Optional[Dict[str, Any]]:
    for a in payload.get("asks") or []:
        if wanted in (a.get("ask"), a.get("instance")):
            return a
    # A label is a convenience for a caller that read flow_status by eye; it is
    # only accepted while it names exactly one open ask.
    by_label = [a for a in payload.get("asks") or []
                if wanted and wanted in (a.get("label"), a.get("node"))]
    return by_label[0] if len(by_label) == 1 else None


def _is_person_choice(c: Dict[str, Any]) -> bool:
    """Whether a payload choice is a person's -- read from the set the runtime
    now carries (``choosers``), falling back to the single string a payload
    written before ``chooser: [user, parent]`` existed still has."""
    return cflow_ir.CHOOSER_USER in set(c.get("choosers") or [c.get("chooser") or ""])


def _find_choice(payload: Dict[str, Any], wanted: str) -> Optional[Dict[str, Any]]:
    for c in payload.get("choices") or []:
        if not _is_person_choice(c):
            continue
        if wanted in (c.get("instance"),):
            return c
    by_label = [c for c in payload.get("choices") or []
                if _is_person_choice(c)
                and wanted and wanted in (c.get("label"), c.get("node"))]
    return by_label[0] if len(by_label) == 1 else None


def _options_of(gate: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for o in gate.get("options") or []:
        name = str(o.get("name") or "")
        if not name:
            continue
        out.append({"name": name, "description": str(o.get("description") or ""),
                    **cflow_runtime.option_view(o),
                    "unavailable": name in set(gate.get("unavailable") or [])})
    return out


def children_of(manager: Any, session: str) -> Dict[str, str]:
    """``{name: cwd}`` of ``session``'s children whose gate it may post.

    The set is ``flow_gates``' own (``cflow2/mcp._live_children``): a child
    that is still running, and one that exited while held -- a hold stops the
    child's program, not its run, and its question stays open for the parent
    (claunch-7vf2z). A child whose directory is unknown is left out: its run
    cannot be read from here."""
    out: Dict[str, str] = {}
    try:
        names = manager.children(session)
    except Exception:  # noqa: BLE001 - no manager, no child run to post
        return out
    for name in names:
        try:
            sess = manager.get(name)
            sdef = sess.sdef
        except Exception:  # noqa: BLE001
            continue
        ended = bool(getattr(sess, "exited", False))
        held = ended and bool(getattr(sess, "held_at", None))
        if ended and not held:
            continue
        cwd = str(getattr(sdef, "cwd", "") or "").strip()
        if cwd:
            out[str(getattr(sdef, "name", name) or name)] = cwd
    return out


def _child_scope(scope: str, own: str, children: Dict[str, str]) -> Tuple[str, str]:
    """``(child, cwd)`` for a gate the asking session posts for a child of it.

    Only a child ``children`` carries is accepted -- the range ``flow_gates``
    lists -- and only its main run: a side or nested run of a child is not
    what the parent is shown there."""
    child = cflow_store.session_of(scope)
    # A child on another daemon is not this daemon's to read, even when the
    # name matches one of this session's children.
    if not cflow_store.is_own(scope) or child not in children:
        raise _error(
            f"a thread posts a gate of your own run or of a child's run: {scope!r} is "
            f"neither {own!r} nor a live child of it (flow_gates lists the children whose "
            "gates you may post)")
    if cflow_store.side_of(scope) is not None or cflow_store.NESTED_SEP in str(scope):
        raise _error(f"only a child's main run carries a gate a thread can post: {scope!r}")
    return child, children[child]


def resolve(owner: str, spec: Any, *, cwd: Optional[str] = None,
            children: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """The gate ``spec`` names, as the snapshot a thread entry keeps.

    ``spec`` is the gate id, or ``{"gate": id, "cwd": ..., "scope": ...}``. The
    run is the asking session's own -- every one of its slots: its main run, a
    side run or a nested delegation run under them -- so an agent cannot post a
    gate of somebody else's run by naming it (claunch-1kd6q.1). ``cwd``
    defaults to the caller's working directory (the MCP tool sends it) and
    ``scope`` to ``owner`` (qualified by this daemon).

    A parent may also post a gate of a **child's** run (claunch-sfyz8): the
    child must be one ``children`` carries -- the live or held children
    ``flow_gates`` lists, which the parent is already the one to answer -- and
    its own directory is read from that map, not from the caller's. That is
    the same range as ``flow_gates``, so the thread and the run panel offer the
    same gates.
    """
    child = ""
    if isinstance(spec, dict):
        wanted = str(spec.get("gate") or spec.get("ask") or spec.get("choice") or "").strip()
        cwd = str(spec.get("cwd") or "").strip() or cwd
        child = str(spec.get("child") or "").strip()
        scope = str(spec.get("scope") or "").strip() or child or owner
    else:
        wanted = str(spec or "").strip()
        scope = owner
    if not wanted:
        raise _error("gate is required: the ask id (ask2-...) or a user choice's instance")
    cwd = cwd or os.getcwd()
    try:
        scope = cflow_store.normalize_scope(scope)
        own = cflow_store.normalize_scope(owner)
    except cflow_store.StoreError as exc:
        raise _error(str(exc)) from None
    mine = (cflow_store.session_of(scope) == cflow_store.session_of(own)
            and cflow_store.is_own(scope))
    if not mine:
        child, cwd = _child_scope(scope, own, children or {})
    else:
        child = ""

    payload = _run_status(cwd, scope)
    if payload.get("status") not in cflow_runtime.LIVE_STATUSES:
        raise _error(f"the run at {scope!r} is not live (status {payload.get('status')!r}); "
                     "nothing is waiting on a person there")

    ask = _find_ask(payload, wanted)
    choice = None if ask else _find_choice(payload, wanted)
    if not ask and not choice:
        raise _error(f"no open gate {wanted!r} on the run at {scope!r} -- it may have been "
                     "answered, or it is a choice only the agent may take. Call flow_status "
                     "for what is open now")

    common = {
        "run": payload.get("run"), "workflow": payload.get("workflow"),
        "cwd": str(cflow_store.resolve_cwd(cwd)), "scope": scope,
        "child": child or None,
        "opened_at": (ask or choice).get("opened_at"),
        "result": None,
    }
    if ask:
        return {**common, "kind": KIND_ASK, "ask": ask.get("ask"),
                "instance": ask.get("instance"), "label": ask.get("label"),
                "prompt": ask.get("prompt") or "", "title": ask.get("title"),
                "options": [{"name": o.get("name"), "description": o.get("description") or "",
                             **cflow_runtime.option_view(o)}
                            for o in ask.get("options") or []],
                "unavailable": [], "resolution": ask.get("resolution"),
                "require_reason": False, "urgent": bool(ask.get("urgent"))}
    unavailable = [str(u) for u in choice.get("unavailable") or []]
    return {**common, "kind": KIND_CHOICE, "ask": None,
            "instance": choice.get("instance"), "label": choice.get("label"),
            "prompt": choice.get("prompt") or "", "title": None,
            "options": [{"name": o.get("name"), "description": o.get("description") or "",
                         **cflow_runtime.option_view(o)}
                        for o in choice.get("options") or []],
            "unavailable": unavailable, "resolution": None,
            "require_reason": bool(choice.get("require_reason")),
            "urgent": False}


def render(gate: Dict[str, Any]) -> Tuple[str, str, List[str]]:
    """``(text, type, choices)`` for the thread entry the gate becomes.

    The text is the short description the pane shows above the buttons; the
    type and choices are the ask contract the store validates the answer
    against. A gate whose answer set the thread cannot draw (one option, more
    than ten, or a name too long for the ask schema) is refused here with the
    reason, rather than posted as a card that cannot be answered.
    """
    from . import threads_api   # lazy: threads_api imports this module

    options = _options_of(gate)
    names = [o["name"] for o in options]
    label = gate.get("label") or gate.get("instance") or ""
    prompt = (gate.get("prompt") or "").strip()
    # A gate of a child's run names the child: the pane shows several threads'
    # worth of questions, and "which session is waiting" is the first thing the
    # person needs (claunch-sfyz8).
    who = f"**{gate['child']}** · " if gate.get("child") else ""
    head = f"{who}**{label}** — {prompt}" if prompt else f"{who}**{label}**"
    lines = [head]
    if any(o["description"] or o["unavailable"] for o in options):
        for o in options:
            note = f" — {o['description']}" if o["description"] else ""
            if o["unavailable"]:
                note += " (지금은 선택 불가)"
            lines.append(f"- `{o['name']}`{note}")
    where = f"cflow2 런 `{gate.get('scope')}`"
    if gate.get("workflow"):
        where += f" · {gate['workflow']}"
    lines.append(where)

    if gate.get("kind") == KIND_ASK and set(names) == {cflow_runtime.ASK_APPROVE,
                                                       cflow_runtime.ASK_DECLINE}:
        return "\n".join(lines), "approve", []
    # Only the options the run would take now are the ask's contract: the pane
    # draws the unavailable ones disabled, and the store refuses them.
    choices = [o["name"] for o in options if not o["unavailable"]]
    if not (threads_api.ASK_CHOICES_MIN <= len(choices) <= threads_api.ASK_CHOICES_MAX):
        raise _error(
            f"this gate offers {len(choices)} option(s) that can be taken now; a thread card draws "
            f"{threads_api.ASK_CHOICES_MIN}..{threads_api.ASK_CHOICES_MAX}. Answer it in the run "
            "panel, or ask the person with qa_ask instead")
    if any(len(n) > threads_api.ASK_CHOICE_MAX for n in choices):
        raise _error("an option name is too long for a thread card; answer this gate in the run panel")
    return "\n".join(lines), "choice", choices


def apply(gate: Dict[str, Any], decision: Optional[str], note: Optional[str] = None) -> Dict[str, Any]:
    """Apply the person's ``decision`` to the run and return its receipt.

    The same calls the run panel makes: ``asks.human_approve`` (a person's
    answer to an ask, which also withdraws a routed question and wakes the
    driver) and ``runtime.select`` with ``CALLER_USER``. A gate that closed in
    the meantime is refused with the run's own reason.
    """
    cwd, scope = gate.get("cwd"), gate.get("scope")
    if not cwd or not scope:
        raise _error("the gate entry does not name its run")
    reason = (note or "").strip() or None
    try:
        if gate.get("kind") == KIND_ASK:
            deny = decision in ("deny", cflow_runtime.ASK_DECLINE)
            given = None if decision in ("approve", "deny", cflow_runtime.ASK_DECLINE) else decision
            payload = cflow_asks.human_approve(
                gate.get("instance"), decision=given, decline=deny, reason=reason,
                by="user", cwd=cwd, scope=scope)
            answered = payload.get("answered") or {}
            receipt = {"kind": KIND_ASK, "decision": decision,
                       "ask": answered.get("ask") or gate.get("ask"),
                       "run": payload.get("run") or gate.get("run"),
                       "run_status": payload.get("status")}
        else:
            payload = cflow_runtime.select(gate.get("instance"), str(decision or ""), reason,
                                           caller=cflow_runtime.CALLER_USER, cwd=cwd, scope=scope)
            try:
                cflow_asks.nudge_driver(
                    NUDGE_ANSWERED.format(what=f"{gate.get('label') or gate.get('instance')}: "
                                               f"{decision}"), cwd=cwd, scope=scope)
            except Exception:  # noqa: BLE001 - the answer is recorded either way
                pass
            receipt = {"kind": KIND_CHOICE, "decision": decision,
                       "run": payload.get("run") or gate.get("run"),
                       "run_status": payload.get("status")}
    except (cflow_runtime.FlowError, cflow_store.StoreError) as exc:
        raise thread_store.Conflict(str(exc)) from None
    return receipt


def states_of(gates: List[dict]) -> List[str]:
    """The state of each gate entry, in order: ``open``/``closed``/``answered``/
    ``unknown`` (claunch-8aw16.1).

    This is the one place that decides whether a run still waits on a gate, and
    it marks each entry it is given (``gate["state"]``) as a side effect so a
    caller can annotate a response copy without reading the answer twice. The
    run is the authority: an entry carrying the run's receipt is ``answered``,
    a run this host cannot read is ``unknown``, a run that is no longer live is
    ``closed``, and a live run that no longer lists the gate is ``closed`` too.

    Two layers ask the same question and must not grow two answers: the thread
    read annotates the cards it draws (:func:`annotate`), and the 「답변 대기」
    aggregates drop the asks whose gate is closed (:mod:`daemon.threads_api`).
    A caller outside those two — a nudge that should stop once the gate is gone,
    for one — can use this directly and does not have to re-derive the rule.

    Entries are read in batches: one run-status read per (cwd, scope) pair,
    never one per gate.
    """
    out: List[str] = []
    groups: Dict[Tuple[str, str], List[int]] = {}
    for i, gate in enumerate(gates):
        if not isinstance(gate, dict):
            out.append("unknown")
            continue
        out.append("")
        if gate.get("result"):
            gate["state"] = "answered"
            out[-1] = "answered"
            continue
        groups.setdefault((gate.get("cwd") or "", gate.get("scope") or ""), []).append(i)
    for (cwd, scope), indexes in groups.items():
        if not cwd or not scope:
            for i in indexes:
                gates[i].setdefault("state", "unknown")
                out[i] = gates[i]["state"]
            continue
        try:
            payload = cflow_runtime.status(cwd=cwd, scope=scope, tick=False)
            readable = True
        except Exception:  # noqa: BLE001 - an unreadable run is not a closed gate
            payload, readable = None, False
        live = bool(payload and payload.get("status") in cflow_runtime.LIVE_STATUSES)
        asks = {a.get("ask") for a in (payload or {}).get("asks") or []}
        choices = {c.get("instance") for c in (payload or {}).get("choices") or []}
        for i in indexes:
            gate = gates[i]
            if not readable:
                # The read failed, so this host does not know whether the run
                # still waits on it. Folding that into ``closed`` (what the
                # bare ``live`` check did) hides a question that may still be
                # open -- a status read takes no lock (`tick=False`), so a
                # driver writing state at that moment can raise -- and makes
                # the card say the gate was handled when nobody knows it was.
                # ``unknown`` keeps the ask in the 「답변 대기」 list and the
                # card draws the pane's "read it in the run panel" line.
                state = "unknown"
            elif not live:
                state = "closed"
            elif gate.get("kind") == KIND_ASK:
                state = "open" if gate.get("ask") in asks else "closed"
            else:
                state = "open" if gate.get("instance") in choices else "closed"
            gate["state"] = state
            out[i] = state
    return out


def still_waited(states: List[str]) -> List[bool]:
    """Which gates a run still waits on, given :func:`states_of`'s answer.

    ``closed`` and ``answered`` are both settled: the 「답변 대기」 list counts
    only a gate the person can still press. ``unknown`` stays counted — an
    unreadable run is not evidence that the question went away.
    """
    return [state not in ("closed", "answered") for state in states]


def annotate(messages: List[dict]) -> None:
    """Mark each gate entry in a thread read ``open`` or ``closed``.

    The pane's poll reads the thread, so this is where a gate the person
    answered in the run panel (or one whose run moved on) stops offering
    buttons. It is done on the response copy only: the stored entry keeps the
    person's answer and the run's receipt, and the run stays the authority.
    """
    gates = [gate for m in messages
             if isinstance(gate := (m.get("data") or {}).get("gate"), dict)]
    states_of(gates)
