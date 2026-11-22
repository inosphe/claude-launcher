"""GET/PUT /api/notice-delivery and its revert/history, the Settings page's
endpoint for ``daemon.notice_delivery`` (claunch-2ybw3.11).

What is checked: GET reads the default and the kinds an entry may name; a
PUT patch goes through the same write path as ``claunch daemon
notice-delivery`` (``delivery_strategy.save_notice_delivery``), so the CLI
reads what the page wrote and the page reads what the CLI wrote; a patch is
merged over the block the file holds at write time (a key the page did not
send keeps the CLI's value); an ``expect`` the file no longer matches is
refused with 409 and writes nothing; validation is notice_config's own; a
block equal to the default leaves the file; revert and history are the
CLI's.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time

import pytest

from claude_launcher import store
from claude_launcher.daemon import delivery_strategy as ds

BEARER = {"Authorization": "Bearer sekrit"}


def _serve(body):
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

    ds.reset_cache()
    asyncio.run(run())


def _cli(capsys, *, set=None, revert=False):
    from claude_launcher import cli_sessions

    capsys.readouterr()
    code = cli_sessions._cmd_daemon_notice_delivery(argparse.Namespace(
        kinds=False, history=False, revert=revert, set=set or []))
    out = capsys.readouterr()
    return code, out


def test_get_reads_the_default_and_the_kinds(home):
    async def body(client):
        resp = await client.get("/api/notice-delivery", headers=BEARER)
        assert resp.status == 200
        data = await resp.json()
        assert data["value"] == ds.default_notice_delivery()
        assert data["default"] == ds.default_notice_delivery()
        assert data["configured"] is False and data["error"] == ""
        assert data["live"] is True
        kinds = {row["kind"]: row for row in data["kinds"]}
        assert set(kinds) == ds.NOTICE_KIND_NAMES | {"default"}
        assert kinds["parent_gate"]["forced"] is True
        assert kinds["session_reminder"]["backoff"] is True
        assert "attach" in kinds["session_resume"]["applied"]
        assert "attach" not in kinds["timer"]["applied"]
        assert data["strategies"] == list(ds.STRATEGIES)

    _serve(body)


def test_put_writes_what_the_cli_reads(home, capsys):
    async def body(client):
        resp = await client.put("/api/notice-delivery", headers=BEARER, json={
            "patch": {"kinds": {"session_resume": {"mode": "attach", "max_delay": 900}},
                      "attach_max_delay": 1200},
            "expect": ds.default_notice_delivery()})
        assert resp.status == 200, await resp.text()
        data = await resp.json()
        assert data["value"]["kinds"]["session_resume"] == {"mode": "attach", "max_delay": 900.0}
        assert data["value"]["attach_max_delay"] == 1200.0

    _serve(body)
    code, out = _cli(capsys)
    assert code == 0
    shown = json.loads(out.out)
    assert shown["kinds"]["session_resume"]["mode"] == "attach"
    assert shown["attach_max_delay"] == 1200.0
    rows = ds.history("notice_delivery")
    assert rows and rows[-1]["by"] == "web"


def test_cli_write_is_read_back_by_get(home, capsys):
    assert _cli(capsys, set=["kinds.timer.mode=observe", "kinds.timer.as=window"])[0] == 0

    async def body(client):
        data = await (await client.get("/api/notice-delivery", headers=BEARER)).json()
        assert data["value"]["kinds"]["timer"]["mode"] == "observe"
        assert data["configured"] is True

    _serve(body)


def test_patch_keeps_keys_it_does_not_name(home, capsys):
    """The page sends only the row it changed: a CLI value on another row
    survives the page's save."""
    assert _cli(capsys, set=["kinds.timer.mode=observe", "kinds.timer.as=window"])[0] == 0

    async def body(client):
        current = (await (await client.get("/api/notice-delivery", headers=BEARER)).json())["value"]
        resp = await client.put("/api/notice-delivery", headers=BEARER, json={
            "patch": {"enabled": False}, "expect": current})
        assert resp.status == 200

    _serve(body)
    block = store.load()["daemon"]["notice_delivery"]
    assert block["enabled"] is False
    assert block["kinds"]["timer"]["mode"] == "observe"
    assert block["kinds"]["timer"]["as"] == "window"


