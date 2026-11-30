"""The listing tree is built once per registry change, not once per call.

``SessionManager._by_creation`` used to sort the whole registry on every call
and ``children`` called it once per question. The 2026-11-30 loop samples put
those two frames at the top of the stall stacks (16.2% of that window), so
the ordered list and a parent index now live on the manager and are rebuilt
only when something actually moved (claunch-n95vg).

Membership is the registry's own business: ``_SessionMap`` bumps an epoch
inside every mutating dict method, so a create, kill, clear or restore cannot
forget to invalidate. Parent edges are redrawn in place, so ``reparent``,
``detach`` and ``escalate_children`` drop the snapshot themselves. What these
tests pin:

* the answer stays right after each of those changes,
* a plain-dict registry (a test double) is never served from a snapshot,
* the cost of a fleet-sized registry is paid once per change, not per call.

The ordering contract itself (creation order, same-second ties, a missing
stamp sorting first) is pinned in ``test_session_order.py``.
"""

from __future__ import annotations

import time

from claude_launcher.daemon.manager import SessionManager

from test_reparent import _Fake


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=10, restore_default=False)


def _register(mgr: SessionManager, name: str, parent=None, *, at: str,
              exited: bool = True) -> _Fake:
    session = _Fake(name, parent, exited=exited)
    session.created_at = at
    mgr._sessions[name] = session
    return session


class _Builds:
    """Counts rebuilds of the snapshot without asking the clock."""

    def __init__(self, mgr: SessionManager) -> None:
        self.mgr = mgr
        self.count = 0
        self._inner = mgr._compute_tree
        mgr._compute_tree = self

    def __call__(self):
        self.count += 1
        return self._inner()


# --------------------------------------------------------------------------- #
# the answer stays right
# --------------------------------------------------------------------------- #
def test_membership_changes_move_the_snapshot(home):
    """Insert and delete are membership: the epoch moves, one rebuild follows,
    and no caller has to say the tree changed."""
    mgr = _manager()
    _register(mgr, "a", at="2026-08-25T09:00:00+00:00")
    _register(mgr, "b", "a", at="2026-08-25T10:00:00+00:00")

    assert [s.sdef.name for s in mgr.list()] == ["a", "b"]
    builds = _Builds(mgr)
    # ``list()`` above already built the snapshot; nothing moved since, so
    # the children question is answered from it.
    assert mgr.children("a") == ["b"]
    assert builds.count == 0

    _register(mgr, "c", "a", at="2026-08-25T11:00:00+00:00")
    assert mgr.children("a") == ["b", "c"]
    assert builds.count == 1

    del mgr._sessions["b"]
    assert mgr.children("a") == ["c"]
    assert builds.count == 2


def test_reparent_and_detach_drop_the_cached_index(home):
    """A parent edge is not a membership change, so the move has to say so.
    Without this the listing would keep the child under its old parent until
    something unrelated was created or removed."""
    mgr = _manager()
    for name, parent in (("lead", None), ("w1", "lead"), ("w2", "lead")):
        _register(mgr, name, parent, at="2026-08-25T09:00:00+00:00", exited=False)

    assert mgr.children("lead") == ["w1", "w2"]  # builds the index

    mgr.reparent("w1", "w2")
    assert mgr.children("lead") == ["w2"]
    assert mgr.children("w2") == ["w1"]

    mgr.detach("w2")
    assert mgr.children("lead") == []
    assert mgr.depth("w2") == 0


def test_escalate_children_drops_the_cached_index(home):
    """The remove/clear path redraws every child's parent the same way."""
    mgr = _manager()
    for name, parent in (("gone", None), ("kid", "gone"), ("solo", None)):
        _register(mgr, name, parent, at="2026-08-25T09:00:00+00:00", exited=False)

    assert mgr.children("gone") == ["kid"]

    assert mgr.escalate_children("gone", to="solo") == ["kid"]
    assert mgr.children("gone") == []
    assert mgr.children("solo") == ["kid"]


def test_a_plain_dict_registry_is_never_served_from_a_snapshot(home):
    """A registry replaced with a plain dict (tests do this, and a future
    caller could) carries no epoch. The answer must still be right: it is
    computed on every call instead of cached."""
    mgr = _manager()
    _register(mgr, "a", at="2026-08-25T09:00:00+00:00")
    assert mgr.children("a") == []

    mgr._sessions = {"a": _Fake("a", None)}  # no epoch on this one
    mgr._sessions["b"] = _Fake("b", "a")
    assert mgr.children("a") == ["b"]

    mgr._sessions["c"] = _Fake("c", "a")
    assert mgr.children("a") == ["b", "c"]


def test_list_returns_a_fresh_list_each_call(home):
    """Callers sort and filter what ``list()`` hands them; the snapshot must
    not be the thing they mutate."""
    mgr = _manager()
    _register(mgr, "a", at="2026-08-25T09:00:00+00:00")
    _register(mgr, "b", at="2026-08-25T10:00:00+00:00")

    first = mgr.list()
    first.reverse()
    assert [s.sdef.name for s in mgr.list()] == ["a", "b"]
    assert mgr.children("a") == []


# --------------------------------------------------------------------------- #
# the cost
# --------------------------------------------------------------------------- #
def test_a_fleet_sized_registry_is_sorted_once_per_change(home):
    """7,000 records: the whole sort is paid on the first question after a
    change, and every question after it is a dict lookup.

    Measured on this checkout (WSL2, 2026-11-30), 7,000 records:

        list()          first call (build)   ~2 ms
        children()      per call, cached     ~1 us  (dict lookup)
        children()      per call, no cache   ~2 ms  (the old path: sort)
    """
    mgr = _manager()
    at = "2026-08-25T09:00:00+00:00"
    for i in range(7000):
        parent = "root" if i else None
        _register(mgr, f"s{i}", parent, at=at)

    started = time.perf_counter()
    listed = mgr.list()
    build_seconds = time.perf_counter() - started
    assert len(listed) == 7000

    builds = _Builds(mgr)
    started = time.perf_counter()
    for _ in range(2000):
        assert mgr.children("root")[:1] == ["s1"]
    cached_seconds = (time.perf_counter() - started) / 2000
    assert builds.count == 0  # membership did not move: no rebuild

    # The lookup must be an order of magnitude cheaper than the sort it
    # replaced; on a loaded box the absolute numbers move, the ratio does not.
    assert cached_seconds * 10 < build_seconds


def test_a_children_question_costs_the_children_not_the_fleet(home):
    """With one child in a fleet, the index answers with one name and no
    rebuild — the old path scanned (and sorted) all of them."""
    mgr = _manager()
    at = "2026-08-25T09:00:00+00:00"
    for i in range(7000):
        _register(mgr, f"s{i}", at=at)
    _register(mgr, "kid", "s6999", at=at)

    assert mgr.children("s6999") == ["kid"]
    builds = _Builds(mgr)
    for _ in range(1000):
        mgr.children("s6999")
    assert builds.count == 0
