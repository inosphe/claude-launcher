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
    assert "bd ready --parent <에픽> --unassigned --type task" in body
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


# --------------------------------------------------------------------------- #
# several hosts (claunch-u5ql1): delegation to a host's own sub-lead, results
# in by push and exact fetch, never a path or a cross-daemon spawn
# --------------------------------------------------------------------------- #

def _prompt(name, node):
    return " ".join(str(chart(name).nodes[node].props["prompt"]).split())


def test_the_scheduler_delegates_a_scope_to_a_hosts_sub_lead():
    assert "\n  hosts:\n    type: string\n" in text("milestone-scheduler-v2")
    dispatch = _prompt("milestone-scheduler-v2", "dispatch")
    for want in ("--host <호스트>", "--to <sub-lead>", "${data.inputs.hosts}",
                 "--integration", "fast-forward 만, master 에는 올리지 않는다",
                 "@ <그 호스트>"):
        assert want in dispatch, want


def test_every_result_comes_in_by_worker_ref_and_an_exact_fetch():
    dispatch = _prompt("milestone-scheduler-v2", "dispatch")
    assert "--worker-sha <워커 SHA> --worker-ref <결과 브랜치>" in dispatch
    assert "NOT FOUND <sha> @" in dispatch and "범위 실패로 세지 않는다" in dispatch
    build = _prompt("milestone-scope-v2", "build")
    assert "claunch milestone publish --spec ${params.spec}" in build
    assert "호스트와 관계없이 언제나" in build
    body = text("milestone-scope-v2")
    assert 'worker_ref: "$result.build.value.worker_ref"' in body
    for name in ("milestone-scope-v2", "milestone-worker-v2"):
        assert "worker_ref: str" in " ".join(text(name).split()), name
    report = _prompt("milestone-worker-v2", "report")
    assert "@ <remote>/<결과 브랜치(worker_ref)>" in report


def test_a_scope_on_another_host_designs_by_contract_v3_and_same_host_by_root():
    design = _prompt("milestone-scope-v2", "design")
    assert "--root ${result.rebase.value.workdir}" in design
    assert "--remote <remote> --sha <그 sha>" in design and "gds6-cvgj" in design
    rebase = _prompt("milestone-scope-v2", "rebase")
    assert "${params.repo}" in rebase and "scope/${params.issue}" in rebase


def test_a_same_machine_scope_cuts_from_the_local_branch_without_a_fetch():
    # hosts empty: the scheduler never publishes the integration branch, so a
    # fetch of it from the remote exits 128 (reviewer-u5ql1, 327d573c2)
    rebase = _prompt("milestone-scope-v2", "rebase")
    same, other = rebase.split("· 다른 호스트의 클론:")
    assert "스케줄러의 클론" in same and "로컬 브랜치 `${params.branch}` 의 HEAD 를 쓴다" in same
    assert "fetch 하지 않는다" in same and "128" in same
    assert "`git -C <repo> fetch <remote> ${params.branch}`" in other
    assert "`git -C <repo> fetch" not in same


def test_the_scheduler_publishes_the_integration_head_before_the_remote_build():
    build = _prompt("milestone-scheduler-v2", "build")
    publish = build.index("--integration --json")
    assert build.index("claunch milestone publish --spec") < publish
    assert "부르기 전에 통합 HEAD 를 원격에 올린다" in build
    assert "출력의 OK 줄이 없으면 빌드를 부르지 않고" in build


