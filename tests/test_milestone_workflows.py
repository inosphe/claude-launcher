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
        used |= set(re.findall(r"`G (\w+)", text(name)))
    # status is a read: design reads the run's 설계 기준 line from it.
    assert used == {"design", "wait", "status", "packet"}
    assert used <= PLANNER_COMMANDS and not used & ANSWERS


def test_the_planner_is_called_over_http_and_never_through_planner_command():
    """Planner contract v2 (claunch-n73rk): the scope run and the scheduler
    call ``claunch milestone gds6`` (the planner's HTTP endpoints); no step
    runs ``planner.command``."""
    for name in NAMES:
        assert "<command>" not in text(name), name
    scope = " ".join(text("milestone-scope-v2").split())
    assert "`G` = `claunch milestone gds6 --spec ${params.spec}`" in scope
    sched = " ".join(text("milestone-scheduler-v2").split())
    assert "claunch milestone gds6 --spec ${data.inputs.spec} scan --root" in sched
    from claude_launcher import cli_milestone
    import argparse
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers(dest="cmd"))
    for op in PLANNER_COMMANDS:
        assert p.parse_args(["milestone", "gds6", "--spec", "s", op]).op == op
    for op in ANSWERS:
        with pytest.raises(SystemExit):
            p.parse_args(["milestone", "gds6", "--spec", "s", op])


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


def test_the_scope_run_takes_a_refused_design_or_an_old_packet_to_the_user():
    """claunch-60fzx/quu9f: gds6-worker exit 6 (an open old run on another
    base, gds6-szil.24.12) and a 409 go to the scheduler as they are; the
    run never picks the old run itself."""
    body = " ".join(text("milestone-scope-v2").split())
    assert "6 열린 옛 실행" in body
    design = " ".join(str(chart("milestone-scope-v2").nodes["design"].props["prompt"]).split())
    for want in ("6(열린 옛 실행)", "409", "옛 실행을 이어 쓰지 않는다", "「설계 거절」",
                 "「새 설계」", "「재사용 <run id>」", "사용자의 답 없이 옛 실행을 고르지 않는다",
                 "프레임 판"):
        assert want in design, want


def test_the_design_base_is_the_packets_own_and_not_the_rebase_sha():
    """The first run recorded the integration tip 0b9bb84 as the design base
    of a packet that was not designed on it."""
    nodes = chart("milestone-scope-v2").nodes
    design = " ".join(str(nodes["design"].props["prompt"]).split())
    assert "「설계 기준 — 실측 … · 브랜치 … · 커밋 …" in design
    assert "design_base" in str(nodes["design"].props.get("returns"))
    body = text("milestone-scope-v2")
    assert 'base_sha: "$result.design.value.design_base"' in body
    assert 'base_sha: "$result.rebase.value.base_sha"' not in body


def test_the_scheduler_holds_a_scope_while_it_asks_the_user():
    dispatch = " ".join(str(chart("milestone-scheduler-v2").nodes["dispatch"]
                            .props["prompt"]).split())
    assert "claunch milestone hold <범위>" in dispatch and "--release" in dispatch
    assert "묻기 **전에**" in dispatch
    assert "claunch milestone adopt <범위>" in dispatch
    assert "--reason" in dispatch and "스스로 재사용을 고르지 않는다" in dispatch
    build = " ".join(str(chart("milestone-scope-v2").nodes["build"].props["prompt"]).split())
    assert "사용자의 승인 항목" in build and "claunch milestone adopt" in build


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
    body = " ".join(text("milestone-scheduler-v2").split())
    for verb in ("build", "land", "freeze", "confirm"):
        assert f"claunch milestone {verb} --spec" in body, verb
    assert "sync" not in body.lower().replace("동기화", "")
    build = " ".join(str(nodes["build"].props["prompt"]).split())
    assert "WSL 종료나 데몬 정지를 제안하거나 실행하지 않는다" in build
    assert "`claunch milestone fail` 을 부르지 않는다" in build
    land = " ".join(str(nodes["land"].props["prompt"]).split())
    assert "push pending: n commits" in land and "--new-pr" in land


def test_outside_allowlist_partial_and_the_hold_card_are_in_the_prose():
    """claunch-84jf1: an edit outside the packet allowlist goes through
    ``claunch milestone outside``; partial is an unfinished function and an
    environment limit travels as ``unverified``; a hold card names a
    recommendation and who does what."""
    nodes = chart("milestone-scope-v2").nodes
    build = " ".join(str(nodes["build"].props["prompt"]).split())
    assert "claunch milestone outside ${params.issue}" in build
    for word in ("recorded", "excluded", "overlap", "pending", "unknown", "unverified", "MSVC"):
        assert word in build
    design = " ".join(str(nodes["design"].props["prompt"]).split())
    assert "허용 파일" in design
    # The reverse check (review of 52bad21e3): a later packet against files
    # another scope already recorded outside its allowlist.
    assert "claunch milestone outside ${params.issue} --spec ${params.spec} --check" in design
    for name in ("milestone-scope-v2", "milestone-worker-v2"):
        assert "unverified: str" in " ".join(text(name).split())
    assert 'unverified: "$result.build.value.unverified"' in text("milestone-scope-v2")
    dispatch = " ".join(str(chart("milestone-scheduler-v2").nodes["dispatch"]
                            .props["prompt"]).split())
    for want in ("--unverified", "권장안", "(권장)", "누가 무엇을 하는가",
                 "claunch beads create", "-t blocks", "허용 파일 밖 보고", "pending",
                 "outside --check"):
        assert want in dispatch, want
