"""``claunch gate settle-ready`` (claunch-qau1c): the settle probe's classes,
each before and after the action that moves it, the sources it cannot read,
and the rule that a wake on an unchanged state does not wake again."""

from __future__ import annotations

import io
import json
import pathlib
import sys

import pytest

from claude_launcher import cli_gate
from claude_launcher.gates import settle_ready as sr

ME = "w1"


def issue(ident, *, status="open", created_by=ME, assignee=None, labels=(), issue_type="task"):
    return {"id": ident, "status": status, "created_by": created_by, "assignee": assignee,
            "labels": list(labels), "issue_type": issue_type}


def comment(text, author=ME):
    return {"author": author, "text": text}


def facts(**over):
    base = {"session": ME, "issues": [], "comments": {}, "prs": [], "pending_tests": [],
            "children": [], "kill_requests": [], "adopt_requests": [], "sessions": {},
            "reviewers": set(), "child_runs": {}, "stack_live": False, "parent": "lead"}
    base.update(over)
    return base


def run(**over):
    code, items, _ = sr.classify(facts(**over))
    return code, items


def test_registered_as_a_gate():
    assert cli_gate.GATES["settle-ready"] == "settle_ready"


def test_nothing_left_is_settled():
    code, items = run(issues=[issue("a", status="closed"), issue("b", created_by="x"),
                              issue("d", issue_type="doc")])
    assert (code, items) == (sr.SETTLED, [])


# --- nobody / a person's gate (3) -------------------------------------------


def test_pool_issue_has_no_mover():
    code, items = run(issues=[issue("a")], comments={"a": []})
    assert code == sr.NOBODY
    assert items[0].mover == sr.MOVER_NONE


def test_user_verify_labels_are_a_persons_gate_with_the_command():
    code, items = run(issues=[issue("a", labels=("session", "user", "verify"))],
                      comments={"a": []})
    assert code == sr.NOBODY
    assert items[0].mover == sr.MOVER_PERSON
    assert "claunch beads close a" in items[0].line()


def test_assignee_that_exited_has_no_mover():
    code, items = run(issues=[issue("a", assignee="gone")], comments={"a": []},
                      sessions={"gone": {"status": "exited", "exited_at": "t"}})
    assert code == sr.NOBODY


def test_pending_child_kill_request_is_a_persons_gate():
    code, items = run(children=[{"name": "c1", "status": "idle"}],
                      kill_requests=[{"id": "k1", "session": ME, "target": "c1"}])
    assert code == sr.NOBODY
    assert "k1" in items[0].note


def test_child_run_on_a_persons_question_names_the_command():
    code, items = run(children=[{"name": "c1", "status": "idle"}],
                      child_runs={"c1": {"status": "waiting_approval", "reason": "loop_limit",
                                         "active": ["round/await@3"]}})
    assert code == sr.NOBODY
    assert "claunch cflow2 extend round/await@3 -t c1" in items[0].note


# --- waiting (1) ----------------------------------------------------------------


def test_live_assignee_waits():
    code, items = run(issues=[issue("a", assignee="other")], comments={"a": []},
                      sessions={"other": {"status": "busy"}})
    assert code == sr.WAITING


def test_waiting_outranks_nobody():
    code, _ = run(issues=[issue("a", assignee="other"), issue("b")],
                  comments={"a": [], "b": []}, sessions={"other": {"status": "idle"}})
    assert code == sr.WAITING


def test_tests_pending_marker_and_unsettled_pending_tests_wait():
    code, _ = run(issues=[issue("a", status="in_progress", assignee=ME)],
                  comments={"a": [comment("TESTS PENDING @ abc: running")]})
    assert code == sr.WAITING
    code, _ = run(pending_tests=[{"branch": "b", "status": "running"}])
    assert code == sr.WAITING
    code, _ = run(pending_tests=[{"branch": "b", "status": "landed"}])
    assert code == sr.SETTLED


# --- this session acts (4), and after it acted ------------------------------------


