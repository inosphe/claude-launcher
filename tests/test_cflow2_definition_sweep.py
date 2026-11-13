"""The definition-update check on the daemon's surfaces (claunch-f1og0).

The sweep runs once per daemon start, over the sessions that can still act on
its answer (running, hold, paused) and only those whose slot holds a live run.
Never a poll: a workflow definition rarely changes, and reading every live
run's chart on a clock costs a compile per run per tick for a fact that is
almost always "nothing changed".

The verdict reaches the session header through the rail row and the run page,
and a person applies it through ``POST /api/cflow2/definition-update``.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from claude_launcher.cflow2 import layers, runtime
from claude_launcher.cflow2.store import RunStore
from claude_launcher.daemon import api as api_mod
from claude_launcher.daemon import cflow2_definition, cflow2_web
from claude_launcher.daemon.manager import SessionManager

T0 = 1_000_000.0

BASE = """\
cflow: 2
name: live
nodes:
  one: {prompt: ONE}
  two: {prompt: TWO}
body:
  seq: [one, two]
"""

EDITED = """\
cflow: 2
name: live
nodes:
  one: {prompt: ONE}
  gate: {prompt: GATE, ask: {prompt: "allow"}}
  two: {prompt: TWO}
body:
  seq: [one, gate, two]
"""


@pytest.fixture(autouse=True)
def _clean():
    cflow2_definition.clear()
    yield
    cflow2_definition.clear()


def _project(tmp_path, monkeypatch, src=BASE):
    d = tmp_path / "proj"
    v2 = d / ".claunch" / "workflows" / "v2"
    v2.mkdir(parents=True)
    (v2 / "live.yaml").write_text(src, encoding="utf-8")
    monkeypatch.setattr(layers, "package_dir", lambda: tmp_path / "no-package-v2")
    monkeypatch.setattr(cflow2_web, "_LISTS", {})
    monkeypatch.setattr(cflow2_web, "_DEFS", {})
    monkeypatch.setattr(api_mod, "_WORKFLOW_LISTS", {})
    monkeypatch.setattr(api_mod, "_WORKFLOW_BASES", {})
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    return d


def _live_run(cwd, scope="s1"):
    chart = layers.load("live", str(cwd))
    st = runtime.start(chart, cwd=str(cwd), scope=scope, caps={}, now=T0)
    inst = [t["instance"] for t in st["tasks"] if t["label"] == "one"][0]
    runtime.report(inst, "ok", None, cwd=str(cwd), scope=scope, now=T0)
    return RunStore(str(cwd), scope)


def _fake_session(name, cwd, category):
    """A session record with only what the sweep reads."""
    sess = SimpleNamespace(
        sdef=SimpleNamespace(name=name, cwd=str(cwd)),
        exited=category != "running",
        status=lambda: "idle",
        archived_at="2026-01-01T00:00:00Z" if category == "archived" else None,
        held_at="h" if category == "hold" else None,
        paused_at="p" if category == "paused" else None,
        delayed_at=None,
        failed_at="f" if category == "failed" else None,
    )
    return sess


# -- the sweep --------------------------------------------------------------


def test_the_sweep_reports_a_live_run_whose_definition_moved(tmp_path, monkeypatch):
    d = _project(tmp_path, monkeypatch)
    _live_run(d)
    (d / ".claunch" / "workflows" / "v2" / "live.yaml").write_text(EDITED, encoding="utf-8")
    mgr = SimpleNamespace(list=lambda: [_fake_session("s1", d, "running")])
    out = cflow2_definition.sweep(mgr)
    assert [r["session"] for r in out["needs_update"]] == ["s1"]
    assert out["needs_update"][0]["state"] == "differs"
    assert cflow2_definition.verdict(str(d), "s1@main")["state"] == "differs"


def test_the_sweep_skips_sessions_a_person_cannot_resume(tmp_path, monkeypatch):
    """killed / failed / archived runs will not move again; a definition
    update offered on them is a button that changes nothing."""
    d = _project(tmp_path, monkeypatch)
    _live_run(d)
    (d / ".claunch" / "workflows" / "v2" / "live.yaml").write_text(EDITED, encoding="utf-8")
    mgr = SimpleNamespace(list=lambda: [
        _fake_session("s1", d, "killed"),
        _fake_session("s2", d, "failed"),
        _fake_session("s3", d, "archived"),
    ])
    out = cflow2_definition.sweep(mgr)
    assert out["needs_update"] == [] and out["eligible"] == 0


def test_the_sweep_includes_hold_and_paused(tmp_path, monkeypatch):
    d = _project(tmp_path, monkeypatch)
    _live_run(d, scope="s1")
    _live_run(d, scope="s2")
    (d / ".claunch" / "workflows" / "v2" / "live.yaml").write_text(EDITED, encoding="utf-8")
    mgr = SimpleNamespace(list=lambda: [
        _fake_session("s1", d, "hold"),
        _fake_session("s2", d, "paused"),
    ])
    out = cflow2_definition.sweep(mgr)
    assert sorted(r["session"] for r in out["needs_update"]) == ["s1", "s2"]


def test_the_sweep_skips_a_session_whose_run_already_finished(tmp_path, monkeypatch):
    d = _project(tmp_path, monkeypatch)
    st = _live_run(d)
    st.do = None
    # finish the run: report the last task
    state = st.load_state()
    live = [v for v in state["inst"].values() if v.get("await")]
    if live:
        runtime.report(live[0]["id"], "ok", None, cwd=str(d), scope="s1", now=T0)
    (d / ".claunch" / "workflows" / "v2" / "live.yaml").write_text(EDITED, encoding="utf-8")
    mgr = SimpleNamespace(list=lambda: [_fake_session("s1", d, "running")])
    assert st.load_state()["status"] not in runtime.LIVE_STATUSES
    assert cflow2_definition.sweep(mgr)["needs_update"] == []


def test_the_sweep_reports_unchanged_separately(tmp_path, monkeypatch):
    d = _project(tmp_path, monkeypatch)
    _live_run(d)
    mgr = SimpleNamespace(list=lambda: [_fake_session("s1", d, "running")])
    out = cflow2_definition.sweep(mgr)
    assert out["unchanged"] == 1 and out["needs_update"] == []


# -- the header's field -----------------------------------------------------


def test_the_rail_row_carries_the_verdict_and_nothing_after_an_update(tmp_path, monkeypatch):
    d = _project(tmp_path, monkeypatch)
    _live_run(d)
    (d / ".claunch" / "workflows" / "v2" / "live.yaml").write_text(EDITED, encoding="utf-8")
    mgr = SimpleNamespace(list=lambda: [_fake_session("s1", d, "running")])
    cflow2_definition.sweep(mgr)
    row = cflow2_web.rail_entry(str(d), "s1")
    assert row["definition_update"]["state"] == "differs"
    assert row["definition_update"]["workflow"] == "live"


def test_the_rail_row_says_unmeasured_for_a_slot_the_sweep_did_not_read(tmp_path, monkeypatch):
    """No verdict is not "no update": a slot nobody measured must not claim
    the definition is current, so the header shows nothing rather than a
    green light nobody earned."""
    d = _project(tmp_path, monkeypatch)
    _live_run(d)
    (d / ".claunch" / "workflows" / "v2" / "live.yaml").write_text(EDITED, encoding="utf-8")
    row = cflow2_web.rail_entry(str(d), "s1")
    assert row["definition_update"]["state"] == "unmeasured"


def test_a_bare_session_name_and_the_qualified_scope_share_one_verdict(tmp_path, monkeypatch):
    """A slot's verdict is keyed by the run layer's scope, not by whatever
    spelling the caller used.

    The sweep and the rail pass ``st.scope`` (``s1@main``); the update
    endpoint passes the body's scope, which a page may send as the bare
    session name (``s1``). Keyed raw, those are two entries -- the endpoint's
    ``forget`` would leave the sweep's stale verdict standing, and the
    re-check it returns would be invisible to every later rail read.
    """
    d = _project(tmp_path, monkeypatch)
    _live_run(d)
    (d / ".claunch" / "workflows" / "v2" / "live.yaml").write_text(EDITED, encoding="utf-8")
    mgr = SimpleNamespace(list=lambda: [_fake_session("s1", d, "running")])
    cflow2_definition.sweep(mgr)

    assert cflow2_definition.verdict(str(d), "s1@main")["state"] == "differs"
    assert cflow2_definition.verdict(str(d), "s1")["state"] == "differs"

    cflow2_definition.forget(str(d), "s1")
    assert cflow2_definition.verdict(str(d), "s1@main") is None
    assert cflow2_definition.verdict(str(d), "s1") is None


def test_a_finished_run_shows_nothing_in_the_header(tmp_path, monkeypatch):
    d = _project(tmp_path, monkeypatch)
    st = _live_run(d)
    live = [v for v in st.load_state()["inst"].values() if v.get("await")]
    for rec in live:
        runtime.report(rec["id"], "ok", None, cwd=str(d), scope="s1", now=T0)
    view = cflow2_web.definition_update_view(str(d), "s1")
    assert view["state"] == "none"


# -- the endpoints ----------------------------------------------------------


def _http(fn):
    from aiohttp.test_utils import TestClient, TestServer

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=True)
        app = api_mod.build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            return await fn(client, {"Authorization": "Bearer sekrit"})
        finally:
            await client.close()

    return asyncio.run(run())


def test_the_check_endpoint_reports_the_verdict_read_only(tmp_path, monkeypatch):
    d = _project(tmp_path, monkeypatch)
    st = _live_run(d)
    before = st.load_state()
    (d / ".claunch" / "workflows" / "v2" / "live.yaml").write_text(EDITED, encoding="utf-8")

    async def go(client, headers):
        url = f"/api/cflow2/definition-check?cwd={d}&scope=s1"
        resp = await client.get(url, headers=headers)
        assert resp.status == 200, await resp.text()
        return await resp.json()

    got = _http(go)
    assert got["state"] == "differs"
    assert st.load_state() == before          # nothing was written


def test_the_update_endpoint_applies_and_clears_the_verdict(tmp_path, monkeypatch):
    d = _project(tmp_path, monkeypatch)
    _live_run(d)
    (d / ".claunch" / "workflows" / "v2" / "live.yaml").write_text(EDITED, encoding="utf-8")
    mgr = SimpleNamespace(list=lambda: [_fake_session("s1", d, "running")])
    cflow2_definition.sweep(mgr)
    assert cflow2_definition.verdict(str(d), "s1@main")["state"] == "differs"

    async def go(client, headers):
        resp = await client.post("/api/cflow2/definition-update", headers=headers,
                                 json={"cwd": str(d), "scope": "s1"})
        assert resp.status == 200, await resp.text()
        return await resp.json()

    got = _http(go)
    assert got["applied"] is True
    assert "gate" in RunStore(str(d), "s1").load_chart().nodes
    assert got["definition_update"]["state"] == "same"


def test_the_update_endpoint_refuses_a_mismatch_with_its_frames(tmp_path, monkeypatch):
    d = _project(tmp_path, monkeypatch)
    _live_run(d)
    (d / ".claunch" / "workflows" / "v2" / "live.yaml").write_text(
        BASE.replace("two: {prompt: TWO}", "third: {prompt: TWO}").replace(
            "seq: [one, two]", "seq: [one, third]"), encoding="utf-8")

    async def go(client, headers):
        resp = await client.post("/api/cflow2/definition-update", headers=headers,
                                 json={"cwd": str(d), "scope": "s1"})
        return resp.status, await resp.text()

    status, text = _http(go)
    assert status == 409
    assert "definition update refused" in text and "two" in text
    assert "third" not in RunStore(str(d), "s1").load_chart().nodes


# -- the startup glue -------------------------------------------------------


def test_start_sweep_waits_for_the_fleet_restore_before_reading_it(tmp_path, monkeypatch):
    """The handler must not measure an empty manager.

    ``on_startup`` handlers run BEFORE ``__main__`` restores the fleet, so a
    sweep that did not wait would see no sessions and report nothing -- and
    because the verdict is memory-only, "reported nothing" is indistinguishable
    from "nothing to report". ``sim_api.start_sweep`` waits the same way for
    the same reason (claunch-qg3x9, claunch-esmr3).
    """
    d = _project(tmp_path, monkeypatch)
    _live_run(d)
    (d / ".claunch" / "workflows" / "v2" / "live.yaml").write_text(EDITED, encoding="utf-8")
    boot = {"phase": "restoring"}
    manager = SimpleNamespace(list=lambda: [_fake_session("s1", d, "running")])
    app = {"boot": boot, "manager": manager}

    async def go():
        monkeypatch.setattr(cflow2_definition, "BOOT_WAIT_S", 10.0)
        await cflow2_definition.start_sweep(app)
        task = app["cflow2_definition_sweep"]
        await asyncio.sleep(0.5)
        # Still restoring: the rule must not have run yet.
        assert cflow2_definition.verdict(str(d), "s1@main") is None
        boot["phase"] = "ready"
        await asyncio.wait_for(task, timeout=10)

    asyncio.run(go())
    assert cflow2_definition.verdict(str(d), "s1@main")["state"] == "differs"


def test_start_sweep_gives_up_instead_of_waiting_forever(tmp_path, monkeypatch):
    """A restore that never reports ready costs one skipped sweep, not the
    startup path: the task returns and leaves no verdict."""
    d = _project(tmp_path, monkeypatch)
    _live_run(d)
    manager = SimpleNamespace(list=lambda: [_fake_session("s1", d, "running")])
    app = {"boot": {"phase": "restoring"}, "manager": manager}

    async def go():
        monkeypatch.setattr(cflow2_definition, "BOOT_WAIT_S", 0.3)
        await cflow2_definition.start_sweep(app)
        await asyncio.wait_for(app["cflow2_definition_sweep"], timeout=10)

    asyncio.run(go())
    assert cflow2_definition.verdict(str(d), "s1@main") is None


# -- the verdict goes stale when a round starts (claunch-wlk4s) -------------
#
# `start_next_round` reloads the definition by name, so the NEXT round runs
# whatever the layers resolve now -- while the sweep's verdict, measured
# against the previous round's snapshot, still says `differs`. The card then
# keeps saying "press to apply" for a run that already has it, and the press
# answers "already runs this definition". The fix drops the cached verdict at
# that one boundary.
#
# The other round boundary does NOT reload: a `rounds: true` loop iterates
# over the SAME chart (`runtime._loop_iterate`), so its verdict stays true and
# must stay cached -- forgetting it there would hide a real pending update.
# Both halves are pinned here, because "forget on every round" is the wrong
# fix that a one-sided test would accept.

RECUR = """\
cflow: 2
name: recur
recur: {auto: true}
nodes:
  one: {prompt: ONE}
