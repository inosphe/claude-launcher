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
            # The retired default board has neither a row nor a key.
            assert "default_board" not in doc
            assert beads_db.RETIRED_DEFAULT_BOARD not in rows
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
            assert "registered workspaces" in doc["error"]
            assert beads_db.RETIRED_DEFAULT_BOARD not in doc["error"]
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
#: The board list is drawn with one value fixed at startup:
#: ``app["beads_board_root"]``. Before claunch-6d3ih each route recomputed it
#: per request as ``repo_root(os.getcwd())``, and a ``None`` made the
#: ``claunch-default`` row vanish, which shut reset and Create. That board is
#: retired (claunch-58gv7): no row is drawn from the root any more, the old
#: pin is read without error and draws nothing, and the board outside every
#: repository is ``inbox``, which carries the init path instead.


RETIRED = beads_db.RETIRED_DEFAULT_BOARD


def _old_pin(db, serve=None):
    """The config an older build left: the retired pin and its serve entry."""
    def _mutate(doc):
        block = doc.setdefault(beads_db.SECTION, {})
        block.setdefault(beads_db.BOARDS_KEY, {})[RETIRED] = str(db)
        if serve:
            block.setdefault(beads_db.BD_SERVE_KEY, {})[RETIRED] = serve

    from claude_launcher import store
    store.update(_mutate)


