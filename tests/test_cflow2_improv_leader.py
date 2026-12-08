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


def test_standby_reports_the_audit_and_leaves_the_writes_to_the_daemon_clock():
    """The leader's standby reads the reconciliation and reports it (claunch-te1s5).

    The wording is the contract the leader follows, so it is pinned here: the
    rotation names the tool and the daemon clock that owns the writes, reports
    a closed or unread case, and no longer inserts rows or moves a row to
    settled itself -- one writer, one rule, so the two paths cannot drift.
    """
    chart = _chart()
    text = chart.node("standby").get("prompt")
    assert "tools/landing_audit.py" in text
    # the writes belong to the daemon clock; row insertion is its setting
    assert "landing_audit" in text and "클록" in text
    assert "`daemon.landing_audit_enqueue`" in text
    assert "행을 넣거나 행의 상태를" in text
    # what the rotation still does: report a closed pull request and an unread scope
    assert "`closed`" in text and "cannot_tell" in text


def test_landed_has_two_daemon_writers_in_the_integrate_wording():
    """The integrate and emergency paths name both daemon landed writers.

    docs/cflow-v2.md says `landed` is written by two daemon paths -- the watch
    and the landing_audit clock -- and the canonical prompts used to say the
    watch alone, so the two documents disagreed (claunch-te1s5.1.1). The
    wording is the contract the leader follows, so it is pinned here.
    """
    chart = _chart()
    integrate = chart.node("integrate").get("prompt")
    emergency = chart.node("emergency-merge").get("prompt")
    for text in (integrate, emergency):
        assert "landed" in text
        assert "landing_audit" in text and "클록" in text
        assert "daemon/landing_audit_clock.py" in text
        # the old one-writer claim must not come back
        assert "watch만" not in text
    # the clock's own rule rides with the wording: only merged rows move
    assert "`label: merged`" in integrate
    assert "`row_stale_base`" in integrate
    # the watch measures against TARGET, the only env this collection is given,
    # so the comment beside it must not claim a BASE (claunch-te1s5.1.1 review)
    landing = chart.meta["collections"]["landing"]
    assert landing["env"] == {"TARGET": "master"}
    assert landing["watch"]["probe"][-1] == "$CFLOW_TARGET"
    common = (Path(__file__).resolve().parents[1]
              / "src/claude_launcher/workflows/v2/improv-common.yaml")
    source = common.read_text(encoding="utf-8")
    assert "landed는 데몬 둘이 쓴다" in source
    assert "tip이 TARGET에" in source
    assert "tip이 BASE에" not in source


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
    assert "integrate-preflight" in by_label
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
    assert "git.push" in by_label["ahead-push"].get("effects")
    assert "git.push" not in by_label["ahead-check"].get("effects")
    assert [n for n in chart.nodes.values() if n.label == "ahead-approval"]
    timeout = [n for n in chart.nodes.values() if n.label == "ahead-approval-deadline"][0]
    assert timeout.get("seconds") == 300
    opts = {o["name"]: o for o in chart.node("standby").get("options")}
    assert "integrate" in opts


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


def test_leader_wrapup_declares_the_file_writes_of_its_cleanup():
    # claunch-4zc51.1.1: the v2 leader's wrapup removes its own test artifacts,
    # so the node declares the fs.write effect.
    wrapup = next(n for n in _chart().nodes.values() if n.label == "wrapup")
    assert "fs.write" in wrapup.get("effects")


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
    # emergency-merge syncs master like integrate does (claunch-fg985)
    assert set(deps["nodes"]) == {"intake", "ahead-check", "ahead-push", "integrate",
                                  "integrate-direct", "emergency-merge"}
    by_label = {n.label: n for n in _chart().nodes.values() if n.label}
    for label in ("intake", "ahead-check", "ahead-push", "integrate", "emergency-merge"):
        assert "${data.inputs.remote_sync}" in by_label[label].get("prompt"), label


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


