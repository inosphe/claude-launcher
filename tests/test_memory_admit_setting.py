"""``daemon.memory_admit_pct``: the memory share at which the daemon starts no
new session (default 90%), and ``GET``/``PUT /api/memory-admit-setting`` that
the web Settings page uses to change it without a restart."""
from __future__ import annotations

import asyncio
import time

from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import store
from claude_launcher.daemon import memory_guard
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

BEARER = {"Authorization": "Bearer sekrit"}
ROUTE = "/api/memory-admit-setting"
GIB = 1024 ** 3


def _use(pct: float) -> None:
    total = 100 * GIB
    memory_guard.set_reader(lambda: (total, int(total * (100 - pct) / 100)))


def _save(value) -> None:
    def _mutate(doc):
        doc.setdefault("daemon", {})["memory_admit_pct"] = value

    store.update(_mutate)


def test_the_default_limit_is_90(home):
    assert store.DAEMON_DEFAULTS["memory_admit_pct"] == 90.0
    assert memory_guard.admit_pct() == 90.0
    _use(89.0)
    assert memory_guard.admission_refusal("a new session", fresh=True) is None
    _use(90.0)
    why = memory_guard.admission_refusal("a new session", fresh=True)
    assert why and "90%" in why


def test_a_saved_limit_applies_on_the_next_check(home):
    _save(85.0)
    assert memory_guard.admit_pct() == 85.0
    _use(86.0)
    assert memory_guard.admission_refusal("a new session", fresh=True)
    _save(120)
    assert memory_guard.admit_pct() == memory_guard.MAX_ADMIT_PCT
    _save("junk")
    assert memory_guard.admit_pct() == memory_guard.ADMIT_PCT


def test_a_sweep_stops_at_the_kill_limit(home):
    _save(95.0)  # an admission limit above the kill limit
    _use(92.0)
    assert memory_guard.admission_refusal("a new session", fresh=True) is None
    why = memory_guard.admission_refusal("a new sweep", fresh=True, sweep=True)
    assert why and f"{memory_guard.KILL_PCT:.0f}%" in why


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


def test_get_and_put(home):
    async def body(client):
        data = await (await client.get(ROUTE, headers=BEARER)).json()
        assert data["pct"] == 90.0 and data["default"] == 90.0
        assert data["min"] == memory_guard.MIN_ADMIT_PCT
        assert data["max"] == memory_guard.MAX_ADMIT_PCT
        assert data["kill_pct"] == memory_guard.KILL_PCT
        resp = await client.put(ROUTE, json={"pct": 88}, headers=BEARER)
        assert resp.status == 200
        assert (await resp.json())["pct"] == 88.0
        assert store.load()["daemon"]["memory_admit_pct"] == 88.0
        assert memory_guard.admit_pct() == 88.0
        for bad in ({"pct": 10}, {"pct": 101}, {"pct": True}, {"pct": "90"}, {}):
            resp = await client.put(ROUTE, json=bad, headers=BEARER)
            assert resp.status == 400, bad
        assert memory_guard.admit_pct() == 88.0

    _with_client(body)
