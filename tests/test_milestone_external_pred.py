"""External prerequisites (claunch-uxf8y, gds6-0qw1.67): a prerequisite with
no gds6 frame -- a ``scope:direct`` scope such as sz-m1 5tq.48, or an issue
outside the milestone -- goes to gds6's external-pred with the state the board
gives it, and its state is brought to the board's before each design.

The shape is sz-m1's q90 -> 5tq.48: 5tq.48 has the labels ``scope:direct`` and
``spec:sz-m1``, the milestone epic for parent and no external_ref. A fake gds6
answers; nothing here reaches a real planner.
"""
from __future__ import annotations

import argparse

import pytest

from claude_launcher import cli_milestone, milestone, milestone_unlock as mu
from test_milestone import NAME
from test_milestone_unlock import fake, posts, scope_answer, setup, writes  # noqa: F401

EXT = "/api/scheduler/scopes/s3/external-pred"
MOVE = "/api/scheduler/scopes/s3/move-after"
REASON = "원거리 무기 내구도 정본"


def _direct(b, iid="t48", status="open"):
    """5tq.48's shape: under the milestone epic, scope:direct, no frame."""
    b.add(iid, parent="E", labels=[milestone.LABEL_DIRECT], ref=None, status=status)
    b.rows[iid]["title"] = "무기별 내구도 값을 gds6 데이터(WeaponData.Durability)와 맞추기"
    return iid


def ext_answer(state="open", *, previous=None, action="act-e"):
    out = {"ok": True, "action_id": action, "kind": "external_pred", "frame_id": "s3",
           "before": None, "after": None, "revertible": True,
           "external_pred": {"frame": "s3", "issue": "t48", "state": state}}
    if previous is not None:
        out["previous"] = previous
    return out


def _refuse(status, code):
    return (status, {"ok": False, "error": f"refused {code}", "code": code})


# --------------------------------------------------------------------------- #
# dep add
# --------------------------------------------------------------------------- #

def test_a_direct_scope_goes_to_gds6_as_an_external_prerequisite(fake, setup):
    b, conn = setup
    _direct(b)
    fake.on("POST", EXT, (201, ext_answer()))
    out = mu.record_prereqs(b, NAME, "s3", ["t48"], reason=REASON, conn=conn,
                            caller="claunch:sched", request_id="rid")
    (p1, dry), (p2, real) = posts(fake)
    assert p1 == p2 == EXT
    assert dry["dry_run"] is True and dry["request_id"] == "rid:ext:t48:dry"
    assert real["request_id"] == "rid:ext:t48" and "dry_run" not in real
    assert real["issue"] == "t48" and real["state"] == "open"
    assert real["title"].startswith("무기별 내구도") and real["provides"] == REASON
    assert real["caller"] == "claunch:sched" and real["reason"] == REASON
    assert out["gds6"] == "recorded" and out["frames"] == [] and out["plain"] == []
    assert out["external"] == [{"issue": "t48", "state": "open", "result": "recorded",
                                "action_id": "act-e"}]
    assert b.rows["s3"]["blocked_by"] == ["t48"]
    audit = next(c for c in b.rows["s3"]["comments"] if c.startswith(mu.ACTION))
    assert "- approved by: dep-record" in audit and "external:t48=open" in audit
    assert "dep+t48" in audit
    assert not any(mu._discretionary(r) for r in mu.records(b.rows["s3"]["comments"]))


def test_a_closed_prerequisite_is_sent_merged(fake, setup):
    b, conn = setup
    _direct(b, status="closed")
    fake.on("POST", EXT, (201, ext_answer("merged")))
    out = mu.record_prereqs(b, NAME, "s3", ["t48"], reason=REASON, conn=conn, caller="c")
    assert [body["state"] for _, body in posts(fake)] == ["merged", "merged"]
    assert out["external"][0]["state"] == "merged"


