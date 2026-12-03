"""The reach memo on :meth:`Mesh.connected` (claunch-fq9uj).

The delivery pass asks ``connected`` once per addressed log entry, and the
same sender/recipient pair comes back every tick (3,543 questions over 3,381
distinct pairs on the live claunch roster). The memo answers the repeat from
:meth:`Mesh._reach_key` instead of rebuilding both ends' ``MemberFacts`` --
3,385 builds per sweep became 0, and a call went from 5.9 us to 0.5 us.

A memo over a hard ACL has one failure mode worth all of these tests: an
answer that outlives the state it was computed from, so a pair that must be
apart keeps talking. Each test names the write that changes the answer and
checks the memo let go of it. Every one drives a public path -- ``isolate``,
``link_lineage``, ``_adopt_link_strategy``, ``peer_sync_accept`` -- because a
test that pokes ``link_strategy`` directly stays green while production is
broken.

Two of them are the reverse kind. (f) pins a gap this round chose not to
close, so the cut is a recorded decision. (h) pins a bug the first version of
this cache had: it only validated its key on a *miss*, so the first call after
a real axis move answered from the old table.
"""

from __future__ import annotations

import asyncio

from claude_launcher.daemon import mesh_strategy
from claude_launcher.daemon.mesh import MeshManager, _ShadowRev

from test_mesh_strategy import _cousins
from test_mesh_sync_encode import _team
from test_mesh_wire import _Manager, _member


def _roots():
    """Two roots in one mesh: siblings, so the default rule connects them."""
    mgr = _Manager()
    mgr.add("r1", role="worker")
    mgr.add("r2", role="worker")
    mm = MeshManager(mgr, settle=0.01)
    mm.create("m")
    mesh = mm.get("m")
    _member(mesh, "r1", "r1", role="worker")
    _member(mesh, "r2", "r2", role="worker")
    assert mesh.connected("r1", "r2"), "the fixture must start connected"
    return mgr, mm, mesh


def _counted(mesh):
    """Count the strategy questions a block of ``connected`` calls makes.

    The memo starts empty, so the block is measured from a known state rather
    than from whatever the fixture happened to ask first.
    """
    mesh._reach_cache = {}
    mesh._reach_cache_key = None
    inner = mesh.link_strategy.connected
    calls = []

    def spy(a, b, facts, kin=None):
        calls.append((a, b))
        return inner(a, b, facts, kin)

    mesh.link_strategy.connected = spy
    return calls


# --------------------------------------------------------------------------- #
# (a) a move that flips the answer is seen
# --------------------------------------------------------------------------- #
def test_a_reparent_flips_the_cached_answer(home):
    """``link_lineage`` raises ``lineage_rev``; the memo must drop the pair."""
    mgr, mm, mesh = _cousins()
    assert mesh.connected("w1", "rev") is False      # cached False

    mgr._defs["s1"].sdef.parent = "pb"               # the tree moves
    asyncio.run(mm.link_lineage("s1", "pb"))

    assert mesh.connected("w1", "rev") is True


def test_a_lineage_note_is_enough_even_when_no_link_row_is_written(home):
    """The tree moved and the edge was already open: only the note moved."""
    mgr, mm, mesh = _cousins()
    before_def = mesh.def_rev
    assert mesh.connected("w1", "rev") is False

    mgr._defs["s1"].sdef.parent = "pb"
    opened = asyncio.run(mm.link_lineage("s1", "pb"))

    assert opened == []                     # the sibling rule already connects
    assert mesh.def_rev == before_def       # nothing was written
    assert mesh.connected("w1", "rev") is True


# --------------------------------------------------------------------------- #
# (b) nothing moved, nothing recomputed
# --------------------------------------------------------------------------- #
def test_the_answer_is_not_recomputed_while_the_state_holds(home):
    """The whole point: a repeat question inside one key costs a dict hit."""
    mgr, mm, mesh = _roots()
    calls = _counted(mesh)

    for _ in range(5):
        mesh.connected("r1", "r2")
    mesh.connected("r2", "r1")              # the other end asking

    assert len(calls) == 1, (
        "one question, then a dict hit each time -- and the strategy keys a "
        "pair sorted (pair_key), so the other end asking is the same entry"
    )


def test_a_counter_moving_is_what_recomputes(home):
    """The negative above is only meaningful if a moving axis does re-ask."""
    mgr, mm, mesh = _cousins()
    calls = _counted(mesh)
    mesh.connected("w1", "rev")
    mesh.connected("w1", "rev")
    assert len(calls) == 1

    mgr._defs["s1"].sdef.parent = "pb"
    asyncio.run(mm.link_lineage("s1", "pb"))

    mesh.connected("w1", "rev")
    # link_lineage asks about w1/pb on the way, so count the pair under test
    assert [c for c in calls if c == ("w1", "rev")] == [("w1", "rev")] * 2


