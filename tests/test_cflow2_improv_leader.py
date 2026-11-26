"""improv-leader-v2: the v2 port of improv-leader.yaml (claunch-yq80p.6).

Compile and check the package definition, then walk a round through the
runtime with stub probes: merge admission, immutable checkpoint recording,
regression repair delegation, notice before post-verification, recur into
round 2, and the wind-down that ends the loop."""

from __future__ import annotations

from pathlib import Path

import pytest

from claude_launcher.cflow2 import check, executors, layers, runtime


T0 = 1_000_000.0


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)
    executors.register(None)
    yield
    executors.register(None)


def _chart():
    return layers.load("improv-leader-v2")


def test_compiles_with_no_check_findings():
    findings = check.check(_chart())
    assert [str(f) for f in findings] == []


def test_meta_and_collection():
    chart = _chart()
    meta = chart.meta
    assert meta["recur"] == {"auto": True, "min_gap": 60.0}
    assert meta["filter_roles"] == {"type": "whitelist", "roles": ["leader"]}
    assert meta["default_role"] is None  # v1 improv-leader keeps the default
    assert meta["default_child_cflow"] == "improv-worker-v2"
    landing = meta["collections"]["landing"]
    assert landing["env"] == {"TARGET": "master"}
    # a remote worker's request arrives by mesh message: the leader pushes it
    assert "driver" in landing["access"]["push"]
    assert chart.returns == {"wound_down": {}}


def test_async_verification_gates_and_merge_interval_are_declared():
    chart = _chart()
    by_label = {n.label: n for n in chart.nodes.values() if n.label}
    assert [n for n in chart.nodes.values() if n.get("restart")]
    assert "sweep" not in by_label and "reflect" in by_label
    assert chart.meta["inputs"]["restart_live"]["default"] is True
    opts = {o["name"]: o for o in chart.node("standby").get("options")}
    assert opts["integrate"]["interval"] == 300
    # the integration window and the post-merge sweep batch are one rule
    # (claunch-1o6az): 5 waiting requests or 300 s after the first
    from claude_launcher import delayed_sweep, store
    assert opts["integrate"]["batch"] == {"collection": "landing", "status": "requested",
                                          "size": delayed_sweep.BATCH_SIZE, "expire": 1800}
    # a request nobody took for six windows is stale and no candidate (claunch-1o6az.1)
    assert opts["integrate"]["batch"]["expire"] > 3 * opts["integrate"]["interval"]
    assert opts["integrate"]["interval"] == delayed_sweep.BATCH_SETTLE
    assert store.DAEMON_DEFAULTS["delayed_sweep_batch_size"] == delayed_sweep.BATCH_SIZE
    assert store.DAEMON_DEFAULTS["delayed_sweep_batch_settle"] == delayed_sweep.BATCH_SETTLE
    assert "handle-regression" in opts
    for label, action in (("checkpoint-check", "check-enqueued"),):
        run = by_label[label].get("verify")["run"]
        # The queue tool ships in the package (claunch-sr6ex); the verify runs
        # the installed command, so it works in a repository without tools/.
        assert run[:2] == ["claunch", "delayed-sweep"] and run[2] == action
    assert by_label["checkpoint-check"].get("verify")["run"][-1] == "CFLOW_DATA_MERGED"


class Leader:
    def __init__(self, tmp_path, restart_live=False):
        self.cwd = str(tmp_path)
        self.now = T0
        self.st = runtime.start(_chart(), cwd=self.cwd, scope="lead", caps={}, now=T0,
                                driver="lead", inputs={} if restart_live is None else {"restart_live": restart_live})

    def kw(self):
        return {"cwd": self.cwd, "scope": "lead", "now": self.now}

    def status(self):
        self.st = runtime.status(**self.kw())
        return self.st

    def tasks(self):
        return [t["label"].rsplit("/", 1)[-1] for t in self.st.get("tasks") or []]

    def report(self, label, outcome="ok", value=None, verify=None):
        iid = next(t["instance"] for t in self.st["tasks"] if t["label"].rsplit("/", 1)[-1] == label)
        self.st = runtime.report(iid, outcome, value, verify_runner=verify, **self.kw())
        if verify is not None:
            runtime.verify_join(10)
            self.status()
        return self.st

    def select(self, option, reason="r"):
        self.st = runtime.select(None, option, reason, **self.kw())
        return self.st

    def tick(self, runner=None):
        self.st = runtime.wait_tick(self.now, runner, cwd=self.cwd, scope="lead")
        return self.st

    def restart(self, code=0):
        acts = runtime.claim_restarts(platform="Linux", boot="b", **self.kw())
        assert [a["kind"] for a in acts] == ["run"]
        runtime.complete_restart(acts[0]["instance"], acts[0]["token"], code, "out",
                                 **self.kw())
        return self.status()


def _allow(cmd, cwd, env, timeout):
    return 0, "queue admission/checkpoint verified"


def _admit(ld, code=0):
    """The admission wait runs check-batch by itself: 0 passes, 2 means paused."""
    assert ld.tasks() == []
    ld.now += 6
    ld.tick(lambda cmd, cwd: (code, "check-batch"))


def _sweep_idle(ld, code=0):
    """Each entry into ``reflect`` first passes the ``sweep-idle`` wait
    (claunch-tafim): its probe answers 0 when no sweep job of the repository
    is running, 1 while one is, 2 when the queue cannot be read."""
    assert ld.tasks() == []
    assert [w["node"].rsplit("/", 1)[-1] for w in ld.st["waits"]] == ["sweep-idle"]
    ld.now += 31
    ld.tick(lambda cmd, cwd: (code, "sweep probe"))


def _level(ld):
    """integrate-preflight is preceded by ahead-check (claunch-0qg16); a level
    repository passes straight through."""
    assert ld.tasks() == ["ahead-check"]
    ld.report("ahead-check", "ok", {"state": "level",
                                    "report": '{"action": "none", "ahead": 0, "behind": 0}'})
    ld.status()


def _preflight(ld):
    ld.report("intake")
    ld.select("integrate")
    _level(ld)
    ld.report("integrate-preflight", "ok", {"batch": [{"issue": "x"}], "repo": "/repo"})
    _admit(ld)
    assert ld.tasks() == ["integrate"]


