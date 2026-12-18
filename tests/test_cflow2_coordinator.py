"""Coordinator concurrency, completion gates, and board evidence boundaries."""

from __future__ import annotations

import argparse
import subprocess

import pytest
import yaml

from claude_launcher import beads_db, cli_cflow2
from claude_launcher.cflow2 import check, coordinator, frontend, layers, runtime
from claude_launcher.cflow2.store import RunStore


def chart():
    root = layers.package_dir()
    return frontend.compile_file(root / "improv-coordinator-v2.yaml",
                                 resolve_include=lambda n: root / f"{n}.yaml")


class Driver:
    def __init__(self, path):
        self.cwd = str(path)
        self.kw = {"cwd": self.cwd, "scope": "coordinator-test", "now": 1000}
        self.st = runtime.start(chart(), caps={}, inputs={"issue": "parent-1"}, **self.kw)
        self.report("align")

    def refresh(self):
        self.st = runtime.status(tick=False, **self.kw)
        return self.st

    def find(self, kind, label, issue=None):
        hits = [x for x in self.refresh().get(kind, []) if x.get("label", "").rsplit("/", 1)[-1] == label
                and (issue is None or issue in x.get("prompt", ""))]
        assert len(hits) == 1, (kind, label, issue, self.st)
        return hits[0]["instance"]

    def report(self, label, issue=None, value=None, outcome="ok", runner=None):
        iid = self.find("tasks", label, issue)
        self.st = runtime.report(iid, outcome, value, verify_runner=runner or
                                 (lambda *_: (0, "test evidence", False)), **self.kw)
        runtime.verify_join(10)
        self.refresh()
        return self.st

    def tick(self, now):
        """Advance the run's clock to ``now`` and apply what is due there.

        ``probe_runner`` is left out on purpose: only time-based moves (a
        ``timeout`` node's deadline) fire, which is what these tests measure.
        """
        self.kw["now"] = now
        self.st = runtime.wait_tick(cwd=self.cwd, scope=self.kw["scope"], now=now)
        self.refresh()
        return self.st

    def choose(self, label, option, issue=None, caller="agent"):
        iid = self.find("choices", label, issue)
        self.st = runtime.select(iid, option, "test evidence", caller=caller, **self.kw)
        return self.st

    def fork(self, issue, board=None):
        board = board or self.cwd
        return runtime.fork("jobs", {"board": board, "issue": issue,
                                    "key": f"{board}#{issue}"}, **self.kw)

    def jobs(self):
        return RunStore(self.cwd, self.kw["scope"]).load_state()["collections"]["jobs"]["items"]


@pytest.fixture
def d(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)
    return Driver(tmp_path)


def test_packaged_chart_checks_and_preserves_worker_default():
    c = chart()
    findings = check.check(c)
    assert not [f for f in findings if f.level == "error"]
    assert {(f.code, f.node) for f in findings if f.level == "warning"} <= {
        ("unbounded-visits", None), ("concurrent-write-overlap", "coordination")}
    assert c.meta["default_child_cflow"] == "improv-worker-v2"
    assert c.meta.get("default_role") is None
    # Shared round data must never leak between dynamic issue members.
    assert not any(n.bind for n in c.nodes.values())


def test_stop_gate_and_settlement_are_gone_from_both_definitions():
    """The person's stop gate and the settlement chain it alone could reach are
    removed; termination is the user's `claunch cflow2 abort` (claunch-47zmp)."""
    root = layers.package_dir()
    for name in ("improv-coordinator-v2.yaml", "improv-coordinator-picker-v2.yaml"):
        text = (root / name).read_text(encoding="utf-8")
        doc = yaml.safe_load(text)
        for gone in ("stop-intake", "summary", "finish", "wait-finish", "final-check"):
            assert gone not in doc["nodes"], (name, gone)
        assert not doc.get("spec", {}).get("paths"), name
        for gone in ("stop-intake", "stop_request", "settlement-before-finish"):
            assert gone not in text, (name, gone)


