"""improv-coordinator-v2's difficulty routing slots and its child-spawn procedure
(claunch-az237.17).

The coordinator declares three routing slots -- design, hard, easy -- and the
child a member issue gets is created by one sub procedure,
``improv-child-spawn-v2``: the assign task only judges the difficulty and the
relation and calls it. The procedure resolves the slot into a profile/model
(``claunch route-slot resolve``) and spawns with those values, so the agent
never has to remember which model to name.

Measured here: the declaration and its defaults, the settings card's view of
it, the resolve each difficulty lands on, the wiring between assign and the
procedure, and the rule that a failed resolve still names a model -- a spawn
without one is held for the person and cancelled unanswered
(``spawn_gate.expire``).
"""
from __future__ import annotations

import yaml

from claude_launcher import store
from claude_launcher.cflow2 import check, layers
from claude_launcher.daemon import api, routing_slots
from claude_launcher.profile import create as create_profile

COORDINATOR = "improv-coordinator-v2"
CHILD_SPAWN = "improv-child-spawn-v2"
SLOTS = {"design": "large", "hard": "medium", "easy": "small"}


def _one_profile(name: str) -> None:
    """A profile that can launch, so a saved slot setting validates."""
    def _mutate(doc: dict) -> None:
        doc.setdefault("providers", {})["ds"] = {
            "api_key": "k",
            "endpoints": {"anthropic": "https://ds.example.com"},
            "models": {"default": "ds4", "small": "ds4", "medium": "ds4",
                       "large": "ds4-pro"},
        }

    store.update(_mutate)
    prof = create_profile(name)
    store.set_profile_field(prof.name, "provider", "ds")


def _doc(name: str) -> dict:
    return yaml.safe_load((layers.package_dir() / f"{name}.yaml").read_text(encoding="utf-8"))


def _find_node(tree, name):
    """The node named ``name`` anywhere in a definition (procedures nest them)."""
    if isinstance(tree, dict):
        node = tree.get(name)
        if isinstance(node, dict) and "prompt" in node:
            return node
        for value in tree.values():
            hit = _find_node(value, name)
            if hit is not None:
                return hit
    elif isinstance(tree, list):
        for value in tree:
            hit = _find_node(value, name)
            if hit is not None:
                return hit
    return None


def test_the_coordinator_declares_the_three_difficulty_slots():
    chart = layers.load(COORDINATOR)
    slots = chart.meta["routing_slots"]
    assert set(slots) == set(SLOTS)
    for name, model in SLOTS.items():
        decl = slots[name]
        assert decl["default"] == {"model": model}, name
        assert decl["label"].strip(), name
        assert decl["help"].strip(), name
        assert decl["model"] is True, name
    assert not [f for f in check.check(chart) if f.level == "error"]


def test_each_difficulty_resolves_to_its_declared_default():
    """No setting stored: the declaration's own default is what a spawn gets."""
    chart = layers.load(COORDINATOR)
    for name, model in SLOTS.items():
        out = routing_slots.resolve(f"{COORDINATOR}/{name}",
                                    decl=chart.meta["routing_slots"][name],
                                    commit=False)
        assert out["ok"], (name, out)
        assert out["source"] == "default", name
        assert out["model"] == model, name
        assert out["profile"] == "", name  # the coordinator's own profile is kept


def test_the_settings_card_lists_the_three_slots_and_saves_one():
    """The Routing slots card reads ``declared()`` -- so the declaration alone
    puts the rows there, and a PUT round-trips through the store."""
    state = api._routing_slots_state()
    rows = {row["id"]: row for row in state["slots"]}
    for name, model in SLOTS.items():
        row = rows[f"{COORDINATOR}/{name}"]
        assert row["workflow"] == COORDINATOR and row["slot"] == name
        assert row["default"] == {"model": model}
        assert row.get("undeclared") is not True
    _one_profile("ds4")
    routing_slots.save({f"{COORDINATOR}/hard": {"mode": "profile", "profile": "ds4",
                                                "model": "large"}})
    again = {row["id"]: row for row in api._routing_slots_state()["slots"]}
    assert again[f"{COORDINATOR}/hard"]["setting"] == {
        "mode": "profile", "profile": "ds4", "model": "large"}
    out = routing_slots.resolve(f"{COORDINATOR}/hard",
                                decl=layers.load(COORDINATOR).meta["routing_slots"]["hard"],
                                commit=False)
    assert out["source"] == "setting" and out["model"] == "large"


