"""``claunch milestone unlock`` -- gds6 scheduler actions on a locked scope
(claunch-6m94o, gds6-0qw1.13).

A fake gds6 server answers the agreed shape (th-cfea91 m-ee065397); a fake
board records what was written. The tests read the requests sent, the board
writes and the policy's refusals. Nothing here reaches a real planner.
"""
from __future__ import annotations

import argparse
import json
import urllib.error

import pytest

from claude_launcher import (cli_milestone, milestone, milestone_unlock as mu, planner_http,
                             planner_scheduler as ps)
from test_milestone import NAME, PLANNER, FakeBoard, milestone_board
from test_milestone_gds6 import Fake

WS = "/w/ws%20one"


class Board(FakeBoard):
    """The fake board with what bd 1.3.4 does that the unlock writes meet
    (claunch-zgrbz): ``close`` refuses an issue someone else is assigned to
    (``cannot close <id>: assignee is ...`` -- the exit 1 of
    shelter-zero-2-2ne) and one with an open blocker (``cannot close blocked
    issue``, claunch-apctp), ``update --status``, typed deps, and ``show``'s
    dependents carry the blocks and supersedes edges too."""

    def show(self, iid):
        self.calls.append(("show", iid))
        row = super().show(iid)
        row["dependents"] = row["dependents"] + [
            {"id": r["id"], "status": r["status"], "dependency_type": "blocks"}
            for r in self.rows.values() if iid in r["blocked_by"]] + [
            {"id": r["id"], "status": r["status"], "dependency_type": "supersedes"}
            for r in self.rows.values() if iid in r.get("supersedes", [])]
        return row

    def list_label(self, label):
        # bd 1.3.4's ``list --json`` rows carry no edges, only counts
        # (claunch-apctp): what reads a row's prerequisites must ``show`` it.
        return [{k: v for k, v in r.items() if k not in ("blocked_by", "dependencies")}
                for r in super().list_label(label)]

    def update(self, iid, *args):
        rest = list(args)
        if "--status" in rest:
            i = rest.index("--status")
            self.rows[iid]["status"] = rest[i + 1]
            del rest[i:i + 2]
        self.calls.append(("update", iid, tuple(args)))
        FakeBoard.update(self, iid, *rest)
        self.calls.pop()   # FakeBoard.update recorded the trimmed call

    def close(self, iid, reason):
        blockers = [x for x in self.rows[iid]["blocked_by"]
                    if self.rows.get(x, {}).get("status") != "closed"]
        if blockers:   # bd 1.3.4 (claunch-apctp, live sz-m1 hry/v515/7uei)
            raise milestone.MilestoneError(
                f"claunch beads close failed: cannot close blocked issue: {iid} is blocked "
                f"by {blockers} (use --force to override)")
        if self.rows[iid]["assignee"]:
            raise milestone.MilestoneError(
                f"claunch beads close failed: cannot close {iid}: assignee is "
                f"\"{self.rows[iid]['assignee']}\", actor is \"sched\"; reclaim or use "
                "--force to override")
        super().close(iid, reason)
        self.rows[iid]["close_reason"] = reason

    def dep_add(self, issue, blocker, kind="blocks"):
        if kind == "blocks":
            return super().dep_add(issue, blocker)
        self.calls.append(("dep_add", issue, blocker, kind))
        self.rows[issue].setdefault(kind, []).append(blocker)

    def show_many(self, ids):
        self.calls.append(("show_many", tuple(ids)))
        return {i: FakeBoard.show(self, i) for i in ids if i in self.rows}

    def dep_remove(self, issue, blocker):
        self.calls.append(("dep_remove", issue, blocker))
        if blocker in self.rows[issue]["blocked_by"]:
            self.rows[issue]["blocked_by"].remove(blocker)
        else:
            self.rows[issue]["supersedes"].remove(blocker)

    def reopen(self, iid):
        self.calls.append(("reopen", iid))
        self.rows[iid]["status"] = "open"


@pytest.fixture
def fake():
    f = Fake()
    yield f
    f.httpd.shutdown()


@pytest.fixture
def setup(fake):
    planner = {**PLANNER, "server": fake.url, "workspace": "ws one"}
    b = milestone_board(planner=planner, board=Board())
    # s3 is the locked scope; its frame is the scope id (spec:<name>:s3).
    b.rows["s3"]["comments"].append("DESIGN run-9 @ " + "a" * 40 + " 브랜치 scope/s3")
    conn = {"server": fake.url, "workspace": "ws one", "milestone": "M1"}
    return b, conn


def scope_answer(kind, frame, *, before_ms="M1", after_ms="M1", after=(), in_ms=True,
                 action="act-1", changed=None):
    out = {"ok": True, "action_id": action, "kind": kind, "frame_id": frame,
           "before": {"milestone": before_ms, "position": 3, "after": [], "in_milestone": True},
           "after": {"milestone": after_ms, "position": 5, "after": list(after),
                     "in_milestone": in_ms},
           "revertible": True, "revert": f"/api/scheduler/actions/{action}/revert"}
    if changed is not None:
        out["milestone_changed"] = changed
    return out


def run_answer(blocker="missing_prerequisite", action="act-r"):
    # gds6 spells the kind with an underscore (live 2026-12-09, claunch-li9qp F1)
    return {"ok": True, "action_id": action, "kind": "close_abandoned", "run_id": "run-9",
            "before": {"run_id": "run-9", "stage": "wiring", "status": "failed",
                       "give_up": {"reason": "x", "blocker_kind": blocker,
                                   "needed_action": "y", "evidence": []}},
            "after": {"run_id": "run-9", "stage": "wiring", "status": "abandoned"},
            "revertible": False, "revert": None}


def posts(fake):
    return [(p.replace(WS, ""), body) for m, p, body in fake.seen if m == "POST"]


def writes(b):
    return [c for c in b.writes() if c[0] not in ("show", "show_many")]


# --------------------------------------------------------------------------- #
# the client
# --------------------------------------------------------------------------- #

def test_a_call_outside_the_contract_is_refused_before_anything_is_sent(fake):
    for method, path in (("POST", "/api/delivery/r1/answer"),
                         ("GET", "/api/scheduler/scopes/f/defer"),
                         ("POST", "/api/scheduler/actions"),
                         ("DELETE", "/api/scheduler/actions/a1")):
        with pytest.raises(ValueError, match="not a gds6 scheduler call"):
            ps.call(fake.url, "ws one", method, path, {})
    assert fake.seen == []


def test_the_scheduler_client_lives_apart_from_the_get_only_panel_client():
    # planner_http stays GET-only (tests/test_fleet_status.py); no scheduler
    # path is on its read list.
    assert not any(p.match("/api/scheduler/actions") for p in planner_http.ENDPOINTS)


def test_a_write_carries_caller_reason_request_id_and_sits_under_the_workspace(fake):
    fake.on("POST", "/api/scheduler/scopes/fr%201/defer", (200, scope_answer("defer", "fr 1")))
    out = ps.defer({"server": fake.url, "workspace": "ws one"}, "fr 1", caller="claunch:t",
                   reason="선행 상태 없음", request_id="rid-1", dry_run=True)
    (method, path, body), = fake.seen
    assert (method, path) == ("POST", WS + "/api/scheduler/scopes/fr%201/defer")
    assert body == {"caller": "claunch:t", "reason": "선행 상태 없음", "request_id": "rid-1",
                    "dry_run": True}
    assert out["request_id"] == "rid-1" and out["action_id"] == "act-1"


