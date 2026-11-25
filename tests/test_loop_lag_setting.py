"""GET/PUT /api/loop-lag-setting: daemon.loop_lag_log_s and
daemon.loop_lag_sample from the Settings page (claunch-1o4bz.4).

A1 GET answers the saved values (the store defaults when unset), the
   defaults, and what this daemon's LoopLag started with
A2 PUT {log_s, sample} writes both to the config file's daemon section and
   answers the same shape; the running LoopLag is unchanged until restart
A3 either field alone is accepted and leaves the other as it was
A4 a negative, non-finite, bool or non-number log_s, a non-bool sample, or
   an empty body is a 400 and the file is left as it was
"""

from __future__ import annotations

import asyncio
import time

from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import store
from claude_launcher.daemon import loop_lag
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

BEARER = {"Authorization": "Bearer sekrit"}
URL = "/api/loop-lag-setting"


def _with_client(body):
    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr))
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await body(client)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


#: Whether this host's running LoopLag can sample at all: ``running.sample``
#: reports the live sampler, and ``start`` turns it off where there is no
#: SIGPROF/pthread_kill (Windows) whatever the setting says.
CAN_SAMPLE = loop_lag.can_sample() is None


def _saved():
    block = store.load().get("daemon") or {}
    return block.get("loop_lag_log_s"), block.get("loop_lag_sample")


def test_get_answers_the_defaults_and_the_running_values(home):
    async def body(client):
        resp = await client.get(URL, headers=BEARER)
        assert resp.status == 200
        data = await resp.json()
        assert data["log_s"] == store.DAEMON_DEFAULTS["loop_lag_log_s"]
        assert data["sample"] is store.DAEMON_DEFAULTS["loop_lag_sample"]
        assert data["defaults"] == {
            "log_s": store.DAEMON_DEFAULTS["loop_lag_log_s"],
            "sample": store.DAEMON_DEFAULTS["loop_lag_sample"],
        }
        assert data["running"] == {"log_s": data["log_s"],
                                   "sample": data["sample"] and CAN_SAMPLE}

    _with_client(body)


def test_put_saves_both_and_leaves_the_running_loop_lag(home):
    async def body(client):
        resp = await client.put(URL, json={"log_s": 2.5, "sample": False}, headers=BEARER)
        assert resp.status == 200
        data = await resp.json()
        assert (data["log_s"], data["sample"]) == (2.5, False)
        assert _saved() == (2.5, False)
        # Read at start: the running daemon keeps what it started with.
        assert data["running"] == {"log_s": 1.0, "sample": CAN_SAMPLE}

        resp = await client.get(URL, headers=BEARER)
        got = await resp.json()
        assert (got["log_s"], got["sample"]) == (2.5, False)

    _with_client(body)


def test_one_field_leaves_the_other(home):
    async def body(client):
        resp = await client.put(URL, json={"sample": False}, headers=BEARER)
        assert resp.status == 200
        assert _saved() == (None, False)
        resp = await client.put(URL, json={"log_s": 0}, headers=BEARER)
        assert resp.status == 200
        assert _saved() == (0.0, False)
        assert store.daemon_config()["loop_lag_log_s"] == 0.0

    _with_client(body)


def test_put_refuses_bad_values_and_writes_nothing(home):
    async def body(client):
        bad_bodies = [
            {"log_s": -1}, {"log_s": True}, {"log_s": "2"}, {"log_s": None},
            {"sample": "yes"}, {"sample": 1}, {"sample": None}, {},
            {"log_s": 3, "sample": "no"},
        ]
        for bad in bad_bodies:
            resp = await client.put(URL, json=bad, headers=BEARER)
            assert resp.status == 400, bad
        # JSON has no literal for these; send the text Python's json writes.
        for text in ('{"log_s": NaN}', '{"log_s": Infinity}'):
            resp = await client.put(
                URL, data=text,
                headers={**BEARER, "Content-Type": "application/json"},
            )
            assert resp.status == 400, text
        assert _saved() == (None, None)

    _with_client(body)


def test_the_daemon_starts_with_the_saved_values(home):
    store.set_daemon_field("loop_lag_log_s", 3.0)
    store.set_daemon_field("loop_lag_sample", False)

    async def body(client):
        data = await (await client.get(URL, headers=BEARER)).json()
        assert data["running"] == {"log_s": 3.0, "sample": False}

    _with_client(body)
