"""``GET /api/mesh`` is an index; a roster is read per mesh, a page at a time
(claunch-wj2xp).

Measured 2026-11-30 on the live daemon: the list answered every mesh's
``mesh_info`` -- 29.5 MB in 4.6-7.3 s, encoded on the event loop, 7.8% of the
loop-stall samples left. These tests pin the replacement: the index's rows,
its ``since``/``ETag`` answers, that building it reads no roster, and the
paged roster's cursor, limits and scan bound.
"""

from __future__ import annotations

import asyncio

import pytest

from claude_launcher.daemon import mesh as mesh_mod
from claude_launcher.daemon.mesh import Member, MeshManager
from claude_launcher.daemon.mesh_index import MeshIndex

from test_mesh_member_state_union import BEARER, _serve


def _manager():
    from claude_launcher.daemon.manager import SessionManager

    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


def _fill(mesh, n, prefix="m"):
    """``n`` members with no session behind them (category ``missing``):
    a roster of any size without starting a process per member."""
    for i in range(n):
        handle = f"{prefix}{i:04d}"
        mesh.members[handle] = Member(handle, handle, role="worker")


def _serve_run(tmp_path, scenario):
    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            await scenario(mm, client)
        finally:
            await client.close()

    asyncio.run(run())


async def _get(client, path, status=200, headers=None):
    resp = await client.get(path, headers={**BEARER, **(headers or {})})
    assert resp.status == status, await resp.text()
    return resp


def test_the_index_has_one_row_per_mesh_and_no_roster(home, tmp_path):
    async def scenario(mm, client):
        mm.create("team")
        mm.create("other")
        team = mm.get("team")
        _fill(team, 5)
        team.messages.append({"id": "x1", "ts": "2026-11-30T01:02:03+00:00"})
        doc = await (await _get(client, "/api/mesh")).json()
        rows = {m["name"]: m for m in doc["meshes"]}
        assert set(rows) == {"team", "other"}
        row = rows["team"]
        assert row["member_count"] == 5 and row["messages"] == 1
        assert row["last_activity"] == "2026-11-30T01:02:03+00:00"
        assert rows["other"]["last_activity"] is None
        assert isinstance(row["rev"], int) and isinstance(row["def_rev"], int)
        for key in ("members", "member_links", "member_counts", "peers", "policy"):
            assert key not in row
        assert doc["stamp"] and "partial" not in doc
        assert "outgoing" in doc and "relay" in doc

    _serve_run(tmp_path, scenario)


def test_since_answers_only_the_meshes_that_changed(home, tmp_path):
    async def scenario(mm, client):
        for name in ("a", "b", "c"):
            mm.create(name)
        first = await (await _get(client, "/api/mesh")).json()
        stamp = first["stamp"]

        same = await (await _get(client, f"/api/mesh?since={stamp}")).json()
        assert same["partial"] is True
        assert same["meshes"] == [] and same["removed"] == []
        assert same["stamp"] == stamp

        mm.get("b").messages.append({"id": "m1", "ts": "2026-11-30T00:00:00+00:00"})
        mm.create("d")
        mm.delete("c")
        moved = await (await _get(client, f"/api/mesh?since={stamp}")).json()
        assert moved["partial"] is True
        assert sorted(m["name"] for m in moved["meshes"]) == ["b", "d"]
        assert moved["removed"] == ["c"]
        assert moved["stamp"] != stamp
        (b,) = [m for m in moved["meshes"] if m["name"] == "b"]
        assert b["messages"] == 1

        # The newer stamp: nothing since.
        again = await (await _get(client, f"/api/mesh?since={moved['stamp']}")).json()
        assert again["meshes"] == [] and again["removed"] == []

        # A stamp this process did not give (another boot, garbage, a
        # revision from the future) gets the whole index, not a partial one.
        for bad in ("other.1", "nonsense", f"{mm.index.boot}.999999"):
            whole = await (await _get(client, f"/api/mesh?since={bad}")).json()
            assert "partial" not in whole
            assert sorted(m["name"] for m in whole["meshes"]) == ["a", "b", "d"]

    _serve_run(tmp_path, scenario)


