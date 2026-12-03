"""The per-state session name lists (claunch-tyuio).

The partition itself is not decided here -- ``session.session_category``
stays the one answer, and these tests compare the lists against it rather
than against a second spelling of the rule. What the lists add is (a) the
registry's order, so a page built from them is the page the state filter
would have drawn, and (b) a place the state lives between requests, so a
read no longer walks 8,017 records to answer with 40.

Three things are pinned:

* order -- a record that moves to another state keeps its creation rank, so
  two reads either side of a transition answer in the same order;
* the transitions reach the lists -- through the attribute hook the manager
  attaches when a record enters the registry, and through the manager's own
  note at the transitions it knows by name;
* the writes reach the lists -- the state fields are data descriptors, so
  ``object.__setattr__`` reaches them too and a write moves the record in the
  lists at once, whichever direction it moves the record;
* a record whose hook was never attached (built outside a registry, as a
  test does by hand) can still miss -- and then it is corrected from the page
  being read only in the direction that leaves the record still filed under
  it; the other direction stays out of that page until a rebuild.
"""

from __future__ import annotations

import asyncio
import inspect

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import api, session as session_mod, session_states
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.session import DeadSession
from test_daemon_e2e import _manager

T0 = "2026-11-01T00:00:00+00:00"
LATER = "2026-11-02T00:00:00+00:00"


class _Rec:
    """A record as far as ``session_category`` is concerned."""

    def __init__(self, exited: bool = False, **kw):
        self.exited = exited
        self.__dict__.update(kw)


def _built(records):
    """A StateLists over ``records`` -- a list of (name, record) pairs."""
    sets = session_states.StateLists()
    return sets.build(records, epoch=1)


# ------------------------------------------------------------------ the lists


def test_the_lists_hold_the_registrys_order():
    sets = _built([("a", _Rec()), ("b", _Rec()), ("c", _Rec())])
    assert sets.names(session_mod.CATEGORY_RUNNING) == ["a", "b", "c"]
    assert sets.order() == ["a", "b", "c"]


def test_every_partition_is_answered_in_one_call():
    sets = _built([
        ("live", _Rec()),
        ("done", _Rec(exited=True)),
        ("held", _Rec(exited=True, held_at=T0)),
        ("ended-paused", _Rec(exited=True, paused_at=T0)),
        ("retired", _Rec(exited=True, archived_at=T0)),
    ])
    lists = sets.lists()
    assert lists[session_mod.CATEGORY_RUNNING] == ["live"]
    assert lists[session_mod.CATEGORY_KILLED] == ["done"]
    assert lists[session_mod.CATEGORY_HOLD] == ["held"]
    assert lists[session_mod.CATEGORY_PAUSED] == ["ended-paused"]
    assert lists[session_mod.CATEGORY_ARCHIVED] == ["retired"]
    assert sets.counts()[session_mod.CATEGORY_RUNNING] == 1


def test_a_record_that_moves_keeps_its_place_in_the_new_list():
    """Creation order, not move order -- the client draws the list it is
    given, and a poll after a transition must not reorder rows."""
    sets = _built([("a", _Rec()), ("b", _Rec()), ("c", _Rec())])
    sets.note("c", session_mod.CATEGORY_PAUSED)
    sets.note("a", session_mod.CATEGORY_PAUSED)
    assert sets.names(session_mod.CATEGORY_PAUSED) == ["a", "c"]
    assert sets.names(session_mod.CATEGORY_RUNNING) == ["b"]
    sets.note("a", session_mod.CATEGORY_RUNNING)       # and back again
    assert sets.names(session_mod.CATEGORY_RUNNING) == ["a", "b"]
    assert sets.names(session_mod.CATEGORY_PAUSED) == ["c"]


def test_noting_a_name_the_lists_never_saw_is_a_no_op():
    sets = _built([("a", _Rec())])
    sets.note("ghost", session_mod.CATEGORY_KILLED)
    assert sets.category_of("ghost") is None
    assert sets.lists() == {session_mod.CATEGORY_RUNNING: ["a"]}


# ------------------------------------------------------------------ transitions


def _dead(mgr, name, created_at, **kw):
    mgr._sessions[name] = DeadSession(
        SessionDef(name=name, harness="claude", cwd="/w"), created_at=created_at, **kw)
    return mgr._sessions[name]


