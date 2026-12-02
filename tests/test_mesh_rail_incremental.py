"""The rail poll answers a 304 from a cheap stamp, and a ``since`` read with
only the meshes that moved (claunch-o5yp4).

Measured on the live daemon: ``GET /api/mesh?view=rail`` was 1,816,456 B and
107-194 ms, and the loop stall recorded at 12:29:07 KST on claunch-wj2xp was
attributed to it -- ``mesh_rail_info`` once per mesh and the encode of its
rows. These tests pin the replacement:

- the 304 is decided before any rail row is built (the spy counts zero);
- the stamp covers every varying field, so a 304 cannot hide a change: a
  message, a member, a role edit, a project, an outgoing join request and a
  relay row each move it;
- a ``since`` answer carries the changed meshes' rows (``members`` included)
  and ``removed``, and answers the next poll with a 304;
- the ``ETag`` belongs to the project filter it was read for;
- the control socket carries both the version (``read_args.etag``) and the
  stamp (``read_args.since``), since it has no per-path headers.
"""

from __future__ import annotations

import asyncio
import json
import time

from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import Member, MeshManager

BEARER = {"Authorization": "Bearer sekrit"}
RAIL = "/api/mesh?view=rail"


def _manager():
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


def _fill(mesh, n, prefix="m"):
    """``n`` members with no session behind them (category ``missing``): a
    roster of any size without starting a process per member."""
    for i in range(n):
        handle = f"{prefix}{i:04d}"
        mesh.members[handle] = Member(handle, handle, role="worker")


def _serve_run(tmp_path, scenario):
    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        relay = {"value": {"relays": []}}
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm,
                        relay_state=lambda: relay["value"])
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await scenario(mm, client, relay)
        finally:
            await client.close()

    asyncio.run(run())


async def _get(client, path, status=200, headers=None):
    resp = await client.get(path, headers={**BEARER, **(headers or {})})
    assert resp.status == status, await resp.text()
    return resp


def test_the_rail_row_is_unchanged_and_carries_an_etag(home, tmp_path):
    async def scenario(mm, client, _app):
        mm.create("team")
        _fill(mm.get("team"), 3)
        resp = await _get(client, RAIL)
        doc = await resp.json()
        assert resp.headers["ETag"].startswith('"rail-')
        (row,) = doc["meshes"]
        assert row["name"] == "team"
        assert row["member_count"] == 3 and row["messages"] == 0
        assert [m["handle"] for m in row["members"]] == ["m0000", "m0001", "m0002"]
        assert doc["stamp"] and "partial" not in doc
        assert "outgoing" in doc and "relay" in doc

    _serve_run(tmp_path, scenario)


def test_a_304_is_decided_without_building_a_rail_row(home, tmp_path, monkeypatch):
    """The property the change is for: the cheap stamp is the whole cost of
    an unchanged poll. ``mesh_rail_info`` -- which walks the roster -- is
    counted, and a 304 makes zero calls."""
    calls = []
    real = MeshManager.mesh_rail_info

    def spy(self, mesh):
        calls.append(mesh.name)
        return real(self, mesh)

    monkeypatch.setattr(MeshManager, "mesh_rail_info", spy)

    async def scenario(mm, client, _app):
        mm.create("a")
        mm.create("b")
        resp = await _get(client, RAIL)
        etag = resp.headers["ETag"]
        assert sorted(calls) == ["a", "b"]
        calls.clear()

        resp = await _get(client, RAIL, 304, {"If-None-Match": etag})
        assert resp.headers["ETag"] == etag
        assert calls == []

        mm.get("a").messages.append({"id": "m1"})
        resp = await _get(client, RAIL, 200, {"If-None-Match": etag})
        assert resp.headers["ETag"] != etag
        # Only the mesh whose rail row moved walks its roster again; "b"
        # answers the row built at its unchanged revision (claunch-riter).
        assert sorted(calls) == ["a"]

    _serve_run(tmp_path, scenario)


