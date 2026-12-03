"""claunch-7jzp8: the worker and leader v2 workflows tell their sessions to
write (worker) and read (leader) the plan pane, naming tools that exist and
nodes the rule is delivered to."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from claude_launcher import plan_mcp

V2 = Path(plan_mcp.__file__).resolve().parent / "workflows" / "v2"
#: The procedures a definition calls whose nodes take its rules by include.
CALLEES = {"improv-worker-v2": ("improv-work-v2", "improv-design-v2", "improv-investigation-v2")}


@pytest.mark.parametrize("name, rule, nodes, tools", [
    # implement, architect and investigate are nodes of the procedures the worker calls
    # (improv-work-v2, improv-design-v2, improv-investigation-v2)
    ("improv-worker-v2", "plan-panel", ["coding-plan", "plan-seed", "implement", "architect", "investigate", "wrapup"], ["plan_set", "plan_node", "plan_get"]),
    # integrate-preflight-direct is the review of a window with use_preview_test=false
    # (claunch-q3fvj); it reviews the same candidates
    ("improv-leader-v2", "worker-plans",
     ["intake", "integrate-preflight", "integrate-preflight-direct"], ["plan_get"]),
])
def test_rule_is_delivered_and_names_real_tools(name, rule, nodes, tools):
    doc = yaml.safe_load((V2 / f"{name}.yaml").read_text(encoding="utf-8"))
    r = doc["rules"][rule]
    assert r["deliver"] == nodes
    called = {}
    for callee in CALLEES.get(name, ()):
        called.update(yaml.safe_load((V2 / f"{callee}.yaml").read_text(encoding="utf-8"))["nodes"])
    assert set(nodes) <= set(doc["nodes"]) | set(called)
    for tool in tools:
        assert tool in r["text"] and tool in plan_mcp.TOOL_NAMES
    assert "claunch-7jzp8" in r["why"]


def test_leader_rule_names_the_joint_read():
    text = yaml.safe_load((V2 / "improv-leader-v2.yaml").read_text(encoding="utf-8"))["rules"]["worker-plans"]["text"]
    assert "joint=true" in text and "claunch-7jzp8.1" in text
    assert "plan_overview" in text


def _coordinator():
    return yaml.safe_load((V2 / "improv-coordinator-v2.yaml").read_text(encoding="utf-8"))


def _coordinator_prompts(doc):
    out = {name: node.get("prompt", "") for name, node in doc["nodes"].items()}
    for proc in doc["procedures"].values():
        for name, node in proc["nodes"].items():
            out[name] = node.get("prompt", "")
    return out


def test_coordinator_plan_rule_is_delivered_and_names_real_tools():
    """claunch-6sk66: the coordinator routes user alignment by question kind."""
    doc = _coordinator()
    r = doc["rules"]["coordinator-plan"]
    nodes = ["align", "coordinate", "investigate", "assign", "review-result"]
    assert r["deliver"] == nodes
    known = set(doc["nodes"]) | {n for p in doc["procedures"].values() for n in p["nodes"]}
    assert set(nodes) <= known
    for tool in ("plan_set", "plan_node", "plan_get", "thread_ask"):
        assert tool in r["text"]
    for tool in ("plan_set", "plan_node", "plan_get"):
        assert tool in plan_mcp.TOOL_NAMES
    assert "claunch-6sk66" in r["why"]


def test_coordinator_plan_rule_keeps_workflow_branches_on_cflow_ask():
    doc = _coordinator()
    # the remaining workflow branch (defer) stays a cflow ask
    body = yaml.safe_dump(doc, allow_unicode=True)
    assert body.count("call: ask-user") >= 1


def test_coordinator_prompts_point_at_the_rule():
    prompts = _coordinator_prompts(_coordinator())
    for name in ("align", "investigate", "review-result"):
        assert "coordinator-plan" in prompts[name], name


# ── claunch-sq0g4.3: invariants and stance (the worker defines the levels) ────────

AXES = ("risk", "exploration", "refactor")
LEVELS = ("conservative", "standard", "aggressive")
CLASSES = ("obvious", "judgment")
def _block_heads():
    """The heads daemon/plan_api.py types for the user's rulings (claunch-sq0g4.1)."""
    from claude_launcher.daemon import plan_api

    node = {"id": "I1", "kind": "invariant", "rev": 1, "title": "t", "detail": "d"}
    heads = [plan_api._invariant_text(node, {"ruling": r})[0].replace("I1", "<id>")
             for r in ("agree", "revise", "exclude")]
    changed = plan_api.stance_text("s", "risk", {"level": "b"}, {"level": "a", "by": "session", "why": ""})
    same = plan_api.stance_text("s", "risk", {"level": "a"}, {"level": "a", "by": "session", "why": ""})
    for text in (changed, same):
        heads.append(text.splitlines()[0].replace("stance risk", "stance <축>").replace('"a".', '"x".').split(" (")[0])
    return heads


