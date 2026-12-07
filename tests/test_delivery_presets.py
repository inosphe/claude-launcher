"""Delivery presets (claunch-trh9f.6): performance / eco tables for the mesh
policy's ``delivery`` block and ``daemon.notice_delivery``, defined once in
``delivery_strategy`` and applied through the existing write paths.

What is checked: the preset values are the ones the user chose (plan
decision d-eco) and validate without warnings; the match says which preset
a block carries out, by the entry each type/kind resolves to, and "custom"
otherwise; a dry run writes nothing and lists what would change; an apply
is recorded in the change history and ``--revert`` puts the previous block
back; the CLI and the API reach the same code; the names the CLI and the
page offer are the module's.
"""
from __future__ import annotations

import argparse
import asyncio
import re
import time
from pathlib import Path

import pytest

from claude_launcher import store
from claude_launcher.daemon import delivery_strategy as ds
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshError, MeshManager

BEARER = {"Authorization": "Bearer sekrit"}
APP_JS = Path(__file__).resolve().parents[1] / "src/claude_launcher/web/static/app.js"


# --------------------------------------------------------------------- #
# the tables
# --------------------------------------------------------------------- #
def test_the_eco_values_are_the_user_decision():
    assert ds.ECO_BACKOFF == {"base": 600.0, "factor": 2.0, "max": 3000.0}
    assert ds.ECO_BACKOFF["max"] < ds.CACHE_TTL_SECS
    eco_mesh = ds.MESH_PRESETS["eco"]
    assert eco_mesh["fyi"] == {"mode": "window", "window_secs": 300.0}
    assert eco_mesh["ack"] == {"mode": "receipt"}
    assert eco_mesh["default"] == {"mode": "immediate"}
    eco_notice = ds.NOTICE_PRESETS["eco"]
    assert eco_notice["cflow_watch"] == {"mode": "attach"}
    for kind in ("cflow2_renudge", "session_reminder"):
        assert eco_notice[kind] == {"mode": "immediate", "backoff": ds.ECO_BACKOFF}
    # session_resume stays immediate (d-eco) and window_release is
    # claunch-trh9f.4's: neither has a row of its own.
    assert "session_resume" not in eco_notice and "window_release" not in eco_notice
    assert ds.MESH_PRESETS["performance"] == {
        "default": {"mode": "immediate"}, "ack": {"mode": "receipt"}}
    assert ds.NOTICE_PRESETS["performance"] == {"default": {"mode": "immediate"}}


@pytest.mark.parametrize("name", ds.PRESET_NAMES)
def test_every_preset_validates_without_warnings(name):
    warnings: list = []
    ds.normalize_mesh_delivery({"strategies": ds.MESH_PRESETS[name]}, warnings)
    ds.normalize_notice_delivery({"kinds": ds.NOTICE_PRESETS[name]}, warnings)
    assert warnings == []
    assert set(ds.MESH_PRESETS) == set(ds.NOTICE_PRESETS) == set(ds.PRESET_NAMES)


def test_an_unknown_preset_is_refused():
    with pytest.raises(ds.StrategyError, match="unknown preset"):
        ds.preset_notice_delivery("turbo")
    with pytest.raises(ds.StrategyError, match="unknown preset"):
        ds.preset_mesh_delivery("turbo")


# --------------------------------------------------------------------- #
# the match
# --------------------------------------------------------------------- #
def test_the_mesh_match_compares_what_each_type_resolves_to():
    # The code default has no ack receipt: it is no preset (d-perf-ack).
    assert ds.mesh_preset_of(ds.default_mesh_delivery()) == ds.PRESET_CUSTOM
    # An explicit row equal to what default gives does not change the match.
    claunch_now = {"enabled": True, "strategies": {
        "default": {"mode": "immediate"}, "fyi": {"mode": "immediate"},
        "ack": {"mode": "receipt"}}, "attach_max_delay": 3000.0, "by_role": {}}
    assert ds.mesh_preset_of(claunch_now) == "performance"
    eco = ds.preset_mesh_delivery("eco", claunch_now)
    assert ds.mesh_preset_of(eco) == "eco"
    assert ds.mesh_preset_of({**eco, "enabled": False}) == ds.PRESET_CUSTOM
    assert ds.mesh_preset_of({**eco, "by_role": {"leader": {"fyi": "immediate"}}}) == ds.PRESET_CUSTOM
    tweaked = {**eco, "strategies": {**eco["strategies"],
                                     "fyi": {"mode": "window", "window_secs": 120}}}
    assert ds.mesh_preset_of(tweaked) == ds.PRESET_CUSTOM
    assert ds.mesh_preset_of({"strategies": "bad"}) == ds.PRESET_CUSTOM


