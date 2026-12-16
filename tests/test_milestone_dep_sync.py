"""``claunch milestone dep sync`` -- the board's prerequisites against gds6's
for a whole milestone, judged at once and recorded with ``--apply``
(claunch-6dyse).

sz-m1 (2026-12-16): scopes sched assigned stopped one after another on
PREREQ MISMATCH before their design, and each was fixed by hand with ``dep
add``. A fake board and a fake gds6 answer here; gds6's prerequisites read
(``_read_preds``) is replaced per test and follows the move-after writes the
fake took, as gds6 would. Nothing reaches a real planner.
"""
from __future__ import annotations

import argparse
import json

import pytest

from claude_launcher import cli_milestone, milestone, milestone_dep_sync as ds, milestone_unlock as mu
from test_milestone import NAME
from test_milestone_unlock import fake, posts, scope_answer, setup, writes  # noqa: F401

MOVE = "/api/scheduler/scopes/{}/move-after"
EXT = "/api/scheduler/scopes/{}/external-pred"


def _refuse(status, code, **extra):
    return (status, {"ok": False, "error": f"refused {code}", "code": code, **extra})


def _move(frame, before, after, *, action="act-1", broken=()):
    out = scope_answer("move_after", frame, action=action)
    out["before"]["position"], out["after"]["position"] = before, after
    out["order_broken"] = [{"frame": f, "milestone": "M1", "order_broken": True} for f in broken]
    return out


def _gds6(monkeypatch, fake, *, order=("s1", "s2", "s3"), preds=None, state="ok"):
    """gds6's ``?preds=1`` answer: ``preds`` per frame, plus every frame a
    real (not dry) move-after the fake took added as a manual prerequisite."""
    calls = []

    def read(planner):
        calls.append(planner)
        if state != "ok":
            return {"state": state, "error": "no answer", "body": None}
        got = {f: list((preds or {}).get(f, [])) for f in order}
        for _m, path, body in fake.seen:
            if path.endswith("/move-after") and body and not body.get("dry_run"):
                frame = path.split("/")[-2]
                got.setdefault(frame, []).extend(body["after"])
        scopes = [{"frame_id": f, "milestone": "M1", "position": i, "after": [],
                   "order_broken": False,
                   "preds": [{"frame": p, "milestone": "M1", "kind": "manual"}
                             for p in dict.fromkeys(got.get(f, []))]}
                  for i, f in enumerate(order)]
        return {"state": "ok", "error": "",
                "body": {"ok": True, "milestones": [{"milestone": "M1", "spec_name": NAME,
                                                     "scopes": scopes}]}}
    monkeypatch.setattr(milestone, "_read_preds", read)
    return calls


def _real_posts(fake):
    return [(p, b) for p, b in posts(fake) if not b.get("dry_run")]


def _judge(b, conn, **kw):
    return ds.judge(b, NAME, conn=conn, caller="c", **kw)


def _apply(b, conn, expect, **kw):
    seen = []
    out = ds.apply(b, NAME, conn=conn, caller="c", reason="sz-m1 선행 맞추기", expect=expect,
                   emit=seen.append, **kw)
    return out, seen


def _diff_board(b):
    """s3 waits on s1 on the board, gds6 has no prerequisite for it."""
    b.rows["s3"]["blocked_by"] = ["s1"]
    return b


# --------------------------------------------------------------------------- #
# the judgement
# --------------------------------------------------------------------------- #

def test_no_difference_sends_nothing_and_exits_0(fake, setup, monkeypatch):
    b, conn = setup
    b.rows["s3"]["blocked_by"] = ["s1"]
    _gds6(monkeypatch, fake, preds={"s3": ["s1"]})
    j = _judge(b, conn)
    assert [r["missing"] for r in j["rows"]] == [[], [], []]
    assert posts(fake) == [] and writes(b) == []
    assert ds.judge_exit(j) == ds.EXIT_OK


