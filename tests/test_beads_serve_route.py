"""The Settings ▸ Beads ``bd serve`` toggle, over its route.

One route (:func:`claude_launcher.daemon.api.h_beads_serve_set`) and the
answer the card draws from. The three things worth pinning:

**A failed start is 200 with a reason.** An embedded Dolt board cannot be
served, and that is a fact about the board the operator has to read — the
refusal's own sentence names the change. Folding it into a 400 would hide it.

**The connection view ADDS keys under ``serve``.** ``addr``, ``addr_set``,
``token_set``, ``ready`` and ``default_addr`` were there before this route
and belong to the environment side of the card; the per-board list is
appended. Two cards read this one answer, so a key going missing is a blank
box on one of them — the existing keys are pinned here.

**Off drops the setting AND the record.** A URL pointing at a port nobody
listens on costs every later read a dial, so ``enabled: false`` is a process
stop plus a cleanup.

``bd`` never runs: the app's manager is replaced with one whose ``spawn`` and
``dial`` are fakes.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from claude_launcher import beads_db
from claude_launcher.daemon import api as api_mod
from claude_launcher.daemon import bd_serve
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

from test_beads_daemon import BEARER, FakeBr, _board, beads_get, repo  # noqa: F401


class FakeServe:
    def __init__(self, lines=(), exit_code=None, stderr=""):
        self.pid = 5555
        self.stdout = list(lines)
        self.stderr = stderr
        self._code = exit_code
        self.killed = False

    def poll(self):
        return self._code

    def kill(self):
        self.killed = True
        self._code = -9

    def wait(self, timeout=None):
        return self._code


def _manager(*, serve=None, dial=lambda _u: True):
    # `kill_group` is stubbed: the fake's pid would name a real process on the
    # machine running the tests.
    return bd_serve.ServeManager(
        spawn=lambda argv, cwd, env: serve, dial=dial, binary="bd",
        kill_group=lambda pgid: True)


async def _serve_app(tmp_path, board, manager):
    from aiohttp.test_utils import TestClient, TestServer

    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    mm = MeshManager(mgr, root=tmp_path / "mesh")
    app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm,
                    beads=board)
    app["bd_serve"] = manager
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


def _run(coro_factory):
    asyncio.run(coro_factory())


@pytest.fixture
def ws(tmp_path, monkeypatch):
    """One registered workspace whose board lives under it."""
    from claude_launcher import workspaces

    root = tmp_path / "trees" / "alpha"
    (root / ".beads").mkdir(parents=True)
    (root / ".beads" / "beads.db").write_text("", encoding="utf-8")
    row = workspaces.Workspace(name="alpha", path=str(root))
    monkeypatch.setattr(workspaces, "list_all", lambda doc=None: [row])
    monkeypatch.setattr(
        workspaces, "get",
        lambda name, doc=None: row if name == "alpha" else None)
    monkeypatch.setattr(workspaces, "owning", lambda path, doc=None: None)
    return row


def test_turning_a_board_on_starts_it_and_stores_the_setting(tmp_path, ws, repo):
    manager = _manager(
        serve=FakeServe(lines=["bd serve: listening on http://127.0.0.1:45199\n"]))
    board = _board(FakeBr(), repo)

    async def run():
        client = await _serve_app(tmp_path, board, manager)
        try:
            resp = await client.put(
                "/api/beads/serve/alpha", json={"enabled": True},
                headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["serve"]["state"] == "running", doc
            assert doc["serve"]["url"] == "http://127.0.0.1:45199"
            # The setting is what a later read (and the next boot) goes by.
            assert beads_db.bd_serve_url("alpha") == "http://127.0.0.1:45199"
        finally:
            await client.close()

    _run(run)


def test_a_refused_start_is_200_and_keeps_upstream_s_words(tmp_path, ws, repo):
    """An embedded Dolt board cannot be served — that sentence is the value."""
    manager = _manager(serve=FakeServe(
        lines=[], exit_code=1,
        stderr='Error: operation "serve" not supported by the embedded-dolt '
               'backend: bd serve requires a Dolt SQL server; this workspace '
               'uses embedded Dolt\n'))
    board = _board(FakeBr(), repo)

    async def run():
        client = await _serve_app(tmp_path, board, manager)
        try:
            resp = await client.put(
                "/api/beads/serve/alpha", json={"enabled": True},
                headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["serve"]["state"] == "failed"
            assert "embedded-dolt backend" in doc["serve"]["detail"]
            # Nothing was stored: a setting pointing nowhere costs every read
            # a dial.
            assert beads_db.bd_serve_url("alpha") is None
        finally:
            await client.close()

    _run(run)


def test_turning_a_board_off_stops_it_and_drops_the_setting(tmp_path, ws, repo):
    manager = _manager(
        serve=FakeServe(lines=["bd serve: listening on http://127.0.0.1:45199\n"]))
    board = _board(FakeBr(), repo)

    async def run():
        client = await _serve_app(tmp_path, board, manager)
        try:
            on = await client.put(
                "/api/beads/serve/alpha", json={"enabled": True},
                headers=BEARER)
            assert on.status == 200, await on.text()
            beads_db_after_on = beads_db.bd_serve_url("alpha")
            assert beads_db_after_on == "http://127.0.0.1:45199"

            off = await client.put(
                "/api/beads/serve/alpha", json={"enabled": False},
                headers=BEARER)
            doc = await off.json()
            assert off.status == 200, doc
            assert doc["serve"]["state"] == "stopped"
            assert beads_db.bd_serve_url("alpha") is None
        finally:
            await client.close()

    _run(run)


def test_a_malformed_body_is_400(tmp_path, ws, repo):
    manager = _manager()
    board = _board(FakeBr(), repo)

    async def run():
        client = await _serve_app(tmp_path, board, manager)
        try:
            resp = await client.put(
                "/api/beads/serve/alpha", json={"enabled": "yes"},
                headers=BEARER)
            assert resp.status == 400
        finally:
            await client.close()

    _run(run)


def test_an_unknown_board_is_404(tmp_path, ws, repo):
    manager = _manager()
    board = _board(FakeBr(), repo)

    async def run():
        client = await _serve_app(tmp_path, board, manager)
        try:
            resp = await client.put(
                "/api/beads/serve/nosuchboard", json={"enabled": True},
                headers=BEARER)
            assert resp.status == 404
        finally:
            await client.close()

    _run(run)


def test_the_connection_view_keeps_every_existing_serve_key(tmp_path, ws, repo):
    """``serve`` ADDS the per-board list; nothing it already carried moves.

    Two cards read this answer — the environment block and the per-board
    switches — so a key going missing paints an empty box on one of them.
    """
    manager = _manager()
    board = _board(FakeBr(), repo)

    async def run():
        client = await _serve_app(tmp_path, board, manager)
        try:
            resp = await beads_get(client, "/api/beads/connection")
            doc = await resp.json()
            assert resp.status == 200, doc
            serve = doc["serve"]
            for key in ("addr", "addr_set", "token_set", "ready",
                        "default_addr"):
                assert key in serve, f"{key} disappeared from serve"
            # The token's VALUE is still never echoed.
            assert "token" not in serve
            # The addition: one row per board, `stopped` until asked.
            boards = {r["board"]: r for r in serve["boards"]}
            assert boards["alpha"]["state"] == "stopped"
            assert "boards" in doc          # the board rows themselves
        finally:
            await client.close()

    _run(run)


def test_an_addr_given_by_the_operator_is_stored_and_dialled(tmp_path, ws, repo):
    """D3's path: the operator runs the serve; the address is theirs to give."""
    manager = _manager(dial=lambda url: url == "http://127.0.0.1:45200")
    board = _board(FakeBr(), repo)

    async def run():
        client = await _serve_app(tmp_path, board, manager)
        try:
            ok = await client.put(
                "/api/beads/serve/alpha",
                json={"addr": "http://127.0.0.1:45200"}, headers=BEARER)
            doc = await ok.json()
            assert ok.status == 200, doc
            assert doc["serve"]["state"] == "running"
            assert beads_db.bd_serve_url("alpha") == "http://127.0.0.1:45200"

            bad = await client.put(
                "/api/beads/serve/alpha",
                json={"addr": "http://127.0.0.1:45999"}, headers=BEARER)
            assert bad.status == 400
        finally:
            await client.close()

    _run(run)


