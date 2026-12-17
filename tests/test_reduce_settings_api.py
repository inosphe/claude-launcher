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

#: The keys claunch-2ybw3.16 put on the Session usage tab.
NEW_KEYS = ("thread_read_context", "thread_guest_tail", "thread_guest_unread",
            "thread_list_excerpt", "thread_reply_brief", "restart_wait_timeout",
            "sessions_default_limit")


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
            "flow_reply_schema": store.DAEMON_DEFAULTS["flow_reply_schema"],
            **{f"compaction.{k}": v for k, v in comp.items()},
            "cflow2_renudge_interval": store.DAEMON_DEFAULTS["cflow2_renudge_interval"],
            "cflow2_fork_queue_max": store.DAEMON_DEFAULTS["cflow2_fork_queue_max"],
            "cflow2_fork_callee_max": store.DAEMON_DEFAULTS["cflow2_fork_callee_max"],
            **{k: store.DAEMON_DEFAULTS[k] for k in NEW_KEYS},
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


#: Bad bodies sent through the endpoint: one per kind of refusal the handler
#: has (unknown key, a nested block, bool slot, number slot given a string or
#: a bool, int slot given a fraction, both range ends, a body whose second key
#: is the bad one). Each starts an aiohttp server, so the rest of the table is
#: checked against the same validator without one (claunch-7ygny.1).
_BAD_OVER_HTTP = [
    {"compaction": {"hook": False}},
    {"session_reminder_reduce": "yes"},
    {"compaction.ctx_drop": "0.3"},
    {"session_reminder_full_every": True},
    {"session_reminder_full_every": 2.5},
    {"session_reminder_full_every": 0},
    {"session_reminder_full_every": 1001},
    {"compaction.ctx_cooltime": -1},
    {"compaction.ctx_drop": 0.96},
    {"flow_reply_reduce": True, "flow_reply_full_every": 99999},
    {"flow_reply_schema": "v4"},
    {"flow_reply_reduce": True, "flow_reply_schema": "v4"},
]

#: The other rows: every one must still be refused by the check the handler
#: runs per key, so a range or type that loosens for one key fails here.
_BAD_BY_CHECK = [
    {"session_reminder_reduce": 1},
    {"flow_reply_schema": "v4"},
    {"flow_reply_schema": "V3"},
    {"flow_reply_schema": " v3"},
    {"flow_reply_schema": ""},
    {"flow_reply_schema": 3},
    {"flow_reply_schema": True},
    {"flow_reply_schema": None},
    {"flow_reply_schema": ["v3"]},
    {"flow_reply_full_every": -1},
    {"compaction.ctx_drop": 0},
    {"compaction.hook": None},
    {"compaction.not_a_key": True},
    {"window_guard": False},
    {"thread_read_context": -1},
    {"thread_read_context": 101},
    {"thread_guest_tail": 0},
    {"thread_guest_tail": 501},
    {"thread_guest_unread": 0},
    {"thread_guest_unread": 1001},
    {"thread_list_excerpt": 19},
    {"thread_list_excerpt": 2001},
    {"thread_list_excerpt": 160.5},
    {"thread_reply_brief": "off"},
    {"thread_reply_brief": 0},
    {"restart_wait_timeout": 29},
    {"restart_wait_timeout": 86401},
    {"restart_wait_timeout": "1800"},
    {"sessions_default_limit": -1},
    {"sessions_default_limit": 10001},
    {"sessions_default_limit": 2.5},
    {"thread_read_context": 3, "sessions_default_limit": -1},
]


def test_every_bad_row_is_refused_by_the_per_key_check():
    from claude_launcher.daemon.api import _check_reduce_setting

    accepted = [bad for bad in _BAD_BY_CHECK
                if not any(_check_reduce_setting(k, v)[1] for k, v in bad.items())]
    assert accepted == []


@pytest.mark.parametrize("bad", _BAD_OVER_HTTP)
def test_bad_values_are_refused_whole(home, bad):
    async def body(client):
        resp = await client.put("/api/reduce-settings", headers=BEARER, json={"values": bad})
        assert resp.status == 400, bad

    _serve(body)
    block = store.load().get("daemon") or {}
    assert not set(NEW_KEYS) & set(block)    # a refused body writes nothing
    assert "flow_reply_schema" not in block
    assert "flow_reply_reduce" not in block
    assert "compaction" not in block
    assert "session_reminder_reduce" not in block


