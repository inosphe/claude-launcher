"""The ``next`` object at the head of every flow_* reply (claunch-1uvx5.1)
and the ``fix:`` line of a correctable refusal (claunch-1uvx5.2)."""

from __future__ import annotations

import json
import textwrap

import pytest

from claude_launcher import mcp_server
from claude_launcher.cflow2 import reply_delta, reply_next

MAIN = """
cflow: 2
name: m
nodes:
  work:
    prompt: W
    calls: [probe, quick]
    returns: {ok: {found: str, n: int}}
  chk: {prompt: C, verify: [sh, -c, "exit 0"]}
  bad: {prompt: B, verify: [sh, -c, "echo broken; exit 3"]}
body:
  - work
  - chk
  - choose:
      options:
        go: {then: bad}
        stop: {then: end}
"""

PROBE = """
cflow: 2
name: probe
kind: procedure
params:
  target: {type: str, required: true, description: what to look at}
  depth: {type: int, default: 1}
returns:
  ok: {found: str}
nodes:
  look: {prompt: "look at ${params.target}", returns: {ok: {found: str}}}
body:
  - look
  - {return: ok, value: {found: "$result.look.value.found"}}
"""

QUICK = """
cflow: 2
name: quick
kind: procedure
returns:
  ok: {n: int}
body:
  - {return: ok, value: {n: 3}}
"""

WAITER = """
cflow: 2
name: waiter
nodes:
  a: {prompt: A}
body:
  - wait: {seconds: 600, describe: the window opens}
  - a
"""


@pytest.fixture
def project(tmp_path, monkeypatch):
    d = tmp_path / "proj"
    v2 = d / ".claunch" / "workflows" / "v2"
    v2.mkdir(parents=True)
    for name, text in (("m", MAIN), ("probe", PROBE), ("quick", QUICK),
                       ("waiter", WAITER)):
        (v2 / f"{name}.yaml").write_text(textwrap.dedent(text), encoding="utf-8")
    monkeypatch.chdir(d)
    # a callee run is driven by the session that called it
    monkeypatch.setenv("CLAUNCH_SESSION", "w1")
    reply_delta.reset()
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


def _fix(err):
    line = next(l for l in err.splitlines() if l.startswith("fix: "))
    return json.loads(line[len("fix: "):])


def _ok(name, args):
    out, err = _call(name, args)
    assert err is None, err
    assert list(out)[0] == "next"
    return out


def test_a_task_reply_names_the_instance_and_its_returns(project):
    st = _ok("flow_start", {"workflow": "m"})
    nxt = st["next"]
    assert nxt["do"] == "report" and nxt["instance"].startswith("work@")
    assert nxt["returns"] == {"ok": {"found": "str", "n": "int"}}
    assert nxt["calls"] == ["probe", "quick"]


def test_an_inline_call_carries_the_callees_first_task_whole(project):
    st = _ok("flow_start", {"workflow": "m"})
    out = _ok("flow_call", {"procedure": "probe", "node": st["next"]["instance"],
                            "with": {"target": "x"}})
    nxt = out["next"]
    scope = out["called"]["scope"]
    assert nxt["do"] == "report" and nxt["scope"] == scope and "~c" in scope
    assert nxt["instance"].startswith("look@") and nxt["returns"] == {"ok": {"found": "str"}}
    assert nxt["task"]["prompt"] == "look at x" and nxt["task"]["text_id"]


def test_a_callee_that_ended_on_entry_points_back_at_the_calling_task(project):
    st = _ok("flow_start", {"workflow": "m"})
    out = _ok("flow_call", {"procedure": "quick", "node": st["next"]["instance"]})
    assert out["next"]["do"] == "report" and "scope" not in out["next"]
    assert out["next"]["instance"] == st["next"]["instance"] and out["next"]["call_result"]


def test_a_report_that_ends_the_callee_names_the_calling_task(project):
    st = _ok("flow_start", {"workflow": "m"})
    out = _ok("flow_call", {"procedure": "probe", "node": st["next"]["instance"],
                            "with": {"target": "x"}})
    scope = out["called"]["scope"]
    done = _ok("flow_report", {"node": out["next"]["instance"], "scope": scope,
                               "value": {"found": "it"}})
    assert done["status"] == "done"
    nxt = done["next"]
    assert nxt["do"] == "report" and nxt["scope"] == "w1@main"
    assert nxt["instance"].startswith("work@") and nxt["call_result"] is True
    assert "call_result is this reply's outcome and value" in nxt["after"]


def test_a_quick_verify_answers_after_it_passed(project):
    st = _ok("flow_start", {"workflow": "m"})
    st = _ok("flow_report", {"node": st["next"]["instance"],
                             "value": {"found": "a", "n": 1}})
    assert st["next"]["instance"].startswith("chk@")
    out = _ok("flow_report", {"node": st["next"]["instance"]})
    assert out["verified"]["passed"] is True and not out.get("verifying")
    assert out["next"]["do"] == "select" and out["next"]["options"] == ["go", "stop"]


def test_a_failed_verify_puts_the_task_back_in_the_same_reply(project):
    st = _ok("flow_start", {"workflow": "m"})
    st = _ok("flow_report", {"node": st["next"]["instance"], "value": {"found": "a", "n": 1}})
    st = _ok("flow_report", {"node": st["next"]["instance"]})
    st = _ok("flow_select", {"node": st["next"]["instance"], "option": "go", "reason": "r"})
    out = _ok("flow_report", {"node": st["next"]["instance"]})
    assert out["verified"]["passed"] is False
    assert out["verified"]["last_verify"]["exit"] == 3
    assert out["next"]["do"] == "report" and out["next"]["last_verify"] is True