def test_a_board_only_prerequisite_is_listed_with_gds6s_dry_run_position(fake, setup, monkeypatch):
    b, conn = _diff_board(setup[0]), setup[1]
    _gds6(monkeypatch, fake)
    fake.on("POST", MOVE.format("s3"), (200, _move("s3", 2, 4)))
    j = _judge(b, conn)
    row = next(r for r in j["rows"] if r["scope"] == "s3")
    assert row["missing"] == [{"issue": "s1", "frame": "s1", "how": "move-after", "state": "open"}]
    assert row["position"]["before"] == 2 and row["position"]["dry_after"] == 4
    assert row["position"]["back"] == 2 and not row["position"]["pulled_forward"]
    assert row["target"] and row["open_run"] is False and row["preview"] == "ok"
    assert ds.judge_exit(j) == ds.EXIT_DIFF
    text = ds.judge_text(j)
    assert "s3  2→4" in text and "뒤로 2칸" in text and "--expect " + j["digest"] in text


def test_the_judgement_sends_dry_runs_only_and_writes_no_board(fake, setup, monkeypatch):
    # The condition of the sz-m1 run (s1433 msg-cd64bbf886de 5): no POST
    # but a dry run, each with a fresh request id, and nothing on the board.
    b, conn = _diff_board(setup[0]), setup[1]
    b.add("t48", parent="E", labels=[milestone.LABEL_DIRECT], ref=None)
    b.rows["s2"]["blocked_by"] = ["t48"]
    _gds6(monkeypatch, fake)
    fake.on("POST", MOVE.format("s3"), (200, _move("s3", 2, 4)))
    fake.on("POST", EXT.format("s2"), (200, {"ok": True, "dry_run": True}))
    _judge(b, conn)
    _judge(b, conn)
    sent = posts(fake)
    assert len(sent) == 4 and all(body["dry_run"] is True for _p, body in sent)
    assert len({body["request_id"] for _p, body in sent}) == 4
    assert writes(b) == []


def test_a_frameless_prerequisite_goes_the_external_way_and_a_closed_one_is_merged(
        fake, setup, monkeypatch):
    b, conn = setup
    for iid, status in (("t48", "closed"), ("t49", "open"), ("t50", "open")):
        b.add(iid, parent="E", labels=[milestone.LABEL_DIRECT], ref=None, status=status)
    b.rows["s3"]["blocked_by"] = ["t48", "t49", "t50"]
    _gds6(monkeypatch, fake)
    fake.on("POST", EXT.format("s3"),
            (200, {"ok": True}),                                     # t48: gds6 has none
            (200, {"ok": True, "previous": {"state": "open"}}),      # t49: the same state
            (200, {"ok": True, "previous": {"state": "merged"}}))    # t50: another state
    row = next(r for r in _judge(b, conn)["rows"] if r["scope"] == "s3")
    assert row["missing"] == [
        {"issue": "t48", "frame": "", "how": "external", "state": "merged"},
        {"issue": "t50", "frame": "", "how": "external", "state": "open", "previous": "merged"}]
    assert [b2["state"] for _p, b2 in posts(fake)] == ["merged", "open", "open"]
    assert row["position"] is None and row["target"]


def test_a_framless_scope_of_the_milestone_is_reported_apart(fake, setup, monkeypatch):
    b, conn = setup
    b.add("lost", parent="E", ref=None)          # a planner scope that lost its frame
    b.rows["s3"]["blocked_by"] = ["lost"]
    _gds6(monkeypatch, fake)
    j = _judge(b, conn)
    row = next(r for r in j["rows"] if r["scope"] == "s3")
    assert row["frameless"] == ["lost"] and row["missing"] == [] and posts(fake) == []
    assert "frame을 못 찾은 선행" in ds.judge_text(j)


def test_a_gds6_only_prerequisite_is_reported_and_never_written(fake, setup, monkeypatch):
    b, conn = setup
    _gds6(monkeypatch, fake, preds={"s3": ["s2"]})
    j = _judge(b, conn)
    row = next(r for r in j["rows"] if r["scope"] == "s3")
    assert row["gds6_only"] == [{"frame": "s2", "issue": "s2"}] and row["missing"] == []
    assert not row["target"] and posts(fake) == []
    out, seen = _apply(b, conn, j["digest"])
    assert out["exit"] == ds.EXIT_OK and seen == [] and posts(fake) == [] and writes(b) == []


