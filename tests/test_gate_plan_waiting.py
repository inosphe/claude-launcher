"""``claunch gate plan-waiting`` (claunch-rzepk).

The workflow used to decide two things with one input: whether a run asks
for coding approval at all, and whether the plan panel still owed the user a
decision. A round whose plan held an unchosen decision went straight to the
coding-approval gate and then into work, so the person read the same plan in
two surfaces and the gate asked about a plan the panel was still waiting on.

This gate is the second question on its own: it reads the summary the plan
store already computes (``plan.summary.waiting``) and answers in the three
values a ``wait`` probe consumes:

    0  nothing waits -- go on to the gate
    1  the user still owes the plan a decision -- keep waiting
    2  could not be told (no plan, no store, an unreadable row)

What is pinned here is the one distinction the whole order hangs on:
**2 is never spelled 0**. The confirmed rule reads "cannot read it" as
"stop" (docs/plan-coding-approval.md 규칙 1), so folding 2 into 0 would let
a round walk past a plan it could not even find. The gate also must not
write: it runs every ``poll`` seconds beside the daemon's own writers while
the user reads the same row, so it opens the file read-only.

The last test reads the summary through the real store rather than a
hand-built row, so a change to what ``waiting`` counts reaches this file.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import plan_waiting as gate  # noqa: E402  (the tools/ entry, as a gate runs it)

from claude_launcher.daemon import paths  # noqa: E402
from claude_launcher.plan import store as plan_store  # noqa: E402


# --------------------------------------------------------------------------- #
# the exit codes
# --------------------------------------------------------------------------- #
def test_a_plan_with_nothing_on_the_user_is_zero():
    assert gate.verdict({"waiting": 0}) == gate.CLEAR == 0


def test_an_unchosen_decision_is_one():
    assert gate.verdict({"waiting": 1}) == gate.WAITING == 1
    assert gate.verdict({"waiting": 3}) == gate.WAITING


def test_no_plan_is_not_clear():
    """A session that cannot show its plan has not shown that the user owes
    it nothing; the workflow's rule reads an unknown value as "stop"."""
    assert gate.verdict(None) == gate.CANNOT_TELL == 2


def test_a_summary_that_is_not_a_number_is_not_clear():
    assert gate.verdict({"waiting": "many"}) == gate.CANNOT_TELL
    assert gate.verdict({}) == gate.CANNOT_TELL


# --------------------------------------------------------------------------- #
# who owes it (--all-user, claunch-az237.31): the settle closure gate asks
# whether anything left is *not* the user's, not whether the user owes anything
# --------------------------------------------------------------------------- #
def _blockers(*rows):
    return {"waiting": sum(1 for r in rows if r.get("who") == "user"),
            "blockers": list(rows)}


def test_a_plan_whose_only_blockers_are_the_users_is_clear_for_all_user():
    """The shape two real rounds had: every row left is a verify the user must
    check by hand (s7435-ae round 5, s7435-y's list), so nothing in the plan
    is the session's to finish."""
    summary = _blockers({"id": "v1", "kind": "verify", "who": "user"},
                        {"id": "v2", "kind": "verify", "who": "user"})
    assert gate.only_user_rows(summary) is True
    assert gate.verdict_all_user(summary) == gate.CLEAR
    # the plain verdict is 1 for the same summary: this is the distinction
    assert gate.verdict(summary) == gate.WAITING


def test_a_session_held_row_keeps_the_all_user_gate_waiting():
    """``waiting`` counts the user's rows and is silent about the session's, so
    a plan of one session step reads CLEAR there. The new judgment is what
    tells that round from one whose rows are all the user's."""
    only_step = _blockers({"id": "s1", "kind": "step", "who": "session"})
    assert gate.verdict(only_step) == gate.CLEAR
    assert gate.verdict_all_user(only_step) == gate.WAITING

    mixed = _blockers({"id": "c1", "kind": "decision", "who": "user"},
                      {"id": "s1", "kind": "step", "who": "session"})
    assert gate.verdict(mixed) == gate.WAITING
    assert gate.verdict_all_user(mixed) == gate.WAITING


def test_a_plan_with_nothing_left_is_clear_for_all_user():
    """Every remaining row is the user's, vacuously: nobody else owes it."""
    assert gate.only_user_rows({"waiting": 0, "blockers": []}) is True
    assert gate.verdict_all_user({"waiting": 0, "blockers": []}) == gate.CLEAR
    # a summary from before blockers existed has no answer for this question
    assert gate.verdict_all_user({"waiting": 0}) == gate.CANNOT_TELL


