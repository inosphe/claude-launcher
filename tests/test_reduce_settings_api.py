"""GET/PUT /api/reduce-settings, the Settings card's endpoint for the
reminder/reply reduction and compaction-estimate keys (claunch-2ybw3.9).

What is checked: the defaults read back as store.DAEMON_DEFAULTS states them;
a PUT writes through the store that ``claunch daemon config`` reads (the CLI
reports the same value); a ``compaction.*`` key is merged into the file's
own block without dropping its other keys; a bad body is refused whole and
writes nothing; and the readers the keys feed (reminder_cadence, reply_delta,
compaction_state) see the saved values.
"""
from __future__ import annotations

import argparse
import asyncio
import time

import pytest

from claude_launcher import store

BEARER = {"Authorization": "Bearer sekrit"}


def _serve(body):
    """Run ``body(client)`` against a fresh daemon app."""
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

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


def _cli_value(capsys, key):
    from claude_launcher import cli_sessions

    capsys.readouterr()
    assert cli_sessions._cmd_daemon_config(argparse.Namespace(key=key, value=None)) == 0
    return capsys.readouterr().out.strip()


def test_get_reads_the_defaults(home):
    async def body(client):
        resp = await client.get("/api/reduce-settings", headers=BEARER)
        assert resp.status == 200
        data = await resp.json()
        comp = store.DAEMON_DEFAULTS["compaction"]
        expected = {
            "session_reminder_reduce": store.DAEMON_DEFAULTS["session_reminder_reduce"],
            "session_reminder_full_every": store.DAEMON_DEFAULTS["session_reminder_full_every"],
            "flow_reply_reduce": store.DAEMON_DEFAULTS["flow_reply_reduce"],
            "flow_reply_full_every": store.DAEMON_DEFAULTS["flow_reply_full_every"],
            **{f"compaction.{k}": v for k, v in comp.items()},
            "cflow2_renudge_interval": store.DAEMON_DEFAULTS["cflow2_renudge_interval"],
        }
        assert data["values"] == expected
        assert data["defaults"] == expected

    _serve(body)


def test_put_writes_the_store_the_cli_reads(home, capsys):
    async def body(client):
        resp = await client.put("/api/reduce-settings", headers=BEARER, json={"values": {
            "session_reminder_reduce": True, "session_reminder_full_every": 3,
            "flow_reply_reduce": True, "flow_reply_full_every": 0,
            "compaction.pty": False, "compaction.ctx_drop": 0.5,
            "compaction.ctx_cooltime": 60,
        }})
        assert resp.status == 200
        values = (await resp.json())["values"]
        assert values["session_reminder_full_every"] == 3
        assert values["compaction.ctx_drop"] == 0.5
        assert values["compaction.ctx_cooltime"] == 60.0
        # an unwritten compaction key still reads its default
        assert values["compaction.hook"] is True

    _serve(body)
    assert _cli_value(capsys, "session_reminder_reduce") == "True"
    assert _cli_value(capsys, "session_reminder_full_every") == "3"
    assert _cli_value(capsys, "flow_reply_reduce") == "True"
    assert _cli_value(capsys, "flow_reply_full_every") == "0"
    comp_line = _cli_value(capsys, "compaction")
    assert "'pty': False" in comp_line and "'ctx_drop': 0.5" in comp_line

    # the readers the keys feed see the saved values
    from claude_launcher.cflow2 import reply_delta
    from claude_launcher.daemon import compaction_state, reminder_cadence

    cfg = store.daemon_config()
    assert reminder_cadence.policy(cfg)["reduce"] is True
    assert reminder_cadence.policy(cfg)["full_every"] == 3
    assert reply_delta.policy(cfg) == {"reduce": True, "full_every": 0}
    pol = compaction_state.policy(cfg)
    assert pol["pty"] is False and pol["hook"] is True
    assert pol["ctx_drop"] == 0.5 and pol["ctx_cooltime"] == 60.0


def test_cli_write_is_read_back_by_get(home):
    store.set_daemon_field("flow_reply_full_every", 12)

    async def body(client):
        data = await (await client.get("/api/reduce-settings", headers=BEARER)).json()
        assert data["values"]["flow_reply_full_every"] == 12
        assert data["defaults"]["flow_reply_full_every"] == store.DAEMON_DEFAULTS[
            "flow_reply_full_every"]

    _serve(body)


