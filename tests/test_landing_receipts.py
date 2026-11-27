"""Landing plans remain bound to the submitted attempt and owner transaction."""
import copy
import json

import pytest

from claude_launcher.cflow2 import frontend, landing_receipts as receipts, mcp, runtime
from claude_launcher.cflow2.store import RunStore
from claude_launcher.daemon import cflow2_web, landing_wait

T = 1_000_000.0
LEADER = """cflow: 2
name: leader
collections:
  landing:
    kind: queue
    key: issue
    item: {issue: str, tip: str, branch: str, requested_by: str, note: "str?"}
    status: {values: [requested, waiting, deferred, landed, rejected], initial: requested, settled: [landed, rejected]}
    access: {push: [child, driver], set: [driver], set.landed: [daemon]}
    env: {TARGET: master}
nodes:
  work: {prompt: work}
body: work
"""
WORKER = """cflow: 2
name: worker
body:
  id: await-landing
  choose:
    chooser: agent
    prompt: waiting
    options: {done: {then: []}}
"""


@pytest.fixture
def runs(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    lead, worker = tmp_path / "leader", tmp_path / "worker"
    for path, text, name in [(lead, LEADER, "lead"), (worker, WORKER, "worker")]:
        path.mkdir()
        runtime.start(frontend.compile_text(text), cwd=str(path), scope=name, caps={}, driver=name, now=T)
    cflow2_web._RAIL.clear()
    return lead, worker


def state(path, scope="lead"):
    return RunStore(str(path), scope).load_state()


def push(lead, issue="i1", tip="abc", token="submission", index=0):
    return runtime.collection_op("push", "landing", cwd=str(lead), scope="lead", now=T,
                                 principal="child", session="worker", tid=f"{token}:{index}",
                                 item={"issue": issue, "tip": tip, "branch": "feature", "requested_by": "worker"})


def ack(lead, rid=None, **changes):
    s = state(lead)
    rec = next(r for r in receipts.views(s) if rid is None or r["request_id"] == rid)
    update = {"request_id": rec["request_id"], "expected_revision": rec["revision"],
              "expected_tip": rec["tip"], "phase": "queued", "order_key": 1,
              "message": "현재 배치 처리 후 시작", "review_by": T + 600,
              "expected_start": {"earliest": T + 120, "latest": T + 300}, **changes}
    return runtime.landing_ack(cwd=str(lead), scope="lead", session="lead", now=T + 1,
                               owner_run=s["run_id"], updates=[update])


def route(lead, worker, issues=None):
    s = state(lead)
    rec = receipts.views(s)[0]
    value = {"owner": "lead", "owner_cwd": str(lead), "owner_scope": "lead",
             "owner_run": s["run_id"], "request_id": rec["request_id"], "worker": "worker",
             "tip": rec["tip"], "issues": issues or list(rec["rows"]), "supported": True}
    runtime.record_landing_route(cwd=str(worker), scope="worker",
                                  tid=state(worker, "worker")["run_id"] + "/submit", route=value)
    return value


def test_batch_push_and_replay_preserve_ack_and_one_position(runs):
    lead, worker = runs
    push(lead)
    push(lead, issue="i2", index=1)
    assert len(receipts.views(state(lead))) == 1
    ack(lead)
    before = state(lead)["landing_receipts"]
    push(lead)
    assert state(lead)["landing_receipts"] == before
    view = receipts.project(state(lead), route(lead, worker), T + 20)
    assert view["position"] == {"index": 1, "total": 1, "basis": "leader_plan", "provisional": False}
    assert view["issues"] == ["i1", "i2"]
    assert view["expected_start"]["latest"] == T + 300


def test_owner_change_new_tip_and_revision_conflicts(runs):
    lead, worker = runs
    push(lead)
    old = route(lead, worker)
    ack(lead)
    with pytest.raises(runtime.FlowError, match="revision conflict"):
        ack(lead, expected_revision=0)
    push(lead, tip="def", token="resubmit")
    assert receipts.project(state(lead), old, T + 20)["state"] == "unavailable"
    with pytest.raises(runtime.FlowError, match="superseded"):
        ack(lead, rid=None, request_id=old["request_id"])
    new = route(lead, worker)
    other = copy.deepcopy(state(lead)); other["run_id"] = "successor"
    assert receipts.project(other, new, T)["state"] == "owner-changed"


def test_ack_authority_and_daemon_landed_are_independent(runs, monkeypatch):
    lead, _ = runs
    push(lead)
    for principal, session in [("child", "worker"), ("driver", "worker"), ("peer", "lead")]:
        with pytest.raises(runtime.FlowError, match="only the landing owner"):
            runtime.landing_ack(cwd=str(lead), scope="lead", principal=principal, session=session)
    monkeypatch.setenv("CLAUNCH_SESSION", "worker")
    with pytest.raises(runtime.FlowError, match="driven by lead"):
        mcp.call_tool("flow_landing_ack", {"cwd": str(lead), "scope": "lead"})
    ack(lead)
    assert receipts.views(state(lead))[0]["queue_status"] == "requested"
    with pytest.raises(runtime.FlowError):
        runtime.collection_op("set", "landing", cwd=str(lead), scope="lead", now=T,
                              principal="driver", key="i1", fields={"status": "landed"})
    runtime.collection_op("set", "landing", cwd=str(lead), scope="lead", now=T,
                          principal="daemon", key="i1", fields={"status": "landed"})
    with pytest.raises(runtime.FlowError, match="settled"):
        ack(lead)


@pytest.mark.parametrize("change", [
    {"message": ""}, {"message": "x" * 241}, {"order_key": True}, {"order_key": -1},
    {"review_by": T}, {"review_by": float("nan")}, {"expected_tip": "old"},
    {"phase": "landed", "expected_start": None}, {"phase": "deferred", "expected_start": None},
    {"phase": "preview"}, {"expected_start": []}, {"unexpected": "field"},
    {"expected_start": {"earliest": T + 300, "latest": T + 120}},
    {"review_by": "2026-01-01T00:00:00"},
])
def test_invalid_ack_never_changes_state(runs, change):
    lead, _ = runs
    push(lead)
    before = state(lead)
    with pytest.raises(runtime.FlowError):
        ack(lead, **change)
    assert state(lead) == before


def test_atomic_reorder_validation_and_estimate_expiry(runs):
    lead, worker = runs
    push(lead)
    push(lead, issue="i2", token="another")
    first, second = receipts.views(state(lead))
    ack(lead, first["request_id"], order_key=2)
    ack(lead, second["request_id"], order_key=1)
    r = route(lead, worker)
    assert receipts.project(state(lead), r, T + 30)["position"]["index"] == 2
    late = receipts.project(state(lead), r, T + 301)
    assert late["freshness"] == "stale" and late["expected_start"] is None
    before = state(lead)
    update = {"request_id": first["request_id"], "expected_revision": 1, "expected_tip": "abc",
              "phase": "queued", "order_key": 0, "message": "순서 변경"}
    with pytest.raises(runtime.FlowError):
        runtime.landing_ack(cwd=str(lead), scope="lead", session="lead", now=T + 2,
                            owner_run=before["run_id"], updates=[update, {"request_id": "missing"}])
    assert state(lead) == before


def test_rail_refreshes_on_leader_change_without_worker_write(runs):
    lead, worker = runs
    push(lead)
    route(lead, worker)
    before = state(worker, "worker")
    rows = cflow2_web.rail_entries([("worker", str(worker))], now=T + 10)
    assert not rows["worker"]["gated"]
    assert rows["worker"]["landing_wait"]["state"] == "unacknowledged"
    ack(lead)
    rows = cflow2_web.rail_entries([("worker", str(worker))], now=T + 20)
    assert rows["worker"]["landing_wait"]["message"] == "현재 배치 처리 후 시작"
    assert state(worker, "worker") == before
    runtime.select("await-landing", "done", cwd=str(worker), scope="worker", reason="test", now=T + 21)
    assert "landing_wait" not in cflow2_web.rail_entries([("worker", str(worker))], now=T + 22)["worker"]


def test_owner_read_once_for_many_workers_and_partial_registration(runs, monkeypatch):
    lead, worker = runs
    push(lead)
    r = route(lead, worker, issues=["i1", "missing"])
    reads = []
    original = RunStore.load_state
    def load(st):
        reads.append(st.scope)
        return original(st)
    monkeypatch.setattr(RunStore, "load_state", load)
    rows = {"a": {"_landing_route": r}, "b": {"_landing_route": r}}
    landing_wait.enrich(rows, T + 10)
    assert len(reads) == 1
    assert rows["a"]["landing_wait"]["partial"]
    assert rows["a"]["landing_wait"]["position"] is None


def test_successor_adopts_pending_rows_but_clears_the_old_plan(runs):
    lead, worker = runs
    # Only a collection whose lifecycle explicitly inherits may adopt plans.
    chart = frontend.compile_text(LEADER.replace("    env: {TARGET: master}",
        "    lifecycle: {inherit: true}\n    env: {TARGET: master}"))
    runtime.start(chart, cwd=str(lead), scope="lead", caps={}, driver="lead", now=T, force=True)
    push(lead)
    original_route = route(lead, worker)
    ack(lead)
    runtime.report("work", cwd=str(lead), scope="lead", now=T + 2)
    runtime.start(chart, cwd=str(lead), scope="lead", caps={}, driver="lead", now=T + 3)
    current = state(lead)
    v = receipts.project(current, original_route, T + 4)
    assert current["run_id"] != original_route["owner_run"]
    assert v["state"] == "unacknowledged" and v["expected_start"] is None
    assert v["owner_run"] == current["run_id"]
    assert receipts.routed_request_id(current, "submission") == original_route["request_id"]
    replay = runtime.push_landing_batch(cwd=str(lead), scope="lead", session="worker",
        tid="submission", items=[{"issue": "i1", "tip": "abc", "branch": "feature", "requested_by": "worker"}],
        now=T + 4)
    assert replay[0]["applied"]["replay"]
    assert receipts.routed_request_id(state(lead), "submission") == original_route["request_id"]
    current = state(lead)
    with pytest.raises(runtime.FlowError, match="owner run changed"):
        runtime.landing_ack(cwd=str(lead), scope="lead", session="lead", now=T + 4,
                            owner_run=original_route["owner_run"], updates=[{
                                "request_id": v["request_id"], "expected_revision": v["revision"],
                                "expected_tip": v["tip"], "phase": "queued", "order_key": 1,
                                "message": "stale owner must not write",
                            }])
    assert state(lead) == current


def test_failed_trigger_stays_visible_after_the_pending_record_is_removed(runs):
    _, worker = runs
    text = """cflow: 2
name: worker
nodes:
  submit:
    prompt: submit
    triggers: [{do: enqueue-landing, at: leave}]
body:
  - submit
  - id: await-landing
    choose:
      chooser: agent
      prompt: waiting
      options: {done: {then: []}}
"""
    runtime.start(frontend.compile_text(text), cwd=str(worker), scope="worker",
                  caps={}, driver="worker", now=T, force=True)
    runtime.report("submit", cwd=str(worker), scope="worker", now=T + 1)
    pending = state(worker, "worker")["triggers"][0]
    assert runtime.complete_trigger(str(worker), "worker", pending["id"], False, "no landing owner")
    rows = cflow2_web.rail_entries([("worker", str(worker))], now=T + 2)
    assert not state(worker, "worker")["triggers"]
    assert rows["worker"]["landing_wait"] == {"state": "failed", "message": "no landing owner"}


def test_batch_preserves_partial_success_and_ignores_replay(runs):
    lead, _ = runs
    valid = {"issue": "i1", "tip": "abc", "branch": "feature", "requested_by": "worker"}
    invalid = {**valid, "issue": "i2", "tip": 42}
    result = runtime.push_landing_batch(cwd=str(lead), scope="lead", session="worker",
                                        tid="batch", items=[valid, invalid], now=T)
    assert "applied" in result[0] and "error" in result[1]
    assert [r["issue"] for r in state(lead)["collections"]["landing"]["items"]] == ["i1"]
    assert len(receipts.views(state(lead))) == 1
    assert not receipts.views(state(lead))[0]["complete"]
    with pytest.raises(runtime.FlowError, match="incomplete"):
        ack(lead)
    before = state(lead)["landing_receipts"]
    result = runtime.push_landing_batch(cwd=str(lead), scope="lead", session="worker",
                                        tid="batch", items=[valid, invalid], now=T + 2)
    assert result[0]["applied"]["replay"]
    assert state(lead)["landing_receipts"] == before


def test_generic_await_in_another_workflow_does_not_show_landing_progress(runs):
    _, worker = runs
    chart = frontend.compile_text(WORKER.replace("await-landing", "await"))
    runtime.start(chart, cwd=str(worker), scope="worker", caps={}, driver="worker", now=T, force=True)
    rows = cflow2_web.rail_entries([("worker", str(worker))], now=T + 1)
    assert "landing_wait" not in rows["worker"]


def test_person_endpoint_authentication_validation_and_conflict(runs):
    import asyncio
    import time

    from aiohttp.test_utils import TestClient, TestServer
    from claude_launcher.daemon import api
    from claude_launcher.daemon.manager import SessionManager

    lead, _ = runs
    push(lead)
    before = state(lead)

    async def exercise():
        manager = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=True)
        app = api.build_app(manager, "test-token", started_at=time.monotonic())
        async with TestClient(TestServer(app)) as client:
            body = {"cwd": str(lead), "scope": "lead"}
            resp = await client.post("/api/cflow2/landing-ack", json=body)
            assert resp.status == 401
            headers = {"Authorization": "Bearer test-token"}
            resp = await client.post("/api/cflow2/landing-ack", json=body, headers=headers)
            assert resp.status == 200
            data = await resp.json()
            assert data["owner_run"] == before["run_id"]
            assert len(data["landing_receipts"]) == 1
            resp = await client.post("/api/cflow2/landing-ack", json={**body,
                "owner_run": "old-owner", "updates": [{}]}, headers=headers)
            assert resp.status == 400
            resp = await client.post("/api/cflow2/landing-ack", json={**body,
                "scope": "../../invalid"}, headers=headers)
            assert resp.status == 400

    asyncio.run(exercise())
    assert state(lead) == before