def test_a_wait_says_no_call_is_needed(project):
    st = _ok("flow_start", {"workflow": "waiter"})
    nxt = st["next"]
    assert nxt["do"] == "wait" and nxt["call"] is False
    assert "the window opens" in nxt["ends"]
    assert reply_next.POLL_PHRASE not in json.dumps(st["next"])


def test_next_stays_first_in_a_delta(project, monkeypatch):
    import copy

    from claude_launcher.cflow2 import mcp as cflow2_mcp

    monkeypatch.setattr(reply_delta, "policy",
                        lambda cfg=None: {"reduce": True, "full_every": 8})
    monkeypatch.setattr(reply_delta, "_daemon_consult", lambda *a: None)
    task = {"instance": "t@1", "node": "t", "label": "t", "title": "T", "prompt": "P" * 400,
            "returns": {"ok": {"n": "int"}}}
    payload = {"run": "r1", "workflow": "m", "status": "running", "scope": "w1@main",
               "tasks": [task], "choices": [], "waits": [],
               "result": {f"k{i}": {"outcome": "ok", "value": i} for i in range(20)},
               "next": "do each task, then flow_report(node=<instance>, outcome, value)"}
    monkeypatch.setattr(cflow2_mcp, "_call", lambda name, args: copy.deepcopy(payload))
    monkeypatch.setattr(cflow2_mcp, "_foreign_run", lambda args: True)
    cflow2_mcp.call_tool("flow_status", {})
    again = cflow2_mcp.call_tool("flow_report", {"node": "t@1"})
    assert again["reply"]["mode"] == "delta" and again["tasks"][0].get("unchanged")
    assert list(again)[0] == "next"
    assert again["next"] == {"do": "report", "instance": "t@1", "label": "t",
                             "returns": {"ok": {"n": "int"}},
                             "action": "flow_report(node=instance, outcome, value per "
                                       "returns[outcome])"}


# -- refusals (claunch-1uvx5.2) --


def test_a_report_missing_fields_carries_the_call_to_send(project):
    st = _ok("flow_start", {"workflow": "m"})
    inst = st["next"]["instance"]
    _, err = _call("flow_report", {"node": inst, "value": {"found": "a", "n": "two"},
                                   "text": "t"})
    assert err.startswith("error: report for work refused")
    fix = _fix(err)
    assert fix["retry"]["tool"] == "flow_report"
    assert fix["retry"]["args"] == {"node": inst, "outcome": "ok",
                                    "value": {"found": "a", "n": "<int>"}}
    assert fix["retry"]["keep"] == ["text"] and fix["fill"] == ["n"]
    assert fix["expect"] == {"ok": {"found": "str", "n": "int"}}


def test_a_report_of_an_unknown_outcome_lists_the_declared_ones(project):
    st = _ok("flow_start", {"workflow": "m"})
    _, err = _call("flow_report", {"node": st["next"]["instance"], "outcome": "nope"})
    fix = _fix(err)
    assert "not declared" in fix["why"] and fix["expect"] == {"ok": {"found": "str", "n": "int"}}


def test_a_stale_instance_is_corrected_to_the_open_one(project):
    st = _ok("flow_start", {"workflow": "m"})
    inst = st["next"]["instance"]
    node, n = inst.rsplit("@", 1)
    stale = f"{node}@{int(n) + 40}"
    _, err = _call("flow_report", {"node": stale, "value": {"found": "a", "n": 1}})
    assert "no active task" in err
    fix = _fix(err)
    assert fix["retry"]["args"]["node"] == inst
    assert fix["retry"]["args"]["value"] == {"found": "a", "n": 1} and "fill" not in fix
    assert fix["open"]["instance"] == inst
    out = _ok(fix["retry"]["tool"], fix["retry"]["args"])
    assert out["next"]["instance"].startswith("chk@")


def test_an_unknown_option_lists_the_options(project):
    st = _ok("flow_start", {"workflow": "m"})
    st = _ok("flow_report", {"node": st["next"]["instance"], "value": {"found": "a", "n": 1}})
    st = _ok("flow_report", {"node": st["next"]["instance"]})
    _, err = _call("flow_select", {"node": st["next"]["instance"], "option": "wait"})
    fix = _fix(err)
    assert fix["expect"] == {"options": ["go", "stop"]}
    assert fix["retry"]["args"]["node"] == st["next"]["instance"]


def test_a_call_missing_a_param_carries_the_with_to_send(project):
    st = _ok("flow_start", {"workflow": "m"})
    inst = st["next"]["instance"]
    _, err = _call("flow_call", {"procedure": "probe", "node": inst})
    assert "missing required param 'target'" in err
    fix = _fix(err)
    assert fix["retry"] == {"tool": "flow_call", "args": {
        "procedure": "probe", "node": inst, "with": {"target": "<str>"}}}
    assert fix["fill"] == ["target"]
    assert fix["expect"]["with"] == {"target": "str -- what to look at", "depth": "int?"}


def test_a_refusal_with_nothing_to_correct_stays_as_it_was(project):
    _, err = _call("flow_report", {"node": "x"})  # no run here
    assert "fix:" not in err


def test_the_live_statuses_are_the_runtimes():
    from claude_launcher.cflow2 import runtime

    assert reply_next.LIVE == runtime.LIVE_STATUSES