def test_an_open_run_is_shown_and_left_out_of_the_targets(fake, setup, monkeypatch):
    b, conn = _diff_board(setup[0]), setup[1]
    _gds6(monkeypatch, fake)
    fake.on("POST", MOVE.format("s3"), _refuse(409, "open_runs", open_runs=[{"run_id": "run.e1"}]))
    j = _judge(b, conn)
    row = next(r for r in j["rows"] if r["scope"] == "s3")
    assert row["open_run"] is True and row["open_runs"] == ["run.e1"]
    assert row["preview"] == "pending" and not row["target"] and row["not_target"] == "open_run"
    assert "run.e1(409 보류 예상)" in ds.judge_text(j)


def test_an_unreachable_gds6_read_makes_every_scope_cannot_tell(fake, setup, monkeypatch):
    b, conn = _diff_board(setup[0]), setup[1]
    _gds6(monkeypatch, fake, state="unreachable")
    j = _judge(b, conn)
    assert all(r["cannot_tell"]["state"] == "unreachable" for r in j["rows"])
    assert len(j["rows"]) == 3 and ds.judge_exit(j) == ds.EXIT_UNREACHABLE
    assert posts(fake) == []
    out, _seen = _apply(b, conn, j["digest"])
    assert out["exit"] == ds.EXIT_UNREACHABLE and posts(fake) == [] and writes(b) == []


def test_a_scope_that_cannot_be_compared_stays_in_the_list(fake, setup, monkeypatch):
    b, conn = setup
    _gds6(monkeypatch, fake)
    real = milestone._read_preds

    def read(planner):
        got = real(planner)
        got["body"]["milestones"][0]["scopes"][1].pop("order_broken")   # s2: gds6 sends none
        return got
    monkeypatch.setattr(milestone, "_read_preds", read)
    j = _judge(b, conn)
    assert [r["scope"] for r in j["rows"]] == ["s1", "s2", "s3"]
    assert j["rows"][1]["cannot_tell"]["state"] == "unknown"
    assert ds.judge_exit(j) == ds.EXIT_CANNOT_TELL and "판정 불가:" in ds.judge_text(j)


def test_scope_filters_the_judgement_and_an_unknown_one_is_usage(fake, setup, monkeypatch):
    b, conn = setup
    _gds6(monkeypatch, fake)
    assert [r["scope"] for r in _judge(b, conn, scopes=["s3", "s1"])["rows"]] == ["s1", "s3"]
    with pytest.raises(ds.Usage, match="nope"):
        _judge(b, conn, scopes=["nope"])


def test_the_summary_counts_ready_scopes_a_design_would_hold(fake, setup, monkeypatch):
    # sched's number (th-10f471 m-9f610382): of the scopes `milestone ready`
    # answers, how many would stop on PREREQ MISMATCH if assigned now.
    b, conn = setup
    b.rows["s1"]["status"] = "closed"
    b.rows["s3"]["blocked_by"] = ["s1"]          # ready (s1 closed), gds6 lacks s1
    b.rows["s2"]["blocked_by"] = ["s1"]          # ready, gds6 has it
    _gds6(monkeypatch, fake, preds={"s2": ["s1"]})
    fake.on("POST", MOVE.format("s3"), (200, _move("s3", 2, 3)))
    ready = [r["id"] for r in milestone.ready(b, NAME)]
    j = _judge(b, conn)
    assert sorted(ready) == ["s2", "s3"]
    assert j["summary"]["ready"] == 2 and j["summary"]["ready_held"] == 1
    assert ds.summary_line(j).startswith("ready 2건 중 1건이 선행 불일치")
    row = next(r for r in j["rows"] if r["scope"] == "s3")
    assert row["missing"][0]["state"] == "merged"


