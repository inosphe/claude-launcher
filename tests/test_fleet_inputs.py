"""The launch-input definition every launch form reads (claunch-9t953).

``fleet.launch_inputs`` is the one place that says what a launch of a preset
asks for; the #/fleet launch tab and a proposal's modal render from it, and
``fleet.check_launch`` holds a launch body -- a person's or an agent's
proposal -- to it before anything expands.
"""

from __future__ import annotations

from claude_launcher import fleet

DEFAULT = fleet.load(fleet.BUILTIN[fleet.DEFAULT_NAME])
MILESTONE = fleet.load(fleet.BUILTIN[fleet.MILESTONE_NAME])


def _keys(doc):
    return [r["key"] for r in fleet.launch_inputs(doc)]


def test_every_param_and_group_of_the_preset_is_an_input():
    keys = _keys(DEFAULT)
    assert keys[:4] == ["project", "workspace", "mesh", "task"]
    for name in DEFAULT.get("params") or {}:
        assert f"params.{name}" in keys
    for g in fleet.groups(DEFAULT):
        assert f"profiles.{g['id']}" in keys
    assert "default_profile" in keys


def test_a_count_row_carries_the_params_range():
    rows = {r["key"]: r for r in fleet.launch_inputs(DEFAULT)}
    for name, p in (DEFAULT.get("params") or {}).items():
        row = rows[f"params.{name}"]
        assert row["kind"] == "count"
        assert (row["default"], row["min"], row["max"]) == \
            (p["default"], p.get("min", 0), p.get("max", fleet.MAX_COUNT))


def test_the_task_row_names_the_run_input_the_root_reads():
    # status reads the milestone from a milestone-epics input (claunch-n5fvj),
    # so it goes with the inputs.
    doc = {k: v for k, v in MILESTONE.items() if k not in ("inputs", "preflight", "status")}
    doc["root"] = {**MILESTONE["root"], "task_input": "spec"}
    assert fleet.validate(doc) == []
    task = next(r for r in fleet.launch_inputs(doc) if r["key"] == "task")
    assert task["required"] is True
    assert task["task_input"] == "spec"


def test_the_milestone_preset_asks_for_its_spec_as_a_declared_input():
    """claunch-85vet: the spec name is a declared input picked from the
    board's milestone epics, so the task row is optional."""
    rows = {r["key"]: r for r in fleet.launch_inputs(MILESTONE)}
    assert rows["task"]["required"] is False
    epic = rows["inputs.epic"]
    assert (epic["kind"], epic["required"], epic["candidates"]) == \
        ("choice", True, "milestone-epics")
    # The candidate test is the epic's, read from its planner block and
    # shown only (claunch-dwwyx): no field for it.
    assert "inputs.candidate_test" not in rows and "inputs.spec" not in rows


def test_a_launch_the_tab_sends_is_accepted():
    name = next(iter(DEFAULT.get("params") or {}), None)
    body = {"task": "goal", "project": "p", "workspace": "w", "mesh": "",
            "params": {name: DEFAULT["params"][name]["default"]} if name else {},
            "profiles": {fleet.groups(DEFAULT)[0]["id"]: "sr"},
            "default_profile": "sr"}
    assert fleet.check_launch(DEFAULT, body) == []


def test_a_member_handle_is_a_profile_key():
    handle = fleet.shape(DEFAULT)[-1]["handle"]
    assert fleet.check_launch(DEFAULT, {"task": "t", "profiles": {handle: "sr"}}) == []


def test_a_bad_launch_is_refused_field_by_field():
    name = next(iter(DEFAULT["params"]))
    hi = DEFAULT["params"][name].get("max", fleet.MAX_COUNT)
    errs = fleet.check_launch(DEFAULT, {
        "task": " ", "mesh": 3, "colour": "red",
        "params": {name: hi + 1, "nope": 1},
        "profiles": {"ghost": "sr"},
    })
    text = "\n".join(errs)
    assert "unknown key(s) colour" in text
    assert "mesh: must be a string" in text
    assert "task: the opening task" in text
    assert f"params.{name}: {hi + 1} is outside" in text
    assert "params.nope: the preset has no such param" in text
    assert "profiles.ghost" in text


def test_a_launch_that_is_not_an_object_is_refused():
    assert fleet.check_launch(DEFAULT, ["task"]) == ["launch: must be an object"]
