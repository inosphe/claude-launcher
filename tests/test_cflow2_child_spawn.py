"""improv-coordinator-v2's difficulty routing slots and its child-spawn procedure
(claunch-az237.17), and improv-worker-v2's use of the same procedure
(claunch-day9l).

The coordinator declares three routing slots -- design, hard, easy -- and the
child a member issue gets is created by one sub procedure,
``improv-child-spawn-v2``: the assign task only judges the difficulty and the
relation and calls it. The procedure resolves the slot into a profile/model
(``claunch route-slot resolve``) and spawns with those values, so the agent
never has to remember which model to name.

The worker declares the same three slot names under its own id and calls the
same procedure with ``slot_owner: improv-worker-v2`` from the two places it
creates a sub-worker (the work procedure's implement task, wrapup's created-
issue settlement). Which workflow's slots are read is the ``slot_owner``
parameter; omitting it is the coordinator's.

Measured here: the declarations and their defaults, the settings card's view
of them, the resolve each difficulty lands on, the wiring between each caller
and the procedure, that the two slot sets are separate settings, and the rule
that a failed resolve still names a model -- a spawn without one is held for
the person and cancelled unanswered (``spawn_gate.expire``).
"""
from __future__ import annotations

import re

import yaml

from claude_launcher import store
from claude_launcher.cflow2 import check, layers
from claude_launcher.daemon import api, routing_slots
from claude_launcher.profile import create as create_profile

COORDINATOR = "improv-coordinator-v2"
WORKER = "improv-worker-v2"
WORK_PROC = "improv-work-v2"
CHILD_SPAWN = "improv-child-spawn-v2"
SLOTS = {"design": "large", "hard": "medium", "easy": "small"}
REQUIRED_PARAMS = {"board", "issue", "difficulty", "relation"}
# claunch-day9l: both default to what a coordinator caller gets; round_mode
# (claunch-zcimd) defaults to leaving the child's own judgment in place.
OPTIONAL_PARAMS = {"slot_owner": COORDINATOR, "stack": "", "round_mode": "auto"}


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
    # The four the coordinator has always passed are required; the two added
    # for improv-worker-v2 (claunch-day9l) default to what the coordinator
    # gets, so a caller that omits them resolves the coordinator's slots.
    assert set(callee.params) == REQUIRED_PARAMS | set(OPTIONAL_PARAMS)
    for name in REQUIRED_PARAMS:
        assert callee.params[name].get("required") is True, name
    for name in OPTIONAL_PARAMS:
        assert callee.params[name].get("required") is not True, name
        assert callee.params[name].get("default") == OPTIONAL_PARAMS[name], name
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


def test_the_route_and_spawn_nodes_read_the_slot_from_the_slot_owner_and_difficulty():
    """The slot id is interpolated from two parameters in both the node that
    resolves it and the node that spawns with it: the owner the caller named
    (claunch-day9l) and the difficulty. A literal workflow name there would
    send the worker's children to the coordinator's slots."""
    proc = _doc(CHILD_SPAWN)
    route = _find_node(proc, "route")["prompt"]
    spawn = _find_node(proc, "spawn")["prompt"]
    for prompt in (route, spawn):
        assert "${params.slot_owner}/${params.difficulty}" in prompt
        assert "improv-coordinator-v2/${params.difficulty}" not in prompt


def test_a_medium_model_preset_needs_no_person_approval():
    """hard's default tier is ``medium``; the deck's ``model_rule`` prose only
    names large/small, but the gate itself accepts all three presets -- so an
    unanswered spawn at that tier is still created (spawn_gate.expire)."""
    for preset in ("small", "medium", "large"):
        assert api._spawn_model_permission(None, "parent", {"model": preset}) == "", preset
    assert api._spawn_model_permission(None, "parent", {})  # no model: needs the person
    assert api._spawn_model_permission(None, "parent", {"model": "default"})


# ── improv-worker-v2: the same procedure, its own slots (claunch-day9l) ──────

