"""A mesh nobody here can be delivered to parks its worker (claunch-84jcd).

The daemon kept one delivery worker per mesh, each waking every ``_POLL``
(one second). On 2026-12-04 it held 2,865 meshes, 2,449 of them parent-child
channels whose sessions had all exited, and every event-loop stall put all
2,865 workers in the ready queue at once. A mesh with no live local member
now parks its worker on its event with no timeout, and one sweeper wakes it
when something it depends on changes.

These pin what must stay true for that to be safe:

* such a mesh stops ticking, and a mesh with a live member does not;
* an append still reaches a parked worker at once;
* a member's session coming back, and a live member joining, wake it within
  one sweep and the next tick delivers what is waiting;
* anything waiting on the clock (a response watch, a remote member) keeps
  the mesh ticking;
* dropping a mesh forgets its park.
"""

from __future__ import annotations

import asyncio

import pytest

from claude_launcher.daemon import mesh as mesh_mod
from claude_launcher.daemon.manager import ManagerError, SessionManager
from claude_launcher.daemon.mesh import STATUS_IDLE, Member, MeshManager


class _Terminal:
    def __init__(self, exited: bool = False):
        self.exited = exited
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


def _registry(tmp_path):
    mm = MeshManager(
        SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True),
        root=tmp_path / "mesh",
    )
    sessions: dict = {}

    def get(name):
        try:
            return sessions[name]
        except KeyError:
            raise ManagerError(name) from None

    mm.manager.get = get  # type: ignore[assignment]
    mm._is_local = lambda mesh, member: True  # type: ignore[assignment]
    mm.settle = 0.0
    return mm, sessions


def _add(mm, sessions, name: str, members: dict):
    mesh = mm.create(name)
    mesh.members = {h: Member(h, f"{name}-{h}") for h in members}
    for h, term in members.items():
        if term is not None:
            sessions[f"{name}-{h}"] = term
        mesh.cursors[h] = 0
    mm._persist_def(mesh)
    mm.set_policy(name, {"backpressure": {"inbox_max": 0}})
    return mesh


class _Ticks:
    """Counts worker ticks per mesh through the response-watch hook, which
    every non-primary tick calls once."""

    def __init__(self, mm):
        self.by_mesh: dict = {}
        real = mm._response_watch_tick

        def counted(mesh):
            self.by_mesh[mesh.name] = self.by_mesh.get(mesh.name, 0) + 1
            return real(mesh)

        mm._response_watch_tick = counted  # type: ignore[assignment]


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(mesh_mod, "_POLL", 0.01)
    monkeypatch.setattr(mesh_mod, "_PARK_SWEEP", 0.02)
    monkeypatch.setattr(mesh_mod, "_QUIET_PASS", 5.0)


def _run(coro_fn):
    asyncio.run(coro_fn())


async def _stop(mm):
    await mm.shutdown()


def test_a_mesh_with_no_live_member_parks_and_a_live_one_ticks(tmp_path, fast):
    async def run():
        mm, sessions = _registry(tmp_path)
        _add(mm, sessions, "gone", {"p": _Terminal(exited=True), "c": None})
        _add(mm, sessions, "live", {"p": _Terminal(), "c": _Terminal(exited=True)})
        ticks = _Ticks(mm)
        mm.start()
        await asyncio.sleep(0.1)
        early = dict(ticks.by_mesh)
        await asyncio.sleep(0.3)
        assert set(mm._parked) == {"gone"}
        assert ticks.by_mesh.get("gone") == early.get("gone") == 1, ticks.by_mesh
        assert ticks.by_mesh["live"] > early["live"] + 10, ticks.by_mesh
        await _stop(mm)

    _run(run)


def test_a_stall_wakes_no_parked_worker(tmp_path, fast):
    """The measure the issue is judged on: with many dead meshes and one
    live one, a stall that outlasts every timeout wakes the live worker and
    the sweeper, not one worker per mesh."""

    async def run():
        import time as _time

        mm, sessions = _registry(tmp_path)
        for i in range(300):
            _add(mm, sessions, f"parent-{i:03d}", {"p": _Terminal(exited=True)})
        _add(mm, sessions, "live", {"p": _Terminal()})
        ticks = _Ticks(mm)
        mm.start()
        await asyncio.sleep(0.2)
        assert len(mm._parked) == 300
        before = dict(ticks.by_mesh)
        _time.sleep(0.15)  # the loop is blocked, as in a stall
        await asyncio.sleep(0.1)
        woke = [n for n, c in ticks.by_mesh.items()
                if n != "live" and c != before.get(n)]
        assert woke == [], f"{len(woke)} parked workers ticked after a stall"
        assert ticks.by_mesh["live"] > before["live"]
        await _stop(mm)

    _run(run)


