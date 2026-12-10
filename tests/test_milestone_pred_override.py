"""``claunch milestone gds6 pred-override`` -- flip or remove a gds6 frame's
predecessor, and revert such a write (claunch-smu29).

A fake gds6 server answers the scheduler's pred-override shape; the fake
board from the unlock tests records board writes. Nothing reaches a real
planner, and no test writes to real data.
"""
from __future__ import annotations

import argparse
import json

import pytest

from claude_launcher import cli_milestone, milestone, milestone_unlock as mu, planner_scheduler as ps
from test_milestone import NAME, PLANNER, milestone_board
from test_milestone_gds6 import Fake
from test_milestone_unlock import Board, WS, posts, writes

OK_ANSWER = {"ok": True, "action_id": "act-p1", "kind": "pred_override",
             "frame_id": "f-s3", "before": {"after": []}, "after": {"after": ["f-s1"]},
             "revertible": True, "revert": "/api/scheduler/actions/act-p1/revert"}


@pytest.fixture
def fake():
    f = Fake()
    yield f
    f.httpd.shutdown()


@pytest.fixture
def board(fake):
    planner = {**PLANNER, "server": fake.url, "workspace": "ws one"}
    return milestone_board(planner=planner, board=Board())


def frame_of(b, scope):
    return mu.target(b, NAME, scope)["frame"]


def run_cli(b, monkeypatch, capsys, *argv):
    monkeypatch.setattr(cli_milestone, "_board", lambda args: b)
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers())
    args = p.parse_args(["milestone", "gds6", "--spec", NAME, *argv])
    code = args.func(args)
    out, err = capsys.readouterr()
    return code, out, err


# --------------------------------------------------------------------------- #
# the client
# --------------------------------------------------------------------------- #

def test_a_flip_carries_pred_mode_caller_reason_and_request_id(fake):
    fake.on("POST", "/api/scheduler/scopes/f-s3/pred-override", (200, OK_ANSWER))
    conn = {"server": fake.url, "workspace": "ws one"}
    out = ps.pred_override(conn, "f-s3", "f-s1", "flip", caller="claunch:t",
                           reason="순서 결정", request_id="rid-1", dry_run=False)
    (method, path, body), = fake.seen
    assert (method, path) == ("POST", WS + "/api/scheduler/scopes/f-s3/pred-override")
    assert body == {"pred": "f-s1", "mode": "flip", "caller": "claunch:t",
                    "reason": "순서 결정", "request_id": "rid-1"}
    assert out["action_id"] == "act-p1" and out["request_id"] == "rid-1"


def test_a_dry_run_says_so_in_the_body_and_only_then(fake):
    fake.on("POST", "/api/scheduler/scopes/f-s3/pred-override", (200, OK_ANSWER))
    conn = {"server": fake.url, "workspace": "ws one"}
    ps.pred_override(conn, "f-s3", "f-s1", "remove", caller="c", reason="r", dry_run=True)
    assert fake.seen[0][2]["dry_run"] is True and fake.seen[0][2]["mode"] == "remove"


def test_a_mode_other_than_flip_or_remove_is_refused_before_anything_is_sent(fake):
    conn = {"server": fake.url, "workspace": "ws one"}
    with pytest.raises(ValueError, match="flip, remove"):
        ps.pred_override(conn, "f-s3", "f-s1", "swap", caller="c", reason="r")
    assert fake.seen == []


# --------------------------------------------------------------------------- #
# the command
# --------------------------------------------------------------------------- #

def test_the_default_is_a_dry_run_that_writes_nothing_on_gds6_or_the_board(
        fake, board, monkeypatch, capsys):
    fake.on("POST", f"/api/scheduler/scopes/{ps._q(frame_of(board, 's3'))}/pred-override",
            (200, {**OK_ANSWER, "dry_run": True, "cycles": []}))
    code, out, _ = run_cli(board, monkeypatch, capsys, "pred-override", "--frame", "s3",
                           "--pred", "s1", "--mode", "flip", "--reason", "순서 결정")
    assert code == 0
    (path, body), = posts(fake)
    assert body["dry_run"] is True and path.endswith("/pred-override")
    assert "dry run (nothing written)" in out
    assert writes(board) == []


def test_apply_writes_without_the_dry_run_flag_and_names_the_action(
        fake, board, monkeypatch, capsys):
    fake.on("POST", f"/api/scheduler/scopes/{ps._q(frame_of(board, 's3'))}/pred-override",
            (200, OK_ANSWER))
    code, out, _ = run_cli(board, monkeypatch, capsys, "pred-override", "--frame", "s3",
                           "--pred", "s1", "--mode", "flip", "--reason", "순서 결정",
                           "--apply")
    assert code == 0
    (_, body), = posts(fake)
    assert "dry_run" not in body
    assert out.startswith("flip written act-p1")


def test_remove_mode_is_sent_as_remove(fake, board, monkeypatch, capsys):
    fake.on("POST", f"/api/scheduler/scopes/{ps._q(frame_of(board, 's3'))}/pred-override",
            (200, OK_ANSWER))
    code, _, _ = run_cli(board, monkeypatch, capsys, "pred-override", "--frame", "s3",
                         "--pred", "s1", "--mode", "remove", "--reason", "정리", "--apply")
    assert code == 0 and posts(fake)[0][1]["mode"] == "remove"


