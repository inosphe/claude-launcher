"""``claunch milestone dep add`` -- a scope's prerequisites on the board and
in gds6 together (claunch-1spa0 C2).

gds6 builds a design's ``planned_scope`` from its own prerequisites, never
from the board; sz-m1 ww7's prerequisites were added on the board alone and
its design gave up "no prerequisite". ``dep add`` sends the framed blockers to
gds6's move-after (dry run first) and writes the board's dependencies with
them. A fake gds6 answers; nothing here reaches a real planner.
"""
from __future__ import annotations

import argparse
import json

import pytest

from claude_launcher import cli_milestone, milestone, milestone_unlock as mu
from test_milestone import NAME
from test_milestone_unlock import fake, posts, scope_answer, setup, writes  # noqa: F401

PATH = "/api/scheduler/scopes/s3/move-after"


def _refuse(status, code, **extra):
    return (status, {"ok": False, "error": f"refused {code}", "code": code, **extra})


def test_framed_blockers_go_to_gds6_first_then_the_board(fake, setup):
    b, conn = setup
    fake.on("POST", PATH, (200, scope_answer("move_after", "s3", after=["s1", "s2"])))
    out = mu.record_prereqs(b, NAME, "s3", ["s1", "s2"], reason="ww7 은 시작 지급 코드를 쓴다",
                            conn=conn, caller="claunch:sched", request_id="rid")
    (p1, dry), (p2, real) = posts(fake)
    assert p1 == p2 == PATH
    assert dry["dry_run"] is True and dry["request_id"] == "rid:dry"
    assert real["after"] == ["s1", "s2"] and "milestone" not in real
    assert real["caller"] == "claunch:sched" and real["reason"] == "ww7 은 시작 지급 코드를 쓴다"
    assert out["gds6"] == "recorded" and out["added"] == ["s1", "s2"]
    assert b.rows["s3"]["blocked_by"] == ["s1", "s2"]
    audit = next(c for c in b.rows["s3"]["comments"] if c.startswith(mu.ACTION))
    # who and why are on the record, and no discretion limit counts it
    assert "- caller: claunch:sched" in audit and "ww7 은 시작 지급 코드를 쓴다" in audit
    assert "- approved by: dep-record" in audit and "- board: dep+s1; dep+s2" in audit
    assert not any(mu._discretionary(r) for r in mu.records(b.rows["s3"]["comments"]))


@pytest.mark.parametrize("code", ["unknown_prereq", "order", "cycle"])
def test_a_gds6_refusal_writes_nothing_anywhere(fake, setup, code):
    b, conn = setup
    fake.on("POST", PATH, _refuse(400, code))
    with pytest.raises(mu.DepRefused, match=f"400 {code}") as e:
        mu.record_prereqs(b, NAME, "s3", ["s1"], reason="r", conn=conn, caller="c")
    assert e.value.code == code
    assert len(posts(fake)) == 1 and posts(fake)[0][1]["dry_run"] is True
    assert writes(b) == [] and b.rows["s3"]["blocked_by"] == []


def test_a_dry_run_that_moves_the_scope_out_writes_nothing(fake, setup):
    b, conn = setup
    fake.on("POST", PATH, (200, scope_answer("move_after", "s3", after_ms="M2", changed=True)))
    with pytest.raises(mu.DepRefused, match="another milestone"):
        mu.record_prereqs(b, NAME, "s3", ["s1"], reason="r", conn=conn, caller="c")
    assert len(posts(fake)) == 1 and writes(b) == []


def test_an_ended_bundle_writes_nothing(fake, setup):
    b, conn = setup
    fake.on("POST", PATH, (200, {**scope_answer("move_after", "s3"),
                                 "source_ended": {"milestone": "M1", "kind": "landed"}}))
    with pytest.raises(mu.DepRefused, match="ended"):
        mu.record_prereqs(b, NAME, "s3", ["s1"], reason="r", conn=conn, caller="c")
    assert writes(b) == []