def test_own_open_issue_wakes_then_after_unqueue_it_is_pool():
    before = run(issues=[issue("a", assignee=ME)], comments={"a": []})
    assert before[0] == sr.ACT
    # unqueue clears the assignee and comments UNQUEUED
    after = run(issues=[issue("a")], comments={"a": [comment("UNQUEUED: cannot start")]})
    assert after[0] == sr.NOBODY


def test_own_hold_wakes_until_confirm_requested_then_waits_on_live_parent():
    held = issue("a", status="in_progress", assignee=ME)
    code, _ = run(issues=[held], comments={"a": [comment("HOLD: frozen")]})
    assert code == sr.ACT
    asked = [comment("HOLD: frozen"), comment("HOLD CONFIRM REQUESTED: lead")]
    code, _ = run(issues=[held], comments={"a": asked}, sessions={"lead": {"status": "idle"}})
    assert code == sr.WAITING
    code, _ = run(issues=[held], comments={"a": asked},
                  sessions={"lead": {"status": "exited", "exited_at": "t"}})
    assert code == sr.NOBODY
    # the leader's HOLD settles it
    code, _ = run(issues=[held], comments={"a": asked + [comment("HOLD: keep", author="lead")]})
    assert code == sr.SETTLED


def test_live_stack_and_stackless_child_wake():
    assert run(children=[{"name": "c1", "status": "busy"}], stack_live=True)[0] == sr.ACT
    assert run(stack_live=True)[0] == sr.ACT
    code, items = run(children=[{"name": "c1", "status": "busy"}])
    assert code == sr.ACT and "adopt" in items[0].note
    # once the leader filed the adopt, it is the person's card to answer
    code, _ = run(children=[{"name": "c1", "status": "busy"}],
                  adopt_requests=[{"id": "ad1", "session": "lead", "target": "c1"}])
    assert code == sr.NOBODY


def test_reviewers_quick_forks_and_exited_children_are_not_counted():
    code, _ = run(children=[{"name": "rv", "status": "idle"},
                            {"name": "qf", "status": "idle", "quick_fork_of": ME},
                            {"name": "old", "status": "exited"}],
                  reviewers={"rv"})
    assert code == sr.SETTLED


def test_act_outranks_everything():
    code, _ = run(issues=[issue("a", assignee="other"), issue("b", assignee=ME)],
                  comments={"a": [], "b": []}, sessions={"other": {"status": "idle"}})
    assert code == sr.ACT


# --- settled exceptions ------------------------------------------------------------


def test_submitted_pr_in_this_runs_prs_is_settled():
    marked = [comment("PR SUBMITTED @ abc: https://git.example/o/r/pull/12")]
    code, _ = run(issues=[issue("a", status="in_review", assignee=ME)], comments={"a": marked},
                  prs=[{"number": 12, "status": "open"}])
    assert code == sr.SETTLED
    # not in this run's prs (a PR opened by hand) -> the person's to dispose of
    code, items = run(issues=[issue("a", status="in_review", assignee=ME)],
                      comments={"a": marked}, prs=[])
    assert code == sr.NOBODY and items[0].mover == sr.MOVER_PERSON
    # someone else's marker does not count
    other = [comment("PR SUBMITTED @ abc: https://git.example/o/r/pull/12", author="x")]
    code, _ = run(issues=[issue("a", status="in_review", assignee=ME)], comments={"a": other},
                  prs=[{"number": 12}])
    assert code == sr.NOBODY


def test_batch_marker_reads_the_main_issues_pr():
    code, _ = run(issues=[issue("b", status="in_review", assignee=ME)],
                  comments={"b": [comment("PR SUBMITTED @ abc (batch of a)")],
                            "a": [comment("PR SUBMITTED @ abc: #7")]},
                  prs=[{"number": 7}])
    assert code == sr.SETTLED


