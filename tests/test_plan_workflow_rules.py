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


#: claunch-sq0g4.5: the worker rule and the coordinator rule carry the same judgment
#: criteria (classification basis, the three conditions, the detail order, what a judgment
#: item can be answered with, the item count) and the block of what is not written as an
#: invariant (its heading and three bullets; claunch-sq0g4.7). The coordinator definition does not include
#: improv-worker-v2, so the block is written in both and the two copies are compared with
#: each other; no sentence of it is retyped here (test-policy #no-prose-asserts).
SHARED_CRITERIA_BULLETS = 9


def _bullets(text):
    """Bullets of a rule text with their continuation lines joined, and the heading lines
    (a line ending with a colon at the bullets' own indent)."""
    out, current, indent = [], None, None
    for line in text.splitlines():
        stripped = line.strip()
        depth = len(line) - len(line.lstrip())
        if stripped.startswith("· "):
            current, indent = [stripped], depth
            out.append(current)
        elif stripped and current is not None and depth > indent:
            current.append(stripped)
        else:
            current = None
            if stripped.endswith(":") and not stripped.startswith("──") and depth == indent:
                out.append([stripped])
    return [" ".join(" ".join(b).split()) for b in out]


def test_worker_and_coordinator_carry_the_same_judgment_criteria_block():
    import difflib

    worker = _bullets(_stance_text())
    coordinator = _bullets(_coordinator()["rules"]["coordinator-plan"]["text"])
    blocks = difflib.SequenceMatcher(None, worker, coordinator, autojunk=False).get_matching_blocks()
    shared = [b for b in blocks if b.size]
    size = sum(b.size for b in shared)
    assert size >= SHARED_CRITERIA_BULLETS, (
        "the criteria block differs between improv-worker-v2 plan-stance and "
        f"improv-coordinator-v2 coordinator-plan: shared run is {size} bullet(s)"
    )