def test_bodies_keep_only_the_intake_loop():
    root = layers.package_dir()
    coordinator = yaml.safe_load(
        (root / "improv-coordinator-v2.yaml").read_text(encoding="utf-8"))
    body = coordinator["body"]
    assert [b.get("id") if isinstance(b, dict) else b for b in body] == [
        "align", "coordination"]
    assert body[1]["group"]["do"]["loop"]["do"] == ["coordinate"]

    picker = yaml.safe_load(
        (root / "improv-coordinator-picker-v2.yaml").read_text(encoding="utf-8"))
    coordination = next(b for b in picker["body"]
                        if isinstance(b, dict) and b.get("id") == "coordination")
    steps = coordination["loop"]["do"]
    assert [s.get("id") if isinstance(s, dict) else s for s in steps] == [
        "coordinate", "picker", "board-watch"]


def test_every_packaged_v2_definition_compiles_and_checks_clean():
    root = layers.package_dir()
    paths = sorted(root.glob("*.yaml"))
    assert paths, root
    failures = {}
    for path in paths:
        compiled = frontend.compile_file(path, resolve_include=lambda n: root / f"{n}.yaml")
        errors = [(f.code, f.node) for f in check.check(compiled) if f.level == "error"]
        if errors:
            failures[path.name] = errors
    assert failures == {}


def test_two_issues_keep_owner_and_completion_separate(d):
    for issue in ("job-A", "job-B"):
        d.fork(issue)
        d.report("register", issue)
        d.choose("issue-action", "assign", issue)
    d.report("assign", "job-B", {"owner": "worker-B", "evidence": "board B"})
    d.report("assign", "job-A", {"owner": "worker-A", "evidence": "board A"})
    assert {j["issue"]: j["owner"] for j in d.jobs()} == {
        "job-A": "worker-A", "job-B": "worker-B"}
    d.choose("issue-action", "complete", "job-A")
    d.report("review-result", "job-A")
    d.report("closed", "job-A")
    assert {j["issue"]: j["status"] for j in d.jobs()} == {"job-A": "done", "job-B": "active"}
    assert d.find("tasks", "coordinate")
    assert d.find("choices", "issue-action", "job-B")


def test_duplicate_fork_does_not_reset_job(d):
    d.fork("job-A")
    d.report("register", "job-A")
    d.choose("issue-action", "assign", "job-A")
    d.report("assign", "job-A", {"owner": "worker-A", "evidence": "board A"})
    d.fork("job-A")
    assert len(d.jobs()) == 1
    assert d.jobs()[0]["owner"] == "worker-A"
    assert not [t for t in d.refresh()["tasks"] if t["label"] == "register"]