def test_the_worker_declares_the_same_three_slots_under_its_own_id():
    """The worker's sub-worker slots carry the worker's id, so they are three
    more rows on the settings card and not aliases of the coordinator's. No
    start input: which one is used is decided per issue, by its difficulty."""
    chart = layers.load(WORKER)
    slots = chart.meta["routing_slots"]
    for name, model in SLOTS.items():
        decl = slots[name]
        assert decl["default"] == {"model": model}, name
        assert decl["input"] is None, name
        assert decl["model"] is True, name
        assert decl["label"].strip() and decl["help"].strip(), name
    assert not [f for f in check.check(chart) if f.level == "error"]


def test_the_workers_slots_leave_delegate_and_reviewer_as_they_were():
    """claunch-cvife.1 / claunch-diyqv fixed these two; the three new slots are
    added beside them, not in place of them."""
    slots = layers.load(WORKER).meta["routing_slots"]
    assert set(slots) == {"delegate", "reviewer", *SLOTS}
    assert slots["delegate"]["default"] == {"profile": "ds4", "model": "small"}
    assert slots["delegate"]["input"] == "delegate_route"
    assert slots["reviewer"]["default"] == {"model": "large"}
    assert slots["reviewer"]["input"] == "reviewer_route"


def test_the_coordinator_and_worker_slots_are_separate_settings():
    """Same slot names, different ids: a setting saved on one workflow's slot
    moves that workflow's resolve and leaves the other's on its default."""
    state = api._routing_slots_state()
    rows = {row["id"]: row for row in state["slots"]}
    for name in SLOTS:
        worker_row = rows[f"{WORKER}/{name}"]
        coord_row = rows[f"{COORDINATOR}/{name}"]
        assert worker_row["workflow"] == WORKER and worker_row["slot"] == name
        assert coord_row["workflow"] == COORDINATOR
        assert worker_row.get("undeclared") is not True
    _one_profile("ds4")
    worker_chart, coord_chart = layers.load(WORKER), layers.load(COORDINATOR)
    routing_slots.save({f"{WORKER}/hard": {"mode": "profile", "profile": "ds4",
                                           "model": "xlarge"}})
    worker = routing_slots.resolve(f"{WORKER}/hard", commit=False,
                                   decl=worker_chart.meta["routing_slots"]["hard"])
    coord = routing_slots.resolve(f"{COORDINATOR}/hard", commit=False,
                                  decl=coord_chart.meta["routing_slots"]["hard"])
    assert worker["ok"] and worker["source"] == "setting"
    assert worker["profile"] == "ds4" and worker["model"] == "xlarge"
    assert coord["ok"] and coord["source"] == "default", coord
    assert coord["model"] == "medium" and coord["profile"] == ""


def test_each_worker_difficulty_resolves_to_its_declared_default():
    chart = layers.load(WORKER)
    for name, model in SLOTS.items():
        out = routing_slots.resolve(f"{WORKER}/{name}", commit=False,
                                    decl=chart.meta["routing_slots"][name])
        assert out["ok"], (name, out)
        assert out["source"] == "default", name
        assert out["model"] == model, name
        assert out["profile"] == "", name  # the worker's own profile is kept


def _node(chart, label):
    """The one node of ``chart`` whose label is ``label``."""
    [node] = [n for n in chart.nodes.values() if n.label == label]
    return node