def test_an_unreadable_summary_is_never_all_the_users():
    """claunch-umf88.2's rule, applied here: an answer the gate could not read
    goes to the five-minute race, never to "nobody else owes it"."""
    assert gate.only_user_rows(None) is None
    assert gate.verdict_all_user(None) == gate.CANNOT_TELL
    assert gate.verdict_all_user({"waiting": 1}) == gate.CANNOT_TELL
    assert gate.only_user_rows({"waiting": 1, "blockers": "v1"}) is None
    assert gate.verdict_all_user({"waiting": 1, "blockers": ["v1"]}) == gate.CANNOT_TELL


def test_a_row_the_store_wrote_without_who_is_not_the_users():
    """The store writes ``who`` on every blocker. A row without one cannot be
    named as the user's, so it keeps the gate waiting (the race, the old path)."""
    assert gate.only_user_rows(_blockers({"id": "x", "kind": "verify"})) is False
    assert gate.verdict_all_user(_blockers({"id": "x", "kind": "verify"})) == gate.WAITING


def test_main_with_all_user_judges_the_store_by_who_owes_it(capsys):
    _plan("s1", steps=[
        {"id": "s1", "kind": "step", "title": "구현", "status": "done"}],
        closure=[{"id": "v1", "kind": "verify", "title": "재기동 뒤 화면 확인"}])
    assert gate.main(["--session", "s1"]) == gate.WAITING
    assert capsys.readouterr().out.startswith("plan waiting: 1")
    assert gate.main(["--session", "s1", "--all-user"]) == gate.CLEAR
    out = capsys.readouterr().out
    assert out.startswith("plan clear: what is left is the user's own")
    assert "v1 재기동 뒤 화면 확인" in out
    # the same plan with a step still open is the session's, not the user's
    store = plan_store.PlanStore(paths.daemon_dir() / gate.DB_NAME)
    store.set("s1", "s1", store.get("s1")["revision"], title="round",
              steps=[{"id": "s1", "kind": "step", "title": "구현", "status": "doing"}],
              closure=[{"id": "v1", "kind": "verify", "title": "재기동 뒤 화면 확인"}])
    assert gate.main(["--session", "s1", "--all-user"]) == gate.WAITING
    out = capsys.readouterr().out
    assert out.startswith("plan waiting: the session still holds 1 item(s)")
    assert "구현" in out


def test_the_flag_less_gate_still_reads_an_all_user_plan_as_waiting(capsys):
    """부모 s7435의 제약: exit 0을 내는 「전부 사용자 몫」 판정은 `--all-user`를
    준 호출에만 있다. 워크플로의 다른 호출부(`plan-wait`·`record-plan-wait`의
    `--scope start`, `closure-watch`, `closure-pause-wait`)는 플래그 없이 같은
    게이트를 재고 0을 「미결 없음」으로만 읽으므로, 그 자리에서 전부 who=user인
    회차가 0으로 접히면 사용자의 답을 기다리지 않고 회차가 진행된다. 플래그
    없는 호출의 exit 코드와 출력은 종전 그대로다."""
    _plan("s1", steps=[
        {"id": "s1", "kind": "step", "title": "구현", "status": "done"}],
        closure=[{"id": "v1", "kind": "verify", "title": "재기동 뒤 화면 확인"}])
    assert gate.main(["--session", "s1"]) == gate.WAITING
    assert capsys.readouterr().out.startswith("plan waiting: 1: v1 재기동 뒤 화면 확인")


def test_all_user_notifies_only_when_the_user_owes_rows(monkeypatch, capsys):
    """`--notify`는 사용자가 빚진 항목을 알린다. `--all-user`의 WAITING은 세션
    몫 행만 있어도 서므로, 그때 목록이 빈 알림을 사람에게 보내지 않는다. 사용자
    행이 함께 있으면 종전대로 알린다."""
    from claude_launcher.gates import plan_waiting as impl

    told = []
    monkeypatch.setattr(impl, "notify_stall",
                        lambda session, summary, code, scope: told.append(code) or "posted")
    _plan("s1")
    store = plan_store.PlanStore(paths.daemon_dir() / gate.DB_NAME)
    # 세션 몫 행만 남은 계획 — --all-user는 1, 알릴 사용자 항목은 없다
    store.set("s1", "s1", store.get("s1")["revision"], title="round",
              steps=[{"id": "s1", "kind": "step", "title": "구현", "status": "doing"}])
    assert gate.main(["--session", "s1", "--all-user", "--notify"]) == gate.WAITING
    assert told == []
    # 사용자가 빚진 verify가 함께 있으면 알린다
    store.set("s1", "s1", store.get("s1")["revision"], title="round",
              steps=[{"id": "s1", "kind": "step", "title": "구현", "status": "doing"}],
              closure=[{"id": "v1", "kind": "verify", "title": "재기동 뒤 화면 확인"}])
    assert gate.main(["--session", "s1", "--all-user", "--notify"]) == gate.WAITING
    assert told == [gate.WAITING]


