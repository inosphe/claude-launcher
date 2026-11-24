"""Whether a v2 run is holding its round in the plan gate's ``pause``.

The round's last step (``improv-worker-v2``의 ``settle/closure-gate``) asks the
person ``pause`` / ``skip`` / ``reject`` when the plan panel still has an
open item after its 60-second wait (claunch-umf88.1). ``pause`` re-enters an
open-ended wait, and the person asked that the session stay unaware of it:
"에이전트에게 넛지되지 않음. 에이전트도 스스로 모르게 대기. 근데 reminder 도
암시적 held 상태로 만들어줘(세션 pause 상태라 held 된것처럼). 사람이 pause
한것처럼 처리하면 복구가 안되니까 다른 경로를 타야해."

So the pause is read off the run itself — the wait node is the marker — and
not off the session's reminder pause (``session.reminders_paused``), which is
what a person's own ``claunch hold``/pause writes and what the wake and
recovery paths consult. Nothing here writes session state: while the run sits
in that wait, the repeating sources are held and the plan pane's blocks are
deferred, and the moment the wait ends both go back to normal by themselves.

Two questions are asked here, and they are not the same one:

``scope_paused`` — the plan gate's ``pause`` alone. It also stops the plan
pane's answers from being typed into the session, on the promise that the
session re-reads the plan when the pause ends; only that node carries the
promise, so only that node may answer True to it.

``scope_on_user_gate`` — any gate only a person releases: an open ``user``
choice, an ask that fell to a human, a halt, the driver's move request, or a
wait on the plan-waiting gate. The person asked that the repeating sources
be held while the session waits on them at all, not only in ``pause``
(claunch-7s4sr, 2026-11-09). Nothing is guessed here either: the judgement
is :func:`.cflow2_web.waits_on_person`, the same one the rail row draws its
``blocking`` flag from, so a gate the dashboard shows as the person's is a
gate whose reminders are held.
"""

from __future__ import annotations

import logging
from typing import Optional

from ..cflow2 import store as cstore

log = logging.getLogger(__name__)

#: Every wait node ``improv-worker-v2`` enters when the person picks ``pause``.
#: The run's active instances name it, so this is the whole test: no flag has
#: to be written or cleared, and a run that leaves the wait is not paused the
#: next time this is asked.
#:
#: Two nodes carry the pause, and they are two different pauses (claunch-y9srj):
#:
#: ``closure-pause-wait`` -- the settle gate's; the plan still owes the user a
#: decision and the pause is "keep waiting for it".
#:
#: ``plan-gate-paused`` -- the start gate's 30-second window, after the user
#: picked ``pause`` there; the plan owes nothing and the pause is "hold the
#: round before it goes on". The same suppression reads correctly for it: the
#: plan pane has nothing new to say (nothing is waiting), and the session is
#: not to be nudged while the person holds it.
PAUSE_NODES = ("closure-pause-wait", "plan-gate-paused")
#: The settle gate's node, kept as the name the docs and tests cite.
PAUSE_NODE = PAUSE_NODES[0]


#: The parent's plan accept (claunch-pubfq). While the child's run stands on
#: it the parent already holds a question about the child's plan, so the
#: plan-change notices to the parent are not sent (they would repeat it).
PARENT_ACCEPT_NODES = ("parent-plan-accept",)


def scope_paused(cwd: Optional[str], scope: Optional[str]) -> bool:
    """Whether the run in ``(cwd, scope)`` is waiting in the plan gate's pause.

    Any failure to read the slot answers False: a pause that cannot be
    measured is not a pause, and holding a session's reminders because its
    run file was unreadable would silence it for the wrong reason.
    """
    return scope_at(cwd, scope, PAUSE_NODES)


def scope_at(cwd: Optional[str], scope: Optional[str], nodes) -> bool:
    """Whether an active instance of the run in ``(cwd, scope)`` is one of
    ``nodes`` (matched on the node id's last segment). Unreadable: False."""
    if not cwd or not scope:
        return False
    try:
        st = cstore.RunStore(cwd, scope)
        if not st.exists():
            return False
        state = st.load_state()
    except Exception:  # noqa: BLE001 - unreadable is not paused
        log.debug("cflow2 pause: cannot read %s in %s", scope, cwd, exc_info=True)
        return False
    inst = state.get("inst") or {}
    if not isinstance(inst, dict):
        return False
    for iid in state.get("active") or []:
        rec = inst.get(iid) or {}
        if not isinstance(rec, dict):
            continue
        node = str(rec.get("node") or "")
        if node.rsplit("/", 1)[-1] in nodes:
            return True
    return False


def session_paused(manager, name: str) -> bool:
    """``scope_paused`` for a managed session, found by its own directory.

    The scope is the session's main slot (``<session>@<daemon>``); the store
    qualifies a bare session name to this daemon's, which is exactly the slot
    a session running here drives.
    """
    try:
        session = manager.get(name)
    except Exception:  # noqa: BLE001 - an unknown session is not paused
        return False
    if getattr(session, "exited", False):
        return False
    cwd = getattr(getattr(session, "sdef", None), "cwd", "") or ""
    return scope_paused(cwd, name)


def session_at_parent_accept(manager, name: str) -> bool:
    """Whether ``name``'s main run stands on the parent's plan accept."""
    try:
        session = manager.get(name)
    except Exception:  # noqa: BLE001 - unknown: not there
        return False
    if getattr(session, "exited", False):
        return False
    cwd = getattr(getattr(session, "sdef", None), "cwd", "") or ""
    return scope_at(cwd, name, PARENT_ACCEPT_NODES)


def scope_on_user_gate(cwd: Optional[str], scope: Optional[str]) -> bool:
    """Whether the run in ``(cwd, scope)`` is stopped on a person's gate.

    Wider than :func:`scope_paused`: the pause node, every open ``user``
    choice, every ask that fell to a human, a halt, the driver's move
    request, and any wait on the plan-waiting gate. The judgement itself is
    :func:`.cflow2_web.waits_on_person`, so the reminder clock and the rail
    row answer "does a person release this run" from one place.
    """
    if not cwd or not scope:
        return False
    try:
        from . import cflow2_web
    except Exception:  # noqa: BLE001 - no web surfaces in this build
        return False
    return cflow2_web.waits_on_person(cwd, scope)


def session_on_user_gate(manager, name: str) -> bool:
    """``scope_on_user_gate`` for a managed session (see :func:`session_paused`)."""
    try:
        session = manager.get(name)
    except Exception:  # noqa: BLE001 - an unknown session owes nobody anything
        return False
    if getattr(session, "exited", False):
        return False
    cwd = getattr(getattr(session, "sdef", None), "cwd", "") or ""
    return scope_on_user_gate(cwd, name)