# --------------------------------------------------------------------------- #
# (c) the operator's cut -- Mesh.isolate, which writes set_pair directly
# --------------------------------------------------------------------------- #
def test_isolate_member_cuts_through_the_memo(home):
    """``Mesh.isolate`` calls ``set_pair`` without ``_persist_def``.

    Before this round that path raised no mesh counter at all, so a memo
    keyed on the old axes would keep answering "connected" and the operator's
    cut would silently do nothing. ``link_strategy.rev`` is what closes it.
    """
    mgr, mm, mesh = _roots()
    assert mesh.connected("r1", "r2") is True       # cached True

    cut = mesh.isolate("r1")

    assert cut == ["r2"], "the fixture expects one pair to cut"
    assert mesh.connected("r1", "r2") is False


def test_isolate_member_through_the_manager_cuts_through_the_memo(home):
    """The same cut by the name an operator calls."""
    mgr, mm, mesh = _roots()
    assert mesh.connected("r1", "r2") is True

    asyncio.run(mm.isolate_member("m", "r1"))

    assert mesh.connected("r1", "r2") is False


# --------------------------------------------------------------------------- #
# (d) the link table itself -- the axis no other counter sees
# --------------------------------------------------------------------------- #
def test_a_pair_decision_raises_the_strategy_rev(home):
    """``set_pair`` bumps ``rev`` on a real change and not on a no-op."""
    mgr, mm, mesh = _cousins()
    st = mesh.link_strategy
    before = st.rev

    asyncio.run(mm.set_member_link("m", "w1", "rev", enabled=True))
    assert st.rev > before
    after_open = st.rev

    # already whitelisted: saying it again changes nothing, so neither does rev
    asyncio.run(mm.set_member_link("m", "w1", "rev", enabled=True))
    assert st.rev == after_open


def test_forget_raises_the_strategy_rev(home):
    """An entry dropped for a departed member moves the answer, so it counts."""
    mgr, mm, mesh = _cousins()
    asyncio.run(mm.set_member_link("m", "w1", "rev", enabled=True))
    st = mesh.link_strategy
    before = st.rev

    st.whitelist["ghost|other"] = {"by": "migration"}
    dropped = st.forget(list(mesh.members))

    assert dropped == 1
    assert st.rev > before


def test_touch_is_the_escape_hatch_for_an_in_place_edit(home):
    """A caller that edits the table directly says so through ``touch``."""
    mgr, mm, mesh = _roots()
    assert mesh.connected("r1", "r2") is True

    mesh.link_strategy.blacklist["r1|r2"] = {"by": "hand", "at": 0}
    mesh.link_strategy.touch()

    assert mesh.connected("r1", "r2") is False


def test_prune_member_edges_is_seen_by_the_memo(home):
    """A departed member's entry goes; the pair left behind must re-answer."""
    mgr, mm, mesh = _roots()
    _member(mesh, "r3", "r3", role="worker")
    mesh.link_strategy.blacklist["r1|r3"] = {"by": "op"}
    assert mesh.connected("r1", "r3") is False

    mesh.members.pop("r3")              # r3 leaves
    mesh.prune_member_edges()
    _member(mesh, "r3", "r3", role="worker")   # and the same handle rejoins
    mesh.prune_member_edges()

    assert mesh.connected("r1", "r3") is True   # the inherited cut is gone


# --------------------------------------------------------------------------- #
# (e) a strategy SWAP is seen -- the ACL rule itself changed
# --------------------------------------------------------------------------- #
def test_adopting_a_strategy_object_moves_the_key(home):
    """``_adopt_link_strategy`` replaces the object; nothing else moves.

    ``peer_sync_accept`` adopts the authority's strategy this way. The new
    object starts at rev 0, and no roster counter moves, so the key has to
    change on the replacement itself -- otherwise every pair this sync was
    meant to re-decide answers from the old rule for as long as the key holds.
    """
    mgr, mm, mesh = _roots()
    key_before = mesh._reach_key()

    replaced = mm._adopt_link_strategy(
        mesh, {"link_strategy": mesh_strategy.DefaultStrategy().to_dict()}
    )

    assert replaced is True
    assert mesh._reach_key() != key_before


