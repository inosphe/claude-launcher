"""``member_links`` is built off the event loop (claunch-1o4bz.1.1).

On the claunch mesh (2785 members, 577,749 recorded edges) ``GET
/api/mesh/<name>?state=all`` is 3,876,720 member pairs and 193MB. Building
that on the loop stalled the daemon for 4.9s to 12.9s at a time. The route
now reads what the table needs on the loop (:meth:`Mesh.member_edge_snapshot`)
and runs the pair loop and its encoding on a worker thread. These tests pin
three things: the snapshot is the table, the snapshot does not see writes made
after it was taken, and the route's answer is the table it always was, built
on a thread that is not the loop's.
"""

from __future__ import annotations

import asyncio
import threading

from claude_launcher.daemon import mesh as mesh_mod
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.mesh import MeshManager

from test_mesh import _register_py_harness
from test_mesh_member_state_union import BEARER, _serve


async def _team(mgr, mm, proj, names=("a", "b", "c")):
    mm.create("team")
    for name in names:
        mgr.create(SessionDef(name=name, harness="py", cwd=str(proj)))
        await mm.join("team", name, handle=name)
    return mm.get("team")


def test_the_snapshot_is_the_table_as_it_was_when_taken(home, tmp_path):
    from claude_launcher.daemon.manager import SessionManager

    _register_py_harness()
    proj = tmp_path / "proj"
    proj.mkdir()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mesh = await _team(mgr, mm, proj)
            assert mesh.kin_pairs is not None, "the manager binds the kin index"
            before = mesh.member_edge_table()
            build = mesh.member_edge_snapshot()
            assert build() == before
            # A cut written after the snapshot is not in what it builds, and
            # is in a fresh table: the builder reads copies, not the mesh.
            mesh.member_edges[mesh.member_key("a", "b")] = False
            assert build() == before
            after = {(e["a"], e["b"]): e["enabled"] for e in mesh.member_edge_table()}
            assert after[("a", "b")] is False
            assert {(e["a"], e["b"]): e["enabled"] for e in before}[("a", "b")] is True
            # ``only`` narrows the snapshot the same way it narrows the table.
            assert mesh.member_edge_snapshot(["a", "c"])() == mesh.member_edge_table(["a", "c"])
        finally:
            await client.close()

    asyncio.run(run())


def test_the_route_builds_member_links_off_the_loop(home, tmp_path, monkeypatch):
    from claude_launcher.daemon.manager import SessionManager

    _register_py_harness()
    proj = tmp_path / "proj"
    proj.mkdir()
    threads = []
    real = mesh_mod.Mesh.member_edge_snapshot

    def spy(self, only=None):
        build = real(self, only)

        def wrapped():
            threads.append(threading.get_ident())
            return build()

        return wrapped

    monkeypatch.setattr(mesh_mod.Mesh, "member_edge_snapshot", spy)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        loop_thread = threading.get_ident()
        try:
            mesh = await _team(mgr, mm, proj)
            mesh.member_edges[mesh.member_key("a", "c")] = False
            for query in ("", "?state=all"):
                threads.clear()
                resp = await client.get(f"/api/mesh/team{query}", headers=BEARER)
                assert resp.status == 200, await resp.text()
                doc = await resp.json()
                # Read before the expected table below, which goes through
                # the same spy on this (the loop's) thread.
                seen = list(threads)
                expect = mesh.member_edge_table(
                    None if query else [m["handle"] for m in doc["members"]]
                )
                assert doc["member_links"] == expect
                assert {"a", "b", "c"} <= {m["handle"] for m in doc["members"]}
                # The rest of the answer is still there around it.
                assert doc["name"] == "team" and "relay" in doc and "members" in doc
                assert seen and loop_thread not in seen, (
                    "the pair loop ran on the event loop's thread"
                )
        finally:
            await client.close()

    asyncio.run(run())


def test_the_mesh_list_builds_every_member_links_off_the_loop(home, tmp_path, monkeypatch):
    """``GET /api/mesh`` carries every mesh's table and builds each off the loop.

    The full list answer is ``mesh_info`` once per mesh, so it was the same
    stall as /api/mesh/<name>, repeated (claunch-qfjsn). The rail view, which
    carries no table, is unchanged.
    """
    from claude_launcher.daemon.manager import SessionManager

    _register_py_harness()
    proj = tmp_path / "proj"
    proj.mkdir()
    threads = []
    real = mesh_mod.Mesh.member_edge_snapshot

    def spy(self, only=None):
        build = real(self, only)

        def wrapped():
            threads.append(threading.get_ident())
            return build()

        return wrapped

    monkeypatch.setattr(mesh_mod.Mesh, "member_edge_snapshot", spy)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        loop_thread = threading.get_ident()
        try:
            team = await _team(mgr, mm, proj)
            team.member_edges[team.member_key("a", "c")] = False
            mm.create("empty")
            for query in ("", "?state=all"):
                threads.clear()
                resp = await client.get(f"/api/mesh{query}", headers=BEARER)
                assert resp.status == 200, await resp.text()
                doc = await resp.json()
                seen = list(threads)
                by_name = {m["name"]: m for m in doc["meshes"]}
                assert set(by_name) == {"team", "empty"}
                assert "outgoing" in doc and "relay" in doc
                got = by_name["team"]
                assert {"a", "b", "c"} <= {m["handle"] for m in got["members"]}
                expect = team.member_edge_table(
                    None if query else [m["handle"] for m in got["members"]]
                )
                assert got["member_links"] == expect
                assert {(e["a"], e["b"]): e["enabled"] for e in expect}[("a", "c")] is False
                assert by_name["empty"]["member_links"] == []
                assert len(seen) == 2 and loop_thread not in seen, (
                    "a mesh's pair loop ran on the event loop's thread"
                )
            # The rail view still leaves the table out and builds none.
            threads.clear()
            resp = await client.get("/api/mesh?view=rail", headers=BEARER)
            assert resp.status == 200
            doc = await resp.json()
            assert all("member_links" not in m for m in doc["meshes"])
            assert threads == []
        finally:
            await client.close()

    asyncio.run(run())