def test_stale_expect_is_refused_with_the_current_block(home, capsys):
    """The page read the block, then the CLI changed it: the page's save is
    409 and the CLI's value stays in the file."""
    async def body(client):
        seen = (await (await client.get("/api/notice-delivery", headers=BEARER)).json())["value"]
        assert _cli(capsys, set=["attach_max_delay=600"])[0] == 0
        resp = await client.put("/api/notice-delivery", headers=BEARER, json={
            "patch": {"attach_max_delay": 2400}, "expect": seen})
        assert resp.status == 409
        data = await resp.json()
        assert data["conflict"] is True
        assert data["current"]["attach_max_delay"] == 600.0

    _serve(body)
    assert store.load()["daemon"]["notice_delivery"]["attach_max_delay"] == 600.0


@pytest.mark.parametrize("patch", [
    {"kinds": {"parent_gate": {"mode": "attach"}}},          # forced kind
    {"kinds": {"not_a_kind": {"mode": "immediate"}}},
    {"kinds": {"timer": {"mode": "fast"}}},
    {"kinds": {"timer": {"mode": "window", "window_secs": 0}}},
    {"kinds": {"timer": {"mode": "immediate", "max_delay": 30}}},
    {"kinds": {"session_reminder": {"backoff": {"base": 600, "max": 60}}}},
    {"attach_max_delay": "soon"},
    {"unknown_key": 1},
])
def test_invalid_patch_is_refused_and_writes_nothing(home, patch):
    async def body(client):
        resp = await client.put("/api/notice-delivery", headers=BEARER, json={"patch": patch})
        assert resp.status == 400, patch

    _serve(body)
    assert "notice_delivery" not in (store.load().get("daemon") or {})
    assert ds.history("notice_delivery") == []


@pytest.mark.parametrize("payload", [{}, {"patch": {}}, {"patch": []},
                                     {"patch": {"enabled": False}, "expect": "x"}])
def test_malformed_body_is_refused(home, payload):
    async def body(client):
        resp = await client.put("/api/notice-delivery", headers=BEARER, json=payload)
        assert resp.status == 400

    _serve(body)


def test_the_default_block_leaves_the_file(home, capsys):
    assert _cli(capsys, set=["enabled=false"])[0] == 0

    async def body(client):
        resp = await client.put("/api/notice-delivery", headers=BEARER,
                                json={"patch": {"enabled": True}})
        assert resp.status == 200

    _serve(body)
    assert "notice_delivery" not in (store.load().get("daemon") or {})


def test_revert_and_history(home, capsys):
    assert _cli(capsys, set=["attach_max_delay=600"])[0] == 0

    async def body(client):
        hist = await (await client.get("/api/notice-delivery/history", headers=BEARER)).json()
        assert len(hist["history"]) == 1
        resp = await client.post("/api/notice-delivery/revert", headers=BEARER, json={})
        assert resp.status == 200
        assert (await resp.json())["value"] == ds.default_notice_delivery()

    _serve(body)
    assert "notice_delivery" not in (store.load().get("daemon") or {})


def test_revert_without_history_is_404(home):
    async def body(client):
        resp = await client.post("/api/notice-delivery/revert", headers=BEARER, json={})
        assert resp.status == 404

    _serve(body)


def test_the_delivery_path_reads_the_saved_block_at_once(home):
    """The save clears notice_config's cache: the next delivery resolves
    with the new entry, no restart and no CONFIG_TTL wait."""
    assert ds.notice_config()["kinds"] == {"default": {"mode": "immediate"}}
    ds.save_notice_delivery(lambda b: ds.merge_block(
        b, {"kinds": {"timer": {"mode": "observe", "as": "window"}}}))
    assert ds.notice_config()["kinds"]["timer"]["mode"] == "observe"


def test_the_page_describes_every_notice_kind():
    """app.js's NOTICE_DELIVERY_KIND_NOTES names each kind the daemon
    accepts, in NOTICE_KINDS order after ``default`` -- a kind added to the
    daemon without a line on the page would show its bare name only."""
    import re
    from pathlib import Path

    import claude_launcher

    app = (Path(claude_launcher.__file__).parent / "web" / "static" / "app.js").read_text(
        encoding="utf-8")
    at = app.index("const NOTICE_DELIVERY_KIND_NOTES = [")
    table = app[at:app.index("\n];", at)]
    kinds = re.findall(r'^  \["([a-z0-9_]+)",', table, re.M)
    assert kinds == ["default"] + [row[1] for row in ds.NOTICE_KINDS]
