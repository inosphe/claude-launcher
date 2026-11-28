"""The Settings ▸ Beads read models answer from a cache (claunch-z0lu6).

Both routes used to build their whole document inside the request: the board
listing, then one ``bd`` round trip per board. Measured on the live daemon
with five boards, ``/api/beads/connection`` took **20.9 s** and **10.8 s**,
and the dashboard's 30 s limit turned the tab into ``AbortError``;
``/api/beads/settings`` took 9.9 s.

What is pinned here, each because getting it wrong is a different failure:

**The request does not wait for the computation.** A slow listing is injected
through ``beads_db.listing`` and the response must still come back at once —
this is the property the issue exists for, and it is measured as time.

**One computation, however many callers.** N concurrent requests leave the
counter at one. Without this, a tab that polls would fork ``bd`` per board per
poll per tab, which is a worse load than the one that caused the timeout.

**A write is not drawn back as the old value.** After a path write the next
answer says ``computing`` and carries no stale rows; the one after that has
the new value. A cache with no invalidation passes every other test here.

**The first answer after a start is honest.** No rows, ``computing: true``,
empty ``computed_at`` — the screen draws "calculating" and asks again, which
is what the JS harness measures.

``bd`` never runs: the app's board is the suite's ``FakeBr``.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from claude_launcher import beads_db, workspaces
from claude_launcher.daemon import beads as beads_mod
from claude_launcher.daemon import beads_views
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

from test_beads_daemon import BEARER, FakeBr, _board, beads_get, repo  # noqa: F401


@pytest.fixture
def ws(tmp_path, monkeypatch):
    root = tmp_path / "trees" / "alpha"
    root.mkdir(parents=True)
    row = workspaces.Workspace(name="alpha", path=str(root))
    monkeypatch.setattr(workspaces, "list_all", lambda doc=None: [row])
    monkeypatch.setattr(workspaces, "get",
                        lambda name, doc=None: row if name == "alpha" else None)
    monkeypatch.setattr(workspaces, "owning", lambda path, doc=None: None)
    return row


def _serve(tmp_path, board):
    from aiohttp.test_utils import TestClient, TestServer

    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    mm = MeshManager(mgr, root=tmp_path / "mesh")
    app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm, beads=board)
    return TestClient(TestServer(app)), app


def _run(coro_factory):
    return asyncio.run(coro_factory())


# --------------------------------------------------------------------------- #
# 1. the request does not wait for the computation
# --------------------------------------------------------------------------- #
def test_a_slow_listing_does_not_hold_the_response(tmp_path, ws, repo, monkeypatch):
    """The property the issue exists for: the answer is immediate.

    ``beads_db.listing`` is where the five-board cost started (a ``bd`` call
    per row follows it). Made to take a second here; the route must still
    answer in a fraction of it, and say it is computing.
    """
    import claude_launcher.daemon.api as api_mod

    real = beads_db.listing

    def slow(root, *a, **kw):
        time.sleep(1.0)
        return real(root, *a, **kw)

    monkeypatch.setattr(beads_db, "listing", slow)
    board = _board(FakeBr(), repo)

    async def run():
        client, _app = _serve(tmp_path, board)
        await client.start_server()
        try:
            started = time.monotonic()
            resp = await client.get("/api/beads/settings", headers=BEARER)
            took = time.monotonic() - started
            doc = await resp.json()
            assert resp.status == 200, doc
            assert took < 0.5, f"the route waited {took:.2f}s for the listing"
            # ...and it says so, instead of looking like an empty board list.
            assert doc["computing"] is True, doc
            assert doc["boards"] == [], doc
            assert doc["computed_at"] == ""
            assert doc["stale"] is True
        finally:
            await client.close()

    assert api_mod is not None
    _run(run)


def test_the_connection_route_answers_before_its_rows_exist(tmp_path, ws, repo):
    """The emptiness is distinguishable from "no boards" by ``computing``."""
    board = _board(FakeBr(), repo)

    async def run():
        client, _app = _serve(tmp_path, board)
        await client.start_server()
        try:
            doc = await (await client.get("/api/beads/connection",
                                          headers=BEARER)).json()
            assert doc["boards"] == []
            assert doc["computing"] is True
            # The host half is still there, in its cheap form: the serve card
            # draws the environment block on the first answer rather than a
            # blank box.
            assert "addr" in doc["serve"]
            assert doc["serve"]["boards"] == []
            assert "token" not in doc["serve"]
        finally:
            await client.close()

    _run(run)


def test_the_answer_carries_when_it_was_computed(tmp_path, ws, repo):
    board = _board(FakeBr(), repo)

    async def run():
        client, _app = _serve(tmp_path, board)
        await client.start_server()
        try:
            resp = await beads_get(client, "/api/beads/settings")
            doc = await resp.json()
            assert doc["computing"] is False
            assert doc["stale"] is False
            assert doc["computed_at"], "the answer did not say when it was computed"
            assert isinstance(doc["age"], (int, float)) and doc["age"] >= 0
            rows = {r["board"]: r for r in doc["boards"]}
            assert "alpha" in rows
        finally:
            await client.close()

    _run(run)


# --------------------------------------------------------------------------- #
# 2. one computation, however many callers
# --------------------------------------------------------------------------- #
def test_concurrent_readers_share_one_computation(tmp_path, ws, repo, monkeypatch):
    """Single-flight: N readers, one pass over the boards.

    Counted at ``beads_db.listing``, which every computation calls exactly
    once. Removing the "a computation is already running" check makes this
    count equal the number of readers, and on a real daemon that is one
    ``bd`` fork per board per reader.
    """
    calls = {"n": 0}
    real = beads_db.listing

    def counted(root, *a, **kw):
        calls["n"] += 1
        time.sleep(0.05)          # a computation that spans the readers
        return real(root, *a, **kw)

    monkeypatch.setattr(beads_db, "listing", counted)
    board = _board(FakeBr(), repo)

    async def run():
        client, app = _serve(tmp_path, board)
        await client.start_server()
        try:
            answers = await asyncio.gather(*(
                client.get("/api/beads/connection", headers=BEARER)
                for _ in range(8)
            ))
            for resp in answers:
                assert resp.status == 200
            # The route answers before its computation runs: ``listing`` is
            # called from ``asyncio.to_thread`` inside a task the first reader
            # started, so the count can still be 0 when the eighth answer
            # arrives. Wait for that one computation before reading it
            # (claunch-16116).
            await beads_views.views(app)["connection"].settle()
            assert calls["n"] == 1, (
                f"{calls['n']} computations for 8 concurrent readers")
        finally:
            await client.close()

    _run(run)


def test_a_finished_answer_is_reused_until_it_ages_out(tmp_path, ws, repo, monkeypatch):
    """The second read inside ``fresh_for`` does not compute again."""
    calls = {"n": 0}
    real = beads_db.listing

    def counted(root, *a, **kw):
        calls["n"] += 1
        return real(root, *a, **kw)

    monkeypatch.setattr(beads_db, "listing", counted)
    board = _board(FakeBr(), repo)

    async def run():
        client, _app = _serve(tmp_path, board)
        await client.start_server()
        try:
            await beads_get(client, "/api/beads/settings")
            assert calls["n"] == 1
            again = await (await beads_get(client, "/api/beads/settings")).json()
            assert again["boards"], again
            assert calls["n"] == 1, "a fresh answer was computed twice"
        finally:
            await client.close()

    _run(run)


# --------------------------------------------------------------------------- #
# 3. a write is not drawn back as the old value
# --------------------------------------------------------------------------- #
def test_a_path_write_drops_the_cached_rows(tmp_path, ws, repo):
    """The issue's requirement: no stale value right after a write."""
    board = _board(FakeBr(), repo)
    target = tmp_path / "elsewhere" / "alpha.db"
    target.parent.mkdir()

    async def run():
        client, _app = _serve(tmp_path, board)
        await client.start_server()
        try:
            before = await (await beads_get(client, "/api/beads/settings")).json()
            old_db = {r["board"]: r for r in before["boards"]}["alpha"]["db"]

            put = await client.put("/api/beads/settings/alpha",
                                   json={"db": str(target)}, headers=BEARER)
            assert put.status == 200, await put.text()

            # The very next read must never be the pre-write rows. Either the
            # recomputation is still running (no rows, ``stale``) or it has
            # already finished and the rows carry the new path — both are
            # correct; the old path is the failure the issue names.
            after = await (await client.get("/api/beads/settings",
                                            headers=BEARER)).json()
            seen = {r["board"]: r for r in after["boards"]}.get("alpha")
            if after["computing"]:
                assert after["boards"] == [], (
                    "a stale answer was drawn while computing")
                assert after["stale"] is True
            else:
                assert seen is not None
                assert seen["db"] != old_db, (
                    "the write was answered with rows computed before it")

            settled = await (await beads_get(client, "/api/beads/settings")).json()
            row = {r["board"]: r for r in settled["boards"]}["alpha"]
            assert row["db"] != old_db, "the cache kept the path from before the write"
            assert row["db"].endswith("alpha.db")
        finally:
            await client.close()

    _run(run)


