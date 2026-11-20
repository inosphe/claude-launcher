"""Settings persist relay secrets, apply the pool live, and keep other uplinks."""
import asyncio
import json
import os
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import store
from claude_launcher.daemon import relay_uplink
from claude_launcher.daemon.relay_settings import RelaySettings

# The connection answer is computed in a background task (claunch-z0lu6); this
# is the helper that asks again until it has rows.
from test_beads_daemon import beads_get

REAL_RUN = relay_uplink.RelayUplink.run


@pytest.fixture(autouse=True)
def isolated_relays(monkeypatch):
    for key in os.environ:
        if key.startswith("CLAUNCH_RELAY_"):
            monkeypatch.delenv(key)

    async def run(up):
        up.connected = True
        try:
            await asyncio.Event().wait()
        finally:
            up.connected = False

    monkeypatch.setattr(relay_uplink.RelayUplink, "run", run)


def payload(ident="work", **changes):
    return dict(id=ident, url=f"wss://{ident}.example", name="my-pc",
                token="private-token", verify_tls=True) | changes


def test_live_add_preserves_existing_and_edit_keeps_secret():
    async def run():
        changes = []
        service = RelaySettings(9876, changes.append)
        await service.start()
        assert not changes
        try:
            await service.save(payload())
            await asyncio.sleep(0)
            first = service.pool.uplinks[0]
            task = service.tasks["work"]
            result = await service.save(payload("home"))
            await asyncio.sleep(0)
            assert service.pool.uplinks[0] is first
            assert service.tasks["work"] is task and not task.done()
            assert len(service.pool.uplinks) == 2
            assert "private-token" not in json.dumps(result)
            assert service.pool.state()["connected_count"] == 2
            await service.save(payload("home", url="wss://new.example", token=""))
            assert store.relays_config()[1]["token"] == "private-token"
            assert service.pool.uplinks[1].url == "wss://new.example"
            assert service.pool.uplinks[0] is first
            assert all(pool is service.pool for pool in changes)
        finally:
            await service.close()
        assert not service.tasks
    asyncio.run(run())


@pytest.mark.parametrize("changes", [
    {"url": "https://example.com"}, {"url": "wss://u:password@example.com"},
    {"url": "wss://example.com:bad"}, {"url": "wss://example.com/#fragment"},
    {"id": "bad id"}, {"token": 7}, {"verify_tls": "false"},
    {"name": "한" * 86}, {"token": ""},
    {"url": "wss://bad host"},
])
def test_invalid_settings_do_not_persist_or_start(changes):
    async def run():
        service = RelaySettings(9876, lambda pool: None)
        with pytest.raises(ValueError):
            await service.save(payload(**changes))
        assert store.relays_config() == []
        assert service.pool.uplinks == []
    asyncio.run(run())