def test_same_issue_id_on_different_boards_is_independent(d, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    d.fork("job-A")
    d.fork("job-A", str(other))
    assert len(d.jobs()) == 2
    assert len({j["key"] for j in d.jobs()}) == 2


def test_definition_has_no_direct_implementation_path():
    """The parent coordinates, delegates and reviews; it never implements
    (claunch-az237.2)."""
    text = (layers.package_dir() / "improv-coordinator-v2.yaml").read_text(encoding="utf-8")
    for gone in ("direct-prepare", "direct-work", "direct-recover", "recover-direct",
                 "--direct-ready", "--direct-clean", "직접 구현", "직접 수행"):
        assert gone not in text, gone
    data = yaml.safe_load(text)
    assert "direct" not in data["collections"]
    options = data["procedures"]["coordinate-issue"]["body"][1]["loop"]["do"]["try"]["choose"]["options"]
    assert "direct" not in options and "assign" in options


def coordinator_prompts():
    """The prompts the delegation policy governs, from the packaged file.

    These assertions pin what each prompt *decides* -- which work counts as a
    follow-up, which end-decision option it takes -- not the exact sentence.
    Rewording that keeps the decision passes; dropping the decision fails
    (claunch-09gbf, th-24a213).
    """
    text = (layers.package_dir() / "improv-coordinator-v2.yaml").read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    return {
        "assign": data["procedures"]["coordinate-issue"]["nodes"]["assign"]["prompt"],
        "coordinate": data["nodes"]["coordinate"]["prompt"],
    }


def test_assign_reuses_a_worker_only_for_followup_work():
    """Reuse is limited to follow-up work; a new task gets a new child.

    The old rule -- "reuse when a live child is in the same area" -- is not a
    policy any more: area overlap alone must not reuse a worker.
    """
    prompt = coordinator_prompts()["assign"]
    assert "같은 영역의 살아 있는 자식" not in prompt
    assert "같은 영역이면 재사용" not in prompt
    # The three follow-up criteria each stand as a sentence of their own:
    # (a) the same issue series, (b) rework on the same branch/PR,
    # (c) a same-file fix that only makes sense on the previous round's result.
    assert "자식 이슈" in prompt
    assert "같은 브랜치·PR" in prompt
    assert "앞 회차의 결과 위" in prompt
    # Anything outside that set is a new child; the child count is not a
    # reason (claunch-ndrel.1 removed the cap and reworded this sentence).
    assert "새 자식" in prompt
    assert "자식 수는" in prompt
    assert "근거가 아니다" in prompt


def test_assign_records_followup_or_new_child_evidence():
    prompt = coordinator_prompts()["assign"]
    assert "재사용 — " in prompt
    assert "새 자식 — " in prompt
    assert "근거가 없는 재사용을 보고하지 않는다" in prompt


def test_coordinate_takes_the_childs_end_decision_from_followup():
    prompt = coordinator_prompts()["coordinate"]
    assert "end-decision" in prompt
    # All three options carry their selection condition.
    assert "후속 작업이 있으면 new-task" in prompt
    assert "후속이 없으면 end" in prompt
    assert "hold는 사용자가 보류를 요청했을 때만" in prompt
    assert "유휴 자식을 남기지 않는다" in prompt


@pytest.mark.parametrize("place", ["assign", "coordinate"])
def test_each_policy_prompt_carries_the_context_minimization_rule(place):
    prompt = coordinator_prompts()[place]
    assert "맥락 최소화" in prompt
    assert "다른 자식의 보고 본문" in prompt


def test_reporting_coordinate_does_not_end_the_run(d):
    """Reporting the intake task is not a termination: the loop takes another
    round and the next `coordinate` stands (claunch-47zmp)."""
    d.fork("job-A")
    d.report("register", "job-A")
    d.report("coordinate")
    st = d.refresh()
    assert st["status"] == "running"
    assert d.find("tasks", "coordinate")
    assert not [c for c in st["choices"] if c["label"] == "stop-intake"]
    assert not [t for t in st["tasks"]
                if t["label"] in ("summary", "final-check", "finish")]


def test_member_failure_does_not_cancel_other_members(d):
    for issue in ("job-A", "job-B"):
        d.fork(issue)
        d.report("register", issue)
        d.choose("issue-action", "investigate", issue)
    d.report("investigate", "job-A", outcome="fail")
    d.report("recover", "job-A")
    d.report("investigate", "job-B")
    assert d.find("tasks", "coordinate")
    assert d.find("choices", "issue-action", "job-B")
    with pytest.raises(coordinator.CheckError, match="not settled"):
        coordinator.check_settled(RunStore(d.cwd, d.kw["scope"]).load_state())


def test_closed_verify_failure_keeps_issue_active(d):
    d.fork("job-A")
    d.report("register", "job-A")
    d.choose("issue-action", "complete", "job-A")
    d.report("review-result", "job-A")
    d.report("closed", "job-A", runner=lambda *_: (1, "issue is open", False))
    assert d.jobs()[0]["status"] == "active"
    assert d.find("tasks", "closed", "job-A")


def test_deferral_requires_user_answer_while_other_member_proceeds(d):
    for issue in ("job-A", "job-B"):
        d.fork(issue)
        d.report("register", issue)
    d.choose("issue-action", "defer", "job-A")
    assert d.jobs()[0]["status"] == "active"
    # Asking has only reached framing: reporting a deferred task is impossible.
    assert not [t for t in d.refresh()["tasks"] if t["label"].endswith("deferred")]
    d.choose("issue-action", "investigate", "job-B")
    d.report("investigate", "job-B")
    assert d.find("choices", "issue-action", "job-B")


def brief(problem, choices):
    return {"brief": {"problem": problem, "recommendation": choices[0], "why": "test evidence",
                      "options": [{"name": name, "summary": name, "risk": "test risk",
                                   "outcome": "test outcome", "reversibility": "reversible",
                                   "reverse_how": "test recovery"} for name in choices]}}


def test_parallel_user_deferrals_are_processed(d):
    for issue in ("job-A", "job-B"):
        d.fork(issue)
        d.report("register", issue)
        d.choose("issue-action", "defer", issue)
        d.report("ask-frame", issue, brief(issue, ["defer", "continue"]))
    asks = d.refresh()["asks"]
    assert len(asks) == 2
    first = next(a for a in asks if a["brief"]["problem"] == "job-A")
    with pytest.raises(runtime.FlowError):
        runtime.approve(first["instance"], decision="defer", caller="agent", **d.kw)
    runtime.approve(first["instance"], decision="defer", caller="user", **d.kw)
    d.report("deferred", "job-A")
    assert {j["issue"]: j["status"] for j in d.jobs()} == {"job-A": "deferred", "job-B": "active"}
    second = d.refresh()["asks"][0]
    runtime.approve(second["instance"], decision="defer", caller="user", **d.kw)
    d.report("deferred", "job-B")
    assert {j["issue"]: j["status"] for j in d.jobs()} == {
        "job-A": "deferred", "job-B": "deferred"}
    assert d.refresh()["status"] == "running"


def test_board_probe_checks_identity_status_and_argv(tmp_path, monkeypatch):
    monkeypatch.setattr(coordinator, "board_root", lambda path: path)
    calls = []
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, '[{"id":"job-A","status":"open"}]', "")
    monkeypatch.setattr(coordinator.subprocess, "run", run)
    coordinator.check_issue(str(tmp_path), "job-A", exists=True)
    with pytest.raises(coordinator.CheckError, match="expected closed"):
        coordinator.check_issue(str(tmp_path), "job-A")
    assert calls[0][0] == ["claunch", "beads", "show", "job-A", "--json"]
    assert calls[0][1]["cwd"] == str(tmp_path)
    assert "shell" not in calls[0][1]
    with pytest.raises(coordinator.CheckError, match="requested issue"):
        coordinator.check_issue(str(tmp_path), "job-B")
    with pytest.raises(coordinator.CheckError, match="key must"):
        coordinator.check_issue(str(tmp_path), "job-A", key="alias")
    with pytest.raises(coordinator.CheckError, match="invalid issue"):
        coordinator.check_issue(str(tmp_path), "--help")