def test_since_with_a_project_filter_reports_a_mesh_that_left_it(home, tmp_path):
    from claude_launcher import projects

    projects.add("p")

    async def scenario(mm, client):
        mm.create("a", project="p")
        mm.create("b", project="p")
        doc = await (await _get(client, "/api/mesh?project=p")).json()
        assert sorted(m["name"] for m in doc["meshes"]) == ["a", "b"]
        mm.set_project("b", "")
        moved = await (await _get(client, f"/api/mesh?project=p&since={doc['stamp']}")).json()
        assert moved["meshes"] == [] and moved["removed"] == ["b"]

    _serve_run(tmp_path, scenario)


def test_the_index_answers_304_to_its_own_etag(home, tmp_path):
    async def scenario(mm, client):
        mm.create("a")
        resp = await _get(client, "/api/mesh")
        etag = resp.headers["ETag"]
        resp = await _get(client, "/api/mesh", 304, {"If-None-Match": etag})
        assert resp.headers["ETag"] == etag
        mm.get("a").messages.append({"id": "m1"})
        resp = await _get(client, "/api/mesh", 200, {"If-None-Match": etag})
        assert resp.headers["ETag"] != etag

    _serve_run(tmp_path, scenario)


def test_the_index_refuses_a_roster_query_and_an_unknown_view(home, tmp_path):
    async def scenario(mm, client):
        for query in ("state=all", "cursor=x", "limit=5"):
            resp = await _get(client, f"/api/mesh?{query}", 400)
            assert "/members" in (await resp.json())["error"]
        await _get(client, "/api/mesh?view=full", 400)

    _serve_run(tmp_path, scenario)


def test_the_index_reads_no_roster(home, tmp_path, monkeypatch):
    """The property the change is for, counted: building the index does not
    iterate any mesh's roster, classify a member, build a member row or a
    member graph, or walk the message log -- with 300 members, it reads the
    roster's length and nothing else."""
    calls = []

    def counting(name, real):
        def wrapped(self, *a, **k):
            calls.append(name)
            return real(self, *a, **k)
        return wrapped

    async def scenario(mm, client):
        mm.create("team")
        team = mm.get("team")
        _fill(team, 300)
        roster = team.members
        for name in ("__iter__", "items", "values", "keys"):
            real = getattr(mesh_mod._Roster, name)

            def make(real=real, name=name):
                def wrapped(self, *a, **k):
                    if self is roster:
                        calls.append("roster." + name)
                    return real(self, *a, **k)
                return wrapped

            monkeypatch.setattr(mesh_mod._Roster, name, make(), raising=False)
        for cls, names in ((MeshManager, ("_member_category", "_member_row", "mesh_info",
                                          "_reachability", "_local_lineage",
                                          "mesh_rail_info")),
                           (mesh_mod.Mesh, ("pending", "owed", "member_edge_snapshot",
                                            "member_neighbour_snapshot", "member_facts"))):
            for name in names:
                monkeypatch.setattr(cls, name, counting(name, getattr(cls, name)))
        calls.clear()
        doc = await (await _get(client, "/api/mesh")).json()
        assert doc["meshes"][0]["member_count"] == 300
        await _get(client, f"/api/mesh?since={doc['stamp']}")
        assert calls == []
        # The roster page does read it, which is what the spies see.
        await _get(client, "/api/mesh/team/members?state=all&limit=10")
        assert "_member_row" in calls

    _serve_run(tmp_path, scenario)


def test_a_roster_is_walked_by_cursor_to_its_end(home, tmp_path):
    async def scenario(mm, client):
        mm.create("team")
        _fill(mm.get("team"), 23)
        seen = []
        cursor = None
        pages = 0
        while True:
            path = "/api/mesh/team/members?state=all&limit=10"
            if cursor:
                path += f"&cursor={cursor}"
            page = await (await _get(client, path)).json()
            pages += 1
            assert ("mesh" in page) is (cursor is None)
            seen.extend(m["handle"] for m in page["members"])
            assert page["members"] and page["members"][0]["category"] == "missing"
            assert page["members"][0]["pending"] is None  # usage only when asked
            cursor = page["next_cursor"]
            if not cursor:
                break
        assert pages == 3
        assert seen == sorted(mm.get("team").members)
        first = await (await _get(client, "/api/mesh/team/members?state=all")).json()
        assert first["mesh"]["member_count"] == 23 and first["mesh"]["name"] == "team"
        assert first["next_cursor"] is None
        assert len(first["members"]) == 23  # default limit 200

    _serve_run(tmp_path, scenario)


