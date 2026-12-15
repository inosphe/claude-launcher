"""``claunch gate regression-targets``: handle-regression's target list stops at
failed sweep jobs created within 7 days (claunch-cqaij, th-d21c72 C2).

The leader's standby picks ``handle-regression`` and the step lists its
targets from the same gate, so a queue whose failed jobs are all older than
7 days answers 1 (no target) and the standby has nothing to pick it for."""

from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path

import pytest

from claude_launcher import cli_gate
from claude_launcher.cflow2 import layers
from claude_launcher.gates import regression_targets as rt

SWEEP = Path(__file__).resolve().parents[1] / "tools" / "sweep.py"


def _load_sweep():
    spec = importlib.util.spec_from_file_location("sweep_verdict_targets_under_test", SWEEP)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sweep = _load_sweep()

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


# Receipt shapes reduced from the real delayed-sweep receipts of the three
# jobs the issue observed (claunch-r0z6w.1.1.2). Each has `incomplete` shards
# and its failing shard(s) ran on `pool:horde-uba-1`.
def _borrowed_window():
    return {"class": "sweep", "holder": "borrowed by pool:horde-uba-1",
            "source": "borrowed",
            "borrowed": {"machine": "pool:horde-uba-1", "platform": "windows-py3.14"}}


def _daemon_window():
    return {"class": "sweep", "holder": "pid 29508", "source": "daemon", "wait_seconds": 1.955}


def _fixture_5c004363bc45():
    """job 5c004363bc450df45a6c9633, sha 6aa2c5bdb4f5: shard 0 daemon green,
    shard 1 borrowed red, incomplete [2, 3], 11 known failures excluded."""
    return {
        "commit": "6aa2c5bdb4f50ca3f70239111cbd010128a32b18",
        "exit_code": 1, "dirty": False,
        "counts": {"passed": 12198, "skipped": 586, "xfailed": 1, "xpassed": 1, "failed": 14},
        "incomplete": [2, 3],
        "known_failures": {"excluded": 11, "nodeids": ["tests/test_a.py::test_x"],
                           "keys": ["claude-launcher/windows-py3.14"]},
        "window": _borrowed_window(),
        "shards": [
            {"index": 0, "count": 4, "exit_code": 0,
             "counts": {"passed": 6067, "skipped": 440, "xfailed": 1, "xpassed": 1},
             "window": _daemon_window()},
            {"index": 1, "count": 4, "exit_code": 1,
             "counts": {"failed": 14, "passed": 6131, "skipped": 146},
             "window": _borrowed_window()},
        ],
    }


def _fixture_e4609be20f87():
    """job e4609be20f875755e4fb23e3, sha 0a97bf17358e: both shards borrowed,
    shard 1 red, incomplete [2, 3], 26 known failures excluded."""
    return {
        "commit": "0a97bf17358ed4a7ef453fcbd8a8003e439751dd",
        "exit_code": 1, "dirty": False,
        "counts": {"failed": 27, "passed": 11484, "skipped": 1062},
        "incomplete": [2, 3],
        "known_failures": {"excluded": 26, "nodeids": ["tests/test_b.py::test_y"],
                           "keys": ["claude-launcher/windows-py3.14"]},
        "window": _borrowed_window(),
        "shards": [
            {"index": 0, "count": 4, "exit_code": 0,
             "counts": {"failed": 15, "passed": 5516, "skipped": 856},
             "window": _borrowed_window()},
            {"index": 1, "count": 4, "exit_code": 1,
             "counts": {"failed": 12, "passed": 5968, "skipped": 206},
             "window": _borrowed_window()},
        ],
    }


def _fixture_92fb19345849():
    """job 92fb19345849181021ae9c4e, sha a7920d2a6900: incomplete [1, 2, 3],
    the one shard on record is borrowed and red (2 failed, 1 known excluded)."""
    return {
        "commit": "a7920d2a69007115218c5c6bf255055e4fef0041",
        "exit_code": 1, "dirty": False,
        "counts": {"failed": 2, "passed": 6107, "skipped": 643},
        "incomplete": [1, 2, 3],
        "known_failures": {"excluded": 1, "nodeids": ["tests/test_compacting.py::test_info_carries_the_compacting_flag"],
                           "keys": ["claude-launcher/windows-py3.14"]},
        "window": _borrowed_window(),
        "shards": [
            {"index": 0, "count": 4, "exit_code": 1,
             "counts": {"failed": 2, "passed": 6107, "skipped": 643},
             "window": _borrowed_window()},
        ],
    }