def test_a_held_scope_is_left_out_of_the_ready_count_even_when_ready_answers_it(
        fake, setup, monkeypatch):
    # sz-m1 bw7: `milestone ready` answers a scope with the hold label
    # (claunch-stq9c); the summary counts only what sched would assign.
    b, conn = setup
    b.rows["s1"]["status"] = "closed"
    b.rows["s3"]["blocked_by"] = ["s1"]          # gds6 lacks s1 for both
    b.rows["s2"]["blocked_by"] = ["s1"]
    b.rows["s2"]["labels"].append(milestone.LABEL_HOLD)
    _gds6(monkeypatch, fake)
    fake.on("POST", MOVE.format("s3"), (200, _move("s3", 2, 3)))
    fake.on("POST", MOVE.format("s2"), (200, _move("s2", 1, 3)))
    assert sorted(r["id"] for r in milestone.ready(b, NAME)) == ["s2", "s3"]
    j = _judge(b, conn)
    rows = {r["scope"]: r for r in j["rows"]}
    assert rows["s2"]["board_state"] == "held" and rows["s2"]["design_held"]
    assert not rows["s2"]["ready"] and rows["s3"]["ready"]
    assert (j["summary"]["ready"], j["summary"]["ready_held"]) == (1, 1)


def test_moves_forward_to_the_end_and_back_are_counted_apart(fake, setup, monkeypatch):
    b, conn = setup
    order = ("s1", "s2", "s3", "s4", "s5")
    b.add("s4", parent="E", ref=f"spec:{NAME}:s4")
    b.add("s5", parent="E", ref=f"spec:{NAME}:s5")
    b.add("x9", parent=None, ref="spec:other:x9")     # a frame in no milestone order here
    b.rows["s1"]["blocked_by"] = ["s4"]               # back: 0 → 4
    b.rows["s5"]["blocked_by"] = ["s2"]               # forward: 4 → 2
    b.rows["s3"]["blocked_by"] = ["x9"]               # to the end
    _gds6(monkeypatch, fake, order=order)
    fake.on("POST", MOVE.format("s1"), (200, _move("s1", 0, 4, broken=["s2"])))
    fake.on("POST", MOVE.format("s5"), (200, _move("s5", 4, 2)))
    fake.on("POST", MOVE.format("s3"), (200, _move("s3", 2, 4)))
    j = _judge(b, conn)
    s = j["summary"]
    assert (s["pulled_forward"], s["to_end"], s["moved_back"]) == (1, 1, 1)
    assert s["order_broken"] == 1
    pos = {r["scope"]: r["position"] for r in j["rows"] if r["position"]}
    assert pos["s5"]["pulled_forward"] and pos["s3"]["to_end"] and pos["s1"]["back"] == 4
    # The prediction, in gds6's order, each record after the ones before it:
    # s1 goes right after s4 (s4 is index 2 of [s2 s3 s4 s5] → 3); s3 has no
    # prerequisite in the order and stays at 1; s5 is already after s2 and
    # stays at 4 (the max rule). gds6's own dry-run answers stay as they were.
    assert (pos["s1"]["predicted"], pos["s3"]["predicted"], pos["s5"]["predicted"]) == (3, 1, 4)
    assert pos["s1"]["dry_after"] == 4
    text = ds.judge_text(j)
    assert "앞으로 당겨짐" in text and "마일스톤 끝으로 밀림" in text and "뒤로 4칸" in text


def test_the_digest_follows_what_would_be_written_only():
    row = {"scope": "s3", "frame": "s3", "target": True,
           "missing": [{"issue": "s1", "frame": "s1", "how": "move-after", "state": "open"}]}
    other = {**row, "scope": "s2", "target": False}
    assert ds.digest([row]) == ds.digest([row, other])
    assert ds.digest([row]) == ds.digest([{**row, "position": {"before": 9}}])
    assert ds.digest([row]) != ds.digest([{**row, "missing": [{**row["missing"][0],
                                                                "issue": "s2"}]}])


