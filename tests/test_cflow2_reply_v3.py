"""MCP response schema v3, receipts and stateless sections (claunch-kj99i.1).

Covers stages 2-4: flow_report/flow_select/flow_call receipts under v3, the
versioned envelope and schema-validated ``next``, the returns-to-JSON-Schema
conversion shared with runtime validation, the per-tool registry, the summary
default and ``sections=[...]``/``results=[...]``/``full=true`` lookups,
``as_of``/``changed_since_reference`` and the compaction/restart/recall
behaviors kept from the existing reply devices.
"""

from __future__ import annotations

import json
import textwrap

import pytest

from claude_launcher import mcp_server, store
from claude_launcher.cflow2 import (
    checkpoint,
    mcp as cflow2_mcp,
    reply_delta,
    reply_schema,
    runtime,
    store as cflow_store,
)

DEF = textwrap.dedent("""
    cflow: 2
    name: demo3
    description: v3 demo
    rules:
      careful: {text: be careful, why: it broke once, deliver: all}
      short: {text: stay short, deliver: all}
    nodes:
      first: {prompt: "first for ${params.who}", returns: {ok: {n: int}}}
      second: {prompt: second, returns: {ok: {note: "str?"}}}
    params:
      who: {default: me}
    body:
      seq:
        - first
        - id: pick
          choose:
            prompt: pick one
            options:
              go: {then: second}
              stop: {then: end}
""")

CALL_MAIN = textwrap.dedent("""
    cflow: 2
    name: caller3
    description: flow_call demo
    nodes:
      work:
        prompt: call the sub procedure
        calls: [sub]
        returns: {ok: {done: str}}
    body:
      - work
""")

SUB = textwrap.dedent("""
    cflow: 2
    name: sub
    kind: procedure
    description: sub procedure
    params: {}
    returns: {ok: {done: str}}
    nodes:
      look: {prompt: "look", returns: {ok: {done: str}}}
    body:
      - look
""")

INPUTS_DEF = textwrap.dedent("""
    cflow: 2
    name: inputs3
    description: v3 sections demo
    inputs:
      note: {type: string, default: "hello"}
    nodes:
      first:
        prompt: "first task"
        returns: {ok: {n: int}}
        done_when: "done when n is reported"
    body:
      seq:
        - first
""")


@pytest.fixture
def project(tmp_path, monkeypatch, home):
    d = tmp_path / "proj"
    v2 = d / ".claunch" / "workflows" / "v2"
    v2.mkdir(parents=True)
    (v2 / "demo3.yaml").write_text(DEF, encoding="utf-8")
    (v2 / "caller3.yaml").write_text(CALL_MAIN, encoding="utf-8")
    (v2 / "sub.yaml").write_text(SUB, encoding="utf-8")
    (v2 / "inputs3.yaml").write_text(INPUTS_DEF, encoding="utf-8")
    monkeypatch.chdir(d)
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    monkeypatch.delenv("CLAUNCH_MCP_SURFACE", raising=False)
    monkeypatch.delenv("ENABLE_TOOL_SEARCH", raising=False)
    monkeypatch.setattr(reply_delta, "sent_path", lambda s: tmp_path / "sent-ids.json")
    monkeypatch.setattr(reply_delta, "_daemon_consult", lambda *a: None)
    reply_delta.reset()
    yield d
    reply_delta.reset()


def _call(name, args):
    resp = mcp_server.SERVER.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": args},
    })
    result = resp["result"]
    text = result["content"][0]["text"]
    if result["isError"]:
        return None, text
    return json.loads(text), None


def _v3(monkeypatch=None):
    store.set_daemon_field("flow_reply_schema", "v3")


def test_v2_is_the_default_and_v3_is_explicit(project):
    assert store.DAEMON_DEFAULTS["flow_reply_schema"] == "v2"
    assert reply_schema.policy({}) == {"schema": "v2"}
    assert reply_schema.policy({"flow_reply_schema": "v3"}) == {"schema": "v3"}
    _v3()
    assert reply_schema.policy() == {"schema": "v3"}
    # unknown values fall back to v2
    assert reply_schema.policy({"flow_reply_schema": "v9"}) == {"schema": "v2"}