def test_the_path_prefix_is_one_constant(fake, monkeypatch):
    monkeypatch.setattr(ps, "UNDER_WORKSPACE", False)
    fake.routes[("GET", "/api/scheduler/scopes/f/prereq-candidates")] = [
        (200, {"ok": True, "candidates": [{"frame_id": "g"}]})]
    assert ps.prereq_candidates({"server": fake.url, "workspace": "ws one"}, "f") == [
        {"frame_id": "g"}]


def test_a_reason_gds6_would_refuse_is_refused_here():
    conn = {"server": "http://x.test", "workspace": "w"}
    with pytest.raises(ValueError, match="required"):
        ps.defer(conn, "f", caller="c", reason="  ")
    with pytest.raises(ValueError, match="at most 500"):
        ps.defer(conn, "f", caller="c", reason="x" * 501)


def test_an_unanswered_write_is_asked_once_more_with_the_same_request_id():
    seen = []

    class Res:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps(scope_answer("defer", "f")).encode()

    def opener(req, timeout):
        seen.append(json.loads(req.data))
        if len(seen) == 1:
            raise urllib.error.URLError("timed out")
        return Res()
    ps.defer({"server": "http://x.test", "workspace": "w"}, "f", caller="c", reason="r",
             opener=opener)
    assert len(seen) == 2 and seen[0]["request_id"] == seen[1]["request_id"]


def test_a_gds6_error_code_is_read_off_the_refusal(fake):
    fake.on("POST", "/api/scheduler/scopes/f/defer",
            (409, {"ok": False, "error": "a design run is open", "code": "open_runs"}))
    with pytest.raises(planner_http.Refused) as e:
        ps.defer({"server": fake.url, "workspace": "ws one"}, "f", caller="c", reason="r")
    assert e.value.status == 409 and ps.code_of(e.value) == "open_runs"


def test_revert_takes_no_dry_run():
    with pytest.raises(ValueError, match="no dry run"):
        ps.revert({"server": "http://x.test", "workspace": "w"}, "a1", caller="c",
                  reason="r", dry_run=True)


# --------------------------------------------------------------------------- #
# abandon
# --------------------------------------------------------------------------- #

def test_a_run_given_up_for_a_missing_prerequisite_is_closed_on_discretion(fake, setup):
    b, conn = setup
    fake.on("POST", "/api/scheduler/runs/run-9/close-abandoned", (200, run_answer()))
    out = mu.act(b, NAME, "abandon", "s3", reason="선행 상태 없음", conn=conn,
                 caller="claunch:t", request_id="rid")
    (p1, dry), (p2, real) = posts(fake)
    assert p1 == p2 == "/api/scheduler/runs/run-9/close-abandoned"
    assert dry["dry_run"] is True and dry["request_id"] == "rid:dry"
    assert "dry_run" not in real and real["request_id"] == "rid"
    assert out["written"] and not out["milestone_changed"]
    (_, scope, text), = writes(b)
    assert scope == "s3"
    assert text.startswith("SCHEDULER ACTION close-abandoned act-r — 선행 상태 없음\n")
    assert "- target: run run-9" in text and "- approved by: discretion" in text
    assert "- revertible: no" in text and '"blocker_kind": "missing_prerequisite"' in text


def test_a_run_given_up_for_another_reason_goes_to_the_user_with_nothing_written(fake, setup):
    b, conn = setup
    fake.on("POST", "/api/scheduler/runs/run-9/close-abandoned",
            (200, run_answer("design_conflict")))
    with pytest.raises(mu.NeedsUser, match="design_conflict") as e:
        mu.act(b, NAME, "abandon", "s3", reason="r", conn=conn, caller="c")
    assert len(posts(fake)) == 1 and posts(fake)[0][1]["dry_run"] is True
    assert e.value.dry["before"]["give_up"]["blocker_kind"] == "design_conflict"
    assert writes(b) == []


def test_a_held_or_decision_scope_is_never_acted_on_by_discretion(fake, setup):
    b, conn = setup
    fake.on("POST", "/api/scheduler/runs/run-9/close-abandoned", (200, run_answer()))
    for label, why in ((milestone.LABEL_HOLD, "held"), (milestone.LABEL_DECISION, "decision")):
        b.rows["s3"]["labels"].append(label)
        with pytest.raises(mu.NeedsUser, match=why):
            mu.act(b, NAME, "abandon", "s3", reason="r", conn=conn, caller="c")
        b.rows["s3"]["labels"].remove(label)
    assert writes(b) == []


def test_an_approved_call_skips_the_policy_and_records_who_approved(fake, setup):
    b, conn = setup
    b.rows["s3"]["labels"].append(milestone.LABEL_HOLD)
    fake.on("POST", "/api/scheduler/runs/run-9/close-abandoned",
            (200, run_answer("design_conflict")))
    mu.act(b, NAME, "abandon", "s3", reason="r", conn=conn, caller="c", approved_by="user-a")
    assert "- approved by: user-a" in b.rows["s3"]["comments"][-1]


def test_abandon_without_a_design_run_on_record_needs_one(setup):
    b, conn = setup
    with pytest.raises(milestone.MilestoneError, match="no design run"):
        mu.act(b, NAME, "abandon", "s1", reason="r", conn=conn, caller="c")


# --------------------------------------------------------------------------- #
# move-after and defer
# --------------------------------------------------------------------------- #

def _candidates(fake, frame, *frames):
    fake.on("GET", f"/api/scheduler/scopes/{frame}/prereq-candidates",
            (200, {"ok": True, "candidates": [
                {"frame_id": f, "milestone": "M1", "position": 1, "shared_anchors": ["a"]}
                for f in frames]}))


def test_a_move_after_a_candidate_in_the_milestone_is_discretion_and_dep_follows(fake, setup):
    b, conn = setup
    _candidates(fake, "s3", "s1")
    fake.on("POST", "/api/scheduler/scopes/s3/move-after",
            (200, scope_answer("move-after", "s3", after=["s1"])))
    out = mu.act(b, NAME, "move-after", "s3", after=["s1"], reason="2ne 선행", conn=conn,
                 caller="c")
    assert [body["after"] for _, body in posts(fake)] == [["s1"], ["s1"]]
    assert out["board"]["effects"] == ["dep+s1"] and out["board"]["action"] == "none"
    assert ("dep_add", "s3", "s1") in b.calls
    assert "- board: dep+s1" in b.rows["s3"]["comments"][-1]


def test_a_move_after_does_not_write_a_dependency_the_board_already_has(fake, setup):
    # The scope's list row carries no edges (bd 1.3.4): reading the existing
    # dependencies there found none and wrote s1 again (claunch-1spa0).
    b, conn = setup
    b.rows["s3"]["blocked_by"] = ["s1"]
    _candidates(fake, "s3", "s1")
    fake.on("POST", "/api/scheduler/scopes/s3/move-after",
            (200, scope_answer("move-after", "s3", after=["s1"])))
    out = mu.act(b, NAME, "move-after", "s3", after=["s1"], reason="2ne 선행", conn=conn,
                 caller="c")
    assert out["board"]["effects"] == []
    assert not [c for c in b.calls if c[0] == "dep_add"]
    assert b.rows["s3"]["blocked_by"] == ["s1"]


def test_a_move_after_a_frame_gds6_did_not_offer_goes_to_the_user(fake, setup):
    b, conn = setup
    _candidates(fake, "s3", "s1")
    fake.on("POST", "/api/scheduler/scopes/s3/move-after",
            (200, scope_answer("move-after", "s3", after=["s2"])))
    with pytest.raises(mu.NeedsUser, match="not among the top 10 prereq candidates.*s2"):
        mu.act(b, NAME, "move-after", "s3", after=["s2"], reason="r", conn=conn, caller="c")
    assert writes(b) == []