def test_restarting_a_board_restarts_only_that_board(tmp_path, ws, repo):
    """One board's serve comes back; the daemon and other boards do not move.

    The button's whole reason is that the only other recovery was
    ``claunch daemon restart``, which stops every session on the machine.
    This asserts the route touches one board and answers its new state.
    """
    serve = FakeServe(lines=["bd serve: listening on http://127.0.0.1:45310\n"])
    spawned = []

    manager = bd_serve.ServeManager(
        spawn=lambda argv, cwd, env: (spawned.append(argv), serve)[1],
        dial=lambda _u: True, binary="bd", kill_group=lambda pgid: True)

    async def run():
        client = await _serve_app(tmp_path, _board(FakeBr(), repo), manager)
        try:
            resp = await client.post(
                "/api/beads/serve/alpha/restart", headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["board"] == "alpha"
            assert doc["serve"]["state"] == "running", doc
            # A restart SPAWNS: it is not a no-op on a stopped board.
            assert len(spawned) == 1, spawned
            # And the new address is what the setting names, because the old
            # one is a dead ephemeral port.
            assert beads_db.bd_serve_url("alpha") == "http://127.0.0.1:45310"
        finally:
            await client.close()

    _run(run)


def test_restarting_an_unknown_board_is_404(tmp_path, ws, repo):
    manager = _manager()

    async def run():
        client = await _serve_app(tmp_path, _board(FakeBr(), repo), manager)
        try:
            resp = await client.post(
                "/api/beads/serve/nosuchboard/restart", headers=BEARER)
            assert resp.status == 404
        finally:
            await client.close()

    _run(run)


def test_an_operator_stop_keeps_a_board_from_restarting_on_a_read(
        tmp_path, ws, repo):
    """``enabled: false`` marks the board off; a later read does not wake it."""
    serve = FakeServe(lines=["bd serve: listening on http://127.0.0.1:45199\n"])
    spawned = []

    manager = bd_serve.ServeManager(
        spawn=lambda argv, cwd, env: (spawned.append(argv), serve)[1],
        dial=lambda _u: True, binary="bd", kill_group=lambda pgid: True,
        identity=lambda record, beads_dir: "")
    ref = beads_db.BoardRef(
        name="alpha", db=str(Path(ws.path) / ".beads" / "beads.db"),
        root=ws.path)

    async def run():
        client = await _serve_app(tmp_path, _board(FakeBr(), repo), manager)
        try:
            on = await client.put(
                "/api/beads/serve/alpha", json={"enabled": True},
                headers=BEARER)
            assert on.status == 200, await on.text()
            off = await client.put(
                "/api/beads/serve/alpha", json={"enabled": False},
                headers=BEARER)
            assert off.status == 200, await off.text()
            assert beads_db.bd_serve_url("alpha") is None
            state = manager.ensure("alpha", ref)
            assert state.state == "stopped", state
            assert "operator" in state.detail, state.detail
            assert len(spawned) == 1
        finally:
            await client.close()

    _run(run)


def test_clearing_an_external_address_keeps_the_board_stopped(
        tmp_path, ws, repo):
    spawned = []
    manager = bd_serve.ServeManager(
        spawn=lambda argv, cwd, env: (spawned.append(argv), FakeServe())[1],
        dial=lambda url: url == "http://127.0.0.1:45200",
        binary="bd", kill_group=lambda pgid: True,
        identity=lambda record, beads_dir: "")
    ref = beads_db.BoardRef(
        name="alpha", db=str(Path(ws.path) / ".beads" / "beads.db"),
        root=ws.path)

    async def run():
        client = await _serve_app(tmp_path, _board(FakeBr(), repo), manager)
        try:
            given = await client.put(
                "/api/beads/serve/alpha",
                json={"addr": "http://127.0.0.1:45200"}, headers=BEARER)
            assert given.status == 200, await given.text()
            cleared = await client.put(
                "/api/beads/serve/alpha", json={"addr": None}, headers=BEARER)
            assert cleared.status == 200, await cleared.text()
            assert beads_db.bd_serve_url("alpha") is None
            state = manager.ensure("alpha", ref)
            assert state.state == "stopped", state
            assert "operator" in state.detail, state.detail
            assert spawned == []
        finally:
            await client.close()

    _run(run)


def test_a_board_that_cannot_serve_reports_failed_with_its_own_words(tmp_path, ws, repo):
    """A restart that fails is 200 with upstream's sentence, like a start."""
    serve = FakeServe(
        lines=[], exit_code=1,
        stderr='Error: operation "serve" not supported by the embedded-dolt '
               'backend\n')

    async def run():
        client = await _serve_app(tmp_path, _board(FakeBr(), repo), _manager(serve=serve))
        try:
            resp = await client.post(
                "/api/beads/serve/alpha/restart", headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["serve"]["state"] == "failed"
            assert "embedded-dolt backend" in doc["serve"]["detail"]
        finally:
            await client.close()

    _run(run)