def _receipt_job(tmp_path, ident, receipt, age_days=1.0):
    path = tmp_path / f"{ident}.json"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    return _job(ident, age_days=age_days, receipt=str(path))


@pytest.mark.parametrize("job_id,fixture", [
    ("5c004363bc450df45a6c9633", _fixture_5c004363bc45),
    ("e4609be20f875755e4fb23e3", _fixture_e4609be20f87),
    ("92fb19345849181021ae9c4e", _fixture_92fb19345849),
])
def test_the_three_borrowed_jobs_are_not_fix_targets(tmp_path, capsys, job_id, fixture):
    """The issue's boundary 3: before the verdict is widened, the two observed
    jobs (and the third incomplete+borrowed one) classify as not a fix target."""
    job = _receipt_job(tmp_path, job_id, fixture())
    code, answer = _run([job], capsys)
    assert code == rt.NONE == 1
    assert answer["targets"] == []
    assert [j["id"] for j in answer["borrowed"]] == [job_id]
    assert answer["inconclusive"] == [] and answer["skipped"] == []
    assert answer["receipts"]["total"] == 1
    assert answer["receipts"]["read"] == 1 and answer["receipts"]["unread"] == 0


def test_the_top_window_does_not_decide_which_shard_was_borrowed(tmp_path, capsys):
    """(a) forward: top window borrowed, shard 0 daemon green, failing shard 1
    borrowed. The verdict reads the failing shard's own window."""
    receipt = _fixture_5c004363bc45()
    assert receipt["window"]["source"] == "borrowed"
    assert receipt["shards"][0]["window"]["source"] == "daemon"
    code, answer = _run([_receipt_job(tmp_path, "a", receipt)], capsys)
    assert code == rt.NONE
    assert [j["id"] for j in answer["borrowed"]] == ["a"]
    row = answer["borrowed"][0]
    assert row["verdict"]["basis"]["incomplete"] == [2, 3]
    assert row["verdict"]["basis"]["failed_shards"] == [
        {"index": 1, "exit_code": 1, "window_source": "borrowed"}]


def test_a_borrowed_failing_shard_under_a_daemon_top_window_is_still_borrowed(tmp_path, capsys):
    """(b) reverse: top window daemon, failing shard borrowed. Reading only the
    top window would call this a real failure."""
    receipt = {
        "commit": "b" * 40, "exit_code": 1, "dirty": False,
        "counts": {"failed": 1, "passed": 10},
        "window": _daemon_window(),
        "shards": [{"index": 0, "count": 2, "exit_code": 1, "window": _borrowed_window()}],
    }
    code, answer = _run([_receipt_job(tmp_path, "b", receipt)], capsys)
    assert code == rt.NONE
    assert [j["id"] for j in answer["borrowed"]] == ["b"]


def test_incomplete_with_a_daemon_failing_shard_is_inconclusive(tmp_path, capsys):
    """(c) incomplete and the failing shard ran on the daemon: the tree was not
    fully measured and the failure is not borrowed -> inconclusive, not target."""
    receipt = {
        "commit": "c" * 40, "exit_code": 1, "dirty": False,
        "counts": {"failed": 1, "passed": 10}, "incomplete": [1, 2, 3],
        "window": _daemon_window(),
        "shards": [{"index": 0, "count": 4, "exit_code": 1, "window": _daemon_window()}],
    }
    code, answer = _run([_receipt_job(tmp_path, "c", receipt)], capsys)
    assert code == rt.INCONCLUSIVE == 3
    assert answer["targets"] == []
    assert [j["id"] for j in answer["inconclusive"]] == ["c"]


def test_a_human_skip_on_an_incomplete_borrowed_receipt_is_skipped(tmp_path, capsys):
    """(d) a person's skip is the verdict: green, not inconclusive, and the
    basis names the human verdict."""
    receipt = _fixture_5c004363bc45()
    receipt["human_verdict"] = {"verdict": "skip", "by": "user",
                                "at": "2026-12-15T00:00:00+00:00", "reason": "known"}
    assert sweep.is_green(receipt) is True
    code, answer = _run([_receipt_job(tmp_path, "d", receipt)], capsys)
    assert code == rt.NONE
    assert answer["targets"] == [] and answer["inconclusive"] == [] and answer["borrowed"] == []
    assert [j["id"] for j in answer["skipped"]] == ["d"]
    assert answer["skipped"][0]["verdict"]["basis"]["human_verdict"] == "skip"