def test_assign_only_calls_the_child_spawn_procedure():
    """The child-creation steps live in the procedure; assign declares the call
    and carries nothing of the procedure's own spawn instructions.

    The call stays INLINE on purpose (review, th-630137): a quick-fork copy
    would be the parent of the sessions this procedure spawns, and the copy
    ends with the call -- so the member worker's own gates
    (parent-plan-accept, end-decision, peer-review) would go to a dead session
    instead of the coordinator. So neither ``fork_calls`` nor ``forkable`` may
    come back without also settling where the spawned child's parent is."""
    chart = layers.load(COORDINATOR)
    assign = next(n for n in chart.nodes.values() if n.label == "assign")
    assert assign.get("calls") == [CHILD_SPAWN]
    assert assign.get("fork_calls") is not True
    callee = layers.load(CHILD_SPAWN)
    assert callee.kind == "procedure"
    assert callee.meta.get("forkable") is not True
    assert not [f for f in check.check(callee) if f.level == "error"]
    assert set(callee.params) == {"board", "issue", "difficulty", "relation"}
    for name, decl in callee.params.items():
        assert decl.get("required") is True, name
    # The caller reports the two values it carries on; the procedure is where
    # the rest of the record is written.
    assert set(assign.get("returns")["ok"]) == {"owner", "evidence"}
    prompt = " ".join(assign.props["prompt"].split())
    assert f"procedure: `{CHILD_SPAWN}`" in prompt
    assert "cflow_inputs" not in prompt  # that line is the procedure's now
    assert "spawn-request" in prompt       # it still tells where the name comes from
    assert "inline" in prompt              # the call is driven here, not by a fork


def test_the_relation_parameter_carries_the_callers_judgment_not_a_default():
    """claunch-7l7z7: improv-worker-v2 no longer defaults ``relation`` to
    stacked, so the procedure must not tell the coordinator that omitting it
    is safe or that a default fills it. The caller's judgment is the only
    source; a child that already holds the value writes nothing at intake."""
    proc = _doc(CHILD_SPAWN)
    decl = proc["params"]["relation"]
    assert decl["required"] is True
    assert "기본값은 stacked" not in decl["description"]
    spawn = _find_node(proc, "spawn")["prompt"]
    assert "기본값은 stacked" not in spawn
    assert "cflow_inputs: {issue: ${params.issue}, relation: ${params.relation}}" in spawn
    assert "다시 판단하지 않는다" in spawn


def test_the_route_and_spawn_nodes_read_the_slot_from_the_difficulty():
    """The slot id is interpolated from the difficulty parameter in both the
    node that resolves it and the node that spawns with it."""
    proc = _doc(CHILD_SPAWN)
    route = _find_node(proc, "route")["prompt"]
    assert "improv-coordinator-v2/${params.difficulty}" in route
    spawn = _find_node(proc, "spawn")["prompt"]
    assert "improv-coordinator-v2/${params.difficulty}" in spawn


def test_a_medium_model_preset_needs_no_person_approval():
    """hard's default tier is ``medium``; the deck's ``model_rule`` prose only
    names large/small, but the gate itself accepts all three presets -- so an
    unanswered spawn at that tier is still created (spawn_gate.expire)."""
    for preset in ("small", "medium", "large"):
        assert api._spawn_model_permission(None, "parent", {"model": preset}) == "", preset
    assert api._spawn_model_permission(None, "parent", {})  # no model: needs the person
    assert api._spawn_model_permission(None, "parent", {"model": "default"})