RULINGS = tuple(_block_heads())


def _worker():
    return yaml.safe_load((V2 / "improv-worker-v2.yaml").read_text(encoding="utf-8"))


def _stance_text():
    return _worker()["rules"]["plan-stance"]["text"]


def test_stance_rule_is_delivered_to_the_planning_nodes():
    doc = _worker()
    r = doc["rules"]["plan-stance"]
    assert r["deliver"] == doc["rules"]["plan-panel"]["deliver"]
    assert "claunch-sq0g4" in r["why"]
    for tool in ("plan_set", "plan_get", "plan_node"):
        assert tool in r["text"] and tool in plan_mcp.TOOL_NAMES


def test_stance_rule_names_the_contract_values():
    text = _stance_text()
    for word in AXES + LEVELS + CLASSES + RULINGS + ("invariants", "stance", "reopen", "PLAN AGREED"):
        assert word in text, word


def test_stance_rule_defines_every_axis_level_cell():
    """Nine cells: each axis block lists each level on its own bullet line."""
    text = _stance_text()
    matrix = text.split("수준별 행동")[1].split("── 3.")[0]
    block = None
    seen = {}
    for line in matrix.splitlines():
        stripped = line.strip()
        if stripped in AXES:
            block = stripped
            continue
        for level in LEVELS:
            if block and stripped.startswith(f"· {level}:"):
                seen.setdefault(block, []).append(level)
    assert seen == {axis: list(LEVELS) for axis in AXES}


def test_stance_standard_cells_point_at_the_existing_rules():
    text = _stance_text()
    assert "규칙 plan-panel" in text and "규칙 scope-discipline" in text


def test_stance_rule_keeps_the_scope_boundary_above_the_level():
    text = _stance_text().split("── 3.")[1].split("── 4.")[0]
    assert "scope-discipline" in text and "게이트" in text and "불변식" in text


def test_stance_rule_caps_judgment_items_and_forwards_parent_agreement():
    text = _stance_text()
    assert "5개 이하" in text
    assert "obvious로 쓰고" in text and "PLAN AGREED" in text


def test_planning_nodes_write_both_sections_and_done_when_requires_them():
    nodes = _worker()["nodes"]
    for name in ("coding-plan", "plan-seed"):
        assert "plan-stance" in nodes[name]["prompt"], name
        assert "불변식" in nodes[name]["done_when"] and "수준" in nodes[name]["done_when"], name


def test_plan_panel_points_at_the_stance_rule():
    text = _worker()["rules"]["plan-panel"]["text"]
    assert "plan-stance" in text and "CHANGED your plan's stance" in text


def test_returns_and_gates_of_the_planning_nodes_are_unchanged():
    nodes = _worker()["nodes"]
    assert nodes["plan-seed"]["returns"] == {"ok": {"plan_waiting": "int?"}}
    assert set(nodes["coding-plan"]["returns"]["ok"]) == {
        "brief", "plan_waiting", "difficulty", "recommend", "why", "thread_id"}


def test_coordinator_writes_both_sections_and_hands_agreed_values_to_children():
    doc = _coordinator()
    rule = doc["rules"]["coordinator-plan"]["text"]
    assert "plan-stance" in rule and "PLAN AGREED" in rule
    assert "pending" in rule and "revision_requested" in rule
    assert "불변식" in doc["nodes"]["align"]["prompt"] and "불변식" in doc["nodes"]["align"]["done_when"]
    assign = doc["procedures"]["coordinate-issue"]["nodes"]["assign"]
    assert "PLAN AGREED" in assign["prompt"] and "PLAN AGREED" in assign["done_when"]
    # the reuse branch (step 2) ends the task, so the hand-over comes before it
    assert assign["prompt"].index("합의값 전달") < assign["prompt"].index("2. 재사용이면")


def test_child_spawn_task_points_at_the_agreement_comment():
    doc = yaml.safe_load((V2 / "improv-child-spawn-v2.yaml").read_text(encoding="utf-8"))
    prompt = doc["procedures"]["child-spawn"]["nodes"]["spawn"]["prompt"] if "procedures" in doc else doc["nodes"]["spawn"]["prompt"]
    assert "PLAN AGREED" in prompt