def test_a_roster_walk_survives_a_member_leaving_between_pages(home, tmp_path):
    async def scenario(mm, client):
        mm.create("team")
        team = mm.get("team")
        _fill(team, 6)
        page = await (await _get(client, "/api/mesh/team/members?state=all&limit=3")).json()
        assert [m["handle"] for m in page["members"]] == ["m0000", "m0001", "m0002"]
        del team.members["m0002"]  # the cursor's own member
        del team.members["m0003"]
        nxt = await (await _get(
            client, f"/api/mesh/team/members?state=all&limit=3&cursor={page['next_cursor']}"
        )).json()
        assert [m["handle"] for m in nxt["members"]] == ["m0004", "m0005"]
        assert nxt["next_cursor"] is None

    _serve_run(tmp_path, scenario)


@pytest.mark.parametrize("query", [
    "limit=0", "limit=501", "limit=x", "cursor=notacursor", "cursor=W10",
    "state=nope",
])
def test_a_bad_page_request_is_400(home, tmp_path, query):
    async def scenario(mm, client):
        mm.create("team")
        await _get(client, f"/api/mesh/team/members?{query}", 400)

    _serve_run(tmp_path, scenario)


def test_a_page_examines_at_most_the_scan_bound(home, tmp_path, monkeypatch):
    """A filter that keeps few of a long roster answers a short page with a
    cursor rather than walking the rest in one request."""
    monkeypatch.setattr(mesh_mod, "MEMBER_SCAN_MAX", 5)
    examined = []
    real = MeshManager._member_category

    def spy(self, mesh, member):
        examined.append(member.handle)
        return real(self, mesh, member)

    monkeypatch.setattr(MeshManager, "_member_category", spy)

    async def scenario(mm, client):
        mm.create("team")
        _fill(mm.get("team"), 12)  # all ``missing``: ``current`` keeps none
        cursor, pages = None, 0
        while True:
            examined.clear()
            path = "/api/mesh/team/members"
            if cursor:
                path += f"?cursor={cursor}"
            page = await (await _get(client, path)).json()
            pages += 1
            assert page["members"] == []
            assert len(examined) <= 5
            cursor = page["next_cursor"]
            if not cursor:
                break
        assert pages == 3

    _serve_run(tmp_path, scenario)


def test_the_definition_revision_moves_on_a_join(home, tmp_path):
    async def scenario(mm, client):
        from claude_launcher.daemon.harness import SessionDef
        from test_mesh import _register_py_harness

        _register_py_harness()
        mm.create("team")
        before = mm.get("team").def_rev
        mm.manager.create(SessionDef(name="w1", harness="py", cwd=str(tmp_path)))
        await mm.join("team", "w1", role="worker")
        assert mm.get("team").def_rev > before
        doc = await (await _get(client, "/api/mesh")).json()
        assert doc["meshes"][0]["def_rev"] == mm.get("team").def_rev
        await mm.manager.shutdown_all()

    _serve_run(tmp_path, scenario)


def test_the_index_forgets_old_removals_and_then_answers_whole(monkeypatch):
    from claude_launcher.daemon import mesh_index

    monkeypatch.setattr(mesh_index, "REMOVALS_KEPT", 2)
    idx = MeshIndex()
    idx.refresh([{"name": n} for n in "abcd"])
    old = idx.stamp()
    assert idx.since(old) == idx.rev
    idx.refresh([{"name": "d"}])  # three removals, two kept
    assert idx.since(old) is None
    assert idx.since(idx.stamp()) == idx.rev
    assert idx.removed_after(idx.rev - 2) == ["b", "c"]


