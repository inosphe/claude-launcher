"""The web Settings for the HOLD-UNTIL clock (claunch-wq4z6.1).

``hold_until_clock`` (on/off) and ``hold_until_interval`` (seconds between
passes) are daemon settings the operator reads and writes at
``GET``/``PUT /api/hold-until-setting``. Pinned here:

* the PUT saves into the ``daemon`` block of ``.claunch.yaml`` and answers the
  saved values, the defaults and the interval floor;
* a value that cannot be stored is a 400 and writes nothing;
* the clock follows a saved change without a restart, in both directions: a
  clock that started off writes the release on the first pass after it is
  switched on, and a clock that started on stops writing after it is switched
  off. Both rest on one fact -- the task runs while the setting is off and
  every pass reads the setting again;
* the Settings card exists in the web page and talks to that route.
"""

from __future__ import annotations

import asyncio
import pathlib
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import store
from claude_launcher.daemon import hold_until_clock as hc
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

from test_hold_until_clock import FakeBoards, board, run

BEARER = {"Authorization": "Bearer sekrit"}
ROUTE = "/api/hold-until-setting"
APP_JS = pathlib.Path(hc.__file__).resolve().parents[1] / "web" / "static" / "app.js"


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


def test_get_answers_the_defaults_before_anything_is_saved(home):
    async def body(client):
        resp = await client.get(ROUTE, headers=BEARER)
        assert resp.status == 200
        data = await resp.json()
        assert data == {
            "clock": True, "interval": 60.0,
            "default_clock": True, "default_interval": 60.0,
            "min_interval": hc.MIN_INTERVAL,
        }

    _with_client(body)


def test_put_saves_both_keys_into_the_daemon_block(home):
    async def body(client):
        resp = await client.put(ROUTE, json={"clock": False, "interval": 15},
                                headers=BEARER)
        assert resp.status == 200
        data = await resp.json()
        assert data["clock"] is False and data["interval"] == 15.0
        block = store.load().get("daemon") or {}
        assert block["hold_until_clock"] is False
        assert block["hold_until_interval"] == 15.0
        again = await (await client.get(ROUTE, headers=BEARER)).json()
        assert again["clock"] is False and again["interval"] == 15.0
        assert hc.config(store.daemon_config()) == {"enabled": False, "interval": 15.0}

    _with_client(body)


def test_put_of_one_key_leaves_the_other_alone(home):
    async def body(client):
        await client.put(ROUTE, json={"clock": False, "interval": 30}, headers=BEARER)
        resp = await client.put(ROUTE, json={"interval": 45}, headers=BEARER)
        data = await resp.json()
        assert data["clock"] is False and data["interval"] == 45.0
        resp = await client.put(ROUTE, json={"clock": True}, headers=BEARER)
        data = await resp.json()
        assert data["clock"] is True and data["interval"] == 45.0

    _with_client(body)


@pytest.mark.parametrize("payload", [
    {},                                      # nothing to set
    {"clock": 1}, {"clock": "false"}, {"clock": None},
    {"interval": True}, {"interval": "60"}, {"interval": None},
    {"interval": hc.MIN_INTERVAL - 0.5}, {"interval": 0}, {"interval": -5},
    {"interval": float("inf")}, {"interval": float("nan")},
])
def test_put_refuses_a_value_that_cannot_be_stored_and_writes_nothing(home, payload):
    async def body(client):
        resp = await client.put(ROUTE, json=payload, headers=BEARER)
        assert resp.status == 400
        assert "error" in await resp.json()
        block = store.load().get("daemon") or {}
        assert "hold_until_clock" not in block and "hold_until_interval" not in block

    _with_client(body)


def test_the_floor_itself_is_accepted(home):
    async def body(client):
        resp = await client.put(ROUTE, json={"interval": hc.MIN_INTERVAL}, headers=BEARER)
        assert resp.status == 200
        assert (await resp.json())["interval"] == hc.MIN_INTERVAL

    _with_client(body)


def test_requires_the_bearer_token(home):
    async def body(client):
        assert (await client.get(ROUTE)).status in (401, 403)
        assert (await client.put(ROUTE, json={"clock": False})).status in (401, 403)

    _with_client(body)


# --- the clock follows a saved change without a restart --------------------------


def test_a_clock_that_started_off_releases_on_the_first_pass_after_it_is_switched_on():
    fb = FakeBoards({"b": board("closed", "merged abc1234")})
    cfg = {"hold_until_clock": False}
    clock = hc.Clock(boards=fb.names, issues=fb.issues, comments=fb.comments,
                     write=fb.write, notify=fb.notify, cfg=cfg, initial=0)

    async def scenario():
        clock.start()                                    # the task runs although it is off
        assert clock.task is not None
        assert (await clock.pass_once())["skipped"]
        assert fb.writes == []
        cfg["hold_until_clock"] = True                   # what the web PUT saves
        record = await clock.pass_once()
        await clock.shutdown()
        return record

    record = run(scenario())
    assert "skipped" not in record
    assert len(fb.writes) == 1 and fb.writes[0][2].startswith("CLEARED: hold @")


def test_a_clock_that_started_on_stops_writing_after_it_is_switched_off():
    fb = FakeBoards({"b": board("open")})
    cfg = {"hold_until_clock": True}
    clock = hc.Clock(boards=fb.names, issues=fb.issues, comments=fb.comments,
                     write=fb.write, notify=fb.notify, cfg=cfg, initial=0)
    run(clock.pass_once())
    assert fb.writes == []                               # still waiting, nothing to write
    cfg["hold_until_clock"] = False
    fb.boards["b"]["issues"]["pre-1"].update(status="closed", close_reason="merged abc1234",
                                             updated_at="t9")
    assert run(clock.pass_once())["skipped"]
    assert fb.writes == [] and fb.notices == []          # the release waits, unwritten
    cfg["hold_until_clock"] = True                       # and comes back when it is on again
    run(clock.pass_once())
    assert len(fb.writes) == 1


def test_the_loop_keeps_running_while_off_and_takes_the_interval_from_the_setting():
    fb = FakeBoards({"b": board("open")})
    cfg = {"hold_until_clock": False, "hold_until_interval": 0.01}
    passes = []
    clock = hc.Clock(boards=fb.names, issues=fb.issues, comments=fb.comments,
                     write=fb.write, notify=fb.notify, cfg=cfg, initial=0)
    real = clock.pass_once

    async def counted():
        record = await real()
        passes.append(record.get("skipped"))
        return record

    clock.pass_once = counted

    async def scenario():
        clock.start()
        await asyncio.sleep(0.15)
        off_passes = len(passes)
        cfg["hold_until_clock"] = True
        await asyncio.sleep(0.15)
        await clock.shutdown()
        return off_passes

    off_passes = run(scenario())
    assert off_passes >= 3 and all(p for p in passes[:off_passes])   # ran, and skipped
    assert any(p is None for p in passes[off_passes:])               # then really passed


# --- the Settings card -------------------------------------------------------------


def test_the_settings_card_talks_to_the_route_and_names_the_waiting_limit():
    src = APP_JS.read_text(encoding="utf-8")
    assert "/api/hold-until-setting" in src
    for name in ("holdUntilSetting", "refreshHoldUntilSetting", "saveHoldUntilSetting",
                 "holdUntilCard"):
        assert name in src, name
    # a changed interval starts after the sleep already under way: the card says so
    assert "현재 대기" in src or "sleep already under way" in src