def test_registered_self_improve_is_settled():
    si = issue("s", labels=("self-improve",))
    reg = {"r": [comment("SELF-IMPROVE REGISTERED @ run1: s, t")], "s": []}
    code, _ = run(issues=[si, issue("r", status="closed")], comments=reg)
    assert code == sr.SETTLED
    code, _ = run(issues=[si], comments={"s": []})
    assert code == sr.NOBODY


# --- cannot tell (2) -----------------------------------------------------------------


@pytest.mark.parametrize("over", [
    {"issues": None},
    {"prs": None},
    {"issues": [issue("a")], "comments": {"a": None}},
    {"issues": [issue("a", assignee="other")], "comments": {"a": []}, "sessions": {"other": None}},
    {"children": None},
    {"children": [{"name": "c1", "status": "idle"}], "kill_requests": None},
    {"children": [{"name": "c1", "status": "idle"}], "reviewers": None},
    {"children": [{"name": "c1", "status": "idle"}], "stack_live": None},
    {"children": [{"name": "c1", "status": "idle"}], "adopt_requests": None},
])
def test_unreadable_sources_cannot_tell(over):
    code, items = run(**over)
    assert code == sr.CANNOT_TELL
    assert any(i.mover == sr.MOVER_UNKNOWN for i in items)


def test_cannot_tell_outranks_waiting_and_nobody_but_not_act():
    code, _ = run(issues=[issue("a", assignee="other"), issue("b")],
                  comments={"a": [], "b": []}, sessions={"other": {"status": "idle"}},
                  children=None)
    assert code == sr.CANNOT_TELL
    code, _ = run(issues=[issue("b", assignee=ME)], comments={"b": []}, children=None)
    assert code == sr.ACT


# --- output and the repeat rule ----------------------------------------------------------


def test_output_is_one_verdict_line_then_one_line_per_item():
    code, items, notes = sr.classify(facts(issues=[issue("a"), issue("b", assignee="o")],
                                           comments={"a": [], "b": []},
                                           sessions={"o": {"status": "idle"}}))
    out = sr.render(code, items, notes).splitlines()
    assert out[0].startswith("waiting:")
    assert out[1:] == [i.line() for i in items]
    assert all(line.startswith("- ") and " — " in line for line in out[1:])


def test_a_wake_on_an_unchanged_state_goes_to_the_end_question():
    out = "act: x\n- a: 이 세션 — y"
    assert sr.suppress_repeat(sr.ACT, out, None) == (sr.ACT, out)
    code, shown = sr.suppress_repeat(sr.ACT, out, {"code": sr.ACT, "output": out})
    assert code == sr.NOBODY and "- a: 이 세션 — y" in shown
    # a 2 is never lowered: an unreadable source stays unreadable
    assert sr.suppress_repeat(sr.CANNOT_TELL, out, {"code": sr.CANNOT_TELL, "output": out}) \
        == (sr.CANNOT_TELL, out)
    assert sr.suppress_repeat(sr.ACT, out, {"code": sr.CANNOT_TELL, "output": out})[0] == sr.ACT
    # a changed state wakes again; a previous 1 does not count as a wake
    assert sr.suppress_repeat(sr.ACT, out, {"code": sr.ACT, "output": "other"})[0] == sr.ACT
    assert sr.suppress_repeat(sr.ACT, out, {"code": sr.WAITING, "output": out})[0] == sr.ACT
    assert sr.suppress_repeat(sr.WAITING, out, {"code": sr.ACT, "output": out})[0] == sr.WAITING


def test_main_keeps_the_last_reading_per_run(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(tmp_path))
    f = facts(issues=[issue("a", assignee=ME)], comments={"a": []})
    monkeypatch.setattr(sr, "gather", lambda *a, **k: f)
    argv = ["--session", ME, "--scope", ME, "--run", "r1", "--cwd", str(tmp_path)]
    assert sr.main(argv) == sr.ACT
    assert sr.main(argv) == sr.NOBODY
    assert "직전 깨움과 같은 상태" in capsys.readouterr().out
    rec = json.loads((tmp_path / "settle-ready" / "r1.json").read_text(encoding="utf-8"))
    assert rec["code"] == sr.ACT
    # another run of the same session keeps its own record
    assert sr.main(argv[:-4] + ["--run", "r2", "--cwd", str(tmp_path)]) == sr.ACT