def test_the_notice_match():
    assert ds.notice_preset_of(None) == "performance"
    assert ds.notice_preset_of(ds.default_notice_delivery()) == "performance"
    eco = ds.preset_notice_delivery("eco")
    assert ds.notice_preset_of(eco) == "eco"
    explicit = {**eco, "kinds": {**eco["kinds"], "timer": {"mode": "immediate"}}}
    assert ds.notice_preset_of(explicit) == "eco"
    assert ds.notice_preset_of({**eco, "enabled": False}) == ds.PRESET_CUSTOM
    other = {"kinds": {"default": {"mode": "immediate"}, "cflow_watch": {"mode": "attach"}}}
    assert ds.notice_preset_of(other) == ds.PRESET_CUSTOM


def test_applying_keeps_attach_max_delay_and_replaces_the_table():
    before = ds.normalize_notice_delivery({
        "attach_max_delay": 1200, "enabled": False,
        "kinds": {"timer": {"mode": "observe", "as": "window"}}})
    after = ds.preset_notice_delivery("performance", before)
    assert after["attach_max_delay"] == 1200.0
    assert after["enabled"] is True
    assert after["kinds"] == {"default": {"mode": "immediate"}}
    rows = {r["key"]: r for r in ds.preset_changes(before, after, "kinds")}
    assert set(rows) == {"enabled", "timer"}
    assert rows["timer"]["before"]["mode"] == "observe"
    assert rows["timer"]["after"] == {"mode": "immediate"}


def test_the_changes_name_every_row_eco_moves():
    before = ds.default_notice_delivery()
    after = ds.preset_notice_delivery("eco", before)
    keys = [r["key"] for r in ds.preset_changes(before, after, "kinds")]
    assert keys == ["cflow2_renudge", "cflow_watch", "session_reminder"]
    assert ds.preset_changes(after, after, "kinds") == []


# --------------------------------------------------------------------- #
# notice_delivery: the write path, history, revert, CLI
# --------------------------------------------------------------------- #
def _notice_cli(capsys, **kw):
    from claude_launcher import cli_sessions

    capsys.readouterr()
    args = dict(kinds=False, history=False, revert=False, set=[], preset=None, dry_run=False)
    args.update(kw)
    code = cli_sessions._cmd_daemon_notice_delivery(argparse.Namespace(**args))
    return code, capsys.readouterr()


def test_the_notice_cli_dry_run_writes_nothing(home, capsys):
    code, out = _notice_cli(capsys, preset="eco", dry_run=True)
    assert code == 0
    assert "would change 3 row(s)" in out.err
    assert "cflow2_renudge" in out.err and "session_reminder" in out.err
    assert "notice_delivery" not in (store.load().get("daemon") or {})
    assert ds.history("notice_delivery") == []


def test_the_notice_cli_applies_records_and_reverts(home, capsys):
    code, out = _notice_cli(capsys, preset="eco")
    assert code == 0, out.err
    ds.reset_cache()
    assert ds.notice_preset_of(ds.notice_config()) == "eco"
    assert ds.notice_config()["kinds"]["cflow2_renudge"]["backoff"] == ds.ECO_BACKOFF
    hist = ds.history("notice_delivery")
    assert len(hist) == 1 and hist[0]["after"]["kinds"]["cflow_watch"] == {"mode": "attach"}
    code, out = _notice_cli(capsys, preset="eco")
    assert code == 0 and "nothing to change" in out.err
    assert len(ds.history("notice_delivery")) == 1
    code, _ = _notice_cli(capsys, revert=True)
    assert code == 0
    ds.reset_cache()
    assert ds.notice_preset_of(ds.notice_config()) == "performance"
    # Back to the default: the file holds no block of its own.
    assert "notice_delivery" not in (store.load().get("daemon") or {})


def test_dry_run_without_a_preset_is_refused(home, capsys):
    code, out = _notice_cli(capsys, dry_run=True)
    assert code == 1 and "--dry-run goes with --preset" in out.err