def test_a_move_after_reaches_only_the_top_candidates_and_a_few_of_them(fake, setup):
    b, conn = setup
    frames = [f"f{i}" for i in range(12)]
    _candidates(fake, "s3", *frames)
    fake.on("POST", "/api/scheduler/scopes/s3/move-after",
            (200, scope_answer("move-after", "s3", after=["x"])))
    with pytest.raises(mu.NeedsUser, match="top 10 .*f10"):
        mu.act(b, NAME, "move-after", "s3", after=["f0", "f10"], reason="r", conn=conn,
               caller="c")
    with pytest.raises(mu.NeedsUser, match="limit 3"):
        mu.act(b, NAME, "move-after", "s3", after=frames[:4], reason="r", conn=conn,
               caller="c")
    out = mu.act(b, NAME, "move-after", "s3", after=frames[7:10], reason="r", conn=conn,
                 caller="c")
    assert out["written"]


@pytest.mark.parametrize("answer", [
    scope_answer("move-after", "s3", after_ms="M2", after=["x"]),
    scope_answer("move-after", "s3", after=["x"], changed=True),
    scope_answer("move-after", "s3", after=["x"], in_ms=False),
])
def test_a_move_that_changes_the_milestone_goes_to_the_user_with_the_constant_off(
        fake, setup, answer, monkeypatch):
    b, conn = setup
    monkeypatch.setattr(mu, "MILESTONE_CHANGE_ON_DISCRETION", False)
    _candidates(fake, "s3", "x")
    fake.on("POST", "/api/scheduler/scopes/s3/move-after", (200, answer))
    with pytest.raises(mu.NeedsUser, match="milestone_changed"):
        mu.act(b, NAME, "move-after", "s3", after=["x"], reason="r", conn=conn, caller="c")
    assert writes(b) == [] and len(posts(fake)) == 1


def test_a_milestone_changing_move_is_discretion_by_the_users_decision(fake, setup):
    # th-cfea91 m-6fea052e: 1-a (milestone-changing move on discretion), 2-a (defer is the user's)
    assert mu.MILESTONE_CHANGE_ON_DISCRETION is True and mu.DEFER_ON_DISCRETION is False
    b, conn = setup
    _candidates(fake, "s3", "x")
    fake.on("POST", "/api/scheduler/scopes/s3/move-after",
            (200, scope_answer("move-after", "s3", after_ms="M2", after=["x"])))
    out = mu.act(b, NAME, "move-after", "s3", after=["x"], reason="r", conn=conn, caller="c")
    assert out["milestone_changed"] and b.rows["s3"]["status"] == "closed"
    # defer is the other constant: still the user's.
    fake.on("POST", "/api/scheduler/scopes/s2/defer",
            (200, scope_answer("defer", "s2", in_ms=False)))
    with pytest.raises(mu.NeedsUser, match="defer"):
        mu.act(b, NAME, "defer", "s2", reason="r", conn=conn, caller="c")


def test_naming_another_milestone_goes_to_the_user_with_the_constant_off(
        fake, setup, monkeypatch):
    b, conn = setup
    monkeypatch.setattr(mu, "MILESTONE_CHANGE_ON_DISCRETION", False)
    _candidates(fake, "s3", "x")
    fake.on("POST", "/api/scheduler/scopes/s3/move-after",
            (200, scope_answer("move-after", "s3", after_ms="M2", after=["x"])))
    with pytest.raises(mu.NeedsUser, match="another milestone"):
        mu.act(b, NAME, "move-after", "s3", after=["x"], milestone_arg="M2", reason="r",
               conn=conn, caller="c")
    assert posts(fake)[0][1]["milestone"] == "M2"
    assert writes(b) == []


def test_naming_another_milestone_is_discretion_by_the_users_decision(fake, setup):
    # claunch-1t24e (th-cfea91 m-6fea052e 1-a): 2ne's top candidates are all
    # in M2/M3, gds6 answers 400 order without --milestone, and with it the
    # call was refused although the constant is on.
    assert mu.MILESTONE_CHANGE_ON_DISCRETION is True
    b, conn = setup
    _candidates(fake, "s3", "x")
    fake.on("POST", "/api/scheduler/scopes/s3/move-after",
            (200, scope_answer("move-after", "s3", after_ms="M2", after=["x"], action="act-m")))
    out = mu.act(b, NAME, "move-after", "s3", after=["x"], milestone_arg="M2", reason="r",
                 conn=conn, caller="c")
    assert out["written"] and out["milestone_changed"] and "left M2" in out["board"]["effects"]
    assert [body.get("milestone") for _, body in posts(fake)] == ["M2", "M2"]
    assert b.rows["s3"]["status"] == "closed"
    assert any("- approved by: discretion" in c for c in b.rows["s3"]["comments"])


def test_the_other_rules_still_hold_for_a_named_milestone(fake, setup):
    b, conn = setup
    frames = [f"f{i}" for i in range(12)]
    _candidates(fake, "s3", *frames)
    fake.on("POST", "/api/scheduler/scopes/s3/move-after",
            (200, scope_answer("move-after", "s3", after_ms="M2", after=["f11"])))
    with pytest.raises(mu.NeedsUser, match="top 10"):
        mu.act(b, NAME, "move-after", "s3", after=["f11"], milestone_arg="M2", reason="r",
               conn=conn, caller="c")
    with pytest.raises(mu.NeedsUser, match="limit 3"):
        mu.act(b, NAME, "move-after", "s3", after=frames[:4], milestone_arg="M2", reason="r",
               conn=conn, caller="c")
    b.rows["s3"]["labels"].append(milestone.LABEL_HOLD)
    with pytest.raises(mu.NeedsUser, match="held"):
        mu.act(b, NAME, "move-after", "s3", after=["f0"], milestone_arg="M2", reason="r",
               conn=conn, caller="c")
    assert writes(b) == []


def test_an_approved_defer_closes_the_scope_and_frees_the_human_check(fake, setup):
    b, conn = setup
    fake.on("POST", "/api/scheduler/scopes/s3/defer",
            (200, scope_answer("defer", "s3", in_ms=False, action="act-d")))
    with pytest.raises(mu.NeedsUser):
        mu.act(b, NAME, "defer", "s3", reason="r", conn=conn, caller="c")
    out = mu.act(b, NAME, "defer", "s3", reason="r", conn=conn, caller="c",
                 approved_by="user-a")
    assert out["milestone_changed"] and out["board"]["effects"] == ["left OUT"]
    assert out["board"]["action"] == "retire"
    assert b.rows["s3"]["status"] == "closed"
    assert b.rows["s3"]["close_reason"] == "moved → OUT (act-d)"
    assert milestone.LABEL_MOVED in b.rows["s3"]["labels"]
    assert "s3" not in b.rows["check"]["blocked_by"]
    assert b.rows["E"]["comments"][-1] == "SCOPE LEFT MILESTONE s3 → OUT (act-d)"
    # the milestone no longer waits on s3, and does not count it done either
    st = milestone.state(b, NAME, clerk={"state": "unset"})
    assert st["moved"] == ["s3"] and "s3" not in st["closed"] and st["scopes"] == 2


def test_a_dry_run_only_call_writes_nothing(fake, setup):
    b, conn = setup
    _candidates(fake, "s3", "s1")
    fake.on("POST", "/api/scheduler/scopes/s3/move-after",
            (200, scope_answer("move-after", "s3", after=["s1"])))
    out = mu.act(b, NAME, "move-after", "s3", after=["s1"], reason="r", conn=conn,
                 caller="c", dry_only=True)
    assert not out["written"] and len(posts(fake)) == 1 and writes(b) == []


