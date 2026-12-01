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
* a member whose block is still owed (a running turn, a window, pacing) keeps
  the roster being visited every tick, and the periodic pass still runs with
  no change at all, for the state changes no counter sees.
"""

from __future__ import annotations

import asyncio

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