def test_main_without_a_session_cannot_tell(monkeypatch, capsys):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    assert sr.main(["--session", ""]) == sr.CANNOT_TELL


# --- gathering ------------------------------------------------------------------------


class FakeClient:
    def __init__(self, routes):
        self.routes = routes

    def get(self, path):
        if path not in self.routes:
            raise RuntimeError(f"404 {path}")
        return self.routes[path]


def test_gather_reads_board_comments_daemon_and_marks_failures(tmp_path):
    calls = []

    def run_json(argv, cwd=None):
        calls.append(argv)
        if argv[:3] == ["claunch", "beads", "list"]:
            return [issue("a", assignee="o"), issue("z", created_by="x")], ""
        if argv[:3] == ["claunch", "beads", "comments"]:
            return [], ""
        return None, "no"

    client = FakeClient({
        f"/api/sessions/{ME}": {"status": "busy", "parent": "lead"},
        f"/api/sessions/{ME}/children": {"children": []},
        "/api/kill-requests": {"requests": []},
        "/api/adopt-requests": {"requests": []},
        "/api/sessions/o": {"status": "idle"},
        "/api/sessions/lead": {"status": "idle"},
    })
    f = sr.gather(ME, ME, str(tmp_path), client=client, run_json=run_json)
    assert [i["id"] for i in sr.remaining_issues(f["issues"], ME)] == ["a"]
    assert f["comments"] == {"a": []}
    assert ["claunch", "beads", "comments", "z", "--json"] not in calls
    assert f["sessions"]["o"] == {"status": "idle"}
    # no run in tmp_path: the run's collections are a source it could not read
    assert f["prs"] is None
    assert sr.classify(f)[0] == sr.CANNOT_TELL


def test_assignee_without_a_daemon_record_has_no_mover():
    # claunch-qau1c.1: a session the daemon has no record of is gone, the same
    # as an exited one -- not "cannot tell", which wakes the session every poll
    code, items = run(issues=[issue("a", assignee="gone")], comments={"a": []},
                      sessions={"gone": {"missing": True}})
    assert code == sr.NOBODY
    assert items[0].mover == sr.MOVER_NONE
    assert "기록이 없다" in items[0].note


def _gather_with_assignee_error(tmp_path, exc):
    class Client(FakeClient):
        def get(self, path):
            if path == "/api/sessions/o":
                raise exc
            return super().get(path)

    def run_json(argv, cwd=None):
        if argv[:3] == ["claunch", "beads", "list"]:
            return [issue("a", assignee="o")], ""
        return [], ""

    client = Client({
        f"/api/sessions/{ME}": {"status": "busy", "parent": "lead"},
        f"/api/sessions/{ME}/children": {"children": []},
        "/api/kill-requests": {"requests": []},
        "/api/adopt-requests": {"requests": []},
        "/api/sessions/lead": {"status": "idle"},
    })
    return sr.gather(ME, ME, str(tmp_path), client=client, run_json=run_json)


def _item_for(f, ident):
    # no run in tmp_path, so the run's own sources are unreadable: read the
    # assignee's item rather than the whole verdict
    return next(i for i in sr.classify(f)[1] if i.ident == ident)


@pytest.mark.parametrize("status, message", [
    # what the daemon answers today: manager.get's ManagerError, mapped to 400
    (400, "GET /api/sessions/o: no session named 'o'"),
    (404, "GET /api/sessions/o: not found"),
])
def test_gather_marks_a_session_the_daemon_has_no_record_of(tmp_path, status, message):
    from claude_launcher.daemon_client import DaemonClientError

    f = _gather_with_assignee_error(tmp_path, DaemonClientError(message, status=status))
    assert f["sessions"]["o"] == {"missing": True}
    assert _item_for(f, "a").code == sr.NOBODY