def test_an_issue_outside_the_milestone_is_an_external_prerequisite_too(fake, setup):
    b, conn = setup
    b.add("p1", parent=None, ref=None)
    fake.on("POST", EXT, (201, ext_answer()))
    out = mu.record_prereqs(b, NAME, "s3", ["p1"], reason=REASON, conn=conn, caller="c")
    assert [body["issue"] for _, body in posts(fake)] == ["p1", "p1"]
    assert out["external"][0]["result"] == "recorded" and out["plain"] == []
    assert b.rows["s3"]["blocked_by"] == ["p1"]


def test_one_gds6_holds_in_the_same_state_is_not_written_again(fake, setup):
    b, conn = setup
    _direct(b)
    b.rows["s3"]["blocked_by"].append("t48")
    fake.on("POST", EXT, (200, ext_answer(previous={"issue": "t48", "state": "open"})))
    out = mu.record_prereqs(b, NAME, "s3", ["t48"], reason=REASON, conn=conn, caller="c")
    assert len(posts(fake)) == 1 and posts(fake)[0][1]["dry_run"] is True
    assert out["gds6"] == "unchanged" and out["added"] == []
    assert out["external"] == [{"issue": "t48", "state": "open", "result": "unchanged"}]
    assert writes(b) == []


def test_one_gds6_holds_in_the_other_state_is_updated_with_issue_and_state_only(fake, setup):
    b, conn = setup
    _direct(b, status="closed")
    fake.on("POST", EXT, (200, ext_answer("merged", previous={"issue": "t48",
                                                              "state": "open"})))
    out = mu.record_prereqs(b, NAME, "s3", ["t48"], reason=REASON, conn=conn, caller="c")
    real = posts(fake)[1][1]
    assert real["state"] == "merged" and "title" not in real and "provides" not in real
    assert out["external"][0]["result"] == "updated"


def test_not_in_milestone_writes_nothing_anywhere(fake, setup):
    b, conn = setup
    _direct(b)
    fake.on("POST", EXT, _refuse(404, "not_in_milestone"))
    with pytest.raises(mu.DepRefused, match="404 not_in_milestone") as e:
        mu.record_prereqs(b, NAME, "s3", ["t48"], reason=REASON, conn=conn, caller="c")
    assert e.value.code == "not_in_milestone"
    assert len(posts(fake)) == 1 and posts(fake)[0][1]["dry_run"] is True
    assert writes(b) == [] and b.rows["s3"]["blocked_by"] == []


def test_a_frameless_scope_of_the_milestone_is_refused_with_what_to_do(fake, setup):
    # A planner scope that lost its frame is no external prerequisite.
    b, conn = setup
    b.add("lost", parent="E", ref=None)
    with pytest.raises(mu.DepRefused) as e:
        mu.record_prereqs(b, NAME, "s3", ["lost"], reason=REASON, conn=conn, caller="c")
    assert e.value.code == "scope_without_frame"
    assert "gds6 frame" in str(e.value) and milestone.LABEL_DIRECT in str(e.value)
    assert posts(fake) == [] and writes(b) == []


def test_mixed_prerequisites_write_nothing_when_one_dry_run_is_refused(fake, setup):
    b, conn = setup
    _direct(b)
    fake.on("POST", EXT, (200, ext_answer()))
    fake.on("POST", MOVE, _refuse(400, "order"))
    with pytest.raises(mu.DepRefused, match="400 order"):
        mu.record_prereqs(b, NAME, "s3", ["s1", "t48"], reason=REASON, conn=conn, caller="c")
    assert all(body.get("dry_run") for _, body in posts(fake))
    assert writes(b) == []