def test_a_gate_write_drops_the_cached_answer(tmp_path, ws, repo):
    """``relays`` rides the same cached answer, so a gate save invalidates."""
    from claude_launcher import store
    from claude_launcher.daemon.relay_settings import RelaySettings

    board = _board(FakeBr(), repo)

    async def run():
        client, app = _serve(tmp_path, board)
        service = RelaySettings(9876, lambda pool: None)
        app["relay_settings"] = service
        await client.start_server()
        try:
            await service.save({"id": "relay1", "url": "wss://relay.example/",
                                "name": "host", "token": "t"})
            first = await (await beads_get(client, "/api/beads/connection")).json()
            assert {g["id"]: g for g in first["relays"]}["relay1"]["allow_boards"] == []
            view = beads_views.views(app)["connection"]
            assert not view.computing and not view.stale
            before = view.task

            resp = await client.put("/api/relays/relay1/allow-boards",
                                    json={"boards": ["alpha"]},
                                    headers=BEARER)
            assert resp.status == 200, await resp.text()
            # The route calls ``refresh``: it drops the value and starts the
            # recomputation at once, so by the time the response is read the
            # new computation may already have finished and ``stale`` is False
            # again (claunch-38y65, claunch-0ephi.4.1). ``ensure`` starts a
            # task only for a stale view, and this one was fresh and idle
            # above -- a new task is the proof that the write dropped it.
            assert view.task is not None and view.task is not before, (
                "a gate write left the cached answer standing")
            after = await (await beads_get(client, "/api/beads/connection")).json()
            gates = {g["id"]: g for g in after["relays"]}
            assert gates["relay1"]["allow_boards"] == ["alpha"]
        finally:
            await service.close()
            await client.close()
        assert store is not None

    _run(run)


