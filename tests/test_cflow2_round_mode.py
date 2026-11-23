"""The round kind of ``improv-worker-v2`` and the procedures it calls
(claunch-5h24e).

A. The start input ``round_mode`` (auto | coding | design | investigation) says what a
   round is. ``auto`` is the agent's call (``round-kind-choice``); the others
   fix it. From the second round on it resets to ``auto`` (``round_reset``).
   The agent may hand the choice to the user (``user-delegation``,
   claunch-5h24e.3): a question asks coding, design or investigation and the answer is
   the round kind, ``by: user``.
   While it is ``design`` or ``investigation`` the coding approval input is read-only and
   false (``lock``).
B. The round's work is a sub procedure call: the work task calls
   ``improv-work-v2`` (the implementation with the found and slices groups),
   an investigation round calls ``improv-investigation-v2`` instead of the
   batch.

The runtime tests run the real nodes of the canon with their surroundings
stubbed (the pattern of tests/test_worker_v2_pre_coding_consult.py); the
procedures are reached through a real ``flow_call``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

import claude_launcher
from claude_launcher.cflow2 import check, frontend, inputs, layers, runtime

V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2"
WORKER = V2 / "improv-worker-v2.yaml"

#: The callees' accepted findings. par-write-overlap on a found group: its
#: members (found-issue) write the board through `claunch beads` and spawn
#: sessions; they do not write the worktree, so there is no path to declare.
#: On slices: each member writes only the paths the implement task hands it at
#: flow_fork (`with.paths`), decided per item; slice-merge checks the boundary
#: with `git status` before it commits. (These reasons moved here from
#: tests/test_cflow2_improv_worker.py with the groups.)
CALLEE_WARNINGS = {
    "improv-work-v2": {("par-write-overlap", "work-group"), ("par-write-overlap", "slices")},
    "improv-design-v2": set(),
    "improv-investigation-v2": {("par-write-overlap", "investigate-group")},
}


def _doc() -> dict:
    return yaml.load(WORKER.read_text(encoding="utf-8"), Loader=frontend._Loader)


def _find(tree: Any, step_id: str) -> Any:
    if isinstance(tree, dict):
        if tree.get("id") == step_id:
            return tree
        tree = list(tree.values())
    if isinstance(tree, list):
        for sub in tree:
            got = _find(sub, step_id)
            if got is not None:
                return got
    return None


def _labels(st, key="tasks"):
    return [x["label"].split("/")[-1] for x in st.get(key) or []]


@pytest.fixture
def kw(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)
    return {"cwd": str(tmp_path), "scope": "kind", "now": 1.0}


# --------------------------------------------------------------------------- #
# declarations
# --------------------------------------------------------------------------- #
def test_round_mode_is_a_user_enum_that_resets_to_auto():
    decl = layers.load("improv-worker-v2").meta["inputs"]
    mode = decl["round_mode"]
    assert mode["type"] == "enum" and mode["choices"] == ["auto", "coding", "design", "investigation"]
    assert mode["default"] == "auto" and mode["round_reset"] == "auto"
    assert mode["set_by"] == ["user"]
    approval = decl["require_coding_approval"]
    assert approval["lock"] == {"by": "round_mode", "in": ["design", "investigation"], "value": False}


@pytest.mark.parametrize("kind", ["design", "investigation"])
def test_a_non_coding_start_holds_the_coding_approval_false(kind):
    decl = layers.load("improv-worker-v2").meta["inputs"]
    values, errors = inputs.normalize(decl, {"round_mode": kind,
                                             "require_coding_approval": True})
    assert not errors and values["require_coding_approval"] is False
    values, _ = inputs.normalize(decl, {"round_mode": "coding", "require_coding_approval": True})
    assert values["require_coding_approval"] is True


@pytest.mark.parametrize("name", sorted(CALLEE_WARNINGS))
def test_the_callees_are_procedures_that_check_clean(name):
    chart = layers.load(name)
    assert chart.kind == "procedure"
    findings = check.check(chart)
    assert not [f for f in findings if f.level == "error"], findings
    warned = {(f.code, f.node) for f in findings if f.level == "warning"}
    assert warned <= CALLEE_WARNINGS[name], warned


def test_the_callees_carry_the_rules_by_include():
    impl = {n.label: n for n in layers.load("improv-work-v2").nodes.values() if n.label}
    rules = set(impl["implement"].get("rules"))
    assert {"spawn-pending", "scope-discipline", "no-premature-rebase", "record-tries",
            "plan-panel"} <= rules
    inv = {n.label: n for n in layers.load("improv-investigation-v2").nodes.values()
           if n.label}
    assert {"scope-discipline", "record-tries", "plan-panel"} <= set(inv["investigate"].get("rules"))
    # the plan rule says how a called run compares its round
    assert "~c<n>" in inv["investigate"].get("prompt")


def test_the_worker_calls_the_procedures_from_its_tasks():
    chart = layers.load("improv-worker-v2")
    by_label = {n.label: n for n in chart.nodes.values() if n.label}
    assert by_label["work"].get("calls") == ["improv-work-v2"]
    assert by_label["design"].get("calls") == ["improv-design-v2"]
    assert by_label["investigation"].get("calls") == ["improv-investigation-v2"]
    # the implementation rules left the dispatching task
    assert "record-tries" not in by_label["work"].get("rules")
    # the groups moved with the implementation
    assert not [n for n in chart.nodes.values() if n.get("name") in ("found", "slices")
                and n.type == "group"]


def test_the_investigation_round_rule_is_conditional_on_the_round_kind():
    doc = _doc()
    rule = doc["rules"]["investigation-round"]
    assert rule["when"] == "$data.round_kind.kind == 'investigation'"
    assert set(rule["deliver"]) == {"wrapup", "round-report"}
    assert "answered (investigation round)" in rule["text"]


# --------------------------------------------------------------------------- #
# the round kind at run time
# --------------------------------------------------------------------------- #
def _kind_run(kw, round_mode="auto", mode="full"):
    """worker-round's default write, round-kind, work-setup and round-body
    from the canon; the setup and the batch stubbed as one task each."""
    doc = _doc()
    body = doc["procedures"]["worker-round"]["body"]
    # by id: the round opens with round-blocked-reset (claunch-k3p0g)
    start = _find(body, "round-start")["cond"][1]["else"]
    default = start[0]
    assert default.get("call") == "round-kind-set"
    kind = _find(body, "round-kind")
    setup = json.loads(json.dumps(_find(body, "work-setup")))
    setup["cond"][1]["else"] = ["setup"]
    rbody = json.loads(json.dumps(_find(body, "round-body")))
    rbody["cond"][-1]["else"] = ["batch"]
    flow = {
        "cflow": 2, "name": "round-kind-run", "include": ["ask-common"],
        "inputs": {k: doc["inputs"][k] for k in ("round_mode", "require_coding_approval")},
        "data": {"claim": {"issue": "X-1", "how": "claimed"},
                 "round_kind": doc["data"]["round_kind"], "investigation": {}},
        "nodes": {
            "investigation": doc["nodes"]["investigation"],
            "design": doc["nodes"]["design"],
            "setup": {"prompt": "setup"}, "batch": {"prompt": "batch"},
            "after": {"prompt": "after kind=${data.round_kind.kind}"},
        },
        "procedures": {
            "round-kind-set": doc["procedures"]["round-kind-set"],
            "worker-round": {
                "params": {"mode": {"type": "str", "default": mode}},
                "body": [default, kind, setup, rbody, "after"],
            },
        },
        "body": [{"call": "worker-round"}],
    }
    chart = frontend.compile_text(json.dumps(flow, ensure_ascii=False),
                                  resolve_include=layers.resolver(kw["cwd"]))
    chart = inputs.apply(chart, inputs.check(chart.meta["inputs"],
                                             {"round_mode": round_mode,
                                              "require_coding_approval": True},
                                             chart.meta.get("input_constraints")))
    return runtime.start(chart, caps={}, driver="drv", **kw)


def _kind(kw):
    from claude_launcher.cflow2.store import RunStore

    return RunStore(kw["cwd"], kw["scope"]).load_state()["data"]["round_kind"]


def test_a_coding_round_goes_to_the_setup_and_the_batch(kw):
    st = _kind_run(kw, "coding")
    assert not st.get("choices") and _labels(st) == ["setup"]
    assert _kind(kw) == {"kind": "coding", "reason": None, "by": "input"}
    st = runtime.report(st["tasks"][0]["instance"], "ok", None, **kw)
    assert _labels(st) == ["batch"]


@pytest.mark.parametrize("kind, after", [("coding", "setup"), ("design", "design"),
                                         ("investigation", "investigation")])
def test_auto_is_the_agents_choice_with_a_reason(kw, kind, after):
    st = _kind_run(kw, "auto")
    assert _labels(st, "choices") == ["round-kind-choice"]
    with pytest.raises(runtime.FlowError, match="requires a reason"):
        runtime.select(st["choices"][0]["instance"], kind, **kw)
    st = runtime.select(st["choices"][0]["instance"], kind,
                        reason="요청에 따른 회차 성격", **kw)
    assert _labels(st) == [after]
    assert _kind(kw)["by"] == "agent"


def test_the_agent_choice_offers_the_user_delegation():
    kind = _find(_doc()["procedures"]["worker-round"]["body"], "round-kind-choice")
    assert list(kind["choose"]["options"]) == ["coding", "design", "investigation", "user-delegation"]
    assert "user-delegation" in kind["choose"]["prompt"]
    assert kind["choose"]["chooser"] == "agent" and kind["choose"]["require_reason"]


_BRIEF = {"problem": "p", "options": [
    {"name": n, "summary": "s", "risk": "r", "outcome": "o", "reversibility": "reversible"}
    for n in ("coding", "design", "investigation")], "recommendation": "coding", "why": "w"}


def _delegate(kw):
    st = _kind_run(kw, "auto")
    st = runtime.select(st["choices"][0]["instance"], "user-delegation",
                        reason="「조사부터 해 볼까」 — 변경까지 갈지 갈리지 않는다", **kw)
    assert not st.get("choices") and _labels(st) == ["ask-frame"]
    st = runtime.report(st["tasks"][0]["instance"], "ok", {"brief": _BRIEF}, **kw)
    (ask,) = st["asks"]
    assert [o["name"] for o in ask["options"]][:3] == ["coding", "design", "investigation"]
    # the pose tells the driver to raise the question on the dashboard
    assert "flow_nudge" in ask["task_prompt"]
    return st


@pytest.mark.parametrize("answer, after", [("coding", "setup"), ("design", "design"),
                                           ("investigation", "investigation")])
def test_user_delegation_asks_the_user_and_the_answer_is_the_kind(kw, answer, after):
    _delegate(kw)
    with pytest.raises(runtime.FlowError):
        # the driver cannot answer it: the ask waits on a person
        runtime.approve(None, decision=answer, caller=runtime.CALLER_AGENT, **kw)
    runtime.approve(None, decision=answer, reason="이번엔 " + answer, **kw)
    st = runtime.status(**kw)
    assert _labels(st) == [after]
    assert _kind(kw) == {"kind": answer, "reason": "이번엔 " + answer, "by": "user"}


def test_a_question_reframed_three_times_is_a_work_round(kw):
    st = _delegate(kw)
    for _ in range(3):
        runtime.approve(None, decision="reframe", reason="둘 다 아니다", **kw)
        st = runtime.status(**kw)
        if _labels(st) != ["ask-frame"] and _labels(st) != ["ask-reframe"]:
            break
        st = runtime.report(st["tasks"][0]["instance"], "ok", {"brief": _BRIEF}, **kw)
    assert _labels(st) == ["setup"]
    assert _kind(kw) == {"kind": "coding", "reason": "둘 다 아니다", "by": "user"}


@pytest.mark.parametrize("mode", ["stack-only", "landing"])
def test_a_round_that_is_not_full_stays_a_work_round(kw, mode):
    st = _kind_run(kw, "investigation", mode=mode)
    assert not st.get("choices") and _labels(st) == ["setup"]
    assert _kind(kw)["kind"] == "coding"


def test_an_investigation_round_calls_its_procedure_and_skips_the_batch(kw):
    st = _kind_run(kw, "investigation")
    assert st["inputs"]["require_coding_approval"] is False
    assert _labels(st) == ["investigation"]
    task = st["tasks"][0]
    assert task["calls"] == ["improv-investigation-v2"]
    out = runtime.call("improv-investigation-v2", "investigation", None, **kw)
    sub = {**kw, "scope": out["called"]["scope"]}
    assert sub["scope"].endswith("~c1")
    callee = runtime.status(**sub)
    assert _labels(callee) == ["investigate"]
    assert "X-1" in callee["tasks"][0]["prompt"]          # the caller's data copy
    found = {"summary": "s", "answer": "원인은 A다", "evidence": ["a.py:1"], "tried": [],
             "needs_change": True}
    callee = runtime.report(callee["tasks"][0]["instance"], "ok", found, **sub)
    assert _labels(callee) == ["answer-record"]
    assert "원인은 A다" in callee["tasks"][0]["prompt"]
    callee = runtime.report(callee["tasks"][0]["instance"], "ok",
                            {"followups": ["X-2"], "comment": "ANSWER: 원인은 A다"}, **sub)
    assert callee["status"] == "done"
    st = runtime.status(**kw)
    [back] = st["tasks"]
    assert back["label"].endswith("investigation")
    assert back["call_result"]["outcome"] == "ok"
    value = back["call_result"]["value"]
    assert value["answer"] == "원인은 A다" and value["followups"] == ["X-2"]
    assert value["needs_change"] is True
    st = runtime.report(back["instance"], "ok", value, **kw)
    assert _labels(st) == ["after"] and st["tasks"][0]["prompt"] == "after kind=investigation"
    # the sub panel's history: the call is listed, finished
    from claude_launcher.daemon import cflow2_web
    from claude_launcher.cflow2.store import RunStore

    calls = cflow2_web.calls(RunStore(kw["cwd"], kw["scope"]).load_state())
    assert [(c["procedure"], c["status"], c["outcome"]) for c in calls] == [
        ("improv-investigation-v2", "returned", "ok")]
    assert not cflow2_web.rail_subprocs(RunStore(kw["cwd"], kw["scope"]).load_state())


@pytest.mark.parametrize("kind", ["design", "investigation"])
def test_the_round_mode_change_reaches_the_lock_mid_run(kw, kind):
    _kind_run(kw, "coding")
    st = runtime.set_input("round_mode", kind, caller=runtime.CALLER_USER, **kw)
    assert st["inputs"]["require_coding_approval"] is False
    with pytest.raises(runtime.FlowError, match="read-only"):
        runtime.set_input("require_coding_approval", True, caller=runtime.CALLER_USER, **kw)


def test_design_calls_architect_and_returns_the_record_without_coding(kw):
    st = _kind_run(kw, "design")
    assert _labels(st) == ["design"]  # no setup, coding approval, batch or landing
    assert st["inputs"]["require_coding_approval"] is False
    out = runtime.call("improv-design-v2", "design", None, **kw)
    sub = {**kw, "scope": out["called"]["scope"]}
    callee = runtime.status(**sub)
    assert _labels(callee) == ["architect"]
    task = callee["tasks"][0]
    assert {"scope-discipline", "record-tries", "plan-panel"} <= {r["id"] for r in task["rules"]}
    assert "X-1" in task["prompt"]
    proposal = {"summary": "구조 설계", "design": "API와 상태 전환 설계",
                "evidence": ["api.py:1"], "alternatives": ["A 선택, B는 호환성 문제"],
                "validation": ["상태 전환 테스트"], "implementation": ["API 구현"], "tried": []}
    callee = runtime.report(task["instance"], "ok", proposal, **sub)
    assert _labels(callee) == ["design-record"]
    assert "API와 상태 전환 설계" in callee["tasks"][0]["prompt"]
    callee = runtime.report(callee["tasks"][0]["instance"], "ok",
                            {"comment": "DESIGN: 구조 설계", "followups": ["X-2"]}, **sub)
    assert callee["status"] == "done"
    st = runtime.status(**kw)
    back = st["tasks"][0]
    value = back["call_result"]["value"]
    assert value["design"] == proposal["design"]
    assert value["alternatives"] == proposal["alternatives"]
    assert value["validation"] == proposal["validation"]
    assert value["followups"] == ["X-2"]
    st = runtime.report(back["instance"], "ok", value, **kw)
    assert _labels(st) == ["after"]
    assert st["tasks"][0]["prompt"] == "after kind=design"


def test_design_wrapup_requires_its_own_record_and_leaves_followups_open():
    doc = _doc()
    rule = doc["rules"]["design-round"]
    assert rule["when"] == "$data.round_kind.kind == 'design'"
    assert set(rule["deliver"]) == {"wrapup", "round-report"}
    assert "DESIGN:" in rule["text"]
    assert "designed (design round)" in rule["text"]
    assert "HOLD: design record missing" in rule["text"]
    assert "후속 구현 이슈는 닫지 않고" in rule["text"]
