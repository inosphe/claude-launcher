"""cflow v2 flow_* MCP tools."""

from __future__ import annotations

import json
import textwrap

import pytest

from claude_launcher import mcp_server
from claude_launcher.cflow2 import mcp as cflow2_mcp
from claude_launcher.cflow2 import reply_delta

FLOW_TOOLS = {"flow_start", "flow_status", "flow_report", "flow_select", "flow_fork", "flow_call",
              "flow_delegate", "flow_rule", "flow_collection", "flow_input",
              "flow_request_move", "flow_extend"}

DEF = textwrap.dedent("""
    cflow: 2
    name: demo2
    description: demo
    rules:
      careful: {text: be careful, why: it broke once, deliver: all}
    nodes:
      first: {prompt: "first for ${params.who}", returns: {ok: {n: int}}}
      second: {prompt: second}
    params:
      who: {default: me}
    body:
      seq:
        - first
        - choose:
            options:
              go: {then: second}
              stop: {then: end}
""")


@pytest.fixture
def project(tmp_path, monkeypatch):
    d = tmp_path / "proj"
    (d / ".claunch" / "workflows" / "v2").mkdir(parents=True)
    (d / ".claunch" / "workflows" / "v2" / "demo2.yaml").write_text(DEF, encoding="utf-8")
    monkeypatch.chdir(d)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    return d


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


def test_tools_listed_with_schemas():
    names = {t["name"] for t in mcp_server.TOOLS}
    assert FLOW_TOOLS <= names
    for tool in cflow2_mcp.TOOLS:
        assert tool["inputSchema"]["type"] == "object"
        assert len(tool["description"]) > 60


def test_round_trip(project):
    st, err = _call("flow_status", {})
    assert err is None and st["status"] == "idle"
    st, err = _call("flow_start", {"workflow": "demo2"})
    assert err is None, err
    task = st["tasks"][0]
    assert task["prompt"].startswith("first for me")
    assert task["rules"][0]["id"] == "careful"
    _, err = _call("flow_report", {"node": task["instance"], "value": {"n": "x"}})
    assert err and "must be int" in err
    st, err = _call("flow_report", {"node": "first", "value": {"n": 1}, "text": "did it"})
    assert err is None and st["choices"][0]["options"][0]["name"] == "go"
    st, err = _call("flow_select", {"option": "go", "reason": "fine"})
    assert st["tasks"][0]["label"] == "second"
    rule, _ = _call("flow_rule", {"name": "careful"})
    assert rule["why"] == "it broke once"
    st, err = _call("flow_report", {})
    assert err is None and st["status"] == "done"
    assert (project / ".cflow2" / "runs" / "default" / "journal.jsonl").is_file()


def test_start_refused_while_live_and_abort(project):
    _call("flow_start", {"workflow": "demo2"})
    _, err = _call("flow_start", {"workflow": "demo2"})
    assert err and "still" in err
    assert "flow_abort" not in {t["name"] for t in mcp_server.TOOLS}  # a person's act
    _, err = _call("flow_abort", {"reason": "user asked"})
    assert err


def test_unknown_definition_is_a_tool_error(project):
    _, err = _call("flow_start", {"workflow": "nope"})
    assert err and "no v2 definition" in err



def _start_why(project):
    """demo2 with require_reason on its choose, started through the tool."""
    src = DEF.replace("name: demo2", "name: why2").replace(
        "- choose:", "- choose:\n        require_reason: true")
    (project / ".claunch" / "workflows" / "v2" / "why2.yaml").write_text(src, encoding="utf-8")
    _, err = _call("flow_start", {"workflow": "why2"})
    assert err is None, err
    st, err = _call("flow_report", {"node": "first", "value": {"n": 1}})
    assert err is None and st["choices"][0]["require_reason"] is True


def test_flow_select_holds_the_agent_to_require_reason(project):
    """The MCP tool passes the agent's caller through: a choose with
    require_reason refuses its bare pick end to end (claunch-0obx8)."""
    _start_why(project)
    for bare in ({}, {"reason": ""}, {"reason": "   "}):
        _, err = _call("flow_select", {"option": "go", **bare})
        assert err and "requires a reason" in err
    st, _ = _call("flow_status", {})
    assert st["choices"] and not st["tasks"]  # nothing moved
    st, err = _call("flow_select", {"option": "go", "reason": "first is done"})
    assert err is None and st["tasks"][0]["label"] == "second"