def test_a_human_reject_on_a_borrowed_receipt_stays_a_target(tmp_path, capsys):
    receipt = _fixture_92fb19345849()
    receipt["human_verdict"] = {"verdict": "reject", "by": "user",
                                "at": "2026-12-15T00:00:00+00:00", "reason": "real"}
    code, answer = _run([_receipt_job(tmp_path, "r", receipt)], capsys)
    assert code == rt.TARGETS
    assert [j["id"] for j in answer["targets"]] == ["r"]
    assert answer["borrowed"] == []
    assert answer["targets"][0]["verdict"]["basis"]["human_verdict"] == "reject"


def test_a_red_receipt_without_incomplete_is_a_target(tmp_path, capsys):
    """(e) red on the daemon with every shard on record: a real target."""
    receipt = {
        "commit": "e" * 40, "exit_code": 1, "dirty": False,
        "counts": {"failed": 1, "passed": 10},
        "window": _daemon_window(),
        "shards": [{"index": 0, "count": 4, "exit_code": 1, "window": _daemon_window()}],
    }
    code, answer = _run([_receipt_job(tmp_path, "e", receipt)], capsys)
    assert code == rt.TARGETS == 0
    assert [j["id"] for j in answer["targets"]] == ["e"]


def test_unreadable_receipts_stay_targets_and_are_counted(tmp_path, capsys):
    """(f) no receipt path, a missing file, broken JSON: still targets (as
    before the verdict) and the answer says how many of how many could not be read."""
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    not_object = tmp_path / "not_object.json"
    not_object.write_text("[]", encoding="utf-8")
    jobs = [
        _job("none", receipt=None),
        _job("missing", receipt=str(tmp_path / "absent.json")),
        _job("broken", receipt=str(broken)),
        _job("not_object", receipt=str(not_object)),
    ]
    code, answer = _run(jobs, capsys)
    assert code == rt.TARGETS
    assert [j["id"] for j in answer["targets"]] == ["none", "missing", "broken", "not_object"]
    assert answer["receipts"]["total"] == 4
    assert answer["receipts"]["read"] == 0 and answer["receipts"]["unread"] == 4
    assert [u["id"] for u in answer["receipts"]["unread_jobs"]] == [
        "none", "missing", "broken", "not_object"]
    assert all(u["reason"] for u in answer["receipts"]["unread_jobs"])


def test_a_borrowed_receipt_with_nothing_failed_is_green_not_a_target(tmp_path, capsys):
    """(g) being borrowed does not decide the verdict: a green borrowed receipt
    is green, not a borrowed failure."""
    receipt = {
        "commit": "f" * 40, "exit_code": 0, "dirty": False,
        "counts": {"passed": 10},
        "window": _borrowed_window(),
        "shards": [{"index": 0, "count": 4, "exit_code": 0, "window": _borrowed_window()}],
    }
    assert sweep.is_green(receipt) is True
    code, answer = _run([_receipt_job(tmp_path, "g", receipt)], capsys)
    assert code == rt.NONE
    assert answer["targets"] == [] and answer["borrowed"] == [] and answer["inconclusive"] == []
    assert [j["id"] for j in answer["skipped"]] == ["g"]


