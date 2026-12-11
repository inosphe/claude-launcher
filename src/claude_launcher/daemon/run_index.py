"""The daemon's one cflow2 run index (claunch-gq6pq).

:class:`cflow_clock._V2Index` keeps each run's judged fields while the run's
file is unchanged. Before this module every clock that needed runs read them
on its own: the run event clock through its own index, and the git activity,
landing audit and merge train clocks through :func:`merge_status.leader_runs`,
which read the state of every run of every session that is not archived
(2,619 state reads and 2.8 s CPU per git activity pass on 2026-12-11, 3,829
session records over 1,316 runs in one checkout).

:func:`install` makes one index for the daemon, shared by those readers, and
registers it as a ``RunStore`` commit listener so the daemon's own writes
reach it at once. :func:`tier_of` names how often a run is checked, by the
state of the session that drives it (``cflow_clock.TIER_RECHECK``):

* ``live`` -- running or delayed, a session this daemon has no record of,
  or a run another daemon owns: every pass, as before;
* ``rest`` -- held, paused or failed: every 300 s;
* ``frozen`` -- killed or archived: every 1800 s.

A session that moves from one tier to another has its runs checked on the
next pass. Outside the daemon (a test, the CLI) nothing is installed and
every reader reads the files as it did.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from ..cflow2 import store as cflow2_store
from . import session as session_mod

_TIERS = {
    session_mod.CATEGORY_RUNNING: "live",
    session_mod.CATEGORY_DELAYED: "live",
    session_mod.CATEGORY_HOLD: "rest",
    session_mod.CATEGORY_PAUSED: "rest",
    session_mod.CATEGORY_FAILED: "rest",
    session_mod.CATEGORY_KILLED: "frozen",
    session_mod.CATEGORY_ARCHIVED: "frozen",
}

_index: Any = None


def tier_of(manager) -> Callable[[str], str]:
    """``scope -> tier`` over ``manager``'s records."""
    sessions = getattr(manager, "_sessions", None)

    def tier(scope: str) -> str:
        if not cflow2_store.is_own(scope):
            return "live"
        record = sessions.get(cflow2_store.session_of(scope)) if sessions is not None else None
        if record is None:
            return "live"
        return _TIERS.get(session_mod.session_category(record), "live")

    return tier


def install(manager, cache: Any = None) -> Any:
    """The daemon's index over ``manager``'s sessions, made current.
    ``cache`` (:class:`.run_cache.RunCache`) seeds it with the slots an
    earlier daemon start read and keeps what this one reads
    (claunch-l2jh0.1)."""
    from .cflow_clock import _V2Index

    global _index
    uninstall()
    _index = _V2Index(tier_of=tier_of(manager), cache=cache)
    cflow2_store.add_commit_listener(_index.invalidate)
    return _index


def uninstall() -> None:
    global _index
    if _index is not None:
        cflow2_store.remove_commit_listener(_index.invalidate)
    _index = None


def current() -> Optional[Any]:
    """The installed index, or None (no daemon in this process)."""
    return _index