def test_the_documented_note_prefix_regex_reads_the_documented_note_format():  # claunch-b3160
    import re

    pattern = re.compile(r"^r(\d+): ")
    note = "r718: ready: target advance is additive to green preview 2772b44291d8 @ master 570ae4b6d"
    assert pattern.match(note).group(1) == "718"
    for broken in ("", "r714 local 후보", "R714: x", "프리뷰 재측정 r715", " r714: x"):
        assert pattern.match(broken) is None


# --- P2: the batch comes from the daemon's merge train (claunch-ary2g.1.3) ---

def test_integrate_preflight_takes_its_batch_from_the_merge_train():
    by_label = {n.label: n for n in _chart().nodes.values() if n.label}
    text = _flat(by_label["integrate-preflight"].get("prompt"))
    # the list is the daemon's green prefix, read in queue order
    assert "merge_train_cli ready --repo <대상 저장소> --json" in text
    assert "claunch merge-train ready --repo <대상 저장소> --json" in text
    assert "train_ref" in text and "tree" in text
    # a train carries every leader's rows: this leader takes only its own
    assert "이 리더의 landing 컬렉션에 없는 행은 머지 목록에서 뺀다" in text
    # the per-candidate measurement this replaced is gone: no preview is built
    # here and no candidate is measured on its own
    assert "tools/preview_land.py --branch <브랜치> --base master" not in text
    assert "--allow-target-advance`를 붙인다" not in text
    assert "tools/merge_ready.py --repo <대상 저장소> --branch" not in text
    # the words survive only as what this step no longer does
    assert "`--auto-narrow` 묶음은 이 자리에서 쓰지 않는다" in text


def test_the_preflight_does_not_fall_back_to_a_per_candidate_measurement():
    # user decision d-mismatch: an absent or moved train defers the batch; it
    # never falls back to measuring each candidate again
    by_label = {n.label: n for n in _chart().nodes.values() if n.label}
    preflight = _flat(by_label["integrate-preflight"].get("prompt"))
    integrate = _flat(by_label["integrate"].get("prompt"))
    assert "개별 merge_ready 심사로 폴백하지 않는다" in preflight
    assert "개별 merge_ready나 개별 미리보기로 폴백하지 않는다" in integrate
    assert "결과 empty로 관제 대기로 돌아간다" in preflight


def test_the_preflight_batch_carries_the_train_row_the_merge_compares_against():
    by_label = {n.label: n for n in _chart().nodes.values() if n.label}
    done = _flat(by_label["integrate-preflight"].get("done_when"))
    assert "train_ref, tree, base" in done
    assert "batch의 행 순서가 트레인의 접두 순서다" in done


def test_integrate_compares_the_train_base_and_tree_before_it_merges():
    by_label = {n.label: n for n in _chart().nodes.values() if n.label}
    text = _flat(by_label["integrate"].get("prompt"))
    assert "머지 직전 대조" in text
    # 1. master must be the train's base before anything merges
    assert "rev-parse master" in text and "base moved" in text
    # 3. the merge result tree must be the tree the train measured
    assert "rev-parse master^{tree}" in text
    assert "master는 되돌리지 않는다" in text


def test_a_longer_prefix_compares_each_candidate_with_the_previous_rows_tree():
    # claunch-ary2g.1.3.1: the first cut compared every candidate's master with
    # the train's base, so merging the first candidate moved master and every
    # later candidate was deferred -- a prefix of N merged one per train.
    by_label = {n.label: n for n in _chart().nodes.values() if n.label}
    text = _flat(by_label["integrate"].get("prompt"))
    assert "`p > 1`인 후보 직전" in text
    assert "**`p-1`번째 행의 `tree`**" in text
    assert "`refs/claunch/train/<base>/<p-1>`" in text
    # the base is the standard for the first row only, and the text says why
    # re-using it for the rest is wrong
    assert "master를 트레인 `base`와 다시 비교하지 않는다" in text
    assert "접두가 2 이상인" in text and "한 번에 하나씩만 머지된다" in text