def test_mixed_prerequisites_record_both_after_every_dry_run(fake, setup):
    b, conn = setup
    _direct(b)
    fake.on("POST", EXT, (201, ext_answer()))
    fake.on("POST", MOVE, (200, scope_answer("move_after", "s3", after=["s1"])))
    out = mu.record_prereqs(b, NAME, "s3", ["s1", "t48"], reason=REASON, conn=conn,
                            caller="c")
    seen = [(p, bool(body.get("dry_run"))) for p, body in posts(fake)]
    assert seen == [(EXT, True), (MOVE, True), (MOVE, False), (EXT, False)]
    assert out["gds6"] == "recorded" and out["frames"] == ["s1"]
    assert out["external"][0]["result"] == "recorded"
    assert b.rows["s3"]["blocked_by"] == ["s1", "t48"]


def test_an_open_run_still_records_the_external_prerequisite(fake, setup):
    # gds6 takes an external prerequisite with runs open (no 409 for it).
    b, conn = setup
    _direct(b)
    fake.on("POST", EXT, (201, ext_answer()))
    fake.on("POST", MOVE, (409, {"ok": False, "code": "open_runs", "open_runs": ["run.e"]}))
    out = mu.record_prereqs(b, NAME, "s3", ["s1", "t48"], reason=REASON, conn=conn,
                            caller="c")
    assert out["gds6"] == "pending" and out["external"][0]["result"] == "recorded"
    assert milestone.pending_prereqs(b.rows["s3"]["comments"]) == ["s1"]


def test_the_same_request_id_sends_the_same_ids_again(fake, setup):
    # gds6 answers a repeated request id with its first answer (replay).
    b, conn = setup
    _direct(b)
    fake.on("POST", EXT, (201, ext_answer()))
    mu.record_prereqs(b, NAME, "s3", ["t48"], reason=REASON, conn=conn, caller="c",
                      request_id="rid")
    mu.record_prereqs(b, NAME, "s3", ["t48"], reason=REASON, conn=conn, caller="c",
                      request_id="rid")
    ids = [body["request_id"] for _, body in posts(fake)]
    assert ids == ["rid:ext:t48:dry", "rid:ext:t48"] * 2
    assert b.rows["s3"]["blocked_by"] == ["t48"]


def test_the_verb_prints_the_external_prerequisite(fake, setup, monkeypatch, capsys):
    b, conn = setup
    _direct(b)
    fake.on("POST", EXT, (201, ext_answer()))
    monkeypatch.setattr(cli_milestone, "_board", lambda args: b)
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers(dest="cmd"))
    args = p.parse_args(["milestone", "dep", "--spec", NAME, "add", "s3", "t48",
                         "--reason", REASON])
    assert args.func(args) == 0
    assert "external prerequisite t48: state=open recorded (act-e)" in capsys.readouterr().out


def test_the_verb_refuses_a_frameless_scope_with_exit_1(fake, setup, monkeypatch, capsys):
    b, conn = setup
    b.add("lost", parent="E", ref=None)
    monkeypatch.setattr(cli_milestone, "_board", lambda args: b)
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers(dest="cmd"))
    args = p.parse_args(["milestone", "dep", "--spec", NAME, "add", "s3", "lost",
                         "--reason", REASON])
    assert args.func(args) == mu.DEP_EXIT["refused"]
    assert milestone.LABEL_DIRECT in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# before a design: the state gds6 holds follows the board
# --------------------------------------------------------------------------- #

def test_a_merged_prerequisite_is_updated_before_the_design(fake, setup):
    b, conn = setup
    _direct(b, status="closed")
    b.rows["s3"]["blocked_by"].append("t48")
    fake.on("POST", EXT, (201, ext_answer("merged", previous={"issue": "t48",
                                                              "state": "open"})))
    rows = mu.sync_external_states(b, NAME, "s3", conn=conn, caller="c")
    assert rows == [{"issue": "t48", "state": "merged", "result": "updated",
                     "action_id": "act-e"}]
    # the first call is a dry run: without the flag an unrecorded one is attached
    assert posts(fake)[0][1]["dry_run"] is True
    assert posts(fake)[0][1]["request_id"].endswith(":dry")
    real = posts(fake)[1][1]
    assert real["state"] == "merged" and "title" not in real and "provides" not in real
    assert any("external:t48=merged" in c for c in b.rows["s3"]["comments"])