def test_handover_includes_adopted_obvious_items():
    coord = yaml.safe_load((V2 / "improv-coordinator-v2.yaml").read_text(encoding="utf-8"))
    plan = coord["rules"]["coordinator-plan"]["text"]
    assign = coord["procedures"]["coordinate-issue"]["nodes"]["assign"]["prompt"]
    for text in (plan, assign):
        assert "채택된 자명" in text and "동의한 항목" in text
        assert "사용자가 판정(동의)한 항목만" not in text


def test_coordinator_carries_the_writing_criteria_itself():
    # the coordinator definition does not include improv-worker-v2, so the criteria
    # must be in a rule delivered to its align and assign nodes
    doc = _coordinator()
    rule = doc["rules"]["coordinator-plan"]
    assert "improv-worker-v2" not in (doc.get("include") or [])
    assert {"align", "assign"} <= set(rule["deliver"])
    text = rule["text"]
    for word in AXES + LEVELS + CLASSES + ("5개 이하", "수준별 행동은 구현하는"):
        assert word in text, word
    worker = _stance_text()
    assert "5개 이하" in worker


#: claunch-sq0g4.5: judgment is classified by the effect of the user's answer, not by the
#: shape of the sentence. Both the worker rule and the coordinator rule carry the criteria.
def _criteria_texts():
    return {
        "worker plan-stance": _stance_text(),
        "coordinator-plan": _coordinator()["rules"]["coordinator-plan"]["text"],
    }


@pytest.mark.parametrize("name", ["worker plan-stance", "coordinator-plan"])
def test_judgment_needs_all_three_conditions_and_the_old_shape_rule_is_gone(name):
    text = _criteria_texts()[name]
    assert "판단이 갈리면 judgment" not in text
    assert "좁히거나 해석한 문장" not in text
    assert "사용자의 답이 결과물을 바꾸는가" in text
    for condition in ("(1) 범위 안에서", "(2) 어느 안을 고르느냐에 따라 결과물이 달라진다", "(3) 되돌리는 비용이 크거나 사용자만 아는 사실"):
        assert condition in text, condition
    assert "모두 성립할 때만" in text
    assert "0건이 보통" in text and "2~3건" in text and "5개 이하" in text


@pytest.mark.parametrize("name", ["worker plan-stance", "coordinator-plan"])
def test_judgment_detail_order_and_alternative_are_required(name):
    text = _criteria_texts()[name]
    assert "첫 줄에 무엇을 묻는지 쉬운 말로" in text
    order = ("다른 안", "그 안의 리스크", "나중에 바꿀 수 있는지", "측정 수치와 출처는 그")
    positions = [text.index(word, text.index("첫 줄에 무엇을 묻는지")) for word in order]
    assert positions == sorted(positions)
    assert "다른 안이 없으면 이 항목은 judgment가 아니다" in text


@pytest.mark.parametrize("name", ["worker plan-stance", "coordinator-plan"])
def test_premises_choices_and_reversible_readings_are_not_invariants(name):
    text = _criteria_texts()[name]
    assert "기본 전제와 조건부 질문" in text
    assert "측정 단계가" in text and "decision으로 올린다" in text
    assert "둘 이상의 안 중 하나를 고르는" in text and "effect(기대 효과)와 risk(리스크)" in text
    # the reversible reading: a default decision when an alternative exists, a note line otherwise
    assert "판단이 갈려도 되돌릴 수 있는 해석" in text
    assert "`default: true`를 붙인 decision" in text and "`rejected`" in text
    assert "「세션의 해석: …」" in " ".join(text.split())
    reading = " ".join(text.split("판단이 갈려도 되돌릴 수 있는 해석")[1].split())
    assert "conservative" in reading
    # a reading only becomes a decision when the answer changes the result (plan-panel)
    assert "어느 안이냐에 따라 결과물이 달라지면" in reading
    assert "결과물이 달라지지" in reading and "decision도" in reading
    # other repositories' cases do not belong in the canonical rule
    assert "옛 저장소" not in text and "265" not in text


@pytest.mark.parametrize("name", ["worker plan-stance", "coordinator-plan"])
def test_judgment_invariant_is_answerable_by_agree_revise_or_exclude(name):
    text = _criteria_texts()[name]
    assert "동의·수정 요청·제외로 답할 수 있는" in text
    assert "여러 안에서 고르는 항목은 그 셋으로 답할 수 없으므로" in text


def test_worker_implementation_branching_points_to_the_decision_route():
    text = _stance_text().split("── 5.")[1]
    assert "불변식에 쓰지 않는 것" in text and "decision으로 올린다" in text