def test_the_first_rows_base_check_reads_the_trains_base_and_never_valid_base():
    # claunch-5yike: comparison 2 compares ``master`` with the train's ``base``
    # and nothing else. ``valid_base`` is the advance check's record that the
    # move reached no code path the train read -- it does not mean the two bases
    # have equal trees, so reading it here would pass a row whose tree was built
    # on a base master is not (measured 2026-12-08: old-base prefix
    # 6641d4741f against the leader's merge 13cce27e73). A green the advance
    # check carried is re-measured by next_members before it lands.
    by_label = {n.label: n for n in _chart().nodes.values() if n.label}
    text = _flat(by_label["integrate"].get("prompt"))
    assert "비교 기준은 `base` 하나다" in text
    assert "`valid_base`를 여기서 읽지 않는다" in text
    assert "`merge_base`와 비교한다" not in text
    assert "아직 master에 없는 트레인 ref" not in text


def test_the_train_row_contract_names_the_base_comparison_two_reads():
    # the contract in two places: preflight-train-list says which fields a row
    # carries, and integrate's done_when says which of them the merge-time
    # comparison reads. Leaving the field out of either let the check fall back
    # to comparing something else without saying so (reviewer of claunch-5yike).
    by_label = {n.label: n for n in _chart().nodes.values() if n.label}
    listing = _flat(by_label["integrate-preflight"].get("prompt"))
    assert "{issue, tip, train_ref, tree, base} 넷뿐이다" in listing
    assert "대조 2가 읽는 것도" in listing and "이 `base` 하나다" in listing
    done = _flat(by_label["integrate-preflight"].get("done_when"))
    assert "그 트레인이 접두를 쌓은 base이고" in done
    assert "대조 2가 master와 비교하는 값" in done


def test_a_batch_whose_first_row_is_not_prefix_row_one_merges_nothing():
    # reviewer of claunch-ary2g.1.3.1 (s7431-m): preflight can drop the prefix's
    # first row, which makes prefix row 2 the batch's first candidate. With the
    # batch-ordinal reading the base check passed and master advanced before the
    # tree check failed. The list must start at row 1, and integrate re-checks it.
    by_label = {n.label: n for n in _chart().nodes.values() if n.label}
    integrate = _flat(by_label["integrate"].get("prompt"))
    preflight = _flat(by_label["integrate-preflight"].get("prompt"))
    for text in (integrate, preflight):
        assert "prefix not contiguous from row 1" in text
    assert "머지 목록은 트레인 접두의 1행부터 연속이어야 한다" in integrate
    assert "`p > 1`이면 아무것도 머지하지 않는다" in integrate
    assert "그 뒤 행들도" in preflight
    assert "이 배치에서 함께 deferred로 둔다" in preflight


def test_the_tree_mismatch_branch_names_the_skipped_row_case():
    # the same comparison also trips when the leader skips one prefix row in
    # landing review and merges from a later one -- the stop is before that row
    by_label = {n.label: n for n in _chart().nodes.values() if n.label}
    text = _flat(by_label["integrate"].get("prompt"))
    assert "건너뛰고 뒤 행부터 머지해도 같다" in text
    assert "멈출 자리는 건너뛴 행 **앞**" in text
    # the first row is caught by the contiguity rule; a middle row by the tree
    assert "대조 1이 그 배치를 1행부터의 연속이" in text
    assert "대조 3이 그 행의 누적 tree와 어긋나는 것으로" in text