def test_the_same_state_before_the_design_writes_nothing(fake, setup):
    b, conn = setup
    _direct(b)
    b.rows["s3"]["blocked_by"].append("t48")
    fake.on("POST", EXT, (200, ext_answer(previous={"issue": "t48", "state": "open"})))
    rows = mu.sync_external_states(b, NAME, "s3", conn=conn, caller="c")
    assert rows[0]["result"] == "unchanged" and len(posts(fake)) == 1 and writes(b) == []
    assert posts(fake)[0][1]["dry_run"] is True


def test_one_gds6_does_not_hold_is_reported_and_not_attached(fake, setup):
    b, conn = setup
    _direct(b, status="closed")
    b.rows["s3"]["blocked_by"].append("t48")
    fake.on("POST", EXT, (200, ext_answer("merged")))
    rows = mu.sync_external_states(b, NAME, "s3", conn=conn, caller="c")
    assert rows[0]["result"] == "not_recorded" and len(posts(fake)) == 1
    assert posts(fake)[0][1]["dry_run"] is True


def test_framed_prerequisites_are_left_to_the_gate(fake, setup):
    b, conn = setup
    b.rows["s3"]["blocked_by"].append("s1")
    assert mu.sync_external_states(b, NAME, "s3", conn=conn, caller="c") == []
    assert posts(fake) == []


@pytest.mark.parametrize("answer", [_refuse(404, "not_in_milestone"), _refuse(400, "bad_state")])
def test_a_refusal_before_the_design_is_a_failed_row(fake, setup, answer):
    b, conn = setup
    _direct(b, status="closed")
    b.rows["s3"]["blocked_by"].append("t48")
    fake.on("POST", EXT, answer)
    rows = mu.sync_external_states(b, NAME, "s3", conn=conn, caller="c")
    assert rows[0]["result"] == "failed" and rows[0]["code"] == answer[1]["code"]
    assert writes(b) == []


def test_the_design_goes_on_with_a_warning_when_the_sync_fails(setup, monkeypatch, capsys):
    b, conn = setup
    _direct(b, status="closed")
    b.rows["s3"]["blocked_by"].append("t48")
    planner = {**milestone.planner_of(b, "E"), "server": "http://127.0.0.1:9"}
    cli_milestone._design_external_sync(b, NAME, "s3", planner)   # gds6 does not answer
    err = capsys.readouterr().err
    assert "외부 선행 t48 상태를 맞추지 못했다 — 설계는 진행한다" in err

    def boom(*a, **k):
        raise milestone.MilestoneError("board locked")
    monkeypatch.setattr(mu, "sync_external_states", boom)
    cli_milestone._design_external_sync(b, NAME, "s3", planner)
    assert "외부 선행 상태를 맞추지 못했다 — 설계는 진행한다: board locked" in \
        capsys.readouterr().err


def test_the_design_verb_syncs_after_the_gate_and_then_designs(setup, monkeypatch):
    b, conn = setup
    seen = []
    monkeypatch.setattr(cli_milestone, "_board", lambda args: b)
    monkeypatch.setattr(cli_milestone, "_design_prereq_gate", lambda *a: seen.append("gate"))
    monkeypatch.setattr(cli_milestone, "_design_external_sync",
                        lambda *a: seen.append("sync"))
    from claude_launcher import milestone_gds6
    monkeypatch.setattr(milestone_gds6, "run", lambda op, *a, **k: seen.append(op) or 0)
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers(dest="cmd"))
    args = p.parse_args(["milestone", "gds6", "--spec", NAME, "design", "--frame", "s3"])
    assert args.func(args) == 0
    assert seen == ["gate", "sync", "design"]