@pytest.mark.parametrize("exc", [
    "unreachable", "timeout", "server", "other-400",
])
def test_gather_keeps_other_daemon_errors_cannot_tell(tmp_path, exc):
    from claude_launcher.daemon_client import DaemonClientError

    err = {
        "unreachable": DaemonClientError("cannot reach daemon"),
        "timeout": DaemonClientError("GET /api/sessions/o: timed out", timed_out=True),
        "server": DaemonClientError("GET /api/sessions/o: boom", status=500),
        "other-400": DaemonClientError("GET /api/sessions/o: bad request", status=400),
    }[exc]
    f = _gather_with_assignee_error(tmp_path, err)
    assert f["sessions"]["o"] is None
    assert _item_for(f, "a").code == sr.CANNOT_TELL


def _show_board(rows, show=None):
    """A run_json whose board is ``rows`` and whose ``beads show`` answers
    ``show(ids)`` (None: the call fails). Records every argv."""
    calls = []

    def run_json(argv, cwd=None):
        calls.append(argv)
        if argv[:3] == ["claunch", "beads", "list"]:
            return rows, ""
        if argv[:3] == ["claunch", "beads", "show"]:
            ids = [a for a in argv[3:] if not a.startswith("--")]
            got = show(ids) if show else None
            return (got, "") if got is not None else (None, "boom")
        if argv[:3] == ["claunch", "beads", "comments"]:
            return [comment(f"per-issue {argv[3]}")], ""
        return None, "no"
    return run_json, calls


def _shown(ids, counts=None):
    counts = counts or {}
    out = []
    for i in ids:
        n = counts.get(i, 1)
        row = {"id": i, "comment_count": n}
        if n:
            row["comments"] = [comment(f"batched {i}")] * n
        out.append(row)
    return out


def test_gather_reads_comments_in_one_show_call(tmp_path):
    # claunch-qau1c.2: one `beads comments` per issue at ~1 s each took the
    # probe past the engine's 60 s limit with 40-60 issues left
    rows = [issue(f"i{n}") for n in range(3)]
    run_json, calls = _show_board(rows, lambda ids: _shown(ids, {"i1": 0}))
    f = sr.gather(ME, ME, str(tmp_path), run_json=run_json)
    shows = [a for a in calls if a[:3] == ["claunch", "beads", "show"]]
    assert len(shows) == 1
    assert "--include-comments" in shows[0] and "--json" in shows[0]
    assert not [a for a in calls if a[:3] == ["claunch", "beads", "comments"]]
    assert f["comments"]["i0"] == [comment("batched i0")]
    assert f["comments"]["i1"] == []  # no comments key, count 0: none


def test_gather_falls_back_per_issue_where_the_batch_says_nothing(tmp_path):
    rows = [issue("a"), issue("b"), issue("c")]

    def show(ids):
        # "b" is left out; "c" has comments the row does not carry
        return [{"id": "a", "comment_count": 0}, {"id": "c", "comment_count": 2}]
    run_json, calls = _show_board(rows, show)
    f = sr.gather(ME, ME, str(tmp_path), run_json=run_json)
    per = sorted(a[3] for a in calls if a[:3] == ["claunch", "beads", "comments"])
    assert per == ["b", "c"]
    assert f["comments"]["a"] == []
    assert f["comments"]["b"] == [comment("per-issue b")]


def test_gather_falls_back_per_issue_when_the_batch_fails(tmp_path):
    rows = [issue("a"), issue("b")]
    run_json, calls = _show_board(rows, None)
    f = sr.gather(ME, ME, str(tmp_path), run_json=run_json)
    assert f["comments"] == {"a": [comment("per-issue a")], "b": [comment("per-issue b")]}