def test_the_train_model_leaves_no_forward_reference_to_a_per_candidate_measure():
    # the reviewer of claunch-ary2g.1.3 (s7431-m) found two forward references the
    # first cut left standing: step 3 kept the "merge_ready output" note form and
    # reflect pre-reviewed with merge_ready + preview_land
    by_label = {n.label: n for n in _chart().nodes.values() if n.label}
    preflight = _flat(by_label["integrate-preflight"].get("prompt"))
    reflect = _flat(by_label["reflect"].get("prompt"))
    # step 3 takes this round's judgement, whichever it was -- never a run that
    # did not happen
    assert "이번 회차에 실제로 읽거나 실행한 판정의 첫 줄" in preflight
    assert "**`merge_ready`는 이 회차의 판정 자리가 아니다**" in preflight
    assert "r<회차>: <제외 사유 첫 줄> @ master <짧은 sha>" in preflight
    # the long-exclusion detector accepts the train form as well as the admit form
    assert "`merge train: …`" in preflight and "`delayed-sweep admit: …`" in preflight
    # reflect reads the train; it builds no preview and measures no candidate
    assert "claunch merge-train ready --repo <대상 저장소> --json" in reflect
    assert "개별 `merge_ready` 심사도 `preview_land.py --branch` 미리보기도 이 자리에서 만들지 않는다" in reflect


def test_the_shared_remote_mesh_fragment_reads_the_train_too():
    # the fragment told the leader to review a remote candidate with
    # merge_ready --branch; the train now measures every candidate
    by_label = {n.label: n for n in _chart().nodes.values() if n.label}
    text = _flat(by_label["integrate-preflight"].get("prompt"))
    assert "판정은 `claunch merge-train ready`가 낸 green 접두가 하고" in text


def test_the_tree_mismatch_branch_names_the_two_leader_case():
    # reviewer's non-blocking note: a second leader in the repository makes the
    # batch's merge set differ from the train's cumulative prefix
    by_label = {n.label: n for n in _chart().nodes.values() if n.label}
    text = _flat(by_label["integrate"].get("prompt"))
    assert "한 저장소에 리더가 둘이면" in text
    assert "master를 되돌리지 않는다" in text


# --- emergency-merge (claunch-fg985) ----------------------------------------

def _options(ld):
    choice = next(c for c in ld.st["choices"] if c["label"] == "standby")
    return {o["name"] for o in choice["options"]}, set(choice.get("unavailable") or [])


def _emergency(ld, on):
    ld.st = runtime.set_input("emergency_merge", on, caller=runtime.CALLER_USER, **ld.kw())
    return ld.st


def test_emergency_merge_is_a_switch_only_a_person_turns():
    chart = _chart()
    spec = chart.meta["inputs"]["emergency_merge"]
    assert spec["type"] == "bool" and spec["default"] is False
    # set_by user only: the driver has no tool that writes it
    assert spec["set_by"] == ["user"]
    opt = {o["name"]: o for o in chart.node("standby").get("options")}["emergency-merge"]
    assert "emergency_merge" in opt["guard"]


def test_the_agent_cannot_turn_emergency_merge_on(tmp_path):
    ld = Leader(tmp_path)
    ld.report("intake")
    with pytest.raises(runtime.FlowError):
        runtime.set_input("emergency_merge", True, caller=runtime.CALLER_AGENT,
                          session="lead", **ld.kw())


