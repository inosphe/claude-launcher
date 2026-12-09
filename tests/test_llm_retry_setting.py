"""``daemon.llm_retries`` / ``llm_retry_initial`` / ``llm_retry_cap`` /
``overload_continue_reset`` and ``GET``/``PUT /api/llm-retry-setting`` that the
web Settings page uses to change them without a restart (claunch-ldru5)."""
from __future__ import annotations

import asyncio
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import store
from claude_launcher.daemon import llm_retry, overload_continue
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

BEARER = {"Authorization": "Bearer sekrit"}
ROUTE = "/api/llm-retry-setting"


def _with_client(body):
    async def go():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr))
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await body(client)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(go())


def test_get_reads_the_defaults(home):
    async def body(client):
        data = await (await client.get(ROUTE, headers=BEARER)).json()
        assert (data["retries"], data["initial"], data["cap"], data["continue_reset"]) == (
            5, 2.0, 30.0, 60.0)
        assert data["defaults"] == {"retries": 5, "initial": 2.0, "cap": 30.0,
                                    "continue_reset": 60.0}
        assert data["limits"]["retries"] == {"min": 0, "max": 20, "integer": True}

    _with_client(body)


def test_put_saves_and_the_callers_read_it(home):
    async def body(client):
        resp = await client.put(ROUTE, json={"retries": 2, "initial": 1.5, "cap": 9,
                                             "continue_reset": 120}, headers=BEARER)
        assert resp.status == 200
        data = await resp.json()
        assert (data["retries"], data["initial"], data["cap"], data["continue_reset"]) == (
            2, 1.5, 9.0, 120.0)
        saved = store.load()["daemon"]
        assert saved["llm_retries"] == 2 and saved["overload_continue_reset"] == 120.0
        assert llm_retry.max_retries() == 2
        assert llm_retry.delay_before(1) == 1.5
        assert overload_continue._number(store.daemon_config(), "overload_continue_reset", 0.0) == 120.0
        # one field alone leaves the others
        resp = await client.put(ROUTE, json={"retries": 0}, headers=BEARER)
        assert (await resp.json())["cap"] == 9.0
        assert llm_retry.max_retries() == 0

    _with_client(body)


@pytest.mark.parametrize("bad", [
    {}, {"retries": 21}, {"retries": -1}, {"retries": 1.5}, {"retries": True}, {"retries": "3"},
    {"initial": 0}, {"cap": 0.5}, {"cap": 4000}, {"continue_reset": 5}, {"initial": float("inf")},
])
def test_put_refuses_a_value_out_of_range_and_saves_nothing(home, bad):
    async def body(client):
        resp = await client.put(ROUTE, json=bad, headers=BEARER)
        assert resp.status == 400, bad
        assert "llm_retries" not in store.load().get("daemon", {})

    _with_client(body)