@pytest.mark.parametrize("output", ["not json", "[]", "null", "{}"])
def test_unreadable_board_never_passes(tmp_path, monkeypatch, output):
    monkeypatch.setattr(coordinator, "board_root", lambda path: path)
    monkeypatch.setattr(coordinator, "_run", lambda *_: output)
    with pytest.raises(coordinator.CheckError):
        coordinator.check_issue(str(tmp_path), "job-A")


@pytest.mark.parametrize("failure", [FileNotFoundError("claunch"),
                                     subprocess.TimeoutExpired("claunch", 20)])
def test_unavailable_board_never_passes(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(coordinator, "board_root", lambda path: path)
    def run(*args, **kwargs):
        raise failure
    monkeypatch.setattr(coordinator.subprocess, "run", run)
    with pytest.raises(coordinator.CheckError, match="cannot read evidence"):
        coordinator.check_issue(str(tmp_path), "job-A")


def test_missing_or_fallback_board_is_rejected_before_command(tmp_path, monkeypatch):
    board = str(tmp_path)
    db = tmp_path / ".beads" / "beads.db"
    monkeypatch.setattr(coordinator.cli_beads, "resolve", lambda _: beads_db.BoardRef(
        name="board", db=str(db), root=board))
    with pytest.raises(coordinator.CheckError, match="existing beads"):
        coordinator.read_issue(board, "job-A")
    db.parent.mkdir(parents=True)
    db.touch()
    monkeypatch.setattr(coordinator.cli_beads, "resolve", lambda _: beads_db.BoardRef(
        name="board", db=str(db), root=str(tmp_path / "other")))
    with pytest.raises(coordinator.CheckError, match="actual board root"):
        coordinator.read_issue(board, "job-A")


@pytest.mark.parametrize("layout", ["br-file", "bd-dir"])
def test_board_root_accepts_both_on_disk_layouts(tmp_path, monkeypatch, layout):
    """``br`` keeps a single ``beads.db`` file; ``bd`` keeps an
    ``embeddeddolt`` directory and no file at all. Both are boards.

    Recognizing only the file is what made every ``bd`` board read as
    absent, and "absent" is the branch that refuses the run -- the board
    here is a ``bd`` one, so a one-shape test cannot catch this
    (claunch-v3d4i).
    """
    board = tmp_path / "repo"
    db = board / ".beads" / "beads.db"
    if layout == "br-file":
        db.parent.mkdir(parents=True)
        db.touch()
    else:
        (board / ".beads" / beads_db.DOLT_DIR_NAME).mkdir(parents=True)
    assert db.is_file() == (layout == "br-file")   # the layouts really differ
    monkeypatch.setattr(coordinator.cli_beads, "resolve", lambda _: beads_db.BoardRef(
        name="repo", db=str(db), root=str(board)))
    assert coordinator.board_root(str(board)) == str(board.resolve())



def test_removed_direct_flags_fail_with_a_reason(capsys):
    parser = argparse.ArgumentParser()
    cli_cflow2.register(parser.add_subparsers())
    for flag in ("--direct-ready", "--direct-clean"):
        args = parser.parse_args(["cflow2", "coordinator-check", flag])
        assert args.func(args) == 1
        assert "removed" in capsys.readouterr().err


def test_settlement_rechecks_closed_issue_and_direct_slot(monkeypatch):
    state = {"collections": {"jobs": {"items": [{"key": "/repo#job-A", "board": "/repo",
              "issue": "job-A", "status": "done"}]}, "direct": {"items": []}}}
    monkeypatch.setattr(coordinator, "read_issue", lambda *_: {"id": "job-A", "status": "closed"})
    coordinator.check_settled(state)
    monkeypatch.setattr(coordinator, "read_issue", lambda *_: {"id": "job-A", "status": "open"})
    with pytest.raises(coordinator.CheckError, match="expected closed"):
        coordinator.check_settled(state)
    state["collections"]["jobs"]["items"][0]["status"] = "deferred"
    coordinator.check_settled(state)
    state["collections"]["direct"]["items"] = [{"slot": "checkout"}]
    with pytest.raises(coordinator.CheckError, match="checkout"):
        coordinator.check_settled(state)
    # A run on the current definition has no ``direct`` collection at all.
    del state["collections"]["direct"]
    coordinator.check_settled(state)


def test_cli_probe_is_read_only_and_requires_context(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("CFLOW2_SCOPE", raising=False)
    parser = argparse.ArgumentParser()
    cli_cflow2.register(parser.add_subparsers())
    args = parser.parse_args(["cflow2", "coordinator-check", "--settled"])
    assert args.func(args) == 1
    assert "verify environment" in capsys.readouterr().err