def test_emergency_merge_loops_until_the_person_turns_it_off(tmp_path):
    ld = Leader(tmp_path)
    ld.report("intake")
    with pytest.raises(runtime.FlowError):
        ld.select("emergency-merge")  # guarded off by default
    _emergency(ld, True)
    ld.select("emergency-merge")
    assert ld.tasks() == ["emergency-merge"]
    prompt = next(t for t in ld.st["tasks"] if t["label"].endswith("emergency-merge"))["prompt"]
    # requirement 2/3: head == tip and mergeable before every merge; expected SHA on the push
    assert "--match-head-commit <tip>" in prompt and "headRefOid" in prompt
    assert "--force-with-lease=<branch>:<행의 tip>" in prompt
    # requirement 3/4: verification, ff-only sync, delayed sweep, LANDED comment
    # the PR remote is read from config, never assumed to be `origin` (#2230)
    for word in ("git merge --ff-only <PR 원격>/<base>", "git config claunch.pr.remote",
                 "claunch delayed-sweep enqueue",
                 "LANDED: emergency-merge", "landing: landed"):
        assert word in prompt
    # how to end it is told to the driver (requirement 7)
    assert "claunch cflow2 input emergency_merge false --user" in prompt
    ld.report("emergency-merge", "ok", {"merged": [], "deferred": []})
    assert ld.tasks() == [] and [w["node"].rsplit("/", 1)[-1]
                                 for w in ld.st["waits"]] == ["emergency-idle"]
    # a new request wakes the next rotation
    runtime.collection_op("push", "landing", cwd=ld.cwd, scope="lead", principal="driver",
                          session="lead", now=ld.now,
                          item={"issue": "x-1", "branch": "s1-x", "tip": "a" * 40,
                                "requested_by": "s1"})
    ld.now += 1
    ld.tick()
    assert ld.tasks() == ["emergency-merge"]
    # the rotation sends the row back (deferred) before it reports: no requested row is
    # left, so the idle wait holds instead of starting the next rotation at once
    runtime.collection_op("set", "landing", cwd=ld.cwd, scope="lead", principal="driver",
                          session="lead", now=ld.now, key="x-1",
                          fields={"status": "deferred"})
    ld.report("emergency-merge", "ok", {"merged": [], "deferred": ["x-1"]})
    assert ld.tasks() == []
    # the person turns it off: the loop ends and standby is back, run still running
    _emergency(ld, False)
    ld.now += 1
    ld.tick()
    assert ld.st["status"] == "running"
    assert [c["label"] for c in ld.st["choices"]] == ["standby"]


def test_an_idle_emergency_rotation_reruns_after_600_seconds(tmp_path):
    ld = Leader(tmp_path)
    ld.report("intake")
    _emergency(ld, True)
    ld.select("emergency-merge")
    ld.report("emergency-merge", "ok", {"merged": [], "deferred": []})
    ld.now += 601
    ld.tick()
    assert ld.tasks() == ["emergency-merge"]


# --- use_preview_test: the pre-landing train is a per-leader switch (claunch-q3fvj) ---

def _preview(ld, on):
    ld.st = runtime.set_input("use_preview_test", on, caller=runtime.CALLER_USER, **ld.kw())
    return ld.status()


def _window(ld):
    """intake -> integrate -> a level repository: the window's review node."""
    ld.report("intake")
    ld.select("integrate")
    _level(ld)
    return ld.tasks()


def test_use_preview_test_is_a_person_owned_switch_that_defaults_on(tmp_path):
    spec = _chart().meta["inputs"]["use_preview_test"]
    assert spec["type"] == "bool" and spec["default"] is True
    assert spec["set_by"] == ["user"]  # the driver cannot drop its own gate
    ld = Leader(tmp_path)
    assert ld.st["inputs"]["use_preview_test"] is True
    with pytest.raises(runtime.FlowError):
        runtime.set_input("use_preview_test", False, caller=runtime.CALLER_AGENT,
                          session="lead", **ld.kw())


@pytest.mark.parametrize("given", [None, True])
def test_absent_or_true_keeps_the_train_window(tmp_path, given):
    ld = Leader(tmp_path)
    if given is not None:
        _preview(ld, given)
    assert _window(ld) == ["integrate-preflight"]
    assert "claunch merge-train ready --repo <대상 저장소> --json" in _rendered(
        ld, "integrate-preflight")
    ld.report("integrate-preflight", "ok", {"batch": [{"issue": "x"}], "repo": "/repo"})
    _admit(ld)
    assert ld.tasks() == ["integrate"]
    assert "머지 직전 대조" in _rendered(ld, "integrate")


def test_a_run_without_the_input_reads_as_on():
    # A run started before the input existed holds no value. The guard is false
    # for null, so its window keeps the train.
    from claude_launcher.cflow2 import expr

    branches = _chart().node("preview-gate").get("branches")
    guard = branches[0]["guard"]
    assert guard == "$data.inputs.use_preview_test == false" and branches[1]["guard"] is None
    assert expr.evaluate(guard, {"data": {"inputs": {}}}) is False
    assert expr.evaluate(guard, {"data": {"inputs": {"use_preview_test": True}}}) is False
    assert expr.evaluate(guard, {"data": {"inputs": {"use_preview_test": False}}}) is True


