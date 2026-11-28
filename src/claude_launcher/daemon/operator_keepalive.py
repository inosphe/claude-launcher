"""Operator sessions carry keep-alive, granted once (claunch-higqx, claunch-rbl1f).

An operator session is the user's standing window onto the fleet: its run
parks on purpose between passes, and its value is the conversation it has
built up. Both automatic endings would drop that context -- the idle hold
(:mod:`hold`) ends its program after an hour of quiet, and kill-on-end
(:mod:`cflow_clock`) terminates it when its run finishes. ``keep_alive`` is
the one flag both of them read, so this module grants it to every operator
session instead of teaching either clock a second exemption.

The grant is made **once per session**, and the record of it is
:attr:`~.harness.SessionDef.keep_alive_granted`. The flag and the marker answer
different questions: ``keep_alive`` is "it is on now", the marker is "it was
given" (claunch-rbl1f). So this pass turns the flag on only while the marker
is unset, then records the marker and never reads the flag again -- a user who
clears keep-alive on an operator session keeps it cleared, across passes and
across daemon restarts. A session that appears without the marker is granted
on its first pass: that is an upgrade from before the marker existed, or a
mesh ``operator`` role given after the session was created.

A marker-less session whose flag is already on is granted in place -- the
marker is recorded and the flag is left as it was, so a state somebody had
already cleared is not switched back on by the migration.

Which sessions are operators is :func:`resume.operator_sessions`'s answer:
bound to an Operator v2 record, or holding the ``operator`` role on a mesh.
The grant is applied where the daemon can see a new operator appear -- right
after an Operator v2 start binds its session, once at daemon start, and at
the top of every idle-hold pass (which also catches a mesh role given after
the session was created).
"""

from __future__ import annotations

import logging
from typing import List

from . import resume

log = logging.getLogger(__name__)


def _candidate(session) -> bool:
    """Live, or held (a held record comes back on its first use)."""
    if getattr(session, "kill_requested", False):
        return False
    return not session.exited or bool(getattr(session, "held_at", None))


def ensure(manager, *, operators=None, mesh_mgr=None) -> List[str]:
    """Grant ``keep_alive`` once to every operator session that lacks the
    grant; the names granted this pass. Never raises: an unreadable reader
    means no change this pass."""
    try:
        unmarked = [
            s.sdef.name for s in manager.list()
            if _candidate(s) and not getattr(s.sdef, "keep_alive_granted", False)
        ]
        names = resume.operator_sessions(
            unmarked, operators=operators, mesh_mgr=mesh_mgr
        )
    except Exception:  # noqa: BLE001 -- the callers are clocks and a route
        log.exception("operator keep-alive: sessions unreadable")
        return []
    changed: List[str] = []
    for name in names:
        try:
            session = manager.get(name)
            # The grant turns the flag on only when it is off; a marker-less
            # session that already carries it keeps the state it has, and the
            # marker alone is written (the upgrade path, claunch-rbl1f).
            if not getattr(session.sdef, "keep_alive", False):
                manager.set_keep_alive(name, True)
            manager.set_keep_alive_granted(name, True)
        except Exception:  # noqa: BLE001 -- one session must not stop the rest
            log.exception("operator keep-alive of %r failed", name)
            continue
        changed.append(name)
    if changed:
        log.info("operator keep-alive granted: %s", ", ".join(changed))
    return changed
