"""improv-coordinator-picker-v2: single picker choose, in-run call, board probe,
reviewed evidence gate, generation resume key, empty-jobs seed.

The compiled definition lives beside this checkout's package source; compile it
by an explicit path (not ``layers.package_dir()``) so the worktree copy is the
one under test whether it runs here or on master after landing.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

from claude_launcher.cflow2 import check, frontend, ir, runtime
from claude_launcher.cflow2.store import RunStore

PICKER = Path(__file__).resolve().parents[1] / "src/claude_launcher/workflows/v2/improv-coordinator-picker-v2.yaml"


def chart():
    return frontend.compile_file(PICKER, resolve_include=lambda n: PICKER.parent / f"{n}.yaml")


def _ok_verify(*_):
    return (0, "test evidence", False)


class Driver:
    def __init__(self, path, **inputs):
        self.cwd = str(path)
        self.kw = {"cwd": self.cwd, "scope": "picker-test", "now": 1000}
        base = {"issue": "parent-1", "board": "/board/root"}
        base.update(inputs)
        self.st = runtime.start(chart(), caps={}, inputs=base, **self.kw)
        self.report("align")

    def refresh(self):
        self.st = runtime.status(tick=False, **self.kw)
        return self.st

    def find(self, kind, label, must_not=False):
        hits = [x for x in self.refresh().get(kind, [])
                if x.get("label", "").rsplit("/", 1)[-1] == label]
        assert (len(hits) == 0) if must_not else (len(hits) == 1), (kind, label, self.st)
        return None if must_not else hits[0]["instance"]

    def report(self, label, value=None, outcome="ok"):
        iid = self.find("tasks", label)
        self.st = runtime.report(iid, outcome, value, verify_runner=_ok_verify, **self.kw)
        runtime.verify_join(10)
        self.refresh()
        return self.st

    def pick(self, option, value=None, reason="test evidence"):
        iid = self.find("choices", "picker")
        self.st = runtime.select(iid, option, reason, caller="agent", value=value, **self.kw)
        self.refresh()
        return self.st

    def tick(self, now, probe_runner=None):
        self.kw["now"] = now
        self.st = runtime.wait_tick(cwd=self.cwd, scope=self.kw["scope"], now=now,
                                    probe_runner=probe_runner)
        self.refresh()
        return self.st

    def back_to_picker(self):
        """Leave a just-finished dispatch and come back to the picker.

        After the in-run call returns the loop opens the stop gate (300 s
        window) then sleeps on board-watch. Expire the gate, end the board
        wait with a probe that reports a change, and report coordinate so the
        picker stands again.
        """
        if [c for c in self.refresh()["choices"] if c.get("label") == "stop-intake"]:
            self.tick(self.kw["now"] + 301)
        if self.refresh().get("waits"):
            self.tick(self.kw["now"] + 301, probe_runner=lambda probe, cwd: (0, "changed"))
        self.report("coordinate", value={"stop_request": ""})
        assert [c for c in self.refresh()["choices"] if c.get("label") == "picker"]

    def jobs(self):
        return RunStore(self.cwd, self.kw["scope"]).load_state()["collections"]["jobs"]["items"]


@pytest.fixture
def d(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    return Driver(tmp_path)


def test_chart_compiles_clean():
    c = chart()
    findings = check.check(c)
    assert not [f for f in findings if f.level == "error"]


def test_fresh_run_starts_with_empty_jobs(d):
    assert d.jobs() == []


def test_picker_fields_reject_action_outside_list(d):
    d.report("coordinate", value={"stop_request": ""})
    with pytest.raises(runtime.FlowError):
        d.pick("issue", {"issue": "job-A", "action": "bogus"})
    # the run is unchanged: the picker is still the open choice
    assert d.find("choices", "picker")


def test_picker_dispatches_into_coordinate_issue(d):
    d.report("coordinate", value={"stop_request": ""})
    d.pick("issue", {"issue": "job-A", "action": "investigate"})
    # the compile-time call expanded: register runs first, then investigate
    assert d.find("tasks", "register")
    d.report("register", value={"key": "b#job-A"})
    assert d.find("tasks", "investigate")
    assert [j["key"] for j in d.jobs()] == ["b#job-A"]


def test_complete_without_review_is_rejected(d):
    d.report("coordinate", value={"stop_request": ""})
    d.pick("issue", {"issue": "job-A", "action": "complete"})
    d.report("register", value={"key": "b#job-A"})
    # no reviewed record yet: the gate routes to review-result, never to closed
    assert d.find("tasks", "review-result")
    d.find("tasks", "closed", must_not=True)
    assert [j["status"] for j in d.jobs()] == ["active"]


def test_complete_after_review_reaches_closed(d):
    d.report("coordinate", value={"stop_request": ""})
    # review first: review-result pushes the reviewed record
    d.pick("issue", {"issue": "job-A", "action": "review"})
    d.report("register", value={"key": "b#job-A"})
    d.report("review-result", {"passed": True})
    d.back_to_picker()
    # now complete passes the evidence gate and reaches the closed check
    d.pick("issue", {"issue": "job-A", "action": "complete"})
    d.report("register", value={"key": "b#job-A"})
    assert d.find("tasks", "closed")
    d.find("tasks", "review-result", must_not=True)


def test_review_that_asked_for_rework_does_not_open_the_gate(d):
    # a review that found deficiencies and re-instructed the worker is not a
    # pass: it reports passed=False and records no reviewed evidence.
    d.report("coordinate", value={"stop_request": ""})
    d.pick("issue", {"issue": "job-A", "action": "review"})
    d.report("register", value={"key": "b#job-A"})
    d.report("review-result", {"passed": False})
    d.back_to_picker()
    # complete must still route to review-result, never to closed
    d.pick("issue", {"issue": "job-A", "action": "complete"})
    d.report("register", value={"key": "b#job-A"})
    assert d.find("tasks", "review-result")
    d.find("tasks", "closed", must_not=True)


def test_resume_generation_key_is_a_second_record(d):
    d.report("coordinate", value={"stop_request": ""})
    d.pick("issue", {"issue": "job-A", "action": "investigate"})
    d.report("register", value={"key": "b#job-A"})
    d.report("investigate")
    d.back_to_picker()
    # resume: the agent picks the next generation key; it is a distinct record
    d.pick("issue", {"issue": "job-A", "action": "investigate"})
    d.report("register", value={"key": "b#job-A#2"})
    keys = [j["key"] for j in d.jobs()]
    assert keys == ["b#job-A", "b#job-A#2"]


def _probe_text() -> str:
    nodes = chart().nodes.values()
    probes = [n.get("probe") for n in nodes if n.get("probe")]
    hit = [p for p in probes if "closed-after" in p]
    assert len(hit) == 1, probes
    return hit[0]


def _run_probe(tmp_path, listing: str) -> int:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "claunch"
    stub.write_text("#!/bin/sh\nprintf '%s\\n' '" + listing + "'\n", encoding="utf-8")
    stub.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    proc = subprocess.run(["bash", "-c", _probe_text()], cwd=str(tmp_path),
                          capture_output=True, text=True, env=env)
    return proc.returncode


def test_probe_exits_1_when_board_has_no_change(tmp_path):
    # both queries return an empty array: no new unassigned issue, no recent close
    assert _run_probe(tmp_path, "[]") == 1


def test_probe_exits_0_when_a_row_appears(tmp_path):
    # a non-empty array from either query wakes the driver
    assert _run_probe(tmp_path, '[{"id":"x"}]') == 0


def picker_prompts():
    """The three prompts the delegation policy governs, in the picker.

    The picker is a variant of improv-coordinator-v2, so the same decisions
    hold here: which work counts as a follow-up, which end-decision option is
    taken, and that idle children are closed (claunch-09gbf, th-24a213,
    claunch-09gbf.1). These pin the decision, not the sentence.
    """
    data = yaml.safe_load(PICKER.read_text(encoding="utf-8"))
    return {
        "assign": data["procedures"]["coordinate-issue"]["nodes"]["assign"]["prompt"],
        "coordinate": data["nodes"]["coordinate"]["prompt"],
        "summary": data["nodes"]["summary"]["prompt"],
    }


def test_picker_assign_reuses_a_worker_only_for_followup_work():
    """Reuse is limited to follow-up work; a new task gets a new child.

    The picker used to say "reuse when a live child is in the same area" --
    area overlap alone must not reuse a worker.
    """
    prompt = picker_prompts()["assign"]
    assert "같은 영역의 살아 있는 자식" not in prompt
    assert "같은 영역이면 재사용" not in prompt
    # The three follow-up criteria each stand on their own:
    # (a) the same issue series, (b) rework on the same branch/PR,
    # (c) a same-file fix that only makes sense on the previous round's result.
    assert "자식 이슈" in prompt
    assert "같은 브랜치·PR" in prompt
    assert "앞 회차의 결과 위" in prompt
    # Anything outside that set is a new child; the child cap is not a reason.
    assert "새 자식" in prompt
    assert "자식 수 상한은" in prompt
    assert "근거가 아니다" in prompt


def test_picker_assign_records_followup_or_new_child_evidence():
    prompt = picker_prompts()["assign"]
    assert "재사용 — " in prompt
    assert "새 자식 — " in prompt
    assert "근거가 없는 재사용을 보고하지 않는다" in prompt


def test_picker_coordinate_takes_the_childs_end_decision_from_followup():
    prompt = picker_prompts()["coordinate"]
    assert "end-decision" in prompt
    # All three options carry their selection condition.
    assert "후속 작업이 있으면 new-task" in prompt
    assert "후속이 없으면 end" in prompt
    assert "hold는 사용자가 보류를 요청했을 때만" in prompt
    assert "유휴 자식을 남기지 않는다" in prompt


def test_picker_summary_closes_idle_children_with_end():
    prompt = picker_prompts()["summary"]
    assert "후속이 없는 자식" in prompt
    assert "end로 닫혀 있었는지 확인" in prompt
    assert "남아 있으면 end로 정리한다" in prompt


@pytest.mark.parametrize("place", ["assign", "coordinate", "summary"])
def test_each_picker_policy_prompt_carries_the_context_minimization_rule(place):
    prompt = picker_prompts()[place]
    assert "맥락 최소화" in prompt
    assert "다른 자식의 보고 본문" in prompt