def test_a_direct_scope_has_no_frame_to_move(setup):
    b, conn = setup
    b.rows["s2"]["external_ref"] = None
    b.rows["s2"]["labels"].append(milestone.LABEL_DIRECT)
    with pytest.raises(milestone.MilestoneError, match="direct scope"):
        mu.act(b, NAME, "defer", "s2", reason="r", conn=conn, caller="c")


class BrokenBoard(Board):
    """A board whose ``fail_on`` method raises once gds6 has answered."""
    fail_on = ""

    def __getattribute__(self, name):
        if name == object.__getattribute__(self, "fail_on"):
            def broken(*a, **k):
                raise milestone.MilestoneError(f"claunch beads {name} failed: db locked")
            return broken
        return object.__getattribute__(self, name)


def test_a_board_failure_after_the_gds6_write_names_what_is_missing(fake):
    planner = {**PLANNER, "server": fake.url, "workspace": "ws one"}
    b = milestone_board(planner=planner, board=BrokenBoard())
    conn = {"server": fake.url, "workspace": "ws one"}
    fake.on("POST", "/api/scheduler/scopes/s3/defer",
            (200, scope_answer("defer", "s3", in_ms=False, action="act-d")))
    b.fail_on = "close"
    with pytest.raises(mu.BoardIncomplete, match="gds6 written \\(act-d\\), board not") as e:
        mu.act(b, NAME, "defer", "s3", reason="r", conn=conn, caller="c", approved_by="u")
    # the audit comment went in; the close and what follows it did not
    assert b.rows["s3"]["comments"][-2] == e.value.audit
    assert e.value.done == ["comments add s3 <audit>",
                            f"update s3 --add-label {milestone.LABEL_MOVED}",
                            'comments add s3 "SCOPE MOVED → OUT (act-d)"']
    assert e.value.pending == ['close s3 --reason "moved → OUT (act-d)"',
                               "dep remove check s3",
                               'comments add E "SCOPE LEFT MILESTONE s3 → OUT (act-d)"']
    assert e.value.board["effects"] == ["left OUT"]
    assert len(posts(fake)) == 2   # never sent again


def test_a_lost_audit_comment_is_the_first_thing_pending_and_the_cli_says_so(
        fake, monkeypatch, capsys):
    planner = {**PLANNER, "server": fake.url, "workspace": "ws one"}
    b = milestone_board(planner=planner, board=BrokenBoard())
    b.rows["s3"]["comments"].append("DESIGN run-9 @ " + "a" * 40)
    fake.on("POST", "/api/scheduler/runs/run-9/close-abandoned", (200, run_answer()))
    b.fail_on = "comment"
    assert _cli(b, monkeypatch, "abandon", "s3", "--reason", "r", "--json") == 1
    out = json.loads(capsys.readouterr().out)
    assert out["gds6_written"] is True and out["action_id"] == "act-r"
    assert out["pending"] == ["comments add s3 <audit>"]
    assert out["audit"].startswith("SCHEDULER ACTION close-abandoned act-r — r\n")


# --------------------------------------------------------------------------- #
# limits
# --------------------------------------------------------------------------- #

def test_one_discretionary_move_per_scope_even_after_a_revert(fake, setup):
    b, conn = setup
    _candidates(fake, "s3", "s1")
    fake.on("POST", "/api/scheduler/scopes/s3/move-after",
            (200, scope_answer("move-after", "s3", after=["s1"])))
    fake.on("POST", "/api/scheduler/actions/act-1/revert", (200, {"ok": True, "action_id": "act-2"}))
    mu.act(b, NAME, "move-after", "s3", after=["s1"], reason="r", conn=conn, caller="c")
    mu.revert(b, NAME, "act-1", reason="되돌림", conn=conn, caller="c")
    with pytest.raises(mu.NeedsUser, match="limit 1"):
        mu.act(b, NAME, "move-after", "s3", after=["s1"], reason="r", conn=conn, caller="c")
    # abandon is counted apart
    fake.on("POST", "/api/scheduler/runs/run-9/close-abandoned", (200, run_answer()))
    mu.act(b, NAME, "abandon", "s3", reason="r", conn=conn, caller="c")


def test_scopes_with_a_discretionary_action_are_capped_per_milestone(fake, setup, monkeypatch):
    b, conn = setup
    monkeypatch.setattr(mu, "PER_MILESTONE", 1)
    fake.on("POST", "/api/scheduler/runs/run-9/close-abandoned", (200, run_answer()))
    mu.act(b, NAME, "abandon", "s3", reason="r", conn=conn, caller="c")
    b.rows["s2"]["comments"].append("DESIGN run-9 @ " + "b" * 40)
    with pytest.raises(mu.NeedsUser, match="limit 1"):
        mu.act(b, NAME, "abandon", "s2", reason="r", conn=conn, caller="c")


# --------------------------------------------------------------------------- #
# revert
# --------------------------------------------------------------------------- #

def test_reverting_a_milestone_change_reopens_the_scope_and_the_check_waits_again(fake, setup):
    b, conn = setup
    fake.on("POST", "/api/scheduler/scopes/s3/defer",
            (200, scope_answer("defer", "s3", in_ms=False, action="act-d")))
    fake.on("POST", "/api/scheduler/actions/act-d/revert", (200, {"ok": True, "action_id": "act-e"}))
    mu.act(b, NAME, "defer", "s3", reason="r", conn=conn, caller="c", approved_by="user-a")
    with pytest.raises(mu.NeedsUser, match="approved by user-a"):
        mu.revert(b, NAME, "act-d", reason="r", conn=conn, caller="c")
    mu.revert(b, NAME, "act-d", reason="사용자 지시", conn=conn, caller="c",
              approved_by="user-a")
    assert b.rows["s3"]["status"] == "open" and "s3" in b.rows["check"]["blocked_by"]
    assert b.rows["s3"]["comments"][-2].startswith(
        "SCHEDULER ACTION REVERTED act-d by act-e — 사용자 지시")
    assert b.rows["s3"]["comments"][-1] == "SCOPE BACK IN MILESTONE s3 (act-d reverted)"
    assert b.rows["E"]["comments"][-1] == "SCOPE BACK IN MILESTONE s3 (act-d reverted)"
    with pytest.raises(milestone.MilestoneError, match="already reverted"):
        mu.revert(b, NAME, "act-d", reason="r", conn=conn, caller="c", approved_by="u")


def test_reverting_a_move_after_removes_the_dep_it_added(fake, setup):
    b, conn = setup
    _candidates(fake, "s3", "s1")
    fake.on("POST", "/api/scheduler/scopes/s3/move-after",
            (200, scope_answer("move-after", "s3", after=["s1"])))
    fake.on("POST", "/api/scheduler/actions/act-1/revert", (200, {"ok": True, "action_id": "act-2"}))
    mu.act(b, NAME, "move-after", "s3", after=["s1"], reason="r", conn=conn, caller="c")
    mu.revert(b, NAME, "act-1", reason="r", conn=conn, caller="c")
    assert ("dep_remove", "s3", "s1") in b.calls and "s1" not in b.rows["s3"]["blocked_by"]


def test_a_closed_abandoned_run_cannot_be_reverted(fake, setup):
    b, conn = setup
    fake.on("POST", "/api/scheduler/runs/run-9/close-abandoned", (200, run_answer()))
    mu.act(b, NAME, "abandon", "s3", reason="r", conn=conn, caller="c")
    with pytest.raises(milestone.MilestoneError, match="cannot be reverted"):
        mu.revert(b, NAME, "act-r", reason="r", conn=conn, caller="c")


# --------------------------------------------------------------------------- #
# the CLI
# --------------------------------------------------------------------------- #