def test_a_replacement_strategy_does_not_resurrect_the_old_answers(home):
    """Both objects start their ``rev`` at 0; the memo must still tell them apart."""
    mgr, mm, mesh = _roots()
    assert mesh.connected("r1", "r2") is True       # cached under rev 0
    assert mesh.link_strategy.rev == 0

    replacement = mesh_strategy.DefaultStrategy()
    assert replacement.rev == 0                     # same rev, new object
    mesh.link_strategy = replacement
    replacement.blacklist["r1|r2"] = {"by": "new"}

    assert mesh.connected("r1", "r2") is False


# --------------------------------------------------------------------------- #
# (g) the lineage dicts -- the axes no counter covers
# --------------------------------------------------------------------------- #
def _guest_pair():
    """Two guests on another daemon, apart until the authority says otherwise.

    Guests hang off different parents so no rule connects them: rule 2 wants a
    direct parent/child pair, rule 6 wants siblings and these are cousins.
    """
    mgr = _Manager()
    mgr.add("self", role="worker")
    mm = MeshManager(mgr, settle=0.01)
    mm.create("m")
    mesh = mm.get("m")
    _member(mesh, "me", "self", role="worker", machine="pcA")
    _member(mesh, "pa", "rsa", role="worker", machine="pcB")
    _member(mesh, "pb", "rsb", role="worker", machine="pcB")
    _member(mesh, "far", "rs", role="worker", machine="pcB")
    _member(mesh, "far2", "rs2", role="worker", machine="pcB")
    # peer_sync_accept builds a status row per local member and reads its state
    for session in ("rsa", "rsb", "rs", "rs2"):
        mgr.add(session, role="worker")
    for sdef in mgr._defs.values():
        sdef.status = lambda: "idle"
    # two different parents make far and far2 cousins, which no rule connects
    mesh.remote_lineage = {"far": "pa", "far2": "pb"}
    assert mesh.connected("far", "far2") is False   # cousins, not siblings
    return mgr, mm, mesh


def _mirror():
    """The same, as a mirror: pcB holds the authority and would push to us.

    ``mesh.me``/``mesh.peers`` are mesh attributes whose setters bump
    ``_ShadowRev``, so they are set here, before a test takes its baseline --
    otherwise the setup itself would carry the invalidation the test means to
    attribute to the sync.
    """
    mgr, mm, mesh = _guest_pair()
    mesh.me = "pcA"
    mesh.peers = ["pcB", "pcA"]
    assert mesh.primary == "pcB"
    mm._check_primary_token = lambda *a, **k: None
    mm._inbound = lambda *a, **k: mesh
    return mgr, mm, mesh


def test_a_guest_lineage_write_moves_the_key(home):
    """``_wire_member`` records a guest's parent; nothing else moves."""
    mgr, mm, mesh = _guest_pair()
    assert mesh.connected("far", "far2") is False   # both roots, both guests
    key_before = mesh._reach_key()

    mesh.remote_lineage["far"] = "far2"             # as the join path writes it
    mm._note_remote_lineage(mesh)                     # the mesh says it moved

    assert mesh._reach_key() != key_before
    assert mesh.connected("far", "far2") is True    # now a parent/child pair


def test_a_wholesale_lineage_adoption_moves_the_key(home):
    """``peer_sync_accept`` replaces the whole map from the authority."""
    mgr, mm, mesh = _guest_pair()
    assert mesh.connected("far", "far2") is False
    key_before = mesh._reach_key()

    mesh.remote_lineage = {"far": "far2"}           # the authority's answer
    mm._note_remote_lineage(mesh)

    assert mesh._reach_key() != key_before
    assert mesh.connected("far", "far2") is True


def test_peer_sync_accept_is_seen_by_the_memo(home):
    """The public path: an authority sync that moves lineage and the rule."""
    mgr, mm, mesh = _mirror()
    assert mesh.connected("far", "far2") is False
    mm.peer_sync_accept(
        "m", "pcB", "tok", base=len(mesh.messages), messages=[], members=[],
        policy=None, nudges=[],
        lineage={"far": "far2"},
        # no link_strategy here: this test is about the lineage half. The
        # strategy swap is its own test, and passing both would let either
        # one carry the answer while the other stayed broken.
        link_strategy=None,
    )

    assert mesh.connected("far", "far2") is True