def test_processing_precedes_queued_and_deferred_requests_leave_the_denominator(runs):
    lead, worker = runs
    push(lead)
    push(lead, issue="i2", token="another")
    first, second = receipts.views(state(lead))
    ack(lead, first["request_id"], phase="preview", order_key=9, expected_start=None)
    ack(lead, second["request_id"], order_key=1)
    r = route(lead, worker)
    view = receipts.project(state(lead), r, T + 20)
    assert view["position"]["index"] == 1 and view["position"]["total"] == 2
    assert view["state"] == "preview" and view["expected_start"] is None
    runtime.collection_op("set", "landing", cwd=str(lead), scope="lead", now=T + 21,
                          principal="driver", key="i1", fields={"status": "deferred", "note": "회귀 검증 대기"})
    pending = receipts.project(state(lead), r, T + 21)
    assert pending["message"] == "회귀 검증 대기" and pending["expected_start"] is None
    ack(lead, first["request_id"], phase="deferred", expected_start=None)
    view = receipts.project(state(lead), r, T + 22)
    assert view["position"] is None and view["state"] == "deferred"
    second_route = {**r, "request_id": second["request_id"], "issues": ["i2"]}
    assert receipts.project(state(lead), second_route, T + 22)["position"]["total"] == 1
    runtime.collection_op("set", "landing", cwd=str(lead), scope="lead", now=T + 23,
                          principal="driver", key="i1", fields={"status": "requested"})
    resumed = receipts.project(state(lead), r, T + 24)
    assert resumed["state"] == "unacknowledged" and resumed["expected_start"] is None
    assert resumed["position"]["provisional"] and resumed["position"]["basis"] == "registration"


