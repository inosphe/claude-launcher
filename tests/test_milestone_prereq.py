"""A scope whose prerequisite gds6 placed in a later milestone (claunch-5lcol).

gds6's automatic placement did not look at prerequisites, so a scope could sit
in a milestone before the one its prerequisite is in (sz-m1 2ne, hry). The
scheduler only learned at design time (``missing_prerequisite``, about an hour
spent on 2ne). gds6-0qw1.26 adds ``GET /api/milestones?preds=1``: per scope
``preds: [{frame, milestone, kind}]`` and ``order_broken``, plus
``ledger_error`` when its ledger could not be read. The order of milestones is
the server's (its ranking and aliases): claunch reads ``order_broken`` and
keeps no milestone order of its own.

Nothing here reaches a real gds6: ``_read_preds`` is replaced per test.
"""
from __future__ import annotations

import io
import json

import pytest

from claude_launcher import milestone, planner_http
from test_milestone import NAME, PLANNER as BOARD_PLANNER, milestone_board


def _scope(frame, *, broken=None, preds=()):
    row = {"frame_id": frame, "milestone": "M1", "position": 0, "after": []}
    if broken is not None:
        row["order_broken"] = broken
        row["preds"] = list(preds)
    return row


def _answer(m1_rows, *, ledger_error=None, others=()):
    body = {"ok": True, "milestones": [
        {"milestone": "M2", "spec_name": "sz-m2", "scopes": list(others)},
        {"milestone": "M1", "spec_name": NAME, "scopes": list(m1_rows)}]}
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


def test_a_scope_gds6_marks_order_broken_leaves_ready_for_blocked(monkeypatch):
    b = milestone_board()
    calls = _serve(monkeypatch, _answer([
        _scope("s1", broken=False, preds=[]),
        _scope("s2", broken=True, preds=[
            {"frame": "fx", "milestone": "M2", "kind": "computed"},
            {"frame": "s1", "milestone": "M1", "kind": "manual"},   # same milestone
            {"frame": "fy", "milestone": None, "kind": "computed"},  # unplaced
            {"frame": "fz", "milestone": "OUT", "kind": "manual"}]),
        _scope("s3", broken=False, preds=[{"frame": "s1", "milestone": "M1",
                                             "kind": "manual"}])]))
    st = milestone.state(b, NAME, concurrency=3)
    assert st["ready"] == ["s1", "s3"]
    assert "s2" in st["blocked"]
    why = st["blocked_kinds"]["s2"]
    assert why["kind"] == milestone.PREREQ_LATER == "prereq_later_milestone"
    # only the prerequisite placed in another milestone is shown
    assert why["prereqs"] == [{"frame": "fx", "milestone": "M2", "kind": "computed"}]
    assert "fx@M2" in why["text"]
    assert st["prereq"]["state"] == "ok"
    assert len(calls) == 1                  # one read for the whole pass
    assert b.writes() == []


def test_the_scope_is_not_assigned_and_the_refusal_names_the_prerequisite(monkeypatch):
    b = milestone_board()
    _serve(monkeypatch, _answer([_scope("s1", broken=True, preds=[
        {"frame": "fx", "milestone": "M2", "kind": "computed"}])]))
    with pytest.raises(milestone.MilestoneError, match=r"s1: 선행이 뒤 마일스톤에 있다: fx@M2"):
        milestone.assign(b, NAME, "s1", "w1", concurrency=3)
    assert b.writes() == []
    # the other scopes are still handed out
    assert milestone.assign(b, NAME, "s2", "w1", concurrency=3)["worker"] == "w1"


def test_no_order_broken_in_the_answer_is_unknown_and_moves_nothing(monkeypatch):
    # gds6-0qw1.26 not landed: GET /api/milestones answers without preds.
    b = milestone_board()
    _serve(monkeypatch, _answer([_scope("s1"), _scope("s2"), _scope("s3")]))
    st = milestone.state(b, NAME, concurrency=3)
    assert st["ready"] == ["s1", "s2", "s3"]
    assert st["blocked_kinds"] == {}
    assert st["prereq"]["state"] == "unknown"
    assert "계산 선행 모름" in st["prereq"]["error"]


def test_a_ledger_error_is_a_partial_verdict_and_holds_nothing(monkeypatch):
    b = milestone_board()
    _serve(monkeypatch, _answer([_scope("s1", broken=True, preds=[
        {"frame": "fx", "milestone": "M2", "kind": "manual"}])],
        ledger_error="ledger unreadable"))
    st = milestone.state(b, NAME, concurrency=3)
    assert "s1" in st["ready"]
    assert st["blocked_kinds"] == {}
    assert st["prereq"]["state"] == "ledger_error"
    assert st["prereq"]["ledger_error"] == "ledger unreadable"
    assert milestone.assign(b, NAME, "s1", "w1", concurrency=3)["worker"] == "w1"


@pytest.mark.parametrize("failure", ["unreachable", "auth", "refused"])
def test_a_failed_read_keeps_the_old_behaviour_and_says_why(monkeypatch, failure):
    b = milestone_board()
    _serve(monkeypatch, {"state": failure, "error": "boom", "body": None})
    st = milestone.state(b, NAME, concurrency=3)
    assert st["ready"] == ["s1", "s2", "s3"]
    assert st["prereq"] == {"state": failure, "error": "boom", "ledger_error": ""}


def test_no_gds6_planner_is_unset_and_reads_nothing(monkeypatch):
    b = milestone_board(planner={**BOARD_PLANNER, "kind": "local"})
    calls = _serve(monkeypatch, _answer([_scope("s1", broken=True, preds=[])]))
    st = milestone.state(b, NAME, concurrency=3)
    assert calls == []
    assert st["prereq"]["state"] == "unset"
    assert "s1" in st["ready"]


