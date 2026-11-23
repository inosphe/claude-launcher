"""improv-worker-v2's bookkeeping steps call forkable procedures (claunch-az237.1).

knowledge-recall, category-tag, category-refresh, knowledge-record and
glossary-draft are thin tasks: each declares ``calls: [<procedure>]`` and
``fork_calls: true``, the procedure declares ``forkable: true``, and what comes
back to the owning session is the procedure's return value alone. These tests
take the real nodes out of the canon and drive a call through the runtime on
the three paths a call can take: forked, inline (``mode: inline``) and the
engine's inline fallback when the fork cannot start.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

import claude_launcher
from claude_launcher.cflow2 import check, frontend, layers, runtime
from claude_launcher.cflow2.store import RunStore

V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2"
WORKER = V2 / "improv-worker-v2.yaml"

#: worker task -> (procedure, call arguments, callee task, callee report value)
CASES = {
    "category-tag": (
        "improv-category-v2",
        {"owner": "owner", "issue": "X-1", "goal": "g", "phase": "intake"},
        "tag",
        {"assigned": True, "path": "a/b", "draft_id": "wd-1", "note": "placed"}),
    "category-refresh": (
        "improv-category-v2",
        {"owner": "owner", "issue": "X-1", "goal": "g", "phase": "wrapup"},
        "refresh",
        {"assigned": False, "path": "a/b", "note": "unchanged"}),
    "knowledge-recall": (
        "improv-knowledge-recall-v2",
        {"owner": "owner", "issue": "X-1", "goal": "g"},
        "recall",
        {"records": [{"id": "k-1", "impact": "범위에서 v1을 뺀다"}], "note": "1건",
         "query": "bookkeeping"}),
    "knowledge-record": (
        "improv-knowledge-v2",
        {"owner": "owner", "issue": "X-1"},
        "record",
        {"draft_ids": ["wd-2"], "note": "decision 1건"}),
    "glossary-draft": (
        "improv-glossary-v2",
        {"owner": "owner", "issue": "X-1"},
        "draft",
        {"draft_ids": [], "note": "남길 용어 없음", "pending": 1}),
}


def _doc():
    return yaml.load(WORKER.read_text(encoding="utf-8"), Loader=frontend._Loader)


def test_the_five_tasks_are_thin_forkable_calls():
    worker = {n.label: n for n in layers.load("improv-worker-v2").nodes.values()}
    for label, (proc, _with, _task, _value) in CASES.items():
        node = worker[label]
        assert node.get("calls") == [proc], label
        assert node.get("fork_calls") is True, label
        callee = layers.load(proc)
        assert callee.meta.get("forkable") is True, proc
        assert not [f for f in check.check(callee) if f.level == "error"], proc
        # The caller reports what the callee returns, field for field.
        assert node.get("returns") == callee.returns, label
        prompt = node.props["prompt"]
        assert f"procedure: {proc}" in prompt, label
        assert "fork 세션 이름으로 바꾸지 않는다" in prompt, label
        # The thin task no longer carries the procedure's own steps.
        assert "knowledge_search" not in prompt.split("기록 본문이 더 필요할 때만")[0], label
        assert "category_tree" not in prompt, label


def test_the_opt_in_and_the_candidate_procedures_are_gone():
    """User decision d-default: forking is the bookkeeping steps' only mode
    (the engine falls back inline), so the bookkeeping_fork switch and the
    candidate-only procedures it gated are removed."""
    worker = layers.load("improv-worker-v2")
    assert "bookkeeping_fork" not in worker.meta["inputs"]
    labels = {n.label for n in worker.nodes.values()}
    assert not labels & {"category-plan", "category-refresh-plan", "knowledge-plan"}
    assert "bookkeeping_fork" not in WORKER.read_text(encoding="utf-8")
    for gone in ("improv-category-plan-v2", "improv-knowledge-plan-v2"):
        assert not (V2 / f"{gone}.yaml").exists(), gone


def test_the_procedures_write_only_outside_the_repository():
    """A forked copy stands in the owner's checkout; it must not touch the
    tree (user decision qa-d4b3e667). Recall only reads."""
    for proc in {c[0] for c in CASES.values()}:
        tasks = [n for n in layers.load(proc).nodes.values() if n.type == "task"]
        for task in tasks:
            assert set(task.get("effects") or []) <= {"fs.read", "board.write"}, (proc, task.label)
    [recall] = [n for n in layers.load("improv-knowledge-recall-v2").nodes.values()
                if n.type == "task"]
    assert recall.get("effects") == ["fs.read"]


def _start(tmp_path, monkeypatch, label):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)
    doc = _doc()
    flow = {
        "cflow": 2, "name": "bookkeeping-test", "fragments": doc["fragments"],
        "data": {"claim": {"issue": "X-1"}},
        "nodes": {label: doc["nodes"][label],
                  "intake": {"prompt": "goal", "returns": {"ok": {"goal": "str"}}}},
        "body": ["intake", label],
    }
    chart = frontend.compile_text(json.dumps(flow, ensure_ascii=False))
    kw = {"cwd": str(tmp_path), "scope": "owner", "now": 1.0}
    runtime.start(chart, caps={}, driver="owner", **kw)
    st = runtime.report("intake", "ok", {"goal": "g"}, **kw)
    assert st["tasks"][0]["label"] == label
    return kw


@pytest.mark.parametrize("mode", ["fork", "inline", "fallback"])
@pytest.mark.parametrize("label", list(CASES))
def test_only_the_return_value_comes_back_to_the_owner(tmp_path, monkeypatch, label, mode):
    proc, args, task, value = CASES[label]
    kw = _start(tmp_path, monkeypatch, label)
    out = runtime.call(proc, label, args, mode="inline" if mode == "inline" else "auto", **kw)
    rec = RunStore(kw["cwd"], kw["scope"]).load_state()["calls"][out["called"]["call"]]
    if mode == "inline":
        assert rec["mode"] == "inline"
    else:
        # Both declarations are there, so an auto call forks.
        assert rec["mode"] == "fork"
        if mode == "fork":
            runtime.call_forked(rec["id"], "owner-fork", **kw)
        else:
            runtime.call_fork_fallback(rec["id"], "harness cannot fork", **kw)
            rec = RunStore(kw["cwd"], kw["scope"]).load_state()["calls"][rec["id"]]
            assert rec["mode"] == "inline" and rec["fallback"]["cause"]
    subkw = {**kw, "scope": out["called"]["scope"]}
    child = runtime.status(tick=False, **subkw)
    # phase picks the category task: intake places, wrapup re-checks.
    assert [t["label"] for t in child["tasks"]] == [task]
    runtime.report(task, "ok", value, **subkw)
    parent = runtime.status(tick=False, **kw)
    [waiting] = parent["tasks"]
    assert waiting["label"] == label
    result = waiting["call_result"]
    assert result["outcome"] == "ok"
    returns = layers.load(proc).returns["ok"]
    # What reaches the owner is the procedure's return shape and nothing more.
    assert set(result["value"]) <= set(returns)
    assert {k: v for k, v in result["value"].items() if v is not None} == value
    st = runtime.report(label, "ok", result["value"], **kw)
    assert st["status"] == "done"


def test_a_fork_may_not_drive_the_owners_task(tmp_path, monkeypatch):
    """The copy drives the callee only; reporting the owner's task is refused
    through the real MCP dispatch."""
    proc, args, _task, _value = CASES["category-tag"]
    kw = _start(tmp_path, monkeypatch, "category-tag")
    out = runtime.call(proc, "category-tag", args, **kw)
    runtime.call_forked(out["called"]["call"], "owner-fork", **kw)
    from claude_launcher import mcp_server

    with monkeypatch.context() as child_env:
        child_env.setenv("CLAUNCH_SESSION", "owner-fork")
        reply = mcp_server.SERVER.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "flow_report", "arguments": {
                "cwd": kw["cwd"], "scope": "owner", "node": "category-tag",
                "value": {"assigned": False, "note": "not mine"}}}})
    assert reply["result"]["isError"] is True
    assert "owner-fork may not operate" in reply["result"]["content"][0]["text"]