def test_the_request_id_follows_the_scope_and_its_prerequisites():
    a = [{"issue": "s1", "frame": "s1", "how": "move-after"}]
    b = [{"issue": "s2", "frame": "s2", "how": "move-after"}]
    assert ds.request_id("c", "s3", a) == ds.request_id("c", "s3", list(a))
    assert ds.request_id("c", "s3", a) != ds.request_id("c", "s3", b)
    assert ds.request_id("c", "s3", a) != ds.request_id("c", "s4", a)
    assert ds.request_id("c", "s3", a + b) == ds.request_id("c", "s3", b + a)


# --------------------------------------------------------------------------- #
# --apply
# --------------------------------------------------------------------------- #

def test_apply_records_the_list_and_a_new_judgement_is_empty(fake, setup, monkeypatch):
    b, conn = _diff_board(setup[0]), setup[1]
    _gds6(monkeypatch, fake)
    fake.on("POST", MOVE.format("s3"), (200, _move("s3", 2, 2)))
    j = _judge(b, conn)
    out, seen = _apply(b, conn, j["digest"])
    assert out["exit"] == ds.EXIT_OK and out["recorded"] == ["s3"]
    real = _real_posts(fake)
    assert len(real) == 1 and real[0][1]["after"] == ["s1"]
    assert real[0][1]["request_id"] == ds.request_id("c", "s3", j["rows"][2]["missing"])
    assert seen[0]["result"] == "recorded"
    assert any(c.startswith(mu.ACTION) for c in b.rows["s3"]["comments"])
    assert [r["missing"] for r in _judge(b, conn)["rows"]] == [[], [], []]


def test_a_second_apply_of_the_same_list_writes_nothing(fake, setup, monkeypatch):
    b, conn = _diff_board(setup[0]), setup[1]
    _gds6(monkeypatch, fake)
    fake.on("POST", MOVE.format("s3"), (200, _move("s3", 2, 2)))
    digest = _judge(b, conn)["digest"]
    _apply(b, conn, digest)
    n_posts, n_writes = len(_real_posts(fake)), len(writes(b))
    out, seen = _apply(b, conn, digest)
    # gds6 has the prerequisite now: the judgement differs, nothing is written
    assert out["exit"] == ds.EXIT_DIGEST_MISMATCH
    assert len(_real_posts(fake)) == n_posts and len(writes(b)) == n_writes and seen == []
    # and the new (empty) judgement applied writes nothing either
    out, seen = _apply(b, conn, _judge(b, conn)["digest"])
    assert out["exit"] == ds.EXIT_OK and seen == []
    assert len(_real_posts(fake)) == n_posts and len(writes(b)) == n_writes


def test_a_digest_that_differs_writes_nothing(fake, setup, monkeypatch):
    b, conn = _diff_board(setup[0]), setup[1]
    _gds6(monkeypatch, fake)
    fake.on("POST", MOVE.format("s3"), (200, _move("s3", 2, 2)))
    out, seen = _apply(b, conn, "0" * 16)
    assert out["result"] == "digest_mismatch" and out["exit"] == ds.EXIT_DIGEST_MISMATCH
    assert _real_posts(fake) == [] and writes(b) == [] and seen == []


def test_an_active_scope_is_not_touched(fake, setup, monkeypatch):
    b, conn = _diff_board(setup[0]), setup[1]
    b.rows["s3"]["assignee"] = "sz-worker-1"
    _gds6(monkeypatch, fake)
    fake.on("POST", MOVE.format("s3"), (200, _move("s3", 2, 4)))
    j = _judge(b, conn)
    row = j["rows"][2]
    assert row["board_state"] == "active" and row["not_target"] == "board:active"
    out, seen = _apply(b, conn, j["digest"])
    assert out["exit"] == ds.EXIT_OK and _real_posts(fake) == []
    assert seen[0]["result"] == "not_target" and writes(b) == []


