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

    def spy(self, mesh, live=None):
        calls.append(mesh.name)
        return real(self, mesh, live)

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

    def spy(self, mesh, live=None):
        calls.append(mesh.name)
        return real(self, mesh, live)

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


def test_live_members_is_in_the_stamp_row_and_follows_a_session_state(home, tmp_path):
    """``live_members`` is the one rail field that is not a stored value
    (claunch-gmjd2). A session moving out of the live partition bumps no
    roster counter, so if the stamp row did not carry the count a poll would
    answer 304 and the home card would keep a stale number -- the failure a
    reviewer named on the first version of this change.

    Pins what "live" means too: the roster's ``current`` partition (running,
    hold, delayed). ``missing`` is not live, and a paused session is not
    either -- it waits for a person, and the issue names paused as ended.
    """
    import sys

    from claude_launcher import store
    from claude_launcher.daemon.harness import SessionDef

    store.update(lambda doc: doc.update(
        {"harnesses": {"py": {"command": [sys.executable, "-u", "-c",
                                          "import sys\nprint('READY')\nfor _ in sys.stdin: pass\n"]}}}))

    async def scenario(mm, client, _app):
        mm.create("team")
        _fill(mm.get("team"), 2)          # two members with no session behind them
        first = await (await _get(client, RAIL)).json()
        (row,) = first["meshes"]
        assert row["live_members"] == 0, row   # ``missing`` is not live

        # A session with a record joins: one live member, and the stamp moves
        # even though member_count / roster_version answer the same bytes.
        mm.manager.create(SessionDef(name="live1", harness="py", cwd=str(tmp_path)))
        mm.get("team").members["live1"] = Member("live1", "live1", role="worker")
        mm._roster_changed(mm.get("team"))
        joined = await (await _get(client, RAIL)).json()
        (row,) = joined["meshes"]
        assert row["live_members"] == 1, row
        assert joined["stamp"] != first["stamp"], "the count must move the stamp"

        # Ending it (exited, no pause/hold marker -> killed) moves the stamp
        # back, with no roster change at all. This is the 304 the first
        # version of the change could not see.
        mm.manager.get("live1").exited = True   # the state field's hook moves the index
        ended = await (await _get(client, RAIL)).json()
        (row,) = ended["meshes"]
        assert row["live_members"] == 0, row
        assert ended["stamp"] != joined["stamp"], "a session ending must move the stamp"

    _serve_run(tmp_path, scenario)


def test_the_live_set_is_built_once_per_poll(home, tmp_path, monkeypatch):
    """The set is built once and threaded down, not rebuilt per mesh
    (claunch-gmjd2). ``mesh_rail_info`` used to drop its ``live`` argument, so
    every rebuilt mesh called ``state_lists().names_for`` again -- the cost
    ``live_member_names`` exists to remove, and no test noticed because the
    answer was the same.

    Counts the builds: one per poll, whether the poll rebuilds one mesh or
    many.
    """
    builds = []
    per_member = []
    real = MeshManager.live_member_names
    real_cat = MeshManager._member_category

    def spy(self):
        builds.append(1)
        return real(self)

    def cat_spy(self, mesh, member):
        # The per-member classifier is what the dropped `live` argument used
        # to reach, once per member (the reviewer measured 9 calls on 3x3).
        # Counting `live_member_names` alone did not catch that: api.py calls
        # it once per poll either way.
        per_member.append(member.handle)
        return real_cat(self, mesh, member)

    monkeypatch.setattr(MeshManager, "live_member_names", spy)
    monkeypatch.setattr(MeshManager, "_member_category", cat_spy)

    async def scenario(mm, client, _app):
        for name in ("a", "b", "c"):
            mm.create(name)
            _fill(mm.get(name), 2)
        await _get(client, RAIL)
        assert len(builds) == 1, f"one live set per poll, got {len(builds)}"
        assert per_member == [], (
            f"the set was given, so no member is classified one by one: {per_member}")

        builds.clear()
        per_member.clear()
        # A poll that rebuilds all three rows still builds the set once.
        for name in ("a", "b", "c"):
            mm.get(name).messages.append({"id": "x"})
        await _get(client, RAIL)
        assert len(builds) == 1, f"one live set per poll, got {len(builds)}"
        assert per_member == [], (
            f"a rebuilt row must not classify members: {per_member}")

    _serve_run(tmp_path, scenario)


def test_a_remote_member_keeps_its_mesh_live(home, tmp_path):
    """Another daemon's member counts as live (claunch-gmjd2).

    Its death is never reported here, so unknown is not dead. It is counted
    before the ``live`` set is read -- that set holds this daemon's sessions
    and never one of theirs -- so this pins the branch, not the set. Without
    it a mesh whose only members are remote would read as ended.
    """
    async def scenario(mm, client, _app):
        mm.create("team")
        mm.mirror = "pcA"           # our machine, so "pcB" is somebody else's
        row = mm.get("team")
        # ``members`` in the rail answer is local-only, so a remote member is
        # in the roster and not in that list: the count must still see it.
        row.members["guest"] = Member("guest", "guest-on-pcB", role="worker",
                                      machine="pcB")
        mm._roster_changed(row)
        doc = await (await _get(client, RAIL)).json()
        (team,) = doc["meshes"]
        assert team["members"] == [], team          # no local member
        assert team["live_members"] == 1, team      # the remote one is not dead

    _serve_run(tmp_path, scenario)
