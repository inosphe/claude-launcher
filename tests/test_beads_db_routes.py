"""The Settings page's Beads boards card, over its routes.

Which database a board reads is the one decision this card makes, and it is
made in three calls: read the boards, point one at a ``.db`` file, drop the
override again. A fourth creates the database now instead of on first use.
These tests pin what each answers and what each refuses — the refusals are
the point of the card, because a path that is almost right (a directory, a
relative path, another suffix) produces an empty board rather than an error
if it is stored.

``br`` never runs: the board is :class:`tests.test_beads_daemon.FakeBr`.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from claude_launcher import beads_db, cli_beads, workspaces
from claude_launcher.daemon import api as api_mod
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

from test_beads_daemon import BEARER, FakeBr, _board, beads_get, repo  # noqa: F401


@pytest.fixture
def ws(tmp_path, monkeypatch):
    """One registered workspace, and nothing else on this machine."""
    root = tmp_path / "trees" / "alpha"
    root.mkdir(parents=True)
    row = workspaces.Workspace(name="alpha", path=str(root))
    monkeypatch.setattr(workspaces, "list_all", lambda doc=None: [row])
    monkeypatch.setattr(workspaces, "get", lambda name, doc=None: row if name == "alpha" else None)
    monkeypatch.setattr(workspaces, "owning", lambda path, doc=None: None)
    return row


async def _serve(tmp_path, board, board_root="unset"):
    from aiohttp.test_utils import TestClient, TestServer

    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    mm = MeshManager(mgr, root=tmp_path / "mesh")
    extra = {} if board_root == "unset" else {"beads_board_root": board_root}
    app = build_app(
        mgr, "sekrit", started_at=time.monotonic(), mesh=mm, beads=board, **extra
    )
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


def _run(coro_factory):
    asyncio.run(coro_factory())


# --------------------------------------------------------------------------- #
# reading
# --------------------------------------------------------------------------- #
def test_every_workspace_is_a_board_the_card_can_point(tmp_path, ws, repo):
    board = _board(FakeBr(), repo)

    async def run():
        client = await _serve(tmp_path, board)
        try:
            resp = await beads_get(client, "/api/beads/settings")
            doc = await resp.json()
            assert resp.status == 200, doc
            rows = {r["board"]: r for r in doc["boards"]}
            assert "alpha" in rows
            assert doc["default_board"] == beads_db.DEFAULT_BOARD
            alpha = rows["alpha"]
            assert Path(alpha["db"]) == Path(ws.path) / ".beads" / "beads.db"
            assert alpha["configured"] is False
            # The card offers "reset" without recomputing the rule itself.
            assert Path(alpha["default_db"]) == Path(alpha["db"])
            # Nothing has been created, and the row says so rather than
            # reporting zero issues on a board that does not exist.
            assert alpha["exists"] is False
            assert alpha["issues"] is None
        finally:
            await client.close()

    _run(run)


def test_a_database_that_is_there_is_counted(tmp_path, ws, repo, monkeypatch):
    """A board about to be repointed can be seen to have work on it first.

    The count is bd's (``count --json``: closed issues in, deleted ones out —
    claunch-z0lu6 changed this from ``list --all --limit 1``, whose ``--json``
    is an ARRAY and carries no total at all), for the database the row names
    -- and the file is never opened by the daemon itself: br 0.7's engine
    quarantines the WAL index a SQLite reader touched, leaving a
    ``.br-wal-index-*/`` directory per read."""
    import sqlite3

    connect = sqlite3.connect

    def refuse(database, *args, **kwargs):
        # The daemon's own state database is SQLite too; only the board's is off limits.
        if Path(str(database)).name == "beads.db":
            raise AssertionError("the daemon opened a board database directly")
        return connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", refuse)
    db_path = Path(ws.path) / ".beads" / "beads.db"
    db_path.parent.mkdir(parents=True)
    db_path.write_bytes(b"")
    br = FakeBr()
    br.add(id="a")
    br.add(id="b", status="closed")
    board = _board(br, repo)

    async def run():
        client = await _serve(tmp_path, board)
        try:
            resp = await beads_get(client, "/api/beads/settings")
            rows = {r["board"]: r for r in (await resp.json())["boards"]}
            assert rows["alpha"]["exists"] is True
            assert rows["alpha"]["issues"] == 2
            dbs = {Path(c[c.index("--db") + 1]) for c in br.calls if "count" in c}
            assert db_path in dbs
        finally:
            await client.close()

    _run(run)


# --------------------------------------------------------------------------- #
# writing
# --------------------------------------------------------------------------- #
def test_a_board_can_be_pointed_at_another_db_file(tmp_path, ws, repo):
    board = _board(FakeBr(), repo)
    elsewhere = tmp_path / "boards"
    elsewhere.mkdir()
    target = elsewhere / "alpha.db"

    async def run():
        client = await _serve(tmp_path, board)
        try:
            resp = await client.put(
                "/api/beads/settings/alpha",
                json={"db": str(target)}, headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 200, doc
            assert Path(doc["board"]["db"]) == target
            assert doc["board"]["configured"] is True
            # And it is what the next read reports, not just this answer.
            again = await (await beads_get(client, "/api/beads/settings")).json()
            rows = {r["board"]: r for r in again["boards"]}
            assert Path(rows["alpha"]["db"]) == target
        finally:
            await client.close()

    _run(run)


def test_clearing_puts_the_board_back_on_its_default(tmp_path, ws, repo):
    board = _board(FakeBr(), repo)
    beads_db.set_db("alpha", str(tmp_path / "x.db"))

    async def run():
        client = await _serve(tmp_path, board)
        try:
            resp = await client.put(
                "/api/beads/settings/alpha", json={"db": None}, headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["board"]["configured"] is False
            assert Path(doc["board"]["db"]) == Path(ws.path) / ".beads" / "beads.db"
        finally:
            await client.close()

    _run(run)


@pytest.mark.parametrize(
    "bad, says",
    [
        ("boards/alpha.db", "absolute"),
        ("relative.db", "absolute"),
    ],
)
def test_a_path_that_is_not_an_absolute_db_file_is_refused(tmp_path, ws, repo, bad, says):
    board = _board(FakeBr(), repo)

    async def run():
        client = await _serve(tmp_path, board)
        try:
            resp = await client.put(
                "/api/beads/settings/alpha", json={"db": bad}, headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 400, doc
            assert says in doc["error"]
            # And nothing was stored: a refused write leaves the board where
            # it was rather than half-applying.
            assert beads_db.configured("alpha") is None
        finally:
            await client.close()

    _run(run)


def test_a_directory_named_db_is_refused(tmp_path, ws, repo):
    board = _board(FakeBr(), repo)
    looks = tmp_path / "looks.db"
    looks.mkdir()

    async def run():
        client = await _serve(tmp_path, board)
        try:
            resp = await client.put(
                "/api/beads/settings/alpha", json={"db": str(looks)}, headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 400, doc
            assert "is a directory" in doc["error"]
        finally:
            await client.close()

    _run(run)


def test_a_board_nobody_registered_is_a_404(tmp_path, ws, repo):
    board = _board(FakeBr(), repo)

    async def run():
        client = await _serve(tmp_path, board)
        try:
            resp = await client.put(
                "/api/beads/settings/ghost",
                json={"db": str(tmp_path / "g.db")}, headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 404, doc
            assert beads_db.DEFAULT_BOARD in doc["error"]
        finally:
            await client.close()

    _run(run)


# --------------------------------------------------------------------------- #
# creating the database now
# --------------------------------------------------------------------------- #
def test_create_runs_init_under_the_boards_own_name(tmp_path, ws, repo):
    br = FakeBr()
    board = _board(br, repo)

    async def run():
        client = await _serve(tmp_path, board)
        try:
            resp = await client.post("/api/beads/settings/alpha/init", headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["created"] is True
            assert [i["prefix"] for i in br.inits] == ["alpha"]
            # ``bd init --db <path>`` writes Dolt's ``embeddeddolt`` DIRECTORY
            # beside the path it is given, so it is run in the board's own
            # root and the board appears at its own path with no move
            # (claunch-06xx6). br's ``.beads/beads.db`` under the cwd is the
            # old layout and would be measuring the old binary.
            assert Path(br.inits[0]["cwd"]) == Path(ws.path)
            assert (Path(br.inits[0]["made"])
                    == Path(ws.path) / ".beads" / "embeddeddolt")
            # The row that comes back says the board is there now, set up
            # with what bd needs beside it.
            assert doc["board"]["exists"] is True
            assert doc["policy"] is True and doc["gitignore"] is True
            assert doc["board"]["setup"]["complete"] is True
            beads = Path(ws.path) / ".beads"
            assert cli_beads.policy_state(beads) == cli_beads.POLICY_DECLARED
            assert cli_beads.gitignore_complete(beads)
        finally:
            await client.close()

    _run(run)


def test_setting_up_a_board_that_exists_finishes_it_and_leaves_the_database(
    tmp_path, ws, repo
):
    """A board made before br 0.7 has a database and neither the policy nor
    the .gitignore lines. The daemon declares the policy on its first br call
    to the board -- here the card's own issue count -- so what the row still
    lacks is the .gitignore, a tracked file changed only when asked. The
    button adds it and never runs br init (the database is not reset), and a
    second press changes nothing."""
    br = FakeBr()
    board = _board(br, repo)
    db_path = Path(ws.path) / ".beads" / "beads.db"
    db_path.parent.mkdir(parents=True)
    db_path.write_bytes(b"mine")

    async def run():
        client = await _serve(tmp_path, board)
        try:
            resp = await beads_get(client, "/api/beads/settings")
            rows = {r["board"]: r for r in (await resp.json())["boards"]}
            assert rows["alpha"]["setup"] == {
                "database": True, "policy": cli_beads.POLICY_DECLARED,
                "gitignore": False, "complete": False,
            }
            resp = await client.post("/api/beads/settings/alpha/init", headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["created"] is False
            assert doc["policy"] is False and doc["gitignore"] is True
            assert doc["board"]["setup"]["complete"] is True
            assert br.inits == []
            assert db_path.read_bytes() == b"mine"
            resp = await client.post("/api/beads/settings/alpha/init", headers=BEARER)
            doc = await resp.json()
            assert (doc["created"], doc["policy"], doc["gitignore"]) == (False, False, False)
        finally:
            await client.close()

    _run(run)


def test_a_relocated_board_is_created_at_the_path_it_is_set_to(tmp_path, ws, repo):
    """A board set to another path is created THERE.

    ``bd init`` honours ``--db`` and writes Dolt's ``embeddeddolt`` beside the
    path it was handed (measured, claunch-06xx6), so a board pointed at
    ``<elsewhere>/alpha.db`` appears at ``<elsewhere>/embeddeddolt`` with no
    staging directory and no post-init move. What this replaces -- a board
    built where ``br`` would accept it and then renamed onto its path -- was
    the old binary's workaround.
    """
    br = FakeBr()
    board = _board(br, repo)
    elsewhere = tmp_path / "boards"
    elsewhere.mkdir()
    target = elsewhere / "alpha.db"
    beads_db.set_db("alpha", str(target))

    async def run():
        client = await _serve(tmp_path, board)
        try:
            resp = await client.post("/api/beads/settings/alpha/init", headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["created"] is True
            # The board was created where it is set to, and it is THERE --
            # reading only ``beads.db`` would call a Dolt board absent.
            assert Path(br.inits[0]["cwd"]) == elsewhere
            assert Path(br.inits[0]["made"]) == elsewhere / "embeddeddolt"
            assert Path(br.inits[0]["made"]).is_dir()
            assert doc["board"]["exists"] is True
        finally:
            await client.close()

    _run(run)


# --------------------------------------------------------------------------- #
# where the board list's fallback root comes from (claunch-6d3ih)
# --------------------------------------------------------------------------- #
#: The three routes below all draw the board list from one value fixed at
#: startup: ``app["beads_board_root"]``. Before claunch-6d3ih each of them
#: recomputed it per request as ``repo_root(os.getcwd())``, and when that
#: answer was ``None`` the ``claunch-default`` row vanished from the list --
#: so ``reset`` answered ``{"board": None}`` (a 200 with no board in it) and
#: ``init`` answered 404, and the only path that brings the default board
#: back after a reset was shut. These tests pin the two meanings of ``None``
#: apart: no root at all (outside a repository -- the row is absent by
#: design) versus a root whose database does not exist yet (the row must be
#: there, with ``exists: False``, so Create can make the file).


def _unpinned():
    """The state after the Settings card's "reset" on the default board.

    Called *after* the app is built, not before: :func:`build_app` pins
    ``claunch-default`` at startup (:func:`beads_db.ensure_default`), so a
    clear that ran first would be undone by the boot this test is supposed
    to exercise.
    """
    beads_db.clear_db(beads_db.DEFAULT_BOARD)


def test_the_fallback_root_is_computed_once_at_startup_not_per_request(
    tmp_path, ws, repo, monkeypatch
):
    """(d) The other half of the title: "computed **once**, at startup".

    The three tests below all inject a root, so on their own they would stay
    green if ``build_app`` stopped computing one at all -- measured: with the
    default forced to ``None`` all fourteen tests passed. This one builds the
    app the way the daemon does (no root given) and holds it to the claim in
    two steps:

    1. what the app fixed is what :func:`board_root_default` answers;
    2. a request still sees that value after the function it used to call
       would answer something else.
    """
    board = _board(FakeBr(), repo)
    at_startup = tmp_path / "at-startup"
    later = tmp_path / "later"
    for d in (at_startup, later):
        d.mkdir()

    monkeypatch.setattr(cli_beads, "repo_root", lambda cwd: at_startup)

    async def run():
        client = await _serve(tmp_path, board)  # no board_root: the daemon's path
        try:
            app = client.server.app
            assert app["beads_board_root"] == api_mod.board_root_default()
            assert app["beads_board_root"] == at_startup

            _unpinned()
            # After startup the helper would answer a different root. A route
            # that asked it again would draw the row from `later`.
            monkeypatch.setattr(cli_beads, "repo_root", lambda cwd: later)
            rows = {
                r["board"]: r
                for r in (await (
                    await beads_get(client, "/api/beads/settings")
                ).json())["boards"]
            }
            assert Path(rows[beads_db.DEFAULT_BOARD]["db"]) == (
                at_startup / ".beads" / "beads.db"
            )
        finally:
            await client.close()

    _run(run)


def test_reset_then_set_and_init_work_while_the_default_board_is_unpinned(
    tmp_path, ws, repo
):
    """(a) Unpinned, and the fixed root names somewhere boardless.

    The answer is judged on the `board` field of the two writes, not on
    whether a row happens to be in the list: the defect this guards against
    was exactly a 200 carrying ``{"board": None}``, so a test that only
    counted rows would pass while the route's answer was still empty.
    """
    board = _board(FakeBr(), repo)
    # A directory that is not a repository and holds no board: the row is
    # drawn from the root alone, and drawn all the same.
    bare = tmp_path / "bare"
    bare.mkdir()

    async def run():
        client = await _serve(tmp_path, board, board_root=bare)
        try:
            _unpinned()
            rows = {
                r["board"]: r
                for r in (await (
                    await beads_get(client, "/api/beads/settings")
                ).json())["boards"]
            }
            assert beads_db.DEFAULT_BOARD in rows
            assert rows[beads_db.DEFAULT_BOARD]["exists"] is False

            # reset
            resp = await client.put(
                f"/api/beads/settings/{beads_db.DEFAULT_BOARD}",
                json={"db": None}, headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["board"] is not None, doc
            assert doc["board"]["board"] == beads_db.DEFAULT_BOARD
            assert Path(doc["board"]["db"]) == (
                bare / ".beads" / "beads.db"
            )

            # Create
            resp = await client.post(
                f"/api/beads/settings/{beads_db.DEFAULT_BOARD}/init",
                headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["board"] is not None, doc
            assert doc["board"]["exists"] is True
            # The board is a Dolt DIRECTORY beside the db path, not a file at
            # it (measured, claunch-06xx6) -- ``is_file()`` on ``beads.db``
            # would read a created bd board as absent.
            assert (bare / ".beads" / "embeddeddolt").is_dir()
        finally:
            await client.close()

    _run(run)


def test_an_unpinned_default_board_is_absent_outside_any_repository(
    tmp_path, ws, repo
):
    """(b) Unpinned and no root at all -- the row is absent **by design**.

    ``repo_root`` answers ``None`` for a directory no git repository and no
    registered workspace claims, and ``default_ref`` then draws no row:
    there is nowhere for that board to be, so reset and Create have nothing
    to act on. Both answering 404 is the correct behaviour here, and it is
    what tells this case apart from (a) -- if the two were collapsed, a fix
    for (a) would silently invent a board location.
    """
    board = _board(FakeBr(), repo)

    async def run():
        client = await _serve(tmp_path, board, board_root=None)
        try:
            _unpinned()
            rows = {
                r["board"]: r
                for r in (await (
                    await beads_get(client, "/api/beads/settings")
                ).json())["boards"]
            }
            assert beads_db.DEFAULT_BOARD not in rows
            # The registered workspace is still listed -- it does not depend
            # on the fallback root at all.
            assert "alpha" in rows

            resp = await client.put(
                f"/api/beads/settings/{beads_db.DEFAULT_BOARD}",
                json={"db": None}, headers=BEARER,
            )
            assert resp.status == 404, await resp.text()

            resp = await client.post(
                f"/api/beads/settings/{beads_db.DEFAULT_BOARD}/init",
                headers=BEARER,
            )
            assert resp.status == 404, await resp.text()
        finally:
            await client.close()

    _run(run)


def test_a_root_with_no_database_yet_gets_a_row_and_init_makes_the_file(
    tmp_path, ws, repo
):
    """(c) The root exists as a directory; its board does not exist yet.

    "Nowhere to put it" and "not there yet" are different answers, and this
    is the second: the row must be drawn with ``exists: False`` so the card
    can offer Create, and Create must make the database at that root.
    ``pick_default_root`` deliberately says ``None`` for the same directory
    -- pinning requires a database that already holds issues -- so this test
    is also the place the two rules are seen not to have been merged.
    """
    br = FakeBr()
    board = _board(br, repo)
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    # The pin rule, on the same directory, says no. Unchanged by 6d3ih.
    assert beads_db.pick_default_root([fresh]) is None

    async def run():
        client = await _serve(tmp_path, board, board_root=fresh)
        try:
            _unpinned()
            rows = {
                r["board"]: r
                for r in (await (
                    await beads_get(client, "/api/beads/settings")
                ).json())["boards"]
            }
            row = rows[beads_db.DEFAULT_BOARD]
            assert row["exists"] is False
            assert Path(row["db"]) == fresh / ".beads" / "beads.db"

            resp = await client.post(
                f"/api/beads/settings/{beads_db.DEFAULT_BOARD}/init",
                headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["board"]["exists"] is True
            # br ran in the root the row named, so nothing had to be moved.
            assert [Path(i["cwd"]) for i in br.inits] == [fresh]
            assert [i["prefix"] for i in br.inits] == [
                beads_db.prefix_for(beads_db.DEFAULT_BOARD)
            ]
            # bd writes its Dolt directory beside the db path, so the board is
            # there as a DIRECTORY. ``beads.db`` is br's layout and
            # ``is_file()`` on it would call a created board absent.
            assert (fresh / ".beads" / "embeddeddolt").is_dir()
        finally:
            await client.close()

    _run(run)


# --------------------------------------------------------------------------- #
# the remote declaration and the one read model (claunch-6hhbz.2)
# --------------------------------------------------------------------------- #
def test_declaring_a_host_the_daemon_cannot_ask_still_stores(tmp_path, ws, repo):
    """``reachable: False`` → store, and say it is not confirmed.

    A host that is down for a minute must not make the setting unwritable;
    the row's chip is what reports it until the host answers. The daemon has
    no transport here, so the probe answers ``no_link``.
    """
    board = _board(FakeBr(), repo)

    async def run():
        client = await _serve(tmp_path, board)
        try:
            resp = await client.put(
                "/api/beads/settings/alpha",
                json={"remote": "wsl-host"}, headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 200, doc
            assert beads_db.remote_host("alpha") == "wsl-host"
            assert doc["board"]["transport"] == "remote"
            assert doc["board"]["host"] == "wsl-host"
            # Not confirmed: the host could not be asked.
            assert doc["remote_verified"] is False
        finally:
            await client.close()

    _run(run)


def test_declaring_a_host_that_answers_and_lacks_the_board_refuses(tmp_path, ws, repo):
    """``reachable: True`` and the host does not serve it → 400, nothing stored.

    This is the case the three-state contract exists for: stored, the setting
    would look right and refuse every call forever. The refusal names what
    the host DOES serve, so the typo is visible.
    """
    board = _board(FakeBr(), repo)

    async def run():
        client = await _serve(tmp_path, board)
        original = api_mod._beads_probe_machine

        async def probe(request, machine):
            return {"reachable": True, "reason": "", "boards": ["other"],
                    "served": ["other"], "serves": {"other": True}, "detail": ""}

        api_mod._beads_probe_machine = probe
        try:
            resp = await client.put(
                "/api/beads/settings/alpha",
                json={"remote": "wsl-host"}, headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 400, doc
            assert "other" in doc["error"]
            assert beads_db.remote_host("alpha") is None
        finally:
            api_mod._beads_probe_machine = original
            await client.close()

    _run(run)


def test_a_board_that_is_not_ready_on_the_host_is_still_declarable(tmp_path, ws, repo):
    """``served`` decides, not ``boards``.

    A board the host has a route for but cannot answer for right now is a
    bd outage, not a wrong name. Refusing on readiness would read the outage
    as a typo.
    """
    board = _board(FakeBr(), repo)

    async def run():
        client = await _serve(tmp_path, board)
        original = api_mod._beads_probe_machine

        async def probe(request, machine):
            return {"reachable": True, "reason": "", "boards": [],
                    "served": ["alpha"], "serves": {"alpha": False}, "detail": ""}

        api_mod._beads_probe_machine = probe
        try:
            resp = await client.put(
                "/api/beads/settings/alpha",
                json={"remote": "wsl-host"}, headers=BEARER,
            )
            assert resp.status == 200, await resp.json()
            assert beads_db.remote_host("alpha") == "wsl-host"
        finally:
            api_mod._beads_probe_machine = original
            await client.close()

    _run(run)


def test_clearing_the_host_makes_the_board_local_again(tmp_path, ws, repo):
    board = _board(FakeBr(), repo)
    beads_db.set_remote("alpha", "wsl-host")

    async def run():
        client = await _serve(tmp_path, board)
        try:
            resp = await client.put(
                "/api/beads/settings/alpha", json={"remote": None},
                headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 200, doc
            assert beads_db.remote_host("alpha") is None
            assert doc["board"]["transport"] == "local"
        finally:
            await client.close()

    _run(run)


def test_the_default_board_cannot_be_declared_remote(tmp_path, ws, repo):
    """The gate is on the ROUTE, not the tab's hidden input (claunch-jydvt ②).

    Measured before this guard, with this fixture: the same PUT answered
    **200** and wrote ``beads.remote``. The tab hides the input for the
    default row (``app.js``'s ``b.kind !== "default"``), and a hidden input
    is not a contract — curl, a script and this test all reach the route.

    Clearing it stays allowed: that is how a declaration stored by an older
    build is undone, and the second half measures it, so a guard that
    refused every ``remote`` write on this name would go red here.
    """
    board = _board(FakeBr(), repo)

    async def run():
        client = await _serve(tmp_path, board)
        try:
            default = beads_db.DEFAULT_BOARD
            resp = await client.put(
                f"/api/beads/settings/{default}",
                json={"remote": "wsl-host"}, headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 400, doc
            # The message says WHY, so the operator is not left guessing that
            # the tab's absence of an input meant something else.
            assert "workspace" in doc["error"], doc
            assert beads_db.remote_host(default) is None
            assert beads_db.all_remote() == {}

            # A declaration that already exists (written by an older build)
            # can still be cleared through the same route.
            beads_db.set_remote(default, "wsl-host")
            cleared = await client.put(
                f"/api/beads/settings/{default}",
                json={"remote": None}, headers=BEARER,
            )
            assert cleared.status == 200, await cleared.text()
            assert beads_db.remote_host(default) is None
        finally:
            await client.close()

    _run(run)


def test_a_workspace_board_is_still_declarable_remote(tmp_path, ws, repo):
    """The control: the guard is about the NAME, not about ``remote`` writes.

    Without this, a guard that refused every declaration would pass the test
    above while breaking the feature the whole tab exists for.
    """
    board = _board(FakeBr(), repo)

    async def run():
        client = await _serve(tmp_path, board)
        try:
            resp = await client.put(
                "/api/beads/settings/alpha",
                json={"remote": "wsl-host"}, headers=BEARER,
            )
            assert resp.status == 200, await resp.text()
            assert beads_db.remote_host("alpha") == "wsl-host"
        finally:
            await client.close()

    _run(run)


def test_the_connection_view_joins_boards_serve_and_gates(tmp_path, ws, repo):
    """One answer for the tab: every board's transport, bd serve, and gates.

    The tab must not have to join /api/beads/settings with /api/relays — a
    join in the view is how two screens come to disagree. ``relays`` carries
    the gates, and a board with a host appears even when it has no local
    override.
    """
    from claude_launcher import store

    board = _board(FakeBr(), repo)
    store.add_relay("relay1", url="wss://relay.example/", name="host")
    store.set_allow_boards("relay1", [beads_db.DEFAULT_BOARD])
    store.set_allow_writes("relay1", [beads_db.DEFAULT_BOARD])
    beads_db.set_remote("stray", "wsl-host")

    async def run():
        client = await _serve(tmp_path, board)
        try:
            resp = await beads_get(client, "/api/beads/connection")
            doc = await resp.json()
            assert resp.status == 200, doc
            rows = {r["board"]: r for r in doc["boards"]}
            # A remote board nobody registered locally is still a row.
            assert rows["stray"]["transport"] == "remote"
            assert rows["stray"]["host"] == "wsl-host"
            # The registered workspace is local.
            assert rows["alpha"]["transport"] == "local"
            # bd serve is reported, and the token's VALUE never is.
            assert "addr" in doc["serve"]
            assert "token" not in doc["serve"]
            # The gates ride along: one row per configured relay.
            gates = {r["id"]: r for r in doc["relays"]}
            assert gates["relay1"]["allow_boards"] == [beads_db.DEFAULT_BOARD]
            # The write column rides the SAME document (claunch-0rz8h): the
            # card draws both tick columns from this one answer, so a key
            # missing here would make every write box render unticked no
            # matter what the operator saved.
            assert gates["relay1"]["allow_writes"] == [beads_db.DEFAULT_BOARD]
            assert gates["relay1"]["editable"] is True
        finally:
            await client.close()

    _run(run)