def test_a_scope_gds6_would_pull_forward_is_skipped(fake, setup, monkeypatch):
    b, conn = _diff_board(setup[0]), setup[1]
    _gds6(monkeypatch, fake)
    fake.on("POST", MOVE.format("s3"), (200, _move("s3", 2, 1)))
    j = _judge(b, conn)
    out, seen = _apply(b, conn, j["digest"])
    assert seen[0]["result"] == "pulled_forward" and out["exit"] == ds.EXIT_NONE_RECORDED
    assert _real_posts(fake) == [] and writes(b) == []
    assert out["skipped"][0]["code"] == "pulled_forward"


@pytest.mark.parametrize("answer, result", [
    (_refuse(409, "open_runs", open_runs=["run.e1"]), "pending"),
    (_refuse(400, "cycle"), "refused"),
    (_refuse(400, "unknown_prereq"), "refused"),
    (_refuse(400, "order"), "refused"),
])
def test_a_refusal_at_record_time_skips_the_scope_and_goes_on(fake, setup, monkeypatch,
                                                              answer, result):
    # The judgement saw no refusal; gds6's answer changed by the time of the
    # record (a run opened, another record made a cycle). s2 is next.
    b, conn = _diff_board(setup[0]), setup[1]
    b.rows["s2"]["blocked_by"] = ["s1"]
    _gds6(monkeypatch, fake)
    fake.on("POST", MOVE.format("s2"), (200, _move("s2", 1, 1)))
    # the judgement's dry run, --apply's own judgement, then the record's dry run
    fake.on("POST", MOVE.format("s3"), (200, _move("s3", 2, 2)), (200, _move("s3", 2, 2)), answer)
    j = _judge(b, conn)
    out, seen = _apply(b, conn, j["digest"])
    by = {r["scope"]: r["result"] for r in seen}
    assert by == {"s2": "recorded", "s3": result}
    assert out["exit"] == ds.EXIT_PARTIAL and out["recorded"] == ["s2"]
    assert out["skipped"][0]["scope"] == "s3"
    assert [p for p, _b in _real_posts(fake)] == ["/api/scheduler/scopes/s2/move-after"]
    if result == "pending":
        assert b.rows["s3"]["comments"][-1].startswith(milestone.PREREQ_GDS6_PENDING)
    else:
        assert not any(c.startswith(mu.ACTION) for c in b.rows["s3"]["comments"])


def test_an_unreachable_gds6_at_record_time_skips_the_scope(fake, setup, monkeypatch):
    b, conn = _diff_board(setup[0]), setup[1]
    _gds6(monkeypatch, fake)
    fake.on("POST", MOVE.format("s3"), (200, _move("s3", 2, 2)))
    j = _judge(b, conn)
    from claude_launcher import planner_scheduler as ps
    from claude_launcher.planner_http import Unreachable

    class Client:
        """gds6 answers the judgement's dry runs, then stops answering."""
        external_pred = staticmethod(ps.external_pred)

        @staticmethod
        def move_after(conn, frame, after, **kw):
            if str(kw.get("request_id") or "").endswith(":judge"):
                return ps.move_after(conn, frame, after, **kw)
            raise Unreachable("no answer")
    out, seen = _apply(b, conn, j["digest"], client=Client)
    assert out["result"] == "done"
    assert seen[0]["result"] == "unreachable" and out["exit"] == ds.EXIT_NONE_RECORDED
    assert writes(b) == []


def test_each_scope_is_reported_as_soon_as_it_is_done(fake, setup, monkeypatch):
    b, conn = _diff_board(setup[0]), setup[1]
    b.rows["s2"]["blocked_by"] = ["s1"]
    _gds6(monkeypatch, fake)
    fake.on("POST", MOVE.format("s2"), (200, _move("s2", 1, 1)))
    fake.on("POST", MOVE.format("s3"), (200, _move("s3", 2, 2)))
    digest = _judge(b, conn)["digest"]
    order = []
    real = mu.record_prereqs

    def spy(*a, **k):
        order.append(("record", a[2]))
        return real(*a, **k)
    monkeypatch.setattr(mu, "record_prereqs", spy)
    ds.apply(b, NAME, conn=conn, caller="c", reason="r", expect=digest,
             emit=lambda row: order.append(("emit", row["scope"])))
    assert order == [("record", "s2"), ("emit", "s2"), ("record", "s3"), ("emit", "s3")]