def test_answer_keys_and_exit_codes_are_fixed(tmp_path, capsys):
    """(h) targets only -> 0; inconclusive only -> 3; stale only -> 1; the
    answer always carries the same keys."""
    target_receipt = {
        "commit": "1" * 40, "exit_code": 1, "dirty": False,
        "counts": {"failed": 1, "passed": 10},
        "window": _daemon_window(),
        "shards": [{"index": 0, "count": 4, "exit_code": 1, "window": _daemon_window()}],
    }
    inconclusive_receipt = {
        "commit": "2" * 40, "exit_code": 1, "dirty": False,
        "counts": {"failed": 1, "passed": 10}, "incomplete": [1, 2, 3],
        "window": _daemon_window(),
        "shards": [{"index": 0, "count": 4, "exit_code": 1, "window": _daemon_window()}],
    }
    target_job = _receipt_job(tmp_path, "t", target_receipt)
    inconclusive_job = _receipt_job(tmp_path, "i", inconclusive_receipt)
    stale_job = _job("s", age_days=8)
    keys = {"max_age_days", "now", "targets", "stale", "borrowed",
            "inconclusive", "skipped", "receipts"}

    code, answer = _run([target_job, inconclusive_job, stale_job], capsys)
    assert code == rt.TARGETS == 0
    assert set(answer) == keys
    assert [j["id"] for j in answer["targets"]] == ["t"]
    assert [j["id"] for j in answer["inconclusive"]] == ["i"]
    assert [j["id"] for j in answer["stale"]] == ["s"]
    assert answer["borrowed"] == [] and answer["skipped"] == []

    code, answer = _run([inconclusive_job, stale_job], capsys)
    assert code == rt.INCONCLUSIVE == 3
    assert set(answer) == keys
    assert answer["targets"] == []

    code, answer = _run([stale_job], capsys)
    assert code == rt.NONE == 1
    assert set(answer) == keys


def test_is_green_uses_the_shared_verdict_and_falls_back_without_it(tmp_path, monkeypatch):
    receipt = _fixture_5c004363bc45()
    assert sweep.is_green(receipt) is False
    green = {"exit_code": 0, "counts": {"passed": 1}, "dirty": False}
    assert sweep.is_green(green) is True
    monkeypatch.setattr(sweep, "VERDICT_MODULE", tmp_path / "absent.py")
    assert sweep.is_green(green) is True
    assert sweep.is_green(receipt) is False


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


def test_verdict_constants_stay_in_step_with_sweep_and_window():
    """The constants sweep_verdict judges with are copies of the ones
    tools/sweep.py and the window module define; a change to either side
    must fail here instead of drifting silently (claunch-r0z6w.1.1.2.1)."""
    from claude_launcher import test_window
    from claude_launcher.daemon import window as window_mod
    from claude_launcher.gates import sweep_verdict

    assert sweep_verdict.HUMAN_VERDICT == sweep.HUMAN_VERDICT
    assert sweep_verdict.ENDING_VERDICTS == window_mod.ENDING_VERDICTS
    assert sweep_verdict.ENDING_VERDICTS == test_window.ENDING_VERDICTS


def test_the_leader_reads_the_gate_for_the_choice_and_the_target_list():
    """Both places handle-regression is decided read the same gate, and the
    7-day rule and the receipt verdicts are stated where the leader reads them."""
    chart = layers.load("improv-leader-v2")
    step = " ".join(str(chart.node("handle-regression").get("prompt")).split())
    assert "claunch gate regression-targets --repo" in step
    assert "`targets`" in step and "`stale`" in step
    for name in ("`borrowed`", "`inconclusive`", "`skipped`"):
        assert name in step
    assert "수정 이슈도 워커도 만들지 않는다" in step
    assert "exit 3" in step or "3 targets 없이" in step
    # The prose states the cutoff the gate applies; a change to the constant
    # must move the leader's text with it.
    assert f"{rt.MAX_AGE_DAYS:g}일" in step
    done_when = " ".join(str(chart.node("handle-regression").get("done_when")).split())
    for name in ("borrowed", "inconclusive", "skipped"):
        assert name in done_when
    assert "수정 이슈도 워커도 만들지 않는다" in done_when
    standby = chart.node("standby")
    prompt = " ".join(str(standby.get("prompt")).split())
    assert "claunch gate regression-targets" in prompt
    assert "exit 1" in prompt and "handle-regression을 고르지 않는다" in prompt
    assert "exit 3" in prompt and "`inconclusive`" in prompt
    opts = {o["name"]: o for o in standby.get("options")}
    description = opts["handle-regression"]["description"]
    assert "regression-targets" in description
    for name in ("borrowed", "inconclusive", "skipped"):
        assert name in description
    assert "수정 이슈도 워커도 만들지 않는다" in description


@pytest.mark.parametrize("age,code", [(8, 1), (2, 0)])
def test_through_the_dispatcher(age, code, capsys):
    jobs = json.dumps([_job("d", age_days=age)])
    assert cli_gate.run_gate("regression-targets", ["--jobs", jobs, "--now", str(NOW)]) == code
