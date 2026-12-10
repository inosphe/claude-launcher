"""The milestone verifier (claunch-hj97k.3).

A play-check result (schema 1, unreal-setup-dtk) is read against the open
verify items by exact ``tests[].name`` match; a result of another HEAD, or one
whose status is timeout / no_tests / error / build_failed, confirms nothing.
The two fixtures are the measured result JSONs posted on unreal-setup-dtk
(run 1 no_tests, run 2 passed 40/40), unwrapped from the terminal's 80
columns.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from claude_launcher import cli_milestone, fleet, milestone
from test_milestone import NAME, PLANNER, commit, git, milestone_board  # noqa: F401
from test_milestone_verify import _merged

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "play_check"
RUN1 = json.loads((FIXTURES / "run1_no_tests.json").read_text(encoding="utf-8"))
RUN2 = json.loads((FIXTURES / "run2_passed.json").read_text(encoding="utf-8"))
HEAD = RUN2["head"]
#: A real milestone HEAD (shelter-zero-2 milestone/sz-m1 @ c8427c9, unreal-setup-dtk
#: comment of s1061-c, th-636741 m-7684f68a): build included, 206.5 s.
RUN3 = json.loads((FIXTURES / "run3_sz_m1_passed.json").read_text(encoding="utf-8"))
M1 = "a" * 40
PASSING = "System.Core.Math.Evaluate.Valid Expressions With Whitespaces"


def board_with(*verify, planner=PLANNER):
    """s1 closed with one MILESTONE MERGED carrying ``verify``."""
    b = milestone_board(scopes=("s1", "s2"), planner=planner)
    b.rows["s1"]["status"] = "closed"
    b.comment("s1", "DESIGN run1 @ base\n허용 파일: Source/Foo.cpp")
    b.comment("s1", _merged(M1, verify=verify))
    return b


ITEMS = (f"공백 든 수식 :: automation:{PASSING}",
         "접두만 같은 이름 :: automation:System.Core.Math.Evaluate",
         "stat unit 정적 값 :: dump:stat unit",
         "없는 덤프 :: dump:stat fps",
         "화면 배치 :: visual")


def verdicts(judged):
    return [(r["what"], r["verdict"]) for r in judged["items"]]


# --------------------------------------------------------------------------- #
# judging one result
# --------------------------------------------------------------------------- #

def test_the_measured_pass_matches_by_exact_name_only():
    b = board_with(*ITEMS)
    judged = milestone.judge_play_check(milestone.verify_items(b, NAME), RUN2, head=HEAD)
    assert judged["unconfirmed"] == "" and judged["build_mismatch"] is False
    assert verdicts(judged) == [("공백 든 수식", "passed"), ("접두만 같은 이름", "missing"),
                                ("stat unit 정적 값", "judge"), ("없는 덤프", "missing"),
                                ("화면 배치", "visual")]
    passed = judged["items"][0]
    assert PASSING in passed["evidence"] and HEAD in passed["evidence"]
    assert judged["items"][2]["output"].endswith("dump-1.txt")
    assert judged["counts"] == {"passed": 1, "failed": 0, "missing": 2, "judge": 1,
                                "visual": 1}


def test_the_measured_milestone_head_passes_its_play_tests_by_exact_name():
    b = board_with("배회가 집 근처에 머문다 :: automation:EcsSample.Play.Exploration.WanderStaysNearHome",
                   "데디케이티드 PIE 시작 :: automation:EcsSample.Play.Smoke.DedicatedPieStarts",
                   "필터 접두만 :: automation:EcsSample.Play.")
    judged = milestone.judge_play_check(milestone.verify_items(b, NAME), RUN3,
                                        head=RUN3["head"])
    assert judged["unconfirmed"] == "" and judged["build_mismatch"] is False
    assert [v for _, v in verdicts(judged)] == ["passed", "passed", "missing"]
    # The same result read against run2's HEAD confirms nothing.
    other = milestone.judge_play_check(milestone.verify_items(b, NAME), RUN3, head=HEAD)
    assert other["counts"]["passed"] == 0 and other["unconfirmed"]


def test_the_measured_no_tests_confirms_nothing():
    b = board_with(*ITEMS)
    judged = milestone.judge_play_check(milestone.verify_items(b, NAME), RUN1, head=RUN1["head"])
    assert judged["unconfirmed"].startswith("status no_tests")
    # The dumps[] of a no_tests run are there, but the run confirmed nothing.
    assert [v for _, v in verdicts(judged)] == ["missing"] * 4 + ["visual"]


def test_a_result_of_another_head_leaves_every_item_unconfirmed_with_its_reason():
    b = board_with(*ITEMS)
    target = "d" * 40
    judged = milestone.judge_and_record(b, NAME, RUN2, head=target, record=True, by="v")
    assert [v for _, v in verdicts(judged)] == ["missing"] * 4 + ["visual"]
    assert HEAD in judged["unconfirmed"] and target in judged["unconfirmed"]
    assert judged["recorded"] == []
    assert not [c for c in b.rows["s1"]["comments"] if c.startswith("PLAY ")]
    note = b.rows["E"]["comments"][-1]
    assert note.startswith(f"PLAY CHECK RUN @ {target}: passed")
    assert f"- unconfirmed: result head {HEAD}" in note
    assert all(i["state"] == "open" for i in milestone.verify_items(b, NAME))


def test_a_timeout_keeps_its_finished_tests_as_evidence_only():
    b = board_with(ITEMS[0])
    result = {**RUN2, "status": "timeout", "ok": False, "error": "timed out after 3600s"}
    judged = milestone.judge_play_check(milestone.verify_items(b, NAME), result, head=HEAD)
    [row] = judged["items"]
    assert row["verdict"] == "missing"
    assert row["why"] == "status timeout: timed out after 3600s"
    assert row["partial"] == [f"{PASSING}: passed"]


@pytest.mark.parametrize("status", ["error", "no_tests", "weird"])
def test_other_statuses_confirm_nothing(status):
    b = board_with(ITEMS[0])
    judged = milestone.judge_play_check(milestone.verify_items(b, NAME),
                                        {**RUN2, "status": status}, head=HEAD)
    assert verdicts(judged) == [("공백 든 수식", "missing")]


def test_a_build_failure_is_a_build_mismatch_reported_apart():
    b = board_with(ITEMS[0])
    result = {**RUN1, "status": "build_failed", "error": "UBT exit 6", "tests": []}
    judged = milestone.judge_and_record(b, NAME, result, head=RUN1["head"], post=True)
    assert judged["build_mismatch"] is True
    assert verdicts(judged) == [("공백 든 수식", "missing")]
    note = b.rows["E"]["comments"][-1]
    assert "- build mismatch:" in note and "UBT exit 6" in note


def test_a_skipped_or_doubled_row_is_missing():
    b = board_with(ITEMS[0])
    items = milestone.verify_items(b, NAME)
    row = {"name": PASSING, "result": "skipped"}
    assert verdicts(milestone.judge_play_check(items, {**RUN2, "tests": [row]}, head=HEAD)) \
        == [("공백 든 수식", "missing")]
    two = [{"name": PASSING, "result": "passed"}, {"name": PASSING, "result": "failed"}]
    got = milestone.judge_play_check(items, {**RUN2, "tests": two}, head=HEAD)
    assert got["items"][0]["verdict"] == "missing" and "disagree" in got["items"][0]["why"]


def test_reading_the_output_finds_the_json_after_log_lines():
    text = "building...\nrunning tests\n" + json.dumps(RUN2, indent=2)
    assert milestone.read_play_check(text)["status"] == "passed"
    broken = milestone.read_play_check("editor crashed\n{not json")
    assert broken["status"] == "error" and "no result JSON" in broken["error"]


def test_the_exec_placeholder_takes_the_open_dump_commands():
    b = board_with(*ITEMS)
    items = milestone.verify_items(b, NAME)
    assert milestone.play_check_command("ue-setup play-check {exec}", items) == \
        'ue-setup play-check --exec "stat unit" --exec "stat fps"'
    assert milestone.play_check_command("ue-setup play-check", items) == "ue-setup play-check"


# --------------------------------------------------------------------------- #
# recording and where the scheduler goes next
# --------------------------------------------------------------------------- #

def failing(name):
    return {**RUN2, "tests": [{"name": name, "result": "failed", "seconds": 1.0,
                               "log": "editor.log", "detail": "expected 4 got 0"}]}


def test_record_writes_passed_and_failed_and_the_scheduler_goes_back_to_dispatch():
    b = board_with(ITEMS[0], "실패 :: automation:Proj.Fails")
    judged = milestone.judge_and_record(b, NAME, failing("Proj.Fails"), head=HEAD,
                                        record=True, by="verify")
    assert judged["errors"] == []
    assert [r["result"] for r in judged["recorded"]] == ["failed"]
    followup = judged["recorded"][0]["followup"]
    assert "expected 4 got 0" in b.rows[followup]["description"]
    nxt = milestone.verify_next(b, NAME, fail_limit=3)
    assert nxt["next"] == "dispatch" and nxt["followup_open"] == [judged["items"][1]["id"]]
    # The follow-up landed: what is left goes on the confirm request.
    b.rows[followup]["status"] = "closed"
    assert milestone.verify_next(b, NAME, fail_limit=3)["next"] == "confirm"


def _fail_at(b, head):
    return milestone.judge_and_record(b, NAME, {**failing("Proj.Fails"), "head": head},
                                      head=head, record=True)


def test_three_fix_attempts_go_to_a_person():
    """failures counts fix attempts: each failure here comes after the last
    follow-up closed, so each one made a scope of its own."""
    b = board_with("실패 :: automation:Proj.Fails")
    for i in range(3):
        got = _fail_at(b, f"{i + 1}" * 40)
        b.rows[got["recorded"][0]["followup"]]["status"] = "closed"
    [item] = milestone.verify_items(b, NAME)
    assert item["failures"] == 3 and len(set(item["followups"])) == 3
    assert milestone.verify_next(b, NAME, fail_limit=4)["next"] == "confirm"
    nxt = milestone.verify_next(b, NAME, fail_limit=3)
    assert nxt["next"] == "ask" and nxt["over_limit"] == [item["id"]]


def test_failing_again_while_the_follow_up_is_open_is_one_attempt():
    """Review of hj97k.3 (th-109757): the HEAD moved three times under one open
    follow-up -- the same fix is pending, so the limit is not reached."""
    b = board_with("실패 :: automation:Proj.Fails")
    made = {_fail_at(b, f"{i + 1}" * 40)["recorded"][0]["followup"] for i in range(3)}
    assert len(made) == 1
    [item] = milestone.verify_items(b, NAME)
    assert item["failures"] == 1
    assert milestone.verify_next(b, NAME, fail_limit=1)["next"] == "ask"
    assert milestone.verify_next(b, NAME, fail_limit=2)["next"] == "dispatch"
    # The follow-up landed and the item failed again: a second attempt.
    b.rows[made.pop()]["status"] = "closed"
    _fail_at(b, "4" * 40)
    [item] = milestone.verify_items(b, NAME)
    assert item["failures"] == 2 and len(set(item["followups"])) == 2


def test_a_failure_with_no_follow_up_counts_once_per_head():
    """A PLAY FAILED record that names no follow-up (written by hand or by an
    older call) is one attempt per HEAD."""
    b = board_with("실패 :: automation:Proj.Fails")
    [item] = milestone.verify_items(b, NAME)
    for head in ("1" * 40, "1" * 12, "2" * 40):
        b.comment("s1", f"PLAY FAILED: @ {head} {item['id']}\n- evidence: x")
    [item] = milestone.verify_items(b, NAME)
    assert item["state"] == "failed" and item["followups"] == []
    assert item["failures"] == 2


def test_nothing_open_goes_to_confirm():
    b = board_with(ITEMS[0])
    milestone.judge_and_record(b, NAME, RUN2, head=HEAD, record=True)
    nxt = milestone.verify_next(b, NAME, fail_limit=3)
    assert nxt == {**nxt, "next": "confirm", "open": 0}


def test_judge_records_no_dump_item():
    """dump output carries no runtime state of the test (NOTE m-83acd1d7):
    judge leaves a dump item to the verifier's reading of static values and
    records only automation verdicts."""
    b = board_with(*ITEMS)
    judged = milestone.judge_and_record(b, NAME, RUN2, head=HEAD, record=True)
    dump_ids = {r["id"] for r in judged["items"] if r["kind"] == "dump"}
    assert dump_ids and not dump_ids & {r["item"] for r in judged["recorded"]}
    assert [r["kind"] for r in judged["items"] if r["id"] in
            {x["item"] for x in judged["recorded"]}] == ["automation"]
    still = {i["id"] for i in milestone.verify_items(b, NAME)}
    assert dump_ids <= still


def test_the_verifier_marks_a_head_started_once_and_reuses_its_run():
    """Review of hj97k.3: the mid-dispatch check sends no second request for a
    HEAD the verifier took (STARTED) or checked (RUN)."""
    b = board_with(*ITEMS)
    got = milestone.verify_start(b, NAME, head=HEAD)
    assert got["started"] and got["checked"] == ""
    assert b.rows["E"]["comments"][-1] == f"PLAY CHECK STARTED @ {HEAD}"
    again = milestone.verify_start(b, NAME, head=HEAD)
    assert not again["started"] and again["checked"] == "started"
    assert sum(t.startswith("PLAY CHECK STARTED") for t in b.rows["E"]["comments"]) == 1
    milestone.judge_and_record(b, NAME, RUN2, head=HEAD, record=True)
    st = milestone.verify_start(b, NAME, head=HEAD)
    assert not st["started"] and st["checked"] == "run"
    assert st["counts"] == {"passed": 1, "failed": 0, "missing": 2, "judge": 1, "visual": 1}
    # Another HEAD is not checked yet.
    assert milestone.play_check_state(b, "E", "f" * 40)["checked"] == ""


def test_a_verified_line_of_another_head_is_stale():
    b = board_with(*ITEMS)
    nxt = milestone.verify_next(b, NAME, fail_limit=3, head="1" * 40, sent="2" * 40)
    assert nxt["next"] == "wait" and nxt["stale"] is True
    same = milestone.verify_next(b, NAME, fail_limit=3, head="2" * 12, sent="2" * 40)
    assert same["stale"] is False and same["next"] == "confirm"


def _cli(argv, monkeypatch, board):
    monkeypatch.setattr(cli_milestone, "_board", lambda args: board)
    parser = argparse.ArgumentParser()
    cli_milestone.register(parser.add_subparsers(dest="cmd"))
    args = parser.parse_args(["milestone", *argv])
    return args.func(args)


def test_judge_and_next_from_the_cli(monkeypatch, capsys, tmp_path):
    b = board_with(*ITEMS)
    result = tmp_path / "result.json"
    result.write_text("log line\n" + json.dumps(RUN2), encoding="utf-8")
    monkeypatch.setenv("CLAUNCH_SESSION", "s1433-ae-v")
    assert _cli(["verify", "judge", "--spec", NAME, "--result", str(result), "--head", HEAD,
                 "--record", "--json"], monkeypatch, b) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and out["posted"] and out["counts"]["passed"] == 1
    assert b.rows["s1"]["comments"][-1].startswith(f"PLAY VERIFIED @ {HEAD}")
    assert "(by s1433-ae-v)" in b.rows["s1"]["comments"][-1].splitlines()[0]
    assert _cli(["verify", "next", "--spec", NAME, "--json"], monkeypatch, b) == 0
    assert json.loads(capsys.readouterr().out)["next"] == "confirm"
    assert _cli(["verify", "next", "--spec", NAME, "--head", "1" * 40, "--sent", HEAD,
                 "--json"], monkeypatch, b) == 0
    assert json.loads(capsys.readouterr().out)["next"] == "wait"
    assert _cli(["verify", "start", "--spec", NAME, "--head", HEAD, "--json"],
                monkeypatch, b) == 0
    assert json.loads(capsys.readouterr().out)["checked"] == "run"


# --------------------------------------------------------------------------- #
# the target and the verifier's checkout
# --------------------------------------------------------------------------- #

@pytest.fixture
def code(tmp_path):
    main = tmp_path / "repo"
    main.mkdir()
    git(main, "init", "-q", "-b", "master")
    first = commit(main, "a.txt", "a")
    git(main, "branch", "milestone/shelter-M1")
    git(main, "checkout", "-q", "milestone/shelter-M1")
    second = commit(main, "b.txt", "b")
    git(main, "checkout", "-q", "master")
    return {"main": main, "first": first, "second": second}


def test_the_target_needs_a_passed_build_at_the_integration_head(code):
    planner = {**PLANNER, "repo": str(code["main"]), "build_command": "build-server",
               "play_check_command": "ue-setup play-check {exec}"}
    b = board_with(ITEMS[0], planner=planner)
    got = milestone.play_check_target(b, NAME)
    assert got["head"] == code["second"] and got["ready"] is False and got["build"] == "none"
    b.comment("E", f"ENGINE BUILD passed @ {code['first']}")
    assert milestone.play_check_target(b, NAME)["ready"] is False
    b.comment("E", f"ENGINE BUILD passed @ {code['second']}")
    got = milestone.play_check_target(b, NAME)
    assert got["ready"] and got["command"] == "ue-setup play-check {exec}" and got["open"] == 1
    assert got["verify_branch"] == "milestone/shelter-M1-verify"
    assert got["checked"] == ""
    milestone.verify_start(b, NAME, head=code["second"])
    assert milestone.play_check_target(b, NAME)["checked"] == "started"


def test_no_play_check_command_is_not_run(code):
    b = board_with(ITEMS[0], planner={**PLANNER, "repo": str(code["main"])})
    got = milestone.play_check_target(b, NAME)
    assert got["ready"] and got["build"] == "not-run" and got["result"] == "not-run"
    assert milestone.run_play_check(b, NAME, worktree=str(code["main"]),
                                    out="unused.json")["result"] == "not-run"


def test_the_checkout_moves_to_the_target_and_keeps_a_persons_edit(code, tmp_path):
    b = board_with(ITEMS[0], planner={**PLANNER, "repo": str(code["main"])})
    path = tmp_path / "verify"
    got = milestone.verify_checkout(b, NAME, head=code["first"], path=str(path))
    assert got["created"] and got["head"] == code["first"]
    assert got["branch"] == "milestone/shelter-M1-verify"
    got = milestone.verify_checkout(b, NAME, head=code["second"], path=str(path))
    assert got["moved"] and not got["created"] and (path / "b.txt").exists()
    (path / "a.txt").write_text("edited", encoding="utf-8")
    with pytest.raises(milestone.MilestoneError, match="tracked changes"):
        milestone.verify_checkout(b, NAME, head=code["first"], path=str(path))
    with pytest.raises(milestone.MilestoneError, match="full SHA"):
        milestone.verify_checkout(b, NAME, head=code["first"][:12], path=str(path))


# --------------------------------------------------------------------------- #
# the Fleet preset delegates the verifier
# --------------------------------------------------------------------------- #

def test_the_milestone_preset_delegates_one_verifier():
    doc = fleet.load(fleet.BUILTIN[fleet.MILESTONE_NAME])
    groups = {d["group"]: d for d in fleet.delegations(doc)}
    assert groups["v"]["workflow"] == "milestone-verify-v2" and groups["v"]["max"] == 1
    assert groups["w"]["workflow"] == "milestone-worker-v2"