@pytest.mark.parametrize("kw,category", [
    ({"exit_code": 0}, session_mod.CATEGORY_KILLED),
    ({"exit_code": 0, "paused_at": T0}, session_mod.CATEGORY_PAUSED),
    ({"exit_code": 0, "held_at": T0}, session_mod.CATEGORY_HOLD),
    ({"exit_code": 0, "held_at": T0, "delayed_at": T0}, session_mod.CATEGORY_DELAYED),
    ({"exit_code": 1, "failed_at": T0}, session_mod.CATEGORY_FAILED),
    ({"exit_code": 0, "archived_at": T0}, session_mod.CATEGORY_ARCHIVED),
])
def test_a_record_lands_in_the_list_of_the_category_the_function_answers(home, kw, category):
    mgr = _manager()
    record = _dead(mgr, "one", T0, **kw)
    sets = mgr.state_lists()
    assert sets.category_of("one") == session_mod.session_category(record) == category
    assert sets.names(category) == ["one"]


def test_creating_a_record_reaches_the_lists(home):
    mgr = _manager()
    _dead(mgr, "first", T0)
    assert mgr.state_lists().names(session_mod.CATEGORY_KILLED) == ["first"]
    _dead(mgr, "second", LATER)
    # The registry's membership moved, so the next read rebuilds (no note
    # needed for a create) and the new record joins the end.
    assert mgr.state_lists().names(session_mod.CATEGORY_KILLED) == ["first", "second"]


def test_the_attribute_hook_moves_a_record(home):
    """The write is the notify: a path that flips the field without telling
    the manager still reaches the lists."""
    mgr = _manager()
    record = _dead(mgr, "one", T0, exit_code=0, held_at=T0)
    assert mgr.state_lists().names(session_mod.CATEGORY_HOLD) == ["one"]
    record.held_at = None                    # hold -> killed, in place
    sets = mgr.state_lists()
    assert sets.category_of("one") == session_mod.CATEGORY_KILLED
    assert sets.names(session_mod.CATEGORY_HOLD) == []


def test_a_state_listener_hears_a_partition_move_once(home):
    """claunch-2zzjl: the rail's builder learns of an in-daemon transition
    through ``add_state_listener``. The hook rides every write of a state
    field, so the listener is told only when the partition moved -- a write
    of the value already held wakes nothing."""
    mgr = _manager()
    record = _dead(mgr, "one", T0, exit_code=0, held_at=T0)
    heard = []
    mgr.add_state_listener(lambda: heard.append(1))
    record.held_at = None                    # hold -> killed
    assert len(heard) == 1
    record.held_at = None                    # same value again
    record.exit_code = 0
    assert len(heard) == 1
    record.failed_at = LATER                 # killed -> failed
    assert len(heard) == 2


def test_a_failing_state_listener_does_not_stop_the_transition(home):
    mgr = _manager()
    record = _dead(mgr, "one", T0, exit_code=0, held_at=T0)
    heard = []

    def broken():
        raise RuntimeError("listener")

    mgr.add_state_listener(broken)
    mgr.add_state_listener(lambda: heard.append(1))
    record.held_at = None
    assert heard == [1]
    assert mgr.state_lists().category_of("one") == session_mod.CATEGORY_KILLED


def test_the_failure_transition_reaches_the_lists(home):
    mgr = _manager()
    _dead(mgr, "one", T0, exit_code=0)
    assert mgr.state_lists().names(session_mod.CATEGORY_KILLED) == ["one"]
    mgr._sessions["one"].failed_at = "2026-11-01T00:10:00+00:00"
    assert mgr.state_lists().names(session_mod.CATEGORY_FAILED) == ["one"]


def test_settling_a_hold_and_a_delay_moves_them_by_name(home):
    mgr = _manager()
    _dead(mgr, "held", T0, exit_code=0, held_at=T0)
    _dead(mgr, "delayed", LATER, exit_code=0, held_at=T0, delayed_at=T0)
    sets = mgr.state_lists()
    assert sets.names(session_mod.CATEGORY_DELAYED) == ["delayed"]
    mgr.unhold("held")                        # the manager's own note
    mgr.fail_delayed("delayed")               # delayed -> failed
    sets = mgr.state_lists()
    assert sets.names(session_mod.CATEGORY_KILLED) == ["held"]
    assert sets.names(session_mod.CATEGORY_FAILED) == ["delayed"]
    assert sets.names(session_mod.CATEGORY_DELAYED) == []


def test_unpausing_moves_the_record_out_of_the_paused_list(home):
    mgr = _manager()
    _dead(mgr, "p", T0, exit_code=0, paused_at=T0)
    assert mgr.state_lists().names(session_mod.CATEGORY_PAUSED) == ["p"]
    mgr.unpause("p")
    sets = mgr.state_lists()
    assert sets.names(session_mod.CATEGORY_PAUSED) == []
    assert sets.names(session_mod.CATEGORY_KILLED) == ["p"]