def _merged(ld):
    ld.report("integrate", "ok", {"merges": [{"issue": "x", "tip": "a" * 40,
        "merge_sha": "b" * 40}], "master": "b" * 40, "repo": "/repo"})


def test_disabled_restart_finishes_without_waiting_for_sweep_or_deployment(tmp_path):
    ld = Leader(tmp_path)
    _preflight(ld)
    _merged(ld)
    assert ld.tasks() == ["checkpoint-check"]
    seen = []
    def check(cmd, cwd, env, timeout):
        import json
        seen.append(json.loads(env["CFLOW_DATA_MERGED"]))
        return 0, "two queued checkpoint records"
    ld.report("checkpoint-check", verify=check)
    assert seen[0]["repo"] == "/repo"
    assert ld.tasks() == ["landed-notice"]
    assert not ld.st.get("waits") and not ld.st.get("delegations")
    ld.report("landed-notice")
    assert ld.st["status"] == "done" and ld.st["next_round"]["auto"]
    ld.now += 60
    assert runtime.start_next_round(ld.cwd, "lead", ld.now)["round"] == 2
    ld.status()
    ld.report("intake")
    # one request waits: the window opens 300 s after it arrived (claunch-1o6az)
    ld.now = T0 + 100
    runtime.collection_op("push", "landing", cwd=ld.cwd, scope="lead", principal="driver",
                          session="lead", now=ld.now,
                          item={"issue": "x-1", "branch": "origin/s1-x", "tip": "a" * 40,
                                "requested_by": "s1"})
    ld.select("integrate")
    assert ld.st["held"]["option"] == "integrate"
    assert ld.st["held"]["opens_at"] == T0 + 400
    ld.now = T0 + 400
    ld.tick()
    assert ld.tasks() == ["ahead-check"]


@pytest.mark.parametrize("restart_live", [None, True])
def test_default_and_enabled_restart_deploy_before_notice_without_sweep(tmp_path, restart_live):
    ld = Leader(tmp_path, restart_live=restart_live)
    assert ld.st["inputs"]["restart_live"] is True
    _preflight(ld)
    _merged(ld)
    ld.report("checkpoint-check", verify=_allow)
    _sweep_idle(ld)
    assert ld.tasks() == ["reflect"]
    assert not ld.st.get("delegations")  # no full sweep on the critical path
    with pytest.raises(runtime.FlowError, match="restart is pending"):
        ld.report("reflect")
    ld.restart()
    ld.report("reflect")
    assert len(ld.st["waits"]) == 1
    assert ld.st["waits"][0]["checks"][0]["id"] == "deployed"
    ld.tick(lambda cmd, cwd: (0, "live commit confirmed"))
    assert ld.tasks() == ["landed-notice"]
    ld.report("landed-notice")
    assert ld.st["status"] == "done" and ld.st["next_round"]["auto"]


def test_disabled_restart_hides_pending_reflection_and_persists_in_next_round(tmp_path):
    ld = Leader(tmp_path, restart_live=False)
    ld.report("intake")
    assert "reflect-pending" not in {o["name"] for o in ld.st["choices"][0]["options"]}
    ld.select("integrate")
    _level(ld)
    ld.report("integrate-preflight", "ok", {"batch": [{"issue": "x"}], "repo": "/repo"})
    _admit(ld)
    _merged(ld)
    ld.report("checkpoint-check", verify=_allow)
    assert ld.tasks() == ["landed-notice"]
    assert runtime.claim_restarts(platform="Linux", boot="b", **ld.kw()) == []
    ld.report("landed-notice")
    ld.now += 60
    next_round = runtime.start_next_round(ld.cwd, "lead", ld.now)
    assert next_round["round"] == 2
    assert runtime.status(**ld.kw())["inputs"]["restart_live"] is False


def test_paused_repository_can_reflect_existing_merges_without_admitting_new_merges(tmp_path):
    ld = Leader(tmp_path, restart_live=True)
    ld.report("intake")
    ld.select("integrate")
    _level(ld)
    ld.report("integrate-preflight", "ok", {"batch": [{"issue": "x"}], "repo": "/repo"})
    _admit(ld, 2)
    ld.select("reflect-pending")
    _sweep_idle(ld)
    assert ld.tasks() == ["reflect"]
    ld.restart()
    ld.report("reflect")
    ld.tick(lambda cmd, cwd: (0, "repair runner code is live"))
    assert [c["label"] for c in ld.st["choices"]] == ["standby"]
    assert not [e for e in runtime.journal(cwd=ld.cwd, scope="lead")
                if e["event"] == "task_reported" and e.get("node") == "integrate"]


def test_failed_deployment_retries_then_records_failure_before_notice(tmp_path):
    ld = Leader(tmp_path, restart_live=True)
    _preflight(ld)
    _merged(ld)
    ld.report("checkpoint-check", verify=_allow)
    _sweep_idle(ld)
    ld.restart(code=1)
    ld.report("reflect")
    ld.tick(lambda cmd, cwd: (1, "still serving old code"))
    ld.now += 601
    ld.tick(lambda cmd, cwd: (1, "still serving old code"))
    assert ld.tasks() == ["reflect-pregate"]
    ld.report("reflect-pregate")
    ld.select("retry")
    _sweep_idle(ld)
    assert ld.tasks() == ["reflect"]
    ld.restart()
    ld.report("reflect")
    ld.tick(lambda cmd, cwd: (2, "cannot determine live commit"))
    ld.now += 601
    ld.tick(lambda cmd, cwd: (2, "cannot determine live commit"))
    assert ld.tasks() == ["reflect-pregate"]
    ld.report("reflect-pregate")
    ld.select("close")
    assert ld.tasks() == ["reflect-closed"]
    ld.report("reflect-closed")
    assert ld.tasks() == ["landed-notice"]


def _reach_reflect(ld):
    _preflight(ld)
    _merged(ld)
    ld.report("checkpoint-check", verify=_allow)
    _sweep_idle(ld)
    assert ld.tasks() == ["reflect"]