def test_the_guard_leaves_dep_add_as_it_was(fake, setup):
    b, conn = setup
    path = MOVE.format("s3")
    fake.on("POST", path, (200, _move("s3", 5, 1)))
    out = mu.record_prereqs(b, NAME, "s3", ["s1"], reason="r", conn=conn, caller="c")
    assert out["gds6"] == "recorded"                 # no guard: a forward move is recorded

    def guard(dry):
        raise mu.DepRefused("no", "pulled_forward")
    b.rows["s3"]["blocked_by"] = []
    with pytest.raises(mu.DepRefused):
        mu.record_prereqs(b, NAME, "s3", ["s2"], reason="r", conn=conn, caller="c", guard=guard)
    assert b.rows["s3"]["blocked_by"] == []


# --------------------------------------------------------------------------- #
# the verb
# --------------------------------------------------------------------------- #

def _cli(b, monkeypatch, *argv):
    monkeypatch.setattr(cli_milestone, "_board", lambda args: b)
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers(dest="cmd"))
    args = p.parse_args(["milestone", "dep", "--spec", NAME, *argv])
    return args.func(args)


def test_the_verb_judges_applies_and_exits_by_outcome(fake, setup, monkeypatch, capsys):
    b, conn = _diff_board(setup[0]), setup[1]
    _gds6(monkeypatch, fake)
    fake.on("POST", MOVE.format("s3"), (200, _move("s3", 2, 2)))
    assert _cli(b, monkeypatch, "sync", "--json") == ds.EXIT_DIFF
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert [x["kind"] for x in lines] == ["scope", "scope", "scope", "summary"]
    summary = lines[-1]
    assert summary["applied"] is False and summary["missing"] == 1 and "ready_held" in summary
    assert _real_posts(fake) == []
    assert _cli(b, monkeypatch, "sync", "--apply", "--reason", "r") == ds.EXIT_USAGE
    assert _cli(b, monkeypatch, "sync", "--apply", "--expect", summary["digest"]) == ds.EXIT_USAGE
    assert _cli(b, monkeypatch, "sync", "s3") == ds.EXIT_USAGE
    capsys.readouterr()
    assert _cli(b, monkeypatch, "sync", "--apply", "--reason", "r", "--expect",
                summary["digest"]) == ds.EXIT_OK
    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith("s3: recorded") and "기록 1범위" in out
    assert _cli(b, monkeypatch, "sync") == ds.EXIT_OK


def test_dep_add_without_blockers_is_usage_and_rejects_sync_options(setup, monkeypatch):
    b, _conn = setup
    assert _cli(b, monkeypatch, "add", "s3", "--reason", "r") == 64
    assert _cli(b, monkeypatch, "add", "s3", "s1", "--reason", "r", "--apply") == 64


def test_the_exit_codes_are_none_of_the_milestone_commands_others():
    from claude_launcher import milestone_gds6, planner_http
    taken = (set(planner_http.EXIT.values()) | set(mu.EXIT.values()) | set(mu.DEP_EXIT.values())
             | set(cli_milestone.PRED_EXIT.values())
             | {milestone_gds6.EXIT_SPEC_CONFLICT, milestone_gds6.EXIT_DECISION_CONFLICT,
                milestone_gds6.EXIT_SERVER_ERROR, cli_milestone.WAIVE_REFUSED,
                milestone.EXIT_PREREQ_MISMATCH})
    new = {ds.EXIT_DIFF, ds.EXIT_CANNOT_TELL, ds.EXIT_DIGEST_MISMATCH, ds.EXIT_PARTIAL,
           ds.EXIT_NONE_RECORDED}
    assert len(new) == 5 and not new & taken