def test_same_tip_resubmission_hides_the_previous_plan_before_routing(runs):
    lead, worker = runs
    text = """cflow: 2
name: worker
nodes:
  submit:
    prompt: submit
    triggers: [{do: enqueue-landing, at: leave}]
body:
  loop:
    max: 3
    while: "true"
    do:
      - submit
      - id: await-landing
        choose:
          chooser: agent
          prompt: waiting
          options: {resubmit: {then: []}}
"""
    chart = frontend.compile_text(text)
    runtime.start(chart, cwd=str(worker), scope="worker", caps={}, driver="worker", now=T, force=True)
    runtime.report("submit", cwd=str(worker), scope="worker", now=T + 1)
    first = state(worker, "worker")["triggers"][0]
    first_id = first["run"] + "/" + first["id"]
    push(lead)
    owner = state(lead)
    rec = receipts.views(owner)[0]
    r = {"owner": "lead", "owner_cwd": str(lead), "owner_scope": "lead",
         "owner_run": owner["run_id"], "request_id": rec["request_id"], "worker": "worker",
         "tip": "abc", "issues": ["i1"], "supported": True}
    runtime.record_landing_route(cwd=str(worker), scope="worker", tid=first_id, route=r)
    ack(lead)
    assert cflow2_web.rail_entries([("worker", str(worker))], now=T + 2)["worker"]["landing_wait"]["state"] == "queued"
    runtime.select("await-landing", "resubmit", cwd=str(worker), scope="worker", now=T + 3)
    runtime.report("submit", cwd=str(worker), scope="worker", now=T + 4)
    current = state(worker, "worker")
    assert current["landing_request_trigger"] != first_id
    # Tip, run, and round remain identical; the submission marker distinguishes them.
    assert current["landing_request"]["tip"] == "abc"
    assert landing_wait.worker_route(current, chart) == {"pending": True}
    with pytest.raises(runtime.FlowError, match="superseded"):
        runtime.record_landing_route(cwd=str(worker), scope="worker", tid=first_id, route=r)
    runtime.complete_trigger(str(worker), "worker", first["id"], False, "older failure")
    assert "failure" not in state(worker, "worker")["landing_request"]
    view = cflow2_web.rail_entries([("worker", str(worker))], now=T + 5)["worker"]["landing_wait"]
    assert view["state"] == "routing" and "expected_start" not in view