def test_failed_restart_goes_to_pregate_without_the_deploy_wait(tmp_path):
    ld = Leader(tmp_path, restart_live=True)
    _reach_reflect(ld)
    ld.restart(code=1)
    ld.report("reflect", "restart_failed", {"reason": "WEDGED exit 1"})
    assert not ld.st["waits"]
    assert ld.tasks() == ["reflect-pregate"]
    ld.report("reflect-pregate")
    ld.select("retry")
    # a new visit: the daemon claims and runs the restart again (the command goes
    # through the approval gate each time), the leader runs nothing itself
    _sweep_idle(ld)
    assert ld.tasks() == ["reflect"]
    ld.restart(code=0)
    ld.report("reflect")
    assert len(ld.st["waits"]) == 1
    ld.tick(lambda cmd, cwd: (0, "live commit confirmed"))
    assert ld.tasks() == ["landed-notice"]


def test_failed_restart_close_skips_the_wait_and_ends_in_reflect_closed(tmp_path):
    ld = Leader(tmp_path, restart_live=True)
    _reach_reflect(ld)
    ld.restart(code=1)
    ld.report("reflect", "restart_failed", {"reason": "WEDGED exit 1"})
    ld.report("reflect-pregate")
    ld.select("close")
    assert ld.tasks() == ["reflect-closed"]
    assert not ld.st["waits"]
    ld.report("reflect-closed")
    assert ld.tasks() == ["landed-notice"]
    assert not ld.st["waits"]


def test_restart_failures_exhaust_five_attempts_into_reflect_closed(tmp_path):
    ld = Leader(tmp_path, restart_live=True)
    _reach_reflect(ld)
    for attempt in range(5):
        assert ld.tasks() == ["reflect"]
        ld.restart(code=1)
        ld.report("reflect", "restart_failed", {"reason": f"attempt {attempt + 1}"})
        assert ld.tasks() == ["reflect-pregate"]
        ld.report("reflect-pregate")
        ld.select("retry")
        if attempt < 4:
            _sweep_idle(ld)
    assert ld.tasks() == ["reflect-closed"]
    ld.report("reflect-closed")
    assert ld.tasks() == ["landed-notice"]
    assert not ld.st["waits"]


def test_restart_failed_requires_a_reason(tmp_path):
    ld = Leader(tmp_path, restart_live=True)
    _reach_reflect(ld)
    ld.restart(code=1)
    with pytest.raises(runtime.FlowError):
        ld.report("reflect", "restart_failed", {})


def test_a_running_sweep_holds_reflect_until_it_ends(tmp_path):
    """claunch-tafim: while a sweep job runs (probe exit 1) reflect is not
    offered; the first poll that finds none (exit 0) releases it."""
    ld = Leader(tmp_path, restart_live=True)
    _preflight(ld)
    _merged(ld)
    ld.report("checkpoint-check", verify=_allow)
    assert ld.tasks() == []
    for _ in range(3):
        ld.now += 31
        ld.tick(lambda cmd, cwd: (1, "sweep job(s) running: j1"))
        assert ld.tasks() == []
    ld.now += 31
    ld.tick(lambda cmd, cwd: (0, "no sweep job is running"))
    assert ld.tasks() == ["reflect"]


def test_the_sweep_wait_expires_into_reflect(tmp_path):
    ld = Leader(tmp_path, restart_live=True)
    _preflight(ld)
    _merged(ld)
    ld.report("checkpoint-check", verify=_allow)
    ld.now += 1501
    ld.tick(lambda cmd, cwd: (1, "sweep job(s) running: j1"))
    assert ld.tasks() == ["reflect"]


def test_missing_checkpoint_holds_the_report_without_running_tests(tmp_path):
    ld = Leader(tmp_path)
    _preflight(ld)
    _merged(ld)
    ld.report("checkpoint-check", verify=lambda *args: (2, "merge has no queued checkpoint"))
    assert ld.tasks() == ["checkpoint-check"]
    assert ld.st["status"] == "running"
    ld.report("checkpoint-check", verify=_allow)
    assert ld.tasks() == ["landed-notice"]


def test_a_refused_admission_returns_to_standby(tmp_path):
    # Only a sync pause refuses admission now (claunch-xavjh.4).
    ld = Leader(tmp_path)
    ld.report("intake")
    ld.select("integrate")
    _level(ld)
    ld.report("integrate-preflight", "ok", {"batch": [{"issue": "x"}], "repo": "/repo"})
    _admit(ld, 2)
    assert [c["label"] for c in ld.st["choices"]] == ["standby"]


def _regression_standby(tmp_path):
    ld = Leader(tmp_path)
    ld.report("intake")
    ld.select("handle-regression")
    assert ld.tasks() == ["handle-regression"]
    return ld


def test_a_blocked_regression_without_a_user_notice_thread_is_refused(tmp_path):
    ld = _regression_standby(tmp_path)
    with pytest.raises(Exception, match="missing field 'thread'"):
        ld.report("handle-regression", "blocked", {"kind": "no_slot", "reason": "no slot"})
    ld.status()
    assert ld.tasks() == ["handle-regression"]


def test_a_blocked_regression_with_a_notice_thread_returns_to_standby(tmp_path):
    ld = _regression_standby(tmp_path)
    ld.report("handle-regression", "blocked",
              {"kind": "no_slot", "thread": "th-4acf1b", "reason": "no slot"})
    assert not ld.st.get("waits")
    assert [c["label"] for c in ld.st["choices"]] == ["standby"]


def test_a_handled_regression_goes_straight_back_to_standby(tmp_path):
    # claunch-xavjh.4: the fix issue and its worker are the whole answer; the
    # run waits on no pause.
    ld = _regression_standby(tmp_path)
    ld.report("handle-regression")
    assert not ld.st.get("waits")
    assert [c["label"] for c in ld.st["choices"]] == ["standby"]


def test_the_merge_paused_node_and_the_sweep_paused_option_are_gone(tmp_path):
    ld = Leader(tmp_path)
    ld.report("intake")
    opts = {o["name"] for c in ld.st["choices"] for o in c["options"]}
    assert "handle-regression" in opts and "sweep-paused" not in opts
    canon = (Path(__file__).resolve().parents[1]
             / "src/claude_launcher/workflows/v2/improv-leader-v2.yaml")
    text = canon.read_text(encoding="utf-8")
    assert "check-pause" not in text and "merge-paused" not in text