def test_a_person_picks_the_same_choose_without_a_reason(project):
    # the person's channel may leave the reason out (claunch-wm67r)
    from claude_launcher.cflow2 import runtime

    _start_why(project)
    st = runtime.select(None, "go", None, caller=runtime.CALLER_USER, cwd=str(project))
    assert st["tasks"][0]["label"] == "second"


MOVE_DEF = textwrap.dedent("""
    cflow: 2
    name: mv2
    nodes:
      intake: {prompt: I, force_target: true}
      work: {prompt: W}
    body:
      seq: [intake, work]
""")


def test_flow_request_move_files_holds_and_withdraws(project):
    (project / ".claunch" / "workflows" / "v2" / "mv2.yaml").write_text(MOVE_DEF,
                                                                        encoding="utf-8")
    assert "flow_request_move" in {t["name"] for t in mcp_server.TOOLS}
    st, err = _call("flow_start", {"workflow": "mv2"})
    assert err is None, err
    st, err = _call("flow_report", {"node": "intake"})
    assert err is None and st["tasks"][0]["label"] == "work"
    _, err = _call("flow_request_move", {"node": "intake"})
    assert err and "'reason' is required" in err
    st, err = _call("flow_request_move", {"node": "intake", "reason": "a new task came in"})
    assert err is None and st["move_request"]["node"] == "intake"
    _, err = _call("flow_report", {"node": "work"})
    assert err and "nobody has answered" in err
    st, err = _call("flow_request_move", {"cancel": True})
    assert err is None and "move_request" not in st
    st, err = _call("flow_report", {"node": "work"})
    assert err is None and st["status"] == "done"


def test_flow_request_move_with_outcome_asks_for_a_report(project):
    """claunch-vwmoj: the driver asks a person to report its active task
    instead of writing them a 'claunch cflow2 report' line to type."""
    (project / ".claunch" / "workflows" / "v2" / "mv2.yaml").write_text(MOVE_DEF,
                                                                        encoding="utf-8")
    st, err = _call("flow_start", {"workflow": "mv2"})
    assert err is None, err
    st, err = _call("flow_request_move", {"node": "intake", "outcome": "ok",
                                          "reason": "only the user can tell"})
    assert err is None and st["move_request"]["kind"] == "report"
    assert st["move_request"]["outcome"] == "ok"
    _, err = _call("flow_report", {"node": "intake"})
    assert err and "a person to report 'intake'" in err
    _, err = _call("flow_request_move", {"node": "intake", "value": {"a": 1},
                                         "reason": "x"})
    assert err and "give 'outcome' too" in err
    st, err = _call("flow_request_move", {"cancel": True})
    assert err is None and "move_request" not in st


BRIEF_DEF = textwrap.dedent("""
    cflow: 2
    name: brief2
    description: brief payloads
    rules:
      careful: {text: be careful with the shared branch, why: it broke once, deliver: all}
    collections:
      prs:
        kind: queue
        key: number
        item: {number: int}
    nodes:
      first:
        prompt: first
        done_when: noted
        returns: {ok: {note: str, by: str}}
      second:
        prompt: second
        done_when: done
        returns: {ok: {n: int}}
    body:
      seq:
        - try: {seq: [first], id: wrap}
          catch: {fail: second}
        - second
""")


@pytest.fixture
def brief_project(project):
    (project / ".claunch" / "workflows" / "v2" / "brief2.yaml").write_text(BRIEF_DEF,
                                                                         encoding="utf-8")
    return project


def test_brief_payload_folds_aliases_and_elides_long_values(brief_project):
    """claunch-ejvoy.1: a flow_* call returns completed results once each, long
    value fields elided, and rule text moved from the prompt to rules; the
    task's prompt, done_when, returns and the collections stay whole."""
    long_note = "x" * 500
    st, err = _call("flow_start", {"workflow": "brief2"})
    assert err is None, err
    st, err = _call("flow_report", {"node": "first", "value": {"note": long_note, "by": "rev"}})
    assert err is None, err
    keys = [k for k in st["result"]]
    holders = [k for k, v in st["result"].items() if "same" in v]
    assert len(holders) == 1  # first, the try body and wrap hold one record
    rec = st["result"][holders[0]]
    assert len(rec["same"]) >= 1 and not set(rec["same"]) & set(keys)
    assert rec["outcome"] == "ok"
    assert rec["value"] == {"note": "<elided: 502 chars>", "by": "rev"}
    assert "results=[key]" in st["result_elided"]
    task = st["tasks"][0]
    assert task["label"] == "second"
    # claunch-trh9f.10: the rule text left the prompt for 'rules', once, with
    # its own id; the prompt keeps a line saying so
    assert "be careful with the shared branch" not in task["prompt"]
    assert "── 규칙: rules[] (careful)" in task["prompt"]
    assert task["rules"] == [{"id": "careful", "text": "be careful with the shared branch",
                              "text_id": reply_delta.rule_text_id(
                                  {"id": "careful", "text": "be careful with the shared branch"})}]
    assert task["done_when"] == "done" and task["returns"] == {"ok": {"n": "int"}}
    assert st["collections"]["prs"]["kind"] == "queue"
    assert "inputs" not in st["data"] or st.get("inputs") is None

    one, _ = _call("flow_status", {"results": ["first"]})
    whole = one["result"][holders[0]]["value"]
    assert whole == {"note": long_note, "by": "rev"}

    full, _ = _call("flow_status", {"full": True})
    assert "result_elided" not in full
    assert all("same" not in v for v in full["result"].values())
    assert len(full["result"]) == len(keys) + len(rec["same"])
    assert full["result"]["first"]["value"]["note"] == long_note
    assert full["tasks"][0]["rules"][0]["text"].startswith("be careful")


