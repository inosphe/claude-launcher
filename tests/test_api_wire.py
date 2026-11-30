"""What the dashboard's recurring polls put on the wire.

The rail and the sidebar are fed by ``/api/sessions`` and ``/api/mesh``
every few seconds, from every open tab. Measured on a working daemon (193
sessions, nine meshes) the pair was 1.3MB per tick: a fifth of the session
list was ``\\uXXXX`` escapes of Korean task text, and 480KB of the mesh
list was the pairwise member graph that only the per-mesh views draw. These
pin the shape that replaced it — UTF-8 bodies, gzip past a threshold, and a
mesh list without the graph — so a later "simplification" cannot put the
megabyte back without a test saying so.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time

from claude_launcher import store
from claude_launcher.daemon import api as api_mod
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

BEARER = {"Authorization": "Bearer sekrit"}

CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip())\n"
)


def _register_py_harness() -> None:
    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )


async def _serve(mgr, mm):
    from aiohttp.test_utils import TestClient, TestServer

    app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


def test_json_goes_out_as_utf8_and_a_lone_surrogate_falls_back():
    """Korean text is sent as itself, three bytes a character rather than
    six of escape; a string that cannot be encoded still gets an answer."""
    text = api_mod._dumps({"task": "세션 목록"})
    assert text == '{"task": "세션 목록"}'
    # A lone surrogate (what a filename decoded with surrogateescape looks
    # like) cannot be UTF-8; the payload is escaped instead of raising.
    text = api_mod._dumps({"path": "bad\udcff"})
    assert text == json.dumps({"path": "bad\udcff"})
    assert text.encode("utf-8")  # the escaped form is plain ASCII


def test_large_bodies_are_gzipped_when_asked_and_small_ones_are_not(home, tmp_path):
    """The threshold, seen from the client: a body past ``JSON_GZIP_MIN`` comes
    back compressed for a client that accepts it, a small one as it is, and a
    client that does not accept gzip gets plain text either way."""

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            # Four FAQ answers near the field's own cap make the catalogue
            # cross the threshold; a real route, since the router is frozen
            # once the server is up.
            for i in range(4):
                resp = await client.post(
                    "/api/briefing/faq", headers=BEARER,
                    json={"question": f"q{i}", "answer": "x" * 4900},
                )
                assert resp.status in (200, 201), await resp.text()
            resp = await client.get(
                "/api/briefing/faq", headers={**BEARER, "Accept-Encoding": "gzip"}
            )
            assert resp.status == 200
            assert resp.headers.get("Content-Encoding") == "gzip"
            big = await resp.json()  # the client inflates it
            assert len(json.dumps(big)) >= api_mod.JSON_GZIP_MIN
            resp = await client.get(
                "/api/briefing/faq", headers={**BEARER, "Accept-Encoding": "identity"}
            )
            assert resp.headers.get("Content-Encoding") is None
            assert (await resp.json()) == big
            resp = await client.get("/api/health", headers={"Accept-Encoding": "gzip"})
            assert resp.headers.get("Content-Encoding") is None
            assert resp.headers["Content-Type"].startswith("application/json")
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_mesh_list_leaves_the_member_graph_to_the_mesh_view(home, tmp_path):
    """``/api/mesh?view=rail`` (the sidebar's poll) carries no
    ``member_links``; ``/api/mesh/<name>`` (what the mesh page and the flow
    view fetch) still does, so the diagram that draws the graph has it and
    the rail that never did stops paying for it."""

    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            for name in ("lead", "dev"):
                mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path)))
                await mm.join("team", name)
            listed = await (
                await client.get("/api/mesh?view=rail", headers=BEARER)
            ).json()
            (entry,) = [m for m in listed["meshes"] if m["name"] == "team"]
            assert "member_links" not in entry
            assert {m["handle"] for m in entry["members"]} == {"lead", "dev"}
            one = await (await client.get("/api/mesh/team", headers=BEARER)).json()
            pairs = {frozenset((e["a"], e["b"])) for e in one["member_links"]}
            assert frozenset(("lead", "dev")) in pairs
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_rail_polls_carry_no_number_that_moves_by_itself(home, tmp_path, monkeypatch):
    """A rail answer is the same bytes until something happens (claunch-4thlk.1).

    Measured on a working daemon, the sessions, cflow and mesh rails were 0/5
    identical five seconds apart, and none of the differences was news: a
    countdown's remaining seconds, the tps reading's age, the relay's last
    round trip. The countdowns became absolute times (test_cflow_timers,
    test_reminder_clock); these two are left off the rail, which does not
    draw them -- the age is drawn from ``ts``, and the latency badge reads the
    relay's round trip off the control socket's pong. The mesh index leaves
    them off too (claunch-wj2xp: its ETag must not move every ping); the
    mesh document still carries the round trip for whoever asks for it."""

    _register_py_harness()
    relay = {
        "configured": True, "connected": True, "count": 1, "connected_count": 1,
        "relays": [{"id": "r1", "url": "wss://r", "connected": True,
                    "rtt_ms": 41.5, "rtt_age": 3.2, "pending_ms": None}],
    }

    def tps(info, *args, **kwargs):
        info["tps"] = {"ts": "2026-10-19T10:00:00+00:00", "age_s": 12, "idle": False}
        return info

    monkeypatch.setattr(api_mod.metering, "attach", tps)

    async def run():
        from aiohttp.test_utils import TestClient, TestServer

        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm,
                        relay_state=lambda: json.loads(json.dumps(relay)))
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            mgr.create(SessionDef(name="w1", harness="py", cwd=str(tmp_path)))
            rail = await (await client.get("/api/mesh?view=rail", headers=BEARER)).json()
            (row,) = rail["relay"]["relays"]
            assert row == {"id": "r1", "url": "wss://r", "connected": True}
            index = await (await client.get("/api/mesh", headers=BEARER)).json()
            assert index["relay"]["relays"][0] == row
            mm.create("m")
            full = await (await client.get("/api/mesh/m", headers=BEARER)).json()
            assert full["relay"]["relays"][0]["rtt_ms"] == 41.5

            listed = await (await client.get(
                "/api/sessions?view=rail&state=current", headers=BEARER)).json()
            (w1,) = [s for s in listed["sessions"] if s["name"] == "w1"]
            assert w1["tps"] == {"ts": "2026-10-19T10:00:00+00:00", "idle": False}
            # The non-rail list is unchanged: its readers may want the age.
            listed = await (await client.get("/api/sessions", headers=BEARER)).json()
            (w1,) = [s for s in listed["sessions"] if s["name"] == "w1"]
            assert w1["tps"]["age_s"] == 12
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_sessions_rail_sends_only_the_rows_a_page_does_not_hold(home, tmp_path):
    """The row delta (claunch-4thlk.3), through the control socket that
    carries it, with shared reads on -- the list is one answer for every
    page, and the cut from it is each page's own.

    A read that sends ``rows: {}`` gets every row with its digest; sent
    again with those digests it gets no rows, every name, ``delta``; a row
    that changed comes back alone; a page holding other digests (a second
    tab) gets its own cut; and HTTP, which carries no digests, gets the list
    it always had."""

    _register_py_harness()
    path = "/api/sessions?view=rail&state=current"

    async def read(ws, rid, rows):
        await ws.send_json({"type": "read", "id": rid, "paths": [path],
                            "args": {path: {"rows": rows}}})
        while True:
            data = json.loads((await asyncio.wait_for(ws.receive(), 10)).data)
            if data.get("type") == "read_result" and data.get("id") == rid:
                return data["answers"][path]

    async def run():
        from aiohttp.test_utils import TestClient, TestServer

        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm,
                        shared_read_max_age=60.0)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            for name in ("a1", "a2"):
                mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path)))
            async with client.ws_connect("/api/control/ws", headers=BEARER) as ws:
                await ws.receive()  # init
                first = await read(ws, 1, {})
                assert first["delta"] is True
                assert sorted(first["names"]) == ["a1", "a2"]
                assert sorted(r["name"] for r in first["sessions"]) == ["a1", "a2"]
                held = first["row_hashes"]
                assert sorted(held) == ["a1", "a2"]

                second = await read(ws, 2, held)
                assert second["sessions"] == [] and second["row_hashes"] == {}
                assert second["names"] == first["names"]

                # Another page holding a stale digest for a1 gets a1, from the
                # same shared answer.
                other = await read(ws, 3, {**held, "a1": "0" * 16})
                assert [r["name"] for r in other["sessions"]] == ["a1"]
                assert other["row_hashes"] == {"a1": held["a1"]}

            # HTTP carries no digests: the whole list, no delta.
            whole = await (await client.get(path, headers=BEARER)).json()
            assert "delta" not in whole
            assert sorted(r["name"] for r in whole["sessions"]) == ["a1", "a2"]
            assert whole["sessions"] == first["sessions"]
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_rail_names_each_status_check_once_and_defers_exited_commits():
    """claunch-4thlk.5: what repeated on every rail row is said once."""
    check = {"id": "c1", "name": "C", "question": "committed?", "answer": "yes",
             "reported_at": "2026-10-19T00:00:00+00:00", "source": "agent"}
    rows = [
        {"name": "live", "status": "running", "status_checks": [dict(check)],
         "rail_commits": {"commits": [{"sha": "a"}], "more": 0}},
        {"name": "gone", "status": "exited",
         "status_checks": [dict(check, answer="no")],
         "rail_commits": {"commits": [{"sha": "b"}], "more": 3}},
        {"name": "bare", "status": "exited"},
    ]
    defs = api_mod._rail_slim_rows(rows)
    assert defs == {"c1": {"name": "C", "question": "committed?"}}
    assert rows[0]["status_checks"] == [{"id": "c1", "answer": "yes",
                                         "reported_at": "2026-10-19T00:00:00+00:00",
                                         "source": "agent"}]
    assert rows[1]["status_checks"][0]["answer"] == "no"
    # A live card keeps its chips; an exited one reads them when selected.
    assert rows[0]["rail_commits"]["commits"] == [{"sha": "a"}]
    assert "rail_commits" not in rows[1] and rows[1]["rail_commits_deferred"] is True
    assert rows[2] == {"name": "bare", "status": "exited"}


def test_the_caller_views_carry_only_what_their_reader_uses(home, tmp_path):
    """Three shaped answers replace one 29MB one (claunch-9ou8p).

    Each caller read a few fields and paid for the whole roster: the member
    graph is quadratic, and ``pending``/``owed`` walk the message log per
    member. The views must carry exactly what their reader touches -- the
    equivalence this pins is the reviewer set (``workspace_check``) and the
    request rows (``claunch mesh requests``), not a field list for its own
    sake."""

    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            for name, role in (("lead", "leader"), ("rev", "reviewer"), ("dev", "worker")):
                mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path)))
                await mm.join("team", name, role=role)
            # The mesh document: the roster the list no longer carries
            # (claunch-wj2xp).
            full_team = await (await client.get("/api/mesh/team", headers=BEARER)).json()

            reviewers = await (
                await client.get("/api/mesh?view=reviewers", headers=BEARER)
            ).json()
            (rev_team,) = [m for m in reviewers["meshes"] if m["name"] == "team"]
            assert {row["session"] for row in rev_team["reviewers"]} == {"rev"}
            assert "members" not in rev_team and "member_links" not in rev_team
            # The same predicate the full answer's roster answers.
            assert {row["session"] for row in rev_team["reviewers"]} == {
                m["session"] for m in full_team["members"]
                if m["local"] and m["role"] == "reviewer"
            }

            reqs = await (
                await client.get("/api/mesh?view=requests", headers=BEARER)
            ).json()
            # No pending request: the mesh is left out entirely rather than
            # sent as an empty row, so the answer is bytes of nothing.
            assert reqs["meshes"] == []
            assert set(reqs) == {"meshes", "outgoing", "relay"}

            # A mesh that does have one pending request must send the SAME
            # rows the full answer sends for it -- an empty-only check passes
            # while both sides are empty and says nothing about the rows
            # (claunch-9ou8p rework).
            team = mm.get("team")
            team.pending_requests["req-test1"] = {
                "id": "req-test1", "machine": "elsewhere", "session": "newbie",
                "handle": "nb", "role": "worker", "subroles": [],
                "reply_token": "t", "requested_at": "2026-11-30T00:00:00+00:00",
            }
            full_team2 = await (await client.get("/api/mesh/team", headers=BEARER)).json()
            reqs2 = await (
                await client.get("/api/mesh?view=requests", headers=BEARER)
            ).json()
            (req_team,) = [m for m in reqs2["meshes"] if m["name"] == "team"]
            assert req_team["requests"], "the pending request is carried"
            assert req_team["requests"] == full_team2["requests"]
            assert [r["id"] for r in req_team["requests"]] == ["req-test1"]
            # and the whole roster is still not sent with it
            assert "members" not in req_team and "member_links" not in req_team
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_reviewer_view_honours_the_same_roster_state_as_the_full_answer(
    home, tmp_path
):
    """An exited reviewer is hidden by default and comes back with ``state=all``.

    The view exists so ``workspace_check`` can stop paying for the full
    answer (claunch-9ou8p), and the price of a hand-shaped view is that it
    can quietly disagree with the answer it replaced. A reviewer that has
    exited is the case this used to get wrong: the full answer drops it
    (default ``current``) while the view kept it, so ``state=all`` was the
    only answer the two agreed on.
    """

    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            for name, role in (("rev", "reviewer"), ("old", "reviewer"),
                               ("dev", "worker")):
                mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path)))
                await mm.join("team", name, role=role)
            mgr.kill("old")
            deadline = time.monotonic() + 20
            while not mgr.get("old").exited:
                assert time.monotonic() < deadline, "the killed session never exited"
                await asyncio.sleep(0.05)

            async def get(path):
                resp = await client.get(path, headers=BEARER)
                assert resp.status == 200, await resp.text()
                return await resp.json()

            def full_reviewers(team):
                return {m["session"] for m in team["members"]
                        if m["local"] and m["role"] == "reviewer"}

            def view_reviewers(doc):
                (team,) = [m for m in doc["meshes"] if m["name"] == "team"]
                return {row["session"] for row in team["reviewers"]}

            # Default: the exited reviewer is gone from both, and they agree.
            assert view_reviewers(await get("/api/mesh?view=reviewers")) == {"rev"}
            assert full_reviewers(await get("/api/mesh/team")) == {"rev"}
            # Asked for, it is back in both, and they still agree.
            every = "/api/mesh?view=reviewers&state=all"
            assert view_reviewers(await get(every)) == {"rev", "old"}
            assert full_reviewers(await get("/api/mesh/team?state=all")) == {"rev", "old"}
            # A state the view cannot honour is refused, not silently ignored.
            bad = await client.get("/api/mesh?view=reviewers&state=nope", headers=BEARER)
            assert bad.status == 400
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_picker_view_gives_the_same_responder_pool_as_the_full_answer(
    home, tmp_path
):
    """``cflow/responders.pool`` reads a roster and one session's own edges.

    The first version of this view dropped ``member_links`` entirely, which
    would have made ``_reachable`` empty -- every candidate silently
    unreachable, a worse failure than the timeout it fixed. So the equivalence
    is checked against the pool the routing actually builds, not the field
    list: same candidates, same roles, same reachability, same hierarchy."""

    _register_py_harness()
    from claude_launcher.cflow import responders

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            for name, role in (("lead", "leader"), ("rev", "reviewer"),
                               ("kid", "worker")):
                mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path),
                                      parent="lead" if name != "lead" else None))
                await mm.join("team", name, role=role)
            full_team = await (await client.get("/api/mesh/team", headers=BEARER)).json()
            picker = await (
                await client.get("/api/mesh?view=picker&session=lead", headers=BEARER)
            ).json()
            (pick_team,) = [m for m in picker["meshes"] if m["name"] == "team"]

            before = responders._pool_from(full_team, "lead")
            after = responders._pool_from(pick_team, "lead")
            assert before.problem == after.problem == ""
            assert before.me == after.me == "lead"
            assert set(before.members) == set(after.members) == {"rev", "kid"}
            import dataclasses
            for handle, responder in before.members.items():
                # ``reachability`` is the live status of the session behind
                # the handle, not a roster fact: the two reads happen a few
                # milliseconds apart and a py session moves starting -> busy.
                # Everything the routing decides on is compared as it is.
                assert (
                    dataclasses.replace(after.members[handle], reachability="")
                    == dataclasses.replace(responder, reachability="")
                )
            for field in ("reachable", "ancestors", "descendants", "siblings",
                          "roots", "orphans", "generation", "blacklisted",
                          "orphan_of"):
                assert getattr(before, field) == getattr(after, field), field

            # The quadratic table and the per-member message walk are gone.
            assert len(pick_team["member_links"]) == len(before.reachable)
            assert all(m["pending"] is None for m in pick_team["members"])
            # A session in no mesh gets an empty list, not the whole fleet.
            none = await (
                await client.get(
                    "/api/mesh?view=picker&session=nobody", headers=BEARER
                )
            ).json()
            assert none["meshes"] == []
            missing = await client.get("/api/mesh?view=picker", headers=BEARER)
            assert missing.status == 400
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_ls_commands_member_total_survives_the_rail_view(home, tmp_path):
    """``?view=rail`` states ``member_count`` and sends only local members.

    ``_member_total`` reads ``member_counts.all`` first; the rail has neither
    that nor the ended members, so its ``len(members)`` fallback would print
    this daemon's membership of a mesh as the mesh's size (claunch-9ou8p).
    The two shapes are read off ONE real mesh here, so the numbers are the
    daemon's own and not two dicts written to agree (claunch-9ou8p rework).
    """

    from claude_launcher import cli_mesh
    from claude_launcher.daemon.mesh import Member

    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        try:
            mm.create("team")
            for name in ("a", "b", "c"):
                mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path)))
                await mm.join("team", name, role="worker")
            mesh = mm.get("team")
            # A guest member on another daemon: the full answer counts it, the
            # rail does not list it, and both must still total the same.
            mesh.members["far"] = Member("far", "far", machine="other-host",
                                         role="worker")
            full = mm.mesh_info(mesh)
            rail = mm.mesh_rail_info(mesh)

            assert full["member_counts"]["all"] == 4
            assert [m["session"] for m in rail["members"]] == ["a", "b", "c"]
            # The rail still states the whole size, and the command reads it.
            assert rail["member_count"] == full["member_counts"]["all"] == 4
            assert cli_mesh._member_total(full) == 4
            assert cli_mesh._member_total(rail) == 4
            # What the fallback would answer if ``member_count`` were dropped
            # is the bug: 3, this daemon's membership, not the mesh's size.
            assert cli_mesh._member_total({"members": rail["members"]}) == 3
            # An older daemon sends neither count: the roster is the answer.
            assert cli_mesh._member_total({"members": full["members"]}) == 4
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())
