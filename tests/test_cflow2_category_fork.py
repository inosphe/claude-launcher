"""Run the canon's opt-in category dispatch and the real candidate procedure."""

import json
from pathlib import Path

import pytest
import yaml

import claude_launcher
from claude_launcher.cflow2 import check, frontend, inputs, layers, runtime
from claude_launcher.cflow2.store import RunStore

WORKER = Path(claude_launcher.__file__).parent / "workflows/v2/improv-worker-v2.yaml"


def _dispatches(tree):
    if isinstance(tree, dict):
        if "cond" in tree and any(
            arm.get("then") in (["category-plan"], ["category-refresh-plan"])
            for arm in tree["cond"]
        ):
            yield tree
        for value in tree.values():
            yield from _dispatches(value)
    elif isinstance(tree, list):
        for value in tree:
            yield from _dispatches(value)


def _start(tmp_path, monkeypatch, enabled):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)
    doc = yaml.load(WORKER.read_text(), Loader=frontend._Loader)
    dispatches = list(_dispatches(doc["procedures"]["worker-round"]["body"]))
    assert len(dispatches) == 2
    names = ["category-plan", "category-refresh-plan", "category-tag", "category-refresh"]
    flow = {
        "cflow": 2, "name": "category-test", "fragments": doc["fragments"],
        "inputs": {"bookkeeping_fork": doc["inputs"]["bookkeeping_fork"]},
        "data": {"claim": {"issue": "X-1"}},
        "nodes": {**{n: doc["nodes"][n] for n in names},
                  "intake": {"prompt": "goal", "returns": {"ok": {"goal": "str"}}}},
        "body": ["intake", dispatches[0], "category-tag", dispatches[1], "category-refresh"],
    }
    chart = frontend.compile_text(json.dumps(flow, ensure_ascii=False))
    values = {} if enabled is None else {"bookkeeping_fork": enabled}
    chart = inputs.apply(chart, inputs.check(chart.meta["inputs"], values))
    kw = {"cwd": str(tmp_path), "scope": "owner", "now": 1.0}
    st = runtime.start(chart, caps={}, driver="owner", **kw)
    st = runtime.report(st["tasks"][0]["instance"], "ok", {"goal": "test"}, **kw)
    return st, kw


def test_category_default_runs_the_existing_parent_tasks_without_a_call(tmp_path, monkeypatch):
    st, kw = _start(tmp_path, monkeypatch, None)
    assert st["tasks"][0]["label"] == "category-tag"
    st = runtime.report("category-tag", "ok", {"assigned": False, "note": "unchanged"}, **kw)
    assert st["tasks"][0]["label"] == "category-refresh"
    assert not RunStore(kw["cwd"], kw["scope"]).load_state().get("calls")


@pytest.mark.parametrize("mode", ["auto", "inline", "fallback"])
def test_category_candidate_returns_to_parent_before_apply(tmp_path, monkeypatch, mode):
    st, kw = _start(tmp_path, monkeypatch, True)
    assert st["tasks"][0]["label"] == "category-plan"
    out = runtime.call("improv-category-plan-v2", "category-plan", {
        "owner": "owner", "issue": "X-1", "goal": "test", "phase": "intake",
    }, mode="inline" if mode == "inline" else "auto", **kw)
    subkw = {**kw, "scope": out["called"]["scope"]}
    state = RunStore(kw["cwd"], kw["scope"]).load_state()
    rec = state["calls"][out["called"]["call"]]
    if mode == "auto":
        assert rec["mode"] == "fork"
        runtime.call_forked(rec["id"], "owner-fork", **kw)
        from claude_launcher import mcp_server

        # A real MCP dispatch must refuse the child driving its parent's task.
        with monkeypatch.context() as child_env:
            child_env.setenv("CLAUNCH_SESSION", "owner-fork")
            reply = mcp_server.SERVER.handle({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "flow_report", "arguments": {
                    "cwd": kw["cwd"], "scope": "owner", "node": "category-plan",
                    "value": {"candidate": {}, "note": "not mine"}}}})
            assert reply["result"]["isError"] is True
            assert "owner-fork may not operate" in reply["result"]["content"][0]["text"]
    elif mode == "fallback":
        runtime.call_fork_fallback(rec["id"], "harness cannot fork", **kw)
    candidate = {"owner": "owner", "issue": "X-1", "phase": "intake",
                 "workspace": "test", "payload": {"node_id": "existing"}, "evidence": []}
    child = runtime.status(tick=False, **subkw)
    assert child["tasks"][0]["label"] == "analyze"
    runtime.report("analyze", "ok", {"candidate": candidate, "note": "read only"}, **subkw)
    parent = runtime.status(tick=False, **kw)
    assert parent["tasks"][0]["call_result"]["value"]["candidate"] == candidate
    # The parent's apply task is still gated by the caller's own report.
    assert parent["tasks"][0]["label"] == "category-plan"
    st = runtime.report("category-plan", "ok", {"candidate": candidate, "note": "received"}, **kw)
    assert st["tasks"][0]["label"] == "category-tag"
    st = runtime.report("category-tag", "ok", {"assigned": False, "note": "unchanged"}, **kw)
    assert st["tasks"][0]["label"] == "category-refresh-plan"


def test_candidate_procedure_compiles_without_write_effects():
    chart = layers.load("improv-category-plan-v2")
    assert not [f for f in check.check(chart) if f.level == "error"]
    assert chart.meta["forkable"] is True
    tasks = [n for n in chart.nodes.values() if n.type == "task"]
    assert len(tasks) == 1 and tasks[0].get("effects") == ["fs.read"]