# ------------------------------------------------------ the descriptor itself

def test_both_record_types_declare_every_state_field_as_a_descriptor():
    """A plain class attribute of the same name would shadow the descriptor
    and reopen the silent write -- ``DeadSession.exited = True`` was exactly
    that before claunch-tyuio.2.1. ``inspect.getattr_static`` reads the class
    dictionary without invoking the descriptor."""
    for cls in (session_mod.Session, DeadSession):
        for name in sorted(session_mod.STATE_FIELDS):
            static = inspect.getattr_static(cls, name)
            assert isinstance(static, session_mod._StateField), (cls.__name__, name, static)


@pytest.mark.parametrize("name,default", [
    ("exited", True),
    ("archived_at", None),
    ("paused_at", None),
    ("held_at", None),
    ("delayed_at", None),
    ("failed_at", None),
])
def test_a_dead_record_reads_its_default_before_the_first_write(name, default):
    assert getattr(DeadSession.__new__(DeadSession), name) is default


def test_a_session_reads_false_for_exited_before_the_first_write():
    assert session_mod.Session.__new__(session_mod.Session).exited is False


def test_a_write_overrides_the_default_and_notifies(home):
    record = DeadSession(SessionDef(name="d", harness="claude", cwd="/w"),
                         created_at=T0)
    assert record.exited is True                       # the class default
    calls = []
    record._state_hook = calls.append
    record.exited = False                              # the instance value now
    assert record.exited is False and calls == [record]
    assert record.__dict__["exited"] is False


@pytest.mark.parametrize("name", sorted(session_mod.STATE_FIELDS))
def test_every_state_field_notifies_through_object_setattr(name):
    """The reason the fields are descriptors: ``object.__setattr__`` finds a
    data descriptor and calls its ``__set__``, so no write syntax on the
    record skips the hook."""
    record = DeadSession(SessionDef(name="d", harness="claude", cwd="/w"),
                         created_at=T0)
    calls = []
    record._state_hook = calls.append
    object.__setattr__(record, name, "written")
    assert record.__dict__[name] == "written"
    assert calls == [record]


def test_the_dead_record_keeps_its_category_through_the_descriptor(home):
    """The constructor's writes happen before the registry attaches the
    hook; the default and the written values answer the same way there."""
    record = DeadSession(SessionDef(name="d", harness="claude", cwd="/w"),
                         created_at=T0, exit_code=0, held_at=T0)
    assert session_mod.session_category(record) == session_mod.CATEGORY_HOLD
    record.exited = False
    assert session_mod.session_category(record) == session_mod.CATEGORY_RUNNING


# ------------------------------------------------------------------ the route


async def _client(mgr):
    client = TestClient(TestServer(build_app(mgr, "sekrit", started_at=0.0)))
    await client.start_server()

    async def get(path):
        response = await client.get(path, headers={"Authorization": "Bearer sekrit"})
        assert response.status == 200, (path, response.status, await response.text())
        return await response.json()
    return client, get


def _filter_before_the_lists(s, state: str, rail: bool) -> bool:
    """The route's own state filter, spelled out (the oracle these tests
    compare against): what ``_sessions_list`` answered with before the state
    lists replaced the walk. An unknown word never reaches this -- ``Query``
    refuses it with a 400 -- so the trailing ``True`` is ``state=all``'s.
    """
    category = session_mod.session_category(s)
    archived = category == session_mod.CATEGORY_ARCHIVED
    if state == "active":
        return not s.exited
    if state == "ended":
        return s.exited and not archived
    if state == "current":
        if rail and s.exited:
            return False
        return not archived
    if state == "archived":
        return archived
    if state == "paused":
        return category == session_mod.CATEGORY_PAUSED
    if state in ("killed", "hold", "delayed", "failed"):
        return category == state
    return True