def test_all_user_is_refused_for_the_start_scope(capsys):
    """One meaning per probe: the start gates already count only the user's
    decisions, so the question has no answer there -- a probe wired that way
    answers 2 and takes the conservative path."""
    _plan("s1")
    assert gate.main(["--session", "s1", "--all-user", "--scope", "start"]) == gate.CANNOT_TELL
    assert "--all-user" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# the store, read as the daemon writes it
# --------------------------------------------------------------------------- #
def _plan(session="s1", steps=None, closure=None):
    """Write a real plan through the store the daemon and the API use."""
    path = paths.daemon_dir() / gate.DB_NAME
    store = plan_store.PlanStore(path)
    store.set(session, session, 0, title="round", steps=steps or [],
              closure=closure or [])


def test_the_gate_reads_what_the_store_computes_for_an_unchosen_decision():
    doc = _plan(steps=[
        {"id": "c1", "kind": "decision", "title": "어느 쪽으로 갈까",
         "options": [{"label": "가", "effect": "a", "risk": "r"},
                     {"label": "나", "effect": "b", "risk": "r"}]},
        {"id": "s1", "kind": "step", "title": "구현", "status": "todo"},
    ])
    summary, why = gate.read_summary(gate.db_path(), "s1")
    assert why == "" and summary["waiting"] == 1
    assert gate.verdict(summary) == gate.WAITING
    assert gate._what_waits(summary) == ["c1 어느 쪽으로 갈까"]


def test_a_plan_of_steps_alone_is_clear():
    _plan(steps=[{"id": "s1", "kind": "step", "title": "구현", "status": "doing"}])
    summary, why = gate.read_summary(gate.db_path(), "s1")
    assert why == "" and summary["waiting"] == 0
    assert gate.verdict(summary) == gate.CLEAR


def test_a_session_without_a_plan_is_cannot_tell():
    _plan("s1")
    summary, why = gate.read_summary(gate.db_path(), "other")
    assert summary is None and "no plan" in why
    assert gate.verdict(summary) == gate.CANNOT_TELL


def test_a_summary_without_a_count_is_cannot_tell():
    """The store's own checks make this row impossible today; the gate is a
    probe on a file another process writes, so a damaged row must still
    answer 2 instead of reading as "nothing waits"."""
    _plan("s1")
    db = sqlite3.connect(gate.db_path())
    try:
        db.execute(
            "INSERT INTO plans (session, revision, doc, summary, created_at, updated_at) "
            "VALUES ('s9', 1, '{}', '[]', 'now', 'now')")
        db.commit()
    finally:
        db.close()
    summary, why = gate.read_summary(gate.db_path(), "s9")
    assert summary is None and "no waiting count" in why
    assert gate.verdict(summary) == gate.CANNOT_TELL


def test_the_gate_does_not_create_the_database():
    """Read-only: a probe must never be the one that changes what the user is
    looking at, and a missing file answers 2 rather than being created."""
    assert gate.db_path() is None
    assert gate.main(["--session", "s1"]) == gate.CANNOT_TELL
    assert gate.db_path() is None


def test_no_session_is_cannot_tell(monkeypatch, capsys):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    assert gate.main([]) == gate.CANNOT_TELL
    assert "no session" in capsys.readouterr().err


def test_the_one_line_names_the_decisions_that_wait():
    _plan(steps=[
        {"id": "c1", "kind": "decision", "title": "어느 쪽으로 갈까",
         "options": [{"label": "가", "effect": "a", "risk": "r"},
                     {"label": "나", "effect": "b", "risk": "r"}]},
    ])
    summary, _ = gate.read_summary(gate.db_path(), "s1")
    assert gate._render(summary, gate.WAITING) == "plan waiting: 1: c1 어느 쪽으로 갈까"