def test_standby_and_handle_regression_describe_the_fix_issue_route():
    chart = _chart()
    standby = chart.node("standby").get("prompt")
    assert "handle-regression" in standby
    assert "check-pause" not in standby and "sweep-paused" not in standby
    handle = chart.node("handle-regression").get("prompt")
    for needle in ("P1", "--parent", "원인 미상", "relation: independent", "improv-worker-v2"):
        assert needle in handle, needle
    assert "delayed-sweep repair" not in handle


def test_handle_regression_names_the_spawn_model_and_the_retry():
    # claunch-gpglp: a spawn without 'model' waits on a person for the default
    # model and is cancelled after 5 minutes (r103, request cd87ae588cfb).
    # The model field is gated by spawn.allow_args (off by default), so the
    # step follows children's model_rule and has a branch for it being off.
    handle = _chart().node("handle-regression").get("prompt")
    for needle in ("`model_rule`", "`spawn.allow_args`",
                   "`model: 'large'`", "`'small'`", "`'medium'`",
                   "같은 필드에", "다시 spawn한다",
                   "`may_choose`에 `model`이 없으면", "`model` 없이 spawn한다",
                   "SpawnDenied"):
        assert needle in handle, needle


def test_an_empty_preflight_or_dropped_batch_returns_to_standby(tmp_path):
    ld = Leader(tmp_path)
    ld.report("intake")
    ld.select("integrate")
    _level(ld)
    ld.report("integrate-preflight", "empty", {"reason": "all candidates paused"})
    assert [c["label"] for c in ld.st["choices"]] == ["standby"]
    ld.now += 300
    ld.select("integrate")
    _level(ld)
    ld.report("integrate-preflight", "ok", {"batch": [{"issue": "x"}], "repo": "/repo"})
    _admit(ld)
    ld.report("integrate", "empty", {"reason": "head changed"})
    assert [c["label"] for c in ld.st["choices"]] == ["standby"]


def test_partial_merge_failure_preserves_checkpoints_before_notice(tmp_path):
    ld = Leader(tmp_path)
    _preflight(ld)
    merges = [{"issue": "x", "tip": "a" * 40, "merge_sha": "b" * 40}]
    ld.report("integrate", "fail", {"reason": "ff-only refused", "merges": merges, "repo": "/repo"})
    assert ld.tasks() == ["batch-failed"]
    ld.report("batch-failed", "ok", {"repo": "/repo", "merges": merges,
              "failed": "integrate", "cause": "ff-only refused", "followups": []})
    assert ld.tasks() == ["checkpoint-check"]
    ld.report("checkpoint-check", verify=_allow)
    assert ld.tasks() == ["landed-notice"]


def test_no_merge_before_failure_returns_to_standby(tmp_path):
    ld = Leader(tmp_path)
    _preflight(ld)
    ld.report("integrate", "fail", {"reason": "git error", "merges": [], "repo": "/repo"})
    ld.report("batch-failed", "nothing_merged", {"reason": "no successful merges"})
    assert [c["label"] for c in ld.st["choices"]] == ["standby"]


WIND_DOWN = {
    "problem": "리더 교대를 지금 끝낼지 정한다",
    "options": [
        {"name": "end-shift", "summary": "유휴 워커를 종료하고 최종 보고", "risk": "남은 요청이 대기",
         "outcome": "wound_down", "reversibility": "costly", "reverse_how": "새 리더를 띄운다"},
        {"name": "keep", "summary": "관제 대기로 돌아간다", "risk": "없음",
         "outcome": "교대 계속", "reversibility": "reversible"},
    ],
    "recommendation": "end-shift",
    "why": "착지 큐가 비었다",
}


def _wind_down(ld, answer, reason="r"):
    ld.select("wind-down", "user said stop")
    assert ld.tasks() == ["ask-frame"]
    ld.report("ask-frame", value={"brief": WIND_DOWN})
    (a,) = ld.status()["asks"]
    assert a["resolution"] == "human" and a["format"] == "decision"
    runtime.approve(None, decision=answer, reason=reason, **ld.kw())
    return ld.status()


def test_wind_down_asks_the_person_and_ends_the_loop(tmp_path):
    ld = Leader(tmp_path)
    ld.report("intake")
    # keep: back to standby
    _wind_down(ld, "keep", "not yet")
    assert [c["label"] for c in ld.st["choices"]] == ["standby"]
    # the person may answer without a reason (docs 2.11)
    ld.select("wind-down", "again")
    ld.report("ask-frame", value={"brief": WIND_DOWN})
    runtime.approve(None, decision="end-shift", reason=None, **ld.kw())
    ld.status()
    assert ld.tasks() == ["wrapup"]
    ld.report("wrapup")
    assert ld.st["status"] == "done" and ld.st["outcome"] == "wound_down"
    assert "next_round" not in ld.st


def test_a_third_reframe_returns_to_standby(tmp_path):
    ld = Leader(tmp_path)
    ld.report("intake")
    _wind_down(ld, "reframe", "why 0")
    for n in (1, 2):
        ld.report("ask-reframe", value={"brief": WIND_DOWN})
        runtime.approve(None, decision="reframe", reason=f"why {n}", **ld.kw())
        ld.status()
    assert ld.st["status"] == "running"
    assert [c["label"] for c in ld.st["choices"]] == ["standby"]


def test_no_user_choose_is_left():
    from claude_launcher.cflow2 import ir
    chart = _chart()
    assert not [n.label or n.id for n in chart.nodes.values()
                if n.type == ir.T_CHOOSE and n.get("chooser") == ir.CHOOSER_USER]
    assert not [n.label for n in chart.nodes.values()
                if n.label == "wrapup" and n.get("ask")]