@pytest.mark.parametrize("state,rail", [
    ("current", True), ("current", False), ("active", False), ("ended", False),
    ("all", True), ("all", False),
    ("archived", True), ("paused", False), ("killed", False), ("hold", False),
    ("delayed", False), ("failed", False),
])
def test_each_state_read_answers_what_the_filter_answered(home, state, rail):
    """The lists replace the walk, not the rule: each state word's page is
    the set the route's own filter selected. ``current`` is checked both
    ways -- the rail's live set and the default list's everything-but-
    archived -- because the two readings of one word are the one place they
    could drift apart (a ``frozenset("running")`` is five characters, not a
    partition)."""

    async def run():
        mgr = _manager()
        _dead(mgr, "killed", T0, exit_code=0)
        _dead(mgr, "paused", T0, exit_code=0, paused_at=T0)
        _dead(mgr, "held", T0, exit_code=0, held_at=T0)
        _dead(mgr, "delayed", T0, exit_code=0, held_at=T0, delayed_at=T0)
        _dead(mgr, "failed", T0, exit_code=1, failed_at=T0)
        _dead(mgr, "archived", T0, exit_code=0, archived_at=T0)
        expected = {name for name, s in mgr._sessions.items()
                    if _filter_before_the_lists(s, state, rail)}
        view = "view=rail&" if rail else ""
        client, get = await _client(mgr)
        try:
            doc = await get(f"/api/sessions?{view}state={state}")
            assert {row["name"] for row in doc["sessions"]} == expected
            assert doc["total"] == len(expected)
            if state == "archived":
                assert doc["counts"]["archived"] == len(expected)
        finally:
            await client.close()

    asyncio.run(run())


def test_the_rail_poll_does_not_assemble_the_registry(home, monkeypatch):
    """``state=current`` on the rail reads the live names; the call that
    builds every record is not made. With no live session the page is
    empty, which is the answer -- the assertion is on what was not built."""

    async def run():
        mgr = _manager()
        _dead(mgr, "killed", T0, exit_code=0)
        _dead(mgr, "held", T0, exit_code=0, held_at=T0)
        client, get = await _client(mgr)

        def explode():
            raise AssertionError("the registry was assembled for a rail poll")
        monkeypatch.setattr(mgr, "list", explode)
        try:
            doc = await get("/api/sessions?view=rail&state=current")
            assert doc["sessions"] == []
            assert doc["counts"]["killed"] == 1 and doc["counts"]["hold"] == 1
        finally:
            await client.close()

    asyncio.run(run())


def test_a_bypass_is_corrected_when_the_record_left_the_partition_being_read(home):
    """The direction the page check covers: the lists still file the record
    under the state being read, so the row is in the pool, the disagreement
    is seen, and one rebuild answers correctly (the row is simply gone from
    that page). One rebuild at the anomaly, never a check per request; a
    rebuild that still disagrees is refused rather than served
    (``test_the_route_refuses_when_the_rebuilt_lists_still_disagree``).

    A write from a record the registry never hooked is what reaches this
    path now: the state fields are data descriptors, so an attached hook
    rides every write (see
    ``test_a_write_through_object_setattr_reaches_the_lists``)."""

    async def run():
        mgr = _manager()
        record = _dead(mgr, "killed", T0, exit_code=0)
        assert mgr.state_lists().names(session_mod.CATEGORY_KILLED) == ["killed"]
        # What a hand-built record looks like: no hook, so the write tells
        # the lists nothing. The lists still say killed, the record is
        # archived.
        object.__setattr__(record, "_state_hook", None)
        object.__setattr__(record, "archived_at", T0)
        client, get = await _client(mgr)
        try:
            doc = await get("/api/sessions?view=rail&state=killed")
            assert doc["sessions"] == []
            assert mgr.state_lists().names(session_mod.CATEGORY_ARCHIVED) == ["killed"]
        finally:
            await client.close()

    asyncio.run(run())


def test_a_write_through_object_setattr_reaches_the_lists(home):
    """The write itself notifies: the state fields are data descriptors, so
    ``object.__setattr__`` calls their ``__set__`` too. A record moved into
    the partition being read is there on the first read -- no membership
    change and no rebuild needed (claunch-tyuio.2.1)."""

    async def run():
        mgr = _manager()
        record = _dead(mgr, "one", T0, exit_code=0)          # killed
        assert mgr.state_lists().names(session_mod.CATEGORY_KILLED) == ["one"]
        object.__setattr__(record, "held_at", T0)            # killed -> hold
        assert session_mod.session_category(record) == session_mod.CATEGORY_HOLD
        assert mgr.state_lists().names(session_mod.CATEGORY_HOLD) == ["one"]
        client, get = await _client(mgr)
        try:
            doc = await get("/api/sessions?view=rail&state=hold")
            assert [row["name"] for row in doc["sessions"]] == ["one"]
            assert doc["counts"]["hold"] == 1
        finally:
            await client.close()

    asyncio.run(run())


