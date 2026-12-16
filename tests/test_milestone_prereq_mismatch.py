"""The board's prerequisites against gds6's before a design (claunch-1spa0).

gds6 builds a design's ``planned_scope`` from its own prerequisites (manual
``after`` and the ledger's computed ones), never from the board. sz-m1 ww7
waited on 6x8, 8ne, v610 and z83c on the board -- added by hand -- while
gds6 had none for it, so its design gave up "no prerequisite" against code
the milestone already had. ``claunch milestone gds6 design`` now compares the
two first and holds the design while they differ; a gds6 that cannot answer
is a warning and the design goes on.

Nothing here reaches a real gds6: ``_read_preds`` is replaced per test.
"""
from __future__ import annotations

import argparse

import pytest

from claude_launcher import cli_milestone, milestone, milestone_gds6
from test_milestone import NAME, milestone_board


def _answer(preds, *, frame="s1", ledger_error=None, broken=False):
    row = {"frame_id": frame, "milestone": "M1", "position": 0, "after": [],
           "preds": list(preds), "order_broken": broken}
    body = {"ok": True, "milestones": [{"milestone": "M1", "spec_name": NAME,
                                        "scopes": [row]}]}
    if ledger_error is not None:
        body["ledger_error"] = ledger_error
    return {"state": "ok", "error": "", "body": body}


def _serve(monkeypatch, answer):
    calls = []

    def read(planner):
        calls.append(planner)
        return answer
    monkeypatch.setattr(milestone, "_read_preds", read)
    return calls


def _pred(frame, kind="manual"):
    return {"frame": frame, "milestone": "M1", "kind": kind}


def _board(**blocked):
    b = milestone_board(("s1", "s2", "s3"))
    for sid, on in blocked.items():
        b.rows[sid]["blocked_by"] = list(on)
    return b


def test_a_board_only_prerequisite_is_a_mismatch(monkeypatch):
    # ww7: the board waits on s2, gds6 has no prerequisite at all.
    b = _board(s1=["s2"])
    _serve(monkeypatch, _answer([]))
    got = milestone.prereq_mismatch(b, NAME, "s1")
    assert got["state"] == "mismatch" and got["scope"] == "s1"
    assert got["board_only"] == [{"frame": "s2", "issue": "s2"}]
    assert got["gds6_only"] == []
    assert b.writes() == []


def test_agreeing_prerequisites_are_ok(monkeypatch):
    b = _board(s1=["s2"])
    _serve(monkeypatch, _answer([_pred("s2", "computed")]))
    assert milestone.prereq_mismatch(b, NAME, "s1")["state"] == "ok"


def test_a_closed_board_prerequisite_gds6_lacks_is_still_a_mismatch(monkeypatch):
    # 6x8 was merged when ww7 was retried: gds6 still left it out of the
    # planned scope, and the design did not know its code.
    b = _board(s1=["s2"])
    b.rows["s2"]["status"] = "closed"
    _serve(monkeypatch, _answer([]))
    assert milestone.prereq_mismatch(b, NAME, "s1")["board_only"] == [
        {"frame": "s2", "issue": "s2"}]


def test_a_gds6_only_prerequisite_on_an_open_scope_is_a_mismatch(monkeypatch):
    b = _board()
    _serve(monkeypatch, _answer([_pred("s2", "computed")]))
    got = milestone.prereq_mismatch(b, NAME, "s1")
    assert got["state"] == "mismatch"
    assert got["gds6_only"] == [{"frame": "s2", "issue": "s2"}]


def test_a_gds6_only_prerequisite_already_closed_holds_nothing(monkeypatch):
    b = _board()
    b.rows["s2"]["status"] = "closed"
    _serve(monkeypatch, _answer([_pred("s2", "manual")]))
    assert milestone.prereq_mismatch(b, NAME, "s1")["state"] == "ok"


def test_a_stands_on_prerequisite_the_board_lacks_is_a_note_only(monkeypatch):
    # gds6's export writes manual and computed prerequisites as blocked_by,
    # never stands_on: a board without it is what the import made.
    b = _board()
    _serve(monkeypatch, _answer([_pred("s2", "stands_on")]))
    got = milestone.prereq_mismatch(b, NAME, "s1")
    assert got["state"] == "ok"
    assert any("s2(stands_on)" in n for n in got["notes"])


