"""A wake under way is a fact the daemon reports on the session row
(claunch-dwde7).

While a held session is being woken the record still carries ``held_at`` for
part of the time and a staged ``starting`` record replaces it for the rest;
without a word for the wake in flight the rail and header read ``hold`` (or
nothing) and a person cannot tell asleep from coming back. ``SessionManager
.is_waking`` now covers the whole wake, and the roster, the single-session
read and the mutation rows carry ``waking: true`` while it holds.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import api
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.session import DeadSession
from test_daemon_e2e import _manager

HELD_AT = "2026-12-15T00:00:00+00:00"


class _Back:
    def __init__(self, name):
        self.sdef = SessionDef(name=name, harness="py")
        self.exited = False
        self.held_at = None
        self.delivered = []
        self.typed = []

    def queue_delivery(self, text, on_done=None):
        text = text() if callable(text) else text
        if text:
            self.delivered.append(text)
        self.typed.append(on_done)
        return True

    async def shutdown(self, grace: float = 5.0):
        return None


def _dead(mgr, name):
    mgr._sessions[name] = DeadSession(
        SessionDef(name=name, harness="claude", cwd="/w"), exit_code=0, held_at=HELD_AT)


def _by_name(doc):
    return {r["name"]: r for r in doc["sessions"]}


def test_is_waking_covers_the_in_flight_wake_and_nothing_after(home):
    async def run():
        mgr = _manager()
        _dead(mgr, "h0")
        assert not mgr.is_waking("h0")
        started, release = asyncio.Event(), asyncio.Event()
        back = _Back("h0")

        async def fake_respawn(name):
            started.set()
            await release.wait()
            return back

        mgr.respawn_async = fake_respawn
        task = asyncio.create_task(mgr.wake_async("h0", by="api"))
        await started.wait()
        assert mgr.is_waking("h0")
        release.set()
        await task
        assert not mgr.is_waking("h0"), "the waking mark outlived the wake"

    asyncio.run(run())


def test_waking_lasts_until_the_block_that_woke_it_is_typed(home):
    """claunch-dwde7: the resumed TUI settles for seconds before a block can
    be typed in; the row stays `waking` until that block lands, not only
    until respawn returns."""
    async def run():
        mgr = _manager()
        _dead(mgr, "h0")
        back = _Back("h0")

        async def fake_respawn(name):
            return back

        mgr.respawn_async = fake_respawn
        assert mgr.queue_message("h0", "[claunch plan] decided", by="plan") is True
        for _ in range(200):
            if back.delivered:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.02)
        assert back.delivered == ["[claunch plan] decided"]
        assert not mgr.is_waking("h0"), "the respawn is over"
        assert mgr.waking_now("h0") is True, "the row dropped waking before the block was typed"
        assert back.typed and callable(back.typed[0])
        back.typed[0](True)
        assert not mgr.waking_now("h0")

    asyncio.run(run())


def test_a_session_exit_drops_a_pending_waking_delivery(home):
    async def run():
        mgr = _manager()
        _dead(mgr, "h0")
        mgr._wake_delivering["h0"] = 1
        assert mgr.waking_now("h0")
        mgr._session_exited(mgr.get("h0"))
        assert not mgr.waking_now("h0")

    asyncio.run(run())


def test_session_reads_report_a_wake_under_way(home):
    async def run():
        mgr = _manager()
        _dead(mgr, "h0")
        started, release = asyncio.Event(), asyncio.Event()
        back = _Back("h0")

        async def fake_respawn(name):
            started.set()
            await release.wait()
            return back

        mgr.respawn_async = fake_respawn
        app = build_app(mgr, "sekrit", started_at=0.0)
        client = TestClient(TestServer(app))
        await client.start_server()
        headers = {"Authorization": "Bearer sekrit"}

        async def get(path):
            r = await client.get(path, headers=headers)
            assert r.status == 200, (path, r.status)
            return await r.json()

        try:
            before = _by_name(await get("/api/sessions?view=rail&state=all"))["h0"]
            assert "waking" not in before, "a hold at rest is not waking"
            assert before["held_at"] == HELD_AT

            task = asyncio.create_task(mgr.wake_async("h0", by="api"))
            await started.wait()
            for path in ("/api/sessions?view=rail&state=all", "/api/sessions"):
                row = _by_name(await get(path))["h0"]
                assert row.get("waking") is True, path
                assert row.get("held_at") == HELD_AT, path
            single = await get("/api/sessions/h0")
            assert single.get("waking") is True
            changed = await api._sessions_mutation(
                SimpleNamespace(app={"manager": mgr}), names=["h0"])
            rows = changed["changed"][api.SESSIONS_COLLECTION]["rows"]
            assert rows and rows[0].get("waking") is True

            release.set()
            await task
            assert not mgr.is_waking("h0")
        finally:
            release.set()
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


def test_restore_pending_does_not_count_the_flush_task_itself(home):
    """The task flushing a wake's staged messages is still in
    ``_wake_message_tasks``; ``message_restore_pending`` must not read that
    as a restore. If it did, the flushed block took the restore path back
    into ``queue_message`` and the task's ``finally`` dropped it
    (claunch-rsq1x)."""
    async def run():
        mgr = _manager()
        _dead(mgr, "h0")
        back = _Back("h0")
        pending = []
        plain = back.queue_delivery

        def spy(text, on_done=None):
            pending.append(mgr.message_restore_pending("h0"))
            return plain(text, on_done=on_done)

        back.queue_delivery = spy

        async def fake_respawn(name):
            return back

        mgr.respawn_async = fake_respawn
        assert mgr.queue_message("h0", "go", by="cflow") is True
        for _ in range(200):
            if pending:
                break
            await asyncio.sleep(0.01)
        assert pending == [False]
        assert back.delivered == ["go"]

    asyncio.run(run())