def test_the_worker_calls_the_procedure_from_work_and_wrapup_only():
    """The worker creates a sub-worker in two places -- the work procedure's
    implement task and wrapup's created-issue settlement -- and both do it by
    calling the procedure with their own id as the slot owner. The call stays
    inline for the same reason the coordinator's does (th-630137): the
    procedure is not forkable, and a quick-fork copy must not be the parent
    of the sessions it spawns."""
    worker, work = layers.load(WORKER), layers.load(WORK_PROC)
    for chart, label in ((worker, "wrapup"), (work, "implement")):
        node = _node(chart, label)
        assert node.get("calls") == [CHILD_SPAWN], label
        assert node.get("fork_calls") is not True, label
        prompt = " ".join(node.props["prompt"].split())
        assert f"procedure: `{CHILD_SPAWN}`" in prompt, label
        assert 'slot_owner: "improv-worker-v2"' in prompt, label
        assert f"{COORDINATOR}" not in prompt.replace(WORKER, ""), label
        # Neither caller spells the spawn's own arguments any more -- the
        # profile/model line and the ``worktree`` line are the procedure's.
        # (implement still *names* ``cflow_inputs`` to say which value the
        # procedure passes on as the child's start input; that is a
        # description of the procedure, not a spawn instruction.)
        for gone in ("profile 「", "model 「", "`worktree: <내 세션>-<요지>`",
                     "새 자식을 spawn `--issue <id>`로"):
            assert gone not in prompt, (label, gone)
    # implement, checked on its own (review 1, s7492-a): its delegation
    # section used to OPEN with "hand it to a child session now -- spawn
    # `--issue <id>`" and then say eleven lines later "this task does not
    # spawn directly" -- two opposite instructions in one prompt, and the
    # loop above never saw it because the one spawn phrase it forbids is
    # wrapup's. The sentence-level check is
    # ``test_implement_gives_no_direct_spawn_instruction``; what is pinned
    # here is that the hand-off is one instruction and is intact (a rewording
    # that dropped the ``flow_call`` and left the argument list behind it
    # read as prose and passed the phrase checks).
    implement_prompt = " ".join(
        _node(work, "implement").props["prompt"].split())
    assert "spawn `--issue" not in implement_prompt
    assert "지금 자식 세션에 넘긴다" not in implement_prompt
    assert implement_prompt.count(f"procedure: `{CHILD_SPAWN}`") == 1
    [handoff] = [m.start() for m in
                 re.finditer(re.escape(f"procedure: `{CHILD_SPAWN}`"), implement_prompt)]
    assert implement_prompt[handoff - len("`flow_call`("):handoff] == "`flow_call`("
    assert "with: {board:" in implement_prompt[handoff:handoff + 400]
    assert 'slot_owner: "improv-worker-v2"' in implement_prompt[handoff:handoff + 600]
    # implement is a procedure of its own, so nothing of it leaks into the
    # worker's own work task (that one calls improv-work-v2, nothing else).
    assert _node(worker, "work").get("calls") == [WORK_PROC]


def _implement_prompt_without_rule_text() -> str:
    """implement's prompt with the rule texts taken out. The ``spawn-pending``
    rule (approval waits, do not spawn twice) is appended to the compiled
    prompt and *describes* MCP ``spawn`` without instructing it; it must not
    be mistaken for an instruction. The texts come from the compiled chart's
    ``rules`` -- they may be declared in any file the procedure includes, so
    the test does not go looking in a definition for them -- and the removal
    is verified: a rule whose wording no longer matches the prompt fails here
    instead of slipping through."""
    chart = layers.load(WORK_PROC)
    node = _node(chart, "implement")
    prompt = " ".join(node.props["prompt"].split())
    for rid in node.get("rules") or []:
        rule = chart.rules[rid]
        if rule.get("when") is not None:
            continue  # conditional: not in this prompt unless its guard is true
        text = " ".join(rule["text"].split())
        assert text in prompt, f"rule {rid!r} text is not in implement's prompt"
        prompt = prompt.replace(text, " ")
    return prompt


def test_implement_gives_no_direct_spawn_instruction():
    """Every sentence of implement's own words that mentions spawning a child
    is the hand-off to the procedure, the statement that this task does not
    spawn, or a description of what another run or the procedure does --
    never "spawn it here"."""
    prompt = _implement_prompt_without_rule_text()
    own = [m.group(0) for m in re.finditer(r"[^.。]*spawn[^.。]*", prompt)]
    assert own, "implement no longer mentions spawning at all?"
    forbidden = ("spawn `--issue", "MCP `spawn`에", "MCP `spawn`(또는",
                 "`claunch spawn`에", "지금 자식 세션에 넘긴다",
                 "`claunch spawn`으로 자식을", "MCP `spawn`을 부르고")
    for sentence in own:
        for phrase in forbidden:
            assert phrase not in sentence, (phrase, sentence.strip()[:160])
    assert any("직접 부르지 않는다" in s for s in own)
    assert any(f"procedure: `{CHILD_SPAWN}`" in s for s in own)


def test_wrapup_hands_the_new_child_to_the_procedure_as_independent():
    """wrapup's settlement used to say ``spawn --issue <id>``; it now names the
    procedure and the relation a settlement child always has (it lands on the
    leader's queue, not on this worker's stack)."""
    prompt = " ".join(_node(layers.load(WORKER), "wrapup").props["prompt"].split())
    assert "relation: independent" in prompt
    assert "slot_owner: \"improv-worker-v2\"" in prompt
    assert "새 자식을 spawn `--issue <id>`로 세운다" not in prompt
    # the label the daemon reads off the issue is still what it was
    assert "--add-label delegated" in prompt