def test_gather_splits_the_batch_into_chunks(tmp_path):
    rows = [issue(f"i{n}") for n in range(sr.COMMENTS_CHUNK + 1)]
    run_json, calls = _show_board(rows, _shown)
    sr.gather(ME, ME, str(tmp_path), run_json=run_json)
    shows = [[a for a in argv[3:] if not a.startswith("--")]
             for argv in calls if argv[:3] == ["claunch", "beads", "show"]]
    assert [len(s) for s in shows] == [sr.COMMENTS_CHUNK, 1]


def test_gather_reads_a_batch_markers_main_issue_through_the_same_path(tmp_path):
    rows = [issue("a", status="in_review")]

    def show(ids):
        if ids == ["a"]:
            return [{"id": "a", "comment_count": 1,
                     "comments": [comment("PR SUBMITTED @ abc (batch of main-1)")]}]
        return [{"id": i, "comment_count": 0} for i in ids]
    run_json, calls = _show_board(rows, show)
    f = sr.gather(ME, ME, str(tmp_path), run_json=run_json)
    assert f["comments"]["main-1"] == []
    assert [a[3] for a in calls if a[:3] == ["claunch", "beads", "show"]] == ["a", "main-1"]
    assert not [a for a in calls if a[:3] == ["claunch", "beads", "comments"]]


def test_gather_without_a_board_or_daemon_cannot_tell(tmp_path, monkeypatch):
    from claude_launcher import daemon_client

    monkeypatch.setattr(daemon_client, "connect", lambda *a, **k: None)
    f = sr.gather(ME, ME, str(tmp_path), run_json=lambda argv, cwd=None: (None, "boom"))
    assert f["issues"] is None and f["children"] is None
    code, items = sr.classify(f)[:2]
    assert code == sr.CANNOT_TELL
    assert "boom" in items[0].note


def test_without_a_scratch_or_a_run_id_it_keeps_waking_and_says_so(tmp_path, monkeypatch, capsys):
    """The engine always passes both (cflow2/runtime._value_env); when one is
    empty nothing is recorded, the same 4 wakes again, and the output tells
    the session to choose stall (review m-0ed68f8a point 1)."""
    f = facts(issues=[issue("a", assignee=ME)], comments={"a": []})
    monkeypatch.setattr(sr, "gather", lambda *a, **k: f)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)
    argv = ["--session", ME, "--run", "r1", "--cwd", str(tmp_path)]
    assert sr.main(argv) == sr.ACT
    assert sr.main(argv) == sr.ACT
    assert sr.NO_RECORD in capsys.readouterr().out
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(tmp_path))
    assert sr.main(argv[:2] + ["--run", "", "--cwd", str(tmp_path)]) == sr.ACT
    assert sr.main(argv[:2] + ["--run", "", "--cwd", str(tmp_path)]) == sr.ACT
    assert not (tmp_path / "settle-ready").exists()


def test_repeated_cannot_tell_keeps_waking(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(tmp_path))
    f = facts(issues=None)
    monkeypatch.setattr(sr, "gather", lambda *a, **k: f)
    argv = ["--session", ME, "--run", "r1", "--cwd", str(tmp_path)]
    assert sr.main(argv) == sr.CANNOT_TELL
    assert sr.main(argv) == sr.CANNOT_TELL


def test_no_record_neither_reads_nor_moves_the_daemons_last_reading(tmp_path, monkeypatch, capsys):
    """A diagnostic run with the run's id does not change what the daemon's
    next reading compares with (review m-0ed68f8a point 3)."""
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(tmp_path))
    f = facts(issues=[issue("a", assignee=ME)], comments={"a": []})
    monkeypatch.setattr(sr, "gather", lambda *a, **k: f)
    argv = ["--session", ME, "--run", "r1", "--cwd", str(tmp_path)]
    record = tmp_path / "settle-ready" / "r1.json"
    assert sr.main(argv + ["--no-record"]) == sr.ACT
    assert not record.exists()
    assert sr.main(argv) == sr.ACT
    before = record.read_text(encoding="utf-8")
    # a hand run on an already-woken state still answers 4 and leaves the record
    assert sr.main(argv + ["--no-record"]) == sr.ACT
    assert record.read_text(encoding="utf-8") == before
    assert sr.main(argv) == sr.NOBODY