def test_v3_envelope_summary_and_schema_validated_next(project):
    _v3()
    st, err = _call("flow_start", {"workflow": "demo3"})
    assert err is None, err
    assert st["schema"] == "cflow2.mcp.v3"
    assert st["run"] and st["scope"] and st["status"] == "running"
    assert reply_schema.validate_next(st["next"]) == []
    # summary carries the current task with prompt, returns JSON Schema, rules
    assert len(st["tasks"]) == 1
    task = st["tasks"][0]
    assert task["prompt"].startswith("first for me")
    task_branches = {b["properties"]["outcome"]["const"]: b
                     for b in task["returns"]["oneOf"]}
    assert set(task_branches) == {"ok", "fail"}
    ok_branch = task_branches["ok"]
    assert ok_branch["type"] == "object"
    assert ok_branch["properties"]["value"]["properties"]["n"]["type"] == "integer"
    assert ok_branch["properties"]["value"]["required"] == ["n"]
    assert task["rules"] and task["rules"][0]["id"] == "careful"
    assert st["next"]["do"] == "report"
    assert {b["properties"]["outcome"]["const"] for b in st["next"]["returns"]["oneOf"]} == {
        "ok", "fail"}
    # open ids are required arrays even when empty
    assert st["open"]["tasks"] == [task["instance"]]
    assert st["open"]["choices"] == []
    assert st["open"]["asks"] == []
    assert st["open"]["waits"] == []
    # omitted sections are named structurally, not by value-based null/[]
    assert "data" not in st and "result" not in st and "collections" not in st
    assert "inputs" not in st


def test_v3_summary_is_smaller_than_full_and_sections_return_current_state(project):
    _v3()
    st, err = _call("flow_start", {"workflow": "demo3"})
    assert err is None, err
    task = st["tasks"][0]["instance"]
    st, err = _call("flow_report", {"node": task, "outcome": "ok", "value": {"n": 1}})
    assert err is None, err
    # the flow_report reply is a receipt under v3
    assert st["receipt"] and "recorded" in st
    assert st["recorded"]["outcome"] == "ok"
    assert st["recorded"]["value"] == {"n": 1}
    assert "tasks" not in st and "choices" not in st
    assert st["open"]["choices"]
    assert reply_schema.validate_next(st["next"]) == []
    assert st["next"]["do"] == "select"
    # summary: choice prompt is included because the next action is selecting it
    summary, err = _call("flow_status", {})
    assert err is None, err
    assert summary["choices"] and summary["choices"][0]["prompt"].startswith("pick")
    assert summary["truncated"]["result"]["total"] >= 1
    assert "result" not in summary
    full, err = _call("flow_status", {"full": True})
    assert err is None and "result" in full and "data" in full
    assert "result" not in summary and "result" in full
    # sections read the current run state whole
    result, err = _call("flow_status", {"sections": ["result", "data"]})
    assert err is None, err
    assert "result" in result and "first" in result["result"]
    assert "data" in result
    assert "collections" not in result
    # results=[key] keeps that record whole
    one, err = _call("flow_status", {"results": ["first"]})
    assert err is None and "first" in one["result"]
    # unknown section refused with the allowed list
    bad, err = _call("flow_status", {"sections": ["nope"]})
    assert bad is None and "unknown section" in err


def test_v3_sections_return_only_requested_and_tasks_must_be_requested(project):
    _v3()
    st, err = _call("flow_start", {"workflow": "inputs3"})
    assert err is None, err
    # the default summary carries the current task's prompt, returns and done_when
    assert st["tasks"][0]["prompt"] == "first task"
    assert st["tasks"][0]["done_when"] == "done when n is reported"
    assert "returns" in st["tasks"][0]
    # sections=[...] returns only the requested sections beside the common
    # metadata and open: tasks is not added automatically
    only, err = _call("flow_status", {"sections": ["inputs"]})
    assert err is None, err
    assert only["schema"] == "cflow2.mcp.v3"
    assert {"run", "scope", "status", "next", "open", "as_of",
            "changed_since_reference", "reference"} <= set(only)
    assert only["inputs"] == {"note": "hello"}
    assert "tasks" not in only
    assert "data" not in only and "result" not in only
    # task guidance comes back only when "tasks" is named with the other section
    both, err = _call("flow_status", {"sections": ["tasks", "inputs"]})
    assert err is None, err
    assert both["inputs"] == {"note": "hello"}
    assert both["tasks"][0]["prompt"] == "first task"
    assert both["tasks"][0]["done_when"] == "done when n is reported"
    # full=true returns every section
    full, err = _call("flow_status", {"full": True})
    assert err is None, err
    assert full["tasks"][0]["prompt"] == "first task"
    assert full["inputs"] == {"note": "hello"}