# --------------------------------------------------------------------------- #
# 4. the issue count comes from a verb that carries one
# --------------------------------------------------------------------------- #
def test_the_issue_count_asks_bd_count(tmp_path, ws, repo):
    """``list --json`` has no ``total`` key — measured on bd 1.3.4.

    ``list`` answers a JSON *array* of issues, so the old ``data.get("total")``
    was always ``None``: a fork per board per poll that bought nothing. This
    asserts the verb, because a value assertion alone stays green either way
    (a fake that models ``total`` answers it for both).
    """
    db_path = repo / ".beads" / "beads.db"
    br = FakeBr()
    br.add(id="a")
    br.add(id="b", status="closed")
    board = _board(br, repo)
    # The board that exists is the workspace's, pointed at the fake's store.
    # (This used to read the ``claunch-default`` row ``build_app`` pinned to
    # the same file; that board is retired, claunch-58gv7.)
    beads_db.set_db("alpha", str(db_path))

    async def run():
        client, _app = _serve(tmp_path, board)
        await client.start_server()
        try:
            doc = await (await beads_get(client, "/api/beads/settings")).json()
            rows = {r["board"]: r for r in doc["boards"]}
            assert rows["alpha"]["issues"] == 2
            counted = [c for c in br.calls if "count" in c]
            assert counted, f"the count did not come from bd count: {br.calls}"
            # ...and the old shape is gone: no listing was asked for a total.
            assert not [c for c in br.calls
                        if "--all" in c and "--limit" in c], br.calls
        finally:
            await client.close()

    assert db_path.exists()
    _run(run)


def test_an_array_answer_from_list_is_not_read_as_a_total():
    """The shape mismatch itself, at the function that had it.

    A board whose ``list`` answers the real binary's array and whose ``count``
    answers ``{"count": N}``: the count must be N. The old implementation read
    ``data.get("total")`` off the array and answered ``None``.
    """
    from claude_launcher.daemon import api as api_mod

    class ArrayListBoard(beads_mod.Board):
        def __init__(self):
            super().__init__()
            self.calls = []

        def available(self):
            return True

        async def br(self, root, args, *, actor=None, ref=None):
            self.calls.append(list(args))
            if args[:1] == ["list"]:
                return [{"id": "a"}, {"id": "b"}]      # bd 1.3.4's own shape
            if args[:1] == ["count"]:
                return {"count": 2, "schema_version": 1}
            return None

    board = ArrayListBoard()
    row = {"board": "alpha", "db": "/w/.beads/beads.db", "root": "/w",
           "workspace": "alpha", "configured": False, "exists": True}
    got = asyncio.run(api_mod._beads_issue_count(board, row))
    assert got == 2, (
        "the issue count read a key a bd listing does not carry: "
        f"{board.calls}")
