"""The mesh roster routes default to the current members (claunch-cj2th).

``member_links`` is every pair of the members sent, and ended members are
kept for good: on the claunch mesh (1559 members, 1350 killed or archived)
the old ``all`` default made ``GET /api/mesh`` 1,214,461 pairs and 67MB,
past the 5s budget of cflow's responder lookup. A caller that needs the
ended members asks for them; these tests pin both halves.
"""

from __future__ import annotations

import asyncio

from claude_launcher import cli_mesh, mesh_mcp, workspec_import
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.mesh import DEFAULT_MEMBER_STATE, MeshManager

from test_mesh import _register_py_harness, _wait_exited
from test_mesh_member_state_union import BEARER, _serve


def test_the_default_state_is_current():
    assert DEFAULT_MEMBER_STATE == "current"


def test_the_roster_routes_leave_out_ended_members_unless_asked(home, tmp_path):
    """Two live members and one killed: no ``state`` sends the live two and
    only their pair; ``state=all`` sends all three and all three pairs; the
    counts are over every member either way; the rail view is unchanged."""
    from claude_launcher.daemon.manager import SessionManager

    _register_py_harness()
    proj = tmp_path / "proj"
    proj.mkdir()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            for name in ("a", "b", "gone"):
                mgr.create(SessionDef(name=name, harness="py", cwd=str(proj)))
                await mm.join("team", name, handle=name)
            mgr.kill("gone")
            await _wait_exited(mgr.get("gone"))

            async def get(path):
                resp = await client.get(path, headers=BEARER)
                assert resp.status == 200, await resp.text()
                return await resp.json()

            def view(doc):
                pairs = {(e["a"], e["b"]) for e in doc["member_links"]}
                return {m["handle"] for m in doc["members"]}, pairs

            one = await get("/api/mesh/team")
            assert view(one) == ({"a", "b"}, {("a", "b")})
            assert one["member_state"] == "current"
            assert one["member_counts"]["all"] == 3
            assert one["member_counts"]["killed"] == 1

            every = await get("/api/mesh/team?state=all")
            assert view(every) == (
                {"a", "b", "gone"},
                {("a", "b"), ("a", "gone"), ("b", "gone")},
            )

            # The paged roster takes the same filter (claunch-wj2xp).
            def page_view(doc):
                pairs = {tuple(sorted((a, b))) for a, near in doc["links"].items()
                         for b in near}
                return {m["handle"] for m in doc["members"]}, pairs

            page = await get("/api/mesh/team/members?links=1")
            assert page["state"] == "current"
            assert page_view(page) == view(one)
            assert page["mesh"]["member_count"] == 3
            page = await get("/api/mesh/team/members?links=1&state=all")
            assert page_view(page) == view(every)
            page = await get("/api/mesh/team/members?state=killed")
            assert {m["handle"] for m in page["members"]} == {"gone"}
            bad = await client.get("/api/mesh/team/members?state=nope", headers=BEARER)
            assert bad.status == 400

            # The list is an index: it carries no roster, and a roster
            # filter sent to it is refused with where a roster is read.
            listed = await get("/api/mesh")
            (team,) = [m for m in listed["meshes"] if m["name"] == "team"]
            assert "members" not in team and team["member_count"] == 3
            bad = await client.get("/api/mesh?state=all", headers=BEARER)
            assert bad.status == 400
            assert "/members" in (await bad.json())["error"]

            # The rail view never carried the roster filter.
            rail = await get("/api/mesh?view=rail&state=nope")
            assert [m["name"] for m in rail["meshes"]] == ["team"]

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


class _Client:
    """A daemon client that records the paths it was asked for."""

    def __init__(self, answer):
        self.answer = answer
        self.paths = []

    def get(self, path, **_kw):
        self.paths.append(path)
        return self.answer