def test_an_open_run_writes_the_board_and_leaves_gds6_pending(fake, setup):
    b, conn = setup
    fake.on("POST", PATH, _refuse(409, "open_runs", open_runs=[{"run_id": "run.edc0"}]))
    out = mu.record_prereqs(b, NAME, "s3", ["s1", "s2"], reason="r", conn=conn, caller="c")
    assert out["gds6"] == "pending" and out["open_runs"] == ["run.edc0"]
    assert len(posts(fake)) == 1                      # the dry run only
    assert b.rows["s3"]["blocked_by"] == ["s1", "s2"]
    note = b.rows["s3"]["comments"][-1]
    assert note.startswith(milestone.PREREQ_GDS6_PENDING) and "run.edc0" in note
    assert milestone.pending_prereqs(b.rows["s3"]["comments"]) == ["s1", "s2"]


def test_running_it_again_after_the_run_closed_records_and_clears_the_wait(fake, setup):
    b, conn = setup
    fake.on("POST", PATH, _refuse(409, "open_runs", open_runs=["run.edc0"]))
    mu.record_prereqs(b, NAME, "s3", ["s1"], reason="r", conn=conn, caller="c")
    fake.on("POST", PATH, (200, scope_answer("move_after", "s3", after=["s1"])))
    out = mu.record_prereqs(b, NAME, "s3", ["s1"], reason="r", conn=conn, caller="c")
    assert out["gds6"] == "recorded" and out["added"] == []   # the board had it already
    assert b.rows["s3"]["blocked_by"] == ["s1"]
    assert b.rows["s3"]["comments"][-1].startswith(milestone.PREREQ_GDS6_RECORDED)
    assert milestone.pending_prereqs(b.rows["s3"]["comments"]) == []


def test_a_scope_without_a_frame_records_its_prerequisites_on_the_board_only(fake, setup):
    # No gds6 frame to record against. A frameless blocker of a framed scope
    # is an external prerequisite (test_milestone_external_pred.py).
    b, conn = setup
    b.rows["s3"]["labels"].append(milestone.LABEL_DIRECT)
    b.rows["s3"]["external_ref"] = None
    b.add("p1", parent=None, ref=None)
    out = mu.record_prereqs(b, NAME, "s3", ["p1"], reason="r", conn=conn, caller="c")
    assert posts(fake) == [] and out["gds6"] == "none" and out["plain"] == ["p1"]
    assert b.rows["s3"]["blocked_by"] == ["p1"]


def test_an_unreachable_gds6_writes_nothing(setup):
    b, conn = setup
    conn = {**conn, "server": "http://127.0.0.1:9"}
    from claude_launcher.planner_http import Unreachable
    with pytest.raises(Unreachable):
        mu.record_prereqs(b, NAME, "s3", ["s1"], reason="r", conn=conn, caller="c")
    assert writes(b) == []


def test_a_reason_is_required(setup):
    b, conn = setup
    with pytest.raises(ValueError, match="reason is required"):
        mu.record_prereqs(b, NAME, "s3", ["s1"], reason=" ", conn=conn, caller="c")


# --------------------------------------------------------------------------- #
# unlock abandon closes the run: the waiting prerequisites go in after it
# --------------------------------------------------------------------------- #

def _abandon_answer():
    from test_milestone_unlock import run_answer
    return run_answer()


def test_abandon_records_the_prerequisites_a_run_held_back(fake, setup):
    b, conn = setup
    fake.on("POST", PATH, _refuse(409, "open_runs", open_runs=["run-9"]))
    mu.record_prereqs(b, NAME, "s3", ["s1"], reason="r", conn=conn, caller="c")
    fake.on("POST", "/api/scheduler/runs/run-9/close-abandoned", (200, _abandon_answer()))
    fake.on("POST", PATH, (200, scope_answer("move_after", "s3", after=["s1"])))
    out = mu.act(b, NAME, "abandon", "s3", reason="선행 없음", conn=conn, caller="c")
    assert out["written"] and out["prereqs"]["gds6"] == "recorded"
    assert milestone.pending_prereqs(b.rows["s3"]["comments"]) == []


