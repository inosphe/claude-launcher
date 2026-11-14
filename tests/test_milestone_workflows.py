"""The milestone scheduler/worker workflow pair (claunch-workspec-ready-dispatcher-uegb4.2).

⑦'s other half: the worker side has no route that answers a planner decision
-- no choice of its own, no call but the scope run, and no planner command
beyond scan/design/wait/status/packet in its prompts.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from claude_launcher import milestone
from claude_launcher.cflow2 import frontend

WORKFLOWS = Path(__file__).resolve().parents[1] / "src" / "claude_launcher" / "workflows" / "v2"
NAMES = ("milestone-scheduler-v2", "milestone-worker-v2", "milestone-scope-v2")
#: gds6-worker's commands (gds6 PR #23, issue-gen/bin/gds6-worker.mjs).
PLANNER_COMMANDS = {"scan", "design", "wait", "status", "packet"}
ANSWERS = {"answer", "approve", "reject", "skip", "next"}


def chart(name):
    return frontend.compile_file(WORKFLOWS / f"{name}.yaml")


def text(name):
    return (WORKFLOWS / f"{name}.yaml").read_text(encoding="utf-8")


@pytest.mark.parametrize("name", NAMES)
def test_each_definition_compiles(name):
    assert chart(name).nodes


def test_the_scheduler_has_its_steps_and_a_wake_race():
    nodes = chart("milestone-scheduler-v2").nodes
    assert {"locate", "prepare", "dispatch", "woke", "confirm", "stopped"} <= set(nodes)
    assert nodes["wake"].type == "par"


def test_the_worker_side_has_no_choice_and_calls_only_the_scope_run():
    for name in ("milestone-worker-v2", "milestone-scope-v2"):
        nodes = chart(name).nodes
        assert not [k for k, n in nodes.items() if n.type == "choose"], name
        calls = {k: n.props.get("calls") for k, n in nodes.items() if n.type == "task"}
        assert {k: v for k, v in calls.items() if v} == (
            {"scope": ["milestone-scope-v2"]} if name == "milestone-worker-v2" else {})


def test_the_worker_side_names_no_planner_answer_command():
    used = set()
    for name in ("milestone-worker-v2", "milestone-scope-v2"):
        used |= set(re.findall(r"<command> (\w+)", text(name)))
    assert used == {"design", "wait", "packet"}
    assert used <= PLANNER_COMMANDS and not used & ANSWERS


def test_the_scheduler_names_the_fixed_query_without_recursion():
    body = text("milestone-scheduler-v2")
    assert "br ready --parent <에픽> --unassigned --type task" in body
    assert "--recursive" not in body.replace("재귀 옵션", "")
    assert " ".join(milestone.ready_args("<에픽>")) in body.replace("\n#   ", " ")


def test_the_scope_run_works_in_its_own_worktree_of_the_planner_repo():
    """Sessions of a spec that names a workspace share it as their cwd
    (claunch-1yeul). The scope run cuts a worktree of the planner's repo
    per scope and never switches branches where it stands."""
    body = " ".join(text("milestone-scope-v2").split())
    assert "worktree add -B <작업 브랜치> <작업 디렉터리>" in body
    assert "$CLAUNCH_SCRATCH/scope-${params.issue}" in body
    assert "git switch -C" not in body
    assert "--root ${result.rebase.value.workdir}" in body
    rebase = chart("milestone-scope-v2").nodes["rebase"]
    assert "workdir" in str(rebase.props.get("returns"))