def test_an_unchanged_mesh_answers_the_row_built_for_it(home, tmp_path, monkeypatch):
    """The cache the moved-poll answer rides on: same revision, same row
    object, no roster walk; a moved revision rebuilds only that mesh."""
    calls = []
    real = MeshManager.mesh_rail_info

    def spy(self, mesh):
        calls.append(mesh.name)
        return real(self, mesh)

    monkeypatch.setattr(MeshManager, "mesh_rail_info", spy)

    async def scenario(mm, client, _app):
        mm.create("a")
        _fill(mm.get("a"), 3)
        mm.create("b")
        first = await (await _get(client, RAIL)).json()
        assert sorted(calls) == ["a", "b"]
        calls.clear()

        again = await (await _get(client, RAIL)).json()
        assert calls == []
        assert again["meshes"] == first["meshes"]

        cached = mm._rail_infos["a"][1]
        mm.get("a").members["m0000"] = Member("m0000", "m0000", role="reviewer")
        mm._roster_changed(mm.get("a"))
        calls.clear()
        moved = await (await _get(client, RAIL)).json()
        assert calls == ["a"]
        (a2,) = [row for row in moved["meshes"] if row["name"] == "a"]
        assert a2["members"][0]["role"] == "reviewer"
        assert mm._rail_infos["a"][1] is not cached

        # A mesh that left the index leaves the cache with it.
        mm.delete("b")
        await (await _get(client, RAIL)).json()
        assert set(mm._rail_infos) == {"a"}

    _serve_run(tmp_path, scenario)


def test_a_since_read_carries_only_the_meshes_that_moved(home, tmp_path):
    async def scenario(mm, client, _app):
        for name in ("a", "b", "c"):
            mm.create(name)
        first = await (await _get(client, RAIL)).json()

        same = await (await _get(client, RAIL, headers={"X-Mesh-Since": first["stamp"]})).json()
        assert same["partial"] is True
        assert same["meshes"] == [] and same["removed"] == []
        assert same["stamp"] == first["stamp"]

        mm.get("b").messages.append({"id": "m1", "ts": "2026-12-02T01:00:00+00:00"})
        mm.delete("c")
        moved = await (await _get(client, RAIL, headers={"X-Mesh-Since": first["stamp"]})).json()
        assert moved["partial"] is True
        assert [m["name"] for m in moved["meshes"]] == ["b"]
        assert moved["removed"] == ["c"]
        assert moved["stamp"] != first["stamp"]
        assert moved["meshes"][0]["messages"] == 1

        # The newer stamp: nothing since, and the answer is a 304.
        resp = await _get(client, RAIL, headers={
            "X-Mesh-Since": moved["stamp"],
            "If-None-Match": '"rail-' + "x" * 20 + '"',
        })
        assert resp.status == 200
        again = await resp.json()
        assert again["meshes"] == [] and again["removed"] == []

        # A stamp this process did not give gets the whole rail.
        for bad in ("other.1", "nonsense", f"{mm.rail_index.boot}.999999"):
            whole = await (await _get(client, RAIL, headers={"X-Mesh-Since": bad})).json()
            assert "partial" not in whole
            assert sorted(m["name"] for m in whole["meshes"]) == ["a", "b"]

    _serve_run(tmp_path, scenario)


def test_a_member_and_a_role_edit_move_the_stamp(home, tmp_path):
    """``members`` is not in the cheap row; the roster version stands in for
    it. Both the join path and a role edit bump it, so the merged row a
    ``since`` read receives is the one a full read would have answered."""
    async def scenario(mm, client, _app):
        mm.create("team")
        first = await (await _get(client, RAIL)).json()
        row = mm.get("team")

        row.members["x"] = Member("x", "x", role="worker")
        mm._roster_changed(row)  # what MeshManager.join ends with
        joined = await (await _get(client, RAIL, headers={"X-Mesh-Since": first["stamp"]})).json()
        (team,) = joined["meshes"]
        assert [m["handle"] for m in team["members"]] == ["x"]
        assert team["member_count"] == 1

        mm.set_member_roles("team", "x", role="reviewer")
        edited = await (await _get(client, RAIL, headers={"X-Mesh-Since": joined["stamp"]})).json()
        (team,) = edited["meshes"]
        assert team["members"][0]["role"] == "reviewer"
        assert team["members"][0]["roles"] == ["reviewer"]

    _serve_run(tmp_path, scenario)