def test_a_record_without_the_hook_still_loses_the_into_direction(home):
    """The gap the descriptors cannot close: a record built outside a
    registry carries no hook, so its write reaches nothing and the lists do
    not file it under the state it moved into. That page and its ``counts``
    leave it out; a membership change rebuilds and brings it in. A read of
    the partition the name is still filed under is the other trigger -- the
    mechanism
    ``test_a_bypass_is_corrected_when_the_record_left_the_partition_being_read``
    shows -- and it works only while that read's pool is within
    ``_STATE_CHECK_MAX``."""

    async def run():
        mgr = _manager()
        record = _dead(mgr, "one", T0, exit_code=0)          # killed
        assert mgr.state_lists().names(session_mod.CATEGORY_KILLED) == ["one"]
        object.__setattr__(record, "_state_hook", None)      # never hooked
        object.__setattr__(record, "held_at", T0)            # killed -> hold, silently
        assert session_mod.session_category(record) == session_mod.CATEGORY_HOLD
        client, get = await _client(mgr)
        try:
            doc = await get("/api/sessions?view=rail&state=hold")
            assert doc["sessions"] == []
            assert doc["counts"] == {"killed": 1, "current": 1}
            _dead(mgr, "second", LATER, exit_code=0)         # a membership change
            doc = await get("/api/sessions?view=rail&state=hold")
            assert [row["name"] for row in doc["sessions"]] == ["one"]
            assert doc["counts"]["hold"] == 1
        finally:
            await client.close()

    asyncio.run(run())


def _census_of(rows) -> dict:
    """``plan()``'s census over ``rows``: categories plus ``current``."""
    census: dict = {}
    for s in rows:
        category = session_mod.session_category(s)
        census[category] = census.get(category, 0) + 1
    census["current"] = sum(n for cat, n in census.items()
                            if cat != session_mod.CATEGORY_ARCHIVED)
    return census


@pytest.mark.parametrize("query,keep", [
    ("parent=p1", lambda s: s.sdef.parent == "p1"),
    ("cwd=/w/p1", lambda s: s.sdef.cwd == "/w/p1"),
])
def test_a_parent_or_cwd_read_counts_the_narrowed_set(home, query, keep):
    """``?parent=`` and ``?cwd=`` narrow the pool *before* the census
    (``plan``'s ``narrowed``). The index door must not answer the whole
    registry's numbers for a page of two rows -- the route keeps the walk
    for these reads (review on claunch-tyuio; ``counts`` is in the body and
    ``claunch sessions --parent`` reads it)."""

    async def run():
        mgr = _manager()
        mgr._sessions["p1"] = DeadSession(
            SessionDef(name="p1", harness="claude", cwd="/w/p1"), created_at=T0)
        mgr._sessions["c1"] = DeadSession(
            SessionDef(name="c1", harness="claude", cwd="/w/x", parent="p1"),
            created_at=T0)
        mgr._sessions["c2"] = DeadSession(
            SessionDef(name="c2", harness="claude", cwd="/w/y", parent="p1"),
            created_at=LATER)
        # A second record in the cwd the other case narrows by, so neither
        # page is a single row (the whole-registry census would still show).
        mgr._sessions["p1b"] = DeadSession(
            SessionDef(name="p1b", harness="claude", cwd="/w/p1"),
            created_at=LATER)
        mgr._sessions["far"] = DeadSession(
            SessionDef(name="far", harness="claude", cwd="/w/z"), created_at=T0)
        mgr._sessions["gone"] = DeadSession(
            SessionDef(name="gone", harness="claude", cwd="/w/z"),
            created_at=T0, exit_code=0)
        expected = [s for s in mgr._sessions.values() if keep(s)]
        assert len(expected) == 2
        state = "current"
        expected_rows = {s.sdef.name for s in expected if not s.archived_at}
        client, get = await _client(mgr)
        try:
            doc = await get(f"/api/sessions?state={state}&{query}")
            assert {row["name"] for row in doc["sessions"]} == expected_rows
            assert doc["total"] == len(expected_rows)
            assert doc["counts"] == _census_of(expected)
        finally:
            await client.close()

    asyncio.run(run())


def test_the_route_refuses_when_the_rebuilt_lists_still_disagree(home, monkeypatch):
    async def run():
        mgr = _manager()
        _dead(mgr, "killed", T0, exit_code=0)
        assert mgr.state_lists().names(session_mod.CATEGORY_KILLED) == ["killed"]
        # The route's reading of the rule starts disagreeing with the lists,
        # and a rebuild (which asks ``session_states``' own reference) cannot
        # reconcile them -- the lists would go on disagreeing for ever.
        monkeypatch.setattr(api.session_mod, "session_category",
                            lambda s: session_mod.CATEGORY_RUNNING)
        client, _get = await _client(mgr)
        try:
            response = await client.get("/api/sessions?view=rail&state=killed",
                                        headers={"Authorization": "Bearer sekrit"})
            assert response.status == 500
            assert "session state lists disagree" in (await response.json())["error"]
        finally:
            await client.close()

    asyncio.run(run())