body:
  one
"""


def _recur_run(cwd, scope="s1"):
    """A live `recur: auto` run that has finished its only round, so the
    clock's next tick starts round 2."""
    chart = layers.load("recur", str(cwd))
    st = runtime.start(chart, cwd=str(cwd), scope=scope, caps={}, now=T0)
    runtime.report(st["tasks"][0]["instance"], "ok", None,
                   cwd=str(cwd), scope=scope, now=T0)
    return st


def _recur_project(tmp_path, monkeypatch):
    d = _project(tmp_path, monkeypatch, src=RECUR)
    (d / ".claunch" / "workflows" / "v2" / "recur.yaml").write_text(RECUR, encoding="utf-8")
    return d


def test_a_reloaded_round_forgets_the_stale_verdict(tmp_path, monkeypatch):
    d = _recur_project(tmp_path, monkeypatch)
    _recur_run(d)
    # The definition moved on disk: the sweep measures `differs` and the header
    # now offers the press.
    (d / ".claunch" / "workflows" / "v2" / "recur.yaml").write_text(
        RECUR.replace("{prompt: ONE}", "{prompt: ONE, ask: {prompt: go}}"),
        encoding="utf-8")
    cflow2_definition.check(str(d), "s1")
    assert cflow2_definition.verdict(str(d), "s1")["state"] == "differs"

    started = runtime.start_next_round(str(d), "s1", T0 + 1000)
    assert started and started["round"] == 2, started
    assert cflow2_definition.verdict(str(d), "s1") is None, (
        "the new round already runs the reloaded definition; the cached verdict "
        "would offer a press that can only answer 'already runs this definition'")
    # What every surface draws: no verdict -> `unmeasured` -> nothing drawn.
    assert cflow2_web.definition_update_view(str(d), "s1")["state"] == "unmeasured"