def test_pr_candidates_follow_the_measured_merge_procedure():
    by_label = {n.label: n for n in _chart().nodes.values() if n.label}
    for label in ("integrate-preflight", "integrate"):
        prompt = by_label[label].get("prompt")
        for needle in ("headRefOid", "UNKNOWN", "gh pr diff", "gh pr review",
                       "--match-head-commit <tip>", "commit_check.py", "--ff-only",
                       "다시 조회한다",
                       # Y7 caps, Y9 same-account review, Y10 ff-only refusal
                       "세 번 조회해도 UNKNOWN", "두 번까지", "gh api user", "--comment",
                       "PR-REVIEW", "ff-only가 거절되면", "baseRefName이 master가"):
            assert needle in prompt, (label, needle)
    assert "git.push" in by_label["integrate"].get("effects")


AHEAD = {"state": "ahead", "report": '{"action": "ahead", "ahead": 3, "behind": 0}'}


def _flat(text):
    return " ".join(text.split())


def _reach_ahead_gate(ld, now=None):
    ld.report("intake")
    ld.select("integrate")
    assert ld.tasks() == ["ahead-check"]
    ld.report("ahead-check", "ok", AHEAD)
    ld.status()
    gate = [c for c in ld.st["choices"] if c["label"] == "ahead-approval"]
    assert len(gate) == 1
    return gate[0]


def test_ahead_master_stands_a_timed_approval_gate_not_a_free_question():
    # claunch-0qg16: 22 unlanded local commits held a batch ~9 hours behind a user
    # question. The gate has a 300 s window whose expiry approves.
    chart = _chart()
    by_label = {n.label: n for n in chart.nodes.values() if n.label}
    check = _flat(by_label["ahead-check"].get("prompt"))
    for needle in ("tools/sync_local_master.py --repo <대상 저장소> --check",
                   "이 명령은 push하지 않는다", "`emergency_nudge`를 한 번 부른다",
                   "체크아웃을 전환·stash하지 않는다", "깨끗한 트리에서만 `reset --keep`"):
        assert needle in check, needle
    push = _flat(by_label["ahead-push"].get("prompt"))
    for needle in ("--push", "git push <remote> master:refs/heads/master",
                   "`--force`는 쓰지 않는다", "AHEAD-PUSH:", "Claunch-Session",
                   "다시 알리지 않는다", "강제하지 않는다"):
        assert needle in push, needle
    assert "git.push" in by_label["ahead-push"].get("effects")
    assert "git.push" not in by_label["ahead-check"].get("effects")
    gate = _flat([n for n in chart.nodes.values() if n.label == "ahead-approval"][0].get("prompt"))
    for needle in ("300초", "승인한 것으로 처리되어", "flow_nudge를 한 번 부른다",
                   "갱신 반복은 하지 않는다"):
        assert needle in gate, needle
    timeout = [n for n in chart.nodes.values() if n.label == "ahead-approval-deadline"][0]
    assert timeout.get("seconds") == 300
    assert chart.node("standby").get("options")  # description names the gate
    opts = {o["name"]: o for o in chart.node("standby").get("options")}
    assert "승인 게이트" in opts["integrate"]["description"]


def test_ahead_gate_is_for_people_and_the_agent_cannot_approve_its_own_push(tmp_path):
    ld = Leader(tmp_path)
    gate = _reach_ahead_gate(ld)
    assert gate["choosers"] == ["parent", "user"]
    with pytest.raises(runtime.FlowError):
        runtime.select(gate["instance"], "approve", "r", caller="agent", **ld.kw())


def test_unanswered_gate_expires_into_approval_and_pushes_before_preflight(tmp_path):
    ld = Leader(tmp_path)
    _reach_ahead_gate(ld)
    ld.now += 299
    ld.tick()
    assert [c["label"] for c in ld.st["choices"]] == ["ahead-approval"]
    ld.now += 1
    ld.tick()
    assert ld.tasks() == ["ahead-push"]
    ld.report("ahead-push", "ok", {"report": '{"action": "pushed"}'})
    ld.status()
    assert ld.tasks() == ["integrate-preflight"]


def test_approval_inside_the_window_pushes_and_the_expiry_never_fires(tmp_path):
    ld = Leader(tmp_path)
    gate = _reach_ahead_gate(ld)
    ld.now += 30
    runtime.select(gate["instance"], "approve", "ok", caller="user", **ld.kw())
    ld.status()
    assert ld.tasks() == ["ahead-push"]
    ld.now += 600
    ld.tick()
    assert ld.tasks() == ["ahead-push"]  # one push task, not a second from the deadline
    ld.report("ahead-push", "ok", {"report": "{}"})
    ld.status()
    assert ld.tasks() == ["integrate-preflight"]


def test_rejecting_the_gate_pushes_nothing_and_returns_to_standby(tmp_path):
    ld = Leader(tmp_path)
    gate = _reach_ahead_gate(ld)
    runtime.select(gate["instance"], "reject", "no", caller="user", **ld.kw())
    ld.status()
    assert [c["label"] for c in ld.st["choices"]] == ["standby"]
    assert not [e for e in runtime.journal(cwd=ld.cwd, scope="lead")
                if e.get("node") in ("ahead-push", "integrate-preflight")
                and e["event"] in ("task_reported", "entered")]


def test_a_hold_outcome_pushes_nothing_and_never_stands_the_gate(tmp_path):
    # diverged, PR-only managed, unreadable policy and git failure are not
    # timeout-approved: the leader tells the person and the batch waits
    ld = Leader(tmp_path)
    ld.report("intake")
    ld.select("integrate")
    ld.report("ahead-check", "hold", {"report": '{"action": "diverged"}',
                                      "reason": "diverged 1 ahead 1 behind"})
    ld.status()
    assert [c["label"] for c in ld.st["choices"]] == ["standby"]
    assert not [e for e in runtime.journal(cwd=ld.cwd, scope="lead")
                if e.get("node") in ("ahead-approval", "ahead-push")
                and e["event"] in ("entered", "task_reported")]


def test_a_refused_push_stops_the_batch_without_forcing(tmp_path):
    ld = Leader(tmp_path)
    gate = _reach_ahead_gate(ld)
    runtime.select(gate["instance"], "approve", "ok", caller="user", **ld.kw())
    ld.status()
    ld.report("ahead-push", "stopped", {"report": '{"action": "push-rejected"}',
                                        "reason": "non-fast-forward"})
    ld.status()
    assert [c["label"] for c in ld.st["choices"]] == ["standby"]
    assert "integrate-preflight" not in ld.tasks()