def _cli(b, monkeypatch, *argv):
    monkeypatch.setattr(cli_milestone, "_board", lambda args: b)
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers())
    args = p.parse_args(["milestone", "unlock", "--spec", NAME, *argv])
    return args.func(args)


def test_the_cli_exits_3_with_nothing_written_outside_the_discretion(fake, setup, monkeypatch,
                                                                      capsys):
    b, _ = setup
    fake.on("POST", "/api/scheduler/scopes/s3/defer",
            (200, scope_answer("defer", "s3", in_ms=False)))
    assert _cli(b, monkeypatch, "defer", "s3", "--reason", "r", "--json") == 3
    out = json.loads(capsys.readouterr().out)
    assert out["result"] == "ask" and out["dry_run"]["after"]["in_milestone"] is False
    assert writes(b) == []


def test_the_cli_maps_a_gds6_refusal_and_an_unreachable_server(fake, setup, monkeypatch,
                                                                capsys):
    b, _ = setup
    fake.on("POST", "/api/scheduler/scopes/s3/defer",
            (409, {"ok": False, "error": "runs open", "code": "open_runs"}))
    assert _cli(b, monkeypatch, "defer", "s3", "--reason", "r", "--json") == 1
    assert json.loads(capsys.readouterr().out)["code"] == "open_runs"
    fake.httpd.shutdown()
    fake.httpd.server_close()
    assert _cli(b, monkeypatch, "defer", "s3", "--reason", "r") == 2


def test_the_cli_reads_candidates_with_their_scopes(fake, setup, monkeypatch, capsys):
    b, _ = setup
    _candidates(fake, "s3", "s1", "zz")
    assert _cli(b, monkeypatch, "candidates", "s3", "--json") == 0
    rows = json.loads(capsys.readouterr().out)["candidates"]
    assert [(r["frame_id"], r["scope"]) for r in rows] == [("s1", "s1"), ("zz", "")]


def test_the_cli_needs_a_reason_for_a_write(setup, monkeypatch):
    b, _ = setup
    assert _cli(b, monkeypatch, "abandon", "s3") == 64


# --------------------------------------------------------------------------- #
# claunch-li9qp: what the live run found
# --------------------------------------------------------------------------- #

def test_kinds_read_the_same_with_an_underscore_or_a_hyphen():
    assert mu.kind_of("close_abandoned") == mu.kind_of("close-abandoned") == "close-abandoned"
    assert mu.kind_of("move_after") == "move-after" and mu.kind_of("Defer") == "defer"
    recs = mu.records(["SCHEDULER ACTION close_abandoned a1 — r\n- approved by: discretion",
                       "SCHEDULER ACTION move_after a2 — r\n- approved by: discretion"])
    assert [r["kind"] for r in recs] == ["close-abandoned", "move-after"]


def test_the_abandon_limit_holds_with_gds6s_underscore_kind(fake, setup):
    b, conn = setup
    fake.on("POST", "/api/scheduler/runs/run-9/close-abandoned", (200, run_answer()))
    mu.act(b, NAME, "abandon", "s3", reason="r", conn=conn, caller="c")
    assert b.rows["s3"]["comments"][-1].startswith("SCHEDULER ACTION close-abandoned act-r")
    with pytest.raises(mu.NeedsUser, match="limit 1"):
        mu.act(b, NAME, "abandon", "s3", reason="r", conn=conn, caller="c")


def test_a_move_after_recorded_with_an_underscore_kind_is_revertible(fake, setup):
    b, conn = setup
    _candidates(fake, "s3", "s1")
    ans = scope_answer("move-after", "s3", after=["s1"])
    ans["kind"] = "move_after"
    fake.on("POST", "/api/scheduler/scopes/s3/move-after", (200, ans))
    fake.on("POST", "/api/scheduler/actions/act-1/revert", (200, {"ok": True, "action_id": "act-2"}))
    mu.act(b, NAME, "move-after", "s3", after=["s1"], reason="r", conn=conn, caller="c")
    mu.revert(b, NAME, "act-1", reason="r", conn=conn, caller="c")
    assert "s1" not in b.rows["s3"]["blocked_by"]


def test_a_refused_call_does_not_read_the_other_scopes(fake, setup):
    b, conn = setup
    b.rows["s3"]["labels"].append(milestone.LABEL_HOLD)
    fake.on("POST", "/api/scheduler/runs/run-9/close-abandoned", (200, run_answer()))
    with pytest.raises(mu.NeedsUser, match="held"):
        mu.act(b, NAME, "abandon", "s3", reason="r", conn=conn, caller="c")
    shown = [c for c in b.calls if c[0] in ("show", "show_many")]
    assert not any(c[0] == "show" and c[1] in ("s1", "s2") for c in shown)
    assert not any(c[0] == "show_many" for c in shown)


def test_the_milestone_count_reads_the_scopes_in_one_bulk_show(fake, setup):
    b, conn = setup
    fake.on("POST", "/api/scheduler/runs/run-9/close-abandoned", (200, run_answer()))
    mu.act(b, NAME, "abandon", "s3", reason="r", conn=conn, caller="c")
    bulk = [c for c in b.calls if c[0] == "show_many"]
    assert len(bulk) == 1 and set(bulk[0][1]) >= {"s1", "s2"}
    assert not any(c[0] == "show" and c[1] in ("s1", "s2") for c in b.calls)


def test_a_failed_design_is_found_on_gds6_by_the_scopes_branch(fake, setup):
    b, conn = setup
    b.rows["s2"]["comments"].append("SCOPE FAILED: gds6 run.0000aaaa1111 design failed")
    fake.on("GET", "/api/delivery?frame_id=s2", (200, {"ok": True, "runs": [
        {"run_id": "run.someone", "branch": "feature/x", "created_at": "2026-12-09T00:00:00Z"},
        {"run_id": "run.618e3f681ff6", "branch": "scope/s2", "created_at": "2026-12-08T19:33Z"},
        {"run_id": "run.older", "branch": "scope/s2", "created_at": "2026-12-01T00:00Z"}]}))
    found = mu.design_run(b, "s2", conn=conn, row={"frame": "s2"})
    assert found == {"run": "run.618e3f681ff6", "source": "gds6"}
    fake.on("POST", "/api/scheduler/runs/run.618e3f681ff6/close-abandoned", (200, run_answer()))
    mu.act(b, NAME, "abandon", "s2", reason="r", conn=conn, caller="c")
    assert posts(fake)[0][0] == "/api/scheduler/runs/run.618e3f681ff6/close-abandoned"


def test_without_gds6_the_failed_reports_run_is_used_and_a_design_comment_wins(setup):
    b, _ = setup
    b.rows["s2"]["comments"].append("SCOPE FAILED: gds6 run.0000aaaa1111 design failed")
    down = {"server": "http://127.0.0.1:9", "workspace": "w"}
    assert mu.design_run(b, "s2", conn=down, row={"frame": "s2"}) == {
        "run": "run.0000aaaa1111", "source": "failed"}
    assert mu.design_run(b, "s3") == {"run": "run-9", "source": "design"}
    assert mu.design_run(b, "s1") == {"run": "", "source": ""}


# --------------------------------------------------------------------------- #
# a scope that moved to another milestone (claunch-zgrbz)
# --------------------------------------------------------------------------- #

def _milestones(fake, placement, specs=None):
    """gds6's ``GET /api/milestones``: ``{milestone: [frames]}``."""
    specs = specs or {m: f"sz-{m.lower()}" for m in placement}
    fake.on("GET", "/api/milestones", (200, {"ok": True, "milestones": [
        {"milestone": m, "spec_name": specs[m],
         "scopes": [{"frame_id": f, "milestone": m, "position": i, "after": []}
                    for i, f in enumerate(frames)]}
        for m, frames in placement.items()]}))