def test_compaction_key_is_merged_into_the_files_block(home):
    # a hand-written block with a key the card does not edit
    store.set_daemon_field("compaction", {"hook": False, "custom_note": "kept"})

    async def body(client):
        resp = await client.put("/api/reduce-settings", headers=BEARER,
                                json={"values": {"compaction.measure": True}})
        assert resp.status == 200
        values = (await resp.json())["values"]
        assert values["compaction.hook"] is False
        assert values["compaction.measure"] is True

    _serve(body)
    block = store.load()["daemon"]["compaction"]
    assert block == {"hook": False, "custom_note": "kept", "measure": True}


@pytest.mark.parametrize("bad", [
    {"session_reminder_reduce": "yes"},
    {"session_reminder_reduce": 1},
    {"session_reminder_full_every": 0},
    {"session_reminder_full_every": 1001},
    {"session_reminder_full_every": 2.5},
    {"session_reminder_full_every": True},
    {"flow_reply_full_every": -1},
    {"compaction.ctx_drop": 0},
    {"compaction.ctx_drop": 0.96},
    {"compaction.ctx_drop": "0.3"},
    {"compaction.ctx_cooltime": -1},
    {"compaction.hook": None},
    {"compaction": {"hook": False}},
    {"compaction.not_a_key": True},
    {"window_guard": False},
    {"flow_reply_reduce": True, "flow_reply_full_every": 99999},
])
def test_bad_values_are_refused_whole(home, bad):
    async def body(client):
        resp = await client.put("/api/reduce-settings", headers=BEARER, json={"values": bad})
        assert resp.status == 400, bad

    _serve(body)
    block = store.load().get("daemon") or {}
    assert "flow_reply_reduce" not in block  # a refused body writes nothing
    assert "compaction" not in block
    assert "session_reminder_reduce" not in block


@pytest.mark.parametrize("payload", [{}, {"values": {}}, {"values": []}])
def test_empty_body_is_refused(home, payload):
    async def body(client):
        resp = await client.put("/api/reduce-settings", headers=BEARER, json=payload)
        assert resp.status == 400

    _serve(body)


def test_whole_number_float_is_taken_as_int(home):
    async def body(client):
        resp = await client.put("/api/reduce-settings", headers=BEARER,
                                json={"values": {"session_reminder_full_every": 4.0}})
        assert resp.status == 200

    _serve(body)
    value = store.load()["daemon"]["session_reminder_full_every"]
    assert value == 4 and isinstance(value, int)


def test_the_cli_calls_every_card_key_live():
    """``claunch daemon config <key> <value>`` must not tell the user to
    restart for a key the card saves without one."""
    from claude_launcher import cli_sessions
    from claude_launcher.daemon.api import REDUCE_SETTINGS_FIELDS

    top = {k.split(".", 1)[0] for k in REDUCE_SETTINGS_FIELDS}
    assert top <= set(cli_sessions._LIVE_KEYS)


def test_renudge_interval_is_written_and_read_by_the_clock(home):
    """The Session usage section's re-nudge row (claunch-2ybw3.11): the
    value lands in ``daemon.cflow2_renudge_interval`` and the cflow2 clock's
    reader sees it on its next tick; 0 (off) is accepted, a negative is not."""
    from claude_launcher.daemon.cflow2_clock import Cflow2Clock

    async def body(client):
        resp = await client.put("/api/reduce-settings", headers=BEARER,
                                json={"values": {"cflow2_renudge_interval": 900}})
        assert resp.status == 200
        assert (await resp.json())["values"]["cflow2_renudge_interval"] == 900.0
        resp = await client.put("/api/reduce-settings", headers=BEARER,
                                json={"values": {"cflow2_renudge_interval": -5}})
        assert resp.status == 400

    _serve(body)
    assert store.load()["daemon"]["cflow2_renudge_interval"] == 900.0
    clock = Cflow2Clock.__new__(Cflow2Clock)
    clock.renudge_interval = None
    assert clock._renudge_interval_seconds() == 900.0