# --- a child whose output cannot be decoded (claunch-07ob8) ---------------------
#
# `text=True` without `encoding=` decodes with the platform's preferred encoding
# (cp949 on this machine). A byte the gate cannot decode kills the reader thread
# and leaves `p.stdout` as None; `json.loads(None)` then raises TypeError, which
# the old `except ValueError` did not catch. The traceback exited 1 -- the same
# value as WAITING -- so the settle probe read a crash as "still waiting" and
# burned its whole 1800 s cap (claunch-07ob8).
#
# The exception never reaches the main thread: these tests pin what does -- the
# read fails, the gate says so, and nothing exits as 1.


def _child_writing(payload):
    """A child process that writes exactly these bytes to stdout."""
    return [sys.executable, "-c",
            "import sys; sys.stdout.buffer.write(bytes(%r))" % list(payload)]


def test_a_child_writing_utf8_json_is_read():
    got, err = sr._run_json(_child_writing('{"id": "한글"}'.encode("utf-8")))
    assert err == ""
    assert got == {"id": "한글"}


def test_a_child_the_gate_cannot_decode_is_a_failed_read_not_a_crash():
    """Bytes that are not UTF-8 are a read that failed, reported as such."""
    got, err = sr._run_json(_child_writing(b'{"id": "\xff\xfe"}'))
    assert got is None
    assert err, "읽지 못한 이유가 비어 있으면 다음 사람이 왜인지 알 수 없다"


def test_cp949_bytes_become_an_undecidable_read_not_a_corrupted_value():
    """The cost of naming utf-8, pinned so it stays visible.

    Measured 2026-12-08 on this machine: before this change `text=True` decoded
    with cp949, so a child answering *cp949* was read correctly and a child
    answering UTF-8 was the one that crashed. Naming utf-8 reverses that: cp949
    bytes now fail to decode, which is CANNOT_TELL rather than a value.

    This pins how such bytes are handled -- a failed read, never a parsed object
    carrying the replacement character. It does **not** claim a child emits
    them: none was found on this machine (unmeasured), and the child this gate
    runs (`claunch beads list --all --json`) writes UTF-8."""
    payload = '{"id": "한글"}'.encode("cp949")
    got, err = sr._run_json(_child_writing(payload))
    assert got is None, "값이 깨진 채 통과했다 — U+FFFD가 든 JSON을 판정에 쓰면 안 된다"
    assert err
    assert "\ufffd" not in err


def test_an_unreadable_board_does_not_exit_as_waiting(tmp_path, monkeypatch, capsys):
    """The whole point of claunch-07ob8: a crash must not look like a wait.

    WAITING means "another live session still moves this" and makes the settle
    probe wait. A read failure is CANNOT_TELL and wakes the session. This drives
    `main()` with a `subprocess.run` that returns stdout=None -- exactly what a
    dead reader thread leaves -- so the assertion is on the value the probe
    reads, not on the presence of an exception."""
    import subprocess as sp

    from claude_launcher import daemon_client

    monkeypatch.setattr(daemon_client, "connect", lambda *a, **k: None)
    monkeypatch.setattr(sr.subprocess, "run",
                        lambda argv, **kw: sp.CompletedProcess(argv, 0, stdout=None, stderr=""))
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(tmp_path))
    argv = ["--session", ME, "--run", "r1", "--cwd", str(tmp_path)]
    code = sr.main(argv)
    assert code == sr.CANNOT_TELL
    assert code != sr.WAITING, "읽지 못한 것이 '대기 중'으로 새면 프로브가 상한까지 기다린다"