def test_an_assigned_or_already_blocked_scope_is_left_where_it_is(monkeypatch):
    b = milestone_board()
    b.rows["s1"]["assignee"] = "w1"                       # active
    _serve(monkeypatch, _answer([
        _scope("s1", broken=True, preds=[{"frame": "fx", "milestone": "M2"}])]))
    st = milestone.state(b, NAME, concurrency=3)
    assert st["active"] == ["s1"]
    assert st["blocked_kinds"] == {}


def test_order_broken_changes_the_digest_so_the_scheduler_wakes(monkeypatch):
    b = milestone_board()
    _serve(monkeypatch, _answer([_scope("s1", broken=False, preds=[])]))
    before = milestone.state(b, NAME, concurrency=3)["digest"]
    _serve(monkeypatch, _answer([_scope("s1", broken=True, preds=[
        {"frame": "fx", "milestone": "M2", "kind": "computed"}])]))
    after = milestone.state(b, NAME, concurrency=3)["digest"]
    assert before != after


def test_without_preds_the_digest_is_what_it_was_before_this_change(monkeypatch):
    # No blocked kinds: the digest's ``extra`` carries the clerk alone, as before.
    b = milestone_board()
    _serve(monkeypatch, _answer([_scope("s1"), _scope("s2"), _scope("s3")]))
    st = milestone.state(b, NAME, concurrency=3)
    groups = {k: st[k] for k in ("closed", "deferred", "decision", "reconcile", "held",
                                 "active", "ready", "blocked", "direct", "clerk_wait",
                                 "moved")}
    assert st["digest"] == milestone.state_digest(st["next"], groups, st["assignments"],
                                                  extra={"clerk": {}})


# --------------------------------------------------------------------------- #
# the read: one GET with preds=1, every milestone at once
# --------------------------------------------------------------------------- #

class _Seen:
    def __init__(self, body):
        self.body = body
        self.reqs = []

    def __call__(self, req, timeout):
        self.reqs.append((req, timeout))

        class R(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        return R(json.dumps(self.body).encode())


PLANNER = {"kind": "gds6", "server": "http://gds6.invalid", "workspace": "w", "milestone": "M1"}


def test_the_read_is_one_get_with_preds_1_and_is_cached():
    seen = _Seen({"ok": True, "milestones": []})
    got = planner_http.milestone_preds(PLANNER, opener=seen, ttl=60)
    again = planner_http.milestone_preds({**PLANNER, "milestone": "M2"}, opener=seen, ttl=60)
    assert got["state"] == "ok" and again["cached"] is True
    assert len(seen.reqs) == 1                    # one answer serves every milestone
    req, timeout = seen.reqs[0]
    assert req.get_method() == "GET"
    assert req.full_url.endswith("/w/w/api/milestones?preds=1")
    assert timeout == planner_http.PREDS_TIMEOUT


def test_an_answer_with_no_milestone_list_is_refused():
    got = planner_http.milestone_preds(PLANNER, opener=_Seen({"ok": True}), ttl=0)
    assert got["state"] == "refused"


def test_no_server_is_unset_and_sends_nothing():
    seen = _Seen({})
    got = planner_http.milestone_preds({"kind": "gds6"}, opener=seen, ttl=0)
    assert got["state"] == "unset" and seen.reqs == []


def test_the_fleet_panel_and_queue_readers_do_not_read_prerequisites(monkeypatch):
    # The read is one 30 s GET of the whole workspace; readers that do not
    # decide an assignment pass PREREQ_NOT_READ and send nothing.
    b = milestone_board()
    calls = _serve(monkeypatch, _answer([_scope("s1", broken=True, preds=[])]))
    st = milestone.state(b, NAME, concurrency=3, prereq=milestone.PREREQ_NOT_READ)
    assert calls == [] and "s1" in st["ready"]
    import inspect
    from claude_launcher.daemon import fleet_api, fleet_status
    assert "prereq=milestone.PREREQ_NOT_READ" in inspect.getsource(fleet_status)
    assert inspect.getsource(fleet_api).count("prereq=milestone.PREREQ_NOT_READ") == 2


def test_the_cli_line_names_the_held_scope_and_its_prerequisite(monkeypatch, capsys):
    from claude_launcher import cli_milestone
    b = milestone_board()
    _serve(monkeypatch, _answer([_scope("s1", broken=True, preds=[
        {"frame": "fx", "milestone": "M2", "kind": "computed"}])]))
    monkeypatch.setattr(cli_milestone, "_board", lambda args: b)
    import argparse
    rc = cli_milestone._cmd_state(argparse.Namespace(spec=NAME, concurrency=3, json=False))
    out = capsys.readouterr().out
    assert rc == 0 and "s1: 선행이 뒤 마일스톤에 있다: fx@M2 (computed)" in out


def test_the_unapproved_close_check_does_not_read_prerequisites(monkeypatch):
    # claunch-gf8ex: the daemon's queue asks closed_unapproved on its tick
    # (fleet_api's done check); a gds6 that does not answer must not hold it
    # for the 30 s read. ``done`` means every scope is closed, which no
    # prerequisite verdict changes.
    b = milestone_board()
    calls = _serve(monkeypatch, {"state": "unreachable", "error": "x", "body": None})
    for sid in ("s1", "s2", "s3", "check"):
        b.rows[sid]["status"] = "closed"
    assert milestone.closed_unapproved(b, NAME) == "check"
    assert calls == []
    b.rows["check"]["status"] = "open"
    assert milestone.closed_unapproved(b, NAME) is None
    assert calls == []
