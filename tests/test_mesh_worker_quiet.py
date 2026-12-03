"""An idle delivery pass costs nothing, and a live one is unchanged.

The delivery worker visits every local member of every mesh on each tick
(``_POLL``, one second). On the ``claunch`` mesh the roster is 4,540 members
and the log grows by two messages a minute, so nearly every one of those
visits can only re-learn that there is nothing to deliver -- measured on the
live daemon, ``_worker`` and ``_deliver_to`` together held 12% of the event
loop's time (claunch-0mgbu).

So a tick whose key (:meth:`MeshManager._delivery_key`) is the one the last
pass saw, and which left nothing owed, skips the roster. These pin the three
things that must stay true for that to be safe:

* the skip happens -- an idle mesh stops walking 4,540 rows a second;
* a new message still ends the skip on the very next tick, including the
  shape a length alone cannot see (one message in, one out, same length);
* a fast-path message parked in ``provisional`` does too -- it never touches
  the sequenced log, the sequence or the roster, and the delivery it is owed
  is read from ``provisional`` (claunch-0mgbu review);
* a member whose block is still owed (a running turn, a window, pacing) is
  visited again every tick -- that member alone while the key holds
  (claunch-5m8qt) -- and the periodic pass still runs with no change at all,
  for the state changes no counter sees;
* a respawned member with messages waiting does not wait for that pass: the
  tick its session is live again is a full pass (claunch-84jcd.1).
"""

from __future__ import annotations

import asyncio
import time

import pytest

from claude_launcher.daemon import mesh as mesh_mod
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import STATUS_IDLE, Member, MeshManager


class _Terminal:
    """A session that accepts everything typed into it."""

    def __init__(self, name: str = "s1"):
        self.name = name
        self.exited = False
        self.delivered: list = []

    def delivery_held(self) -> bool:
        return False

    def keyboard_busy(self) -> bool:
        return False

    def status(self) -> str:
        return STATUS_IDLE

    async def deliver(self, block, force=False):
        self.delivered.append(block)
        return True


class _Busy(_Terminal):
    """A session mid-turn: delivery is refused and retried next pass."""

    async def deliver(self, block, force=False):
        return False


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


def _mesh(tmp_path, sessions: dict):
    """A mesh whose members resolve to the given fake sessions."""
    mm = MeshManager(_manager(), root=tmp_path / "mesh")
    mesh = mm.create("team")
    mesh.members = {
        handle: Member(handle, f"sess-{handle}") for handle in sessions
    }
    mm._persist_def(mesh)
    mm.set_policy("team", {"backpressure": {"inbox_max": 0}})
    by_session = {f"sess-{h}": s for h, s in sessions.items()}
    mm.manager.get = lambda name: by_session[name]  # type: ignore[assignment]
    mm._is_local = lambda mesh, member: True  # type: ignore[assignment]
    mm.settle = 0.0
    for handle in mesh.members:
        mesh.cursors[handle] = 0
    return mm, mesh