#: One page of ``GET /api/mesh/<name>/members`` (claunch-wj2xp): the last
#: one, and the first, so it carries the mesh header.
ROSTER = {
    "members": [{
        "handle": "a", "session": "sa", "role": "worker", "roles": ["worker"],
        "reachability": "local", "subroles": [],
    }],
    "links": {"a": []},
    "next_cursor": None,
    "mesh": {"name": "m", "member_count": 5, "peers": []},
}


def _cli(monkeypatch, argv, answer=ROSTER):
    from claude_launcher import cli

    client = _Client(answer)
    monkeypatch.setattr(
        cli_mesh.daemon_client, "ensure_running", lambda *a, **k: client
    )
    assert cli.main(argv) == 0
    return client


def test_mesh_members_asks_for_the_state_it_is_given(home, monkeypatch, capsys):
    base = "/api/mesh/m/members?usage=1&links=1"
    assert _cli(monkeypatch, ["mesh", "members", "m"]).paths == [base]
    client = _cli(monkeypatch, ["mesh", "members", "m", "--state", "all"])
    assert client.paths == [base + "&state=all"]
    client = _cli(monkeypatch, ["mesh", "members", "m", "--state", "killed,archived"])
    assert client.paths == [base + "&state=killed%2Carchived"]


def test_mesh_members_says_where_the_ended_members_are(home, monkeypatch, capsys):
    empty = {**ROSTER, "members": [], "links": {},
             "mesh": {**ROSTER["mesh"], "member_count": 4}}
    _cli(monkeypatch, ["mesh", "members", "m"], empty)
    out = capsys.readouterr().out
    assert "no current members (4 in all; --state all lists them)" in out
    assert "no members yet" not in out

    _cli(monkeypatch, ["mesh", "members", "m"],
         {**empty, "mesh": {**ROSTER["mesh"], "member_count": 0}})
    assert "has no members yet" in capsys.readouterr().out


class _Pages:
    """A daemon client that answers a roster in pages, by cursor."""

    def __init__(self, pages):
        self.pages = pages
        self.paths = []

    def get(self, path, **_kw):
        self.paths.append(path)
        cursor = path.split("cursor=", 1)[1] if "cursor=" in path else None
        return self.pages[cursor]


def test_mesh_members_walks_every_page_and_prints_each_pair_once(
    home, monkeypatch, capsys
):
    """``claunch mesh members`` reads the paged roster to its last page, one
    request after another, and prints a pair once whichever page saw it --
    and only between members it printed (claunch-wj2xp)."""
    from claude_launcher import cli

    row = lambda h: {"handle": h, "session": h, "role": "worker",  # noqa: E731
                     "reachability": "idle", "subroles": []}
    client = _Pages({
        None: {"members": [row("a"), row("b")], "links": {"a": ["b", "c", "zz"], "b": ["a"]},
               "next_cursor": "P2", "mesh": {"name": "m", "member_count": 3, "peers": []},
               "relay": None},
        "P2": {"members": [row("c")], "links": {"c": ["a"]}, "next_cursor": None},
    })
    monkeypatch.setattr(cli_mesh.daemon_client, "ensure_running", lambda *a, **k: client)
    assert cli.main(["mesh", "members", "m"]) == 0
    assert client.paths == ["/api/mesh/m/members?usage=1&links=1",
                            "/api/mesh/m/members?usage=1&links=1&cursor=P2"]
    out = capsys.readouterr().out
    assert [line.split()[0] for line in out.splitlines()[:3]] == ["a", "b", "c"]
    assert "connected pairs (2):" in out
    assert "a <-> b" in out and "a <-> c" in out and "zz" not in out


def test_mesh_members_reads_the_mesh_document_from_an_older_daemon(
    home, monkeypatch, capsys
):
    """A daemon started before the paged route answers its GET with 405 (the
    path has only the join's POST): the command reads ``/api/mesh/<name>``
    as before rather than failing."""
    from claude_launcher import cli

    class Old(_Client):
        def get(self, path, **_kw):
            self.paths.append(path)
            if "/members" in path:
                raise cli_mesh.daemon_client.DaemonClientError("405", status=405)
            return self.answer

    old = {"members": ROSTER["members"], "member_links": [],
           "member_counts": {"all": 5}, "peers": []}
    client = Old(old)
    monkeypatch.setattr(cli_mesh.daemon_client, "ensure_running", lambda *a, **k: client)
    assert cli.main(["mesh", "members", "m"]) == 0
    assert client.paths[-1] == "/api/mesh/m"
    assert capsys.readouterr().out.split()[0] == "a"


