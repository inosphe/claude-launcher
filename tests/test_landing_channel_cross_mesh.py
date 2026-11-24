"""tests/test_landing_channel_cross_mesh.py

The landing channel when the receiver is not in the run's mesh (gds6-l9uv,
claunch-v6o41).

Team meshes and repositories are N:M. A gds6 worker whose round lands in
claunch is routed to the claunch leader through the Router's wide pass
(``found_in``). The channel used to be looked for in the run's mesh only,
so it was reported missing every time and a person was asked to connect
the two by hand.

All of this runs on ONE real ``MeshManager``, so the join's own wiring
rules and the roster index are the daemon's, not a fake's.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from claude_launcher.daemon import api
from claude_launcher.daemon.mesh import MeshManager


class _Sessions:
    """The slice of ``SessionManager`` a join and a roster read touch."""

    def __init__(self, names) -> None:
        self.names = set(names)

    def get(self, name):
        if name not in self.names:
            raise KeyError(name)

        async def deliver(block):
            return True

        async def capture(n=200):
            return []

        return SimpleNamespace(
            exited=False, status=lambda: "idle", keyboard_busy=lambda: False,
            deliver=deliver, capture=capture,
            sdef=SimpleNamespace(parent=None, profile=None),
        )

    def ancestors(self, name):
        return []

    def direct_kin(self, a, b):
        return False


async def _mesh(tmp_path, sessions, joins):
    mm = MeshManager(_Sessions(sessions), settle=0.05, root=tmp_path / "mesh")
    mm.machine = ""
    for name in sorted({j[0] for j in joins}):
        mm.create(name)
    for mesh, session, handle, role in joins:
        await mm.join(mesh, session, handle=handle, role=role)
    return mm


def _open(monkeypatch, mm, owner, *, run_mesh="gds6", found_in="", join=False,
          scope="w1@main"):
    monkeypatch.setattr(api, "_run_mesh_name", lambda cwd, sc: run_mesh)
    return api._open_landing_channel(mm, "/w", scope, owner,
                                     found_in=found_in, join=join)


def _member(mm, mesh, session):
    return mm.member_for_session(mm.get(mesh), session)


def test_a_mesh_both_are_already_in_carries_the_edge(tmp_path, monkeypatch):
    """The worker is in gds6 (the run's mesh) and in claunch, and the
    receiver only in claunch. The edge goes in claunch, with no join and no
    gate: this is the case claunch-v6o41 measured."""
    async def run():
        mm = await _mesh(tmp_path, {"w1", "p1", "s29"}, [
            ("gds6", "p1", "p1", "leader"),
            ("gds6", "w1", "w1", "worker"),
            ("claunch", "s29", "s29", "leader"),
            ("claunch", "w1", "w1", "worker"),
        ])
        out = await _open(monkeypatch, mm, "s29", found_in="claunch")
        assert out["connected"] is True, out
        assert out["mesh"] == "claunch" and out["run_mesh"] == "gds6"
        assert "join" not in out and "joined" not in out
        assert mm.get("claunch").connected("w1", "s29")

    asyncio.run(run())


def test_without_join_the_answer_offers_the_found_in_mesh(tmp_path, monkeypatch):
    """The receiver is only in a mesh the worker is not in. With no
    ``join`` the daemon changes nothing. It says which mesh a join would
    reach the receiver in, which is the gate's question."""
    async def run():
        mm = await _mesh(tmp_path, {"w1", "p1", "s29", "r1"}, [
            ("gds6", "p1", "p1", "leader"),
            ("gds6", "w1", "w1", "worker"),
            ("claunch", "s29", "s29", "leader"),
            ("claunch", "r1", "r1", "reviewer"),
        ])
        out = await _open(monkeypatch, mm, "s29", found_in="claunch")
        assert out["connected"] is False
        assert out["join"] == "claunch" and out["owner_handle"] == "s29"
        assert "'s29' has no member in mesh 'gds6'" in out["why"]
        assert _member(mm, "claunch", "w1") is None

    asyncio.run(run())


def test_join_enrols_the_worker_and_links_it_to_the_receiver_alone(tmp_path, monkeypatch):
    """With ``join`` (the gate approved, or nobody answered in five minutes)
    the worker joins found_in and reaches the receiver. The rest is the mesh's
    link strategy (here: roots are siblings); the join no longer closes every
    other edge one at a time — 682 such cuts held the daemon (claunch-noib2)."""
    async def run():
        mm = await _mesh(tmp_path, {"w1", "p1", "s29", "r1", "c1"}, [
            ("gds6", "p1", "p1", "leader"),
            ("gds6", "w1", "w1", "worker"),
            ("claunch", "s29", "s29", "leader"),
            ("claunch", "r1", "r1", "reviewer"),
            ("claunch", "c1", "c1", "worker"),
        ])
        out = await _open(monkeypatch, mm, "s29", found_in="claunch", join=True)
        assert out["connected"] is True and out["joined"] is True, out
        assert out["mesh"] == "claunch" and out["run_mesh"] == "gds6"
        me = _member(mm, "claunch", "w1")
        assert me is not None and out["handle"] == me.handle
        claunch = mm.get("claunch")
        assert claunch.connected(me.handle, "s29")
        # No cuts were written for the join; r1 and c1 are roots like w1.
        assert claunch.link_strategy.blacklist == {}
        assert claunch.connected(me.handle, "r1")
        assert claunch.connected(me.handle, "c1")
        # The run's own mesh is untouched.
        assert _member(mm, "gds6", "w1") is not None

    asyncio.run(run())


def test_a_second_call_after_the_join_finds_the_edge(tmp_path, monkeypatch):
    """The recheck after a join (the gate's task runs the probe again) sees
    a shared mesh and does not join twice."""
    async def run():
        mm = await _mesh(tmp_path, {"w1", "p1", "s29"}, [
            ("gds6", "p1", "p1", "leader"),
            ("gds6", "w1", "w1", "worker"),
            ("claunch", "s29", "s29", "leader"),
        ])
        first = await _open(monkeypatch, mm, "s29", found_in="claunch", join=True)
        assert first["joined"] is True
        again = await _open(monkeypatch, mm, "s29", found_in="claunch", join=True)
        assert again["connected"] is True and again["opened"] is False
        assert "joined" not in again and again["mesh"] == "claunch"

    asyncio.run(run())


def test_no_found_in_still_says_missing(tmp_path, monkeypatch):
    """The control: a receiver the Router did not find through the wide
    pass (no ``found_in``) and that shares no mesh with the worker is
    reported missing, as before. Nothing is joined, whatever ``join`` says."""
    async def run():
        mm = await _mesh(tmp_path, {"w1", "p1", "s29"}, [
            ("gds6", "p1", "p1", "leader"),
            ("gds6", "w1", "w1", "worker"),
            ("claunch", "s29", "s29", "leader"),
        ])
        out = await _open(monkeypatch, mm, "s29", join=True)
        assert out["connected"] is False and "join" not in out
        assert "'s29' has no member in mesh 'gds6'" in out["why"]
        assert _member(mm, "claunch", "w1") is None

    asyncio.run(run())


def test_the_run_mesh_still_comes_first(tmp_path, monkeypatch):
    """Both are in the run's mesh and in another: the run's mesh carries
    the edge, as it did before this change."""
    async def run():
        mm = await _mesh(tmp_path, {"w1", "s29"}, [
            ("gds6", "s29", "s29", "leader"),
            ("gds6", "w1", "w1", "worker"),
            ("claunch", "s29", "s29", "leader"),
            ("claunch", "w1", "w1", "worker"),
        ])
        out = await _open(monkeypatch, mm, "s29", found_in="claunch")
        assert out["connected"] is True and out["mesh"] == "gds6"
        assert "run_mesh" not in out

    asyncio.run(run())


def test_the_gate_line_names_the_join():
    from claude_launcher.gates import landing_target as gate

    joinable = {"connected": False, "join": "claunch", "why": "x"}
    assert "joinable in mesh 'claunch'" in gate._channel({"channel": joinable})
    joined = {"connected": True, "opened": True, "joined": True, "mesh": "claunch",
              "handle": "w1", "owner_handle": "s29"}
    assert "joined the mesh and opened" in gate._channel({"channel": joined})