@pytest.mark.parametrize("payload", [{}, {"values": {}}, {"values": []},
                                     {"flow_reply_schema": "v3"}])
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


# --- the thread tool and limit keys (claunch-2ybw3.16) ----------------------

def test_new_keys_are_written_and_read_by_their_readers(home, capsys):
    """Each key lands in the store ``claunch daemon config`` reads and its
    reader sees it: threads_mcp.policy, restart_wait.default_timeout and the
    ``claunch sessions`` default limit. The edge values of each range are taken."""
    from claude_launcher import cli_sessions, threads_mcp
    from claude_launcher.daemon import restart_wait

    values = {"thread_read_context": 0, "thread_guest_tail": 500, "thread_guest_unread": 1,
              "thread_list_excerpt": 20, "thread_reply_brief": False,
              "restart_wait_timeout": 30, "sessions_default_limit": 0}

    async def body(client):
        resp = await client.put("/api/reduce-settings", headers=BEARER, json={"values": values})
        assert resp.status == 200, await resp.text()
        data = await resp.json()
        assert {k: data["values"][k] for k in values} == {**values, "restart_wait_timeout": 30.0}
        assert data["defaults"]["thread_read_context"] == threads_mcp.READ_CONTEXT
        assert data["defaults"]["sessions_default_limit"] == cli_sessions.SESSIONS_DEFAULT_LIMIT
        again = await (await client.get("/api/reduce-settings", headers=BEARER)).json()
        assert again["values"]["thread_guest_tail"] == 500

    _serve(body)
    assert _cli_value(capsys, "thread_reply_brief") == "False"
    assert _cli_value(capsys, "sessions_default_limit") == "0"
    pol = threads_mcp.policy()
    assert pol["thread_read_context"] == 0 and pol["thread_guest_tail"] == 500
    assert pol["thread_guest_unread"] == 1 and pol["thread_list_excerpt"] == 20
    assert pol[threads_mcp.BRIEF_KEY] is False
    assert restart_wait.default_timeout() == 30.0
    assert cli_sessions.sessions_default_limit() is None      # 0 = every row
    store.set_daemon_field("sessions_default_limit", 7)
    assert cli_sessions.sessions_default_limit() == 7


def test_the_api_ranges_are_the_readers_ranges():
    """One range per key: the API's is the one its reader clamps to."""
    from claude_launcher import cli_sessions, threads_mcp
    from claude_launcher.cflow2 import reply_schema
    from claude_launcher.daemon import restart_wait
    from claude_launcher.daemon.api import REDUCE_SETTINGS_FIELDS

    for key, (_default, low, high) in threads_mcp.SETTINGS.items():
        assert REDUCE_SETTINGS_FIELDS[key] == (int, low, high), key
    assert REDUCE_SETTINGS_FIELDS["restart_wait_timeout"] == (
        float, restart_wait.MIN_TIMEOUT, restart_wait.MAX_TIMEOUT)
    assert REDUCE_SETTINGS_FIELDS["sessions_default_limit"] == (
        int, 0, cli_sessions.SESSIONS_LIMIT_MAX)
    assert REDUCE_SETTINGS_FIELDS["flow_reply_schema"] == (str, reply_schema.SCHEMAS, None)
    assert store.DAEMON_DEFAULTS["flow_reply_schema"] == reply_schema.DEFAULT_SCHEMA