def test_save_registers_with_two_websocket_servers_without_reconnecting_first(monkeypatch):
    from aiohttp import web
    from claude_launcher.daemon import relay_wire as wire

    monkeypatch.setattr(relay_uplink.RelayUplink, "run", REAL_RUN)

    async def run():
        registrations = []

        async def websocket(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            message = await ws.receive()
            room, frame = wire.FrameDecoder().feed(message.data)[0]
            assert frame[0] == wire.REGISTER
            registrations.append(frame)
            await ws.send_bytes(wire._frame(room, 3, bytes([wire.REGISTER_OK])))
            async for _ in ws:
                pass
            return ws

        app1, app2 = web.Application(), web.Application()
        app1.router.add_get("/", websocket)
        app2.router.add_get("/", websocket)
        async with TestServer(app1) as server1, TestServer(app2) as server2:
            service = RelaySettings(9876, lambda pool: None)
            try:
                for ident, server in (("one", server1), ("two", server2)):
                    await service.save(payload(ident, url=str(server.make_url("/")).replace("http:", "ws:")))
                    async def connected():
                        while not all(up.connected for up in service.pool.uplinks):
                            await asyncio.sleep(0.01)
                    await asyncio.wait_for(connected(), timeout=5)
                assert len(registrations) == 2
                assert service.state()["relay"]["connected_count"] == 2
            finally:
                await service.close()
    asyncio.run(run())


def test_legacy_migration_and_environment_token(monkeypatch):
    store.set_relay_field("url", "wss://old.example")
    store.set_relay_field("token", "old-secret")
    monkeypatch.setenv("CLAUNCH_RELAY_TOKEN_HOME", "env-secret")

    async def run():
        service = RelaySettings(9876, lambda pool: None)
        await service.start()
        old = service.pool.uplinks[0]
        try:
            data = await service.save(payload("home", token=""))
            assert service.pool.uplinks[0] is old
            assert service.pool.uplinks[1].token == "env-secret"
            assert "relay" not in store.load()["daemon"]
            assert [row["id"] for row in store.relays_config()] == ["relay1", "home"]
            assert "secret" not in json.dumps(data)
        finally:
            await service.close()
    asyncio.run(run())


def test_bare_env_transition_cannot_disable_existing_relay(monkeypatch):
    store.add_relay("work", url="wss://work.example")
    monkeypatch.setenv("CLAUNCH_RELAY_TOKEN", "bare-secret")

    async def run():
        service = RelaySettings(9876, lambda pool: None)
        await service.start()
        try:
            with pytest.raises(ValueError, match="disable an existing"):
                await service.save(payload("home"))
            assert len(store.relays_config()) == len(service.pool.uplinks) == 1
        finally:
            await service.close()
    asyncio.run(run())


def test_routes_require_auth_and_do_not_return_tokens():
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=False)
        app = build_app(mgr, "auth", started_at=time.monotonic(), mesh=MeshManager(mgr))
        service = RelaySettings(9876, lambda pool: None)
        app["relay_settings"] = service
        async with TestClient(TestServer(app)) as client:
            assert (await client.get("/api/relays")).status == 401
            assert (await client.post("/api/relays", json=payload())).status == 401
            headers = {"Authorization": "Bearer auth"}
            try:
                resp = await client.post("/api/relays", json=payload(), headers=headers)
                assert resp.status == 200
                assert "private-token" not in await resp.text()
                resp = await client.get("/api/relays", headers=headers)
                assert resp.status == 200
                assert (await resp.json())["relays"][0]["token_set"] is True
                resp = await client.post("/api/relays", json=[], headers=headers)
                assert resp.status == 400
                assert len(store.relays_config()) == 1
            finally:
                await service.close()
    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the allow_boards gate (claunch-6hhbz.2)
# --------------------------------------------------------------------------- #
def test_allow_boards_is_reported_per_row_and_saved_alone():
    """The gate is on the row's state, and a save touches ONE key.

    ``state()`` must carry it on every row — including one that is not
    connected — because it is a setting rather than a liveness fact. And the
    save must not go through ``save`` (which takes the whole row): a screen
    showing only checkboxes would blank the url and the secret it never
    rendered.
    """
    async def run():
        service = RelaySettings(9876, lambda pool: None)
        try:
            await service.save(payload("work"))
            assert service.state()["relays"][0]["allow_boards"] == []

            got = await service.save_allow_boards("work", ["alpha", "beta"])
            assert got == {"id": "work", "allow_boards": ["alpha", "beta"]}

            row = service.state()["relays"][0]
            assert row["allow_boards"] == ["alpha", "beta"]
            # The secret and the url survived a screen that showed neither.
            assert row["token_set"] is True
            assert row["url"] == "wss://work.example"
            assert row["name"] == "my-pc"

            # An empty list is how a row is turned OFF, and the key goes away.
            assert await service.save_allow_boards("work", []) == {
                "id": "work", "allow_boards": []}
            assert "allow_boards" not in store.relays_config()[0]
        finally:
            await service.close()
    asyncio.run(run())


def test_allow_boards_refuses_an_unknown_relay_and_a_bad_shape():
    async def run():
        service = RelaySettings(9876, lambda pool: None)
        try:
            with pytest.raises(ValueError):
                await service.save_allow_boards("ghost", ["alpha"])
            await service.save(payload("work"))
            with pytest.raises(ValueError):
                await service.save_allow_boards("work", "alpha")
        finally:
            await service.close()
    asyncio.run(run())


def test_an_environment_only_relay_says_it_cannot_hold_the_key():
    """D6=A: nowhere to store the key, so the row SAYS so.

    A toggle that refuses every save is worse than a row that names the
    reason, so the state carries ``allow_boards_editable: False`` and an
    empty list.
    """
    async def run():
        service = RelaySettings(9876, lambda pool: None)
        # An uplink the pool holds and the file has no row for.
        up = relay_uplink.config_from_env_and_dict(
            {"url": "wss://env.example", "name": "env", "token": "t"},
            local_host="127.0.0.1", local_port=1,
        )
        service.pool.uplinks = [up]
        rows = service.state()["relays"]
        env = [r for r in rows if r.get("environment_only")]
        assert env, rows
        assert env[0]["allow_boards_editable"] is False
        assert env[0]["allow_boards"] == []
    asyncio.run(run())