def test_mesh_ls_counts_every_member(home, monkeypatch, capsys):
    """``members`` holds the current ones; the count is the whole roster."""
    answer = {"meshes": [{
        "name": "m", "project": "default", "members": [{"handle": "a"}],
        "member_counts": {"all": 5}, "messages": 0,
    }]}
    client = _Client(answer)
    monkeypatch.setattr(
        cli_mesh.daemon_client, "connect_with_diagnosis", lambda *a, **k: (client, None)
    )
    from claude_launcher import cli

    assert cli.main(["mesh", "ls"]) == 0
    assert "5 member(s)" in capsys.readouterr().out
    # A daemon that predates the counts sent every member in ``members``.
    assert cli_mesh._member_total({"members": [1, 2]}) == 2


def test_mesh_subroles_reads_ended_members_too(home, monkeypatch, capsys):
    client = _cli(monkeypatch, ["mesh", "subroles", "m", "a"])
    assert client.paths == ["/api/mesh/m?state=all"]


def test_the_mcp_members_tool_passes_its_state(monkeypatch):
    client = _Client(ROSTER)
    monkeypatch.setattr(mesh_mcp, "_client", lambda: client)
    mesh_mcp.call_tool("members", {"mesh": "m"})
    mesh_mcp.call_tool("members", {"mesh": "m", "state": "all"})
    assert client.paths == ["/api/mesh/m", "/api/mesh/m?state=all"]
    tool = next(t for t in mesh_mcp.TOOLS if t["name"] == "members")
    assert "state" in tool["inputSchema"]["properties"]


def test_the_spec_import_sees_ended_members(monkeypatch):
    """A handle an archived member holds is taken: the import reads them."""
    client = _Client(ROSTER)
    backend = workspec_import.DaemonBackend.__new__(workspec_import.DaemonBackend)
    backend.client = client
    backend.get_mesh("m")
    assert client.paths == ["/api/mesh/m?state=all"]


def test_a_left_out_parent_folds_to_the_nearest_sent_ancestor(home, tmp_path):
    """lead -> mid -> kid with mid killed: the default roster leaves mid out,
    so kid's ``parent`` is lead (the nearest ancestor it sends), and cflow's
    responders walk kid -> lead instead of stopping at a handle that is not
    there. ``state=all`` keeps the real chain."""
    from claude_launcher.cflow import responders
    from claude_launcher.daemon.manager import SessionManager

    _register_py_harness()
    proj = tmp_path / "proj"
    proj.mkdir()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            for name, parent in (("lead", None), ("mid", "lead"), ("kid", "mid")):
                mgr.create(SessionDef(name=name, harness="py", cwd=str(proj), parent=parent))
                await mm.join("team", name, handle=name)
            mgr.kill("mid")
            await _wait_exited(mgr.get("mid"))

            async def get(path):
                resp = await client.get(path, headers=BEARER)
                assert resp.status == 200, await resp.text()
                return await resp.json()

            def parents(doc):
                return {m["handle"]: m["parent"] for m in doc["members"]}

            current = await get("/api/mesh/team")
            assert parents(current) == {"lead": None, "kid": "lead"}
            assert responders._pool_from(current, "kid").ancestors == ["lead"]

            every = await get("/api/mesh/team?state=all")
            assert parents(every) == {"lead": None, "mid": "lead", "kid": "mid"}
            assert responders._pool_from(every, "kid").ancestors == ["mid", "lead"]

            # Only the ended one asked for: nothing it sends is above it.
            killed = await get("/api/mesh/team?state=killed")
            assert parents(killed) == {"mid": None}

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())