def test_off_merges_on_the_three_landing_conditions_without_the_train(tmp_path):
    ld = Leader(tmp_path)
    _preview(ld, False)
    assert _window(ld) == ["integrate-preflight-direct"]
    pre = _rendered(ld, "integrate-preflight-direct")
    # the train is not consulted ...
    assert "merge_train_cli ready" not in pre
    assert "green 접두가 하고" not in pre
    assert "`claunch merge-train ready`를 읽지 않는다" in pre
    # ... the three landing conditions are, and nothing re-measures in its place
    assert "merge-tree --write-tree master <tip>" in pre
    assert "`LANDING REQUEST @ <tip>` 코멘트 증거 묶음에 표적 테스트 수치" in pre
    assert "claunch gate review-marker --issue <이슈> --cwd <대상 저장소>" in pre
    assert "재측정을 요구하지 않는다" in pre
    ld.report("integrate-preflight-direct", "ok", {"batch": [{"issue": "x"}], "repo": "/repo"})
    _admit(ld)  # the sync-pause admission stands on this path too
    assert ld.tasks() == ["integrate-direct"]
    merge = _rendered(ld, "integrate-direct")
    assert "머지 직전 대조 (claunch-ary2g" not in merge
    assert "rev-parse master^{tree}" not in merge
    assert "merge-tree --write-tree master <tip>" in merge
    # the part of the merge both paths share is the same text
    assert "claunch delayed-sweep enqueue --repo <대상 저장소>" in merge
    ld.report("integrate-direct", "ok", {"merges": [
        {"issue": "x", "tip": "a" * 40, "merge_sha": "b" * 40}], "master": "b" * 40,
        "repo": "/repo"})
    assert ld.tasks() == ["checkpoint-check"]


def test_off_still_returns_to_standby_on_an_empty_review_or_a_failed_merge(tmp_path):
    ld = Leader(tmp_path)
    _preview(ld, False)
    _window(ld)
    ld.report("integrate-preflight-direct", "empty", {"reason": "merge-tree: conflict"})
    assert [c["label"] for c in ld.st["choices"]] == ["standby"]
    ld.now += 300
    ld.select("integrate")
    _level(ld)
    ld.report("integrate-preflight-direct", "ok", {"batch": [{"issue": "x"}], "repo": "/repo"})
    _admit(ld)
    ld.report("integrate-direct", "fail", {"reason": "git error", "merges": [], "repo": "/repo"})
    ld.report("batch-failed", "nothing_merged", {"reason": "no successful merges"})
    assert [c["label"] for c in ld.st["choices"]] == ["standby"]


def test_a_switch_inside_a_window_applies_from_the_next_window(tmp_path):
    # The review, the admission and the merge are one branch: a batch reviewed
    # against the train is merged with the train comparisons, whatever the input
    # became meanwhile.
    ld = Leader(tmp_path)
    assert _window(ld) == ["integrate-preflight"]
    _preview(ld, False)
    ld.report("integrate-preflight", "ok", {"batch": [{"issue": "x"}], "repo": "/repo"})
    _admit(ld)
    assert ld.tasks() == ["integrate"]
    ld.report("integrate", "empty", {"reason": "base moved"})
    ld.now += 300
    ld.select("integrate")
    _level(ld)
    assert ld.tasks() == ["integrate-preflight-direct"]


def test_the_off_rule_reaches_intake_and_reflect_only_while_off(tmp_path):
    ld = Leader(tmp_path, restart_live=True)
    marker = "착지 전 트레인 측정 꺼짐 (use_preview_test=false, claunch-q3fvj)"
    assert marker not in _rendered(ld, "intake")
    _preview(ld, False)
    assert marker in _rendered(ld, "intake")
    _preview(ld, True)
    assert marker not in _rendered(ld, "intake")
    by_label = {n.label: n for n in _chart().nodes.values() if n.label}
    assert "preview-test-off" in by_label["reflect"].get("rules")