def test_main_reads_the_session_it_is_given_and_exits_with_the_verdict(capsys):
    _plan("s1", steps=[
        {"id": "c1", "kind": "decision", "title": "어느 쪽으로 갈까",
         "options": [{"label": "가", "effect": "a", "risk": "r"},
                     {"label": "나", "effect": "b", "risk": "r"}]},
    ])
    assert gate.main(["--session", "s1"]) == gate.WAITING
    assert capsys.readouterr().out.startswith("plan waiting: 1")

    assert gate.main(["--session", "s1", "--json"]) == gate.WAITING
    assert json.loads(capsys.readouterr().out)["waiting"] == 1


# --------------------------------------------------------------------------- #
# rounds (claunch-r3j1o.1): a plan of another round says nothing about this one
# --------------------------------------------------------------------------- #
def _round_plan(run, rnd, session="s1"):
    store = plan_store.PlanStore(paths.daemon_dir() / gate.DB_NAME)
    store.new_round(session, session, run=run, round=rnd)
    plan = store.get(session)
    store.set(session, session, plan["revision"], title="round",
              steps=[{"id": "s1", "kind": "step", "title": "구현", "status": "doing"}])


def test_the_previous_rounds_empty_plan_does_not_clear_this_round():
    """`read_summary` answers the pair (no summary, why). The verdict for it
    is 2 at this level; `main` raises that to 3 when the miss is "this
    round's plan is not open yet" (claunch-cmiw7, see
    tests/test_plan_wait_round_not_open.py)."""
    _round_plan("r1", 1)
    summary, why = gate.read_summary(gate.db_path(), "s1", run="r1", round=2)
    assert summary is None and "not open yet" in why
    assert gate.verdict(summary) == gate.CANNOT_TELL
    _, _, not_open = gate.read_plan(gate.db_path(), "s1", run="r1", round=2)
    assert not_open is True
    summary, why = gate.read_summary(gate.db_path(), "s1", run="r0", round=1)
    assert summary is None


def test_the_rounds_own_plan_is_read_as_before():
    _round_plan("r1", 2)
    summary, why = gate.read_summary(gate.db_path(), "s1", run="r1", round=2)
    assert why == "" and gate.verdict(summary) == gate.CLEAR


def test_a_plan_without_a_round_or_a_probe_without_one_is_read_as_before():
    _plan("s1", steps=[{"id": "s1", "kind": "step", "title": "구현", "status": "doing"}])
    summary, _ = gate.read_summary(gate.db_path(), "s1", run="r1", round=2)
    assert gate.verdict(summary) == gate.CLEAR
    _round_plan("r1", 1, session="s2")
    summary, _ = gate.read_summary(gate.db_path(), "s2")
    assert gate.verdict(summary) == gate.CLEAR


def test_main_takes_the_round_from_the_probe_environment(monkeypatch, capsys):
    _round_plan("r1", 1)
    monkeypatch.setenv("CFLOW2_RUN", "r1")
    monkeypatch.setenv("CFLOW2_ROUND", "2")
    # A round whose plan is not open yet answers 3 (open it), not 2
    # (claunch-cmiw7): the round trigger has not opened it, and nobody is
    # holding a plan that does not exist. See tests/test_plan_wait_round_not_open.py.
    assert gate.main(["--session", "s1"]) == gate.ROUND_NOT_OPEN
    assert "not open yet" in capsys.readouterr().out
    monkeypatch.setenv("CFLOW2_ROUND", "1")
    assert gate.main(["--session", "s1"]) == gate.CLEAR
    assert gate.main(["--session", "s1", "--round", "3"]) == gate.ROUND_NOT_OPEN


def test_the_start_scope_and_the_round_are_read_together(monkeypatch, capsys):
    """``--scope start`` and the round are two axes of one probe: a carried
    unchecked verify waits on the user at settle but not at start, and a
    probe of a round not open yet answers 3 under either scope (the round has
    no plan for a scope to read, claunch-cmiw7)."""
    store = plan_store.PlanStore(paths.daemon_dir() / gate.DB_NAME)
    store.new_round("s1", "s1", run="r1", round=1)
    plan = store.get("s1")
    store.set("s1", "s1", plan["revision"], title="round",
              steps=[{"id": "s1", "kind": "step", "title": "구현", "status": "done"}],
              closure=[{"id": "v1", "kind": "verify", "title": "화면 확인"}])
    store.new_round("s1", "s1", run="r1", round=2)
    monkeypatch.setenv("CFLOW2_RUN", "r1")
    monkeypatch.setenv("CFLOW2_ROUND", "2")
    assert gate.main(["--session", "s1", "--scope", "start"]) == gate.CLEAR
    assert gate.main(["--session", "s1", "--scope", "settle"]) == gate.WAITING
    for scope in ("start", "settle"):
        assert gate.main(["--session", "s1", "--scope", scope, "--round", "3"]) == gate.ROUND_NOT_OPEN
    capsys.readouterr()


