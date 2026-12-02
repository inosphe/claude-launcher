"""The milestone scheduler/worker workflow pair (claunch-workspec-ready-dispatcher-uegb4.2).

⑦'s other half: the worker side has no route that answers a planner decision
-- no choice of its own, no call but the scope run, and a ``claunch milestone
gds6`` that refuses every answer command.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from claude_launcher import milestone
from claude_launcher.cflow2 import frontend

WORKFLOWS = Path(__file__).resolve().parents[1] / "src" / "claude_launcher" / "workflows" / "v2"
NAMES = ("milestone-scheduler-v2", "milestone-worker-v2", "milestone-scope-v2",
         "milestone-host-v2", "milestone-request-v2")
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


def test_the_planner_is_called_over_http_and_never_through_planner_command():
    """Planner contract v2 (claunch-n73rk): ``claunch milestone gds6`` (the
    planner's HTTP endpoints) takes the planner's read commands and refuses
    every answer command."""
    from claude_launcher import cli_milestone
    import argparse
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers(dest="cmd"))
    for op in PLANNER_COMMANDS:
        assert p.parse_args(["milestone", "gds6", "--spec", "s", op]).op == op
    for op in ANSWERS:
        with pytest.raises(SystemExit):
            p.parse_args(["milestone", "gds6", "--spec", "s", op])


def test_the_scope_run_works_in_its_own_worktree_of_the_planner_repo():
    """Sessions of a spec that names a workspace share it as their cwd
    (claunch-1yeul), so the scope run's rebase step returns the work
    directory of the worktree it cut for the scope."""
    rebase = chart("milestone-scope-v2").nodes["rebase"]
    assert "workdir" in str(rebase.props.get("returns"))


def test_the_design_base_is_the_packets_own_and_not_the_rebase_sha():
    """The first run recorded the integration tip 0b9bb84 as the design base
    of a packet that was not designed on it."""
    nodes = chart("milestone-scope-v2").nodes
    assert "design_base" in str(nodes["design"].props.get("returns"))
    body = text("milestone-scope-v2")
    assert 'base_sha: "$result.design.value.design_base"' in body
    assert 'base_sha: "$result.rebase.value.base_sha"' not in body


def test_the_wake_stop_choice_raises_no_dashboard_notice():
    """claunch-9s0qb: the scheduler's stop choice stays open through every wait
    and asks for no answer, so it must not stand on the corner card, the notice
    log, the waiting list or the bell badge -- ``criteria: [silent]``."""
    node = chart("milestone-scheduler-v2").nodes["wake.stop"]
    assert node.type == "choose"
    assert node.props["criteria"] == ["silent"]


def test_the_scheduler_builds_confirms_lands_and_freezes_after_integration():
    """claunch-mrfkg: build (only with a build_command) before the play check,
    landing by mode once the check is closed, MILESTONE ON MASTER, then the
    gds6 freeze. No ledger sync step (CHANGED 2026-11-16)."""
    nodes = chart("milestone-scheduler-v2").nodes
    assert {"build", "land", "land-woke", "freeze"} <= set(nodes)
    assert nodes["landing"].type == "loop" and nodes["land-wait"].type == "par"
    assert nodes["land-wait.stop"].props["criteria"] == ["silent"]


def _step_prose(name, step):
    """One step's prompt, with every line's indentation and wrapping removed."""
    node = chart(name).nodes[step]
    return " ".join(str(node.props.get("prompt") or "").split())


def test_a_deferred_scope_is_told_to_the_user_by_thread():
    """claunch-workspec-ready-dispatcher-uegb4 scope 4: a scope deferred at
    the failure limit leaves the assignment order and a person is told. The
    notice is no Python function -- it is the scheduler's instruction, in the
    ``dispatch`` step's integrate results, right after the ``failed`` result
    that carries ``deferred``. This pins that instruction's words (the
    ``claunch milestone fail`` one and the ``thread`` one), so removing them
    from the workflow turns this red."""
    prose = _step_prose("milestone-scheduler-v2", "dispatch")
    assert "deferred 가 true 면 범위가 미뤄졌다" in prose
    assert "사용자에게 thread 로 알린다" in prose
    # The sentence sits in the integrate results (after ``failed``), not
    # somewhere else in the step.
    failed_at = prose.index("- failed:")
    deferred_at = prose.index("deferred 가 true 면")
    held_at = prose.index("- held:")
    assert failed_at < deferred_at < held_at


def test_the_failure_limit_is_the_users_input_and_reaches_the_fail_command():
    """Scope 4's number is no constant in the prose: the scheduler input
    ``fail_limit`` (the user's, default 3) is what ``claunch milestone fail``
    is told to use. A person who wants two failures sets it to 2."""
    limit = chart("milestone-scheduler-v2").meta["inputs"]["fail_limit"]
    assert limit["default"] == 3 and list(limit["set_by"]) == ["user"]
    prose = _step_prose("milestone-scheduler-v2", "dispatch")
    assert "claunch milestone fail <범위> --kind worker" in prose
    assert "--limit ${data.inputs.fail_limit}" in prose
    # The unreachable planner is not a scope failure: it is never counted.
    assert "--kind unreachable" in prose and "범위 실패로 세지 않는다" in prose


def test_outside_allowlist_partial_and_the_hold_card_are_in_the_prose():
    """claunch-84jf1: an environment limit travels as ``unverified`` -- in
    both returns schemas and in the binding from the scope run's build."""
    for name in ("milestone-scope-v2", "milestone-worker-v2"):
        assert "unverified: str" in " ".join(text(name).split())
    assert 'unverified: "$result.build.value.unverified"' in text("milestone-scope-v2")


# --------------------------------------------------------------------------- #
# several hosts (claunch-u5ql1): delegation to a host's own sub-lead, results
# in by push and exact fetch, never a path or a cross-daemon spawn
# --------------------------------------------------------------------------- #

def test_the_scheduler_delegates_a_scope_to_a_hosts_sub_lead():
    assert "\n  hosts:\n    type: string\n" in text("milestone-scheduler-v2")


def test_every_result_comes_in_by_worker_ref_and_an_exact_fetch():
    body = text("milestone-scope-v2")
    assert 'worker_ref: "$result.build.value.worker_ref"' in body
    for name in ("milestone-scope-v2", "milestone-worker-v2"):
        assert "worker_ref: str" in " ".join(text(name).split()), name


def test_the_host_sub_lead_spawns_its_own_workers_and_only_relays():
    nodes = chart("milestone-host-v2").nodes
    assert {"ready", "relay", "woke", "stopped"} <= set(nodes)
    assert nodes["wake"].type == "par"
    assert nodes["wake.stop"].props["criteria"] == ["silent"]


def test_the_host_sub_lead_has_no_choice_but_its_silent_stop():
    nodes = chart("milestone-host-v2").nodes
    chooses = [k for k, n in nodes.items() if n.type == "choose"]
    assert chooses == ["wake.stop"]


# --------------------------------------------------------------------------- #
# a user's addition request (claunch-pirmt): the side run milestone-request-v2,
# an in-scope request as a direct scope with no gds6 frame (th-9914f6 m-3bc941f8)
# --------------------------------------------------------------------------- #

def test_the_request_side_run_compiles_and_is_declared_by_the_scheduler():
    nodes = chart("milestone-request-v2").nodes
    assert {"pick", "classify", "answered", "poll", "notify"} <= set(nodes)
    assert nodes["request-wake"].type == "par"
    assert chart("milestone-scheduler-v2").meta["sides"] == {"request": "milestone-request-v2"}


def test_dispatch_opens_the_request_and_never_waits_on_the_side_run():
    """While the side run asks the user, dispatch goes on to assignment: no
    node of the scheduler waits on side('request')."""
    body = text("milestone-scheduler-v2")
    assert "side('request')" not in body and "side:request:" not in body


def test_the_request_notice_text_in_the_prose_is_the_commands():
    key = "mr-x"
    out = milestone.request_notice({"key": key, "how": "expired", "reason": "r"})
    assert out.startswith(f"요청 {key} 는 범위가 되지 않고 끝났다(expired)")
    assert milestone.request_notice({"key": key, "how": "scoped", "scope": "s9"}) \
        == f"요청 {key} 는 범위 s9 가 되었다."


def test_the_scope_run_skips_gds6_only_for_a_direct_scope():
    """The branch is one value (``direct``, returned by rebase) and the
    design node still sits between rebase and build."""
    nodes = chart("milestone-scope-v2").nodes
    assert "direct" in str(nodes["rebase"].props.get("returns"))
    assert "  - rebase\n  - design\n  - id: build-step\n" in text("milestone-scope-v2")