def test_the_timeline_reads_the_index_by_since_and_only_changed_rosters(
    home, tmp_path, monkeypatch
):
    """The timeline's ``meshes`` collector, against the real routes: its
    first run reads every roster; a run with nothing changed reads the index
    only; a run after one mesh moved reads that mesh's roster only."""
    from claude_launcher.timeline import collect
    from claude_launcher.timeline.ledger import Ledger

    asked = []

    class Stub:
        def __init__(self, client):
            self.client = client

        async def get(self, path, **params):
            params = {k: v for k, v in params.items() if v is not None}
            asked.append((path, params))
            if path == "/api/projects":
                return {"projects": []}
            resp = await self.client.get(path, params=params, headers=BEARER)
            assert resp.status == 200, await resp.text()
            return await resp.json()

    async def scenario(mm, client):
        mm.create("a")
        mm.create("b")
        mm.get("a").members["x"] = Member("x", "x", machine="far", role="leader")
        led = Ledger(tmp_path / "ledger.sqlite3")
        col = collect.Collector(Stub(client), led)

        def rosters():
            return [p for p, _ in asked if p.endswith("/members")]

        await col.meshes()
        assert sorted(rosters()) == ["/api/mesh/a/members", "/api/mesh/b/members"]
        assert asked[0] == ("/api/mesh", {})
        refs = {m["name"]: m for m in led.ref("meshes", [])}
        assert [x["session"] for x in refs["a"]["members"]] == ["x"]  # remote: current

        asked.clear()
        await col.meshes()
        assert asked[0][0] == "/api/mesh" and "since" in asked[0][1]
        assert rosters() == []
        assert {m["name"] for m in led.ref("meshes", [])} == {"a", "b"}

        asked.clear()
        mm.get("b").members["y"] = Member("y", "y", machine="far", role="worker")
        await col.meshes()
        assert rosters() == ["/api/mesh/b/members"]
        refs = {m["name"]: m for m in led.ref("meshes", [])}
        assert [x["session"] for x in refs["b"]["members"]] == ["y"]
        assert [x["session"] for x in refs["a"]["members"]] == ["x"]

        asked.clear()
        mm.delete("a")
        await col.meshes()
        assert rosters() == []
        assert {m["name"] for m in led.ref("meshes", [])} == {"b"}

    _serve_run(tmp_path, scenario)


def test_the_wizard_finds_a_parents_mesh_from_its_spawn_report():
    """``mesh_of`` reads the daemon's ``parent_meshes`` for the session
    instead of scanning every roster, which the index no longer carries;
    a parent channel is not a team mesh."""
    from claude_launcher import wizard

    class Client:
        def __init__(self):
            self.asked = []

        def get(self, path):
            self.asked.append(path)
            if path == "/api/sessions/p/children":
                return {"parent_meshes": [
                    {"mesh": "parent-p", "parent_channel": ["p", "c"]},
                    {"mesh": "team"},
                ]}
            raise AssertionError(path)

    client = Client()
    assert wizard.DaemonSources(client).mesh_of("p") == "team"
    assert client.asked == ["/api/sessions/p/children"]


def test_the_wizard_walks_a_roster_and_falls_back_on_an_older_daemon():
    from claude_launcher import daemon_client, wizard

    class Client:
        def __init__(self, old):
            self.old, self.asked = old, []

        def get(self, path):
            self.asked.append(path)
            if path.startswith("/api/sessions?"):
                return {"sessions": []}
            if path == "/api/mesh":
                return {"meshes": [{"name": "m"}]}
            if path.startswith("/api/mesh/m/members"):
                if self.old:
                    raise daemon_client.DaemonClientError("405", status=405)
                if "cursor=" not in path:
                    return {"members": [{"handle": "a", "session": "a"}],
                            "next_cursor": "C"}
                return {"members": [{"handle": "b", "session": "b"}], "next_cursor": None}
            if path == "/api/mesh/m":
                return {"members": [{"handle": "z", "session": "z"}]}
            raise AssertionError(path)

    new = Client(old=False)
    assert wizard.DaemonSources(new).members("m") == ["a", "b"]
    assert "/api/mesh/m/members?cursor=C" in new.asked
    old = Client(old=True)
    assert wizard.DaemonSources(old).members("m") == ["z"]