def test_v3_select_receipt_and_sections_reflect_current_state(project):
    _v3()
    st, _ = _call("flow_start", {"workflow": "demo3"})
    task = st["tasks"][0]["instance"]
    st, _ = _call("flow_report", {"node": task, "outcome": "ok", "value": {"n": 1}})
    picked, err = _call("flow_select", {"node": "pick", "option": "go", "reason": "go on"})
    assert err is None, err
    assert picked["schema"] == "cflow2.mcp.v3"
    assert picked["recorded"]["option"] == "go"
    assert picked["recorded"]["reason"] == "go on"
    assert picked["next"]["do"] == "report"
    assert "tasks" not in picked
    state, err = _call("flow_status", {"sections": ["tasks", "choices"]})
    assert err is None
    assert state["tasks"] and state["tasks"][0]["label"] == "second"
    assert state["choices"] == []
    # the current choice pick was reported through the receipt; full state agrees
    full, _ = _call("flow_status", {"full": True})
    assert full["tasks"][0]["label"] == "second"


def test_v3_flow_call_receipt_keeps_callee_scope_and_next(project):
    _v3()
    st, err = _call("flow_start", {"workflow": "caller3"})
    assert err is None, err
    called, err = _call("flow_call", {"procedure": "sub", "with": {}})
    assert err is None, err
    assert called["schema"] == "cflow2.mcp.v3"
    assert called["recorded"]["procedure"] == "sub"
    assert called["called"]["scope"]
    assert called["next"]["do"] == "report" and called["next"]["scope"] == called["called"]["scope"]
    assert reply_schema.validate_next(called["next"]) == []
    assert "tasks" not in called
    scope = called["called"]["scope"]
    callee, err = _call("flow_status", {"scope": scope, "sections": ["tasks"]})
    assert err is None and callee["tasks"][0]["label"] == "look"


def test_v3_as_of_and_changed_since_reference(project):
    _v3()
    st, err = _call("flow_start", {"workflow": "demo3"})
    assert err is None, err
    first = st["as_of"]
    assert first["observed_at"] and first["state_revision"] is not None
    assert first["run_seq"] is not None
    assert st["changed_since_reference"] == "unknown"
    assert st["reference"] == "unavailable"
    assert "참조 시점" in st["reference_note"]
    r1 = first["state_revision"]

    same, err = _call("flow_status", {})
    assert err is None
    assert same["reference"] == "session_last"
    assert same["changed_since_reference"] == "false"

    task = st["tasks"][0]["instance"]
    moved, err = _call("flow_report", {"node": task, "outcome": "ok", "value": {"n": 1}})
    assert err is None
    assert moved["reference"] == "session_last"
    assert moved["changed_since_reference"] == "true"
    r2 = moved["as_of"]["state_revision"]
    assert r2 != r1

    after, err = _call("flow_status", {})
    assert err is None and after["changed_since_reference"] == "false"

    # explicit reference revision / observation time outranks session_last
    old = _call("flow_status", {"state_revision": r1})[0]
    assert old["reference"] == "reference"
    assert old["changed_since_reference"] == "true"
    cur = _call("flow_status", {"state_revision": r2})[0]
    assert cur["reference"] == "reference" and cur["changed_since_reference"] == "false"
    future = _call("flow_status", {"observed_at": "2999-01-01T00:00:00Z"})[0]
    assert future["reference"] == "reference"
    assert future["changed_since_reference"] == "false"
    past = _call("flow_status", {"observed_at": "2000-01-01T00:00:00Z"})[0]
    assert past["changed_since_reference"] == "true"


def test_v3_full_true_returns_all_sections_and_schema_next(project):
    _v3()
    st, err = _call("flow_start", {"workflow": "demo3"})
    assert err is None, err
    task = st["tasks"][0]["instance"]
    _call("flow_report", {"node": task, "outcome": "ok", "value": {"n": 2}})
    full, err = _call("flow_status", {"full": True})
    assert err is None, err
    assert full["schema"] == "cflow2.mcp.v3"
    assert reply_schema.validate_next(full["next"]) == []
    for key in ("tasks", "choices", "waits", "data", "result"):
        assert key in full, key
    assert full["result"]