def _move_to_m2(fake, action="act-c", board=None):
    ans = scope_answer("move-after", "s3", after_ms="M2", after=["fx"], action=action,
                       changed=True)
    if board is not None:
        ans["board"] = board
    fake.on("POST", "/api/scheduler/scopes/s3/move-after", (200, ans))


def test_an_assigned_scope_moved_to_another_milestone_is_unassigned_and_closed(fake, setup):
    # shelter-zero-2-2ne: open, assigned to w1, held; bd refused the close
    # because the scheduler is not the assignee, after the audit comment.
    b, conn = setup
    b.rows["s3"]["assignee"] = "w1"
    b.rows["s3"]["labels"].append(milestone.LABEL_HOLD)
    b.rows["s2"]["blocked_by"].append("s3")          # hry waits on 2ne
    _move_to_m2(fake)
    _milestones(fake, {"M1": ["s1", "s2"], "M2": ["fx", "s3"]})
    told = []
    out = mu.act(b, NAME, "move-after", "s3", after=["fx"], milestone_arg="M2", reason="r",
                 conn=conn, caller="c", approved_by="user-a",
                 notify=lambda w, t: told.append((w, t)) or f"sent to {w}")
    s3 = b.rows["s3"]
    assert s3["status"] == "closed" and s3["assignee"] == ""
    assert milestone.LABEL_MOVED in s3["labels"] and milestone.LABEL_HOLD not in s3["labels"]
    assert s3["close_reason"] == "moved → spec:sz-m2:s3 (act-c)"
    assert "- key: spec:sz-m2:s3" in s3["comments"][-1]
    bo = out["board"]
    assert bo["action"] == "supersede" and bo["worker"] == "w1"
    assert bo["to"] == {"milestone": "M2", "spec": "sz-m2", "key": "spec:sz-m2:s3", "issue": ""}
    assert bo["effects"] == ["left M2", "moved spec:sz-m2:s3", "unassigned w1", "unheld",
                             "held s2"]
    assert bo["notified"] == "sent to w1" and told[0][0] == "w1" and "s3" in told[0][1]
    # the scope that waited on it is listed and held, not freed
    assert bo["dependents"] == [{"scope": "s2", "frame": "s2", "milestone": "", "key": "",
                                 "order_broken": None, "held": True}]
    assert milestone.LABEL_HOLD in b.rows["s2"]["labels"]
    st = milestone.state(b, NAME, clerk={"state": "unset"})
    assert st["moved"] == ["s3"] and "s3" not in st["closed"] + st["active"] + st["ready"]
    assert "s2" in st["held"] and "s2" not in st["ready"]


def test_the_gds6_board_block_wins_over_the_milestones_read(fake, setup):
    b, conn = setup
    _move_to_m2(fake, board={
        "action": "supersede",
        "from": {"milestone": "M1", "spec": NAME, "key": f"spec:{NAME}:s3"},
        "to": {"milestone": "M2", "spec": "sz-m2", "key": "spec:sz-m2:s3"},
        "after": [{"frame": "fx", "spec": "sz-m2", "key": "spec:sz-m2:fx"}],
        "dependents": [{"frame": "s1", "milestone": "M1", "spec": NAME,
                        "key": f"spec:{NAME}:s1", "order_broken": True}]})
    out = mu.act(b, NAME, "move-after", "s3", after=["fx"], milestone_arg="M2", reason="r",
                 conn=conn, caller="c", approved_by="u")
    assert out["board"]["to"]["key"] == "spec:sz-m2:s3"
    assert out["board"]["dependents"][0]["scope"] == "s1"
    assert out["board"]["dependents"][0]["order_broken"] is True
    assert ("GET", WS + "/api/milestones") not in [(m, p) for m, p, _ in fake.seen]
    assert milestone.LABEL_HOLD in b.rows["s1"]["labels"]


def test_the_new_milestones_issue_supersedes_the_old_one_when_it_is_on_the_board(fake, setup):
    b, conn = setup
    b.add("n3", ref="spec:sz-m2:s3")
    b.rows["n3"]["labels"] = ["spec:sz-m2"]
    _move_to_m2(fake)
    _milestones(fake, {"M1": ["s1", "s2"], "M2": ["s3"]})
    out = mu.act(b, NAME, "move-after", "s3", after=["fx"], milestone_arg="M2", reason="r",
                 conn=conn, caller="c", approved_by="u")
    assert "superseded-by n3" in out["board"]["effects"]
    assert out["board"]["to"]["issue"] == "n3" and b.rows["n3"]["supersedes"] == ["s3"]


def test_without_the_milestones_read_the_move_is_recorded_without_a_key(fake, setup):
    b, conn = setup
    _move_to_m2(fake)
    fake.on("GET", "/api/milestones", (503, {"error": "down"}))
    out = mu.act(b, NAME, "move-after", "s3", after=["fx"], milestone_arg="M2", reason="r",
                 conn=conn, caller="c", approved_by="u")
    assert out["board"]["effects"][0] == "left M2" and out["board"]["to"]["key"] == ""
    assert b.rows["s3"]["close_reason"] == "moved → M2 (act-c)"


def test_reverting_a_move_reopens_the_scope_ready_and_undoes_the_holds_and_link(fake, setup):
    b, conn = setup
    b.rows["s3"]["assignee"] = "w1"
    b.rows["s2"]["blocked_by"].append("s3")
    b.add("n3", ref="spec:sz-m2:s3")
    b.rows["n3"]["labels"] = ["spec:sz-m2"]
    _move_to_m2(fake)
    _milestones(fake, {"M1": ["s1", "s2"], "M2": ["s3"]})
    fake.on("POST", "/api/scheduler/actions/act-c/revert", (200, {"ok": True, "action_id": "act-z"}))
    mu.act(b, NAME, "move-after", "s3", after=["fx"], milestone_arg="M2", reason="r",
           conn=conn, caller="c", approved_by="u")
    out = mu.revert(b, NAME, "act-c", reason="되돌림", conn=conn, caller="c", approved_by="u")
    s3 = b.rows["s3"]
    assert s3["status"] == "open" and milestone.LABEL_MOVED not in s3["labels"]
    assert s3["assignee"] == ""                         # ready, the worker is not given back
    assert "s3" in b.rows["check"]["blocked_by"] and b.rows["n3"]["supersedes"] == []
    assert milestone.LABEL_HOLD not in b.rows["s2"]["labels"]
    assert out["board"]["action"] == "restore" and out["board"]["restored"]
    st = milestone.state(b, NAME, clerk={"state": "unset"})
    assert st["moved"] == [] and "s3" in st["ready"]


def test_a_moved_scope_does_not_make_confirm_think_every_scope_is_done(setup):
    b, _ = setup
    b.rows["s1"]["status"] = "closed"
    b.rows["s2"]["status"] = "open"
    b.rows["s3"]["status"] = "closed"
    b.rows["s3"]["labels"].append(milestone.LABEL_MOVED)
    st = milestone.state(b, NAME, clerk={"state": "unset"})
    assert st["next"] != "confirm" and st["closed"] == ["s1"] and st["scopes"] == 2
    b.rows["s2"]["status"] = "closed"
    assert milestone.state(b, NAME, clerk={"state": "unset"})["next"] == "confirm"