def test_implement_passes_the_stack_only_for_a_stacked_child():
    """The relation is judged in implement (claunch-yq80p.9); a stacked child
    is cut on the stack branch, which the procedure does when it is given the
    branch name and not otherwise."""
    node = _node(layers.load(WORK_PROC), "implement")
    prompt = " ".join(node.props["prompt"].split())
    assert 'stack: <stacked면 "<내 세션>-stack", independent면 "">' in prompt
    assert "stack side 런을 세운다" in prompt


def test_the_procedure_cuts_a_stacked_child_on_the_stack_branch():
    """``stack`` names the branch: given, the spawn carries ``rebase_onto`` and
    the three task lines a stack worker needs; empty, the child is independent
    and nothing of the stack is passed. The prompt is compared with its runs of
    whitespace folded -- how the yaml wraps a sentence is not the contract."""
    proc = _doc(CHILD_SPAWN)
    assert proc["params"]["stack"]["default"] == ""
    spawn = " ".join(_find_node(proc, "spawn")["prompt"].split())
    assert "rebase_onto: ${params.stack}" in spawn
    assert "통합 대상 = 그 브랜치" in spawn          # the three task lines
    assert "완료 보고·착지 요청 수신자 = 나" in spawn
    assert "비었지 않으면 stacked 자식이다" in spawn
    assert "비었으면 independent 자식이다" in spawn


def test_the_picker_passes_its_own_slot_owner_and_the_coordinator_does_not():
    """Both coordinators declare design/hard/easy under their own id, so each
    has to name which set the procedure reads (claunch-day9l.1). The picker
    declares slots nothing read for as long as its assign omitted
    ``slot_owner``: the procedure defaulted to improv-coordinator-v2's slots
    and a setting saved for the picker's was never applied. The
    improv-coordinator-v2 caller keeps omitting it -- the default is its own
    id, and that call is unchanged. Prompts are compared with runs of
    whitespace folded."""
    picker = "improv-coordinator-picker-v2"
    assert {n for n in ("design", "hard", "easy")} <= set(
        _doc(picker)["routing_slots"])
    chart = layers.load(picker)
    assign = next(n for n in chart.nodes.values() if n.label == "assign")
    assert assign.get("calls") == [CHILD_SPAWN]
    assert assign.get("fork_calls") is not True
    prompt = " ".join(assign.props["prompt"].split())
    assert "procedure: `improv-child-spawn-v2`" in prompt
    assert f'slot_owner: "{picker}"' in prompt
    assert f"slot `{picker}/<난이도>`" in prompt
    assert "inline" in prompt
    # The procedure resolves the slot under the owner the caller named.
    route = " ".join(
        _find_node(_doc(CHILD_SPAWN), "route")["prompt"].split())
    assert "claunch route-slot resolve ${params.slot_owner}/${params.difficulty}" in route
    # The non-picker coordinator's call is the one that omits the parameter.
    # Its node body is read raw: the compiled prompt also carries the texts of
    # the node's rules, and a word a rule uses says nothing about the call.
    own = " ".join(_find_node(_doc(COORDINATOR), "assign")["prompt"].split())
    assert "procedure: `improv-child-spawn-v2`" in own
    assert "slot_owner" not in own
    assert _doc(CHILD_SPAWN)["params"]["slot_owner"]["default"] == COORDINATOR


def test_round_mode_is_passed_only_when_it_is_not_auto():
    """claunch-zcimd: the milestone scheduler's one-off child is fixed to an
    investigation round through the child's start input. ``auto`` passes
    nothing, so every caller that omits the parameter spawns as before."""
    proc = _doc(CHILD_SPAWN)
    assert proc["params"]["round_mode"]["default"] == "auto"
    spawn = " ".join(_find_node(proc, "spawn")["prompt"].split())
    assert "「${params.round_mode}」가 auto가 아니면" in spawn
    assert "`round_mode: ${params.round_mode}`를 더한다" in spawn
    assert "auto면 싣지 않는다" in spawn
