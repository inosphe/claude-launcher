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
            mesh.set_member_pair("a", "b", False)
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
            mesh.set_member_pair("a", "c", False)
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


def test_the_mesh_list_builds_no_member_links_and_a_roster_page_builds_its_own_off_the_loop(
    home, tmp_path, monkeypatch
):
    """``GET /api/mesh`` is an index (claunch-wj2xp): it builds no member
    graph at all, where the full answer it replaced built one per mesh
    (claunch-qfjsn). The graph is read a page at a time from
    ``/api/mesh/<name>/members?links=1``, built off the loop from a
    snapshot, and it is the table's enabled pairs.
    """
    from claude_launcher.daemon.manager import SessionManager

    _register_py_harness()
    proj = tmp_path / "proj"
    proj.mkdir()
    threads = []
    snapshots = []
    real_pairs = mesh_mod.Mesh.member_edge_snapshot
    real_near = mesh_mod.Mesh.member_neighbour_snapshot

    def spy_pairs(self, only=None):
        snapshots.append("pairs")
        return real_pairs(self, only)

    def spy_near(self, page, others):
        snapshots.append("near")
        build = real_near(self, page, others)

        def wrapped():
            threads.append(threading.get_ident())
            return build()

        return wrapped

    monkeypatch.setattr(mesh_mod.Mesh, "member_edge_snapshot", spy_pairs)
    monkeypatch.setattr(mesh_mod.Mesh, "member_neighbour_snapshot", spy_near)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        loop_thread = threading.get_ident()
        try:
            team = await _team(mgr, mm, proj)
            team.set_member_pair("a", "c", False)
            mm.create("empty")
            snapshots.clear()
            resp = await client.get("/api/mesh", headers=BEARER)
            assert resp.status == 200, await resp.text()
            doc = await resp.json()
            assert {m["name"] for m in doc["meshes"]} == {"team", "empty"}
            assert all("members" not in m and "member_links" not in m
                       for m in doc["meshes"])
            assert "outgoing" in doc and "relay" in doc
            assert snapshots == [], "the index built a member graph"

            for query in ("", "&state=all"):
                threads.clear()
                resp = await client.get(
                    f"/api/mesh/team/members?links=1{query}", headers=BEARER)
                assert resp.status == 200, await resp.text()
                page = await resp.json()
                seen = list(threads)
                handles = [m["handle"] for m in page["members"]]
                assert {"a", "b", "c"} <= set(handles)
                got = {tuple(sorted((x, y))) for x, near in page["links"].items()
                       for y in near}
                expect = {(e["a"], e["b"]) for e in team.member_edge_table(handles)
                          if e["enabled"]}
                assert got == expect and ("a", "c") not in got
                assert len(seen) == 1 and loop_thread not in seen, (
                    "a roster page's pair loop ran on the event loop's thread"
                )
        finally:
            await client.close()

    asyncio.run(run())