def test_brief_keeps_rule_text_the_prompt_lacks():
    payload = {"run": "r", "tasks": [{"prompt": "p", "rules": [{"id": "a", "text": "t"}]}],
               "result": {}, "inputs": {"x": 1}, "data": {"inputs": {"x": 2}}}
    out = cflow2_mcp.brief(payload)
    assert out["tasks"][0]["rules"] == [{"id": "a", "text": "t"}]
    assert out["data"] == {"inputs": {"x": 2}}  # differs from inputs: kept
    assert payload["tasks"][0]["rules"][0]["text"] == "t"  # input untouched


def test_brief_drops_data_inputs_equal_to_inputs():
    out = cflow2_mcp.brief({"run": "r", "inputs": {"x": 1},
                            "data": {"inputs": {"x": 1}, "landing": {"medium": "pr"}}})
    assert out["data"] == {"landing": {"medium": "pr"}} and out["inputs"] == {"x": 1}


def test_brief_files_a_record_under_its_label():
    """A workflow prompt reads result['peer-review'].value.by: the record sits
    under the label even when an id path was recorded first."""
    rec = {"outcome": "ok", "value": {"by": "unanswered", "decision": "pass"}}
    out = cflow2_mcp.brief({"run": "r", "result": {
        "round/land/peer-review-loop.do.0.try": rec, "peer-review": rec}})
    assert out["result"] == {"peer-review": {**rec, "same": [
        "round/land/peer-review-loop.do.0.try"]}}


def test_brief_keeps_a_non_ok_record_whole():
    """improv-leader-v2's reflect-pregate reads deployed-wait's checks (exit
    and output) from flow_status after the wait timed out: a record whose
    outcome is not ok is what the next prompt acts on and stays whole."""
    checks = [{"id": "deployed", "verdict": "fail", "exit": 1, "output": "o" * 300}]
    timeout = {"outcome": "timeout", "value": {"seconds": 600, "polls": 20, "checks": checks}}
    fail = {"outcome": "fail", "value": {"reason": "r" * 200}}
    out = cflow2_mcp.brief({"run": "r", "result": {
        "deployed-wait": timeout, "unit": fail,
        "work": {"outcome": "ok", "value": {"summary": "s" * 200}}}})
    assert out["result"]["deployed-wait"] == timeout
    assert out["result"]["unit"] == fail
    assert out["result"]["work"]["value"] == {"summary": "<elided: 202 chars>"}


SELF_LIMIT = textwrap.dedent("""
    cflow: 2
    name: selflimit
    nodes:
      s: {prompt: S, returns: {ok: {n: int}}}
    body:
      loop:
        while: "true"
        max: 1
        self_answer: {probe: "check-the-wait", describe: 착지했는가}
        do: s
""")


def _self_limit_at_its_max(project, monkeypatch):
    """A run of ``selflimit`` driven by session s1, stopped at its loop max."""
    from claude_launcher.cflow2 import runtime

    (project / ".claunch" / "workflows" / "v2" / "selflimit.yaml").write_text(
        SELF_LIMIT, encoding="utf-8")
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    _, err = _call("flow_start", {"workflow": "selflimit"})
    assert err is None, err
    st, err = _call("flow_report", {"node": "s", "value": {"n": 1}})
    assert err is None, err
    assert st["reason"] == "loop_limit"
    assert st["loop_limits"][0]["self_answer"]["tool"] == "flow_extend"
    return runtime