# --------------------------------------------------------------------------- #
# the start stop names the invariants it waits on (claunch-sq0g4.6)
# --------------------------------------------------------------------------- #
def _plan_with_invariants(invariants, steps=None, session="s1"):
    """A real plan with invariants, written through the store."""
    path = paths.daemon_dir() / gate.DB_NAME
    store = plan_store.PlanStore(path)
    store.set(session, session, 0, title="round", steps=steps or [], closure=[],
              invariants=invariants)


def test_a_judgment_invariant_alone_is_what_the_start_gate_waits_on():
    _plan_with_invariants([{"id": "inv-a", "title": "기존 로그 형식을 유지한다",
                            "class": "judgment"}])
    summary, why = gate.read_summary(gate.db_path(), "s1")
    assert why == "" and summary["waiting_decisions"] == 1
    assert gate.verdict(summary, "start") == gate.WAITING
    assert [r["id"] for r in gate._on_user(summary, "start")] == ["inv-a"]


def test_the_start_notice_lists_the_invariant_with_its_reason():
    _plan_with_invariants([{"id": "inv-a", "title": "기존 로그 형식을 유지한다",
                            "class": "judgment"}])
    summary, _ = gate.read_summary(gate.db_path(), "s1")
    text = gate.notice_text(summary, "start")
    assert "`inv-a` 기존 로그 형식을 유지한다 — 판단 필요" in text
    assert "판단 필요·수정 요청 불변식을 센다" in text
    assert "고르지 않은 결정만 센다" not in text


def test_a_revision_request_is_listed_with_its_reason():
    summary = {"blockers": [{"id": "inv-r", "kind": "invariant", "title": "문장을 고친다",
                             "why": "revision requested", "who": "user"}],
               "waiting": 1, "waiting_decisions": 1}
    assert "`inv-r` 문장을 고친다 — 수정 요청 대기" in gate.notice_text(summary, "start")


def test_the_one_line_names_the_invariants_that_wait():
    summary = {"blockers": [{"id": "inv-a", "kind": "invariant", "title": "문장",
                             "why": "judgment needed", "who": "user"}],
               "waiting": 1, "waiting_decisions": 1}
    assert gate._render(summary, gate.WAITING, scope="start") == \
        "invariant(s) waiting: 1: inv-a 문장"


def test_mixed_decisions_and_invariants_are_named_as_both():
    summary = {"blockers": [
        {"id": "c1", "kind": "decision", "title": "어느 쪽", "why": "decision not taken", "who": "user"},
        {"id": "inv-a", "kind": "invariant", "title": "문장", "why": "judgment needed", "who": "user"}],
        "waiting": 2, "waiting_decisions": 2}
    line = gate._render(summary, gate.WAITING, scope="start")
    assert line.startswith("decision(s) and invariant(s) waiting: 2: ")
    assert "c1 어느 쪽" in line and "inv-a 문장" in line


def test_decisions_alone_keep_the_start_wording_and_the_notice_head():
    summary = {"blockers": [{"id": "c1", "kind": "decision", "title": "어느 쪽",
                             "why": "decision not taken", "who": "user"}],
               "waiting": 1, "waiting_decisions": 1}
    assert gate._render(summary, gate.WAITING, scope="start") == "decision(s) waiting: 1: c1 어느 쪽"
    text = gate.notice_text(summary, "start")
    assert "작업 시작 게이트(고르지 않은 결정만 센다)" in text
    assert "`c1` 어느 쪽 — 결정 대기" in text


def test_notice_key_takes_the_invariant_ids_so_a_changed_set_is_told_again():
    one = {"blockers": [{"id": "inv-a", "kind": "invariant", "title": "문장",
                         "why": "judgment needed", "who": "user"}]}
    two = {"blockers": one["blockers"] + [{"id": "inv-b", "kind": "invariant", "title": "문장 둘",
                                           "why": "judgment needed", "who": "user"}]}
    assert gate.notice_key(one, "start") == "start:inv-a"
    assert gate.notice_key(two, "start") == "start:inv-a,inv-b"
    assert gate.notice_key(one, "start") != gate.notice_key(two, "start")