def test_a_round_that_fell_back_to_the_snapshot_keeps_the_verdict(tmp_path, monkeypatch):
    """`reloaded` false means the definition could not be read and the run kept
    its snapshot -- the verdict measured against that snapshot is still true,
    so it must survive. Forgetting it here would hide a real pending update."""
    d = _recur_project(tmp_path, monkeypatch)
    _recur_run(d)
    (d / ".claunch" / "workflows" / "v2" / "recur.yaml").write_text(
        RECUR.replace("{prompt: ONE}", "{prompt: ONE, ask: {prompt: go}}"),
        encoding="utf-8")
    cflow2_definition.check(str(d), "s1")
    assert cflow2_definition.verdict(str(d), "s1")["state"] == "differs"
    # Force the fallback: every ref fails to load, so the snapshot is used.
    real = runtime._next_round_chart

    def snapshot_only(store, state):
        return real(store, {**state, "workflow": "no-such-workflow", "source": ""})
    monkeypatch.setattr(runtime, "_next_round_chart", snapshot_only)
    started = runtime.start_next_round(str(d), "s1", T0 + 1000)
    assert started and started["round"] == 2, started
    assert cflow2_definition.verdict(str(d), "s1")["state"] == "differs", (
        "a round that never reloaded did not change the definition under the run")