def test_the_design_sync_carries_the_callers_session(setup, monkeypatch):
    # claunch-px83d: the session header and the caller name one session, or
    # _write refuses before sending.
    from claude_launcher import planner_scheduler as ps
    b, conn = setup
    seen = {}
    monkeypatch.setattr(cli_milestone, "_caller_session", lambda: "s9")
    monkeypatch.setattr(mu, "sync_external_states",
                        lambda *a, **k: seen.update(k) or [])
    cli_milestone._design_external_sync(b, NAME, "s3", milestone.planner_of(b, "E"))
    assert seen["conn"]["session"] == "s9" and seen["caller"] == ps.caller_name("s9")


# --------------------------------------------------------------------------- #
# revert of an external prerequisite (review A)
# --------------------------------------------------------------------------- #

def _revert_answer(action="act-r", target="act-e"):
    return {"ok": True, "action_id": action, "kind": "defer", "frame_id": "s3",
            "revertible": False, "reverted_at": "2026-12-16T00:00:00Z",
            "target_action_id": target}


def test_an_external_prerequisite_reverts_in_gds6_first_and_takes_the_board_dep_off(fake, setup):
    b, conn = setup
    _direct(b)
    fake.on("POST", EXT, (201, ext_answer()))
    mu.record_prereqs(b, NAME, "s3", ["t48"], reason=REASON, conn=conn, caller="c")
    assert b.rows["s3"]["blocked_by"] == ["t48"]
    fake.on("POST", "/api/scheduler/actions/act-e/revert", (200, _revert_answer()))
    out = mu.revert(b, NAME, "act-e", reason="더는 기다리지 않는다", conn=conn,
                    approved_by="user", caller="c")
    assert [p for p, _ in posts(fake)][-1] == "/api/scheduler/actions/act-e/revert"
    assert out["scope"] == "s3" and out["answer"]["action_id"] == "act-r"
    assert "t48" not in b.rows["s3"]["blocked_by"]
    assert any(c.startswith(mu.REVERTED) for c in b.rows["s3"]["comments"])


def test_a_refused_gds6_revert_leaves_the_board_dep_in_place(fake, setup):
    from claude_launcher.planner_http import Refused

    b, conn = setup
    _direct(b)
    fake.on("POST", EXT, (201, ext_answer()))
    mu.record_prereqs(b, NAME, "s3", ["t48"], reason=REASON, conn=conn, caller="c")
    fake.on("POST", "/api/scheduler/actions/act-e/revert", _refuse(409, "stale"))
    before = list(writes(b))
    with pytest.raises(Refused):
        mu.revert(b, NAME, "act-e", reason="되돌린다", conn=conn, approved_by="user",
                  caller="c")
    assert b.rows["s3"]["blocked_by"] == ["t48"]
    assert writes(b) == before
    assert not any(c.startswith(mu.REVERTED) for c in b.rows["s3"]["comments"])


def test_reverting_an_update_leaves_a_board_dep_the_call_did_not_add(fake, setup):
    # The board already had the dependency (added is empty) and the call only
    # moved the external prerequisite's state: the audit must not say dep+.
    b, conn = setup
    _direct(b, status="closed")
    b.rows["s3"]["blocked_by"].append("t48")
    fake.on("POST", EXT, (200, ext_answer("merged", previous={"issue": "t48",
                                                              "state": "open"})))
    out = mu.record_prereqs(b, NAME, "s3", ["t48"], reason=REASON, conn=conn, caller="c")
    assert out["added"] == [] and out["external"][0]["result"] == "updated"
    audit = next(c for c in b.rows["s3"]["comments"] if c.startswith(mu.ACTION))
    assert "dep+t48" not in audit and "external:t48=merged" in audit
    fake.on("POST", "/api/scheduler/actions/act-e/revert", (200, _revert_answer()))
    mu.revert(b, NAME, "act-e", reason="되돌린다", conn=conn, approved_by="user", caller="c")
    assert any(p == "/api/scheduler/actions/act-e/revert" for p, _ in posts(fake))
    assert b.rows["s3"]["blocked_by"] == ["t48"]