def test_the_fallback_root_is_computed_once_at_startup_not_per_request(
    tmp_path, ws, repo, monkeypatch
):
    """(d) "computed **once**, at startup": what the app fixed is what
    :func:`board_root_default` answered then, and a later answer from the
    helper does not move it. The value no longer draws a row (the retired
    ``claunch-default`` was its only reader for rows, claunch-58gv7); it is
    still what the listing and the serve bootstrap are handed.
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
            monkeypatch.setattr(cli_beads, "repo_root", lambda cwd: later)
            resp = await beads_get(client, "/api/beads/settings")
            assert resp.status == 200
            assert app["beads_board_root"] == at_startup
        finally:
            await client.close()

    _run(run)


def test_building_the_app_pins_nothing(tmp_path, ws, repo):
    """The daemon used to pin ``claunch-default`` inside ``build_app`` on
    every start, to the first candidate root holding a database. A root that
    holds one now gets no pin and no row."""
    root = tmp_path / "daemon-repo"
    (root / ".beads").mkdir(parents=True)
    (root / ".beads" / "beads.db").write_bytes(b"")
    board = _board(FakeBr(), repo)

    async def run():
        client = await _serve(tmp_path, board, board_root=root)
        try:
            assert beads_db.configured(RETIRED) is None
            doc = await (await beads_get(client, "/api/beads/settings")).json()
            assert [r["board"] for r in doc["boards"]] == ["alpha"]
        finally:
            await client.close()

    _run(run)


@pytest.mark.parametrize("pin", ["workspace", "elsewhere"])
def test_an_old_pin_is_read_without_error_and_draws_no_row(
    tmp_path, ws, repo, pin
):
    """The transition state: this build reading the config an older one
    wrote, before (or without) the startup migration. Neither the settings
    nor the connection view errors, the retired name has no row, and its
    routes answer 404 -- the board does not exist, so there is nothing for
    reset or Create to act on."""
    target = (Path(ws.path) / ".beads" / "beads.db" if pin == "workspace"
              else tmp_path / "elsewhere" / ".beads" / "beads.db")
    _old_pin(target, "http://127.0.0.1:1")
    board = _board(FakeBr(), repo)

    async def run():
        client = await _serve(tmp_path, board, board_root=tmp_path)
        try:
            for route in ("/api/beads/settings", "/api/beads/connection"):
                resp = await beads_get(client, route)
                doc = await resp.json()
                assert resp.status == 200, (route, doc)
                if doc.get("computing"):
                    for _ in range(100):
                        await asyncio.sleep(0.05)
                        doc = await (await beads_get(client, route)).json()
                        if not doc.get("computing"):
                            break
                assert not doc.get("error"), (route, doc)
                names = [r["board"] for r in doc["boards"]]
                assert RETIRED not in names, (route, names)
            resp = await client.put(
                f"/api/beads/settings/{RETIRED}", json={"db": None},
                headers=BEARER)
            assert resp.status == 404, await resp.text()
            resp = await client.post(
                f"/api/beads/settings/{RETIRED}/init", headers=BEARER)
            assert resp.status == 404, await resp.text()
        finally:
            await client.close()

    _run(run)


def test_a_pinned_inbox_gets_a_row_and_init_makes_it(tmp_path, ws, repo):
    """The board outside every repository is ``inbox`` now: once pinned it is
    a row, and Create builds it at its own root under its own prefix -- the
    init path the retired default row used to carry."""
    br = FakeBr()
    board = _board(br, repo)
    root = beads_db.inbox_root()
    (root / ".beads").mkdir(parents=True)
    beads_db.set_db(beads_db.INBOX_BOARD, str(root / ".beads" / "beads.db"))

    async def run():
        client = await _serve(tmp_path, board, board_root=None)
        try:
            rows = {
                r["board"]: r
                for r in (await (
                    await beads_get(client, "/api/beads/settings")
                ).json())["boards"]
            }
            row = rows[beads_db.INBOX_BOARD]
            assert row["kind"] == "inbox"
            assert row["exists"] is False
            resp = await client.post(
                f"/api/beads/settings/{beads_db.INBOX_BOARD}/init",
                headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["board"]["exists"] is True
            assert [Path(i["cwd"]) for i in br.inits] == [root]
            assert [i["prefix"] for i in br.inits] == [
                beads_db.prefix_for(beads_db.INBOX_BOARD)]
        finally:
            await client.close()

    _run(run)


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


def test_the_inbox_board_cannot_be_declared_remote(tmp_path, ws, repo):
    """The gate is on the ROUTE, not the tab (claunch-jydvt ②).

    Measured before this guard, for the retired ``claunch-default``: the
    same PUT answered **200** and wrote ``beads.remote`` while the tab hid
    the input. ``inbox`` is local-only (claunch-k4trz item 4) and carries the
    refusal now (claunch-58gv7); curl, a script and this test all reach the
    route.

    Clearing it stays allowed: that is how a declaration stored by an older
    build is undone, and the second half measures it, so a guard that
    refused every ``remote`` write on this name would go red here.
    """
    board = _board(FakeBr(), repo)

    async def run():
        root = beads_db.inbox_root()
        (root / ".beads").mkdir(parents=True)
        beads_db.set_db(beads_db.INBOX_BOARD, str(root / ".beads" / "beads.db"))
        client = await _serve(tmp_path, board)
        try:
            default = beads_db.INBOX_BOARD
            resp = await client.put(
                f"/api/beads/settings/{default}",
                json={"remote": "wsl-host"}, headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 400, doc
            # The message says WHY, so the operator is not left guessing that
            # the tab's absence of an input meant something else.
            assert "local-only" in doc["error"], doc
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
    store.set_allow_boards("relay1", ["alpha"])
    store.set_allow_writes("relay1", ["alpha"])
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
            assert gates["relay1"]["allow_boards"] == ["alpha"]
            # The write column rides the SAME document (claunch-0rz8h): the
            # card draws both tick columns from this one answer, so a key
            # missing here would make every write box render unticked no
            # matter what the operator saved.
            assert gates["relay1"]["allow_writes"] == ["alpha"]
            assert gates["relay1"]["editable"] is True
        finally:
            await client.close()

    _run(run)


def test_check_connection_answers_the_hosts_rows(tmp_path, ws, repo, monkeypatch):
    """``/api/beads/connection/probe`` sends ``boards`` as the host's rows.

    The screen's ``beadsProbeLine`` looks a board up with ``r.board`` in
    ``boards``; a list of ready names made every board read "does not serve"
    even when the host served it (claunch-tbsay.1). The probe goes through
    the real ``MeshManager.probe_remote_boards``; only the link call is
    stubbed, with the shape ``peer_beads_probe`` sends.
    """
    board = _board(FakeBr(), repo)

    async def peer(self, machine, path, payload):
        assert (machine, path, payload) == ("wsl-host", "/peer/beads", {})
        return {"relay": "beads", "boards": [
            {"board": "alpha", "ready": True, "reason": ""},
            {"board": "beta", "ready": False, "reason": "not_ready",
             "detail": "bd serve did not answer"},
        ]}

    monkeypatch.setattr(MeshManager, "peer_http_json", peer)

    async def run():
        client = await _serve(tmp_path, board)
        try:
            resp = await client.post(
                "/api/beads/connection/probe",
                json={"machine": "wsl-host"}, headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["machine"] == "wsl-host"
            assert doc["reachable"] is True
            assert doc["boards"] == [
                {"board": "alpha", "ready": True, "reason": "", "detail": ""},
                {"board": "beta", "ready": False, "reason": "not_ready",
                 "detail": "bd serve did not answer"},
            ]
            assert "rows" not in doc
            # The setter's keys are unchanged.
            assert doc["served"] == ["alpha", "beta"]
            assert doc["serves"] == {"alpha": True, "beta": False}
        finally:
            await client.close()

    _run(run)


def test_check_connection_that_cannot_ask_answers_no_rows(tmp_path, ws, repo):
    """No link: ``reachable: False`` and ``boards`` is an empty row list."""
    board = _board(FakeBr(), repo)

    async def run():
        client = await _serve(tmp_path, board)
        try:
            resp = await client.post(
                "/api/beads/connection/probe",
                json={"machine": "wsl-host"}, headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["reachable"] is False
            assert doc["reason"] == "no_link"
            assert doc["boards"] == []
            assert "rows" not in doc
        finally:
            await client.close()

    _run(run)