def test_the_same_request_id_is_sent_again_and_answered_the_same(
        fake, board, monkeypatch, capsys):
    fake.on("POST", f"/api/scheduler/scopes/{ps._q(frame_of(board, 's3'))}/pred-override",
            (200, OK_ANSWER), (200, OK_ANSWER))
    argv = ["pred-override", "--frame", "s3", "--pred", "s1", "--mode", "flip",
            "--reason", "순서 결정", "--apply", "--request-id", "rid-same"]
    for _ in range(2):
        code, _, _ = run_cli(board, monkeypatch, capsys, *argv)
        assert code == 0
    ids = [body["request_id"] for _, body in posts(fake)]
    assert ids == ["rid-same", "rid-same"]


def test_a_predecessor_cycle_is_exit_4_and_prints_the_path(fake, board, monkeypatch, capsys):
    fake.on("POST", f"/api/scheduler/scopes/{ps._q(frame_of(board, 's3'))}/pred-override",
            (400, {"ok": False, "error": "cycle", "code": "cycle",
                   "cycle_path": ["f-s3", "f-s1", "f-s3"]}))
    code, _, err = run_cli(board, monkeypatch, capsys, "pred-override", "--frame", "s3",
                           "--pred", "s1", "--mode", "flip", "--reason", "순서 결정",
                           "--apply")
    assert code == 4
    assert "f-s3 -> f-s1 -> f-s3" in err
    assert writes(board) == []


def test_a_refusal_other_than_a_cycle_is_exit_1(fake, board, monkeypatch, capsys):
    fake.on("POST", f"/api/scheduler/scopes/{ps._q(frame_of(board, 's3'))}/pred-override",
            (409, {"ok": False, "error": "a design run is open", "code": "open_runs"}))
    code, _, err = run_cli(board, monkeypatch, capsys, "pred-override", "--frame", "s3",
                           "--pred", "s1", "--mode", "flip", "--reason", "r", "--apply")
    assert code == 1 and "open_runs" in err


def test_a_reason_is_required_and_nothing_is_sent_without_one(fake, board, monkeypatch, capsys):
    code, _, err = run_cli(board, monkeypatch, capsys, "pred-override", "--frame", "s3",
                           "--pred", "s1", "--mode", "flip", "--apply")
    assert code == 64 and "--reason is required" in err
    assert fake.seen == []


def test_a_missing_mode_is_a_usage_error(fake, board, monkeypatch, capsys):
    code, _, err = run_cli(board, monkeypatch, capsys, "pred-override", "--frame", "s3",
                           "--pred", "s1", "--reason", "r")
    assert code == 64 and "--mode" in err
    assert fake.seen == []


def test_an_unreachable_gds6_is_exit_2(monkeypatch, capsys):
    planner = {**PLANNER, "server": "http://127.0.0.1:9", "workspace": "ws one"}
    b = milestone_board(planner=planner, board=Board())
    code, _, _ = run_cli(b, monkeypatch, capsys, "pred-override", "--frame", "s3",
                         "--pred", "s1", "--mode", "flip", "--reason", "r", "--apply")
    assert code == 2


# --------------------------------------------------------------------------- #
# revert
# --------------------------------------------------------------------------- #

def test_revert_undoes_an_action_by_its_id(fake, board, monkeypatch, capsys):
    fake.on("POST", "/api/scheduler/actions/act-p1/revert",
            (200, {"ok": True, "action_id": "act-p1", "reverted": True}))
    code, out, _ = run_cli(board, monkeypatch, capsys, "pred-override", "revert",
                           "--action", "act-p1", "--reason", "잘못 썼다")
    assert code == 0 and out.startswith("reverted act-p1")
    (method, path, body), = fake.seen
    assert path == WS + "/api/scheduler/actions/act-p1/revert"
    assert body["reason"] == "잘못 썼다" and "dry_run" not in body


def test_revert_without_an_action_id_is_a_usage_error(fake, board, monkeypatch, capsys):
    code, _, err = run_cli(board, monkeypatch, capsys, "pred-override", "revert",
                           "--reason", "r")
    assert code == 64 and "--action" in err
    assert fake.seen == []


def test_revert_refuses_a_flip_or_remove_flag_with_it(fake, board, monkeypatch, capsys):
    code, _, err = run_cli(board, monkeypatch, capsys, "pred-override", "revert",
                           "--action", "act-p1", "--mode", "flip", "--reason", "r")
    assert code == 64 and "takes only" in err
    assert fake.seen == []


def test_json_output_carries_the_result_word(fake, board, monkeypatch, capsys):
    fake.on("POST", f"/api/scheduler/scopes/{ps._q(frame_of(board, 's3'))}/pred-override",
            (200, {**OK_ANSWER, "dry_run": True}))
    code, out, _ = run_cli(board, monkeypatch, capsys, "pred-override", "--frame", "s3",
                           "--pred", "s1", "--mode", "flip", "--reason", "r", "--json")
    assert code == 0
    assert json.loads(out)["result"] == "dry_run"