def test_the_beads_tab_receives_the_environment_only_relay():
    """D6's third duty, measured at the read model the TAB reads (review ③).

    ``/api/beads/connection``'s ``relays`` used to be built from
    ``store.relays_config()`` alone — the FILE — so an environment-only
    uplink, which has no file row by definition, never appeared. That is the
    very relay ``store.migrate_default_board_allow`` RECORDS as skipped, so
    the screen could not name it and ``app.js``'s
    ``if (relay.editable === false)`` branch was unreachable code.

    The two sources are asserted together: the file row is editable and does
    not claim the reason, the environment row is not editable and carries it.
    A test that only checked the environment row would pass with the file
    rows dropped from the answer.
    """
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=False)
        app = build_app(mgr, "auth", started_at=time.monotonic(), mesh=MeshManager(mgr))
        service = RelaySettings(9876, lambda pool: None)
        app["relay_settings"] = service
        try:
            await service.save(payload("work"))
            service.pool.uplinks = [
                relay_uplink.config_from_env_and_dict(
                    {"url": "wss://env.example", "name": "env", "token": "t"},
                    local_host="127.0.0.1", local_port=1,
                )
            ]
            async with TestClient(TestServer(app)) as client:
                resp = await beads_get(
                    client, "/api/beads/connection",
                    {"Authorization": "Bearer auth"})
                assert resp.status == 200, await resp.text()
                rows = (await resp.json())["relays"]
            by_id = {r["id"]: r for r in rows}
            assert "work" in by_id, "the file row was dropped from the answer"
            assert by_id["work"]["editable"] is True
            assert by_id["work"]["reason"] == ""
            env = [r for r in rows if r["environment_only"]]
            assert env, f"the environment-only uplink never reached the tab: {rows}"
            assert env[0]["editable"] is False
            # The word is the backfill record's own, so screen and log agree.
            assert env[0]["reason"] == "no_row"
            assert env[0]["allow_boards"] == []
        finally:
            await service.close()
    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the allow_writes gate (claunch-0rz8h)
# --------------------------------------------------------------------------- #
def test_allow_writes_is_reported_alone_and_requires_the_read_tick():
    """Two properties the read gate's test does not cover.

    (1) The write list is reported on EVERY row, like ``allow_boards``, and
        the keys the other card reads stay in the response -- two cards draw
        from this one document, and dropping a key blanks the other.
    (2) A save naming a board the row does not hand out for reading is
        REFUSED with the names, not silently narrowed: a screen that
        corrected the tick quietly would look like a failed save.
    """
    async def run():
        service = RelaySettings(9876, lambda pool: None)
        try:
            await service.save(payload("work"))
            row = service.state()["relays"][0]
            assert row["allow_writes"] == []
            # The keys the other card renders are all still here.
            for key in ("allow_boards", "url", "name", "token_set",
                        "connected", "verify_tls"):
                assert key in row, f"{key} vanished from the row other cards read"

            await service.save_allow_boards("work", ["alpha"])
            with pytest.raises(ValueError) as caught:
                await service.save_allow_writes("work", ["beta"])
            assert "beta" in str(caught.value)
            assert "allow_boards" in str(caught.value), (
                "the refusal must say which tick is missing"
            )

            got = await service.save_allow_writes("work", ["alpha"])
            assert got == {"id": "work", "allow_writes": ["alpha"]}
            assert service.state()["relays"][0]["allow_writes"] == ["alpha"]
            # The read column was not touched by the write save.
            assert service.state()["relays"][0]["allow_boards"] == ["alpha"]
        finally:
            await service.close()
    asyncio.run(run())


def test_an_environment_only_row_offers_no_write_toggle():
    """A relay with no config row cannot hold either key.

    The row is BUILT here rather than hoped for: without the uplink below,
    the loop finds nothing, asserts nothing, and passes -- the shape of
    green that says the test ran but not that it looked at anything.
    """
    from claude_launcher.daemon import relay_uplink

    async def run():
        service = RelaySettings(9876, lambda pool: None)
        try:
            await service.save(payload("work"))
            service.pool.uplinks = [
                relay_uplink.config_from_env_and_dict(
                    {"url": "wss://env.example", "name": "env", "token": "t"},
                    local_host="127.0.0.1", local_port=1,
                )
            ]
            env_rows = [r for r in service.state()["relays"]
                        if r.get("environment_only")]
            assert env_rows, (
                "no environment-only row was drawn, so this test would have "
                "asserted nothing"
            )
            for row in env_rows:
                assert row.get("allow_writes_editable") is False
                assert row["allow_writes"] == []
                assert row.get("allow_boards_editable") is False
        finally:
            await service.close()
    asyncio.run(run())