def test_an_append_wakes_a_parked_worker_at_once(tmp_path, monkeypatch):
    monkeypatch.setattr(mesh_mod, "_POLL", 0.01)
    monkeypatch.setattr(mesh_mod, "_PARK_SWEEP", 3600.0)  # the sweeper never helps

    async def run():
        mm, sessions = _registry(tmp_path)
        _add(mm, sessions, "gone", {"p": _Terminal(exited=True)})
        ticks = _Ticks(mm)
        mm.start()
        await asyncio.sleep(0.1)
        assert "gone" in mm._parked
        before = ticks.by_mesh.get("gone", 0)
        await mm.send("gone", "p", "p", "note to self")
        await asyncio.sleep(0.1)
        assert ticks.by_mesh["gone"] > before
        await _stop(mm)

    _run(run)


def test_a_session_coming_back_gets_its_backlog(tmp_path, fast):
    """Its return moves no counter in the delivery key: the sweeper sees the
    live session, and the tick it wakes is a full pass."""

    async def run():
        mm, sessions = _registry(tmp_path)
        lead = _Terminal(exited=True)
        child = _Terminal(exited=True)
        _add(mm, sessions, "pair", {"lead": lead, "child": child})
        mm.start()
        await asyncio.sleep(0.1)
        await mm.send("pair", "lead", "child", "for when you return")
        await asyncio.sleep(0.1)
        assert "pair" in mm._parked
        assert not child.delivered
        child.exited = False
        await asyncio.sleep(0.2)
        assert "pair" not in mm._parked
        assert child.delivered and "for when you return" in child.delivered[0]
        await _stop(mm)

    _run(run)


def test_a_respawn_on_a_ticking_mesh_delivers_before_the_periodic_pass(
    tmp_path, fast
):
    """A live member keeps the mesh ticking, so no park is involved: the
    respawned member's return moves nothing in the delivery key and nobody
    is owed, and only the periodic pass (``_QUIET_PASS``, here 5 s) would
    reach it -- the worker asks the members held for respawn every tick
    instead (claunch-84jcd.1)."""

    async def run():
        mm, sessions = _registry(tmp_path)
        child = _Terminal(exited=True)
        _add(mm, sessions, "pair", {"lead": _Terminal(), "child": child})
        mm.start()
        await asyncio.sleep(0.1)
        await mm.send("pair", "lead", "child", "for when you return")
        await asyncio.sleep(0.1)
        assert "pair" not in mm._parked
        assert mm.get("pair")._held_for_respawn == {"child"}
        child.exited = False
        await asyncio.sleep(0.2)
        assert child.delivered and "for when you return" in child.delivered[0]
        assert mm.get("pair")._held_for_respawn == set()
        await _stop(mm)

    _run(run)


def test_a_live_member_joining_unparks_the_mesh(tmp_path, fast):
    async def run():
        mm, sessions = _registry(tmp_path)
        mesh = _add(mm, sessions, "pair", {"lead": _Terminal(exited=True)})
        mm.start()
        await asyncio.sleep(0.1)
        assert "pair" in mm._parked
        sessions["pair-new"] = _Terminal()
        mesh.members["new"] = Member("new", "pair-new")
        mesh.cursors["new"] = 0
        await asyncio.sleep(0.15)
        assert "pair" not in mm._parked
        await _stop(mm)

    _run(run)


def test_a_response_watch_keeps_the_mesh_ticking(tmp_path, fast):
    async def run():
        mm, sessions = _registry(tmp_path)
        mesh = _add(mm, sessions, "w", {"p": _Terminal(exited=True)})
        # A watch on a recipient whose record is gone is kept (only an
        # exited one is dropped), so the clock still has work here.
        mesh.response_watches["x"] = {"to": "ghost", "from": "p", "id": "x"}
        mm.start()
        await asyncio.sleep(0.15)
        assert "w" not in mm._parked
        await _stop(mm)

    _run(run)


def test_a_remote_member_keeps_the_mesh_ticking(tmp_path, fast):
    async def run():
        mm, sessions = _registry(tmp_path)
        _add(mm, sessions, "r", {"p": _Terminal(exited=True), "g": None})
        mm._is_local = lambda mesh, member: member.handle != "g"  # type: ignore[assignment]
        mm.start()
        await asyncio.sleep(0.15)
        assert "r" not in mm._parked
        await _stop(mm)

    _run(run)


def test_dropping_a_parked_mesh_forgets_it(tmp_path, fast):
    async def run():
        mm, sessions = _registry(tmp_path)
        _add(mm, sessions, "gone", {"p": _Terminal(exited=True)})
        mm.start()
        await asyncio.sleep(0.1)
        assert "gone" in mm._parked
        mm._drop_mesh("gone")
        await asyncio.sleep(0.05)
        assert "gone" not in mm._parked
        await _stop(mm)

    _run(run)