def test_a_join_request_and_a_relay_row_move_the_stamp(home, tmp_path):
    """``outgoing`` and ``relay`` move without any mesh. Both are digested
    into the stamp; ``relay`` without its per-ping latency readings, so a
    quiet fleet that only re-pinged is still a 304."""
    async def scenario(mm, client, relay):
        mm.create("a")
        resp = await _get(client, RAIL)
        etag = resp.headers["ETag"]

        mm._outgoing["rq-1"] = {
            "request_id": "rq-1", "mesh": "far", "primary": "m2",
            "session": "s", "handle": "h", "role": "worker",
            "requested_at": "2026-12-02T00:00:00+00:00", "attach": False,
        }
        resp = await _get(client, RAIL, 200, {"If-None-Match": etag})
        assert resp.headers["ETag"] != etag
        doc = await resp.json()
        assert [r["request_id"] for r in doc["outgoing"]] == ["rq-1"]
        await _get(client, RAIL, 304, {"If-None-Match": resp.headers["ETag"]})

        relay["value"] = {"relays": [{"host": "m2", "state": "up", "rtt_ms": 5}]}
        up = await _get(client, RAIL, 200, {"If-None-Match": resp.headers["ETag"]})
        await _get(client, RAIL, 304, {"If-None-Match": up.headers["ETag"]})

        # Only the latency reading moved: the rail badge does not draw it,
        # so the answer did not change and the version does not either.
        relay["value"] = {"relays": [{"host": "m2", "state": "up", "rtt_ms": 9}]}
        await _get(client, RAIL, 304, {"If-None-Match": up.headers["ETag"]})

        relay["value"] = {"relays": [{"host": "m2", "state": "down", "rtt_ms": 9}]}
        down = await _get(client, RAIL, 200, {"If-None-Match": up.headers["ETag"]})
        assert down.headers["ETag"] != up.headers["ETag"]

    _serve_run(tmp_path, scenario)


def test_the_etag_belongs_to_the_project_it_was_read_for(home, tmp_path):
    from claude_launcher import projects

    projects.add("p")

    async def scenario(mm, client, _app):
        mm.create("a", project="p")
        mm.create("b")
        scoped = await _get(client, RAIL + "&project=p")
        every = await _get(client, RAIL)
        assert scoped.headers["ETag"] != every.headers["ETag"]
        doc = await scoped.json()
        assert [m["name"] for m in doc["meshes"]] == ["a"]
        await _get(client, RAIL + "&project=p", 304,
                   {"If-None-Match": scoped.headers["ETag"]})

        # Leaving the filter is a removal for that reader's partial answer.
        mm.set_project("a", "")
        moved = await (await _get(
            client, RAIL + "&project=p", headers={"X-Mesh-Since": doc["stamp"]},
        )).json()
        assert moved["partial"] is True
        assert moved["meshes"] == [] and moved["removed"] == ["a"]

    _serve_run(tmp_path, scenario)


def test_the_control_socket_carries_the_version_and_the_stamp(home, tmp_path):
    """The socket has no per-path headers: ``read_args.etag`` becomes the
    request's ``If-None-Match`` and ``read_args.since`` is read as the stamp,
    so a batched rail poll costs neither a body nor a row."""
    async def _read(ws, frame):
        await ws.send_json(frame)
        while True:
            msg = await asyncio.wait_for(ws.receive(), 10)
            data = json.loads(msg.data)
            if data.get("type") == "read_result":
                return data

    async def scenario(mm, client, _app):
        mm.create("a")
        mm.create("b")
        resp = await _get(client, RAIL)
        etag = resp.headers["ETag"]
        stamp = (await resp.json())["stamp"]

        async with client.ws_connect("/api/control/ws", headers=BEARER) as ws:
            await ws.receive()  # init
            data = await _read(ws, {
                "type": "read", "id": 1, "paths": [RAIL],
                "args": {RAIL: {"etag": etag, "since": stamp}},
            })
        assert data.get("not_modified") == [RAIL], data
        assert RAIL not in (data.get("answers") or {}), data
        assert data.get("etags", {}).get(RAIL) == etag, data

        # A stale version with the current stamp: the partial answer comes
        # back, and the daemon still reports the state's version beside it.
        async with client.ws_connect("/api/control/ws", headers=BEARER) as ws:
            await ws.receive()  # init
            data = await _read(ws, {
                "type": "read", "id": 2, "paths": [RAIL],
                "args": {RAIL: {"etag": '"stale"', "since": stamp}},
            })
        answer = data["answers"][RAIL]
        assert answer["partial"] is True and answer["meshes"] == []
        assert data.get("etags", {}).get(RAIL) == etag

    _serve_run(tmp_path, scenario)