def test_the_host_sub_lead_spawns_its_own_workers_and_only_relays():
    nodes = chart("milestone-host-v2").nodes
    assert {"ready", "relay", "woke", "stopped"} <= set(nodes)
    assert nodes["wake"].type == "par"
    assert nodes["wake.stop"].props["criteria"] == ["silent"]
    relay = _prompt("milestone-host-v2", "relay")
    assert "`workflow: milestone-worker-v2`" in relay and "issue_pending: true" in relay
    assert "integrate·close·hold·adopt·decision 을 부르지 않는다" in relay
    assert "ls-remote" in relay
    body = text("milestone-host-v2")
    # no cross-daemon routes and no planner answer
    for word in ("peer cflow", "/api/daemon", "claunch milestone integrate"):
        assert word not in body, word
    assert not set(re.findall(r"`G (\w+)", body)) & ANSWERS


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
    dispatch = _prompt("milestone-scheduler-v2", "dispatch")
    for want in ("claunch milestone request open --spec ${data.inputs.spec}",
                 "`side: request`", "기다리지 않고 아래 배정으로 넘어간다",
                 "opened 가 false 면", "이 dispatch 는 요청으로 범위를 만들지 않는다"):
        assert want in dispatch, want
    body = text("milestone-scheduler-v2")
    assert "side('request')" not in body and "side:request:" not in body
    assert dispatch.index("request open") < dispatch.index("2. 배정")


def test_the_request_run_makes_a_direct_scope_only_through_the_command():
    """In scope: `request confirm --verdict in --paths` makes the direct scope
    (the command, not a hand `beads create`); out of scope ends with a notice
    only -- no session, no run."""
    prose = " ".join(" ".join(str(n.props.get("prompt") or "").split())
                     for n in chart("milestone-request-v2").nodes.values())
    for word in ("beads create", "spawn", "flow_start", "new-session", "gds6 design"):
        assert word not in prose, word
    answered = _prompt("milestone-request-v2", "answered")
    assert "--verdict in --paths <건드릴 파일...>" in answered
    assert "`--paths` 없이는 거절한다" in answered
    assert "세션을 띄우거나 런을 시작하지 않는다" in answered
    classify = _prompt("milestone-request-v2", "classify")
    assert "thread_ask" in classify and "(권장)" in classify
    assert "scope:direct" in classify and "허용 파일" in classify


def test_every_end_of_a_request_is_told_to_its_thread():
    notify = _prompt("milestone-request-v2", "notify")
    assert "thread_reply" in notify
    assert "범위가 되지 않고 끝났다(<how>): <이유>" in notify
    for how in ("out", "cancelled", "withdrawn", "expired"):
        assert how in notify, how
    assert "--how cancelled|withdrawn" in _prompt("milestone-request-v2", "answered")
    assert "${data.inputs.deadline_hours}" in _prompt("milestone-request-v2", "poll")


def test_the_request_notice_text_in_the_prose_is_the_commands():
    key = "mr-x"
    out = milestone.request_notice({"key": key, "how": "expired", "reason": "r"})
    assert out.startswith(f"요청 {key} 는 범위가 되지 않고 끝났다(expired)")
    assert milestone.request_notice({"key": key, "how": "scoped", "scope": "s9"}) \
        == f"요청 {key} 는 범위 s9 가 되었다."


def test_the_scope_run_skips_gds6_only_for_a_direct_scope():
    """The branch is one label (scope:direct, read by rebase). A scope
    without it keeps the planner road unchanged: design -> wait -> status ->
    packet, the DESIGN comment, outside --check."""
    nodes = chart("milestone-scope-v2").nodes
    assert "direct" in str(nodes["rebase"].props.get("returns"))
    rebase = _prompt("milestone-scope-v2", "rebase")
    assert "`scope:direct`" in rebase
    design = _prompt("milestone-scope-v2", "design")
    direct, planner = design.split("false 면 아래를 그대로 한다.", 1)
    assert "${result.rebase.value.direct}" in direct and "gds6 를 부르지 않는다" in direct
    assert "새 DESIGN 코멘트를 쓰지 않는다" in direct and "--check --json" in direct
    assert "`G" not in direct
    # the planner road, as it was
    for want in ("`G design --frame <범위의 frame>", "`G wait --run <run id>`",
                 "`G status --run <run id>`", "`G packet --run <run id>`",
                 "`DESIGN <run id> @", "claunch milestone outside ${params.issue} "
                 "--spec ${params.spec} --check --json"):
        assert want in planner, want
    assert "  - rebase\n  - design\n  - id: build-step\n" in text("milestone-scope-v2")
    build = _prompt("milestone-scope-v2", "build")
    assert "직접 범위(direct)는 패킷이 없다" in build