def test_the_cli_and_the_page_offer_the_module_s_names():
    from claude_launcher import cli

    for argv in (["daemon", "notice-delivery", "--preset", "eco"],
                 ["mesh", "policy", "team", "--preset", "performance"]):
        assert cli.build_parser(argv).parse_args(argv).preset in ds.PRESET_NAMES
    for argv in (["daemon", "notice-delivery", "--preset", "x"],
                 ["mesh", "policy", "team", "--preset", "x"]):
        with pytest.raises(SystemExit):
            cli.build_parser(argv).parse_args(argv)
        # The choices are the module's names, not a copy that can drift.
    parser = cli.build_parser(["daemon"])
    sub = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)][0]
    daemon = sub.choices["daemon"]
    dsub = [a for a in daemon._actions if isinstance(a, argparse._SubParsersAction)][0]
    nd = dsub.choices["notice-delivery"]
    assert tuple(next(a for a in nd._actions if a.dest == "preset").choices) == ds.PRESET_NAMES
    match = re.search(r"^const DELIVERY_PRESETS = \[([^\]]*)\];", APP_JS.read_text(encoding="utf-8"), re.M)
    assert match, "app.js no longer declares DELIVERY_PRESETS"
    assert tuple(re.findall(r'"([a-z]+)"', match.group(1))) == ds.PRESET_NAMES


# --------------------------------------------------------------------- #
# mesh: MeshManager.apply_delivery_preset
# --------------------------------------------------------------------- #
def test_a_mesh_preset_dry_run_applies_and_reverts(home, tmp_path):
    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mm.create("team")
        mm.set_policy("team", {"heartbeat": {"enabled": True}})
        dry = mm.apply_delivery_preset("team", "eco", dry_run=True)
        assert dry["dry_run"] is True
        assert {r["key"] for r in dry["changes"]} == {"fyi", "ack"}
        assert mm.policy_history("team") == []
        assert mm.get("team").policy["delivery"]["strategies"] == {"default": {"mode": "immediate"}}

        done = mm.apply_delivery_preset("team", "eco", by="test")
        assert done["preset"] == "eco"
        pol = mm.get("team").policy
        assert pol["delivery"]["strategies"]["fyi"] == {"mode": "window", "window_secs": 300.0}
        assert pol["heartbeat"]["enabled"] is True              # other sections kept
        assert ds.mesh_preset_of(pol["delivery"]) == "eco"
        assert len(mm.policy_history("team")) == 1
        assert ds.receipt_on(pol)

        mm.revert_policy("team")
        assert ds.mesh_preset_of(mm.get("team").policy["delivery"]) == ds.PRESET_CUSTOM
        assert mm.mesh_info(mm.get("team"))["delivery_preset"] == ds.PRESET_CUSTOM
        with pytest.raises(MeshError, match="unknown preset"):
            mm.apply_delivery_preset("team", "turbo")
        await mgr.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------- #
# the API routes the page uses
# --------------------------------------------------------------------- #
def _serve(body):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mesh = MeshManager(mgr)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mesh)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await body(client, mesh)
        finally:
            await mgr.shutdown_all()
            await client.close()

    ds.reset_cache()
    asyncio.run(run())


def test_the_notice_preset_route(home):
    async def body(client, _mesh):
        resp = await client.get("/api/notice-delivery", headers=BEARER)
        data = await resp.json()
        assert data["preset"] == "performance"
        assert data["presets"] == ds.presets_view("notice")

        resp = await client.post("/api/notice-delivery/preset", headers=BEARER,
                                 json={"name": "eco", "dry_run": True})
        assert resp.status == 200
        data = await resp.json()
        assert data["preset"] == "performance"           # nothing written
        assert [r["key"] for r in data["applied"]["changes"]] == [
            "cflow2_renudge", "cflow_watch", "session_reminder"]

        stale = data["value"]
        ds.save_notice_delivery(lambda b: ds.merge_block(b, {"attach_max_delay": 1500}))
        resp = await client.post("/api/notice-delivery/preset", headers=BEARER,
                                 json={"name": "eco", "expect": stale})
        assert resp.status == 409                        # the CLI wrote in between

        resp = await client.post("/api/notice-delivery/preset", headers=BEARER, json={"name": "eco"})
        assert resp.status == 200
        data = await resp.json()
        assert data["preset"] == "eco"
        assert data["value"]["attach_max_delay"] == 1500.0
        assert data["applied"]["dry_run"] is False

        resp = await client.post("/api/notice-delivery/preset", headers=BEARER, json={"name": "x"})
        assert resp.status == 400

        resp = await client.post("/api/notice-delivery/revert", headers=BEARER, json={})
        assert (await resp.json())["preset"] == "performance"

    _serve(body)


