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
         "milestone-host-v2", "milestone-request-v2", "milestone-verify-v2",
         "improv-child-tend-v2")
#: gds6-worker's commands (gds6 PR #23, issue-gen/bin/gds6-worker.mjs).
PLANNER_COMMANDS = {"scan", "design", "wait", "status", "packet"}
#: A person's answers stay out of the wrapper. ``reject`` left this set when
#: ``milestone gds6 reject`` was added (claunch-ncqpn): it is a preview unless
#: --apply, and --apply passes the permissions table (milestone.reject).
ANSWERS = {"answer", "approve", "skip", "next"}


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
    assert nodes["wake"].type == "concurrent"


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
    every answer command; ``reject`` is the one answer it takes, gated."""
    from claude_launcher import cli_milestone
    import argparse
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers(dest="cmd"))
    for op in PLANNER_COMMANDS:
        assert p.parse_args(["milestone", "gds6", "--spec", "s", op]).op == op
    for op in ANSWERS:
        with pytest.raises(SystemExit):
            p.parse_args(["milestone", "gds6", "--spec", "s", op])
    assert p.parse_args(["milestone", "gds6", "--spec", "s", "reject"]).op == "reject"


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
    assert nodes["landing"].type == "loop" and nodes["land-wait"].type == "concurrent"
    assert nodes["land-wait.stop"].props["criteria"] == ["silent"]


def test_the_failure_limit_is_a_user_input_of_the_scheduler():
    """claunch-workspec-ready-dispatcher-uegb4 scope 4: the failure limit is
    the user's input (``fail_limit``, default 3), not a number in the prose.
    Read from the definition (test-policy ``#no-prose-asserts``): the value
    is asserted against the compiled chart's input schema, and no sentence
    of a prompt is retyped here. The person's notice for a deferred scope is
    a scheduler instruction only -- no node, run or code reads ``deferred``,
    so nothing in this repository can pin it (see the issue's SCOPE 4 GRAPH
    CHECK comment)."""
    limit = chart("milestone-scheduler-v2").meta["inputs"]["fail_limit"]
    assert limit["default"] == 3 and list(limit["set_by"]) == ["user"]


def test_outside_allowlist_partial_and_the_hold_card_are_in_the_prose():
    """claunch-84jf1: an environment limit travels as ``unverified`` -- in
    both returns schemas and in the binding from the scope run's build."""
    for name in ("milestone-scope-v2", "milestone-worker-v2"):
        assert "unverified: str" in " ".join(text(name).split())
    assert 'unverified: "$result.build.value.unverified"' in text("milestone-scope-v2")


def test_the_scope_worker_sends_its_user_asks_to_the_scheduler():
    """claunch-gejaa (user th-c3e992 m-947b97b2): the worker holding a scope
    owns its implementation (claunch-2h20a) but does not ask the user itself --
    the scope's human work (packet human_steps, a missing resource, an
    implementation decision inside the scope) goes to the scheduler as a
    ``USER ASK`` line; the scheduler holds, asks and relays the answer."""
    build = _prompt("milestone-scope-v2", "build")
    i = build.index("· 사람 몫(claunch-2h20a")
    part = build[i:build.index("· 범위 밖 전제를 발견")]
    for want in ("human_steps", "present=0", "사용자에게 직접 묻지 않고",
                 "`USER ASK ${params.issue} — <요지>`",
                 "`필요: <무엇이 필요한가(결정할 것 한 줄)>`", "`답하는 곳: <어디서 누르는가",
                 "`권장: <권장안 한 줄>`", "이 워커는 hold 를 걸지 않는다",
                 "`USER ANSWER ${params.issue} <스레드 id>/<답 메시지 id> — <답 요지>`",
                 "`답 반영 ${params.issue} <스레드 id> — <요지>`",
                 "결과 보고는 hold 가 풀린 뒤에만", "범위를 반납하거나 blocked 로 보고하지 않는다",
                 "parked"):
        assert want in part, want
    for gone in ("thread_open", "thread_ask", "flow_nudge", "hold 대행 요청", "(by <이 세션>)"):
        assert gone not in part, gone
    # what else still goes to the scheduler
    rest = part.split("그 밖의 질문")[1]
    for want in ("허용 파일 밖", "설계 거절", "범위 밖 전제", "gds6 연결 불가"):
        assert want in rest, want
    worker = _prompt("milestone-worker-v2", "scope")
    for want in ("human_steps", "`USER ASK <범위> — <요지>`", "반납하지 않는다",
                 "조정자인 스케줄러"):
        assert want in worker, want
    assert "claunch-2h20a" in text("milestone-worker-v2")


def test_the_scheduler_handles_a_workers_user_ask_from_hold_to_release():
    """claunch-gejaa: a ``USER ASK`` is the scheduler's to carry -- one item
    defines it: hold in its own name, a card in its own thread, DECISION,
    ``USER ANSWER`` back, release only on the worker's ``답 반영``. Other scopes
    go on to other workers meanwhile."""
    dispatch = _prompt("milestone-scheduler-v2", "dispatch")
    assert dispatch.count("· 워커의 사용자 질문") == 1
    i = dispatch.index("· 워커의 사용자 질문")
    part = dispatch[i:dispatch.index("· hold 카드")]
    steps = ("1) hold: `claunch milestone hold <범위> --reason \"user: <요지>\"`",
             "2) 카드:", "3) 답이 오면", "4) 전달: 워커에게 `USER ANSWER <범위>",
             "5) 끝: 워커가 `답 반영 <범위>")
    at = [part.index(s) for s in steps]
    assert at == sorted(at)
    for want in ("--release --reason \"user answered: <답 요지> (thread <스레드 id>)\"",
                 "이 줄을 받기 전에는 release 하지 않는다", "idle 워커", "parked",
                 "idle 만 고르는", "한 스레드에 범위별 카드로 모은다",
                 "비상 경로로 이미 올라간 질문은 다시 올리지 않는다",
                 "사용자 직접:"):
        assert want in part, want
    for gone in ("넛지하라고 돌려보낸다", "hold 대행 요청", "다시 묻지 않고"):
        assert gone not in part, gone


def test_a_workers_hold_takes_no_room_and_keeps_its_scope():
    """The behaviour the prose relies on (claunch-uaham, -rlta1): a held scope
    still assigned to its worker is neither active nor ready, and the worker
    is parked -- so a worker's own hold needs no new code."""
    st = {"decision": [], "held": ["s1"], "assignments": {"w1": ["s1"]}}
    out = milestone.workers(st, [{"name": "w1", "status": "running"},
                                 {"name": "w2", "status": "running"}])
    assert out["parked"] == ["w1"] and out["idle"] == ["w2"]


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
    assert nodes["wake"].type == "concurrent"
    assert nodes["wake.stop"].props["criteria"] == ["silent"]


def test_the_host_sub_lead_spawns_workers_with_the_beads_pack():
    """claunch-po8mi review (s1433-w-1): on a multi-host milestone the sub-lead
    creates workers itself with MCP ``spawn`` -- no delegation row, so the
    preset's ``prompt_packs`` never reach them. The relay instruction names the
    pack in the spawn body itself, the same default as the preset's w node."""
    relay = " ".join(chart("milestone-host-v2").nodes["relay"].props["prompt"].split())
    spawn = relay[relay.index("MCP `spawn`"):relay.index("시작 입력 workspace")]
    assert "`workflow: milestone-worker-v2`" in spawn
    assert "`prompt_packs: [beads]`" in spawn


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
    assert nodes["request-wake"].type == "concurrent"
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


# ── first scan and the integration push gate (claunch-cai4o) ──
#
# The first run (th-b024c8 m-be2886bb) called scan with the scheduler's local
# path (--root, contract v2) against a gds6 on another host and got HTTP 400.
# The first scan is now v3 after a person approves pushing the integration
# branch, and --root is kept for a loopback gds6 only.

T0 = 1_700_000_000.0
LOCATED = {"epic": "e-1", "integration_branch": "milestone/m1", "command": "claunch milestone gds6"}


class _Scheduler:
    """Drive milestone-scheduler-v2 by hand up to the schedule loop."""

    def __init__(self, tmp_path, monkeypatch):
        from claude_launcher.cflow2 import layers, runtime
        monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
        monkeypatch.setattr(runtime, "_launch", lambda fn, *args: fn(*args))
        self.rt = runtime
        self.kw = {"cwd": str(tmp_path), "scope": "sched-test"}
        self.st = runtime.start(layers.load("milestone-scheduler-v2"), caps={},
                                inputs={"spec": "m1"}, now=T0, **self.kw)

    def labels(self):
        return [t["label"].rsplit("/", 1)[-1] for t in self.st.get("tasks", [])]

    def choices(self):
        return {c["node"].rsplit("/", 1)[-1]: c for c in self.st.get("choices", [])}

    def report(self, label, outcome="ok", value=None):
        hit = [t for t in self.st["tasks"] if t["label"].rsplit("/", 1)[-1] == label]
        assert len(hit) == 1, (label, self.labels())
        self.st = self.rt.report(hit[0]["instance"], outcome, value or {}, now=T0,
                                 verify_runner=lambda *a: (0, "green", False), **self.kw)

    def select(self, option, caller="user", node="push-gate"):
        self.st = self.rt.select(node, option, "r", caller=caller, now=T0, **self.kw)

    def prepared(self, same_host):
        self.report("locate", value=LOCATED)
        self.report("prepare", value={"worktree": "w", "head": "a" * 40, "same_host": same_host})


def test_a_loopback_gds6_is_scanned_by_root_without_a_gate(tmp_path, monkeypatch):
    d = _Scheduler(tmp_path, monkeypatch)
    d.prepared(same_host=True)
    assert d.labels() == ["scan-local"] and "push-gate" not in d.choices()
    d.report("scan-local", value={"exit": 0})
    assert d.labels() == ["dispatch"]


def test_another_host_waits_on_a_person_for_the_integration_push(tmp_path, monkeypatch):
    d = _Scheduler(tmp_path, monkeypatch)
    d.prepared(same_host=False)
    gate = d.choices()["push-gate"]
    assert d.labels() == [] and gate["chooser"] in ("user", ["user"])
    assert [o["name"] for o in gate["options"]] == ["push", "base-only", "wait"]
    assert gate["options"][0]["description"].startswith("(권장)")
    d.select("push")
    assert d.labels() == ["scan-push"]
    d.report("scan-push", value={"remote": "origin", "sha": "b" * 40, "exit": 0})
    assert d.labels() == ["dispatch"] and "push-gate" not in d.choices()


def test_the_driver_cannot_approve_the_push(tmp_path, monkeypatch):
    d = _Scheduler(tmp_path, monkeypatch)
    d.prepared(same_host=False)
    with pytest.raises(Exception):
        d.select("push", caller="agent")
    assert d.labels() == [] and "push-gate" in d.choices()


def test_base_only_scans_without_a_push(tmp_path, monkeypatch):
    d = _Scheduler(tmp_path, monkeypatch)
    d.prepared(same_host=False)
    d.select("base-only")
    assert d.labels() == ["scan-base"]
    d.report("scan-base", value={"sha": "c" * 40, "exit": 0})
    assert d.labels() == ["dispatch"]


def test_wait_reopens_the_gate_until_a_scan_lands(tmp_path, monkeypatch):
    d = _Scheduler(tmp_path, monkeypatch)
    d.prepared(same_host=False)
    d.select("wait")
    assert d.labels() == ["scan-wait"]
    d.report("scan-wait", value={"scanned": False, "exit": 1})
    assert d.labels() == [] and "push-gate" in d.choices()
    d.select("wait")
    d.report("scan-wait", value={"scanned": True, "exit": 0})
    assert d.labels() == ["dispatch"]


def test_same_host_is_loopback_only():
    """Not a host-name or relay comparison: the first run was D09 -> relay -> D06."""
    prompt = chart("milestone-scheduler-v2").nodes["prepare"].props["prompt"]
    assert "loopback" in prompt and "127.0.0.1" in prompt and "::1" in prompt
    assert "추정하지 않는다" in prompt


def test_the_push_approval_is_this_runs_and_the_integration_branchs_only():
    nodes = chart("milestone-scheduler-v2").nodes
    push = nodes["scan-push"].props["prompt"]
    marker = "INTEGRATION PUSH APPROVED @ <remote>/<integration_branch> — run"
    assert marker in push and "publish --spec" in push and "--integration" in push
    assert "--remote <remote> --sha <sha>" in push
    dispatch = nodes["dispatch"].props["prompt"]
    assert marker in dispatch and "이 런의 id" in dispatch
    assert "다른 런이 남긴 코멘트는 승인이 아니다" in dispatch
    assert "scan skipped: integration push not approved" in dispatch
    gate = nodes["push-gate"].props
    assert "integration_branch" in gate["prompt"] and "master" in gate["prompt"]
    assert "master 는 올리지 않는다" in gate["options"][0]["description"]
    assert "scan --root" not in nodes["scan-push"].props["prompt"]


def test_publish_never_pushes_the_base_branch_even_for_the_scheduler():
    """The gate's scope (integration branch only) is enforced by the command too."""
    planner = {"base_branch": "master", "integration_branch": "milestone/m1"}
    for branch in ("master", "main"):
        with pytest.raises(milestone.MilestoneError):
            milestone.publish(planner, ".", branch, integration=True)


# --------------------------------------------------------------------------- #
# lazy workers (claunch-rlta1)
# --------------------------------------------------------------------------- #

def test_workers_are_classed_idle_active_or_parked():
    """A parked worker (every scope it holds waits on a decision or a hold)
    takes no room under concurrency but cannot take another scope
    (s1433 m-924e8ad0, sz-m1)."""
    st = {"assignments": {"w1": ["s-1"], "w2": ["s-2"], "w3": ["s-3", "s-4"]},
          "decision": ["s-2"], "held": ["s-3"]}
    sessions = [{"name": "w1", "status": "busy"}, {"name": "w2", "status": "idle"},
                {"name": "w3", "status": "idle"}, {"name": "w4", "status": "idle"},
                {"name": "gone", "status": "exited"}]
    out = milestone.workers(st, sessions, [{"max": 4, "live": 4}, {"max": 3, "live": 1}])
    assert (out["idle"], out["active"], out["parked"]) == (["w4"], ["w1", "w3"], ["w2"])
    assert out["room"] == 2
    assert milestone.workers(st, sessions)["room"] is None


def test_dispatch_spawns_into_the_delegation_and_reaps_idle_workers():
    dispatch = chart("milestone-scheduler-v2").nodes["dispatch"].props["prompt"]
    assert "claunch milestone workers" in dispatch
    assert "parked 워커는" in dispatch and "배정 후보가 아니다" in dispatch
    assert "workflow: milestone-worker-v2" in dispatch and "issue_pending: true" in dispatch
    assert "다른 필드를 주면 위임 밖" in dispatch
    assert "카드를 기다리지 않는다" in dispatch
    assert "idle 워커를 `kill` 로 끝낸다" in " ".join(dispatch.split())
    assert "active·parked 워커는 끝내지" in dispatch
    worker = chart("milestone-worker-v2").nodes["await-scope"].props["prompt"]
    assert "assignee 가 아직 이 세션이 아니면" in worker and "정리" in worker


def test_dispatch_reports_clerk_waits_by_reason_without_blaming_the_clerk():
    # claunch-rlta1 D2: the summary counts each reason; only clerk_pending is
    # the clerk's next record to clear.
    dispatch = " ".join(chart("milestone-scheduler-v2").nodes["dispatch"].props["prompt"].split())
    assert "clerk.reason_counts" in dispatch
    for word in ("server_blocked", "clerk_pending", "design_stopped", "unknown"):
        assert word in dispatch
    assert "서기 세션의 문제로 단정하지 않는다" in dispatch
    assert "clerk.errors" in dispatch


def test_wait_never_rescans_another_hosts_gds6_by_root():
    """#2239 review: --root to a gds6 on another host is the same 400 again."""
    nodes = chart("milestone-scheduler-v2").nodes
    wait = nodes["scan-wait"].props["prompt"]
    assert "loopback" in wait and "--remote <remote> --sha <그 SHA>" in wait
    assert "INTEGRATION PUSH APPROVED 코멘트를 남기지 않는다" in wait
    assert "scan 을 부르지 않는다" in wait and "scanned false" in wait
    desc = nodes["push-gate"].props["options"][2]["description"]
    assert "원격 끝이" in desc and "HEAD" in desc


def _prompt(name, node):
    return " ".join(chart(name).nodes[node].props["prompt"].split())


DECISION_HEAD = "`DECISION: <스레드 id>/<답 메시지 id> — <한 줄 요지>`"
DECISION_ITEMS = ("질문(스레드 id·질문 메시지 id)", "배경(무엇이 왜 막혔나)", "선택지 전부",
                  "고른 답(원문 그대로 인용하고, 답을 해석했으면 그 해석을 나란히 적는다",
                  "결정자(답한 사람", "이 결정이 바꾸는 것(파일·동작·후속 범위)")


def test_the_worker_writes_a_decision_only_for_a_question_put_to_it_directly():
    """claunch-po8mi (user th-acf77d m-9f094239, case th-32be5d), with the
    route of claunch-gejaa: the scheduler that asked writes the DECISION; the
    worker writes one only for exception 1 (the user asked the worker
    directly), with the same fixed first line and six items."""
    scope = _prompt("milestone-worker-v2", "scope")
    i = scope.index("결정 기록:")
    part = scope[i:i + 1600]
    assert "스케줄러가 전한 답의 DECISION 은 스케줄러가 이미 범위 일감에 썼다" in part
    assert "예외 1(사용자가 이 워커에게 직접 물었다)의 결정뿐이다" in part
    assert "그 답대로 작업하기 전에" in part
    assert "claunch beads comments add ${data.scope.issue}" in part
    assert "첫 줄은 " + DECISION_HEAD + " 로 고정한다" in part
    for want in DECISION_ITEMS:
        assert want in part, want
    assert "이미 있으면 다시 쓰지 않는다" in part
    report = _prompt("milestone-worker-v2", "report")
    assert "SCOPE REPORT 가 그 첫 줄(`DECISION: <스레드 id>/<메시지 id> — <요지>`)을 근거로 인용한다" in report
    # the scope run's ask procedure leaves the record to the scheduler
    build = _prompt("milestone-scope-v2", "build")
    j = build.index("3) 스케줄러가 `USER ANSWER")
    assert "스케줄러가 DECISION 을 이미 썼다" in build[j:j + 300]


def test_the_scheduler_records_the_answers_to_what_it_asked():
    dispatch = _prompt("milestone-scheduler-v2", "dispatch")
    i = dispatch.index("결정 기록(claunch-po8mi")
    part = dispatch[i:i + 1400]
    assert "그 답대로 처리하기 **전에**" in part
    assert "다른 스레드의 일반 메시지로 온 답" in part
    assert "범위에 대한 질문이면 그 범위 일감에" in part and "에픽에" in part
    assert "첫 줄은 " + DECISION_HEAD + " 로 고정한다" in part
    for want in DECISION_ITEMS:
        assert want in part, want
    assert "워커가 보낸 질문(USER ASK·결정 대기)의 답도 이 세션이 쓴다" in part
    assert "사용자가 워커에게 직접 물어 워커가 답한 결정(예외 1)만 워커가 쓴다" in part
    assert "DECISION 첫 줄을 근거로 인용한다" in part
    # the record is written before what the answer sets off
    assert i < dispatch.index("· 워커의 사용자 질문")


def test_a_decision_comment_is_not_read_as_a_decision_wait():
    """The fixed first line never parses as the decision-wait marker
    ``DECISION WAIT`` the state reads."""
    assert not "DECISION: th-1/m-2 — x".startswith(milestone.DECISION_WAIT)
    assert not "DECISION: th-1/m-2 — x".startswith(milestone.DECISION_CLEARED)


def test_who_may_add_issues_under_a_milestone():
    """claunch-po8mi (user th-acf77d m-6b4287c1): the scheduler adds scopes under
    the epic without asking and records each on the epic; the worker adds
    sub-issues only under its own scope and asks the scheduler for the rest."""
    for name in ("milestone-scheduler-v2", "milestone-worker-v2"):
        assert "th-acf77d m-6b4287c1, 2026-12-09" in text(name), name
    dispatch = _prompt("milestone-scheduler-v2", "dispatch")
    i = dispatch.index("스케줄러 판단의 범위 추가")
    part = dispatch[i:i + 700]
    assert "사용자에게 묻지 않고" in part
    assert "확인 chore 가 없으면(아직 만들지 않았거나 이미 닫혔다) blocks 를 건너뛴다" in part
    assert '`claunch beads create "<제목>" --type task --parent <에픽>`' in part
    assert "`MILESTONE SCOPE ADDED: <새 범위 id> — <사유>`" in part
    assert "MILESTONE SCOPE ADDED: <새 id> — partial 후속: <원 범위>" in dispatch
    scope = _prompt("milestone-worker-v2", "scope")
    assert "--parent ${data.scope.issue}` 로 하위 일감을 개수 제한 없이 만든다" in scope
    assert "에픽 직속 범위(다른 워커가 받을 일)가 필요하면 만들지 않고 스케줄러에게 요청한다" in scope


def test_open_sub_issues_hold_the_merge_and_the_worker_closes_them_first():
    dispatch = _prompt("milestone-scheduler-v2", "dispatch")
    i = dispatch.index("held 의 stage subissues")
    part = dispatch[i:i + 600]
    for want in ("시험·병합을 하지 않았고 세지 않았다", "commands", "`claunch beads close <id>`",
                 "partial 로 다시 보고", "같은 integrate 를 다시 부른다",
                 "대신 닫거나 에픽 직속으로 옮기지 않는다"):
        assert want in part, want
    assert dispatch.index("held 의 stage claimed") < i
    report = _prompt("milestone-worker-v2", "report")
    assert "하위 일감(`--parent ${data.scope.issue}` 로 만든 것)이 모두 닫혔는지" in report
    assert "held(stage subissues)" in report


# claunch-j6itv (user th-a7c270 m-43a67942, draft m-be588785): an approval or
# decision asked of the user goes out as a thread message -- terminal output
# and a mesh line alone do not reach the user. claunch-gejaa (user th-c3e992
# m-947b97b2): in a milestone that thread card is the scheduler's; a worker
# sends its asks to the scheduler, the coordinator milestone-worker-v2 names.
THREAD_RULE = ("결정할 것 한 줄", "답하는 곳(설계 진행 화면 주소, 에디터 경로, 명령)",
               "한 줄 권장안", "권장안을 첫 번째에 「(권장)」으로 둔다",
               "같은 스레드에 한 줄을 남긴다")
MESH_LINES = ("USER ASK", "결정 대기", "USER ANSWER", "답 반영")
ASK_TOOLS = ("thread_open", "thread_ask", "@user")


def test_every_milestone_definition_states_the_thread_rule_and_its_owner():
    for name in ("milestone-scheduler-v2", "milestone-worker-v2", "milestone-scope-v2"):
        body = text(name)
        assert "claunch-j6itv" in body and "th-a7c270 m-43a67942" in body, name
        assert "스레드 메시지" in body, name
        assert "claunch-gejaa" in body and "th-c3e992 m-947b97b2" in body, name


def test_the_coordinator_is_named_in_the_worker_definition_only():
    """The packs carry one general sentence; which session is the coordinator
    is written in milestone-worker-v2 alone, with the mesh line formats, the
    two exceptions and the fallback."""
    worker = text("milestone-worker-v2")
    i = worker.index("# 조정자는 스케줄러다 (claunch-gejaa")
    head = worker[i:worker.index("\nname:")] if "\nname:" in worker[i:] else worker[i:i + 4000]
    for want in ("`USER ASK <범위> — <요지>`", "`결정 대기 <범위> <설계 진행 화면 주소> — <질문 요지>`",
                 "`USER ANSWER <범위> <스레드 id>/<답 메시지 id> — <답 요지>`",
                 "`답 반영 <범위> <스레드 id> — <요지>`",
                 "# 1. 사용자가 이 워커에게 직접 물었으면", "# 2. gds6 `decision answer`",
                 "# 비상 경로: 스케줄러에 닿지 않을 때만", "`(thread <th-id>)`",
                 "`DECISION: terminal — <요지>`",
                 "`답 반영 <범위> terminal — 사용자 직접: <요지>`"):
        assert want in head, want
    for name in ("milestone-scope-v2", "milestone-scheduler-v2"):
        assert "milestone-worker-v2 머리 주석" in text(name), name
        assert "# 조정자는 스케줄러다 (" not in text(name), name


def test_scope_and_scheduler_use_the_worker_defined_line_prefixes():
    """claunch-gejaa (s1433 m-7f692f20): the mesh line formats are defined in
    milestone-worker-v2; the scope run and the scheduler use the same prefixes."""
    worker = text("milestone-worker-v2")
    for p in MESH_LINES:
        assert f"`{p} <범위>" in worker, p
    scope = text("milestone-scope-v2")
    for p in MESH_LINES:
        assert f"`{p} ${{params.issue}}" in scope, p
    dispatch = _prompt("milestone-scheduler-v2", "dispatch")
    for p in MESH_LINES:
        assert f"`{p} <범위>" in dispatch, p
    # no older line shapes survive
    for name in ("milestone-worker-v2", "milestone-scope-v2", "milestone-scheduler-v2"):
        body = " ".join(text(name).split())
        for old in ("USER ASK <범위> <th-id>", "USER ASK ${params.issue} <th-id>",
                    "<주소> (thread <th-id>)`", "채택 승인 "):
            assert old not in body, (name, old)


def _ask_lines(name):
    """Lines of a definition that name a thread-ask tool, outside the scheduler."""
    return [ln for ln in text(name).splitlines() if any(t in ln for t in ASK_TOOLS)]


def test_a_worker_is_told_to_ask_the_user_only_in_the_exceptions():
    """Acceptance grep of claunch-gejaa: in the worker and scope definitions
    every mention of thread_open, thread_ask or @user is a prohibition, the
    scheduler's own card, or the unreachable-scheduler fallback."""
    allowed = ("직접 묻지 않", "스케줄러", "비상 경로")
    for name in ("milestone-worker-v2", "milestone-scope-v2"):
        hits = _ask_lines(name)
        assert hits, name
        for ln in hits:
            assert any(a in ln for a in allowed), (name, ln)
    scope = _prompt("milestone-scope-v2", "design")
    i = scope.index("· 사용자 요청은 스케줄러로(claunch-gejaa")
    rule = scope[i:i + 900]
    assert "이 워커는 thread_open·thread_ask·@user 로 사용자에게 직접 묻지 않는다" in rule
    assert "milestone-worker-v2 머리 주석" in rule


def test_a_decision_wait_goes_to_the_scheduler_without_a_thread():
    design = _prompt("milestone-scope-v2", "design")
    i = design.index("· 3(결정 대기)")
    part = design[i:design.index("· 2(연결 불가)")]
    assert "`결정 대기 ${params.issue} <주소> — <질문 요지>`" in part
    assert "사용자 스레드에 카드를 올리는 것은 스케줄러다" in part
    assert "다시 보내지 않는다" in part
    assert "--clear` 를 부른다" in part


def test_a_refused_design_is_asked_by_the_scheduler_and_by_the_worker_only_as_fallback():
    design = _prompt("milestone-scope-v2", "design")
    i = design.index("· 6(열린 옛 실행)")
    part = design[i:design.index("· 4(마일스톤 밖)")]
    assert "질문을 스레드에 올리는 것은 스케줄러다" in part
    assert "이 워커는 그 질문을 스레드에 올리지 않는다" in part
    assert "스케줄러에 닿지 않으면" in part and "`(thread <th-id>)`" in part
    assert "milestone-worker-v2 의 비상 경로" in part


def test_the_worker_sends_an_adoption_to_the_scheduler():
    build = _prompt("milestone-scope-v2", "build")
    i = build.index("채택이고")
    part = build[i:i + 900]
    for want in ("스케줄러에게 보낸다", "작성 시각", "「(권장)」",
                 "`USER ASK ${params.issue} — 채택 <SHA...>`",
                 "`claunch milestone adopt`", "`USER ANSWER`", "`답 반영`"):
        assert want in part, want
    assert "hold(by 이 세션)" not in part
    dispatch = _prompt("milestone-scheduler-v2", "dispatch")
    adopt = dispatch[dispatch.index("· 채택 요청"):dispatch.index("· hold — ")]
    for want in ("`USER ASK <범위> — 채택 <SHA...>`", "`claunch milestone adopt",
                 "integrate 의 held 가 older 를 냈으면"):
        assert want in adopt, want


def test_the_scheduler_posts_the_cards_once_and_prepares_the_gds6_answer():
    dispatch = _prompt("milestone-scheduler-v2", "dispatch")
    i = dispatch.index("사용자 요청은 스레드로(claunch-j6itv")
    rule = dispatch[i:dispatch.index("· 결정 질문 보고")]
    for want in THREAD_RULE + ("마일스톤의 사용자 카드는 이 세션 하나가 올린다",
                               "thread_ask, 또는 @user 를 붙인 thread_reply",
                               "카드는 그것 없이 선다",
                               "`(thread <th-id>)` 가 있으면",
                               "다시 올리지 않고"):
        assert want in rule, want
    j = dispatch.index("· 결정 질문 보고")
    decision = dispatch[j:dispatch.index("· 설계 거절 보고")]
    for want in ("`결정 대기 <범위> <설계 진행 화면 주소> — <질문 요지>`", "사람만 실행한다",
                 "이 세션은 부르지 않는다", "shell_suggest", "「결정 답 옮기기」",
                 "「결정 확인됨」"):
        assert want in decision, want
    k = dispatch.index("· 설계 거절 보고")
    refused = dispatch[k:dispatch.index("· 채택 요청")]
    assert "마일스톤 단위 질문이라 이 세션이 올린다" in refused
    assert "「(권장)」" in refused


def test_a_retry_exit_reruns_the_failed_round_once():
    """claunch-mameo (th-dfd89f m-801b1122): exit 7 -- the last round of the
    chained run failed -- calls retry once and goes back to wait."""
    design = _prompt("milestone-scope-v2", "design")
    i = design.index("· 7(재시도 필요)")
    part = design[i:i + 400]
    assert "`claunch milestone gds6 --spec ${params.spec} retry --run <run id>` 를 한 번 부르고" in part
    assert "`wait` 로 돌아간다" in part and "retry 가 1(거절)로 끝나면 fail 로 보고한다" in part


def test_the_scheduler_does_not_repeat_an_unchanged_report():
    """claunch-08f43 (th-636741 m-11e26776): while only a human answer is awaited,
    each timer round must not post the same summary to the thread again. A new
    decision request still goes to the thread (claunch-j6itv)."""
    dispatch = _prompt("milestone-scheduler-v2", "dispatch")
    i = dispatch.index("바뀐 것이 없는 바퀴는 다시 올리지 않는다(claunch-08f43")
    # the thread rule it must not contradict is still there, and comes first
    assert dispatch.index("사용자 요청은 스레드로(claunch-j6itv") < i
    # the item defers to that section for new decision requests
    assert "「사용자 요청은 스레드로」" in dispatch[i:i + 1400]


def test_the_milestone_doc_states_the_no_repeat_report_rule():
    doc = (WORKFLOWS.parents[3] / "docs" / "milestone.md").read_text(encoding="utf-8")
    assert "claunch-08f43" in doc


# ── the verifier between the build and the confirm request (claunch-hj97k.3) ──

def _built(tmp_path, monkeypatch):
    d = _Scheduler(tmp_path, monkeypatch)
    d.prepared(same_host=True)
    d.report("scan-local", value={"exit": 0})
    d.report("dispatch", value={"next": "confirm", "summary": "all closed"})
    d.report("build", value={"result": "passed", "head": "a" * 40})
    assert d.labels() == ["verify"]
    return d


def test_a_failed_item_sends_the_scheduler_back_to_dispatch(tmp_path, monkeypatch):
    d = _built(tmp_path, monkeypatch)
    d.report("verify", value={"next": "dispatch", "head": "a" * 40, "summary": "1 failed"})
    assert d.labels() == ["dispatch"]
    # The follow-up closed: build and verify run again before the confirm request.
    d.report("dispatch", value={"next": "confirm", "summary": "all closed"})
    d.report("build", value={"result": "passed", "head": "b" * 40})
    d.report("verify", value={"next": "confirm", "head": "b" * 40, "summary": "missing 1"})
    # claunch-zcimd: the loop drains the one-off children before it leaves.
    assert d.labels() == ["one-off-drain"]
    d.report("one-off-drain", value={"drained": [], "answered": [], "summary": "none"})
    assert d.labels() == ["confirm"]
    d.report("confirm", value={"head": "b" * 40})
    assert d.labels() == ["verifier-end"]
    d.report("verifier-end", value={"summary": "killed verify"})
    assert d.labels() == ["land"]


def test_the_play_fail_limit_goes_to_a_person(tmp_path, monkeypatch):
    d = _built(tmp_path, monkeypatch)
    d.report("verify", value={"next": "ask", "head": "a" * 40, "summary": "s1:aaaaaaa:v1"})
    gate = d.choices()["verify-ask"]
    assert d.labels() == [] and gate["chooser"] in ("user", ["user"])
    assert [o["name"] for o in gate["options"]] == ["retry", "confirm", "stop"]
    with pytest.raises(Exception):
        d.select("confirm", caller="agent", node="verify-ask")
    d.select("retry", node="verify-ask")
    assert d.labels() == ["dispatch"]


def test_confirming_past_the_limit_still_ends_the_verifier(tmp_path, monkeypatch):
    d = _built(tmp_path, monkeypatch)
    d.report("verify", value={"next": "ask", "head": "a" * 40, "summary": "x"})
    d.select("confirm", node="verify-ask")
    # claunch-zcimd: the loop drains the one-off children before it leaves.
    assert d.labels() == ["one-off-drain"]
    d.report("one-off-drain", value={"drained": [], "answered": [], "summary": "none"})
    assert d.labels() == ["confirm"]
    d.report("confirm", value={"head": "a" * 40})
    assert d.labels() == ["verifier-end"]


def test_the_scheduler_inputs_bound_the_verifier():
    inputs = chart("milestone-scheduler-v2").meta["inputs"]
    assert inputs["play_fail_limit"]["default"] == 3
    assert inputs["verify_min"]["default"] == 5
    for name in ("play_fail_limit", "verify_min"):
        assert inputs[name]["set_by"] == ["user"]


def _thens(node):
    """Every ``then`` list in the scheduler's step graph."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "then" and isinstance(v, list):
                yield v
            yield from _thens(v)
    elif isinstance(node, list):
        for v in node:
            yield from _thens(v)


def test_stopping_the_scheduler_ends_the_verifier_first():
    import yaml
    doc = yaml.safe_load(text("milestone-scheduler-v2"))
    stops = [t for t in _thens(doc["body"]) if "stopped" in t]
    assert len(stops) >= 3
    for t in stops:
        assert "verifier-end" in t and t.index("verifier-end") < t.index("stopped"), t


def test_the_scheduler_spawns_the_verifier_inside_its_fleet_delegation():
    """The spawn the verify step names carries only the fields a Fleet
    delegation takes, and the v group's workflow."""
    import re
    from claude_launcher import fleet
    from claude_launcher.daemon import spawn_delegation
    nodes = chart("milestone-scheduler-v2").nodes
    verify = " ".join(nodes["verify"].props["prompt"].split())
    part = verify[verify.index("MCP `spawn` 에"):verify.index("준다", verify.index("MCP `spawn` 에"))]
    fields = re.findall(r"`(\w+): ", part)
    assert fields == ["workflow", "cflow_inputs", "issue_pending"]
    doc = fleet.load(fleet.BUILTIN[fleet.MILESTONE_NAME])
    [v] = [d for d in fleet.delegations(doc) if d["group"] == "v"]
    body = {"workflow": v["workflow"], "cflow_inputs": {"spec": "x", "scheduler": "s"},
            "issue_pending": True}
    assert spawn_delegation.body_refusal(body) == ""
    assert f"`workflow: {v['workflow']}`" in part
    assert "verify next --spec" in verify and "--sent" in verify and "BUILD MISMATCH" in verify
    assert "VERIFY END" in nodes["verifier-end"].props["prompt"]


def test_the_verifier_is_a_child_session_with_one_judging_command():
    nodes = chart("milestone-verify-v2").nodes
    assert {"await-check", "check", "report", "ended"} <= set(nodes)
    assert not [k for k, n in nodes.items() if n.type == "choose"]
    assert nodes["await-check"].props.get("standby") is True
    check = " ".join(nodes["check"].props["prompt"].split())
    for cmd in ("verify target", "verify start", "verify checkout", "verify run",
                "verify judge", "--record", "human_steps"):
        assert cmd in check, cmd



def _prompt(name, node):
    return " ".join(chart(name).nodes[node].props["prompt"].split())


def test_the_scheduler_wakes_for_the_daemon_s_worker_events():
    """claunch-0d6c2: worker signals reach the scheduler as the ``woke``
    task's event (``from_children: deliver: task``) or, when that task is not
    open, as a terminal block; the one line names child, signal, on and
    issue, and ``dispatch`` acts on it without asking again."""
    woke = _prompt("milestone-scheduler-v2", "woke")
    assert "event: child-stalled" in woke and "event: child-restarted" in woke
    assert "signal: <종류> · issue: <범위> · child: <세션> · on: run:<대기>" in woke
    assert "result.woke.value.event" in woke and "children_signal" in woke
    assert chart("milestone-scheduler-v2").nodes["woke"].props.get("standby") is True
    fc = chart("milestone-scheduler-v2").from_children
    assert fc["deliver"] == "task" and fc["task"] == "woke" and fc["group_restarts"] is True
    dispatch = _prompt("milestone-scheduler-v2", "dispatch")
    assert "사건은 넷이다" in dispatch
    assert "`signal: stalled`" in dispatch and "진행 확인" in dispatch
    assert "사용자 스레드에 워커·범위·대기 task 를 한 줄로 올린다" in dispatch
    assert "`signal: restarted`" in dispatch and "summary 에 한 줄만" in dispatch
    assert "`signal: error`" in dispatch and "`signal: window-reclaimed`" in dispatch
    assert "다시 묻지 않고" in dispatch and "results: ['woke']" in dispatch
    worker = chart("milestone-worker-v2").to_parent
    assert worker["stalled"]["after"] == 1200 and set(worker["stalled"]["suppress"]["nodes"]) == {
        "await-scope", "scope", "report"}
    scope = chart("milestone-scope-v2").to_parent
    assert scope["stalled"]["after"] == 1200 and "hold" in scope["stalled"]["suppress"]["labels"]
    assert not scope["stalled"]["suppress"]["nodes"]
    assert "awaiting-integrate" in scope["stalled"]["suppress"]["labels"]
    assert "awaiting-integrate" in worker["stalled"]["suppress"]["labels"]
    from claude_launcher.cflow2 import frontend
    assert "awaiting-integrate" not in frontend.DEFAULT_SUPPRESS_LABELS


def test_the_scope_run_picks_up_where_it_stood_after_a_restart():
    """claunch-tb1ux: a restarted or compacted worker reads the open task
    with flow_status and carries on -- in the description and in build."""
    head = " ".join(text("milestone-scope-v2").split("\nnodes:", 1)[0].split())
    assert "flow_status 로 지금 열린 task 를 읽고 그 자리에서 이어 간다" in head
    build = _prompt("milestone-scope-v2", "build")
    assert build.startswith("재시작·압축 뒤에는 flow_status 로 이 task 를 다시 읽고")


def test_the_host_sub_lead_relays_the_ask_lines_both_ways():
    """claunch-gejaa review (s1433-ba-1): on a multi-host milestone the worker's
    `USER ASK` and `답 반영` reach the scheduler only through the sub-lead, and
    the scheduler's `USER ANSWER` comes back the same way."""
    relay = " ".join(chart("milestone-host-v2").nodes["relay"].props["prompt"].split())
    up = relay[relay.index("2. 워커의 보고·질문("):relay.index("고치지 않고 스케줄러에게 보낸다")]
    down = relay[relay.index("3. 스케줄러의 답("):relay.index("그 범위의 워커에게")]
    for line in ("`USER ASK`", "`답 반영`"):
        assert line in up, line
    assert "`USER ANSWER`" in down


def test_a_worker_waiting_on_an_adoption_waits_for_the_schedulers_answer():
    """claunch-gejaa review (s1433-ba-1): the worker asked the scheduler, so it
    waits for `USER ANSWER`, not for an answer in a thread of its own."""
    scope = _prompt("milestone-worker-v2", "scope")
    i = scope.index("build 가 기존 커밋 채택을 물었으면")
    assert scope[i:i + 80].startswith("build 가 기존 커밋 채택을 물었으면 스케줄러가 보내는 `USER ANSWER`")


# --------------------------------------------------------------------------- #
# one-off investigation children (claunch-zcimd)
# --------------------------------------------------------------------------- #

def test_workers_count_only_scope_workers():
    """The verifier and a one-off investigation child hold no scope; classed
    idle they would be handed a scope and killed by the cleanup. A child whose
    workflow is unknown is classed as before, and any child that holds a scope
    stays a worker."""
    st = {"assignments": {"w1": ["s-1"], "odd": ["s-2"]}, "decision": [], "held": []}
    sessions = [
        {"name": "w1", "status": "busy", "workflow": "milestone-worker-v2"},
        {"name": "w2", "status": "idle", "workflow": "milestone-worker-v2"},
        {"name": "v", "status": "idle", "workflow": "milestone-verify-v2"},
        {"name": "q", "status": "idle", "workflow": "improv-worker-v2"},
        {"name": "odd", "status": "busy", "workflow": "improv-worker-v2"},
        {"name": "bare", "status": "idle"},
    ]
    out = milestone.workers(st, sessions)
    assert [r["session"] for r in out["workers"]] == ["w1", "w2", "odd", "bare"]
    assert out["idle"] == ["w2", "bare"]
    assert out["active"] == ["w1", "odd"]
    assert milestone.SCOPE_WORKER_WORKFLOW == "milestone-worker-v2"


def _raw(name):
    import yaml
    return yaml.safe_load(text(name))


def _lists(tree):
    """Every list anywhere in a loaded definition."""
    if isinstance(tree, dict):
        for v in tree.values():
            yield from _lists(v)
    elif isinstance(tree, list):
        yield tree
        for v in tree:
            yield from _lists(v)


def test_the_milestone_loop_is_the_one_off_groups_do():
    """Members run beside the loop in the same run (no member_executor), as
    the coordinator's jobs group does (runtime.fork)."""
    nodes = chart("milestone-scheduler-v2").nodes
    group = nodes["one-off-group"]
    assert group.type == "group"
    assert group.props["name"] == "one-off" and group.props["child"] == "milestone"
    assert group.props["limit_counts"] == "live" and group.props["settle"] == "allSettled"
    assert "member_executor" not in group.props
    raw = next(n for n in _raw("milestone-scheduler-v2")["body"]
               if isinstance(n, dict) and n.get("id") == "one-off-group")
    assert raw["group"]["run"] == "improv-child-tend-v2"
    assert raw["group"]["do"]["id"] == "milestone"
    landing = [n.get("id") for n in _raw("milestone-scheduler-v2")["body"] if isinstance(n, dict)]
    assert landing.index("one-off-group") < landing.index("landing"), "landing stays outside"


def test_every_exit_of_the_milestone_loop_drains_the_one_off_children_first():
    """A group waits for its live members once its do ends, so a one-off
    child left running would hold the master landing. Each break out of the
    loop runs one-off-drain first; confirm comes after the drain so its
    notice can name the drained issues."""
    exits = [lst for lst in _lists(_raw("milestone-scheduler-v2"))
             if {"break": "milestone"} in lst]
    assert len(exits) == 3
    for lst in exits:
        assert lst[0] == "one-off-drain", lst
        if "confirm" in lst:
            assert lst.index("one-off-drain") < lst.index("confirm"), lst
    drain = _prompt("milestone-scheduler-v2", "one-off-drain")
    assert "ONE-OFF DRAINED @ <통합 HEAD>" in drain and "MCP `kill`" in drain
    assert "이슈는 닫지 않는다" in drain
    confirm = _prompt("milestone-scheduler-v2", "confirm")
    assert "${result['one-off-drain'].value.drained}" in text("milestone-scheduler-v2")
    assert "drained" in confirm
    stopped = _prompt("milestone-scheduler-v2", "stopped")
    assert "ONE-OFF DRAINED" in stopped and "kill" in stopped


def test_the_verifier_is_still_ended_on_every_confirm_and_stop_path():
    """workers() no longer classes the verifier idle, so the dispatch cleanup
    does not kill it; verifier-end does, on the two confirm paths and the
    three stop paths."""
    lists = list(_lists(_raw("milestone-scheduler-v2")))
    confirm = [lst for lst in lists if "confirm" in lst and {"break": "milestone"} in lst]
    stop = [lst for lst in lists if "stopped" in lst and "end" in lst]
    assert len(confirm) == 2 and len(stop) == 3
    for lst in confirm + stop:
        assert "verifier-end" in lst, lst


def test_the_scheduler_declares_the_three_difficulty_slots():
    from claude_launcher.cflow2 import layers
    slots = layers.load("milestone-scheduler-v2").meta["routing_slots"]
    assert {k: v["default"] for k, v in slots.items()} == {
        "design": {"model": "large"}, "hard": {"model": "medium"}, "easy": {"model": "small"}}


def test_dispatch_opens_a_one_off_member_for_an_investigation_only():
    dispatch = _prompt("milestone-scheduler-v2", "dispatch")
    assert "flow_fork`(group: `one-off`" in dispatch
    assert "`--parent <에픽>` 을 주지 않는다" in dispatch
    assert "코드를 바꾸는 일은 범위다" in dispatch
    assert "`ONE-OFF: <새 이슈 id>" in dispatch


def test_the_tend_procedure_spawns_an_investigation_child_and_answers_by_rule():
    from claude_launcher.cflow2 import check, layers
    proc = layers.load("improv-child-tend-v2")
    assert proc.kind == "procedure" and proc.meta.get("forkable") is not True
    assert {"board", "issue", "difficulty"} <= set(proc.params)
    assert not [f for f in check.check(proc) if f.level == "error"]
    [spawn] = [n for n in proc.nodes.values() if n.label == "spawn-child"]
    assert spawn.get("calls") == ["improv-child-spawn-v2"]
    assert spawn.get("fork_calls") is not True
    sp = " ".join(spawn.props["prompt"].split())
    assert 'slot_owner: "milestone-scheduler-v2"' in sp and "round_mode: investigation" in sp
    assert "relation: independent" in sp
    tend = _prompt("improv-child-tend-v2", "tend")
    assert "ANSWER가 있으면 end를 고른다" in tend
    assert "ANSWER가 없으면 이 질문에 답하지 않는다" in tend
    # The re-raised release-decision has no deadline: tend must not wait on it.
    assert "release-decision이 선 때에도 ANSWER가 없으면 그 질문에서 기다리지 않고 end를" in tend
    assert "no-answer: release-decision까지" in tend
    assert "new-task·hold·self-improve·auto-release는 고르지 않는다" in tend
    assert "대신 답하지 않는다" in tend and "`USER ASK`" in tend and "hold는 걸지 않는다" in tend
    collect = _prompt("improv-child-tend-v2", "collect")
    for outcome in ("answered", "drained", "no-answer"):
        assert outcome in collect


def test_a_live_one_off_member_holds_the_landing_until_the_drain_ends_it(tmp_path, monkeypatch):
    """The delay the drain exists for, measured in the engine: with a member
    still tending its child, the loop's confirm path ends but the group does
    not settle -- land does not open. Once the member's child is drained (tend
    reports drained, collect reports the outcome) the group settles and land
    opens."""
    d = _Scheduler(tmp_path, monkeypatch)
    d.prepared(same_host=True)
    d.report("scan-local", value={"exit": 0})
    d.st = d.rt.fork("one-off", {"board": "/repo", "issue": "q-1", "difficulty": "easy",
                                 "key": "/repo#q-1"}, now=T0, **d.kw)
    d.report("spawn-child", value={"owner": "child-1", "evidence": "ASSIGN"})
    assert sorted(d.labels()) == ["dispatch", "tend"]
    d.report("dispatch", value={"next": "confirm", "summary": "all closed"})
    d.report("build", value={"result": "passed", "head": "a" * 40})
    d.report("verify", value={"next": "confirm", "head": "a" * 40, "summary": "none"})
    assert sorted(d.labels()) == ["one-off-drain", "tend"]
    d.report("one-off-drain", value={"drained": ["q-1"], "answered": [], "summary": "q-1"})
    d.report("confirm", value={"head": "a" * 40})
    d.report("verifier-end", value={"summary": "none"})
    assert d.labels() == ["tend"], "the group waits on its live member: no land yet"
    d.report("tend", value={"state": "drained", "note": "ONE-OFF DRAINED"})
    d.report("collect", value={"outcome": "drained", "summary": "no answer before confirm"})
    assert d.labels() == ["land"]


def test_an_answered_member_without_its_end_gate_is_drained_within_the_wait_cap(tmp_path, monkeypatch):
    """Review of 73e5c05d5 (th-866f59): a child that left its ANSWER but has not
    yet raised its end question gave the drain nothing to answer, so the group
    held the landing without a bound. The drain now waits at most
    data.one_off.gate_wait_seconds, then marks and ends the child; the issue is
    answered (its ANSWER is on the board), and land opens. The cap itself is an
    instruction to the drain -- the engine checks the order around it and the
    one value the rendered prompt carries."""
    d = _Scheduler(tmp_path, monkeypatch)
    d.prepared(same_host=True)
    d.report("scan-local", value={"exit": 0})
    d.st = d.rt.fork("one-off", {"board": "/repo", "issue": "q-1", "difficulty": "easy",
                                 "key": "/repo#q-1"}, now=T0, **d.kw)
    d.report("spawn-child", value={"owner": "child-1", "evidence": "ASSIGN"})
    d.report("dispatch", value={"next": "confirm", "summary": "all closed"})
    d.report("build", value={"result": "passed", "head": "a" * 40})
    d.report("verify", value={"next": "confirm", "head": "a" * 40, "summary": "none"})
    [drain] = [t for t in d.st["tasks"] if t["label"].endswith("one-off-drain")]
    assert d.st["data"]["one_off"] == {"gate_wait_seconds": 600}
    assert "600초" in " ".join(drain["prompt"].split())
    d.report("one-off-drain", value={"drained": [], "answered": ["q-1"], "summary": "q-1 gate cap"})
    d.report("confirm", value={"head": "a" * 40})
    d.report("verifier-end", value={"summary": "none"})
    assert d.labels() == ["tend"]
    d.report("tend", value={"state": "drained", "note": "ONE-OFF DRAINED — 종료 게이트 미도달"})
    d.report("collect", value={"outcome": "answered", "summary": "ANSWER on the board"})
    assert d.labels() == ["land"]