def test_a_held_in_progress_scope_names_its_holder_and_the_rest_is_pending(fake, setup):
    b, conn = setup
    b.rows["s3"]["assignee"] = "w1"

    def held(iid, *args):
        if iid == "s3" and "--assignee" in args:
            raise milestone.MilestoneError(
                'claunch beads update failed: cannot reassign s3: held by "w1" (in_progress)')
        return Board.update(b, iid, *args)
    b.update = held
    _move_to_m2(fake)
    _milestones(fake, {"M1": ["s1", "s2"], "M2": ["s3"]})
    with pytest.raises(mu.BoardIncomplete, match='held by "w1"') as e:
        mu.act(b, NAME, "move-after", "s3", after=["fx"], milestone_arg="M2", reason="r",
               conn=conn, caller="c", approved_by="u")
    assert e.value.pending[0] == "update s3 --assignee ''"
    assert e.value.board["worker"] == "w1" and b.rows["s3"]["status"] == "open"


# --------------------------------------------------------------------------- #
# reconcile (claunch-zgrbz)
# --------------------------------------------------------------------------- #

def test_reconcile_moves_what_gds6_placed_elsewhere_and_leaves_the_rest(fake, setup):
    # gds6 milestone-recalc apply moved hry/v515/7uei to M2 without an unlock
    b, conn = setup
    b.rows["s3"]["assignee"] = "w1"
    b.rows["s3"]["labels"].append(milestone.LABEL_HOLD)
    _milestones(fake, {"M1": ["s1"], "M2": ["s3"], "M3": []})   # s2 is in no milestone
    told = []
    out = mu.reconcile(b, NAME, conn=conn, notify=lambda w, t: told.append(w) or "sent")
    by = {e["scope"]: e for e in out["moved"]}
    assert set(by) == {"s2", "s3"} and out["errors"] == []
    assert by["s3"]["action"] == "supersede" and by["s3"]["to"]["key"] == "spec:sz-m2:s3"
    assert by["s2"]["action"] == "retire" and by["s2"]["to"]["key"] == ""
    assert b.rows["s3"]["close_reason"] == "moved → spec:sz-m2:s3 (reconcile)"
    assert b.rows["s2"]["close_reason"] == "moved → OUT (reconcile)"
    assert told == ["w1"] and by["s3"]["notified"] == "sent"
    assert b.rows["s1"]["status"] == "open"
    st = milestone.state(b, NAME, clerk={"state": "unset"})
    assert st["moved"] == ["s2", "s3"] and st["scopes"] == 1
    # a second pass has nothing left to do
    again = mu.reconcile(b, NAME, conn=conn)
    assert again["moved"] == [] and again["restored"] == []


def test_reconcile_dry_run_writes_nothing(fake, setup):
    b, conn = setup
    _milestones(fake, {"M1": ["s1", "s2"], "M2": ["s3"]})
    out = mu.reconcile(b, NAME, conn=conn, dry_run=True)
    assert [e["scope"] for e in out["moved"]] == ["s3"]
    assert "close s3 --reason \"moved → spec:sz-m2:s3 (reconcile)\"" in out["moved"][0]["calls"]
    assert writes(b) == []


def test_reconcile_brings_back_a_scope_gds6_placed_back(fake, setup):
    b, conn = setup
    _milestones(fake, {"M1": ["s1", "s2"], "M2": ["s3"]})
    mu.reconcile(b, NAME, conn=conn)
    _milestones(fake, {"M1": ["s1", "s2", "s3"], "M2": []})
    out = mu.reconcile(b, NAME, conn=conn)
    assert [e["scope"] for e in out["restored"]] == ["s3"]
    assert b.rows["s3"]["status"] == "open" and milestone.LABEL_MOVED not in b.rows["s3"]["labels"]
    assert "s3" in b.rows["check"]["blocked_by"]


def test_reconcile_on_the_new_milestone_links_the_moved_issue(fake, setup):
    # the M2 import made a new issue under the new key; the old one is closed
    # moved. Reconciling the milestone the new issue is in links the two.
    b, conn = setup
    _milestones(fake, {"M1": ["s1", "s2"], "M2": ["s3"]})
    mu.reconcile(b, NAME, conn=conn)
    b.add("n3", parent="E", ref=f"spec:{NAME}:n3")
    b.rows["n3"]["external_ref"] = "spec:sz-m2:s3"     # stands for the M2 import's issue
    _milestones(fake, {"M1": ["s1", "s2", "n3"], "M2": ["s3"]})
    out = mu.reconcile(b, NAME, conn=conn)
    assert out["linked"] == [{"scope": "n3", "supersedes": "s3", "key": "spec:sz-m2:s3"}]
    assert b.rows["n3"]["supersedes"] == ["s3"]
    assert mu.reconcile(b, NAME, conn=conn)["linked"] == []


def test_reconcile_refuses_an_answer_without_this_milestone(fake, setup):
    b, conn = setup
    _milestones(fake, {"M2": ["s3"]})
    with pytest.raises(milestone.MilestoneError, match="does not list this milestone"):
        mu.reconcile(b, NAME, conn=conn)
    assert writes(b) == []