def test_a_failed_record_after_abandon_leaves_the_abandon_done_and_reports(fake, setup,
                                                                          capsys, monkeypatch):
    b, conn = setup
    fake.on("POST", PATH, _refuse(409, "open_runs", open_runs=["run-9"]))
    mu.record_prereqs(b, NAME, "s3", ["s1"], reason="r", conn=conn, caller="c")
    fake.on("POST", "/api/scheduler/runs/run-9/close-abandoned", (200, _abandon_answer()))
    fake.on("POST", PATH, _refuse(400, "order"))
    out = mu.act(b, NAME, "abandon", "s3", reason="선행 없음", conn=conn, caller="c")
    assert out["written"] is True
    assert out["prereqs"]["gds6"] == "failed" and out["prereqs"]["code"] == "order"
    assert milestone.pending_prereqs(b.rows["s3"]["comments"]) == ["s1"]
    # the CLI: exit 0 for the abandon, the failure on stderr
    monkeypatch.setattr(cli_milestone, "_board", lambda args: b)
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers(dest="cmd"))
    args = p.parse_args(["milestone", "unlock", "--spec", NAME, "abandon", "s3",
                         "--reason", "again", "--run", "run-9", "--approved-by", "user"])
    assert args.func(args) == 0
    assert "대기 중이던 gds6 선행 기록 실패" in capsys.readouterr().err


def test_abandon_with_nothing_waiting_says_nothing_about_prerequisites(fake, setup):
    b, conn = setup
    fake.on("POST", "/api/scheduler/runs/run-9/close-abandoned", (200, _abandon_answer()))
    out = mu.act(b, NAME, "abandon", "s3", reason="선행 없음", conn=conn, caller="c")
    assert "prereqs" not in out


# --------------------------------------------------------------------------- #
# the verb, and the design hold that names the wait
# --------------------------------------------------------------------------- #

def _cli(b, monkeypatch, *argv):
    monkeypatch.setattr(cli_milestone, "_board", lambda args: b)
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers(dest="cmd"))
    args = p.parse_args(["milestone", "dep", "--spec", NAME, *argv])
    return args.func(args)


def test_the_verb_exits_by_outcome(fake, setup, monkeypatch, capsys):
    b, conn = setup
    assert _cli(b, monkeypatch, "add", "s3", "s1") == 64          # --reason missing
    fake.on("POST", PATH, _refuse(400, "order"))
    assert _cli(b, monkeypatch, "add", "s3", "s1", "--reason", "r") == 1
    fake.on("POST", PATH, _refuse(409, "open_runs", open_runs=["run-9"]))
    assert _cli(b, monkeypatch, "add", "s3", "s1", "--reason", "r") == 3
    fake.on("POST", PATH, (200, scope_answer("move_after", "s3", after=["s1"])))
    capsys.readouterr()
    assert _cli(b, monkeypatch, "add", "s3", "s1", "--reason", "r", "--json") == 0
    assert json.loads(capsys.readouterr().out)["gds6"] == "recorded"


def test_the_design_hold_names_the_gds6_wait(fake, setup, monkeypatch, capsys):
    b, conn = setup
    fake.on("POST", PATH, _refuse(409, "open_runs", open_runs=["run-9"]))
    mu.record_prereqs(b, NAME, "s3", ["s1"], reason="r", conn=conn, caller="c")
    monkeypatch.setattr(milestone, "_read_preds", lambda planner: {
        "state": "ok", "error": "", "body": {"milestones": [{"milestone": "M1", "scopes": [
            {"frame_id": "s3", "milestone": "M1", "preds": [], "order_broken": False}]}]}})
    assert cli_milestone._design_prereq_gate(b, NAME, "s3") == 11
    out = capsys.readouterr().out
    assert f"gds6 기록 대기({milestone.PREREQ_GDS6_PENDING}): s1" in out
    assert "실행이 닫히면 `claunch milestone dep add s3 s1" in out