def test_a_board_prerequisite_gds6_has_as_stands_on_agrees(monkeypatch):
    b = _board(s1=["s2"])
    _serve(monkeypatch, _answer([_pred("s2", "stands_on")]))
    assert milestone.prereq_mismatch(b, NAME, "s1")["state"] == "ok"


def test_a_prerequisite_from_another_milestone_spec_is_compared_by_its_frame(monkeypatch):
    b = _board()
    b.add("o1", parent=None, ref="spec:other-m2:fx")
    b.rows["s1"]["blocked_by"] = ["o1"]
    _serve(monkeypatch, _answer([]))
    assert milestone.prereq_mismatch(b, NAME, "s1")["board_only"] == [
        {"frame": "fx", "issue": "o1"}]


def test_an_unframed_board_prerequisite_is_not_compared(monkeypatch):
    # A prerequisite issue a worker made ("범위 밖 전제") has no frame:
    # gds6 cannot hold it, so it is no mismatch.
    b = _board()
    b.add("p1", parent=None, ref=None)
    b.rows["s1"]["blocked_by"] = ["p1"]
    _serve(monkeypatch, _answer([]))
    assert milestone.prereq_mismatch(b, NAME, "s1")["state"] == "ok"


@pytest.mark.parametrize("answer,state", [
    ({"state": "unreachable", "error": "timed out"}, "unreachable"),
    ({"state": "auth", "error": "302"}, "auth"),
    (_answer([], ledger_error="ledger down"), "ledger_error"),
    ({"state": "ok", "error": "", "body": {"milestones": [{"milestone": "M1", "scopes": [
        {"frame_id": "s1", "milestone": "M1"}]}]}}, "unknown"),
    ({"state": "ok", "error": "", "body": {"milestones": []}}, "unknown"),
])
def test_an_answer_that_cannot_be_compared_lets_the_design_go_on(monkeypatch, capsys,
                                                                 answer, state):
    b = _board(s1=["s2"])
    _serve(monkeypatch, answer)
    assert milestone.prereq_mismatch(b, NAME, "s1")["state"] == state
    assert cli_milestone._design_prereq_gate(b, NAME, "s1") is None
    assert f"선행 대조를 하지 못했다({state})" in capsys.readouterr().err
    assert b.writes() == []


def test_a_frame_with_no_board_scope_is_not_compared(monkeypatch):
    b = _board()
    calls = _serve(monkeypatch, _answer([], frame="fz"))
    assert milestone.prereq_mismatch(b, NAME, "fz")["state"] == "no_scope"
    assert calls == []


def test_the_gate_holds_the_design_and_says_what_to_do(monkeypatch, capsys):
    b = _board(s1=["s2"])
    _serve(monkeypatch, _answer([_pred("s3", "computed")]))
    code = cli_milestone._design_prereq_gate(b, NAME, "s1")
    assert code == milestone.EXIT_PREREQ_MISMATCH == 11
    out = capsys.readouterr().out
    assert out.startswith(f"{milestone.PREREQ_MISMATCH}: s1")
    assert "보드에만 있는 선행: s2(s2)" in out
    assert "unlock move-after s1" in out and "--after s2" in out
    assert "gds6 에만 있는 선행: s3(s3)" in out
    assert "claunch beads dep add s1 <선행 이슈> -t blocks" in out
    # recorded on the scope, once per distinct text
    assert [c for c in b.rows["s1"]["comments"]
            if c.startswith(milestone.PREREQ_MISMATCH)] == [out.rstrip("\n")]
    cli_milestone._design_prereq_gate(b, NAME, "s1")
    assert len([c for c in b.rows["s1"]["comments"]
                if c.startswith(milestone.PREREQ_MISMATCH)]) == 1


def test_the_design_verb_sends_nothing_to_gds6_on_a_mismatch(monkeypatch, capsys):
    b = _board(s1=["s2"])
    _serve(monkeypatch, _answer([]))
    monkeypatch.setattr(cli_milestone, "_board", lambda args: b)
    sent = []
    monkeypatch.setattr(milestone_gds6, "run", lambda *a, **k: sent.append(a) or 0)
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers(dest="cmd"))
    args = p.parse_args(["milestone", "gds6", "--spec", NAME, "design", "--frame", "s1",
                         "--branch", "scope/s1"])
    assert args.func(args) == 11 and sent == []
    # agreeing prerequisites: the call goes out as before
    _serve(monkeypatch, _answer([_pred("s2")]))
    assert args.func(args) == 0 and len(sent) == 1