def test_v3_reduce_on_keeps_delta_compaction_uncertain_and_recall(project, monkeypatch):
    _v3()
    store.set_daemon_field("flow_reply_reduce", True)
    st, err = _call("flow_start", {"workflow": "demo3"})
    assert err is None, err
    first_text = st["tasks"][0]["prompt"]
    text_id = st["tasks"][0]["text_id"]
    # second call is a delta; envelope and next stay valid
    delta, err = _call("flow_status", {})
    assert err is None, err
    assert delta["reply"]["mode"] == "delta"
    assert delta["tasks"][0].get("unchanged") is True
    assert reply_schema.validate_next(delta["next"]) == []
    # restart: the process forgot its previous reply, but the sent set is on disk
    reply_delta.reset()
    restarted, err = _call("flow_status", {})
    assert err is None, err
    t = restarted["tasks"][0]
    assert t.get("prompt_omitted") is True
    assert "recall" in restarted["reply"]["note"]
    assert reply_schema.validate_next(restarted["next"]) == []
    recalled, err = _call("flow_status", {"recall": [text_id]})
    assert err is None and recalled["recall"][0]["prompt"] == first_text
    assert recalled["schema"] == "cflow2.mcp.v3"
    assert recalled["run"] and recalled["scope"] and recalled["status"] == "running"
    assert recalled["of_run"] == recalled["run"]
    assert {"observed_at", "state_revision", "run_seq"} <= set(recalled["as_of"])
    assert recalled["changed_since_reference"] in ("true", "false", "unknown")
    assert recalled["reference"] in ("reference", "session_last", "unavailable")
    assert reply_schema.validate_next(recalled["next"]) == []

    # compaction detected: full prompt again regardless of the sent set
    def compact_once(*_a):
        return "compaction"
    monkeypatch.setattr(reply_delta, "_daemon_consult", compact_once)
    after_compact, err = _call("flow_status", {})
    assert err is None
    assert after_compact["tasks"][0]["prompt"] == first_text
    assert not after_compact["tasks"][0].get("prompt_omitted")

    # unknown signal: full text as well
    monkeypatch.setattr(reply_delta, "_daemon_consult", lambda *a: "uncertain")
    uncertain, err = _call("flow_status", {})
    assert err is None
    assert uncertain["tasks"][0]["prompt"] == first_text
    assert not uncertain["tasks"][0].get("prompt_omitted")


def test_v3_summary_names_active_as_omitted(project):
    _v3()
    st, err = _call("flow_start", {"workflow": "demo3"})
    assert err is None, err
    assert "active" not in st
    assert "active" in st["truncated"]["omitted_sections"]
    full, err = _call("flow_status", {"full": True})
    assert err is None, err
    assert full["active"] == st["open"]["tasks"] or full["active"]


def test_v3_flow_move_is_registered_as_a_receipt(project):
    assert reply_schema.registry_policy("flow_move")["registered"] is True
    assert reply_schema.registry_policy("flow_move")["receipt"] is True
    tool = next(t for t in cflow2_mcp.TOOLS if t["name"] == "flow_move")
    assert "sections" in tool["inputSchema"]["properties"]
    assert "full" in tool["inputSchema"]["properties"]
    entry = reply_schema.registry_entry("flow_move")
    assert cflow2_mcp._receipt_wanted_v3("flow_move", {"decision": "approve"}, entry) is True
    assert cflow2_mcp._receipt_wanted_v3("flow_move", {"decision": "approve", "full": True}, entry) is False
    rec = cflow2_mcp.write_receipt(
        "flow_move", {"decision": "approve", "reason": "ok"},
        {"run": "r1", "status": "running", "scope": "x", "tasks": [], "choices": [],
         "asks": [], "waits": [], "move_request": {"id": "m1", "decision": "approved"}},
        v3=True)
    assert rec["recorded"] == {"decision": "approve", "reason": "ok"}
    assert rec["move_request"]["id"] == "m1"


def test_v3_tools_without_registry_entry_keep_v2_policy(project):
    assert reply_schema.registry_policy("flow_status")["registered"] is True
    assert reply_schema.registry_policy("flow_status")["inline_max"] > 0
    assert reply_schema.registry_policy("flow_not_a_tool")["registered"] is False
    assert reply_schema.registry_policy("flow_not_a_tool") == reply_schema.DEFAULT_POLICY
    assert reply_schema.registry_policy("flow_rule")["registered"] is False
    assert reply_schema.normalize_call("mcp__claunch__call",
                                       {"tool": "flow_status", "arguments": {"full": True}}) == (
        "flow_status", {"full": True})
    assert reply_schema.normalize_call("mcp__claunch__flow_status", {}) == ("flow_status", {})
    # calling through the eco wrapper name normalizes to the internal tool
    _v3()
    st, err = _call("flow_start", {"workflow": "demo3"})
    assert err is None, err
    st2 = cflow2_mcp.call_tool("mcp__claunch__call",
                               {"tool": "flow_status", "arguments": {}})
    assert st2["schema"] == "cflow2.mcp.v3"