def test_the_failed_read_says_which_two_failures_it_was(tmp_path, monkeypatch, capsys):
    """`stdout is None` (decoding killed the read) and `stdout is not JSON` (the
    child answered something else) are different failures and must stay
    distinguishable in the gate's output."""
    import subprocess as sp

    from claude_launcher import daemon_client

    monkeypatch.setattr(daemon_client, "connect", lambda *a, **k: None)

    def run(argv, **kw):
        return sp.CompletedProcess(argv, 0, stdout=None, stderr="")

    monkeypatch.setattr(sr.subprocess, "run", run)
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(tmp_path))
    sr.main(["--session", ME, "--run", "r1", "--cwd", str(tmp_path), "--no-record"])
    undecodable = capsys.readouterr().out

    monkeypatch.setattr(sr.subprocess, "run",
                        lambda argv, **kw: sp.CompletedProcess(argv, 0, stdout="not json", stderr=""))
    sr.main(["--session", ME, "--run", "r1", "--cwd", str(tmp_path), "--no-record"])
    unparseable = capsys.readouterr().out

    assert undecodable != unparseable
    assert "not JSON" in unparseable
    assert "not JSON" not in undecodable


# --- a console that cannot encode the verdict (claunch-07ob8) -------------------
#
# The other half of the same defect, on the way *out*. The verdict carries an em
# dash (:111 Item.render) and this machine's console is cp949, so `print` raised
# UnicodeEncodeError and the process exited 1 -- WAITING again, read as "still
# waiting". Measured 2026-12-08: of main()'s three print sites, the no-session
# line is cp949-safe and the two verdict lines are not.


class _Cp949Stream(io.TextIOBase):
    """A stream that behaves like this machine's console: it cannot encode the
    verdict's em dash, and it keeps what it did receive."""

    encoding = "cp949"

    def __init__(self):
        self.written = []
        self.reconfigured = False

    def write(self, text):
        if not self.reconfigured:
            text.encode("cp949")  # raises UnicodeEncodeError on the em dash
        self.written.append(text)
        return len(text)

    def reconfigure(self, *, encoding=None, **kw):
        self.reconfigured = True

    def flush(self):
        pass


def test_the_verdict_reaches_a_console_that_cannot_encode_it(tmp_path, monkeypatch):
    """A crash on the way out costs the same cap as a crash on the way in."""
    stream = _Cp949Stream()
    monkeypatch.setattr(sr.sys, "stdout", stream)
    monkeypatch.setattr(sr.sys, "stderr", _Cp949Stream())
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(tmp_path))
    sr._emit("act: 이 세션이 할 일이 있다\n- a: 이 세션 — 이 세션에 배정된 open 일감", sr.ACT, "r1")
    joined = "".join(stream.written)
    assert "—" in joined, "판정문이 콘솔에 도달하지 않았다"


def test_the_verdict_keeps_its_exit_code_when_the_console_cannot_take_it(tmp_path, monkeypatch):
    """What the probe reads is the exit code. It must be the verdict, never 1."""
    stream = _Cp949Stream()
    monkeypatch.setattr(sr.sys, "stdout", stream)
    monkeypatch.setattr(sr.sys, "stderr", _Cp949Stream())
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(tmp_path))
    from claude_launcher import daemon_client

    monkeypatch.setattr(daemon_client, "connect", lambda *a, **k: None)
    monkeypatch.setattr(sr, "gather",
                        lambda *a, **k: facts(issues=[issue("a", assignee=ME)],
                                              comments={"a": []}))
    argv = ["--session", ME, "--run", "r1", "--cwd", str(tmp_path)]
    code = sr.main(argv)
    assert code == sr.ACT
    assert code != sr.WAITING, "출력 인코딩 실패가 WAITING(1)으로 새면 프로브가 상한까지 기다린다"


def test_the_no_session_line_is_not_wrapped():
    """The three print sites are not interchangeable: the no-session line is
    cp949-safe and stays a plain print, so a failure points at the right site."""
    source = pathlib.Path(sr.__file__).read_text(encoding="utf-8")
    main_body = source.split("def main(", 1)[1]
    assert 'print("cannot tell: no session' in main_body
    assert "print(output)" not in main_body
    assert "print(shown)" not in main_body
