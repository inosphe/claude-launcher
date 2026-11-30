"""What the daemon adds for the pool page (claunch-i5bqz.6): the worker's
reported transport, budget use, the lease's job summary and the pool setting
routes."""

from __future__ import annotations

import asyncio
import time

import pytest

from claude_launcher import store
from claude_launcher.daemon import worker_pool
from claude_launcher.daemon.worker_pool import POOL_SETTING_KEYS, PoolError, WorkerPool

PLATFORM = {"os": "linux", "arch": "x86_64", "wsl": True, "python": "3.12.4"}
SECRET = "s" * 40
CFG = {"enabled": True, "heartbeat": 15.0, "lease_timeout": 60.0, "worker_timeout": 60.0}
JOB = {"kind": "sweep", "workspace": "claunch", "commit": "c" * 40, "tree": "t" * 40,
       "args": ["-q"], "origin": {"session": "s9"}}


def _pool(tmp_path) -> WorkerPool:
    return WorkerPool(tmp_path / "pool" / "workers.json", clock=lambda: 1_000_000.0,
                      daemon_name=lambda: "d1", config=lambda: dict(CFG))


def _approved(pool, **extra):
    wid = pool.register({"protocol": 1, "name": "w1", "platform": dict(PLATFORM), "version": "0.1",
                         "workspaces": ["claunch"], "enroll_secret": SECRET, **extra})["worker_id"]
    pool.approve(wid)
    token = pool.register_status({"protocol": 1, "worker_id": wid, "enroll_secret": SECRET})["token"]
    return wid, pool.authenticate(f"Bearer {token}")


def test_transport_is_what_the_worker_reports(tmp_path):
    pool = _pool(tmp_path)
    wid, rec = _approved(pool, transport="relay")
    assert pool.public(rec)["transport"] == "relay"
    pool.heartbeat(rec, {"protocol": 1, "transport": "lan"})
    assert pool.public(rec)["transport"] == "lan"
    # Anything else is ignored: the last good value stays.
    pool.heartbeat(rec, {"protocol": 1, "transport": "carrier-pigeon"})
    assert pool.public(rec)["transport"] == "lan"


def test_transport_is_none_when_the_worker_never_said(tmp_path):
    pool = _pool(tmp_path)
    _, rec = _approved(pool)
    assert pool.public(rec)["transport"] is None


def test_budget_use_counts_active_leases_by_class(tmp_path):
    pool = _pool(tmp_path)
    _, rec = _approved(pool)
    assert pool.public(rec)["budget_use"] == {"total": 0, "sweep": 0, "targeted": 0}
    pool.offer(dict(JOB))
    pool.offer({**JOB, "kind": "targeted", "args": ["-q", "tests/x.py"], "files": ["tests/x.py"]})
    kinds = ["sweep", "targeted"]
    asyncio.run(pool.claim(rec, {"protocol": 1, "wait": 0, "kinds": kinds}))
    asyncio.run(pool.claim(rec, {"protocol": 1, "wait": 0, "kinds": kinds}))
    assert pool.public(rec)["budget_use"] == {"total": 2, "sweep": 1, "targeted": 1}


def test_lease_view_names_the_job(tmp_path):
    pool = _pool(tmp_path)
    _, rec = _approved(pool)
    pool.offer(dict(JOB))
    asyncio.run(pool.claim(rec, {"protocol": 1, "wait": 0}))
    lease = pool.list_leases()["leases"][0]
    assert lease["job"] == {"kind": "sweep", "workspace": "claunch", "commit": "c" * 40,
                            "origin": {"session": "s9"}}


def test_set_settings_validates_and_resets(tmp_path, monkeypatch):
    saved = {}
    monkeypatch.setattr(store, "set_daemon_field",
                        lambda key, value: saved.__setitem__(key, value))
    monkeypatch.setattr(store, "daemon_config", lambda doc=None: {**store.DAEMON_DEFAULTS, **saved})
    out = worker_pool.set_settings({"heartbeat": 30, "enabled": False})
    assert saved == {"pool_heartbeat": 30, "pool_enabled": False}
    assert out["values"]["heartbeat"] == 30 and out["values"]["enabled"] is False
    assert out["defaults"]["heartbeat"] == store.DAEMON_DEFAULTS["pool_heartbeat"]
    for bad in ({"heartbeat": 0}, {"heartbeat": "5"}, {"heartbeat": True}, {"enabled": 1}, {}, {"x": 1}):
        with pytest.raises(PoolError) as exc:
            worker_pool.set_settings(bad)
        assert exc.value.status == 400
    # Reset: null drops the key, so the default applies.
    saved_none = {}
    monkeypatch.setattr(store, "set_daemon_field",
                        lambda key, value: saved_none.__setitem__(key, value))
    worker_pool.set_settings({"lease_timeout": None})
    assert saved_none == {"pool_lease_timeout": None}


def test_setting_table_rows_exist_in_defaults():
    for key, _kind, _lo, _hi in POOL_SETTING_KEYS.values():
        assert key in store.DAEMON_DEFAULTS


def test_http_pool_setting_routes_and_person_rule(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import actors
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        app = build_app(manager, "secret", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        person = {"Authorization": "Bearer secret"}
        agent = {**person, actors.HEADER: "agent:s1"}
        try:
            assert (await client.get("/api/pool-setting")).status == 401
            got = await (await client.get("/api/pool-setting", headers=agent)).json()
            assert set(got["values"]) == set(POOL_SETTING_KEYS)
            resp = await client.put("/api/pool-setting", headers=agent, json={"heartbeat": 20})
            assert resp.status == 403 and (await resp.json())["code"] == "agent_refused"
            resp = await client.put("/api/pool-setting", headers=person, json={"heartbeat": 20})
            assert resp.status == 200 and (await resp.json())["values"]["heartbeat"] == 20
            resp = await client.put("/api/pool-setting", headers=person, json={"heartbeat": 0})
            assert resp.status == 400 and (await resp.json())["code"] == "bad_request"
            resp = await client.put("/api/pool-setting", headers=person, json={"heartbeat": None})
            assert resp.status == 200
            assert (await resp.json())["values"]["heartbeat"] == store.DAEMON_DEFAULTS["pool_heartbeat"]
        finally:
            await client.close()
            await manager.shutdown_all()

    asyncio.run(run())
