"""The notice a parent change types into the sessions it touches
(claunch-v5cav.3).

A session's parent is one field (``SessionDef.parent``), and it changes on
these paths:

* ``POST /api/sessions/{name}/parent`` -- the web's move, the CLI's
  ``claunch sessions reparent`` and the MCP ``reparent`` tool;
* ``POST /api/sessions/{name}/detach`` -- the web and the MCP ``detach``
  tool;
* ``DELETE /api/sessions/{name}`` and ``DELETE /api/sessions`` -- removing
  an exited record moves its live children up to its own parent
  (:meth:`SessionManager.escalate_children`);
* a quick-fork merge -- the copy's live children go to the session its
  wrap-up went to (:mod:`handoff`);
* an approved adopt request (:mod:`adopt_gate`).

None of the sessions involved sees the change unless something types it in:
the child keeps reporting to a parent it no longer has, the former parent
waits on a report that is not coming, and the new parent does not know it
has a child.

:func:`tell` is the one place these paths send that notice. Two of them
already tell some of the sessions, and those are left out so that nobody is
told twice: an approved adopt request does not call this at all
(:mod:`adopt_gate` tells all three, with the request id and the person's
answer), and a quick-fork merge tells only the moved children (the target's
handoff block already lists them as its children, and the former parent is
the copy, which ends in the same step).

Delivery goes through the daemon's ``notify(to, message) -> bool`` (the
routes pass ``_deliver_to_session``), which refuses an exited or missing
session -- so a session that has ended is not typed into.
"""

from __future__ import annotations

import logging
from typing import Callable, Collection, Dict, Optional

log = logging.getLogger(__name__)

#: ``(session, message) -> delivered``
NotifyFn = Callable[[str, str], bool]

HEAD = "[claunch parent-change]"

#: the three sessions a parent change touches, as :func:`tell` names them
ROLES = ("parent", "previous", "child")


def _by(actor: str) -> str:
    return f"by {actor}" if actor else "by an operator"


def _where(parent: Optional[str]) -> str:
    return f"under {parent}" if parent else "top-level"


def new_parent_message(child: str, previous: Optional[str], actor: str) -> str:
    return (
        f"{HEAD} session {child} (with its subtree) is now your child -- it "
        f"was {_where(previous)}; moved {_by(actor)}. It reports to you from "
        "now on. Its cflow run is unchanged, relation and landing target "
        "included."
    )


def former_parent_message(
    child: str, parent: Optional[str], actor: str
) -> str:
    if parent:
        where = f"was moved under {parent}"
        tail = "Your mesh edge to it was kept."
    else:
        where = "was detached and is top-level now"
        tail = "Your direct parent/child reach to it has ended."
    return (
        f"{HEAD} session {child} (with its subtree) {where} ({_by(actor)}). "
        f"It is no longer your child and will not report to you. {tail}"
    )


def child_message(
    child: str, parent: Optional[str], previous: Optional[str], actor: str
) -> str:
    if parent:
        head = (
            f"{HEAD} you ({child}) were moved, with your subtree, under "
            f"{parent} (you were {_where(previous)}; {_by(actor)}). {parent} "
            "is your parent now: report to it."
        )
    else:
        head = (
            f"{HEAD} you ({child}) were detached from {previous or '?'} and "
            f"are top-level now ({_by(actor)}). You have no parent to report to."
        )
    return (
        f"{head} Your terminal, conversation, mesh handle and cflow run are "
        "unchanged -- the run's relation and landing target too."
    )


def tell(
    notify: Optional[NotifyFn],
    *,
    child: str,
    parent: Optional[str],
    previous: Optional[str],
    actor: str = "",
    roles: Collection[str] = ROLES,
) -> Dict[str, bool]:
    """Tell the new parent, the former parent and the child that ``child``
    moved from ``previous`` to ``parent`` (``None``: detached).

    Returns ``{role: delivered}`` for each role that was addressed --
    ``parent``, ``previous``, ``child``. Nothing is sent when the parent did
    not change (a repeated move). A failed delivery is logged and reported
    as False; the move stands either way. ``roles`` limits who is
    addressed, for a path that already tells the others itself.
    """
    parent = parent or None
    previous = previous or None
    if notify is None or parent == previous:
        return {}

    def say(to: str, message: str) -> bool:
        try:
            return bool(notify(to, message))
        except Exception:  # noqa: BLE001 -- the move stands without the note
            log.exception("could not tell %s about a parent change", to)
            return False

    told: Dict[str, bool] = {}
    if parent and "parent" in roles:
        told["parent"] = say(parent, new_parent_message(child, previous, actor))
    if previous and "previous" in roles:
        told["previous"] = say(
            previous, former_parent_message(child, parent, actor)
        )
    if "child" in roles:
        told["child"] = say(child, child_message(child, parent, previous, actor))
    return told