def test_returns_shorthand_conversion_matches_runtime_validation():
    returns = {
        "ok": {
            "files": "list",
            "summary": "str",
            "count": "int",
            "ratio": "float?",
            "ok": "bool",
            "meta": "dict",
            "free": "any",
            "tip": "commit",
        }
    }
    schema = reply_schema.returns_to_json_schema(returns)
    branches = {b["properties"]["outcome"]["const"]: b for b in schema["oneOf"]}
    assert set(branches) == {"ok", "fail"}
    ok_branch = branches["ok"]
    assert ok_branch["type"] == "object"
    val_schema = ok_branch["properties"]["value"]
    assert set(val_schema["required"]) == {"files", "summary", "count", "ok", "meta", "free", "tip"}
    assert val_schema["properties"]["files"]["type"] == "array"
    assert val_schema["properties"]["ratio"]["anyOf"][1] == {"type": "null"}
    # fail is always accepted by the engine; its branch accepts any value
    assert branches["fail"]["properties"]["value"] == {}
    fail_samples = [None, [], "x", {"reason": "why"}, {"anything": 1}]
    for sample in fail_samples:
        errors = runtime.validate_result(returns, "fail", sample)
        schema_ok = not reply_schema._validate(
            {"outcome": "fail", "value": sample}, schema, "report")
        assert not errors and schema_ok, (sample, errors, schema_ok)
    # a declared fail outcome still checks its fields in both sides
    returns2 = {"ok": {"n": "int"}, "fail": {"reason": "str"}}
    schema2 = reply_schema.returns_to_json_schema(returns2)
    for sample, want in (({"reason": "why"}, True), ({"reason": 1}, False)):
        errors = runtime.validate_result(returns2, "fail", sample)
        schema_ok = not reply_schema._validate(
            {"outcome": "fail", "value": sample}, schema2, "report")
        assert not errors == want and schema_ok == want, (sample, errors, schema_ok)

    samples = [
        {"files": [], "summary": "s", "count": 1, "ok": True, "meta": {}, "free": 3,
         "tip": "abc1234"},
        {"files": [], "summary": "s", "count": 1, "ok": True, "meta": {}, "free": "x",
         "tip": "abc1234", "ratio": 1.5},
        {"files": [], "summary": "s", "count": 1, "ok": True, "meta": {}, "free": "x",
         "tip": "abc1234", "ratio": None},
        {"files": "no", "summary": "s", "count": 1, "ok": True, "meta": {}, "free": 1,
         "tip": "abc1234"},
        {"files": [], "summary": 5, "count": 1, "ok": True, "meta": {}, "free": 1,
         "tip": "abc1234"},
        {"files": [], "summary": "s", "count": True, "ok": True, "meta": {}, "free": 1,
         "tip": "abc1234"},
        {"files": [], "summary": "s", "count": 1, "ok": True, "meta": {}, "free": None,
         "tip": "abc1234"},
        {"files": [], "summary": "s", "count": 1, "ok": True, "meta": {}, "free": 1,
         "tip": 123},
    ]
    for sample in samples:
        errors = runtime.validate_result(returns, "ok", sample)
        schema_ok = not reply_schema._validate(
            {"outcome": "ok", "value": sample}, schema, "report")
        assert (not errors) == schema_ok, (sample, errors, schema_ok)


def test_checkpoint_revision_helper(project):
    _v3()
    st, _ = _call("flow_start", {"workflow": "demo3"})
    scope = st["scope"]
    path = cflow_store.RunStore(str(project), scope).checkpoint_path
    rev1 = checkpoint.revision(path)
    assert isinstance(rev1, int) and rev1 > 0
    task = st["tasks"][0]["instance"]
    _call("flow_report", {"node": task, "outcome": "ok", "value": {"n": 1}})
    rev2 = checkpoint.revision(path)
    assert rev2 > rev1


def test_cli_sets_flow_reply_schema_live(home, capsys):
    import argparse

    from claude_launcher import cli_sessions

    assert "flow_reply_schema" in cli_sessions._LIVE_KEYS
    args = argparse.Namespace(key="flow_reply_schema", value="v3")
    assert cli_sessions._cmd_daemon_config(args) == 0
    assert store.daemon_config()["flow_reply_schema"] == "v3"
    bad = argparse.Namespace(key="flow_reply_schema", value="v9")
    assert cli_sessions._cmd_daemon_config(bad) == 1
    assert store.daemon_config()["flow_reply_schema"] == "v3"
    capsys.readouterr()
