"""claunch-2ybw3.14 (4): the cflow2 clock's state on /api/health and
/api/cflow2/run.

A stalled clock withholds its heartbeat and logs the stacks once (part 3),
but a person looking at the dashboard saw runs that would not move and no
reason. The daemon now publishes ``{state, kind, since}`` on both routes; the
run page draws a warning from it (tests/web/cflow2view_check.js).
"""

from __future__ import annotations

import asyncio
import time

from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import cflow2_clock
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager



class FakeManager:
    def list(self):
        return []

    def get(self, name):
        raise KeyError(name)


def _with_client(body, clock):
    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        app["cflow2_clock"] = clock
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await body(client)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def _stalled_clock():
    clock = cflow2_clock.Cflow2Clock(FakeManager(), poll=5, probe_runner=None,
                                     threaded=False, heartbeat=False)
    clock._progress = time.time() - cflow2_clock.PROGRESS_MAX - 5
    return clock


def test_health_carries_the_stall_without_a_credential(home):
    clock = _stalled_clock()

    async def body(client):
        resp = await client.get("/api/health")
        assert resp.status == 200
        got = (await resp.json())["cflow2_clock"]
        assert got == {"state": "stalled", "kind": "no-pass", "since": clock._progress}

    _with_client(body, clock)


def test_health_says_null_when_the_daemon_runs_no_clock(home):
    async def body(client):
        data = await (await client.get("/api/health")).json()
        assert data["status"] == "ok" and data["cflow2_clock"] is None

    _with_client(body, None)


def test_a_clock_that_cannot_report_does_not_fail_health(home):
    class Broken:
        def state(self):
            raise RuntimeError("boom")

    async def body(client):
        resp = await client.get("/api/health")
        assert resp.status == 200 and (await resp.json())["cflow2_clock"] is None

    _with_client(body, Broken())


def test_the_run_page_payload_carries_the_clock(home, tmp_path):
    clock = _stalled_clock()

    async def body(client):
        resp = await client.get("/api/cflow2/run", params={"cwd": str(tmp_path)},
                                headers={"Authorization": "Bearer sekrit"})
        assert resp.status == 200
        data = await resp.json()
        assert data["status"] == "idle"          # no run in that slot
        assert data["cflow2_clock"]["state"] == "stalled"
        assert data["cflow2_clock"]["kind"] == "no-pass"

    _with_client(body, clock)
