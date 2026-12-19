"""The clerk's check records as the scheduler reads them (claunch-bf53p).

The gds6 side is CONTRACT clerk-check-results v2 (gds6-o6zf.4): one recorded
verdict per scope with the plan revision and design ref it covers, plus the
live flag count. Here the records are read over one GET pair and classified
for three uses -- the assignment gate, redesign staleness and the one-pass
card -- and never written, and the clerk session is never messaged: a server
that does not answer is GDS6 UNREACHABLE, not a scope failure.

Nothing here reaches a real gds6: ``_read_clerk`` is replaced per test.
"""
from __future__ import annotations

import io
import json
import time

import pytest

from claude_launcher import milestone, planner_http
from test_milestone import NAME, milestone_board


# --------------------------------------------------------------------------- #
# the two reads
# --------------------------------------------------------------------------- #

def _fresh(stamp=None):
    """An ISO time ``stamp`` seconds before now (the card's 24h line reads it)."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - (stamp or 0)))


def _row(frame, **over):
    row = {"frame_id": frame, "subject_kind": "scope", "subject_id": frame,
           "state": "pass", "verdict": "pass", "plan_revision": 2,
           "design_ref": "run-1/design-1", "current_design_ref": "run-1/design-1",
           "open_flags": 0, "open_flags_now": 0, "fail_lines": [], "held_lines": [],
           "checked_at": _fresh(60), "checked_by": "clerk-w-h-g3"}
    row.update(over)
    return row


def _results(rows, plan_revision=2):
    return {"state": "ok", "error": "",
            "body": {"ok": True, "milestone": "M1", "plan_revision": plan_revision,
                     "scopes": list(rows)}}


def _session(generation=3, state="active", held=False, paused=False, row=True):
    return {"state": "ok", "error": "", "body": {
        "ok": True,
        "row": ({"session": "clerk-w-h-g3", "generation": generation,
                 "state": state, "daemon": "default"} if row else None),
        "live": ({"status": "running", "held": held, "paused": paused} if row else None),
        "error": None}}


def _pending(harvest=(), recheck=(), blocked=()):
    """A ``/api/clerk/pending`` answer in the shape read off shelter-zero M1
    on 2026-12-09: frame ids as strings, ``blocked`` as {frame_id, error}."""
    return {"state": "ok", "error": "", "body": {
        "ok": True, "milestone": "M1", "consults": 0, "harvest": list(harvest),
        "recheck": list(recheck), "blocked": [{"frame_id": f, "error": e} for f, e in blocked],
        "next": {"type": "harvest", "scope": harvest[0]} if harvest else None,
        "work": bool(harvest or recheck)}}


def _serve(monkeypatch, rows, *, plan_revision=2, session=None, results=None, pending=None):
    """Point every read at these records for the rest of the test. Without
    ``pending`` the queue read is absent, as a reader before claunch-rlta1."""
    answer = results if results is not None else _results(rows, plan_revision)

    def read(planner):
        got = {"results": answer, "session": session if session is not None else _session()}
        if pending is not None:
            got["pending"] = pending
        return got
    monkeypatch.setattr(milestone, "_read_clerk", read)


def _board(scopes=("s1",)):
    return milestone_board(scopes=scopes)


# --------------------------------------------------------------------------- #
# the read path: the two paths, GET only
# --------------------------------------------------------------------------- #

class _Seen:
    def __init__(self, body):
        self.body = body
        self.reqs = []

    def __call__(self, req, timeout):
        self.reqs.append(req)

        class R(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        return R(json.dumps(self.body).encode())


def test_the_three_clerk_paths_are_the_only_new_ones_and_are_get():
    for path in (planner_http.CLERK_RESULTS_PATH, planner_http.CLERK_SESSION_PATH,
                 planner_http.CLERK_PENDING_PATH):
        assert any(p.match(path) for p in planner_http.ENDPOINTS)
        for off in (path + "/x", path + "x", "/api/clerk/check", "/api/clerk/consult"):
            assert not any(p.match(off) for p in planner_http.ENDPOINTS), off
    seen = _Seen({"ok": True, "milestone": "M1", "plan_revision": 1, "scopes": []})
    planner_http.get("http://gds6.invalid", "w", planner_http.CLERK_RESULTS_PATH,
                     {"milestone": "M1"}, opener=seen)
    assert seen.reqs[0].get_method() == "GET"
    assert "milestone=M1" in seen.reqs[0].full_url


def test_an_answer_of_another_shape_is_refused_not_read_as_a_pass(monkeypatch):
    planner = {"kind": "gds6", "server": "http://gds6.invalid", "workspace": "w", "milestone": "M1"}
    seen = _Seen({"ok": True, "milestone": "M1", "plan_revision": 1})   # no scopes
    got = planner_http.clerk_check_results(planner, opener=seen, ttl=0)
    assert got["state"] == "refused"
    planner_http.clerk_reset()


def test_the_queue_is_read_in_the_shape_the_server_answers():
    planner = {"kind": "gds6", "server": "http://gds6.invalid", "workspace": "w", "milestone": "M1"}
    seen = _Seen(_pending(harvest=["frame.a"], recheck=["frame.b"])["body"])
    got = planner_http.clerk_pending(planner, opener=seen, ttl=0)
    assert got["state"] == "ok" and got["body"]["harvest"] == ["frame.a"]
    assert seen.reqs[0].get_method() == "GET"
    assert seen.reqs[0].full_url.endswith("/api/clerk/pending?milestone=M1")
    planner_http.clerk_reset()
    seen = _Seen({"ok": True, "harvest": "frame.a"})            # not a list
    assert planner_http.clerk_pending(planner, opener=seen, ttl=0)["state"] == "refused"
    planner_http.clerk_reset()


# --------------------------------------------------------------------------- #
# the classification
# --------------------------------------------------------------------------- #

def _ck(monkeypatch, rows, **kw):
    _serve(monkeypatch, rows, **kw)
    return milestone.clerk_checks(_board(), NAME)


def test_the_five_wait_kinds_and_pass(monkeypatch):
    rows = [
        _row("s1", state="pass", open_flags_now=1),                      # live flags
        _row("s2", state="check_pending", verdict="pass_held", held_lines=["artifact_unprocessed"]),
        _row("s3", state="check_pending", verdict=None, checked_at=None,
             plan_revision=None, design_ref=None),                       # never checked
    ]
    ck = _ck(monkeypatch, rows)
    assert ck["state"] == "ok" and ck["plan_revision"] == 2
    assert ck["scopes"]["s1"]["kind"] == milestone.CLERK_OPEN_FLAGS_NOW
    assert ck["scopes"]["s2"]["kind"] == milestone.CLERK_HELD
    assert ck["scopes"]["s3"]["kind"] == milestone.CLERK_NEVER_CHECKED
    assert all(ck["scopes"][f]["wait"] for f in ("s1", "s2", "s3"))


def test_the_plan_revision_makes_a_record_stale(monkeypatch):
    ck = _ck(monkeypatch, [_row("s1", plan_revision=1)], plan_revision=2)
    assert ck["scopes"]["s1"]["kind"] == milestone.CLERK_STALE


def test_the_design_ref_makes_a_record_stale(monkeypatch):
    ck = _ck(monkeypatch, [_row("s1", design_ref="run-1/design-1",
                                current_design_ref="run-2/design-9")])
    assert ck["scopes"]["s1"]["kind"] == milestone.CLERK_STALE
    assert "설계 run-1/design-1/run-2/design-9" in ck["scopes"]["s1"]["text"]


def test_the_two_meanings_of_check_pending_have_different_lines(monkeypatch):
    rows = [_row("s1", state="check_pending", verdict="pass_held",
                 held_lines=["consult_followed"]),
            _row("s2", state="check_pending", verdict=None, checked_at=None,
                 plan_revision=None, design_ref=None)]
    ck = _ck(monkeypatch, rows, session=_session(state="stopped"))
    never, held = ck["scopes"]["s2"], ck["scopes"]["s1"]
    assert "아직 한 번도 확인하지 않았다" in never["text"]
    assert "보류 줄: consult_followed" in held["text"]
    # The never-checked record waits on the clerk: its generation and state.
    assert "해제 주체: 서기 g3" in never["text"]
    assert "stopped(사람이 멈춤)" in never["text"]
    # A held record is a person's to clear (claunch-9xahu): re-design the
    # scope or have gds6 judge the existing designs. The clerk's state is not
    # named as its unlocker -- 「서기가 스스로 다시 확인한다」 beside
    # 「기다림만으로는 안 풀린다」 was the contradiction.
    assert held["unlock"] == milestone.CLERK_HELD_UNLOCK
    assert "다시 설계" in held["unlock"] and "gds6" in held["unlock"]
    assert "해제 주체: 사람" in held["text"]
    assert "서기 g3" not in held["text"]
    for word in milestone.CLERK_STATE_NEXT.values():
        assert word not in held["text"]


def test_a_held_record_never_names_the_active_clerk_as_its_unlocker(monkeypatch):
    rows = [_row("s1", state="check_pending", verdict="pass_held",
                 held_lines=["artifact_unprocessed"])]
    ck = _ck(monkeypatch, rows, session=_session())
    held = ck["scopes"]["s1"]
    assert held["kind"] == milestone.CLERK_HELD and held["wait"] is True
    assert "서기가 스스로 다시 확인한다" not in held["text"]
    assert "해제 주체: 사람" in held["text"]


def test_the_unlocker_reads_held_from_the_session(monkeypatch):
    ck = _ck(monkeypatch, [_row("s1", open_flags_now=2)], session=_session(held=True))
    assert "상태 held(쉼)" in ck["scopes"]["s1"]["text"]
    assert "깨우면 다음 확인" in ck["scopes"]["s1"]["text"]


def test_the_unlocker_reads_absent_when_no_generation_exists(monkeypatch):
    ck = _ck(monkeypatch, [_row("s1", open_flags_now=2)], session=_session(row=False))
    assert "상태 absent(세대 없음)" in ck["scopes"]["s1"]["text"]
    assert "사람이 다음 세대를 시작한다" in ck["scopes"]["s1"]["text"]


def test_a_live_read_that_is_missing_reads_unknown_not_absent(monkeypatch):
    # The row is there (a generation exists) and only the live read failed --
    # no claunch connection on that server, or the session lookup threw. The
    # card must not tell a person to start a generation that exists
    # (review of eae9e9d8d, point 1).
    live_none = {"state": "ok", "error": "", "body": {
        "ok": True,
        "row": {"session": "clerk-w-h-g3", "generation": 3, "state": "active"},
        "live": None, "error": "이 서버에는 claunch 연결이 없다"}}
    ck = _ck(monkeypatch, [_row("s1", open_flags_now=2)], session=live_none)
    item = ck["scopes"]["s1"]
    assert item["clerk_state"] == "unknown"
    assert "상태 알 수 없음" in item["text"]
    assert "상태를 읽지 못했다" in item["text"]
    assert "이 서버에는 claunch 연결이 없다" in item["text"]
    assert "다음 세대를 시작" not in item["text"]
    assert "absent" not in item["text"]


def test_the_blocker_says_the_state_was_unreadable_not_that_the_clerk_is_gone(monkeypatch):
    from claude_launcher.daemon import fleet_status
    live_none = {"state": "ok", "error": "", "body": {
        "ok": True,
        "row": {"session": "clerk-w-h-g3", "generation": 3, "state": "active"},
        "live": None, "error": "이 서버에는 claunch 연결이 없다"}}
    _serve(monkeypatch, [_row("s1", open_flags_now=1)], session=live_none)
    rows = milestone.scope_rows(_board(), NAME)
    st = milestone.state(_board(), NAME)
    blocker = fleet_status._blocker({"state": "ok"}, "w", "", rows, None, st)
    assert blocker["code"] == "clerk_wait" and blocker["turn"] == "human"
    assert "서기 상태를 읽지 못했다" in blocker["message"]
    assert "멈춰 있거나 세대가 없다" not in blocker["message"]


def test_a_wait_older_than_a_day_is_raised_to_the_person(monkeypatch):
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 25 * 3600))
    ck = _ck(monkeypatch, [_row("s1", open_flags_now=1, checked_at=old)])
    item = ck["scopes"]["s1"]
    assert item["stale_wait"] is True
    assert "24시간 넘게 재확인 없음" in item["text"]


def test_a_stale_wait_with_an_active_clerk_does_not_also_say_it_rechecks_by_itself():
    now = time.time()
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 25 * 3600))
    fresh = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3600))

    def text(checked_at, state):
        row = {"open_flags": 1, "open_flags_now": 1, "checked_at": checked_at}
        return milestone._clerk_item(milestone.CLERK_OPEN_FLAGS_NOW, row, 1,
                                     {"state": state, "generation": 71}, now=now)["text"]

    stale_active = text(old, "active")
    assert milestone.CLERK_STALE_ACTIVE_NEXT in stale_active
    assert milestone.CLERK_STATE_NEXT["active"] not in stale_active
    assert milestone.CLERK_STATE_NEXT["active"] in text(fresh, "active")
    assert milestone.CLERK_STATE_NEXT["held"] in text(old, "held")


def _live_answer(live):
    body = {"ok": True, "row": {"session": "clerk-w-h-g71", "generation": 71, "state": "active"}}
    if live is not None:
        body["live"] = live
    return {"state": "ok", "error": "", "body": body}


def test_the_session_keeps_gds6_live_idle_context_and_last_activity():
    got = milestone._clerk_session(_live_answer({"idle": True, "last_activity_at": "2026-12-19T01:02:03Z",
                                                 "context": {"tokens": 182000, "window": 200000, "ratio": 0.91}}))
    assert (got["state"], got["idle"], got["context_ratio"], got["last_activity_at"]) == \
        ("active", True, 0.91, "2026-12-19T01:02:03Z")
    old = milestone._clerk_session(_live_answer({}))
    assert (old["state"], old["idle"], old["context_ratio"], old["last_activity_at"]) == ("active", False, None, "")
    for bad in ({"idle": "yes", "context": {"ratio": True}}, {"idle": 1, "context": {"ratio": 1.5}},
                {"context": None}, {"context": {"ratio": "0.9"}}):
        got = milestone._clerk_session(_live_answer(bad))
        assert got["idle"] is False and got["context_ratio"] is None
    # gds6 contract (th-16de28 m-7ab54fb3): window and ratio may be null, and
    # so may last_activity_at -- no share, and "" (not "None")
    nulls = milestone._clerk_session(_live_answer({"idle": True, "last_activity_at": None,
                                                   "context": {"tokens": 1000, "window": None, "ratio": None}}))
    assert (nulls["idle"], nulls["context_ratio"], nulls["last_activity_at"]) == (True, None, "")
    line = milestone._clerk_item(milestone.CLERK_OPEN_FLAGS_NOW, {"open_flags_now": 1}, 1, nulls,
                                 now=time.time())["text"]
    assert "상태 동작 중(idle) — " in line and "맥락" not in line and "None" not in line
    none = milestone._clerk_session(_live_answer(None))
    assert (none["state"], none["idle"], none["context_ratio"]) == ("unknown", False, None)
    err = milestone._clerk_session({"state": "unreachable", "error": "x"})
    assert (err["idle"], err["context_ratio"], err["last_activity_at"]) == (False, None, "")


def test_the_clerk_line_names_an_idle_clerk_and_its_context_share():
    now = time.time()
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 25 * 3600))
    fresh = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3600))

    def item(checked_at, live):
        row = {"open_flags": 1, "open_flags_now": 1, "checked_at": checked_at}
        return milestone._clerk_item(milestone.CLERK_OPEN_FLAGS_NOW, row, 1,
                                     milestone._clerk_session(_live_answer(live)), now=now)

    stale_idle = item(old, {"idle": True, "context": {"ratio": 0.91}})
    assert "상태 동작 중(idle) · 맥락 91% — " + milestone.CLERK_STALE_IDLE_NEXT in stale_idle["text"]
    assert milestone.CLERK_STATE_NEXT["active"] not in stale_idle["text"]
    assert milestone.CLERK_STALE_ACTIVE_NEXT not in stale_idle["text"]
    assert (stale_idle["clerk_idle"], stale_idle["clerk_context_ratio"]) == (True, 0.91)
    fresh_idle = item(fresh, {"idle": True})
    assert "상태 동작 중(idle) — " + milestone.CLERK_STATE_NEXT["active"] in fresh_idle["text"]
    assert "맥락" not in fresh_idle["text"]
    busy = item(old, {"idle": False, "context": {"ratio": 0.4}})
    assert "상태 동작 중 · 맥락 40% — " + milestone.CLERK_STALE_ACTIVE_NEXT in busy["text"]
    # an older gds6 sends no live fields: the line is the one it was before
    for live in ({}, {"idle": False}):
        legacy = item(old, live)
        assert legacy["text"].endswith(
            "해제 주체: 서기 g71, 상태 동작 중 — " + milestone.CLERK_STALE_ACTIVE_NEXT)
        assert (legacy["clerk_idle"], legacy["clerk_context_ratio"]) == (False, None)
    held = milestone._clerk_session({"state": "ok", "body": {
        "row": {"generation": 71}, "live": {"held": True, "idle": True, "context": {"ratio": 0.5}}}})
    line = milestone._clerk_item(milestone.CLERK_OPEN_FLAGS_NOW,
                                 {"open_flags_now": 1, "checked_at": old}, 1, held, now=now)["text"]
    assert "상태 held(쉼) · 맥락 50% — " + milestone.CLERK_STATE_NEXT["held"] in line


def test_a_pass_holds_nothing(monkeypatch):
    ck = _ck(monkeypatch, [_row("s1")])
    assert ck["scopes"]["s1"]["kind"] == milestone.CLERK_PASS
    assert ck["scopes"]["s1"]["wait"] is False


# --------------------------------------------------------------------------- #
# the assignment gate
# --------------------------------------------------------------------------- #

def test_a_record_that_is_not_a_pass_leaves_ready_for_clerk_wait(monkeypatch):
    _serve(monkeypatch, [_row("s1", open_flags_now=1), _row("s2"), _row("s3")])
    st = milestone.state(_board(scopes=("s1", "s2", "s3")), NAME)
    assert st["next"] == "assign"
    assert st["ready"] == ["s2", "s3"] and st["clerk_wait"] == ["s1"]
    assert st["clerk"]["kinds"] == {"s1": milestone.CLERK_OPEN_FLAGS_NOW}
    assert "재확인 대기" in st["clerk"]["text"]["s1"]


def test_each_wait_says_why_from_the_queue(monkeypatch):
    # D2 (s6451 m-3646f70f): blocked[] -> the server's; harvest[]/recheck[] ->
    # the clerk's; neither -> stopped in the design stage.
    _serve(monkeypatch, [_row("s1", open_flags_now=1), _row("s2", plan_revision=1),
                         _row("s3", state="open_flags", verdict="reject"), _row("s4", plan_revision=1)],
           pending=_pending(harvest=["s1"], recheck=["s4"], blocked=[("s2", "frame has no design")]))
    st = milestone.state(_board(scopes=("s1", "s2", "s3", "s4")), NAME)
    assert st["clerk_wait"] == ["s1", "s2", "s3", "s4"]
    assert st["clerk"]["reasons"] == {"s1": milestone.CLERK_REASON_CLERK,
                                      "s2": milestone.CLERK_REASON_SERVER,
                                      "s3": milestone.CLERK_REASON_DESIGN,
                                      "s4": milestone.CLERK_REASON_CLERK}
    assert st["clerk"]["reason_counts"] == {"server_blocked": 1, "clerk_pending": 2,
                                            "design_stopped": 1}
    assert st["clerk"]["queue_state"] == "ok"
    assert st["clerk"]["errors"] == {"s2": "frame has no design"}
    rows = {r["id"]: r for r in milestone.scope_rows(_board(scopes=("s1", "s2", "s3", "s4")), NAME)}
    assert rows["s2"]["clerk"]["reason"] == "server_blocked"
    assert rows["s2"]["clerk"]["server_error"] == "frame has no design"


@pytest.mark.parametrize("pending", [None, {"state": "unreachable", "error": "x", "body": None},
                                     {"state": "refused", "error": "shape", "body": None}])
def test_a_queue_that_was_not_read_leaves_the_reason_unknown(monkeypatch, pending):
    _serve(monkeypatch, [_row("s1", open_flags_now=1)], pending=pending)
    st = milestone.state(_board(), NAME)
    assert st["clerk"]["reasons"] == {"s1": milestone.CLERK_REASON_UNKNOWN}


def test_a_wait_that_is_not_the_clerks_is_the_persons_on_the_card(monkeypatch):
    from claude_launcher.daemon import fleet_status
    _serve(monkeypatch, [_row("s1", state="open_flags", verdict="reject")], pending=_pending())
    rows = milestone.scope_rows(_board(), NAME)
    st = milestone.state(_board(), NAME)
    blocker = fleet_status._blocker({"state": "ok"}, "w", "", rows, None, st)
    assert blocker["code"] == "clerk_wait" and blocker["turn"] == "human"
    assert "설계 단계에서 멈춤 1" in blocker["message"]
    assert "서기 확인 대기" not in blocker["message"]
    assert blocker["reasons"] == {"design_stopped": 1}


def test_a_server_blocked_wait_names_the_servers_error(monkeypatch):
    from claude_launcher.daemon import fleet_status
    _serve(monkeypatch, [_row("s1", plan_revision=1)],
           pending=_pending(blocked=[("s1", "no design run")]))
    rows = milestone.scope_rows(_board(), NAME)
    st = milestone.state(_board(), NAME)
    blocker = fleet_status._blocker({"state": "ok"}, "w", "", rows, None, st)
    assert blocker["turn"] == "human"
    assert "서버 막힘 1" in blocker["message"] and "서버: no design run" in blocker["message"]


def test_a_queued_wait_stays_the_agents_while_the_clerk_is_up(monkeypatch):
    from claude_launcher.daemon import fleet_status
    _serve(monkeypatch, [_row("s1", open_flags_now=1)], pending=_pending(recheck=["s1"]))
    rows = milestone.scope_rows(_board(), NAME)
    st = milestone.state(_board(), NAME)
    blocker = fleet_status._blocker({"state": "ok"}, "w", "", rows, None, st)
    assert blocker["turn"] == "agent" and "서기 대기 1" in blocker["message"]


_MARK = [{"line": "artifact_unprocessed",
          "reason": "산출물 없음 — 설계 전 표식 통과(설계가 채워지면 다시 확인)"}]


def test_a_pass_before_any_design_carries_its_markers_and_still_passes(monkeypatch):
    # gds6-0qw1.9.1, read 2026-12-09 off shelter-zero M1: the key is there
    # only when a marker is; the verdict stays a pass.
    _serve(monkeypatch, [_row("s1", pass_markers=_MARK), _row("s2")])
    st = milestone.state(_board(scopes=("s1", "s2")), NAME)
    assert st["ready"] == ["s1", "s2"] and st["clerk_wait"] == [], "assignment is unchanged"
    ck = milestone.clerk_checks(_board(scopes=("s1", "s2")), NAME)
    assert ck["scopes"]["s1"]["pass_markers"] == _MARK
    assert ck["scopes"]["s1"]["text"].startswith("설계 전 통과 (판 r2) — 산출물 없음")
    assert ck["scopes"]["s2"]["pass_markers"] == [] and ck["scopes"]["s2"]["text"] == "서기 통과 (판 r2)"
    rows = {r["id"]: r for r in milestone.scope_rows(_board(scopes=("s1", "s2")), NAME)}
    assert rows["s1"]["clerk"]["pass_markers"] == _MARK and rows["s1"]["clerk"]["wait"] is False
    assert rows["s2"]["clerk"]["pass_markers"] == []


def test_malformed_markers_are_dropped_not_read_as_a_mark(monkeypatch):
    _serve(monkeypatch, [_row("s1", pass_markers=["x", {}, {"line": "a"}, None])])
    ck = milestone.clerk_checks(_board(), NAME)
    assert ck["scopes"]["s1"]["pass_markers"] == [{"line": "a", "reason": ""}]
    assert "설계 전 통과" in ck["scopes"]["s1"]["text"] and ck["scopes"]["s1"]["text"].endswith("— a")


def test_a_clerk_wait_alone_is_wait_not_assign(monkeypatch):
    _serve(monkeypatch, [_row("s1", plan_revision=1)])   # stale
    st = milestone.state(_board(), NAME)
    assert st["next"] == "wait" and st["ready"] == [] and st["clerk_wait"] == ["s1"]


def test_assign_refuses_a_clerk_wait_with_the_card_line(monkeypatch):
    _serve(monkeypatch, [_row("s1", state="open_flags", verdict="reject",
                              fail_lines=["open_flags"])])
    with pytest.raises(milestone.MilestoneError) as excinfo:
        milestone.assign(_board(), NAME, "s1", "w1")
    assert "서기 확인이 통과가 아니다" in str(excinfo.value)
    assert "실패 줄: open_flags" in str(excinfo.value)


def test_a_scope_with_no_frame_is_not_gated(monkeypatch):
    b = _board()
    b.rows["s1"]["external_ref"] = "direct"
    _serve(monkeypatch, [_row("s1", open_flags_now=3)])
    st = milestone.state(b, NAME)
    assert st["clerk_wait"] == [] and st["ready"] == ["s1"]


def test_a_framed_scope_with_no_row_waits_as_no_record(monkeypatch):
    # The answer is readable and carries s1's row only: a record that is not
    # there is not a pass, so s2 waits on its own card instead of being
    # assigned without a trace (review of eae9e9d8d, point 2).
    _serve(monkeypatch, [_row("s1")])
    b = _board(scopes=("s1", "s2"))
    st = milestone.state(b, NAME)
    assert st["ready"] == ["s1"] and st["clerk_wait"] == ["s2"]
    assert st["clerk"]["kinds"] == {"s2": milestone.CLERK_NO_RECORD}
    assert milestone.CLERK_NO_RECORD in milestone.CLERK_WAITS
    rows = {r["id"]: r for r in milestone.scope_rows(b, NAME)}
    assert "서기 기록 없음" in rows["s2"]["clerk"]["text"]
    assert "이 범위의 줄을 내지 않았다" in rows["s2"]["clerk"]["text"]
    with pytest.raises(milestone.MilestoneError) as excinfo:
        milestone.assign(b, NAME, "s2", "w1")
    assert "서기 확인이 통과가 아니다" in str(excinfo.value)


# --------------------------------------------------------------------------- #
# the server that does not answer
# --------------------------------------------------------------------------- #

def test_unreachable_holds_nothing_and_the_assignment_says_unchecked(monkeypatch):
    _serve(monkeypatch, [], results={"state": "unreachable", "error": "응답 없음", "body": None})
    b = _board()
    st = milestone.state(b, NAME)
    assert st["next"] == "assign" and st["ready"] == ["s1"]
    assert st["clerk"]["unread"] is True and st["clerk"]["state"] == "unreachable"
    out = milestone.assign(b, NAME, "s1", "w1")
    assert out["clerk_unchecked"] is True
    assert any(t.startswith(milestone.CLERK_UNCHECKED) for t in b.rows["s1"]["comments"])
    # It is not a scope failure: no counted failure, not deferred.
    assert b.rows["s1"]["status"] == "open"
    assert milestone.failures(b, "s1")["unreachable"] == 0
    rows = {r["id"]: r for r in milestone.scope_rows(b, NAME)}
    assert rows["s1"]["clerk"]["unchecked"] is True
    assert rows["s1"]["clerk"]["text"].startswith("확인 못 한 채 배정됨")


def test_the_fleet_blocker_names_the_clerk_wait_and_its_unlocker(monkeypatch):
    from claude_launcher.daemon import fleet_status
    _serve(monkeypatch, [_row("s1", open_flags_now=1)])
    rows = milestone.scope_rows(_board(), NAME)
    st = milestone.state(_board(), NAME)
    blocker = fleet_status._blocker({"state": "ok"}, "w", "", rows, None, st)
    assert blocker["code"] == "clerk_wait" and blocker["turn"] == "agent"
    assert "s1(open_flags_now)" in blocker["message"]


def test_the_blocker_turns_to_the_person_after_a_day(monkeypatch):
    from claude_launcher.daemon import fleet_status
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 25 * 3600))
    _serve(monkeypatch, [_row("s1", open_flags_now=1, checked_at=old)])
    rows = milestone.scope_rows(_board(), NAME)
    st = milestone.state(_board(), NAME)
    blocker = fleet_status._blocker({"state": "ok"}, "w", "", rows, None, st)
    assert blocker["code"] == "clerk_wait" and blocker["turn"] == "human"
    assert "하루 넘게" in blocker["message"]


def test_the_blocker_is_the_persons_when_the_clerk_cannot_record_again(monkeypatch):
    from claude_launcher.daemon import fleet_status
    _serve(monkeypatch, [_row("s1", open_flags_now=1)], session=_session(state="stopped"))
    rows = milestone.scope_rows(_board(), NAME)
    st = milestone.state(_board(), NAME)
    blocker = fleet_status._blocker({"state": "ok"}, "w", "", rows, None, st)
    assert blocker["code"] == "clerk_wait" and blocker["turn"] == "human"
    assert "멈춰 있거나 세대가 없다" in blocker["message"]


# --------------------------------------------------------------------------- #
# the one-pass card
# --------------------------------------------------------------------------- #

def test_the_one_pass_record_carries_the_clerk_summary(monkeypatch):
    b = milestone_board()
    for sid in ("s1", "s2", "s3"):
        b.rows[sid]["status"] = "closed"
    b.rows["check"]["blocked_by"] = []
    _serve(monkeypatch, [_row("s1"), _row("s2", plan_revision=1), _row("s3", open_flags_now=1)])
    step = milestone.check_request(
        b, NAME, read_heads=lambda planner, mode: {"integration_head": "a" * 40,
                                                   "master_head": "b" * 40, "error": ""})
    assert step is not None and step["state"] == "not-requested"
    frames = {row["frame"]: row["kind"] for row in step["clerk"]["scopes"]}
    assert frames == {"s1": milestone.CLERK_PASS, "s2": milestone.CLERK_STALE,
                      "s3": milestone.CLERK_OPEN_FLAGS_NOW}
    assert step["clerk"]["plan_revision"] == 2
    assert step["clerk"]["session"]["generation"] == 3
