"""``claunch gate regression-targets``: handle-regression's target list stops at
failed sweep jobs created within 7 days (claunch-cqaij, th-d21c72 C2).

The leader's standby picks ``handle-regression`` and the step lists its
targets from the same gate, so a queue whose failed jobs are all older than
7 days answers 1 (no target) and the standby has nothing to pick it for."""

from __future__ import annotations

import io
import json

import pytest

from claude_launcher import cli_gate
from claude_launcher.cflow2 import layers
from claude_launcher.gates import regression_targets as rt

NOW = 1_800_000_000.0
DAY = 86400.0


def _job(ident, status="failed", age_days=1.0, **extra):
    row = {"id": ident, "status": status, "sha": "a" * 40, "issue": "claunch-x",
           "owner": "s1", "created": NOW - age_days * DAY, "receipt": None,
           "covered_by": None, "browser": ""}
    row.update(extra)
    return row


def _run(jobs, capsys, *extra):
    code = rt.main(["--jobs", json.dumps(jobs), "--now", str(NOW), *extra])
    out = capsys.readouterr().out
    return code, (json.loads(out) if out.strip() else None)


def test_only_failed_jobs_older_than_seven_days_is_no_target(capsys):
    """The issue's completion criterion: with nothing but stale failed jobs the
    gate answers 1, so handle-regression is not a candidate."""
    jobs = [_job("old1", age_days=7.5), _job("old2", age_days=30)]
    code, answer = _run(jobs, capsys)
    assert code == rt.NONE == 1
    assert answer["targets"] == []
    assert [j["id"] for j in answer["stale"]] == ["old1", "old2"]
    assert answer["stale"][0]["age_days"] == 7.5
    assert answer["max_age_days"] == 7.0


def test_a_failed_job_within_seven_days_is_a_target(capsys):
    jobs = [_job("old", age_days=10), _job("new", age_days=6.9)]
    code, answer = _run(jobs, capsys)
    assert code == rt.TARGETS == 0
    assert [j["id"] for j in answer["targets"]] == ["new"]
    assert [j["id"] for j in answer["stale"]] == ["old"]
    # the fields step 2 files the fix issue from
    assert set(rt.FIELDS) <= set(answer["targets"][0])


def test_exactly_seven_days_is_still_a_target():
    targets, stale = rt.split([_job("edge", age_days=7.0)], NOW)
    assert [j["id"] for j in targets] == ["edge"] and stale == []


def test_jobs_that_are_not_failed_are_neither(capsys):
    jobs = [_job(s, status=s) for s in ("passed", "covered", "cancelled", "running", "stuck")]
    code, answer = _run(jobs, capsys)
    assert code == rt.NONE
    assert answer["targets"] == [] and answer["stale"] == []


def test_a_failed_job_without_a_readable_created_stays_a_target():
    """An age the gate cannot read has not shown the job is old."""
    targets, stale = rt.split([_job("x", created=None), _job("y", created="bad")], NOW)
    assert [j["id"] for j in targets] == ["x", "y"] and stale == []
    assert targets[0]["age_days"] is None


def test_max_age_days_is_a_flag(capsys):
    code, answer = _run([_job("j", age_days=3)], capsys, "--max-age-days", "2")
    assert code == rt.NONE and [j["id"] for j in answer["stale"]] == ["j"]


def test_jobs_from_stdin_and_the_status_shape(capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"jobs": [_job("n")]})))
    code = rt.main(["--jobs", "-", "--now", str(NOW)])
    assert code == rt.TARGETS
    assert json.loads(capsys.readouterr().out)["targets"][0]["id"] == "n"


def test_bad_jobs_json_is_cannot_tell(capsys):
    assert rt.main(["--jobs", "{not json"]) == rt.CANNOT_TELL == 2
    assert rt.main(["--jobs", "[1, 2]"]) == rt.CANNOT_TELL
    assert "cannot tell" in capsys.readouterr().err


def test_the_queue_is_read_for_the_repo(capsys, monkeypatch):
    seen = {}

    class _Queue:
        def status(self, repo=None):
            seen["repo"] = repo
            return {"jobs": [_job("q", age_days=8)], "pauses": []}

    monkeypatch.setattr("claude_launcher.delayed_sweep.Queue", _Queue)
    code = rt.main(["--repo", "/some/repo", "--now", str(NOW)])
    assert code == rt.NONE and seen["repo"] == "/some/repo"
    assert json.loads(capsys.readouterr().out)["stale"][0]["id"] == "q"


def test_an_unreadable_queue_is_cannot_tell(capsys, monkeypatch):
    class _Queue:
        def __init__(self):
            raise OSError("locked")

    monkeypatch.setattr("claude_launcher.delayed_sweep.Queue", _Queue)
    assert rt.main(["--repo", "/r"]) == rt.CANNOT_TELL
    assert "locked" in capsys.readouterr().err


def test_the_gate_is_registered_and_runs_the_installed_copy():
    assert cli_gate.GATES["regression-targets"] == "regression_targets"
    assert "regression_targets" not in cli_gate.TREE_GATES


def test_the_leader_reads_the_gate_for_the_choice_and_the_target_list():
    """Both places handle-regression is decided read the same gate, and the
    7-day rule is stated where the leader reads it."""
    chart = layers.load("improv-leader-v2")
    step = " ".join(str(chart.node("handle-regression").get("prompt")).split())
    assert "claunch gate regression-targets --repo" in step
    assert "`targets`" in step and "`stale`" in step
    # The prose states the cutoff the gate applies; a change to the constant
    # must move the leader's text with it.
    assert f"{rt.MAX_AGE_DAYS:g}일" in step
    standby = chart.node("standby")
    prompt = " ".join(str(standby.get("prompt")).split())
    assert "claunch gate regression-targets" in prompt
    assert "exit 1" in prompt and "handle-regression을 고르지 않는다" in prompt
    opts = {o["name"]: o for o in standby.get("options")}
    assert "regression-targets" in opts["handle-regression"]["description"]


@pytest.mark.parametrize("age,code", [(8, 1), (2, 0)])
def test_through_the_dispatcher(age, code, capsys):
    jobs = json.dumps([_job("d", age_days=age)])
    assert cli_gate.run_gate("regression-targets", ["--jobs", jobs, "--now", str(NOW)]) == code