class _Worker:
    """Runs the real delivery worker for a while and counts the members it
    visited."""

    def __init__(self, mm: MeshManager, mesh):
        self.mm = mm
        self.mesh = mesh
        self.visited: list = []
        self._task = None
        self._real = mm._deliver_to

    async def __aenter__(self):
        async def counted(mesh, member, **kwargs):
            self.visited.append(member.handle)
            return await self._real(mesh, member, **kwargs)

        self.mm._deliver_to = counted  # type: ignore[assignment]
        self.mm._started = True
        self._task = asyncio.ensure_future(self.mm._worker(self.mesh))
        return self

    async def __aexit__(self, *exc):
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self.mm._deliver_to = self._real  # type: ignore[assignment]

    async def run(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


@pytest.fixture
def fast_worker(monkeypatch):
    """A tick every 10 ms, and a periodic pass every 5 s unless a test says
    otherwise."""
    monkeypatch.setattr(mesh_mod, "_POLL", 0.01)
    monkeypatch.setattr(mesh_mod, "_QUIET_PASS", 5.0)


def test_an_idle_mesh_stops_visiting_its_roster(tmp_path, fast_worker):
    """The spend this answers: no message, no change, and the worker walked
    every member anyway, once a second, forever."""

    async def run():
        mm, mesh = _mesh(tmp_path, {f"m{i}": _Terminal() for i in range(50)})
        async with _Worker(mm, mesh) as worker:
            await worker.run(0.3)
        # ~30 ticks; one pass over 50 members is what a quiet mesh may cost.
        assert len(worker.visited) <= len(mesh.members), (
            f"visited {len(worker.visited)} members in 0.3 s"
        )

    asyncio.run(run())


def test_a_new_message_ends_the_skip_on_the_next_tick(tmp_path, fast_worker):
    """Nothing here waits for the periodic pass: the append changes the key."""

    async def run():
        term = _Terminal()
        mm, mesh = _mesh(tmp_path, {"lead": _Terminal(), "worker": term})
        async with _Worker(mm, mesh) as worker:
            await worker.run(0.1)
            await mm.send("team", "lead", "worker", "this one is yours")
            await worker.run(0.1)
        assert term.delivered, "the message never reached the terminal"
        assert "this one is yours" in term.delivered[0]

    asyncio.run(run())


def test_a_message_in_and_one_out_on_the_same_tick_is_a_change(tmp_path):
    """The length alone cannot see this, and neither can the sequence a guest
    keeps: the tail's id is what decides (parent's condition on the plan)."""

    async def run():
        mm, mesh = _mesh(tmp_path, {"a": _Terminal(), "b": _Terminal()})
        await mm.send("team", "a", "b", "first")
        before_len = len(mesh.messages)
        before = mm._delivery_key(mesh)
        # One message leaves the list and another takes the last slot: the
        # length is the same, and nothing here bumped ``next_seq`` (a guest's
        # synced append does not -- the authority owns that number).
        mesh.messages[-1] = dict(mesh.messages[-1], id="msg-other")
        after = mm._delivery_key(mesh)
        assert len(mesh.messages) == before_len
        assert after != before, "an append and a drop in one tick read as no change"

    asyncio.run(run())


def test_a_fast_path_message_ends_the_skip(tmp_path, fast_worker):
    """``peer_deliver_accept`` parks a message in ``provisional`` and touches
    no counter the key used to read: not the sequenced log, not the sequence
    (the authority owns that number), not the roster. ``pending`` hands it to
    delivery all the same, so a pass skipped on the old key would hold it for
    the whole ``_QUIET_PASS`` -- 30 s in production, one tick before this
    change (review finding on claunch-0mgbu)."""

    async def run():
        term = _Terminal()
        mm, mesh = _mesh(tmp_path, {"lead": _Terminal(), "worker": term})
        async with _Worker(mm, mesh) as worker:
            await worker.run(0.1)  # the idle pass takes the key
            # What the fast path leaves behind: the message, a wake, and the
            # settle timestamp. Appending to the log is the authority's job.
            mesh.provisional.append({
                "id": "msg-fast-1", "from": "lead", "to": "worker",
                "body": "fast path", "type": "say", "ts": "2026-12-01T10:00:00Z",
            })
            mesh.last_append = time.monotonic()
            mesh.wake.set()
            await worker.run(0.1)
        assert term.delivered, "the fast-path message waited for the periodic pass"
        assert "fast path" in term.delivered[0]

    asyncio.run(run())


def test_the_delivery_key_reads_provisional_both_ways(tmp_path):
    """The count and the tail id, for the same reason the log reads both: a
    fold and an append inside one tick leaves the count alone."""

    async def run():
        mm, mesh = _mesh(tmp_path, {"a": _Terminal(), "b": _Terminal()})
        before = mm._delivery_key(mesh)
        mesh.provisional.append({"id": "p1", "from": "a", "to": "b"})
        appended = mm._delivery_key(mesh)
        assert appended != before, "a parked fast-path message read as no change"
        mesh.provisional[0] = {"id": "p2", "from": "a", "to": "b"}
        assert mm._delivery_key(mesh) != appended, (
            "one provisional message folded into the log and one parked in the "
            "same tick read as no change"
        )

    asyncio.run(run())


def test_a_definition_write_ends_the_skip(tmp_path):
    """A member added or a role/policy/link strategy changed leaves the log
    and the sequence alone and changes what delivery would do -- ``def_rev``
    is what moves, and every definition write goes through ``_persist_def``
    (parent's condition on the plan: pin the paths that shake the key)."""

    async def run():
        mm, mesh = _mesh(tmp_path, {"lead": _Terminal(), "worker": _Terminal()})
        before = mm._delivery_key(mesh)
        mm._persist_def(mesh)  # a policy/role/link write: count unchanged
        assert mm._delivery_key(mesh) != before, (
            "a definition write read as no change"
        )

    asyncio.run(run())


def test_a_lineage_move_moves_the_key_even_with_no_edge_write(tmp_path):
    """A re-parent under a parent whose edge is already open writes nothing
    (``link_lineage`` skips it), and the tree it changed is what reach is
    computed from -- so the key has to read a lineage axis of its own
    (claunch-0mgbu.1, parent's condition 2: a separate counter, and why)."""

    async def run():
        mm, mesh = _mesh(tmp_path, {"child": _Terminal(), "parent": _Terminal()})
        await mm.set_member_link("team", "child", "parent", enabled=True)
        def_rev = mesh.def_rev
        before = mm._delivery_key(mesh)
        opened = await mm.link_lineage("sess-child", "sess-parent")
        assert opened == [], "an already-open edge was reported as opened"
        assert mesh.def_rev == def_rev, "the move wrote a definition after all"
        assert mm._delivery_key(mesh) != before, (
            "a lineage move that wrote no edge read as no change"
        )

    asyncio.run(run())


def test_a_lineage_move_ends_the_skip_on_the_next_tick(tmp_path, fast_worker):
    """The hole this closes: before it, the newly deliverable broadcast
    waited for the periodic pass, up to ``_QUIET_PASS`` (parent's condition 1,
    30 s in production, 5 s here -- so nothing below can be the periodic
    pass). The first half is the other condition: with no lineage move the
    mesh is still skipped."""

    async def run():
        mm, mesh = _mesh(tmp_path, {f"m{i}": _Terminal() for i in range(20)})
        await mm.set_member_link("team", "m0", "m1", enabled=True)
        async with _Worker(mm, mesh) as worker:
            await worker.run(0.2)
            idle = len(worker.visited)
            await worker.run(0.2)
            assert len(worker.visited) == idle, (
                "a quiet mesh was visited anyway -- the skip is gone"
            )
            await mm.link_lineage("sess-m0", "sess-m1")
            await worker.run(0.1)
            assert len(worker.visited) > idle, (
                "a lineage move waited for the periodic pass"
            )

    asyncio.run(run())


def test_a_detach_notes_the_meshes_it_does_not_cut(tmp_path):
    """``unlink_lineage`` cuts only the pair's private channel; the team mesh
    they also share loses the kin relation with no row written, and delivery
    must hear about it too (claunch-0mgbu.1)."""

    async def run():
        mm, mesh = _mesh(tmp_path, {"child": _Terminal(), "parent": _Terminal()})
        before = mm._delivery_key(mesh)
        cut = await mm.unlink_lineage("sess-child", "sess-parent")
        assert cut == [], "a team mesh was cut by a detach"
        assert mm._delivery_key(mesh) != before, (
            "the shared mesh kept its skip through a detach"
        )

    asyncio.run(run())


def test_a_held_member_is_visited_so_its_release_needs_no_key_change(
    tmp_path, fast_worker
):
    """The state change with no counter: a person releasing a delivery hold.

    It needs none -- while the hold was on, ``_deliver_to`` kept saying the
    block was owed (a held recipient is a live one), so the roster was being
    visited every tick. This pins that, so a later change to the returned
    value cannot silently turn the release into a 30 s wait."""

    async def run():
        term = _Held()
        mm, mesh = _mesh(tmp_path, {"lead": _Terminal(), "worker": term})
        await mm.send("team", "lead", "worker", "waiting on the person")
        async with _Worker(mm, mesh) as worker:
            await worker.run(0.1)
            assert len(worker.visited) > 3, (
                "a held member was not visited while its block was owed"
            )
            before = mm._delivery_key(mesh)
            term.released = True
            await worker.run(0.1)
            assert mm._delivery_key(mesh) == before, (
                "releasing a hold changed the key (it should need no change)"
            )
        assert term.delivered, "the release was never acted on"

    asyncio.run(run())


class _Held(_Terminal):
    """A session whose delivery a person has held, until ``released``."""

    def __init__(self, name: str = "s1"):
        super().__init__(name)
        self.released = False

    def delivery_held(self) -> bool:
        return not self.released


def test_a_member_that_is_still_owed_keeps_the_roster_visited(tmp_path, fast_worker):
    """A running turn refuses the paste; every tick must try again, exactly
    as before -- the skip is for meshes with nothing owed."""

    async def run():
        mm, mesh = _mesh(tmp_path, {"lead": _Terminal(), "worker": _Busy()})
        await mm.send("team", "lead", "worker", "waiting for your turn")
        async with _Worker(mm, mesh) as worker:
            await worker.run(0.2)
        assert len(worker.visited) > 3, (
            f"visited {len(worker.visited)} times while a message was owed"
        )
        assert len(mesh.pending("worker")) == 1

    asyncio.run(run())


class _Toggle(_Terminal):
    """Mid-turn until ``free``; then it takes the paste."""

    def __init__(self, name: str = "s1"):
        super().__init__(name)
        self.free = False

    def status(self) -> str:
        return STATUS_IDLE if self.free else "busy"

    async def deliver(self, block, force=False):
        if not self.free:
            return False
        return await super().deliver(block, force)


def test_an_owed_member_is_revisited_alone(tmp_path, fast_worker):
    """The spend claunch-5m8qt answers: one busy recipient used to buy a visit
    to every member of the roster on every tick -- 4,800 on the claunch mesh.
    With nothing appended since the full pass, the members it found nothing
    owed for are not visited again until the periodic pass."""

    async def run():
        sessions = {f"m{i}": _Terminal() for i in range(20)}
        sessions["worker"] = _Busy()
        mm, mesh = _mesh(tmp_path, sessions)
        mm.busy_hold = 3600.0
        await mm.send("team", "m0", "worker", "waiting for your turn")
        async with _Worker(mm, mesh) as worker:
            await worker.run(0.1)
            first = len(worker.visited)
            await worker.run(0.2)
            later = worker.visited[first:]
        assert later, "the owed member was not visited again"
        assert set(later) == {"worker"}, (
            f"members with nothing owed were visited again: "
            f"{sorted(set(later) - {'worker'})}"
        )

    asyncio.run(run())


def test_a_message_off_the_owed_list_is_delivered_on_the_next_tick(
    tmp_path, fast_worker
):
    """While only the owed member is being revisited, a new message to any
    other member is an append: it moves the key, so the next tick is a full
    pass -- nothing waits for the periodic pass (5 s here, 30 s in
    production; parent's condition 1 on the claunch-5m8qt plan)."""

    async def run():
        idle = _Terminal()
        mm, mesh = _mesh(tmp_path, {"lead": _Terminal(), "worker": _Busy(),
                                    "idle": idle})
        mm.busy_hold = 3600.0
        await mm.send("team", "lead", "worker", "waiting for your turn")
        async with _Worker(mm, mesh) as worker:
            await worker.run(0.1)  # full pass done; only "worker" is owed
            await mm.send("team", "lead", "idle", "this one is yours")
            await worker.run(0.1)
        assert idle.delivered, "the message off the owed list waited"
        assert "this one is yours" in idle.delivered[0]

    asyncio.run(run())


def test_an_owed_block_lands_once_and_in_order_when_the_turn_ends(
    tmp_path, fast_worker
):
    """Revisiting only the owed member changes which members are visited,
    not what a visit does: when the turn ends the whole block goes in once,
    in the order it was sent, and is not typed again on later ticks."""

    async def run():
        term = _Toggle()
        mm, mesh = _mesh(tmp_path, {"lead": _Terminal(), "worker": term,
                                    **{f"m{i}": _Terminal() for i in range(5)}})
        mm.busy_hold = 3600.0
        await mm.send("team", "lead", "worker", "first")
        await mm.send("team", "lead", "worker", "second")
        async with _Worker(mm, mesh) as worker:
            await worker.run(0.1)
            assert not term.delivered
            term.free = True
            await worker.run(0.2)
        assert len(term.delivered) == 1, (
            f"the block was typed {len(term.delivered)} times"
        )
        block = term.delivered[0]
        assert block.index("first") < block.index("second")
        assert mesh.pending("worker") == []

    asyncio.run(run())


def test_a_respawned_member_is_delivered_at_once_while_another_is_owed(
    tmp_path, monkeypatch
):
    """A member whose terminal was gone says False, so it is not on the owed
    list, and its terminal coming back moves no counter the key reads. Until
    claunch-84jcd.1 its backlog waited for the periodic pass -- up to
    ``_QUIET_PASS``, 30 s in production -- which is what made
    ``test_mesh.py::test_delivery_waits_for_respawn`` fail on every run. The
    worker now asks the members held for respawn every tick: the tick after
    the return is one full pass that delivers, and the ticks around it still
    visit only the owed member (claunch-5m8qt)."""

    monkeypatch.setattr(mesh_mod, "_POLL", 0.01)
    monkeypatch.setattr(mesh_mod, "_QUIET_PASS", 3600.0)

    async def run():
        back = _Terminal()
        back.exited = True
        mm, mesh = _mesh(tmp_path, {"lead": _Terminal(), "worker": _Busy(),
                                    "back": back})
        mm.busy_hold = 3600.0
        await mm.send("team", "lead", "worker", "waiting for your turn")
        await mm.send("team", "lead", "back", "for when you return")
        async with _Worker(mm, mesh) as worker:
            await worker.run(0.15)  # full pass done; "back" was gone
            assert mesh._held_for_respawn == {"back"}
            back.exited = False
            mark = len(worker.visited)
            await worker.run(0.2)
            between = worker.visited[mark:]
        assert back.delivered, "the respawned member waited for the periodic pass"
        assert "for when you return" in back.delivered[0]
        assert mesh._held_for_respawn == set()
        # One full pass (each member once) and owed-only revisits after it.
        assert between.count("lead") == 1, between
        assert between.count("back") == 1, between

    asyncio.run(run())


def test_the_periodic_pass_runs_with_no_change_at_all(tmp_path, monkeypatch):
    """A held member's respawn and a dead one coming back change no counter
    the key reads; the interval is what covers them."""

    monkeypatch.setattr(mesh_mod, "_POLL", 0.01)
    monkeypatch.setattr(mesh_mod, "_QUIET_PASS", 0.1)

    async def run():
        mm, mesh = _mesh(tmp_path, {"lead": _Terminal(), "worker": _Terminal()})
        async with _Worker(mm, mesh) as worker:
            await worker.run(0.35)
        # Three interval-spaced passes over two members: more than one visit,
        # far fewer than the ~35 ticks that ran.
        assert 2 <= len(worker.visited) <= 12, (
            f"visited {len(worker.visited)} members across two intervals"
        )

    asyncio.run(run())


# --------------------------------------------------------------------- #
# A slow pass says what it spent and what it was looking at (0ephi.23)
# --------------------------------------------------------------------- #
def test_a_slow_pass_is_logged_with_its_segments_and_input_sizes(
    tmp_path, fast_worker, monkeypatch, caplog
):
    """The freeze had ``_deliver_to`` in one of five frames and the rest of
    its time somewhere else on the same thread, so one line has to answer
    both questions at once: which part of the pass was slow, and how much
    input was it looking at (claunch-0ephi.23). The threshold is zero here,
    so every pass is written out and the fields can be read."""
    monkeypatch.setattr(mesh_mod, "_SLOW_PASS_MS", 0.0)
    caplog.set_level("WARNING", logger="claunch.daemon.mesh")

    async def run():
        mm, mesh = _mesh(tmp_path, {"lead": _Terminal(), "worker": _Terminal()})
        await mm.send("team", "lead", "worker", "one message")
        async with _Worker(mm, mesh) as worker:
            await worker.run(0.05)

    asyncio.run(run())
    lines = [
        record.getMessage() for record in caplog.records
        if "slow delivery pass" in record.getMessage()
    ]
    assert lines, "a pass over the threshold wrote no line"
    first = next(line for line in lines if "recipients 1" in line)
    # The input sizes the issue asks for.
    assert "members 2" in first
    assert "local 2" in first
    assert "candidates 1" in first
    assert "entries 1" in first
    assert "provisional 0" in first
    # The segment breakdown, and the instrumentation's own time beside it.
    for segment in ("key ", "filter ", "deliver ", "pending ", "gates ",
                    "typing ", "append ", "stranded ", "own "):
        assert segment in first, segment


def test_a_fast_pass_writes_no_line(tmp_path, fast_worker, caplog):
    """The line exists for stalls of seconds; a visit of a small roster must
    stay silent, or the log itself becomes the cost it was meant to find."""
    caplog.set_level("WARNING", logger="claunch.daemon.mesh")

    async def run():
        mm, mesh = _mesh(tmp_path, {f"m{i}": _Terminal() for i in range(5)})
        async with _Worker(mm, mesh) as worker:
            await worker.run(0.3)

    asyncio.run(run())
    assert not [
        record for record in caplog.records
        if "slow delivery pass" in record.getMessage()
    ]


def test_the_pass_timers_do_not_change_what_a_visit_does(tmp_path):
    """The verdict and the delivery are the contract; the timers only read a
    clock beside them (claunch-0ephi.23)."""

    async def run():
        cost = mesh_mod._PassCost(members=2, entries=1, provisional=0)
        mm, mesh = _mesh(tmp_path, {"lead": _Terminal(), "worker": _Terminal()})
        await mm.send("team", "lead", "worker", "with the timers on")
        terminal = mesh.members["worker"]
        assert await mm._deliver_to(mesh, terminal, cost=cost) is False
        assert cost.candidates == 1, "the visit did not count its candidate"
        assert cost.recipients == 1, "the visit did not count its recipient"
        assert cost.pending_ms >= 0.0
        assert cost.type_ms >= 0.0
        assert cost.own_ms(cost.key_ms + cost.filter_ms + cost.deliver_ms) == 0.0

        mm2, mesh2 = _mesh(tmp_path / "off", {"lead": _Terminal(),
                                              "worker": _Terminal()})
        await mm2.send("team", "lead", "worker", "with the timers off")
        terminal2 = mesh2.members["worker"]
        assert await mm2._deliver_to(mesh2, terminal2) is False

    asyncio.run(run())