def test_flow_reply_schema_round_trips_through_the_store_and_policy(home, capsys):
    """claunch-kj99i.2: GET reports the v2 default; PUT v3 writes through the
    store the CLI reads, and reply_schema.policy() sees it on its next call
    without a restart; setting it back to v2 returns the default reply."""
    from claude_launcher.cflow2 import reply_schema

    assert store.DAEMON_DEFAULTS["flow_reply_schema"] == "v2"
    assert reply_schema.policy() == {"schema": "v2"}

    async def body(client):
        data = await (await client.get("/api/reduce-settings", headers=BEARER)).json()
        assert data["values"]["flow_reply_schema"] == "v2"
        assert data["defaults"]["flow_reply_schema"] == "v2"
        resp = await client.put("/api/reduce-settings", headers=BEARER,
                                json={"values": {"flow_reply_schema": "v3"}})
        assert resp.status == 200, await resp.text()
        assert (await resp.json())["values"]["flow_reply_schema"] == "v3"
        again = await (await client.get("/api/reduce-settings", headers=BEARER)).json()
        assert again["values"]["flow_reply_schema"] == "v3"
        assert again["defaults"]["flow_reply_schema"] == "v2"
        resp = await client.put("/api/reduce-settings", headers=BEARER,
                                json={"values": {"flow_reply_schema": "v2"}})
        assert resp.status == 200
        assert (await resp.json())["values"]["flow_reply_schema"] == "v2"

    _serve(body)
    assert store.load()["daemon"]["flow_reply_schema"] == "v2"
    assert _cli_value(capsys, "flow_reply_schema") == "v2"


def test_flow_reply_schema_saves_v3_live(home, capsys):
    async def body(client):
        resp = await client.put("/api/reduce-settings", headers=BEARER,
                                json={"values": {"flow_reply_schema": "v3"}})
        assert resp.status == 200, await resp.text()

    _serve(body)
    assert store.load()["daemon"]["flow_reply_schema"] == "v3"
    assert _cli_value(capsys, "flow_reply_schema") == "v3"
    from claude_launcher.cflow2 import reply_schema
    assert reply_schema.policy(store.daemon_config()) == {"schema": "v3"}
    store.set_daemon_field("flow_reply_schema", "v2")
    assert reply_schema.policy(store.daemon_config()) == {"schema": "v2"}


def test_unknown_flow_reply_schema_in_the_file_reads_as_v2(home):
    """A value the choices do not name stays in the file but GET reports the
    default, the same fallback reply_schema.policy() takes."""
    from claude_launcher.cflow2 import reply_schema

    store.set_daemon_field("flow_reply_schema", "v9")
    assert reply_schema.policy() == {"schema": "v2"}

    async def body(client):
        data = await (await client.get("/api/reduce-settings", headers=BEARER)).json()
        assert data["values"]["flow_reply_schema"] == "v2"
        assert data["defaults"]["flow_reply_schema"] == "v2"

    _serve(body)
    assert store.load()["daemon"]["flow_reply_schema"] == "v9"


def test_flow_reply_schema_file_value_is_normalized_like_policy(home):
    """A raw file value with different case or surrounding spaces (what
    store.set_daemon_field writes without normalizing) is read the way
    reply_schema.policy() reads it: GET reports v3 and policy() picks v3.
    The PUT stays strict and refuses such a value (400)."""
    from claude_launcher.cflow2 import reply_schema

    for raw in ("V3", " v3 ", "v3 "):
        store.set_daemon_field("flow_reply_schema", raw)
        assert reply_schema.policy() == {"schema": "v3"}, raw

        async def body(client):
            data = await (await client.get("/api/reduce-settings", headers=BEARER)).json()
            assert data["values"]["flow_reply_schema"] == "v3", raw
            assert data["defaults"]["flow_reply_schema"] == "v2", raw

        _serve(body)

    async def bad_put(client):
        resp = await client.put("/api/reduce-settings", headers=BEARER,
                                json={"values": {"flow_reply_schema": " V3 "}})
        assert resp.status == 400

    _serve(bad_put)


def test_claunch_sessions_asks_for_the_configured_limit(home, monkeypatch, capsys):
    """``claunch sessions`` with no --limit asks the daemon for the setting's
    rows on that call; --limit still wins; the setting's 0 asks for every row."""
    from test_project_scope import INSIDE, _run

    def asked(*argv):
        _out, client = _run(monkeypatch, capsys, "sessions", *argv, env=INSIDE)
        return client.calls[0]

    assert asked().endswith("&limit=50")
    store.set_daemon_field("sessions_default_limit", 7)
    assert asked().endswith("&limit=7")
    assert asked("--limit", "3").endswith("&limit=3")
    store.set_daemon_field("sessions_default_limit", 0)
    assert "limit=" not in asked()
    store.set_daemon_field("sessions_default_limit", "lots")
    assert asked().endswith("&limit=50")