def test_peer_sync_accept_is_seen_by_the_memo_through_the_strategy(home):
    """The other half: a sync that swaps the ACL rule with no lineage change.

    ``_adopt_link_strategy`` replaces the object and bumps no counter, so the
    object's identity in the key is the only thing that can carry this one.
    """
    mgr, mm, mesh = _mirror()
    assert mesh.connected("far", "far2") is False
    # the new rule connects every pair; nothing else in the key moves
    opened = mesh_strategy.DefaultStrategy()
    opened.whitelist["far|far2"] = {"by": "authority"}
    mm.peer_sync_accept(
        "m", "pcB", "tok", base=len(mesh.messages), messages=[], members=[],
        policy=None, nudges=[],
        lineage=None,
        link_strategy=opened.to_dict(),
    )

    assert mesh.connected("far", "far2") is True


# --------------------------------------------------------------------------- #
# (h) the key is validated on a HIT too
# --------------------------------------------------------------------------- #
def test_the_first_call_after_an_axis_move_is_already_right(home):
    """A hit must not be served from a table a later axis move invalidated.

    The first version checked the key only when building an answer, so the
    call that found a hit skipped the check and returned the pre-move value
    once. One stale answer on a hard ACL is one message through a cut.
    """
    mgr, mm, mesh = _guest_pair()
    assert mesh.connected("far", "far2") is False   # cached

    # a real axis moves, and the answer it makes true is the FIRST one asked
    mesh.remote_lineage["far"] = "far2"
    mm._note_remote_lineage(mesh)

    assert mesh.connected("far", "far2") is True, "a hit served a stale answer"


# --------------------------------------------------------------------------- #
# (f) the gap this round does not close, pinned
# --------------------------------------------------------------------------- #
def test_the_handoff_adopt_path_is_a_known_gap_not_a_silent_one(home):
    """``escalate_children`` moves the tree and writes no mesh counter.

    ``SessionManager.escalate_children(to=...)`` replaces ``sdef.parent`` and
    calls ``_tree_changed()`` -- neither of which a mesh sees -- and the
    registry's own docstring says the caller owes the ``link_lineage``. What
    this pins is that single step in isolation: the caller's repayment is a
    later frame, and the gap is the span between them (claunch-fq9uj.1).

    How wide that span is in production was corrected during review. The
    route pays ``link_lineage`` immediately, so for an ordinary merge there is
    no window at all. But ``complete`` yields twice between the move and its
    return -- ``await asyncio.to_thread(switch_back, ...)`` when a premerge pin
    was applied, ``await target.deliver`` when escalation raised -- and a
    delivery pass can run in either. So the window is conditional, and this
    test does not claim it is universal: it asserts only that the move itself
    raises nothing, which is what makes the window possible.

    This test asserts the gap *as it is*, so closing it later is a deliberate
    change with a failing test to follow. It is not a claim that the current
    behaviour is right.
    """
    mgr, mm, mesh = _cousins()
    assert mesh.connected("w1", "rev") is False
    key_before = mesh._reach_key()

    # exactly what handoff.py's adopt path does to the tree, and nothing else
    moved = mgr.live_children("pa")
    for child in moved:
        mgr._defs[child].sdef.parent = "pb"

    assert mgr.live_children("pa") == []            # the tree really moved
    assert mesh._reach_key() == key_before, (
        "an axis started moving: handoff.py:952 is fixed (claunch-fq9uj.1) -- "
        "update this test and _reach_key's docstring together"
    )
    # the pair is siblings by the tree now, but the mesh still says apart
    assert mesh.connected("w1", "rev") is False