def test_a_rounds_loop_iteration_keeps_the_verdict(tmp_path, monkeypatch):
    """`rounds: true` counts rounds as LOOP ITERATIONS over one chart: nothing
    is reloaded, so the verdict stays true and must stay cached. Forgetting it
    here would hide a pending update the run genuinely still needs."""
    rounds = """\
cflow: 2
name: live
nodes:
  one: {prompt: ONE}
body:
  loop: {while: "true", max: 3, do: one, rounds: true}
"""
    moved = rounds.replace("{prompt: ONE}", "{prompt: ONE, ask: {prompt: go}}")
    d = _project(tmp_path, monkeypatch, src=rounds)
    chart = layers.load("live", str(d))
    st = runtime.start(chart, cwd=str(d), scope="s1", caps={}, now=T0)
    runtime.report(st["tasks"][0]["instance"], "ok", None,
                   cwd=str(d), scope="s1", now=T0)
    (d / ".claunch" / "workflows" / "v2" / "live.yaml").write_text(moved, encoding="utf-8")
    cflow2_definition.check(str(d), "s1")
    assert cflow2_definition.verdict(str(d), "s1")["state"] == "differs"
    # The loop's next iteration is round 2 of the same, unchanged chart.
    st2 = runtime.report("one", "ok", None, cwd=str(d), scope="s1", now=T0)
    assert st2["round_now"] and st2["round_now"] > 1, st2  # a later round
    assert cflow2_definition.verdict(str(d), "s1")["state"] == "differs", (
        "a rounds loop keeps its chart, so the pending update is still pending")