def test_route_checkpoint_can_follow_completion_but_rejects_another_run(runs):
    lead, worker = runs
    push(lead)
    runtime.select("await-landing", "done", cwd=str(worker), scope="worker", reason="finish", now=T + 2)
    assert state(worker, "worker")["status"] == "done"
    value = route(lead, worker)
    before = state(worker, "worker")
    assert before["landing_request"]["tip"] == "abc" and before["status"] == "done"
    with pytest.raises(runtime.FlowError, match="another worker run"):
        runtime.record_landing_route(cwd=str(worker), scope="worker", tid="previous-run/submit", route=value)
    assert state(worker, "worker") == before


# -- write replies are receipts (claunch-trh9f.13) ----------------------------

def _drive(lead, monkeypatch, name, **args):
    monkeypatch.setenv("CLAUNCH_SESSION", "lead")
    return mcp.call_tool(name, dict(args, cwd=str(lead), scope="lead"))


def test_a_collection_write_answers_with_the_changed_row_and_counts(runs, monkeypatch):
    lead, _ = runs
    for i in range(19):
        push(lead, issue=f"i{i:02d}", token=f"t{i}")
    out = _drive(lead, monkeypatch, "flow_collection", action="set", collection="landing",
                 key="i03", fields={"status": "waiting"})
    assert out["collection"]["row"]["issue"] == "i03" and out["collection"]["row"]["status"] == "waiting"
    assert out["collection"]["count"] == 19
    assert out["collection"]["statuses"] == {"requested": 18, "waiting": 1}
    assert out["applied"] and "landing_receipts" not in out and "collections" not in out
    assert len(json.dumps(out)) < 3000
    # the whole state is one read away, in either form
    listed = _drive(lead, monkeypatch, "flow_collection", action="list")
    assert len(listed["collections"]["landing"]["items"]) == 19
    assert len(listed["landing_receipts"]) == 19
    full = _drive(lead, monkeypatch, "flow_collection", action="set", collection="landing",
                  key="i04", fields={"status": "waiting"}, full=True)
    assert len(full["collections"]["landing"]["items"]) == 19 and len(full["landing_receipts"]) == 19


def test_a_push_receipt_carries_the_pushed_row_and_a_remove_none(runs, monkeypatch):
    lead, _ = runs
    out = _drive(lead, monkeypatch, "flow_collection", action="push", collection="landing",
                 item={"issue": "i1", "tip": "abc", "branch": "b", "requested_by": "w"})
    assert out["collection"]["row"]["issue"] == "i1"
    gone = _drive(lead, monkeypatch, "flow_collection", action="remove", collection="landing", key="i1")
    assert gone["collection"]["count"] == 0 and "row" not in gone["collection"]