def test_a_level_repository_goes_straight_to_preflight(tmp_path):
    ld = Leader(tmp_path)
    ld.report("intake")
    ld.select("integrate")
    _level(ld)
    assert ld.tasks() == ["integrate-preflight"]


def test_the_policy_precedence_and_the_preflight_note_stay_in_the_text():
    by_label = {n.label: n for n in _chart().nodes.values() if n.label}
    prompt = _flat(by_label["integrate-preflight"].get("prompt"))
    # PR-only policy still wins over any direct push
    assert "이 판정이 ahead-base-push의 push보다 우선한다" in prompt
    assert "갈라짐(`N M`)·PR-only 관리 대상·정책 조회 실패·git 실패는 타임아웃 승인 대상이 아니다" in prompt
    assert "이 단계에서 같은 질문을 다시 사용자에게 묻지 않는다" in prompt


def test_standby_ends_the_turn_instead_of_polling():
    # claunch-qj9go: "관제를 계속한다" read as a polling loop on `wait`
    prompt = _chart().node("standby").get("prompt")
    assert "관제를 계속한다" not in prompt
    for needle in ("고를 후보가 없으면 flow_select를 하지 않고 턴을 끝낸다",
                   "`wait`", "폴링하지 않는다",
                   "새 착지\n요청과 통합 창 열림은 데몬이 이 터미널을 깨운다"):
        assert needle in prompt, needle


def test_the_leader_registers_a_remote_workers_pr_request(tmp_path):
    ld = Leader(tmp_path)
    item = {"issue": "x-9", "branch": "origin/s9-x", "tip": "c" * 40, "requested_by": "s9",
            "medium": "pr", "pr_url": "https://github.example/o/r/pull/7", "pr_number": 7,
            "base": "master"}
    runtime.collection_op("push", "landing", cwd=ld.cwd, scope="lead",
                          principal=runtime.PR_DRIVER, session="lead", item=item)
    view = runtime.collection_view(ld.cwd, "lead")
    rows = view["landing"]["items"] if "items" in view.get("landing", {}) else view
    assert "x-9" in str(rows) and "pull/7" in str(rows)


# ---------------------------------------------------------------------------
# claunch-6xg: the checkpoint gate judges the repository the batch was merged into