def test_the_mesh_preset_route(home):
    async def body(client, mesh):
        mesh.create("team")
        resp = await client.get("/api/mesh/team/policy", headers=BEARER)
        data = await resp.json()
        assert data["delivery_preset"] == ds.PRESET_CUSTOM
        assert data["delivery_presets"] == ds.presets_view("mesh")

        resp = await client.post("/api/mesh/team/policy/preset", headers=BEARER,
                                 json={"name": "performance", "dry_run": True})
        data = await resp.json()
        assert data["dry_run"] is True and data["delivery_preset"] == ds.PRESET_CUSTOM
        assert [r["key"] for r in data["changes"]] == ["ack"]

        resp = await client.post("/api/mesh/team/policy/preset", headers=BEARER,
                                 json={"name": "performance"})
        data = await resp.json()
        assert resp.status == 200 and data["delivery_preset"] == "performance"

        resp = await client.get("/api/mesh/team", headers=BEARER)
        assert (await resp.json())["delivery_preset"] == "performance"

        resp = await client.post("/api/mesh/team/policy/revert", headers=BEARER, json={})
        assert (await resp.json())["delivery_preset"] == ds.PRESET_CUSTOM

        resp = await client.post("/api/mesh/team/policy/preset", headers=BEARER, json={"name": "x"})
        assert resp.status == 400

    _serve(body)


# --------------------------------------------------------------------- #
# claunch-trh9f.6.2: the mesh preset write checks what the page showed,
# and the notice CLI read normalizes once
# --------------------------------------------------------------------- #
def test_a_mesh_preset_write_refuses_a_stale_expect(home, tmp_path):
    from claude_launcher.daemon.mesh import PolicyConflict

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mm.create("team")
        shown = dict(mm.get("team").policy["delivery"])
        mm.set_policy("team", {"delivery": {"strategies": {"fyi": {"mode": "window", "window_secs": 60}}}})
        held = mm.get("team").policy["delivery"]
        with pytest.raises(PolicyConflict) as err:
            mm.apply_delivery_preset("team", "eco", expect=shown)
        assert err.value.current == ds.normalize_mesh_delivery(held)
        assert mm.get("team").policy["delivery"] == held           # nothing written
        assert len(mm.policy_history("team")) == 1                 # only set_policy's

        # A dry run is a read: expect does not stand in its way.
        dry = mm.apply_delivery_preset("team", "eco", dry_run=True, expect=shown)
        assert dry["dry_run"] is True

        done = mm.apply_delivery_preset("team", "eco", expect=held)
        assert done["preset"] == "eco"
        with pytest.raises(MeshError, match="bad expect"):
            mm.apply_delivery_preset("team", "performance", expect={"strategies": "x"})
        await mgr.shutdown_all()

    asyncio.run(run())


def test_the_mesh_preset_route_answers_409_on_a_stale_expect(home):
    async def body(client, mesh):
        mesh.create("team")
        resp = await client.get("/api/mesh/team/policy", headers=BEARER)
        stale = (await resp.json())["policy"]["delivery"]
        mesh.set_policy("team", {"delivery": {"strategies": {"fyi": {"mode": "window", "window_secs": 60}}}})

        resp = await client.post("/api/mesh/team/policy/preset", headers=BEARER,
                                 json={"name": "eco", "expect": stale})
        assert resp.status == 409
        data = await resp.json()
        assert data["conflict"] is True
        assert data["current"]["strategies"]["fyi"] == {"mode": "window", "window_secs": 60.0}
        assert ds.mesh_preset_of(mesh.get("team").policy["delivery"]) == ds.PRESET_CUSTOM

        resp = await client.get("/api/mesh/team/policy", headers=BEARER)
        fresh = (await resp.json())["policy"]["delivery"]
        resp = await client.post("/api/mesh/team/policy/preset", headers=BEARER,
                                 json={"name": "eco", "expect": fresh})
        assert resp.status == 200
        assert (await resp.json())["delivery_preset"] == "eco"

        resp = await client.post("/api/mesh/team/policy/preset", headers=BEARER,
                                 json={"name": "eco", "expect": "x"})
        assert resp.status == 400

    _serve(body)


def test_the_notice_cli_read_reports_an_unreadable_block(home, capsys):
    cfg = store.load()
    cfg.setdefault("daemon", {})["notice_delivery"] = {"kinds": "not a table"}
    store.save(cfg)
    code, out = _notice_cli(capsys)
    assert code == 1
    assert out.err.startswith("error: daemon.notice_delivery is unreadable:")
    assert out.out == ""


def test_the_notice_cli_read_prints_the_normalized_block(home, capsys):
    code, out = _notice_cli(capsys)
    assert code == 0
    assert "preset: performance" in out.err
    assert out.out.strip().startswith("{")