# --------------------------------------------------------------------------- #
# (i) the axes the tree-backed writes carry: _ShadowRev, and the rest
# --------------------------------------------------------------------------- #
# Three of the eight axes had no test: dropping _ShadowRev, def_rev or
# roster_version left all 18 green. They are not dead -- each does move the
# key -- but nothing here measured them, so a refactor that dropped
# `_persist_def` from one path, or that "optimised" def_rev and roster_version
# down to a single counter, would have passed review. That is the same shape as
# the bug this file's (h) pins: a counter covered by another counter looks
# tested while nothing tests it.
#
# All three now have one, and the roster_version one corrected a claim this
# file first made. Nine of that counter's ten writers also call
# _persist_def, which raises def_rev -- so nine are genuinely redundant with
# that axis. The tenth is _sync_guest_once, which raises roster_version and
# _note_remote_lineage together and does NOT call _persist_def: a guest
# reporting its lineage moves this axis with def_rev standing still. The axis
# is still not independently testable, because the same write raises
# remote_lineage_rev and either counter alone would carry the key -- but that
# is "another axis happens to cover it", not "there is no such write", and
# the difference is what a later refactor would trip over.
def test_a_role_write_alone_moves_the_key_and_flips_the_answer(home):
    """``_ShadowRev`` is the ONLY counter a role assignment raises.

    ``Member.role``'s setter bumps ``_ShadowRev`` and nothing else -- the
    roster epoch counts membership and ``session``, not roles -- so this is
    the one write that isolates that axis. It matters because ``_leads`` reads
    ``roles``: promoting a member to leader connects a pair that was apart,
    and a memo that did not see the write would keep the pair cut.

    The write goes through the attribute, not ``set_member_roles``, and that
    is deliberate rather than convenient: ``set_member_roles`` also calls
    ``_roster_changed``, whose ``_persist_def`` raises ``def_rev``. Going
    through it would make this test pass without the ``_ShadowRev`` axis. The
    attribute is the write the axis exists for -- the setter's own comment
    says so -- so testing it directly is testing the contract, not poking
    internals.
    """
    mgr, mm, mesh = _cousins()
    assert mesh.connected("w1", "rev") is False     # cousins, cached apart
    key_before = mesh._reach_key()
    rev_before = _ShadowRev.rev

    mesh.members["rev"].role = "leader"

    assert _ShadowRev.rev > rev_before, "the setter did not raise the axis"
    assert mesh._reach_key() != key_before, (
        "a role write moved no axis: _ShadowRev left _reach_key "
        "(claunch-fq9uj) -- a leader can now be unreachable to its own workers"
    )
    assert mesh.connected("w1", "rev") is True

    # and back: the same axis has to carry the demotion too
    mesh.members["rev"].role = "reviewer"
    assert mesh.connected("w1", "rev") is False


def test_persist_def_alone_moves_the_key(home):
    """``def_rev`` moves the key on its own, with nothing else moving.

    What this measures is that the axis *works*, not that it is *independent*.
    Nine of ``roster_version``'s ten writers also call ``_persist_def``, which
    raises this counter too, so at those sites either one alone would carry
    the key; the tenth, ``_sync_guest_once``, raises ``roster_version`` and
    ``remote_lineage_rev`` together and not this one (see the section comment
    above, and ``test_a_guest_reporting_its_lineage_moves_the_key``, which
    pins that). So no single write is measured by this counter and nothing
    else -- which is also why a mutation that removes ``def_rev`` reddens this
    test while leaving the sync path's green.

    If ``_persist_def`` ever stops raising ``def_rev``, or the key stops
    reading it, a stale link table outlives the definition write that changed
    it.
    """
    mgr, mm, mesh = _cousins()
    assert mesh.connected("w1", "rev") is False
    key_before = mesh._reach_key()
    def_before = mesh.def_rev

    mm._persist_def(mesh)

    assert mesh.def_rev > def_before
    assert mesh._reach_key() != key_before, (
        "a definition write moved no axis: def_rev left _reach_key "
        "(claunch-fq9uj)"
    )


def test_a_guest_reporting_its_lineage_moves_the_key(tmp_path):
    """The one roster_version write that does not also raise ``def_rev``.

    ``_sync_guest_once`` records a guest's lineage and raises
    ``roster_version`` without calling ``_persist_def`` -- a guest sync does
    not rewrite the definition, which is what keeps the sync cheap. So this
    is the site where "every roster_version writer also raises def_rev" is
    false, and it is exactly the event ``remote_lineage_rev`` was added for
    this round.

    The test cannot isolate ``roster_version``: the same write raises
    ``remote_lineage_rev`` too, and either counter alone carries the key, so
    dropping one still leaves the other. What it pins is that a guest's
    lineage report reaches the memo through *some* axis, which is the
    property production needs; the counters' mutual coverage is written down
    in the section comment above rather than pretended away here.
    """
    mm, mesh = _team(tmp_path)
    mesh.remote_lineage = {}
    assert mesh.connected("w1", "w2") is True      # siblings; cached
    key_before = mesh._reach_key()
    def_before = mesh.def_rev

    async def encoded(machine, path, payload):
        return {"lineage": {"w1": "pa"}}

    mm.peer_transport_encoded = encoded
    status = {"roster_seen": -1, "roles_seen": mesh.roles_version}
    asyncio.run(
        mm._sync_guest_once(mesh, "pcX", {"token_out": "tout"}, status, first=True)
    )

    assert mesh.remote_lineage == {"w1": "pa"}     # the write really happened
    assert mesh.def_rev == def_before, (
        "this is the site the roster_version comment is about: it must NOT "
        "call _persist_def, or the comment above is wrong (claunch-fq9uj)"
    )
    assert mesh._reach_key() != key_before, (
        "a guest's lineage report moved no axis -- its parent is read from "
        "Mesh.remote_lineage by member_facts, so the memo would keep a "
        "lineage it no longer has (claunch-fq9uj)"
    )