def _load_sweep():
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / "tools" / "sweep.py"
    spec = importlib.util.spec_from_file_location("sweep_6xg", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_checkpoint_gate_receives_the_merged_repository_not_leader_cwd(tmp_path):
    import json
    ld = Leader(tmp_path)
    _preflight(ld)
    _merged(ld)
    seen = []
    def check(cmd, cwd, env, timeout):
        seen.append((cwd, json.loads(env["CFLOW_DATA_MERGED"])["repo"]))
        return 2, "no queued checkpoint for merged repo"
    ld.report("checkpoint-check", verify=check)
    assert seen == [(str(tmp_path), "/repo")]
    assert ld.tasks() == ["checkpoint-check"]


# claunch-rvi59: one merge SHA reported under two issues stalled the round at
# checkpoint-check with no route but a person (the queue job has one issue, so
# the hard verify can never pass). A report-shape mismatch now routes to a
# read-only repair that returns to the same gate; the hard verify stays the only
# way to reflect/notice.
_BUNDLE_ROWS = [
    {"issue": "x.6", "tip": "a" * 40, "merge_sha": "b" * 40},
    {"issue": "x.5", "tip": "a" * 40, "merge_sha": "b" * 40},
]
_BUNDLE_FIXED = [{"issue": "x.6", "also": ["x.5"], "tip": "a" * 40, "merge_sha": "b" * 40}]


def _bundled(ld):
    ld.report("integrate", "ok", {"merges": _BUNDLE_ROWS, "master": "b" * 40, "repo": "/repo"})


def test_checkpoint_nodes_declare_the_typed_outcomes():
    chart = _chart()
    by_label = {n.label: n for n in chart.nodes.values() if n.label}
    assert set(by_label["checkpoint-check"].get("returns")) == {"ok", "mismatch", "blocked"}
    assert set(by_label["checkpoint-repair"].get("returns")) == {"ok", "blocked"}
    # only the hard gates verify; the repair itself never counts as a pass
    assert by_label["checkpoint-repair"].get("verify") is None
    assert by_label["checkpoint-hold"].get("verify")["run"][-1] == "CFLOW_DATA_MERGED"


def test_bundle_mismatch_repairs_then_revisits_the_hard_gate_before_reflecting(tmp_path):
    import json
    ld = Leader(tmp_path)
    _preflight(ld)
    _bundled(ld)
    ld.report("checkpoint-check", "mismatch", {"rows": _BUNDLE_ROWS, "reason": "x.6/x.5 share b"})
    assert ld.tasks() == ["checkpoint-repair"]
    ld.report("checkpoint-repair", "ok", {"repo": "/repo", "merges": _BUNDLE_FIXED,
                                          "master": "b" * 40})
    # a repaired report is not a pass: the gate is entered again, nothing else runs
    assert ld.tasks() == ["checkpoint-check"]
    seen = []
    def check(cmd, cwd, env, timeout):
        seen.append(json.loads(env["CFLOW_DATA_MERGED"]))
        return 0, "ok"
    ld.report("checkpoint-check", verify=check)
    assert seen == [{"repo": "/repo", "merges": _BUNDLE_FIXED, "master": "b" * 40}]
    assert ld.tasks() == ["landed-notice"]


def test_repair_that_fails_the_hard_verify_stays_at_the_gate(tmp_path):
    ld = Leader(tmp_path)
    _preflight(ld)
    _bundled(ld)
    ld.report("checkpoint-check", "mismatch", {"rows": _BUNDLE_ROWS, "reason": "r"})
    ld.report("checkpoint-repair", "ok", {"repo": "/repo", "merges": _BUNDLE_FIXED})
    ld.report("checkpoint-check", verify=lambda *a: (2, "does not match"))
    assert ld.tasks() == ["checkpoint-check"]
    assert ld.st["status"] == "running"


@pytest.mark.parametrize("stage", ["check", "repair"])
def test_blocked_conflict_goes_to_the_hold_which_keeps_the_hard_verify(tmp_path, stage):
    import json
    ld = Leader(tmp_path)
    _preflight(ld)
    _bundled(ld)
    if stage == "check":
        ld.report("checkpoint-check", "blocked", {"reason": "conflict: job issue not reported"})
    else:
        ld.report("checkpoint-check", "mismatch", {"rows": _BUNDLE_ROWS, "reason": "r"})
        ld.report("checkpoint-repair", "blocked", {"repo": "/repo", "merges": _BUNDLE_ROWS,
                                                      "master": "b" * 40,
                                                      "reason": "no row matches the job issue"})
    assert ld.tasks() == ["checkpoint-hold"]
    ld.report("checkpoint-hold", verify=lambda *a: (2, "still blocked"))
    assert ld.tasks() == ["checkpoint-hold"]
    seen = []
    def passed(cmd, cwd, env, timeout):
        seen.append(json.loads(env["CFLOW_DATA_MERGED"]))
        return 0, "ok"
    ld.report("checkpoint-hold", verify=passed)
    # the hold never rewrites the record: the original report is what was verified
    want = {"repo": "/repo", "merges": _BUNDLE_ROWS, "master": "b" * 40}
    assert seen == [want | ({"reason": "no row matches the job issue"} if stage == "repair" else {})]
    if stage == "repair":
        # a released repair-blocked hold re-enters the gate once (no shortcut)
        assert ld.tasks() == ["checkpoint-check"]
        ld.report("checkpoint-check", verify=_allow)
    assert ld.tasks() == ["landed-notice"]


def test_repair_attempts_are_bounded_before_the_hold(tmp_path):
    ld = Leader(tmp_path)
    _preflight(ld)
    _bundled(ld)
    for _ in range(3):
        assert ld.tasks() == ["checkpoint-check"]
        ld.report("checkpoint-check", "mismatch", {"rows": _BUNDLE_ROWS, "reason": "r"})
        ld.report("checkpoint-repair", "ok", {"repo": "/repo", "merges": _BUNDLE_ROWS})
    assert ld.tasks() == ["checkpoint-hold"]


# claunch-4zc51.1.1: the leader's wrapup said "basetemp는 지우지 않는다 --
# 포렌식 기록" and nothing removed the leader's sweep basetemps afterwards
# (C:/t held s469w, s469w1..w22 and more). Both leader canonicals now have the
# leader remove its own name shapes after moving the four values into the
# final report, the way the worker's wrapup does since claunch-4zc51.1.
_LEADER_OWN_ARTIFACT_LINES = (
    "**이 리더 세션이 직접 만든 테스트 부산물은 이 세션이 전부 지운다**",
    "── 테스트 부산물 정리 (이 리더 세션이 만든 것만, 전부) ──",
    "`ls -d C:/t/${CLAUNCH_SESSION}w C:/t/${CLAUNCH_SESSION}w[0-9]* "
    "C:/t/${CLAUNCH_SESSION}c[0-9]* C:/t/${CLAUNCH_SESSION}-* 2>/dev/null`",
    "접두사만으로 고르지 않는다: `C:/t/s46*`은 s469의 것까지 잡는다.",
    "`git worktree remove --force <경로>`",
    "미리보기 ref(`refs/claunch/preview/*`)는 이 절의 대상이 아니다",
    "워커나 다른 세션의 항목은 그 세션이 이미 종료됐어도 여기서 지우지 않는다",
    # s469's three conditions (msg-81cfb74ff39f)
    "지우는 자리는 교대 종료(이 스텝) 하나다. 회차 도중에는 지우지 않는다",
    "네 값을 최종 보고에 옮긴 뒤에 지운다",
    "아직 도는 sweep grant가 있으면",
    "교대를 넘어 디렉터리를 보존할 이유가 없다",
)


def _leader_wrapup(which):
    import yaml
    from pathlib import Path
    wf = Path(__file__).resolve().parents[1] / "src" / "claude_launcher" / "workflows"
    if which == "v1":
        step = yaml.safe_load((wf / "improv-leader.yaml").read_text(encoding="utf-8"))
        step = step["steps"]["wrapup"]
        return step["instructions"], step["done_when"], None
    node = yaml.safe_load((wf / "v2" / "improv-leader-v2.yaml").read_text(encoding="utf-8"))
    node = node["nodes"]["wrapup"]
    return node["prompt"], node["done_when"], node["effects"]


def _flat(text):
    return " ".join(text.split())


@pytest.mark.parametrize("which", ["v1", "v2"])
def test_leader_wrapup_removes_the_test_artifacts_its_own_session_made(which):
    words, done, effects = _leader_wrapup(which)
    words, done = _flat(words), _flat(done)
    assert "basetemp는 지우지 않는다" not in words
    for line in _LEADER_OWN_ARTIFACT_LINES:
        assert _flat(line) in words, line
    assert "(시작 · 소요 · 워커 수 · 실행량)" in done
    assert "`C:/t/<세션>w`·`C:/t/<세션>w<숫자>…`·" in done
    if effects is not None:
        assert "fs.write" in effects


def test_leader_wrapup_names_cover_the_sweep_basetemp():
    # tools/sweep.py's default command is where `<세션>w` comes from
    sweep = _load_sweep()
    assert '--basetemp="{root}/{session}w"' in sweep.DEFAULT_COMMAND


# ---------------------------------------------------------------- claunch-z4yqk
# remote_sync: the leader's local/remote sync is one runtime input a person may
# change mid-run; the graph is unchanged, the prompts read the value.


def test_remote_sync_is_a_person_owned_three_way_input():
    spec = _chart().meta["inputs"]["remote_sync"]
    assert spec["type"] == "enum" and spec["choices"] == ["off", "pr", "all"]
    assert spec["default"] == "pr"
    assert spec["set_by"] == ["user"]  # an agent cannot switch the sync off for itself


def test_remote_sync_is_read_where_the_leader_pulls_and_pushes():
    from claude_launcher.cflow2 import inputs
    deps = inputs.dependencies(_chart())["remote_sync"]
    assert set(deps["nodes"]) == {"intake", "ahead-check", "ahead-push", "integrate"}
    by_label = {n.label: n for n in _chart().nodes.values() if n.label}
    for label in ("intake", "ahead-check", "ahead-push", "integrate"):
        prompt = _flat(by_label[label].get("prompt"))
        assert "${data.inputs.remote_sync}" in prompt, label
        assert "--rebase --remotes all" in prompt, label  # the sync section
        assert "refs/heads/delayed-sweep/*" in prompt, label
        assert "git rebase --rebase-merges" in prompt, label  # why it is not used
    assert "--push-only --remotes <pr|all>" in _flat(by_label["integrate"].get("prompt"))
    check_prompt = _flat(by_label["ahead-check"].get("prompt"))
    for needle in ("--check <동기화 옵션>", "`recorded`", "`replay-conflict`", "`tips-lost`"):
        assert needle in check_prompt, needle


def _rendered(ld, label):
    return _flat(next(t["prompt"] for t in ld.st["tasks"]
                      if t["label"].rsplit("/", 1)[-1] == label))


def test_a_person_changes_remote_sync_mid_run_and_the_next_prompt_reads_it(tmp_path):
    ld = Leader(tmp_path)
    assert "remote_sync=pr" in _rendered(ld, "intake")
    with pytest.raises(runtime.FlowError):
        runtime.set_input("remote_sync", "off", caller="agent", **ld.kw())
    ld.st = runtime.set_input("remote_sync", "all", caller="user", **ld.kw())
    assert "remote_sync=all" in _rendered(ld, "intake")
    ld.report("intake")
    ld.select("integrate")
    assert "remote_sync=all" in _rendered(ld, "ahead-check")
    with pytest.raises(Exception):
        runtime.set_input("remote_sync", "mirror", caller="user", **ld.kw())
    ld.st = runtime.set_input("remote_sync", "off", caller="user", **ld.kw())
    ld.status()
    assert "remote_sync=off" in _rendered(ld, "ahead-check")
    # off keeps the claunch-0qg16 path: the same gate stands on an ahead master
    ld.report("ahead-check", "ok", AHEAD)
    ld.status()
    assert [c["label"] for c in ld.st["choices"]] == ["ahead-approval"]


def test_no_remote_is_classified_as_level_wherever_the_leader_reads_the_sync(  # claunch-286d5
):
    """sync_local_master answers no-remote (exit 0) in a repository without the
    PR remote. Each node that reads the output must list it with the
    outcomes that do not hold or nudge -- otherwise the prompt says two things
    and a remote-less repository is held and nudged every round."""
    by_label = {n.label: n for n in _chart().nodes.values() if n.label}
    expected = {
        "intake": "`none`·`updated`·`ahead`·`no-remote`가 아니면(hold)",
        "ahead-check": "`none`·`updated`·`no-remote`이면 `level`",
        "ahead-push": "`pushed`·`none`·`no-remote`이면 ok",
        "integrate": "`no-remote`(원격 없는 저장소)는 멈춤이 아니다",
    }
    for label, needle in expected.items():
        assert needle in _flat(by_label[label].get("prompt")), label


def test_integrate_gives_each_merge_subagent_call_one_candidate():
    """claunch-4nyl5 (r831 retro, proposal 2): the merge subagent brief takes
    one candidate per call. The old wording allowed a whole batch in one call,
    and a call that interleaved several candidates' fetch/admit/merge/enqueue
    could not be re-checked per merge."""
    by_label = {n.label: n for n in _chart().nodes.values() if n.label}
    prompt = _flat(by_label["integrate"].get("prompt"))
    assert "한 subagent 호출은 후보 한 건만 다룬다" in prompt
    assert "fetch→admit→merge→enqueue를 한 호출 안에서 끝내고" in prompt
    assert "한 호출에 여러 후보의 단계를 섞지 않는다" in prompt
    assert "배치 전체를 한 subagent에" not in prompt


def test_mesh_landing_requests_check_the_queue_before_push():
    # claunch-5z0nm: push replaces the row with the same key (issue) and resets
    # its status, so a relayed request pushed over the worker's own row loses
    # the worker's branch/tip. The leader looks the row up first.
    by_label = {n.label: n for n in _chart().nodes.values() if n.label}
    for label in ("intake", "integrate-preflight", "integrate"):
        prompt = _flat(by_label[label].get("prompt"))
        for needle in ("(action list, collection landing)",
                       "같은 issue의 행이 이미 있는지",
                       "행이 없다: 위 필드로 push한다",
                       "push하지 않는다. 할 일이 없다",
                       "(action set, key <issue>, fields {...})"):
            assert needle in prompt, (label, needle)
    stack = {n.label: n for n in layers.load("stack-v2").nodes.values() if n.label}
    land = _flat(stack["land"].get("prompt"))
    for needle in ("같은 issue 행을 먼저 찾는다", "행이 있으면 push하지 않고",
                   "set(key <issue>)", "행이 없을 때만 push한다"):
        assert needle in land, needle


def _preflight_prompt():
    by_label = {n.label: n for n in _chart().nodes.values() if n.label}
    return _flat(by_label["integrate-preflight"].get("prompt"))


def test_preflight_names_the_exclusion_note_format_and_the_long_exclusion_check():  # claunch-b3160
    text = _preflight_prompt()
    assert "r<회차>: <merge_ready 첫 줄> @ master <sha>" in text
    assert "`^r(\\d+): `" in text
    assert "장기 제외" in text and "3 이상" in text
    assert "사슬은 새로 시작된다" in text
    from pathlib import Path
    raw = (Path(__file__).resolve().parents[1] / "src" / "claude_launcher" / "workflows"
           / "v2" / "improv-leader-v2.yaml").read_text(encoding="utf-8")
    assert "# merges의 각 행 키는 {issue, tip, merge_sha}다." in raw


def test_the_documented_note_prefix_regex_reads_the_documented_note_format():  # claunch-b3160
    import re

    pattern = re.compile(r"^r(\d+): ")
    note = "r718: ready: target advance is additive to green preview 2772b44291d8 @ master 570ae4b6d"
    assert pattern.match(note).group(1) == "718"
    for broken in ("", "r714 local 후보", "R714: x", "프리뷰 재측정 r715", " r714: x"):
        assert pattern.match(broken) is None