def test_the_reconcile_cli_answers_json_and_exit_1_on_a_failed_write(fake, setup, monkeypatch,
                                                                     capsys):
    b, _ = setup
    _milestones(fake, {"M1": ["s1", "s2"], "M2": ["s3"]})
    monkeypatch.setattr(cli_milestone, "_board", lambda args: b)
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers())
    args = p.parse_args(["milestone", "reconcile", "--spec", NAME, "--dry-run", "--json"])
    assert args.func(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and out["dry_run"] and out["moved"][0]["scope"] == "s3"
    b.rows["s3"]["assignee"] = "w1"
    b.update = lambda iid, *a: (_ for _ in ()).throw(
        milestone.MilestoneError("claunch beads update failed: held"))
    args = p.parse_args(["milestone", "reconcile", "--spec", NAME, "--json"])
    assert args.func(args) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["errors"][0]["scope"] == "s3" and out["errors"][0]["pending"]


# --------------------------------------------------------------------------- #
# a moved scope's own prerequisites (claunch-apctp)
# --------------------------------------------------------------------------- #

def _moved_note(b, scope):
    return [t for t in b.rows[scope]["comments"] if t.startswith(mu.MOVED)][-1]


def test_reconcile_takes_off_the_prerequisites_in_this_milestone_and_closes(fake, setup):
    # live sz-m1: hry/v515/7uei waited on open M1 scopes; bd refused the close
    # ("cannot close blocked issue ... use --force"). --force is not used
    # (decision 8: it skips the assignee check too).
    b, conn = setup
    b.rows["s3"]["blocked_by"] += ["s1", "s2"]
    b.rows["s2"]["status"] = "closed"                   # a done prerequisite stays
    _milestones(fake, {"M1": ["s1", "s2"], "M2": ["s3"]})
    out = mu.reconcile(b, NAME, conn=conn)
    assert out["errors"] == []
    e = out["moved"][0]
    assert e["removed_blocks"] == ["s1"] and e["blocked_outside"] == []
    assert "unblocked s1" in e["effects"]
    assert b.rows["s3"]["status"] == "closed" and b.rows["s3"]["blocked_by"] == ["s2"]
    assert "- removed blocks: s1" in _moved_note(b, "s3")
    calls = [c for c in b.calls if c[0] in ("dep_remove", "close")]
    assert calls.index(("dep_remove", "s3", "s1")) < next(
        i for i, c in enumerate(calls) if c[0] == "close")
    assert not any("--force" in str(c) for c in b.calls)


def test_an_unlock_that_changes_the_milestone_takes_them_off_too(fake, setup):
    b, conn = setup
    b.rows["s3"]["blocked_by"].append("s1")
    _move_to_m2(fake)
    _milestones(fake, {"M1": ["s1", "s2"], "M2": ["s3"]})
    out = mu.act(b, NAME, "move-after", "s3", after=["fx"], milestone_arg="M2", reason="r",
                 conn=conn, caller="c", approved_by="u")
    assert out["board"]["removed_blocks"] == ["s1"]
    assert b.rows["s3"]["status"] == "closed" and "s1" not in b.rows["s3"]["blocked_by"]


def test_a_prerequisite_outside_the_milestone_is_left_and_reported(fake, setup):
    b, conn = setup
    b.add("X", ref="other:X")                           # another epic's issue, open
    b.rows["s3"]["blocked_by"] += ["s1", "X"]
    _milestones(fake, {"M1": ["s1", "s2"], "M2": ["s3"]})
    dry = mu.reconcile(b, NAME, conn=conn, dry_run=True)
    assert writes(b) == []
    assert dry["moved"][0]["blocked_outside"] == ["X"]
    assert [(x["scope"], x.get("predicted")) for x in dry["errors"]] == [("s3", True)]
    assert "X" in dry["errors"][0]["error"]
    out = mu.reconcile(b, NAME, conn=conn)
    err = out["errors"][0]
    assert err["scope"] == "s3" and err["blocked_outside"] == ["X"]
    assert err["pending"][0].startswith("close s3")
    assert "X" in b.rows["s3"]["blocked_by"] and b.rows["s3"]["status"] == "open"
    assert milestone.LABEL_MOVED in b.rows["s3"]["labels"]


def test_the_dry_run_plans_the_prerequisite_removal(fake, setup):
    # the live dry run answered errors: [] and planned no dep remove
    b, conn = setup
    b.rows["s3"]["blocked_by"].append("s1")
    _milestones(fake, {"M1": ["s1", "s2"], "M2": ["s3"]})
    out = mu.reconcile(b, NAME, conn=conn, dry_run=True)
    calls = out["moved"][0]["calls"]
    assert "dep remove s3 s1" in calls
    assert calls.index("dep remove s3 s1") < next(
        i for i, c in enumerate(calls) if c.startswith("close s3"))
    assert out["errors"] == [] and writes(b) == []


def test_reconcile_finishes_a_move_that_stopped_at_the_close(fake, setup):
    # what hry/v515/7uei are now: labelled moved, SCOPE MOVED written, open,
    # the close, the check's edge and the epic's note pending
    b, conn = setup
    b.rows["s3"]["labels"].append(milestone.LABEL_MOVED)
    b.rows["s3"]["comments"].append(
        "SCOPE MOVED → spec:sz-m2:s3 (reconcile)\n- milestone: M2\n- key: spec:sz-m2:s3\n"
        "- worker: -")
    b.rows["s3"]["blocked_by"].append("s1")
    _milestones(fake, {"M1": ["s1", "s2"], "M2": ["s3"]})
    out = mu.reconcile(b, NAME, conn=conn)
    e = out["moved"][0]
    assert out["errors"] == [] and e["scope"] == "s3" and e["resumed"] is True
    assert b.rows["s3"]["status"] == "closed" and "s3" not in b.rows["check"]["blocked_by"]
    assert not any(c[0] == "update" and c[1] == "s3" for c in b.calls)  # label not again
    assert _moved_note(b, "s3").startswith("SCOPE MOVED → spec:sz-m2:s3 (reconcile) (resumed)")
    assert sum(t.startswith("SCOPE LEFT MILESTONE s3 ") for t in b.rows["E"]["comments"]) == 1
    assert mu.reconcile(b, NAME, conn=conn)["moved"] == []


def test_a_resumed_move_does_not_tell_the_epic_twice(fake, setup):
    b, conn = setup
    b.add("X", ref="other:X")
    b.rows["s3"]["blocked_by"].append("X")
    _milestones(fake, {"M1": ["s1", "s2"], "M2": ["s3"]})
    assert mu.reconcile(b, NAME, conn=conn)["errors"]        # X blocks the close
    b.rows["X"]["status"] = "closed"
    out = mu.reconcile(b, NAME, conn=conn)
    assert out["errors"] == [] and out["moved"][0]["resumed"] is True
    assert b.rows["s3"]["status"] == "closed"
    assert sum(t.startswith("SCOPE LEFT MILESTONE s3 ") for t in b.rows["E"]["comments"]) == 1


def test_revert_puts_the_removed_prerequisites_back(fake, setup):
    b, conn = setup
    b.rows["s3"]["blocked_by"].append("s1")
    _move_to_m2(fake, action="act-c")
    _milestones(fake, {"M1": ["s1", "s2"], "M2": ["s3"]})
    fake.on("POST", "/api/scheduler/actions/act-c/revert", (200, {"ok": True, "action_id": "act-v"}))
    mu.act(b, NAME, "move-after", "s3", after=["fx"], milestone_arg="M2", reason="r",
           conn=conn, caller="c", approved_by="u")
    assert "s1" not in b.rows["s3"]["blocked_by"]
    mu.revert(b, NAME, "act-c", reason="r", conn=conn, caller="c", approved_by="u")
    assert b.rows["s3"]["status"] == "open" and "s1" in b.rows["s3"]["blocked_by"]


def test_reconcile_back_puts_them_back_once(fake, setup):
    b, conn = setup
    b.rows["s3"]["blocked_by"].append("s1")
    _milestones(fake, {"M1": ["s1", "s2"], "M2": ["s3"]})
    mu.reconcile(b, NAME, conn=conn)
    _milestones(fake, {"M1": ["s1", "s2", "s3"], "M2": []})
    mu.reconcile(b, NAME, conn=conn)
    assert b.rows["s3"]["status"] == "open" and b.rows["s3"]["blocked_by"] == ["s1"]
    # moved again and back again: the spent line is not read twice
    _milestones(fake, {"M1": ["s1", "s2"], "M2": ["s3"]})
    mu.reconcile(b, NAME, conn=conn)
    _milestones(fake, {"M1": ["s1", "s2", "s3"], "M2": []})
    mu.reconcile(b, NAME, conn=conn)
    assert b.rows["s3"]["blocked_by"] == ["s1"]
    assert mu._removed_blocks(b, "s3") == []


def test_the_dry_run_predicts_the_unassign_a_held_scope_refuses(fake, setup):
    # zgrbz's root cause, second half: bd refuses another actor's unassign of
    # an issue a worker holds in_progress. The dry run said errors: [].
    b, conn = setup
    b.rows["s3"]["assignee"] = "w1"
    b.rows["s3"]["status"] = "in_progress"

    def held(iid, *args):
        if iid == "s3" and "--assignee" in args:
            raise milestone.MilestoneError(
                'claunch beads update failed: cannot reassign s3: held by "w1" (in_progress)')
        return Board.update(b, iid, *args)
    b.update = held
    _milestones(fake, {"M1": ["s1", "s2"], "M2": ["s3"]})
    dry = mu.reconcile(b, NAME, conn=conn, dry_run=True)
    assert writes(b) == []
    assert [(e["scope"], e["predicted"]) for e in dry["errors"]] == [("s3", True)]
    assert "in_progress held by w1" in dry["errors"][0]["error"]
    out = mu.reconcile(b, NAME, conn=conn)
    assert [e["scope"] for e in out["errors"]] == ["s3"]
    assert out["errors"][0]["pending"][0] == "update s3 --assignee ''"
    assert b.rows["s3"]["status"] == "in_progress"


def test_an_open_assigned_scope_is_not_predicted_to_fail(fake, setup):
    # open (not in_progress): the unassign goes through, nothing to predict
    b, conn = setup
    b.rows["s3"]["assignee"] = "w1"
    _milestones(fake, {"M1": ["s1", "s2"], "M2": ["s3"]})
    assert mu.reconcile(b, NAME, conn=conn, dry_run=True)["errors"] == []
    assert mu.reconcile(b, NAME, conn=conn)["errors"] == []