def test_flow_extend_opens_the_drivers_own_limit(project, monkeypatch):
    """claunch-9poqc: the driver answers its own loop limit through the tool,
    and the engine's check decides -- here a notice arrived and git agrees."""
    runtime = _self_limit_at_its_max(project, monkeypatch)
    monkeypatch.setattr(runtime, "default_probe_runner",
                        lambda probe, cwd, **kw: (0, "landed"))
    st, err = _call("flow_extend", {"reason": "s29 sent the merge hash 58d7d489"})
    assert err is None, err
    # claunch-trh9f.13: the write answers with a receipt; the task is one flow_status away
    assert st["status"] == "running" and "tasks" not in st and st["open"]["tasks"]
    full, err = _call("flow_status", {})
    assert err is None, err
    assert full["tasks"][0]["label"] == "s" and full["tasks"][0]["instance"] == st["open"]["tasks"][0]


def test_flow_extend_refuses_what_the_check_does_not_confirm(project, monkeypatch):
    """The message is not the answer: when the check says "not yet", the limit
    stays and a person still owns it (머지 확인전 자체 미리 승인 금지)."""
    runtime = _self_limit_at_its_max(project, monkeypatch)
    monkeypatch.setattr(runtime, "default_probe_runner",
                        lambda probe, cwd, **kw: (1, "not merged yet"))
    st, err = _call("flow_extend", {"reason": "a notice arrived saying merged"})
    assert st is None and "did not pass" in err and "not merged yet" in err
    st, err = _call("flow_status", {})
    assert st["reason"] == "loop_limit" and st["loop_limits"]


def test_flow_extend_is_not_another_sessions_tool(project, monkeypatch):
    runtime = _self_limit_at_its_max(project, monkeypatch)
    monkeypatch.setattr(runtime, "default_probe_runner",
                        lambda probe, cwd, **kw: (0, "landed"))
    monkeypatch.setenv("CLAUNCH_SESSION", "s2")
    st, err = _call("flow_extend", {"reason": "not my run", "scope": "s1@main"})
    assert st is None and "may not operate it" in err


def test_flow_extend_is_not_the_parents_tool_either(project, monkeypatch):
    """A parent may answer a child's chooser: user choice and its move
    requests (claunch-vjp4y). A loop limit is the driver's own answer to a
    check it runs in its own checkout, so a parent is refused here."""
    from claude_launcher.cflow2 import frontend, runtime

    chart = frontend.compile_text(SELF_LIMIT)
    monkeypatch.setenv("CLAUNCH_SESSION", "w1")
    runtime.start(chart, cwd=str(project), scope="w1@main", driver_parent="boss")
    runtime.report("s", "ok", {"n": 1}, cwd=str(project), scope="w1@main")
    monkeypatch.setattr(runtime, "default_probe_runner",
                        lambda probe, cwd, **kw: (0, "landed"))
    monkeypatch.setenv("CLAUNCH_SESSION", "boss")
    st, err = _call("flow_extend", {"reason": "the parent tries", "scope": "w1@main"})
    assert st is None and "not yours" in err


def test_write_tools_answer_with_a_receipt_unless_full_or_a_read():
    """claunch-trh9f.13: which calls get a receipt, and what it keeps."""
    wanted = cflow2_mcp._receipt_wanted
    assert wanted("flow_approve", {}) and wanted("flow_extend", {"reason": "r"})
    assert not wanted("flow_approve", {"full": True})
    assert wanted("flow_collection", {"action": "set"}) and not wanted("flow_collection", {"action": "list"})
    assert wanted("flow_delegate", {"delegation": "d1", "outcome": "ok"})
    assert not wanted("flow_delegate", {"delegation": "d1"})  # the brief is a read
    assert not wanted("flow_status", {}) and not wanted("flow_report", {})
    payload = {"run": "r1", "status": "running", "scope": "s", "answered": {"decision": "accept"},
               "tasks": [{"instance": "t@1", "prompt": "x" * 5000}], "choices": [{"instance": "c@2"}],
               "asks": [{"ask": "ask2-1"}], "waits": [{}], "data": {"big": "y" * 5000}}
    out = cflow2_mcp.write_receipt("flow_approve", {}, payload)
    assert out["answered"] == {"decision": "accept"} and out["status"] == "running"
    assert out["open"] == {"tasks": ["t@1"], "choices": ["c@2"], "asks": ["ask2-1"], "waits": 1}
    assert "data" not in out and "tasks" not in out and len(json.dumps(out)) < 600
