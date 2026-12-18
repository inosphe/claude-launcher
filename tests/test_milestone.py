"""The milestone scheduler's steps (claunch-workspec-ready-dispatcher-uegb4.2).

Issue evidence: ③ the same spec name finds the same epic (and none is made),
④ a candidate that fails its test leaves the integration ref and the scope
untouched, ⑥ the human check is never assigned and is requested only when
every scope is closed, ⑦ a decision-wait scope stays while others proceed,
and the fixed ready query returns no grandchild.
"""
from __future__ import annotations

import json
import re
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from claude_launcher import milestone, workspec_import

NAME = "shelter-M1"
PLANNER = {"format": 1, "kind": "gds6", "server": "http://127.0.0.1:4317",
           "workspace": "w", "project": "shelter", "milestone": "M1",
           "repo": "/r", "base_branch": "master",
           "integration_branch": "milestone/shelter-M1", "command": "gds6-worker"}


class FakeBoard:
    """The methods :class:`milestone.CliBoard` has, over a dict. ``ready``
    keeps what ``br ready --parent`` answers: direct children only (bd answers descendants)."""

    def __init__(self):
        self.rows = {}
        self.calls = []
        #: When set, an ISO time each new comment records as ``created_at``
        #: (the real board stamps every comment; most tests need no time).
        self.clock = None
        self.times = {}
        #: The repository this board lives in (``CliBoard.repo_dir``): the
        #: milestone's code repository since claunch-2qae0.
        self.repo = ""

    def repo_dir(self):
        return self.repo

    def add(self, iid, *, type="task", parent=None, status="open", labels=(),
            assignee=None, ref=None, blocked_by=(), priority=2, description=""):
        #: The row's ``created_at``: a second per ``add`` call, so rows made
        #: later read as newer (the real board stamps every issue).
        self.made = getattr(self, "made", 0) + 1
        self.rows[iid] = {"id": iid, "title": iid, "issue_type": type,
                          "status": status, "priority": priority,
                          "labels": [f"spec:{NAME}", *labels],
                          "assignee": assignee, "external_ref": ref,
                          "parent": parent, "blocked_by": list(blocked_by),
                          "description": description, "comments": [],
                          "created_at": f"2026-01-01T00:00:{self.made:02d}Z"}
        return iid

    def list_label(self, label):
        self.calls.append(("list", label))
        return [dict(r) for r in self.rows.values() if label in r["labels"]]

    def show(self, iid):
        if iid not in self.rows:
            raise milestone.MilestoneError(f"{iid}: not on the board")
        row = dict(self.rows[iid])
        row["dependents"] = [{"id": r["id"], "status": r["status"],
                              "dependency_type": "parent-child"}
                             for r in self.rows.values() if r["parent"] == iid]
        row["comments"] = [{"text": t, **({"created_at": self.times[(iid, i)]}
                                          if (iid, i) in self.times else {})}
                           for i, t in enumerate(self.rows[iid]["comments"])]
        return row

    def ready(self, epic):
        self.calls.append(("ready", tuple(milestone.ready_args(epic))))
        out = [r for r in self.rows.values()
               if r["parent"] == epic and r["status"] == "open"
               and not r["assignee"] and r["issue_type"] == "task"
               and all(self.rows[b]["status"] == "closed" for b in r["blocked_by"])]
        return [dict(r) for r in sorted(
            out, key=lambda r: (r["priority"] if isinstance(r["priority"], int)
                                else 99))]

    def update(self, iid, *args):
        self.calls.append(("update", iid, args))
        row = self.rows[iid]
        it = iter(args)
        for flag in it:
            val = next(it)
            if flag == "--assignee":
                # bd: only the holder of a live claim (in_progress + assignee)
                # changes its assignee (claunch-5vnz8; --force is ruled out).
                held = row.get("assignee") or ""
                if row.get("status") == "in_progress" and held and held != self.actor:
                    raise milestone.MilestoneError(
                        f"claunch beads update failed: cannot reassign {iid}: held by "
                        f"{held} (in_progress); coordinate with the holder")
                row["assignee"] = val
            elif flag == "--status":
                row["status"] = val
            elif flag == "--add-label":
                row["labels"].append(val)
            elif flag == "--remove-label":
                row["labels"].remove(val)
            elif flag == "--description":
                row["description"] = val

    def comment(self, iid, text):
        self.calls.append(("comment", iid, text))
        if self.clock:
            self.times[(iid, len(self.rows[iid]["comments"]))] = self.clock
        self.rows[iid]["comments"].append(text)

    #: bd refuses to close an issue assigned to someone other than the actor
    #: (``cannot close X: assignee is W, actor is S; reclaim or use --force``,
    #: claunch-bcbtp). The scheduler's actor is never a scope's worker, so
    #: the fake refuses any assigned close; ``refuse_close`` refuses every one.
    actor = "sched"
    refuse_close = False

    def close(self, iid, reason):
        assignee = self.rows[iid].get("assignee") or ""
        if self.refuse_close or (assignee and assignee != self.actor):
            raise milestone.MilestoneError(
                f"claunch beads close failed: cannot close {iid}: assignee is "
                f"{assignee or '-'}, actor is {self.actor}; reclaim or use --force")
        self.calls.append(("close", iid, reason))
        self.rows[iid]["status"] = "closed"

    def defer(self, iid):
        self.calls.append(("defer", iid))
        self.rows[iid]["status"] = "deferred"

    def create(self, title, *, parent, labels, description, type="task"):
        iid = f"new{len([r for r in self.rows if r.startswith('new')]) + 1}"
        self.calls.append(("create", iid, title, parent, tuple(labels)))
        self.add(iid, type=type, parent=parent,
                 labels=[x for x in labels if x != f"spec:{NAME}"],
                 description=description)
        self.rows[iid]["title"] = title
        return iid

    def dep_add(self, issue, blocker):
        self.calls.append(("dep_add", issue, blocker))
        self.rows[issue]["blocked_by"].append(blocker)

    def writes(self):
        return [c for c in self.calls if c[0] not in ("list", "ready")]


class CountingBoard(FakeBoard):
    """FakeBoard that records ``show`` in ``calls`` as well, so a read count
    is a whole count (claunch-cc1j6). ``FakeBoard.writes`` treats ``show`` as
    a read, so the plain class leaves it out to keep ``writes`` meaning
    changes to the board."""

    def show(self, iid):
        self.calls.append(("show", iid))
        return super().show(iid)


#: The board methods a scheduler read uses; the writes are update/comment.
READS = ("list", "show", "ready")


def milestone_board(scopes=("s1", "s2", "s3"), planner=PLANNER, board=None):
    b = board if board is not None else FakeBoard()
    # The repository is the board's (claunch-2qae0); the epic does not record it.
    b.repo = str(planner.get("repo") or "")
    body =(f"## 목표\nM1\n\n{workspec_import.PLANNER_HEADING}\n"
            + workspec_import.planner_block(planner))
    b.add("E", type="epic", ref=milestone.epic_ref(NAME), description=body)
    for i, s in enumerate(scopes):
        b.add(s, parent="E", ref=f"spec:{NAME}:{s}", priority=i)
    b.add("check", type="chore", parent="E", labels=["human"],
          ref=f"spec:{NAME}:check", blocked_by=scopes)
    return b


# --------------------------------------------------------------------------- #
# the epic (③)
# --------------------------------------------------------------------------- #

def test_the_epic_is_found_by_its_external_ref_and_its_planner_read():
    b = milestone_board()
    assert milestone.find_epic(b, NAME)["id"] == "E"
    assert milestone.planner_of(b, "E") == PLANNER


def test_no_epic_is_an_error_and_nothing_is_written():
    b = FakeBoard()
    with pytest.raises(milestone.MilestoneError, match="import the milestone spec"):
        milestone.state(b, NAME)
    assert b.writes() == []


def test_two_epics_with_one_ref_is_an_error():
    b = milestone_board()
    b.add("E2", type="epic", ref=milestone.epic_ref(NAME))
    with pytest.raises(milestone.MilestoneError, match="one milestone has one epic"):
        milestone.find_epic(b, NAME)


# --------------------------------------------------------------------------- #
# the fixed query
# --------------------------------------------------------------------------- #

def test_the_ready_query_is_the_one_fixed_line():
    args = milestone.ready_args("E")
    assert args == ["ready", "--parent", "E", "--unassigned", "--type", "task",
                    "--sort", "priority", "--limit", "0"]
    assert "--recursive" not in args and "--epic" not in args


def test_state_assigns_in_priority_order_and_counts_blocked_scopes():
    b = milestone_board()
    b.rows["s3"]["blocked_by"] = ["s1"]
    st = milestone.state(b, NAME)
    assert st["next"] == "assign"
    assert st["ready"] == ["s1", "s2"] and st["blocked"] == ["s3"]
    assert st["check"] == "check"


def test_state_ranks_by_priority_whatever_the_querys_order():
    """The ready rows' order is the board query's, and the query sorts by
    priority (``ready_args``). When the two disagree the lower priority number
    goes first: the dispatcher's order does not ride on the query's."""
    b = milestone_board()
    real_ready = b.ready

    def shuffled(epic):
        return list(reversed(real_ready(epic)))

    b.ready = shuffled
    assert [r["id"] for r in b.ready("E")] == ["s3", "s2", "s1"]
    assert milestone.state(b, NAME)["ready"] == ["s1", "s2", "s3"]


def test_state_breaks_an_even_priority_by_created_order():
    """Two scopes of one priority go out oldest first (the spec orders a
    milestone's frames topologically, so creation order is that order)."""
    b = milestone_board()
    for s in ("s1", "s2", "s3"):
        b.rows[s]["priority"] = 2
    # The query answers in the opposite of the creation order.
    real_ready = b.ready
    b.ready = lambda epic: list(reversed(real_ready(epic)))
    assert milestone.state(b, NAME)["ready"] == ["s1", "s2", "s3"]


def test_an_untimed_or_unranked_ready_row_sorts_last_and_never_raises():
    """A row the query returns without ``created_at`` or with a priority that
    is not a number still ranks: no time -> after the timed rows, no number
    -> after every ranked one, and rows alike on both go by id. Comparing a
    ``None`` with an int raises, so the rank reads neither raw."""
    b = milestone_board()
    for s in ("s1", "s2", "s3"):
        b.rows[s]["priority"] = 2
    # s1 has a time, s2 none: the timed row leads.
    del b.rows["s2"]["created_at"]
    b.rows["s3"]["priority"] = None
    real_ready = b.ready
    b.ready = lambda epic: list(reversed(real_ready(epic)))
    assert milestone.state(b, NAME)["ready"] == ["s1", "s2", "s3"]
    # Two untimed rows of one priority go by id.
    del b.rows["s1"]["created_at"]
    assert milestone.state(b, NAME)["ready"] == ["s1", "s2", "s3"]
    b.rows["s2"]["created_at"] = "2026-01-01T00:00:02Z"
    assert milestone.state(b, NAME)["ready"] == ["s2", "s1", "s3"]
    # A numeric string is not a number: it ranks with the unnumbered, last.
    b.rows["s1"]["priority"] = "1"
    assert milestone.state(b, NAME)["ready"] == ["s2", "s3", "s1"]
    b.rows["s1"]["priority"] = 1
    assert milestone.state(b, NAME)["ready"] == ["s1", "s2", "s3"]


def _bd_board(path: Path):
    """Rows on the initialized bd board in ``path``: epic -> scope ->
    grandchild, a comment on the epic. ``bd`` is what ``claunch beads`` runs
    (``cli_beads.BINARY``)."""
    env = {**os.environ, "BD_NON_INTERACTIVE": "1"}

    def bd(*args):
        out = subprocess.run(["bd", *args, "--json"], cwd=path, env=env, check=True,
                             capture_output=True, text=True, timeout=60).stdout
        data = json.loads(out) if out.strip() else None
        return data[0] if isinstance(data, list) and data else data

    lab = f"spec:{NAME}"
    epic = bd("create", "epic", "--type", "epic", "--labels", lab,
              "--external-ref", milestone.epic_ref(NAME))["id"]
    scope = bd("create", "scope", "--type", "task", "--parent", epic,
               "--labels", lab, "--external-ref", f"spec:{NAME}:s1")["id"]
    grand = bd("create", "grand", "--type", "task", "--parent", scope,
               "--labels", lab)["id"]
    bd("comments", "add", epic, "MILESTONE NOTE: on the epic")
    return epic, scope, grand


class BdBoard(milestone.CliBoard):
    """CliBoard over ``bd`` itself, so the query and ``show`` are the
    binary's answers."""

    def run(self, args):
        proc = subprocess.run(["bd", *args, "--json"], cwd=self.cwd,
                              env={**os.environ, "BD_NON_INTERACTIVE": "1"},
                              capture_output=True, text=True, check=True, timeout=60)
        return json.loads(proc.stdout) if proc.stdout.strip() else None


class CountingBdBoard(BdBoard):
    """BdBoard that keeps every ``bd`` run it made (claunch-cc1j6)."""

    def __init__(self, cwd):
        super().__init__(cwd)
        self.calls = []

    def run(self, args):
        self.calls.append(list(args))
        return super().run(args)


needs_bd = pytest.mark.skipif(shutil.which("bd") is None, reason="bd is not installed")


@pytest.fixture(scope="module")
def _built_bd_board(tmp_path_factory):
    """``_bd_board`` built once per module: ``bd init`` alone is ~19 s on this
    machine, and both real-board tests below only read the board. Each test
    gets its own copy (``bd_board``), so neither sees what the other did."""
    from _bd_template import board_dir, copy_board

    # The board starts as a copy of the run's one initialized board
    # (``tests/_bd_template.py``); only the rows are this module's.
    path = copy_board(tmp_path_factory,
                      board_dir(tmp_path_factory, "bd-board-template"))
    return path, _bd_board(path)


@pytest.fixture
def bd_board(_built_bd_board, tmp_path, tmp_path_factory):
    """A copy of the module's board in ``tmp_path / "board"`` (on
    ``/dev/shm`` where ``tests/_bd_template.py`` puts boards) and its ids.
    A copied board is a board of its own: measured, an issue created in the
    copy is not in the original, and nothing in ``.beads`` names the path."""
    from _bd_template import board_dir, release

    src, ids = _built_bd_board
    dest = board_dir(tmp_path_factory, "board", fallback=tmp_path / "board")
    shutil.copytree(src, dest, dirs_exist_ok=True)
    yield dest, ids
    release(dest)


@needs_bd
def test_the_fixed_query_returns_no_grandchild_on_a_real_board(bd_board):
    tmp_path, (epic, scope, grand) = bd_board
    board = CountingBdBoard(str(tmp_path))
    # bd 1.3.4's --parent is "descendants": the raw query carries the grandchild,
    # so the direct-children filter in milestone.ready is what keeps it out.
    assert grand in [r["id"] for r in board.ready(epic)]
    assert [r["id"] for r in milestone.ready(board, NAME)] == [scope]
    st = milestone.state(board, NAME)
    assert st["ready"] == [scope] and grand not in sum(
        (st[k] for k in ("ready", "blocked", "active", "closed")), [])
    # claunch-cc1j6, measured on this board: the body asked bd 11 times
    # before the snapshot (ready 1, milestone.ready 4, state 6) and 7 after
    # (1, 3, 3) -- 3 there is what a state read now costs.
    assert len(board.calls) == 7, [c[:2] for c in board.calls]


@needs_bd
def test_show_carries_dependents_and_comments_on_a_real_bd_board(bd_board):
    """claunch-wlf4x: bd 1.3.4's ``show --json`` leaves both out unless asked,
    and the milestone then reads 0 scopes and ``next=done``."""
    tmp_path, (epic, scope, _) = bd_board
    board = CountingBdBoard(str(tmp_path))
    row = board.show(epic)
    assert scope in [d.get("id") for d in row.get("dependents") or []]
    assert "MILESTONE NOTE: on the epic" in [c.get("text") for c in row.get("comments") or []]
    st = milestone.state(board, NAME)
    assert st["scopes"] == 1 and st["next"] == "assign"
    # The answer without the flags -- what CliBoard.show asked before the fix.
    bare = board.run(["show", epic])
    bare = bare[0] if isinstance(bare, list) else bare
    assert not bare.get("dependents") and not bare.get("comments")
    # claunch-cc1j6, measured on this board: 8 runs before the snapshot
    # (show 1, state 6, the bare show 1) and 5 after (1, 3, 1).
    assert len(board.calls) == 5, [c[:2] for c in board.calls]


def test_cli_board_show_asks_bd_for_dependents_and_comments(monkeypatch):
    asked = []
    board = milestone.CliBoard("/nowhere")
    monkeypatch.setattr(board, "run", lambda args: asked.append(args) or [{"id": "e"}])
    assert board.show("e") == {"id": "e"}
    assert asked == [["show", "e", "--include-dependents", "--brief-deps",
                      "--include-comments"]]


# ----------------------------------------- a failed claunch beads says why (claunch-khksb)

def _beads_proc(rc, stdout="", stderr=""):
    return subprocess.CompletedProcess(["claunch", "beads"], rc, stdout=stdout, stderr=stderr)


def _beads_fails(monkeypatch, *procs):
    """CliBoard.run over stand-in subprocess answers, one per call."""
    answers = iter(procs)
    seen = []

    def run(args, **kw):
        seen.append((args, kw))
        return next(answers)
    monkeypatch.setattr(milestone.subprocess, "run", run)
    return milestone.CliBoard("/nowhere"), seen


def test_a_beads_failure_with_no_output_still_names_the_exit_code(monkeypatch):
    """The integrate incident (claunch-khksb): 'claunch beads list failed: '
    with nothing after the colon, the process killed with empty output."""
    board, seen = _beads_fails(monkeypatch, _beads_proc(1))
    with pytest.raises(milestone.MilestoneError) as exc:
        board.list_label("milestone")
    assert str(exc.value) == "claunch beads list failed (exit 1)"
    assert seen[0][0][3:] == ["beads", "list", "--all", "--limit", "0", "--label", "milestone", "--json"]


def test_a_beads_failure_carries_the_stderr_tail_and_the_exit_code(monkeypatch):
    board, _ = _beads_fails(monkeypatch, _beads_proc(2, stdout="on stdout", stderr="line one\nboom line"))
    with pytest.raises(milestone.MilestoneError) as exc:
        board.run(["show", "x"])
    assert str(exc.value) == "claunch beads show failed (exit 2): line one\nboom line"


def test_a_beads_failure_with_empty_stderr_falls_back_to_stdout(monkeypatch):
    board, _ = _beads_fails(monkeypatch, _beads_proc(1, stdout="progress\nthe last line", stderr="  \n"))
    with pytest.raises(milestone.MilestoneError) as exc:
        board.run(["list"])
    assert str(exc.value) == "claunch beads list failed (exit 1): progress\nthe last line"


def test_a_beads_failure_killed_by_a_signal_names_it(monkeypatch):
    board, _ = _beads_fails(monkeypatch, _beads_proc(-15))
    with pytest.raises(milestone.MilestoneError) as exc:
        board.run(["list"])
    assert str(exc.value) == "claunch beads list failed (exit -15, signal 15)"


def test_a_beads_failure_on_a_windows_status_code_prints_it_in_hex(monkeypatch):
    board, _ = _beads_fails(monkeypatch, _beads_proc(0xC000013A))
    with pytest.raises(milestone.MilestoneError) as exc:
        board.run(["list"])
    assert "(exit 0xC000013A)" in str(exc.value)


def test_a_beads_failure_keeps_only_a_bounded_tail_of_the_output(monkeypatch):
    lines = [f"line {i} " + "x" * 400 for i in range(12)]
    board, _ = _beads_fails(monkeypatch, _beads_proc(1, stderr="\n".join(lines)))
    with pytest.raises(milestone.MilestoneError) as exc:
        board.run(["list"])
    msg = str(exc.value)
    detail = msg.split(": ", 1)[1]
    assert len(msg) <= len("claunch beads list failed (exit 1): ") + milestone.BEADS_FAILURE_CHARS
    got = detail.splitlines()
    assert len(got) == milestone.BEADS_FAILURE_LINES
    assert all(len(line) <= milestone.BEADS_FAILURE_LINE_CHARS for line in got)
    assert got[-1].startswith("line 11 ") and "line 6 " not in detail


def test_a_beads_failure_keeps_the_end_when_the_tail_is_longer_than_the_cap(monkeypatch):
    stderr = "\n".join(["z" * 300] * 4 + ["y" * 190 + "THE END"])
    board, _ = _beads_fails(monkeypatch, _beads_proc(1, stderr=stderr))
    with pytest.raises(milestone.MilestoneError) as exc:
        board.run(["list"])
    detail = str(exc.value).split(": ", 1)[1]
    assert len(detail) == milestone.BEADS_FAILURE_CHARS and detail.endswith("THE END")


# --------------------------------------------------------------------------- #
# assignment (⑥ the check is never assigned)
# --------------------------------------------------------------------------- #

def test_assign_writes_the_assignee_and_one_comment():
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1", by="sched")
    assert b.rows["s1"]["assignee"] == "w1"
    assert b.rows["s1"]["comments"] == ["MILESTONE ASSIGNED: w1 (by sched)"]


def test_concurrency_one_holds_the_second_scope():
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    st = milestone.state(b, NAME)
    assert st["next"] == "wait" and st["active"] == ["s1"]
    with pytest.raises(milestone.MilestoneError, match="concurrency 1"):
        milestone.assign(b, NAME, "s2", "w2")
    assert milestone.state(b, NAME, concurrency=2)["next"] == "assign"


def test_the_human_check_is_never_assigned():
    b = milestone_board()
    for s in ("s1", "s2", "s3"):
        b.rows[s]["status"] = "closed"
    with pytest.raises(milestone.MilestoneError, match="human check is never assigned"):
        milestone.assign(b, NAME, "check", "w1")
    assert b.rows["check"]["assignee"] is None
    assert "check" not in milestone.state(b, NAME)["ready"]


def test_a_grandchild_is_not_a_scope_to_assign():
    b = milestone_board()
    b.add("s1.1", parent="s1")
    with pytest.raises(milestone.MilestoneError, match="not a direct child"):
        milestone.assign(b, NAME, "s1.1", "w1")


# --------------------------------------------------------------------------- #
# ready 0 is not done; the confirm request (⑥)
# --------------------------------------------------------------------------- #

def test_ready_zero_with_a_deferred_scope_waits_and_refuses_confirm():
    b = milestone_board()
    b.rows["s1"]["status"] = b.rows["s2"]["status"] = "closed"
    b.rows["s3"]["status"] = "deferred"
    st = milestone.state(b, NAME)
    assert st["ready"] == [] and st["next"] == "wait" and st["deferred"] == ["s3"]
    with pytest.raises(milestone.MilestoneError, match="'wait'"):
        milestone.request_confirm(b, NAME)
    assert b.rows["check"]["comments"] == []


def test_a_decision_wait_scope_refuses_confirm():
    b = milestone_board()
    b.rows["s1"]["status"] = b.rows["s2"]["status"] = "closed"
    b.rows["s3"]["assignee"] = "w1"
    milestone.mark_decision(b, NAME, "s3", "http://planner/design/7")
    assert milestone.state(b, NAME)["next"] == "wait"
    with pytest.raises(milestone.MilestoneError):
        milestone.request_confirm(b, NAME)
    assert b.rows["check"]["comments"] == []


def test_confirm_is_requested_once_when_every_scope_is_closed():
    b = milestone_board()
    for s in ("s1", "s2", "s3"):
        b.rows[s]["status"] = "closed"
    assert milestone.state(b, NAME)["next"] == "confirm"
    assert milestone.request_confirm(b, NAME, "abc123")["requested"] is True
    assert milestone.request_confirm(b, NAME, "abc123")["requested"] is False
    # A new HEAD (a follow-up scope merged after 「문제 있음」) asks again.
    assert milestone.request_confirm(b, NAME, "def456")["requested"] is True
    assert milestone.request_confirm(b, NAME, "def456")["requested"] is False
    assert b.rows["check"]["comments"] == [
        f"CONFIRM REQUESTED @ {h}\n- build: build not run (the epic records no build_command)"
        "\n- play: not-run"
        for h in ("abc123", "def456")]
    b.rows["check"]["status"] = "closed"
    assert milestone.state(b, NAME)["next"] == "done"


# --------------------------------------------------------------------------- #
# one call reads the board once per question (claunch-cc1j6)
# --------------------------------------------------------------------------- #
# On the real bd board each read is a process plus a query, about 1.1 s
# (tests/test_milestone.py's two real-board tests measured 11 and 8 reads
# before this change). The scheduler asks the epic's label list and its show
# from find_epic, again from children and again from clerk_checks, so one
# answer used to cost six reads.

def _reads(b):
    return [c[0] for c in b.calls if c[0] in READS]


def test_one_state_read_asks_each_board_question_once():
    b = milestone_board(board=CountingBoard())
    milestone.state(b, NAME)
    assert _reads(b) == ["list", "show", "ready"]


def test_one_ready_read_asks_each_board_question_once():
    b = milestone_board(board=CountingBoard())
    milestone.ready(b, NAME)
    assert _reads(b) == ["list", "show", "ready"]


def test_one_assign_asks_each_board_question_once_before_it_writes():
    b = milestone_board(board=CountingBoard())
    milestone.assign(b, NAME, "s1", "w1")
    assert _reads(b) == ["list", "show", "ready"]
    assert [c[0] for c in b.calls if c[0] not in READS] == ["update", "comment"]


def test_one_scope_rows_read_asks_each_scope_once():
    b = milestone_board(board=CountingBoard())
    milestone.scope_rows(b, NAME)
    # The epic once (its list and show are shared with find_epic and
    # children), then one show per scope -- not the epic again per scope.
    assert [c for c in b.calls if c[0] == "show"] == [
        ("show", "E"), ("show", "s1"), ("show", "s2"), ("show", "s3")]


class BulkBoard(CountingBoard):
    """CountingBoard with :meth:`milestone.CliBoard.show_many` (claunch-44l5z)."""

    fail_bulk = False

    def show_many(self, iids):
        self.calls.append(("show_many", tuple(iids)))
        if self.fail_bulk:
            raise milestone.MilestoneError("bulk show failed")
        return {i: FakeBoard.show(self, i) for i in iids if i in self.rows}


def test_scope_rows_reads_every_scope_in_one_bulk_show():
    """claunch-44l5z: a show per scope was a process per scope; a milestone of
    thirty scopes held a daemon worker for over twenty minutes."""
    b = milestone_board(board=BulkBoard())
    rows = milestone.scope_rows(b, NAME)
    assert [c for c in b.calls if c[0] in ("show", "show_many")] == [
        ("show", "E"), ("show_many", ("s1", "s2", "s3"))]
    assert rows == milestone.scope_rows(milestone_board(board=CountingBoard()), NAME)


def test_a_failed_bulk_show_falls_back_to_one_show_per_scope():
    b = milestone_board(board=BulkBoard())
    b.fail_bulk = True
    rows = milestone.scope_rows(b, NAME)
    assert [c for c in b.calls if c[0] == "show"] == [
        ("show", "E"), ("show", "s1"), ("show", "s2"), ("show", "s3")]
    assert rows == milestone.scope_rows(milestone_board(board=CountingBoard()), NAME)


def test_cli_board_show_many_names_the_ids_in_chunks(monkeypatch):
    asked = []
    board = milestone.CliBoard("/nowhere")
    monkeypatch.setattr(board, "SHOW_MANY_CHUNK", 2)
    monkeypatch.setattr(board, "run", lambda args: asked.append(args) or [
        {"id": i} for i in args[1:] if not i.startswith("-") and i != "gone"])
    assert board.show_many(["a", "b", "a", "gone"]) == {"a": {"id": "a"}, "b": {"id": "b"}}
    flags = ["--include-dependents", "--brief-deps", "--include-comments"]
    assert asked == [["show", "a", "b", *flags], ["show", "gone", *flags]]


@needs_bd
def test_show_many_answers_what_show_answers_on_a_real_bd_board(bd_board):
    tmp_path, (epic, scope, grand) = bd_board
    board = CountingBdBoard(str(tmp_path))
    got = board.show_many([epic, scope, grand])
    assert len(board.calls) == 1
    for iid in (epic, scope, grand):
        assert got[iid] == board.show(iid)


# --------------------------------------------------------------------------- #
# the whole board from one export (claunch-nczcp)
# --------------------------------------------------------------------------- #

def _export_row(iid, *, status="open", deps=(), created="2026-01-01T00:00:00Z", **kw):
    """A row as ``bd export`` writes it: the edges the issue holds, counts 0."""
    return {"_type": "issue", "id": iid, "title": f"t-{iid}", "status": status,
            "priority": 2, "issue_type": kw.pop("type", "task"), "labels": [f"spec:{NAME}"],
            "comments": [], "created_at": created, "dependency_count": 0,
            "dependent_count": 0,
            "dependencies": [{"issue_id": iid, "depends_on_id": o, "type": t,
                              "created_at": created} for o, t in deps], **kw}


def test_export_rows_become_the_rows_show_answers_edge_by_edge():
    """Each nested row is the other issue's brief: a closed blocker keeps
    its status, an edge to another board's issue (``external:``) is left out
    as ``show`` leaves it out, and the dependents are the same edges read from the other end, in the
    order those issues were made."""
    rows = [_export_row("E", type="epic", created="2026-01-01T00:00:01Z"),
            _export_row("old", status="closed", created="2026-01-01T00:00:02Z"),
            _export_row("s2", deps=[("E", "parent-child")], created="2026-01-01T00:00:04Z"),
            _export_row("s1", deps=[("E", "parent-child"), ("old", "blocks"),
                                    ("external:other:x1", "blocks")], created="2026-01-01T00:00:03Z"),
            {"_type": "memory", "id": "m1"}]
    listed, shown = milestone.show_rows_from_export(rows)
    assert [r["id"] for r in listed] == ["E", "old", "s2", "s1"]
    assert all("_type" not in r for r in listed)
    brief = {"created_at": milestone._BRIEF_DATE, "updated_at": milestone._BRIEF_DATE}
    assert shown["s1"]["dependencies"] == [
        {"id": "E", "title": "t-E", "status": "open", "priority": 2, "issue_type": "epic",
         **brief, "dependency_type": "parent-child"},
        {"id": "old", "title": "t-old", "status": "closed", "priority": 2,
         "issue_type": "task", **brief, "dependency_type": "blocks"}]
    assert (shown["s1"]["parent"], shown["s1"]["dependency_count"],
            shown["s1"]["dependent_count"]) == ("E", 3, 0), "bd counts the edge it leaves out"
    assert "dependents" not in shown["s1"]
    assert [(d["id"], d["status"], d["dependency_type"]) for d in shown["E"]["dependents"]] == [
        ("s1", "open", "parent-child"), ("s2", "open", "parent-child")]
    assert [(d["id"], d["dependency_type"]) for d in shown["old"]["dependents"]] == [
        ("s1", "blocks")]
    assert "dependencies" not in shown["E"] and "parent" not in shown["E"]
    assert shown["E"]["dependent_count"] == 2


def test_a_row_whose_dependency_the_export_left_out_is_read_by_show():
    """The export leaves out a message (wisp) that ``show`` still lists as a
    dependency, and writes a gate that ``list --all`` leaves out (bd 1.3.4,
    review of claunch-nczcp): the row that depends on the missing issue is
    not answered from the export, and the gate is shown but not listed."""
    rows = [_export_row("E", type="epic"),
            _export_row("g", type="gate"),
            _export_row("s1", deps=[("E", "parent-child"), ("g", "blocks")]),
            _export_row("s2", deps=[("E", "parent-child"), ("bd-wisp-1", "blocks")])]
    listed, shown = milestone.show_rows_from_export(rows)
    assert [r["id"] for r in listed] == ["E", "s1", "s2"]
    assert sorted(shown) == ["E", "g", "s1"]
    assert [d["id"] for d in shown["s1"]["dependencies"]] == ["E", "g"]


class ExportBoard(BulkBoard):
    """BulkBoard with :meth:`milestone.CliBoard.export_rows`: the export is
    what ``show`` of every row answers, so the two read paths agree and the
    tests below see which one the snapshot took."""

    fail_export = False

    def export_rows(self):
        self.calls.append(("export",))
        if self.fail_export:
            raise milestone.MilestoneError("export refused")
        return ([dict(r) for r in self.rows.values()],
                {i: FakeBoard.show(self, i) for i in self.rows})


def _wide(n, board):
    return milestone_board(scopes=tuple(f"s{i}" for i in range(n)), board=board)


def test_a_read_of_fewer_ids_than_the_bound_keeps_the_bulk_show():
    n = milestone.EXPORT_MIN_IDS - 1
    b = _wide(n, ExportBoard())
    milestone.scope_rows(b, NAME)
    assert ("export",) not in b.calls
    assert [c[0] for c in b.calls if c[0] in ("show", "show_many")] == ["show", "show_many"]


def test_a_read_of_the_bound_reads_the_board_once_by_export():
    n = milestone.EXPORT_MIN_IDS
    b = _wide(n, ExportBoard())
    rows = milestone.scope_rows(b, NAME)
    # The epic's own show (its children) comes before the scopes are known.
    assert [c for c in b.calls if c[0] in ("export", "show", "show_many")] == [
        ("show", "E"), ("export",)]
    assert rows == milestone.scope_rows(_wide(n, CountingBoard()), NAME)


def test_a_failed_export_falls_back_to_the_bulk_show():
    n = milestone.EXPORT_MIN_IDS
    b = _wide(n, ExportBoard())
    b.fail_export = True
    rows = milestone.scope_rows(b, NAME)
    assert [c[0] for c in b.calls if c[0] in ("export", "show", "show_many")] == [
        "show", "export", "show_many"]
    assert rows == milestone.scope_rows(_wide(n, CountingBoard()), NAME)


def test_a_loaded_snapshot_answers_every_read_and_lists_from_the_export():
    b = milestone_board(board=ExportBoard())
    snap = milestone._snapshot(b)
    assert snap.load_board() is True and snap.load_board() is True
    st = milestone.state(snap, NAME)
    rows = milestone.scope_rows(snap, NAME)
    assert [c for c in b.calls if c[0] in ("export", "show", "show_many", "list")] == [("export",)]
    plain = milestone_board(board=CountingBoard())
    assert st == milestone.state(plain, NAME)
    assert rows == milestone.scope_rows(milestone_board(board=CountingBoard()), NAME)


def test_scopes_the_export_cannot_answer_are_read_by_the_bulk_show():
    n = milestone.EXPORT_MIN_IDS
    b = _wide(n, ExportBoard())
    real = b.export_rows

    def export_rows():
        listed, shown = real()
        del shown["s3"], shown["s7"]
        return listed, shown
    b.export_rows = export_rows
    rows = milestone.scope_rows(b, NAME)
    assert [c for c in b.calls if c[0] in ("export", "show", "show_many")] == [
        ("show", "E"), ("export",), ("show_many", ("s3", "s7"))]
    assert rows == milestone.scope_rows(_wide(n, CountingBoard()), NAME)


def test_cli_board_export_reads_a_scratch_file_and_removes_it(monkeypatch, tmp_path):
    tmp_path = tmp_path / "scratch"
    tmp_path.mkdir()
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(tmp_path))
    asked = []

    def run(args):
        asked.append(list(args))
        Path(args[2]).write_text(
            json.dumps(_export_row("a")) + "\n\nnot json\n"
            + json.dumps(_export_row("b", deps=[("a", "blocks")])) + "\n", encoding="utf-8")
    board = milestone.CliBoard("/nowhere")
    monkeypatch.setattr(board, "run", run)
    listed, shown = board.export_rows()
    assert [a[:2] for a in asked] == [["export", "-o"]] and len(asked[0]) == 3
    assert Path(asked[0][2]).parent == tmp_path and not Path(asked[0][2]).exists()
    assert [r["id"] for r in listed] == ["a", "b"]
    assert shown["a"]["dependents"][0]["id"] == "b"
    monkeypatch.setattr(board, "run", lambda args: None)
    with pytest.raises(milestone.MilestoneError, match="no issues"):
        board.export_rows()
    assert list(tmp_path.iterdir()) == []


@needs_bd
def test_export_rows_answer_what_show_answers_on_a_real_bd_board(bd_board):
    """Field by field against bd's own ``show``, with a closed blocker and
    an edge to an issue the board does not hold; the scope rows and the
    state agree on both paths."""
    tmp_path, (epic, scope, grand) = bd_board
    env = {**os.environ, "BD_NON_INTERACTIVE": "1"}

    def bd(*args):
        out = subprocess.run(["bd", *args, "--json"], cwd=tmp_path, env=env, check=True,
                             capture_output=True, text=True, timeout=60).stdout
        data = json.loads(out) if out.strip() else None
        return data[0] if isinstance(data, list) and data else data
    old = bd("create", "old blocker", "--type", "task")["id"]
    bd("dep", "add", scope, old)
    bd("close", old, "--reason", "done")
    bd("dep", "add", scope, "external:other-board:cap")
    board = CountingBdBoard(str(tmp_path))
    _listed, shown = board.export_rows()
    ids = [epic, scope, grand, old]
    got = board.show_many(ids)
    for iid in ids:
        want = {k: v for k, v in got[iid].items() if k != "revision"
                and not k.startswith("epic_")}
        have = dict(shown[iid])
        for key in ("dependencies",):
            want[key] = sorted(want.get(key) or [], key=lambda d: d["id"])
            have[key] = sorted(have.get(key) or [], key=lambda d: d["id"])
        assert have == want, iid
    assert any(d["id"] == old and d["status"] == "closed"
               for d in shown[scope]["dependencies"])
    snap = milestone._snapshot(board)
    assert snap.load_board()
    plain = milestone._snapshot(CountingBdBoard(str(tmp_path)))
    assert milestone.scope_rows(snap, NAME) == milestone.scope_rows(plain, NAME)
    assert milestone.state(snap, NAME) == milestone.state(plain, NAME)


def test_the_snapshot_answers_what_the_plain_reads_answer(monkeypatch):
    """The memoized path returns the same answer in full, not a summary of
    it. A mutation that hands the first answer to every question reds this
    one; the count tests are what a mutation that keeps no answer reds."""
    memoized = milestone.state(milestone_board(board=CountingBoard()), NAME)
    monkeypatch.setattr(milestone, "_snapshot", lambda board: board)
    plain = milestone.state(milestone_board(board=CountingBoard()), NAME)
    assert memoized == plain


def test_scope_rows_answers_the_same_under_the_snapshot(monkeypatch):
    rows = milestone.scope_rows(milestone_board(board=CountingBoard()), NAME)
    monkeypatch.setattr(milestone, "_snapshot", lambda board: board)
    assert milestone.scope_rows(milestone_board(board=CountingBoard()), NAME) == rows


def test_assign_answers_and_writes_the_same_under_the_snapshot(monkeypatch):
    a = milestone_board(board=CountingBoard())
    got = milestone.assign(a, NAME, "s1", "w1")
    b = milestone_board(board=CountingBoard())
    monkeypatch.setattr(milestone, "_snapshot", lambda board: board)
    assert milestone.assign(b, NAME, "s1", "w1") == got
    writes = [c for c in a.calls if c[0] not in READS]
    assert writes == [c for c in b.calls if c[0] not in READS]


# --------------------------------------------------------------------------- #
# decisions (⑦)
# --------------------------------------------------------------------------- #

def test_a_decision_wait_scope_stays_and_another_scope_proceeds():
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    milestone.mark_decision(b, NAME, "s1", "http://planner/design/7")
    st = milestone.state(b, NAME)
    assert st["decision"] == ["s1"] and st["active"] == []
    assert st["next"] == "assign"
    milestone.assign(b, NAME, "s2", "w2")
    st = milestone.state(b, NAME)
    assert st["decision"] == ["s1"] and st["active"] == ["s2"]
    assert b.rows["s1"]["comments"][-1] == "DECISION WAIT: http://planner/design/7"
    assert b.rows["s1"]["status"] == "open" and b.rows["s1"]["assignee"] == "w1"


def test_nothing_in_the_milestone_cli_answers_a_decision():
    import argparse
    from claude_launcher import cli_milestone
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers())
    verbs = set(p._subparsers._group_actions[0].choices["milestone"]
                ._subparsers._group_actions[0].choices)
    assert verbs == {"epic", "state", "ready", "assign", "integrate", "fail",
                     "decision", "hold", "adopt", "outside", "confirm", "worktree", "planner",
                     "build", "land", "freeze", "base", "gds6", "publish", "check",
                     "request", "unlock", "dep", "workers", "reconcile", "verify",
                     "scope-checkout", "scope-prune", "awaiting-integrate",
                     "deferred-clear"}
    assert not verbs & {"answer", "approve", "reject", "skip", "next"}


# --------------------------------------------------------------------------- #
# failures
# --------------------------------------------------------------------------- #

def test_repeated_failures_defer_at_the_limit_and_unreachable_is_apart():
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    for _ in range(5):
        out = milestone.record_failure(b, NAME, "s1", "unreachable", "no answer")
    assert out["deferred"] is False and out["unreachable"] == 5
    assert b.rows["s1"]["status"] == "open"
    milestone.record_failure(b, NAME, "s1", "worker", "tests red", limit=2)
    out = milestone.record_failure(b, NAME, "s1", "candidate", "@ x", limit=2)
    assert out["deferred"] is True and b.rows["s1"]["status"] == "deferred"
    assert b.rows["s1"]["comments"][-1].startswith("DEFERRED: 2 failure(s)")


# --------------------------------------------------------------------------- #
# integrate (④) -- a real git repository
# --------------------------------------------------------------------------- #

def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t",
                           "-c", "user.email=t@t", *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def commit(cwd, name, msg):
    (Path(cwd) / name).write_text(name, encoding="utf-8")
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", msg)
    return git(cwd, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    """master: a.txt. The integration branch (its own worktree) adds c.txt
    after the worker branched; the worker adds b.txt. Each tree alone passes
    the test; only the merge (b and c together) fails it."""
    main = tmp_path / "repo"
    main.mkdir()
    git(main, "init", "-q", "-b", "master")
    base = commit(main, "a.txt", "a")
    git(main, "branch", "milestone/shelter-M1")
    git(main, "checkout", "-q", "-b", "worker")
    worker = commit(main, "b.txt", "worker adds b")
    git(main, "checkout", "-q", "master")
    wt = tmp_path / "integration"
    out = milestone.ensure_worktree({**PLANNER, "repo": str(main)}, str(wt))
    assert out["created"] and out["head"] == base
    commit(wt, "c.txt", "integration adds c")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    return {"main": main, "wt": wt, "base": base, "worker": worker,
            "scratch": scratch}


#: A temporary candidate/base checkout in ``git worktree list`` (claunch-5psuz).
_TEMP_CHECKOUT = re.compile(r"[\\/][cb]-[0-9a-f]{6}\s")


def _py(code: str) -> str:
    """A shell command running ``code`` under this interpreter.

    ``milestone._run_test`` runs its command with ``shell=True``, so the shell
    is cmd.exe on Windows and sh elsewhere; sh syntax (``! { ...; }``, ``;``
    between commands, ``exit``, ``sleep``) does not mean the same in cmd.exe.
    A double-quoted interpreter path and ``-c`` program read the same in both
    as long as ``code`` holds no double quote, ``$`` or backtick.
    """
    assert not set(code) & set('"$`'), code
    return f'"{sys.executable}" -c "{code}"'


# Passes exactly when b.txt and c.txt are not both present.
BOTH_FAIL = _py("import os, sys; "
                "sys.exit(os.path.isfile('b.txt') and os.path.isfile('c.txt'))")

# Passes exactly when b.txt and c.txt are both present (only the merge has
# both). ``test -f`` is no cmd.exe builtin: on Windows it runs only while
# Git's usr\bin (test.exe) is on PATH, so a daemon started without it failed
# every landing test at once (claunch-jtiaw.1.1).
BOTH_PASS = _py("import os, sys; "
                "sys.exit(not (os.path.isfile('b.txt') and os.path.isfile('c.txt')))")


def _integrate(b, repo, test, **kw):
    return milestone.integrate(
        b, NAME, "s1", worktree=str(repo["wt"]), branch="milestone/shelter-M1",
        worker_sha=repo["worker"], base_sha=repo["base"], test_cmd=test,
        scratch=str(repo["scratch"]), **kw)


def test_a_failing_candidate_leaves_the_ref_and_the_scope(repo):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    head = git(repo["wt"], "rev-parse", "HEAD")
    # The worker's own verdict passes on its own tree.
    git(repo["main"], "checkout", "-q", "worker")
    assert subprocess.run(BOTH_FAIL, shell=True, cwd=repo["main"]).returncode == 0
    git(repo["main"], "checkout", "-q", "master")
    out = _integrate(b, repo, BOTH_FAIL)
    assert out["result"] == "failed" and out["stage"] == "test"
    assert git(repo["wt"], "rev-parse", "refs/heads/milestone/shelter-M1") == head
    assert b.rows["s1"]["status"] == "open" and b.rows["s1"]["assignee"] == "w1"
    assert not any(c[0] == "close" for c in b.calls)
    assert b.rows["s1"]["comments"][-1].startswith(f"MERGE CANDIDATE FAILED: @ {head[:12]}")
    # The temporary candidate worktree is gone.
    assert list(repo["scratch"].iterdir()) == []
    assert not _TEMP_CHECKOUT.search(git(repo["wt"], "worktree", "list"))


def test_a_passing_candidate_moves_the_branch_closes_and_records_three_shas(repo):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    head = git(repo["wt"], "rev-parse", "HEAD")
    out = _integrate(b, repo, BOTH_PASS)
    assert out["result"] == "merged"
    new = git(repo["wt"], "rev-parse", "refs/heads/milestone/shelter-M1")
    assert new == out["merge"] != head
    assert git(repo["wt"], "rev-parse", f"{new}^1") == head
    assert git(repo["wt"], "rev-parse", f"{new}^2") == repo["worker"]
    assert b.rows["s1"]["status"] == "closed"
    note = b.rows["s1"]["comments"][-1]
    assert note.startswith("MILESTONE MERGED")
    for sha in (repo["base"], repo["worker"], new):
        assert sha in note


def test_a_partial_result_or_an_open_reconcile_is_held_without_writes(repo):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    before = len(b.writes())
    head = git(repo["wt"], "rev-parse", "HEAD")
    assert _integrate(b, repo, _py("pass"), partial=True)["result"] == "held"
    b.rows["s1"]["labels"].append(milestone.LABEL_RECONCILE)
    assert _integrate(b, repo, _py("pass"))["result"] == "held"
    assert len(b.writes()) == before
    assert git(repo["wt"], "rev-parse", "HEAD") == head


def test_the_integration_worktree_must_hold_the_branch(repo):
    git(repo["wt"], "checkout", "-q", "--detach")
    with pytest.raises(milestone.MilestoneError, match="not milestone/shelter-M1"):
        _integrate(milestone_board(), repo, _py("pass"))


def test_a_merge_conflict_is_a_candidate_failure_a_person_deferred_at_the_limit(repo):
    """The issue's evidence criterion: a conflict that blocks the automatic
    merge sends the scope to the repeat-failure rule. The conflict is the same
    counter as a failing candidate test (``kind=candidate``), and the third one
    defers the scope -- the ref and the scope's status stay as they were."""
    # The integration branch and the worker both rewrite the same line.
    (repo["wt"] / "a.txt").write_text("integration\n", encoding="utf-8")
    git(repo["wt"], "commit", "-q", "-am", "integration rewrites a.txt")
    git(repo["main"], "checkout", "-q", "worker")
    (repo["main"] / "a.txt").write_text("worker\n", encoding="utf-8")
    git(repo["main"], "add", "a.txt")
    git(repo["main"], "commit", "-q", "-m", "worker rewrites a.txt")
    repo["worker"] = git(repo["main"], "rev-parse", "HEAD")
    git(repo["main"], "checkout", "-q", "master")

    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    head = git(repo["wt"], "rev-parse", "HEAD")
    first = _integrate(b, repo, _py("pass"))
    assert first["result"] == "failed" and first["stage"] == "merge"
    assert first["kind"] == "candidate" and first["counted"] == 1
    assert first["deferred"] is False
    assert git(repo["wt"], "rev-parse", "refs/heads/milestone/shelter-M1") == head
    assert b.rows["s1"]["status"] == "open"

    # The same candidate again counts once (claunch-7rmck); each new worker
    # result that still conflicts is a new candidate and counts.
    assert _integrate(b, repo, _py("pass"))["counted"] == 1
    for i in (2, 3):
        git(repo["main"], "checkout", "-q", "worker")
        (repo["main"] / "a.txt").write_text(f"worker {i}\n", encoding="utf-8")
        git(repo["main"], "commit", "-q", "-am", f"worker rewrites a.txt again ({i})")
        repo["worker"] = git(repo["main"], "rev-parse", "HEAD")
        git(repo["main"], "checkout", "-q", "master")
        third = _integrate(b, repo, _py("pass"))
    assert third["counted"] == 3 and third["deferred"] is True
    assert b.rows["s1"]["status"] == "deferred"
    assert b.rows["s1"]["comments"][-1].startswith("DEFERRED: 3 failure(s)")
    assert b.rows["s1"]["comments"][1].startswith(f"MERGE CANDIDATE FAILED: @ {head[:12]}")
    assert git(repo["wt"], "rev-parse", "refs/heads/milestone/shelter-M1") == head
    assert not any(c[0] == "close" for c in b.calls)


def test_a_head_moved_during_the_test_merges_nothing_and_says_run_again(repo):
    """The HEAD-stays-put contract beside the candidate test: a scope that
    lands while the candidate runs does not get overwritten. The integration
    ref is left where it was and the result says the run is stale."""
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    head = git(repo["wt"], "rev-parse", "HEAD")
    # The test command itself commits in the integration worktree, so HEAD
    # moves between reading it and the fast-forward.
    mover = _py(f"import subprocess, sys; subprocess.run(['git', '-C', {str(repo['wt'])!r}, "
                "'-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', "
                "'--allow-empty', '-m', 'moved'], check=True)")
    out = _integrate(b, repo, mover)
    assert out["result"] == "stale" and out["candidate"] and out["head"] == head
    # The test command's own commit is the only thing on the ref: integrate
    # did not fast-forward it to the merge candidate.
    tip = git(repo["wt"], "rev-parse", "refs/heads/milestone/shelter-M1")
    assert tip != out["candidate"] and tip != head
    assert b.rows["s1"]["status"] == "open"
    assert not any(c[0] == "close" for c in b.calls)


def test_ensure_worktree_reuses_and_refuses_another_branch(repo, tmp_path):
    planner = {**PLANNER, "repo": str(repo["main"])}
    again = milestone.ensure_worktree(planner, str(repo["wt"]))
    assert again["created"] is False
    with pytest.raises(milestone.MilestoneError, match="not a worktree of"):
        milestone.ensure_worktree({**planner, "integration_branch": "other"},
                                  str(repo["wt"]))


# --------------------------------------------------------------------------- #
# the candidate test (claunch-nb3vu)
# --------------------------------------------------------------------------- #

def _pool_test(repo, steps, **block):
    """Commit ``.claunch/pool.yaml`` with a ``test`` block on the integration branch."""
    import yaml

    path = Path(repo["wt"]) / ".claunch" / "pool.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump({"test": {"steps": steps, **block}}), encoding="utf-8")
    git(repo["wt"], "add", ".claunch/pool.yaml")
    git(repo["wt"], "commit", "-q", "-m", "pool test")


def _platform(monkeypatch, name):
    from claude_launcher import tree_setup

    monkeypatch.setattr(tree_setup, "os_name", lambda: name)


FAIL = _py("import sys; sys.exit(1)")


def test_the_epics_candidate_test_wins_over_pool_yaml(repo):
    _pool_test(repo, [{"default": FAIL}])
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    assert _integrate(b, repo, BOTH_PASS)["result"] == "merged"


def test_an_empty_epic_value_runs_the_pool_yaml_test_of_this_platform(repo, monkeypatch):
    _pool_test(repo, [{"linux": BOTH_PASS, "windows": FAIL, "macos": FAIL}])
    for name, result in (("linux", "merged"), ("windows", "failed")):
        b = milestone_board()
        milestone.assign(b, NAME, "s1", "w1")
        _platform(monkeypatch, name)
        out = _integrate(b, repo, "")
        assert out["result"] == result, name
        if result == "failed":
            # FAIL fails on the integration branch alone too (claunch-7rmck).
            assert out["stage"] == "test-base" and out["uncounted"] is True
            assert FAIL in b.rows["s1"]["comments"][-1]
        # Each platform from the same HEAD: left merged, the branch would be
        # this scope's merge already, which a re-call recovers (claunch-bcbtp).
        git(repo["wt"], "reset", "-q", "--hard", out["head"])


def test_a_pool_yaml_default_runs_where_the_platform_names_nothing(repo, monkeypatch):
    _pool_test(repo, [{"windows": FAIL, "default": BOTH_PASS}])
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    _platform(monkeypatch, "macos")
    assert _integrate(b, repo, "")["result"] == "merged"


def test_a_candidate_nothing_ran_on_is_refused_not_merged(repo, monkeypatch):
    _pool_test(repo, [{"windows": BOTH_PASS}, {"windows": BOTH_PASS}])
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    head = git(repo["wt"], "rev-parse", "HEAD")
    _platform(monkeypatch, "linux")
    with pytest.raises(milestone.MilestoneError, match="no candidate test on linux"):
        _integrate(b, repo, "")
    assert git(repo["wt"], "rev-parse", "refs/heads/milestone/shelter-M1") == head
    assert b.rows["s1"]["status"] == "open"
    assert not any(c[0] == "close" for c in b.calls)
    assert list(repo["scratch"].iterdir()) == []


def test_no_epic_value_and_no_pool_test_is_refused_naming_both_places(repo):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    with pytest.raises(milestone.MilestoneError) as exc:
        _integrate(b, repo, "")
    assert exc.value.args[0].index("pool.yaml") < exc.value.args[0].index("candidate_test=")
    assert b.rows["s1"]["status"] == "open"


def test_a_malformed_pool_test_is_refused_with_the_reason(repo):
    _pool_test(repo, [{"solaris": "x"}])
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    with pytest.raises(milestone.MilestoneError, match=r"test\.steps\[1\]: unknown key\(s\) solaris"):
        _integrate(b, repo, "")
    assert b.rows["s1"]["status"] == "open"


def test_pool_yaml_steps_run_in_order_and_stop_at_the_first_failure(repo, tmp_path):
    marker = tmp_path / "second-ran"
    touch = _py(f"open(r'{marker}', 'w').close()")
    _pool_test(repo, [{"default": FAIL}, {"default": touch}])
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    out = _integrate(b, repo, "")
    assert out["result"] == "failed" and out["stage"] == "test-base"
    assert not marker.exists()
    git(repo["wt"], "reset", "-q", "--hard", out["head"])
    _pool_test(repo, [{"default": BOTH_PASS}, {"default": touch}])
    assert _integrate(b, repo, "")["result"] == "merged"
    assert marker.exists()


# --------------------------------------------------------------------------- #
# ③ a Fleet launch run again with the same spec name: the same epic
# --------------------------------------------------------------------------- #

class ImportedBoard:
    """milestone's board methods over the import's FakeBackend, so the
    epic the scheduler finds is the one ``claunch spec import`` made."""

    def __init__(self, fake):
        self.fake = fake

    def _row(self, i):
        return {"id": i["id"], "title": i.get("title"), "issue_type": i.get("type"),
                "status": "open", "labels": list(i.get("labels") or []),
                "assignee": i.get("assignee"), "external_ref": i.get("external_ref")}

    def list_label(self, label):
        return [self._row(i) for i in self.fake.issues.values()
                if label in (i.get("labels") or [])]

    def show(self, iid):
        row = {**self._row(self.fake.issues[iid]),
               "description": self.fake.issues[iid].get("description", "")}
        row["dependents"] = [{"id": i["id"], "dependency_type": "parent-child"}
                             for i in self.fake.issues.values() if i.get("parent") == iid]
        return row

    def ready(self, epic):
        return [r for r in self.list_label("spec:shelter-m1")
                if self.fake.issues[r["id"]].get("parent") == epic
                and r["issue_type"] == "task" and not r["assignee"]
                and not self.fake.issues[r["id"]]["deps"]]


def test_a_fleet_launch_again_with_the_same_spec_name_works_the_same_epic():
    from claude_launcher import fleet, workspec_import as wi
    from test_workspec_import import FakeBackend
    from test_workspec_milestone import milestone_spec

    fake = FakeBackend()
    wi.execute(milestone_spec(), fake)
    board = ImportedBoard(fake)
    epic = milestone.find_epic(board, "shelter-m1")["id"]
    before = dict(fake.issues)
    preset = fleet.load(fleet.BUILTIN[fleet.MILESTONE_NAME])
    for run in ("fleet-milestone-a", "fleet-milestone-b"):
        out = fleet.expand(preset, {"task": "", "workspace": "w",
                                    "inputs": {"spec": "shelter-m1",
                                               "candidate_test": "./gradlew test"},
                                    "default_profile": "sr", "name": run})
        assert out["spec"]["issues"] == []
        root = out["spec"]["agents"][0]
        assert root["inputs"]["spec"] == "shelter-m1"
        wi.execute(out["spec"], fake)
        assert milestone.find_epic(board, "shelter-m1")["id"] == epic
    assert fake.issues.keys() == before.keys()
    epics = [i for i in fake.issues.values()
             if i.get("external_ref") == milestone.epic_ref("shelter-m1")]
    assert len(epics) == 1
    assert milestone.state(board, "shelter-m1")["ready"] == [
        fake.find_issues("spec:shelter-m1")["spec:shelter-m1:F1"]["id"]]


# --------------------------------------------------------------------------- #
# a question to the user holds the scope; adopting old commits is the user's
# (claunch-60fzx, gds6-szil.24.2)
# --------------------------------------------------------------------------- #

def _iso(seconds_from_now):
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds_from_now)) \
        .strftime("%Y-%m-%dT%H:%M:%SZ")


def test_a_held_scope_is_not_merged_or_closed_until_released(repo):
    """The first run merged a scope at 23:28 while the user's answer to a
    question about it came at 23:31."""
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    out = milestone.hold(b, NAME, "s1", "fresh design or reuse run.be8ffcc6df5c?")
    assert out == {"scope": "s1", "held": True, "changed": True}
    assert milestone.LABEL_HOLD in b.rows["s1"]["labels"]
    assert b.rows["s1"]["comments"][-1].startswith("HOLD: fresh design")
    head = git(repo["wt"], "rev-parse", "HEAD")
    before = len(b.writes())
    held = _integrate(b, repo, BOTH_PASS)
    assert held["result"] == "held" and "question to the user" in held["why"]
    assert len(b.writes()) == before and b.rows["s1"]["status"] == "open"
    assert git(repo["wt"], "rev-parse", "HEAD") == head
    st = milestone.state(b, NAME)
    assert st["held"] == ["s1"] and "s1" not in st["active"]
    assert st["assignments"] == {"w1": ["s1"]}
    milestone.hold(b, NAME, "s1", "fresh design", release=True, by="s7326")
    assert milestone.LABEL_HOLD not in b.rows["s1"]["labels"]
    assert b.rows["s1"]["comments"][-1] == "HOLD RELEASED: fresh design (by s7326)"
    assert _integrate(b, repo, BOTH_PASS)["result"] == "merged"


def test_a_leftover_decision_wait_names_its_label_and_the_command_that_clears_it(repo, monkeypatch, capsys):
    """claunch-blpc2: shelter-zero-2-c6c's integrate answered held "it waits
    on a decision"; the hold list did not have it and hold --release did not
    free it -- a decision-wait label was left on the scope."""
    import shlex
    from claude_launcher import cli_milestone
    monkeypatch.setattr(cli_milestone, "_wake_scheduler", lambda spec, text: {"nudged": ["sched"], "why": ""})
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    milestone.mark_decision(b, NAME, "s1", "http://planner/design/7")
    milestone.hold(b, NAME, "s1", "fresh design?")
    clear = "claunch milestone decision s1 --spec shelter-M1 --clear"
    assert milestone.decision_clear_command(NAME, "s1") == clear
    # 1. integrate names the label and the command (the hold label is behind it)
    held = _integrate(b, repo, BOTH_PASS)
    assert held["result"] == "held" and held["label"] == milestone.LABEL_DECISION
    assert held["clear"] == clear
    assert held["why"] == f"it waits on a decision (label decision-wait; clear with: {clear})"
    # 3. state's text lists the decision scope with its label and command
    assert _cli(monkeypatch, b, "state", "--spec", NAME) == 0
    assert f"\n  s1: decision-wait -- clear with: {clear}" in capsys.readouterr().out
    # 2. hold --release frees the hold, says the decision wait stays, keeps it
    assert _cli(monkeypatch, b, "hold", "s1", "--spec", NAME, "--release") == 0
    printed = capsys.readouterr().out
    assert "s1: released" in printed
    assert f"still waiting on a decision (label decision-wait), not released by hold: {clear}" in printed
    assert milestone.LABEL_HOLD not in b.rows["s1"]["labels"]
    assert milestone.LABEL_DECISION in b.rows["s1"]["labels"]
    out = milestone.hold(b, NAME, "s1", release=True)
    assert out["decision_wait"] is True and out["clear"] == clear
    # the printed command parses and clears the label; then it integrates
    argv = shlex.split(clear)
    assert argv[:2] == ["claunch", "milestone"]
    assert _cli(monkeypatch, b, *argv[2:]) == 0
    assert milestone.LABEL_DECISION not in b.rows["s1"]["labels"]
    assert milestone.hold(b, NAME, "s1", release=True)["decision_wait"] is False
    assert "clear" not in milestone.hold(b, NAME, "s1", release=True)
    assert _integrate(b, repo, BOTH_PASS)["result"] == "merged"


def test_a_hold_without_a_decision_wait_keeps_its_why():
    b = milestone_board()
    milestone.hold(b, NAME, "s1", "split s1?")
    out = milestone.integrate(b, NAME, "s1", worktree="", branch="milestone/shelter-M1",
                              worker_sha="0" * 40, base_sha="0" * 40, test_cmd="", scratch="")
    assert out == {"scope": "s1", "result": "held",
                   "why": "the scheduler holds it: a question to the user is open"}


def test_an_assigned_held_scope_takes_no_room_under_concurrency():
    """claunch-uaham: holding an assigned scope refused the next assignment
    with '1 scope(s) in progress already, concurrency 1'."""
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1", concurrency=1)
    b.rows["s1"]["labels"].append(milestone.LABEL_RECONCILE)
    milestone.hold(b, NAME, "s1", "split s1?")
    st = milestone.state(b, NAME, concurrency=1)
    assert st["next"] == "assign" and st["ready"][0] == "s2"
    assert st["held"] == ["s1"] and st["active"] == [] and st["reconcile"] == []
    assert "s1" not in st["blocked"] and "s1" not in st["ready"]
    assert st["assignments"] == {"w1": ["s1"]}
    milestone.assign(b, NAME, "s2", "w2", concurrency=1)
    st = milestone.state(b, NAME, concurrency=1)
    assert st["active"] == ["s2"] and st["next"] == "wait"
    assert st["assignments"] == {"w1": ["s1"], "w2": ["s2"]}
    # Released, it holds its room again.
    milestone.hold(b, NAME, "s1", release=True)
    assert sorted(milestone.state(b, NAME, concurrency=1)["active"]) == ["s1", "s2"]


def test_a_held_unassigned_scope_is_not_ready_and_a_hold_needs_a_reason():
    b = milestone_board()
    with pytest.raises(milestone.MilestoneError, match="--reason is required"):
        milestone.hold(b, NAME, "s1", " ")
    milestone.hold(b, NAME, "s1", "split s1?")
    st = milestone.state(b, NAME)
    assert "s1" not in st["ready"] and "s1" in st["blocked"] and st["held"] == ["s1"]
    with pytest.raises(milestone.MilestoneError, match="not ready"):
        milestone.assign(b, NAME, "s1", "w1")
    assert milestone.hold(b, NAME, "s1", release=True)["changed"] is True
    assert "s1" in milestone.state(b, NAME)["ready"]
    # Releasing what is not held writes nothing.
    n = len(b.writes())
    assert milestone.hold(b, NAME, "s1", release=True)["changed"] is False
    assert len(b.writes()) == n


def test_commits_authored_before_the_assignment_are_held_until_adopted(repo):
    """The worker adopted three commits from 23.8 into an 11-14 scope."""
    b = milestone_board()
    b.clock = _iso(3600)  # assigned an hour after the worker's commit
    milestone.assign(b, NAME, "s1", "w1")
    b.clock = None
    head = git(repo["wt"], "rev-parse", "HEAD")
    before = len(b.writes())
    out = _integrate(b, repo, BOTH_PASS)
    assert out["result"] == "held" and out["older"] == [repo["worker"]]
    assert "claunch milestone adopt s1" in out["why"]
    assert len(b.writes()) == before and git(repo["wt"], "rev-parse", "HEAD") == head
    with pytest.raises(milestone.MilestoneError, match="--by"):
        milestone.adopt(b, NAME, "s1", [repo["worker"][:12]], by="")
    with pytest.raises(milestone.MilestoneError, match="SHAs"):
        milestone.adopt(b, NAME, "s1", ["not-a-sha"], by="user")
    milestone.adopt(b, NAME, "s1", [repo["worker"][:12]], by="user")
    assert b.rows["s1"]["comments"][-1] == \
        f"ADOPT APPROVED: {repo['worker'][:12]} (by user)"
    assert _integrate(b, repo, BOTH_PASS)["result"] == "merged"


def test_commits_made_after_the_assignment_merge_without_approval(repo):
    b = milestone_board()
    b.clock = _iso(-3600)  # assigned an hour before the worker's commit
    milestone.assign(b, NAME, "s1", "w1")
    assert milestone.assigned_at(b, "s1") is not None
    assert _integrate(b, repo, BOTH_PASS)["result"] == "merged"


def test_a_refused_design_waits_on_the_user_with_its_reason():
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    milestone.mark_decision(
        b, NAME, "s1", "http://planner/delivery/f1",
        reason="open old run run.be8ffcc6df5c · created 2026-11-10 · 설계 기준 — 실측 없음")
    assert b.rows["s1"]["comments"][-1] == (
        "DECISION WAIT: http://planner/delivery/f1 — open old run "
        "run.be8ffcc6df5c · created 2026-11-10 · 설계 기준 — 실측 없음")
    assert milestone.state(b, NAME)["decision"] == ["s1"]


# --------------------------------------------------------------------------- #
# the epic's planner values: the one place a test command is changed
# (claunch-dwwyx, requirement 6)
# --------------------------------------------------------------------------- #

def _cli(monkeypatch, board, *argv):
    import argparse
    from claude_launcher import cli_milestone
    monkeypatch.setattr(cli_milestone, "_board", lambda _args: board)
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers())
    args = p.parse_args(["milestone", *argv])
    return args.func(args)


def test_set_planner_rewrites_the_epic_block_and_comments_the_change():
    b = milestone_board(planner={**PLANNER, "candidate_test": "make t"})
    out = milestone.set_planner(b, NAME, {"candidate_test": "make smoke"}, by="s9")
    assert out == {"epic": "E", "changed": [
        {"key": "candidate_test", "old": "make t", "new": "make smoke"}]}
    assert milestone.planner_of(b, "E") == {**PLANNER, "candidate_test": "make smoke"}
    # the rest of the body is kept
    assert b.rows["E"]["description"].startswith("## 목표\nM1\n")
    note = b.rows["E"]["comments"][-1]
    assert note.startswith("PLANNER CHANGED by s9: candidate_test: 'make t' -> 'make smoke'")
    assert "다시 import" in note
    # the same value again writes nothing
    before = len(b.writes())
    assert milestone.set_planner(b, NAME, {"candidate_test": "make smoke"}, by="s9")["changed"] == []
    assert len(b.writes()) == before


def test_set_planner_refuses_identity_keys_empty_values_and_no_author():
    b = milestone_board()
    for changes, by, needle in [({"project": "x"}, "s9", "project cannot be changed"),
                                ({"candidate_test": " "}, "s9", "an empty value"),
                                ({"candidate_test": "t"}, "", "--by")]:
        with pytest.raises(milestone.MilestoneError, match=needle):
            milestone.set_planner(b, NAME, changes, by=by)
    assert b.writes() == []


def test_an_edited_epic_is_refused_by_the_next_import_of_the_same_spec():
    """The edit is visible: the rerun check names the planner difference."""
    b = milestone_board(planner={**PLANNER, "candidate_test": "make t"})
    milestone.set_planner(b, NAME, {"candidate_test": "make smoke"}, by="s9")
    rec = workspec_import.recorded_planner(b.rows["E"]["description"])
    from claude_launcher import workspec
    assert rec != workspec.planner_record({**PLANNER, "candidate_test": "make t"})
    assert rec == workspec.planner_record({**PLANNER, "candidate_test": "make smoke"})


def test_the_planner_verb_shows_and_changes_the_epic(monkeypatch, capsys):
    b = milestone_board(planner={**PLANNER, "candidate_test": "make t"})
    assert _cli(monkeypatch, b, "planner", "--spec", NAME) == 0
    assert "candidate_test: make t" in capsys.readouterr().out
    assert _cli(monkeypatch, b, "planner", "--spec", NAME, "--by", "s9",
                "--set", "candidate_test=uv run pytest -q", "--set", "base_branch=main") == 0
    assert capsys.readouterr().out.strip() == "E: candidate_test changed, base_branch changed"
    got = milestone.planner_of(b, "E")
    assert (got["candidate_test"], got["base_branch"]) == ("uv run pytest -q", "main")
    assert _cli(monkeypatch, b, "planner", "--spec", NAME, "--by", "s9", "--set", "nokey") == 1
    assert "write key=value" in capsys.readouterr().err


def test_integrate_takes_no_test_flag(monkeypatch, capsys):
    with pytest.raises(SystemExit):
        _cli(monkeypatch, milestone_board(), "integrate", "s1", "--spec", NAME,
             "--worktree", "/w", "--worker-sha", "a", "--base-sha", "b", "--test", "make t")
    capsys.readouterr()


# --------------------------------------------------------------------------- #
# after integration: engine build, landing on master, freeze (claunch-mrfkg)
# --------------------------------------------------------------------------- #

def _landing_board(repo, **planner):
    b = milestone_board(scopes=("s1",), planner={**PLANNER, "repo": str(repo["main"]),
                                                 **planner})
    milestone.assign(b, NAME, "s1", "w1")
    out = _integrate(b, repo, BOTH_PASS)
    assert out["result"] == "merged"
    return b, out["merge"]


def _land(b, repo, **kw):
    return milestone.land(b, NAME, worktree=str(repo["wt"]), scratch=str(repo["scratch"]),
                          **kw)


def _approve(b, repo, *, request=True):
    """A person's approval at the HEADs there now (the Fleet card's press)."""
    if request:
        milestone.request_confirm(b, NAME, git(repo["wt"], "rev-parse", "HEAD"))
    rec = milestone.check_request(b, NAME)
    return milestone.approve_check(b, NAME, head=rec["integration_head"],
                                   master=rec["master_head"], by="person (dashboard)",
                                   build_not_run_ok=True)


def _with_origin(repo, tmp_path):
    bare = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "master", str(bare))
    git(repo["main"], "remote", "add", "origin", str(bare))
    git(repo["main"], "push", "-q", "origin", "master")
    git(repo["main"], "fetch", "-q", "origin")
    return bare


def test_an_epic_with_no_landing_value_reads_as_local_and_the_batch_keeps_its_mode():
    b = milestone_board()
    assert milestone.landing_mode(b, "E", PLANNER) == {"mode": "local", "source": "default"}
    assert milestone.landing_mode(b, "E", {**PLANNER, "landing": "squash"})["mode"] == "local"
    pr = milestone_board(planner={**PLANNER, "landing": "pr"})
    assert milestone.fix_landing_mode(pr, NAME) == {"mode": "pr", "source": "planner",
                                                    "recorded": True}
    # The epic's value changes mid-batch: the batch keeps pr.
    milestone.set_planner(pr, NAME, {"landing": "local"}, by="u")
    assert milestone.landing_mode(pr, "E", milestone.planner_of(pr, "E"))["mode"] == "pr"
    assert milestone.fix_landing_mode(pr, NAME)["recorded"] is False
    with pytest.raises(milestone.MilestoneError, match="landing is one of"):
        milestone.set_planner(pr, NAME, {"landing": "squash"}, by="u")


def test_a_build_failure_is_compile_or_environment():
    assert milestone.classify_build("fatal error C1060: compiler is out of heap space") \
        == "environment"
    assert milestone.classify_build("The paging file is too small for this operation "
                                    "to complete. (1455)") == "environment"
    assert milestone.classify_build("error C3859: Failed to create virtual memory") \
        == "environment"
    assert milestone.classify_build("Foo.cpp(1455): error C2065: undeclared") == "compile"


def test_local_landing_merges_no_ff_records_on_master_and_pushes_nothing(repo, tmp_path):
    bare = _with_origin(repo, tmp_path)
    b, merge = _landing_board(repo)
    old = git(repo["main"], "rev-parse", "master")
    head = git(repo["wt"], "rev-parse", "HEAD")
    # The milestone does not land until a person approves the play check.
    assert milestone.request_confirm(b, NAME, head)["requested"] is True
    assert "- build: build not run (the epic records no build_command)" in \
        b.rows["check"]["comments"][-1].split("\n")
    held = _land(b, repo)
    assert held["result"] == "held" and held["unapproved"] is True
    assert "승인 기록 없음" in held["why"] and milestone.APPROVE_WHERE in held["why"]
    assert git(repo["main"], "rev-parse", "master") == old
    aid = _approve(b, repo, request=False)["approval"]
    out = _land(b, repo)
    assert out["result"] == "landed" and out["mode"] == "local"
    master = git(repo["main"], "rev-parse", "master")
    assert out["master"] == master != old
    assert git(repo["main"], "rev-parse", f"{master}^1") == old
    assert git(repo["main"], "rev-parse", f"{master}^2") == head
    # The main checkout that holds master was moved with it, and is clean.
    assert git(repo["main"], "status", "--porcelain") == ""
    assert (repo["main"] / "b.txt").exists()
    assert out["push_pending"] == 4  # a's successors: c, worker b, merge, land
    assert git(bare, "rev-parse", "master") == old  # nothing was pushed
    note = b.rows["s1"]["comments"][-1]
    assert note.splitlines()[0] == "MILESTONE ON MASTER"
    assert f"- master: {master}" in note and f"- merge: {merge}" in note
    assert "- push pending: 4 commits" in b.rows["E"]["comments"][-1]
    # The completion is on the check, which the landing closed.
    assert out["approval"] == aid
    assert f"CONFIRM LANDED {aid} {master}" in b.rows["check"]["comments"]
    assert b.rows["check"]["status"] == "closed"
    assert milestone.check_request(b, NAME)["state"] == "landed"
    # Again: nothing more is written.
    n = len(b.writes())
    assert _land(b, repo)["again"] is True and len(b.writes()) == n


def test_local_landing_with_a_failed_build_asks_for_no_play_check(repo):
    b, _ = _landing_board(repo, build_command=_py(
        "import sys; print('error C2065: x', file=sys.stderr); sys.exit(2)"))
    head = git(repo["wt"], "rev-parse", "HEAD")
    with pytest.raises(milestone.MilestoneError, match="no engine build recorded"):
        milestone.request_confirm(b, NAME, head)
    out = milestone.build(b, NAME, worktree=str(repo["wt"]))
    assert out["result"] == "failed" and out["kind"] == "compile"
    assert b.rows["E"]["comments"][-1].startswith(f"ENGINE BUILD FAILED (compile) @ {head}")
    with pytest.raises(milestone.MilestoneError, match="build failed"):
        milestone.request_confirm(b, NAME, head)
    assert b.rows["check"]["comments"] == []
    assert _land(b, repo)["result"] == "held"


def test_an_environment_shortage_is_reported_apart_and_a_passing_build_is_named(repo):
    b, _ = _landing_board(repo, build_command=_py(
        "import sys; print('fatal error C1076', file=sys.stderr); sys.exit(2)"))
    head = git(repo["wt"], "rev-parse", "HEAD")
    out = milestone.build(b, NAME, worktree=str(repo["wt"]))
    assert out["kind"] == "environment"
    assert "범위 실패로 세지 않는다" in b.rows["E"]["comments"][-1]
    assert milestone.failures(b, "s1") == {"counted": 0, "unreachable": 0, "play": 0,
                                          "repeated": 0, "retracted": 0}
    milestone.set_planner(b, NAME, {"build_command": _py("pass")}, by="u")
    assert milestone.build(b, NAME, worktree=str(repo["wt"]))["result"] == "passed"
    milestone.request_confirm(b, NAME, head)
    assert f"- build: passed @ {head}" in b.rows["check"]["comments"][-1].split("\n")


def test_a_build_that_prints_and_then_times_out_is_a_failed_build(repo):
    # TimeoutExpired hands back the partial output as bytes even under
    # text=True; the helper decodes it instead of raising TypeError on
    # ``stdout + "\n"`` (review of 002aa0e25).
    p = milestone._run_test(
        _py("import sys, time; print('partial', flush=True); "
            "print('e', file=sys.stderr, flush=True); time.sleep(5)"),
        str(repo["wt"]), 1)
    assert p.returncode == 124 and isinstance(p.stdout, str) and "partial" in p.stdout
    assert isinstance(p.stderr, str) and p.stderr.endswith("timed out after 1s")
    b, _ = _landing_board(repo, build_command=_py(
        "import time; print('x', flush=True); time.sleep(5)"))
    head = git(repo["wt"], "rev-parse", "HEAD")
    out = milestone.build(b, NAME, worktree=str(repo["wt"]), timeout=1)
    assert out["result"] == "failed"
    last = b.rows["E"]["comments"][-1]
    assert last.startswith("ENGINE BUILD FAILED (") and f"@ {head}" in last
    assert "timed out after 1s" in last


class FakeForge:
    def __init__(self):
        self.created = []
        self.state = {"state": "OPEN", "merge_commit": ""}

    def create(self, *, base, head, title, body):
        self.created.append((base, head))
        return f"https://git.example/pr/{len(self.created)}"

    def view(self, url):
        return dict(self.state)


def _squash_on_origin(bare, tmp_path, branch="milestone/shelter-M1"):
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(bare), str(clone))
    git(clone, "merge", "--squash", f"origin/{branch}")
    git(clone, "commit", "-q", "-m", "squash")
    git(clone, "push", "-q", "origin", "master")
    return git(clone, "rev-parse", "HEAD")


def test_pr_landing_pushes_opens_detects_a_squash_merge_and_brings_master_up(repo, tmp_path):
    bare = _with_origin(repo, tmp_path)
    b, merge = _landing_board(repo, landing="pr")
    _approve(b, repo)
    head = git(repo["wt"], "rev-parse", "HEAD")
    forge = FakeForge()
    out = _land(b, repo, forge=forge)
    assert out["result"] == "pr-open" and out["opened"] is True
    assert forge.created == [("master", "milestone/shelter-M1")]
    assert git(bare, "rev-parse", "milestone/shelter-M1") == head
    assert b.rows["E"]["comments"][-1] == f"MILESTONE PR: {out['url']} @ {head}"
    assert _land(b, repo, forge=forge)["result"] == "pr-open"
    assert len(forge.created) == 1
    squash = _squash_on_origin(bare, tmp_path)
    forge.state = {"state": "MERGED", "merge_commit": squash}
    out = _land(b, repo, forge=forge)
    assert out["result"] == "landed" and out["master"] == squash
    note = b.rows["s1"]["comments"][-1]
    assert f"- master: {squash}" in note and f"- merge: {merge}" in note
    # Local master was brought up to the remote's.
    assert git(repo["main"], "rev-parse", "master") == squash
    assert milestone.base_master({**PLANNER, "repo": str(repo["main"])}, "pr")["sha"] == squash


def test_a_pr_closed_without_merging_is_told_once_and_nothing_is_discarded(repo, tmp_path):
    _with_origin(repo, tmp_path)
    b, _ = _landing_board(repo, landing="pr")
    _approve(b, repo)
    forge = FakeForge()
    url = _land(b, repo, forge=forge)["url"]
    old = git(repo["main"], "rev-parse", "master")
    forge.state = {"state": "CLOSED", "merge_commit": ""}
    out = _land(b, repo, forge=forge)
    assert out["result"] == "pr-closed" and out["url"] == url
    assert b.rows["E"]["comments"][-1].startswith(f"MILESTONE PR CLOSED: {url}")
    n = len(b.writes())
    assert _land(b, repo, forge=forge)["result"] == "pr-closed" and len(b.writes()) == n
    assert git(repo["main"], "rev-parse", "master") == old
    assert not any(c.startswith("MILESTONE ON MASTER") for c in b.rows["s1"]["comments"])
    assert b.rows["s1"]["status"] == "closed"  # the scope result stays
    again = _land(b, repo, forge=forge, new_pr=True)
    assert again["result"] == "pr-open" and len(forge.created) == 2


def test_pr_landing_with_a_failed_build_asks_for_no_play_check(repo):
    b, _ = _landing_board(repo, landing="pr", build_command="exit 3")
    head = git(repo["wt"], "rev-parse", "HEAD")
    assert milestone.build(b, NAME, worktree=str(repo["wt"]))["result"] == "failed"
    with pytest.raises(milestone.MilestoneError, match="build failed"):
        milestone.request_confirm(b, NAME, head)
    forge = FakeForge()
    assert _land(b, repo, forge=forge)["result"] == "held" and forge.created == []


class _Res:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self.body.encode()


def test_freeze_posts_the_milestone_after_it_is_on_master(repo):
    b, _ = _landing_board(repo)
    sent = []

    def poster(url, body, timeout):
        sent.append((url, body))
        return _Res(json.dumps({"ok": True, "frozen": ["r1", "r2"], "already": []}))

    with pytest.raises(milestone.MilestoneError, match="land the milestone first"):
        milestone.freeze(b, NAME, by="sched", poster=poster)
    assert sent == []
    _approve(b, repo)
    _land(b, repo)
    out = milestone.freeze(b, NAME, by="sched", poster=poster)
    assert out["result"] == "frozen" and out["frozen"] == ["r1", "r2"]
    assert sent == [("http://127.0.0.1:4317/w/w/api/rule-ledger/freeze",
                     {"milestone": "M1", "by": "sched"})]
    assert b.rows["E"]["comments"][-1].startswith("MILESTONE FROZEN: frozen 2, already 0")


def test_a_refused_or_unreachable_freeze_is_reported(repo):
    import io
    import urllib.error
    b, _ = _landing_board(repo)
    _approve(b, repo)
    _land(b, repo)

    def refused(url, body, timeout):
        raise urllib.error.HTTPError(url, 409, "conflict", {},
                                     io.BytesIO(b'{"error":"scope open"}'))

    out = milestone.freeze(b, NAME, by="sched", poster=refused)
    assert out["result"] == "refused" and out["status"] == 409
    assert b.rows["E"]["comments"][-1].startswith("MILESTONE FREEZE REFUSED: HTTP 409")

    def down(url, body, timeout):
        raise urllib.error.URLError("refused")

    assert milestone.freeze(b, NAME, by="sched", poster=down)["result"] == "unreachable"


# --------------------------------------------------------------------------- #
# the play check as a person's approval (claunch-f92qg)
# --------------------------------------------------------------------------- #

def _requested(repo, **planner):
    b, _ = _landing_board(repo, **planner)
    milestone.request_confirm(b, NAME, git(repo["wt"], "rev-parse", "HEAD"))
    return b


def test_closing_the_check_without_an_approval_merges_nothing(repo):
    b = _requested(repo)
    old = git(repo["main"], "rev-parse", "master")
    b.rows["check"]["status"] = "closed"
    out = _land(b, repo)
    assert out["result"] == "held" and out["unapproved"] is True
    assert "승인 기록 없음" in out["why"] and "closed without an approval" in out["why"]
    assert git(repo["main"], "rev-parse", "master") == old
    assert not any(c.startswith("MILESTONE ON MASTER") for c in b.rows["s1"]["comments"])
    assert milestone.check_request(b, NAME)["state"] == "closed-unapproved"


def test_the_request_record_carries_heads_build_scopes_and_mode(repo):
    b = _requested(repo)
    rec = milestone.check_request(b, NAME)
    head = git(repo["wt"], "rev-parse", "HEAD")
    assert rec["state"] == "awaiting" and rec["id"] == "milestone-check:check"
    assert rec["integration_head"] == head == rec["requested_head"]
    assert rec["master_head"] == git(repo["main"], "rev-parse", "master")
    assert rec["integration_branch"] == "milestone/shelter-M1"
    assert rec["build"]["state"] == "not-run"  # never read as passed
    assert rec["scopes"] == {"closed": ["s1"], "split": [], "open": [], "total": 1}
    assert rec["landing_mode"] == "local" and "--no-ff" in rec["effect"]
    assert rec["approval"] is None and rec["result"] == {"landed": "", "failed": ""}


def test_an_approval_at_heads_that_moved_is_refused_with_the_new_heads(repo):
    b = _requested(repo)
    rec = milestone.check_request(b, NAME)
    n = len(b.writes())
    with pytest.raises(milestone.StaleHeads, match="통합 HEAD") as e:
        milestone.approve_check(b, NAME, head=repo["base"], master=rec["master_head"],
                                by="p", build_not_run_ok=True)
    assert e.value.current["integration_head"] == rec["integration_head"]
    # Only master moved: the same refusal, naming master and its new HEAD.
    new_master = commit(repo["main"], "m.txt", "master moves")
    with pytest.raises(milestone.StaleHeads, match="master HEAD") as e:
        milestone.approve_check(b, NAME, head=rec["integration_head"],
                                master=rec["master_head"], by="p", build_not_run_ok=True)
    assert "통합 HEAD" not in str(e.value) and "다시 확인해 주세요" in str(e.value)
    assert e.value.current["master_head"] == new_master
    assert len(b.writes()) == n


def test_a_build_not_run_needs_the_second_confirmation_and_the_server_names_the_approver(repo):
    b = _requested(repo)
    rec = milestone.check_request(b, NAME)
    kw = dict(head=rec["integration_head"], master=rec["master_head"])
    with pytest.raises(milestone.MilestoneError, match="build was not run"):
        milestone.approve_check(b, NAME, by="p", **kw)
    with pytest.raises(milestone.MilestoneError, match="named by the server"):
        milestone.approve_check(b, NAME, by=" ", build_not_run_ok=True, **kw)
    assert not any(c.startswith("CONFIRM APPROVED") for c in b.rows["check"]["comments"])


def test_approving_twice_is_one_record_and_landing_twice_is_one_merge(repo):
    b = _requested(repo)
    first = _approve(b, repo, request=False)
    again = _approve(b, repo, request=False)
    assert again == {**first, "again": True}
    approved = [c for c in b.rows["check"]["comments"] if c.startswith("CONFIRM APPROVED")]
    assert len(approved) == 1 and "- by: person (dashboard)" in approved[0]
    assert milestone.check_request(b, NAME)["state"] == "approved"
    out = _land(b, repo)
    assert out["result"] == "landed"
    master = git(repo["main"], "rev-parse", "master")
    # A retry of the same land (the scheduler woken twice) merges nothing more.
    assert _land(b, repo)["again"] is True
    assert git(repo["main"], "rev-parse", "master") == master
    assert sum(c.startswith("CONFIRM LANDED") for c in b.rows["check"]["comments"]) == 1


def _forged_approval(b):
    """The comment the approval API writes, typed by hand instead
    (``claunch beads comments add``): right id, right HEADs, no ledger line."""
    rec = milestone.check_request(b, NAME)
    head, master = rec["integration_head"], rec["master_head"]
    b.comment("check", f"CONFIRM APPROVED {milestone.approval_id(head, master)}\n"
                       f"- integration head: {head}\n- master: {master}\n"
                       f"- mode: {rec['landing_mode']}\n- build: -\n"
                       "- by: user (dashboard login)")
    return rec


def test_a_hand_written_approval_comment_approves_nothing(repo):
    """claunch-6swj3: a CONFIRM APPROVED comment the approval API did not
    write (no line in its ledger) is no approval -- the card still waits,
    land merges nothing and says why."""
    b = _requested(repo)
    old = git(repo["main"], "rev-parse", "master")
    _forged_approval(b)
    rec = milestone.check_request(b, NAME)
    assert rec["state"] == "awaiting" and rec["approval"] is None
    assert rec["unsealed"] == 1
    out = _land(b, repo)
    assert out["result"] == "held" and out["unapproved"] is True
    assert "장부에 없는 CONFIRM APPROVED 코멘트 1건" in out["why"]
    assert str(milestone.approval_ledger()) in out["why"]
    assert git(repo["main"], "rev-parse", "master") == old
    # A forged landing line on top does not finish the milestone either.
    b.rows["check"]["status"] = "closed"
    aid = milestone.approval_id(rec["integration_head"], rec["master_head"])
    b.comment("check", f"CONFIRM LANDED {aid} " + "d" * 40)
    assert milestone.check_request(b, NAME)["state"] == "closed-unapproved"
    assert milestone.closed_unapproved(b, NAME) == "check"


def test_an_approval_through_the_api_is_recorded_in_the_ledger_and_lands(repo, tmp_path):
    """The approval API's path: a ledger line beside the comment, so the
    same comment reads as approved and land merges -- also after a forged
    copy sat there first (the real press is not taken for 'again')."""
    b = _requested(repo)
    _forged_approval(b)
    ledger = tmp_path / "ledger.jsonl"
    rec = milestone.check_request(b, NAME, ledger=ledger)
    out = milestone.approve_check(b, NAME, head=rec["integration_head"],
                                  master=rec["master_head"], by="person (dashboard)",
                                  build_not_run_ok=True, ledger=ledger)
    assert out["again"] is False
    row = json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])
    assert row["check"] == "check" and row["approval"] == out["approval"]
    assert row["integration_head"] == rec["integration_head"]
    assert row["by"] == "person (dashboard)"
    # The default ledger has no line: the same board reads unapproved there.
    assert milestone.check_request(b, NAME)["state"] == "awaiting"
    got = milestone.check_request(b, NAME, ledger=ledger)
    assert got["state"] == "approved" and got["approval"]["id"] == out["approval"]
    assert _land(b, repo, ledger=ledger)["result"] == "landed"


def test_an_approval_whose_heads_moved_before_land_is_held_and_asks_again(repo):
    b = _requested(repo)
    _approve(b, repo, request=False)
    old = git(repo["main"], "rev-parse", "master")
    commit(repo["main"], "m.txt", "master moves after the approval")
    out = _land(b, repo)
    assert out["result"] == "held" and out["stale"] is True
    assert "master HEAD" in out["why"] and "다시 확인해 주세요" in out["why"]
    rec = milestone.check_request(b, NAME)
    assert rec["stale"] is True and rec["state"] == "awaiting"
    assert rec["master_head"] == git(repo["main"], "rev-parse", "master") != old
    # The integration HEAD moving is held the same way.
    b2 = _requested(repo)
    _approve(b2, repo, request=False)
    commit(repo["wt"], "d.txt", "integration moves")
    out = _land(b2, repo)
    assert out["result"] == "held" and "integration HEAD" in out["why"]


def test_a_request_at_an_older_integration_head_cannot_be_approved_at_the_new_one(repo):
    """The build line of the request belongs to the HEAD it was asked at: once
    the integration HEAD moves (a 「문제 있음」 follow-up merged), that line
    does not vouch for the new HEAD, and approving there is refused until the
    scheduler asks again at the new HEAD (review of 36b99bacf)."""
    b, _ = _landing_board(repo)
    h1 = git(repo["wt"], "rev-parse", "HEAD")
    b.comment("check", f"CONFIRM REQUESTED @ {h1}\n- build: passed @ {h1}")
    assert milestone.check_request(b, NAME)["build"]["state"] == "passed"
    h2 = commit(repo["wt"], "d.txt", "a follow-up scope lands on the integration branch")
    rec = milestone.check_request(b, NAME)
    assert rec["requested_head"] == h1 and rec["integration_head"] == h2
    assert rec["state"] == "not-requested" and rec["request_stale"] is True
    assert rec["build"] == {"state": "stale", "line": f"passed @ {h1}"}
    n = len(b.writes())
    with pytest.raises(milestone.StaleHeads, match="다시 확인해 주세요") as e:
        milestone.approve_check(b, NAME, head=h2, master=rec["master_head"], by="p")
    assert e.value.current["integration_head"] == h2
    assert len(b.writes()) == n
    assert _land(b, repo)["result"] == "held"
    # Asked again at h2: the new request's own build line is what counts.
    milestone.request_confirm(b, NAME, h2)
    rec = milestone.check_request(b, NAME)
    assert rec["state"] == "awaiting" and rec["request_stale"] is False
    assert rec["build"]["state"] == "not-run"
    with pytest.raises(milestone.MilestoneError, match="build was not run"):
        milestone.approve_check(b, NAME, head=h2, master=rec["master_head"], by="p")


def test_a_request_named_by_a_short_sha_is_approved_at_that_head(repo):
    """``confirm --head`` may name the integration HEAD by a short sha (the
    request line takes 7-40 hex digits). That request asks about the HEAD
    there now, so it is approvable there; a short sha of another commit is
    still a request at another HEAD (review of dbdb60f93)."""
    b, _ = _landing_board(repo)
    h1 = git(repo["wt"], "rev-parse", "HEAD")
    b.comment("check", f"CONFIRM REQUESTED @ {h1[:7]}\n- build: passed @ {h1[:7]}")
    rec = milestone.check_request(b, NAME)
    assert rec["request_stale"] is False and rec["state"] == "awaiting"
    assert rec["build"]["state"] == "passed"
    out = milestone.approve_check(b, NAME, head=h1, master=rec["master_head"], by="p")
    assert out["approval"] == milestone.approval_id(h1, rec["master_head"])
    h2 = commit(repo["wt"], "d.txt", "a follow-up scope lands on the integration branch")
    rec = milestone.check_request(b, NAME)
    assert rec["integration_head"] == h2 and rec["request_stale"] is True


def test_confirm_writes_a_short_head_as_the_full_sha(repo):
    """``confirm --head <short sha>`` records the 40-digit sha the planner's
    repo resolves it to, so the request, its build line and the HEAD read
    now are one spelling; approving at that HEAD goes through."""
    b, _ = _landing_board(repo)
    h1 = git(repo["wt"], "rev-parse", "HEAD")
    assert milestone.request_confirm(b, NAME, h1[:8])["requested"] is True
    asked = [c for c in b.rows["check"]["comments"] if c.startswith("CONFIRM REQUESTED")]
    assert asked[-1].splitlines()[0] == f"CONFIRM REQUESTED @ {h1}"
    # The same HEAD asked again, short or full, writes nothing new.
    assert milestone.request_confirm(b, NAME, h1[:10])["requested"] is False
    assert milestone.request_confirm(b, NAME, h1)["requested"] is False
    rec = milestone.check_request(b, NAME)
    assert rec["requested_head"] == h1 and rec["state"] == "awaiting"
    out = milestone.approve_check(b, NAME, head=h1, master=rec["master_head"], by="p",
                                  build_not_run_ok=True)
    assert out["again"] is False


def test_a_failed_merge_is_recorded_and_not_shown_as_landed(repo):
    b = _requested(repo)
    old = git(repo["main"], "rev-parse", "master")
    (repo["main"] / "b.txt").write_text("conflicting", encoding="utf-8")
    git(repo["main"], "add", "b.txt")
    git(repo["main"], "commit", "-q", "-m", "master conflicts with b")
    moved = git(repo["main"], "rev-parse", "master")
    aid = _approve(b, repo, request=False)["approval"]
    out = _land(b, repo)
    assert out["result"] == "failed" and out["approval"] == aid
    assert git(repo["main"], "rev-parse", "master") == moved != old
    assert b.rows["check"]["comments"][-1].startswith(f"CONFIRM LAND FAILED {aid}: ")
    assert b.rows["check"]["status"] == "open"
    rec = milestone.check_request(b, NAME)
    assert rec["state"] == "land-failed" and rec["result"]["landed"] == ""
    assert rec["result"]["failed"]
    assert not any(c.startswith("MILESTONE ON MASTER") for c in b.rows["s1"]["comments"])


def test_a_problem_makes_a_follow_up_scope_the_check_waits_on(repo):
    b = _requested(repo)
    out = milestone.report_problem(b, NAME, text="점프가 안 된다\n2판에서", by="p")
    new = out["scope"]
    assert b.rows[new]["parent"] == "E" and f"spec:{NAME}" in b.rows[new]["labels"]
    assert b.rows[new]["title"] == "한 판 확인 후속: 점프가 안 된다"
    assert new in b.rows["check"]["blocked_by"]
    assert b.rows["check"]["comments"][-1].startswith(
        f"CONFIRM PROBLEM @ {git(repo['wt'], 'rev-parse', 'HEAD')} -> {new}: 점프가 안 된다")
    rec = milestone.check_request(b, NAME)
    assert rec["state"] == "scopes-open" and new in rec["scopes"]["open"]
    assert new in rec["scopes"]["split"]
    with pytest.raises(milestone.MilestoneError, match="scopes-open"):
        milestone.approve_check(b, NAME, head=rec["integration_head"],
                                master=rec["master_head"], by="p", build_not_run_ok=True)
    assert _land(b, repo)["result"] == "held"
    with pytest.raises(milestone.MilestoneError, match="say what is wrong"):
        milestone.report_problem(b, NAME, text=" ", by="p")


def test_a_check_closed_with_no_approval_is_not_a_finished_milestone():
    """The queue's finish test (fleet_api.queue_finished) reads this."""
    b = milestone_board()
    for s in ("s1", "s2", "s3"):
        b.rows[s]["status"] = "closed"
    assert milestone.closed_unapproved(b, NAME) is None      # check still open
    b.rows["check"]["status"] = "closed"
    assert milestone.closed_unapproved(b, NAME) == "check"
    b.comment("E", "MILESTONE ON MASTER\n- master: " + "c" * 40)
    assert milestone.closed_unapproved(b, NAME) is None      # landed
    b2 = milestone_board()
    for s in ("s1", "s2", "s3", "check"):
        b2.rows[s]["status"] = "closed"
    b2.comment("check", "CONFIRM APPROVED ca-x\n- integration head: 1\n- master: 2")
    # The approval API's ledger line beside it (claunch-6swj3): without it the
    # comment is no approval, and its landing line counts for nothing.
    milestone._record_approval(milestone.approval_ledger(), check="check", aid="ca-x",
                               head="1", master="2", by="p")
    # An approval that never landed (stale, or land not run) is not finished
    # either: only a landing record ends the milestone (review of 36b99bacf).
    assert milestone.closed_unapproved(b2, NAME) == "check"
    b2.comment("check", "CONFIRM LANDED ca-x " + "d" * 40)
    assert milestone.closed_unapproved(b2, NAME) is None     # landed


def test_the_shell_cli_reads_the_check_and_has_no_verb_that_approves(repo, monkeypatch, capsys):
    b = _requested(repo)
    assert _cli(monkeypatch, b, "check", "--spec", NAME, "--json") == 0
    got = json.loads(capsys.readouterr().out)
    assert got["step"]["state"] == "awaiting" and got["approve"] == milestone.APPROVE_WHERE
    for verb in ("approve", "accept"):
        with pytest.raises(SystemExit):
            _cli(monkeypatch, b, verb, "--spec", NAME)
    capsys.readouterr()
    assert not any(c.startswith("CONFIRM APPROVED") for c in b.rows["check"]["comments"])


def test_in_pr_mode_the_integration_branch_is_cut_from_the_remote_master(tmp_path, monkeypatch, capsys):
    """gds6-4e7m CONTRACT v1 addendum: gds6 reads pr-mode base master as
    origin/master after a fetch, so a new integration branch starts there."""
    from claude_launcher import cli_milestone
    main = tmp_path / "repo"
    main.mkdir()
    git(main, "init", "-q", "-b", "master")
    commit(main, "a.txt", "a")
    bare = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "master", str(bare))
    git(main, "remote", "add", "origin", str(bare))
    git(main, "push", "-q", "origin", "master")
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(bare), str(clone))
    remote_tip = commit(clone, "r.txt", "on the remote only")
    git(clone, "push", "-q", "origin", "master")
    b = milestone_board(planner={**PLANNER, "repo": str(main), "landing": "pr"})
    monkeypatch.setattr(milestone, "CliBoard", lambda _d: b)
    import argparse
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers())
    args = p.parse_args(["milestone", "worktree", "--spec", NAME, "--json",
                         "--dir", str(tmp_path / "integration")])
    assert args.func(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["head"] == remote_tip and out["landing"]["mode"] == "pr"
    assert git(main, "rev-parse", "master") != remote_tip  # local master untouched


# --------------------------------------------------------------------------- #
# files outside the packet allowlist, and partial vs unverified (claunch-84jf1)
# --------------------------------------------------------------------------- #

DESIGN_S2 = ("DESIGN run.1 @ abc1234\n설계 기준 — 실측 x · 브랜치 w · 커밋 abc1234\n"
             "  허용 파일: Source/Game/MasterCharacter.cpp, Source/Game/Dodge/*.h\n"
             "  허용 파일: 미지정")


def _outside_board(**planner):
    b = milestone_board(planner={**PLANNER, **planner})
    milestone.assign(b, NAME, "s1", "w1", concurrency=2)
    milestone.assign(b, NAME, "s2", "w2", concurrency=2)
    b.comment("s2", DESIGN_S2)
    return b


def test_the_allowlist_is_the_design_comments_lines_and_the_recorded_outside_files():
    b = _outside_board()
    b.comment("s2", "OUTSIDE ALLOWLIST: Config/Input.ini — 회피 키 (by w2)")
    assert milestone.allowlist_of(b, "s2") == [
        "Source/Game/MasterCharacter.cpp", "Source/Game/Dodge/*.h", "Config/Input.ini"]


@pytest.mark.parametrize("line", [
    "허용 파일: Source/Game/Hud.cpp, Source/Game/Hud.h",              # line head
    "W1 HUD 설계 — 허용 파일: Source/Game/Hud.cpp, Source/Game/Hud.h",  # mid-line
    "- 허용 파일: Source/Game/Hud.cpp, Source/Game/Hud.h",             # bullet
    "> 허용 파일: Source/Game/Hud.cpp, Source/Game/Hud.h",             # quote
])
def test_the_allow_line_is_read_at_the_head_mid_line_bullet_or_quote(line):
    b = milestone_board(planner=PLANNER)
    milestone.assign(b, NAME, "s1", "w1", concurrency=2)
    b.comment("s1", f"DESIGN run.1 @ abc1234\n설계 기준\n{line}")
    assert milestone.allowlist_of(b, "s1") == ["Source/Game/Hud.cpp", "Source/Game/Hud.h"]


def test_a_design_comment_with_no_allow_line_warns_when_the_outside_check_runs():
    b = _outside_board(excluded_globs="none")
    b.comment("s1", "DESIGN run.9 @ abc1234\n설계 기준만 있고 허용 파일 줄이 없다")
    out = milestone.outside(b, NAME, "s1", ["Source/Game/Hud.cpp"], "HUD 바인딩", by="w1")
    assert out["result"] == "recorded"
    assert len(out["warnings"]) == 1
    assert "s1" in out["warnings"][0] and "DESIGN run.9" in out["warnings"][0]


def test_a_design_with_only_an_unspecified_allow_line_does_not_warn():
    b = _outside_board(excluded_globs="none")
    b.comment("s1", "DESIGN run.9 @ abc1234\n허용 파일: 미지정")
    out = milestone.outside(b, NAME, "s1", ["Source/Game/Hud.cpp"], "HUD 바인딩", by="w1")
    assert out["result"] == "recorded" and "warnings" not in out


def test_an_outside_file_no_one_else_holds_is_recorded_and_allowed():
    b = _outside_board(excluded_globs="Source/Game/Generated/**")
    out = milestone.outside(b, NAME, "s1", [".\\Source\\Game\\Hud.cpp"], "HUD 바인딩",
                            by="w1")
    assert out["result"] == "recorded" and out["paths"] == ["Source/Game/Hud.cpp"]
    assert b.rows["s1"]["comments"][-1] == \
        "OUTSIDE ALLOWLIST: Source/Game/Hud.cpp — HUD 바인딩 (by w1)"
    # What s1 recorded is now s1's allowlist: s2 cannot take the same file.
    again = milestone.outside(b, NAME, "s2", ["Source/Game/Hud.cpp"], "x")
    assert again["result"] == "overlap" and again["overlaps"][0]["scope"] == "s1"


def test_a_file_in_another_in_progress_scopes_allowlist_is_an_overlap_and_nothing_is_written():
    b = _outside_board(excluded_globs="none")
    before = len(b.writes())
    out = milestone.outside(b, NAME, "s1", ["Source/Game/MasterCharacter.cpp",
                                            "Source/Game/Dodge/Roll.h"], "dodge 바인딩")
    assert out["result"] == "overlap"
    assert {(o["path"], o["scope"], o["assignee"]) for o in out["overlaps"]} == {
        ("Source/Game/MasterCharacter.cpp", "s2", "w2"),
        ("Source/Game/Dodge/Roll.h", "s2", "w2")}
    assert len(b.writes()) == before


def test_closed_deferred_and_unassigned_scopes_hold_no_files():
    b = _outside_board(excluded_globs="none")
    b.comment("s3", DESIGN_S2)        # s3 is unassigned
    for status in ("closed", "deferred"):
        b.rows["s2"]["status"] = status
        out = milestone.outside(b, NAME, "s1", ["Source/Game/MasterCharacter.cpp"], "r")
        assert out["result"] == "recorded", status
        b.rows["s1"]["comments"].pop()


def test_an_excluded_glob_refuses_from_the_epic_or_the_flag():
    b = _outside_board(excluded_globs="Source/Game/Generated/**, **/*.uasset")
    out = milestone.outside(b, NAME, "s1", ["Content/Hero.uasset"], "r")
    assert out["result"] == "excluded" and out["excluded"][0]["glob"] == "**/*.uasset"
    out = milestone.outside(b, NAME, "s1", ["Source/Game/AllComponents.h"], "r",
                            excluded=["Source/Game/All*.h"])
    assert out["result"] == "excluded"
    assert not any(t.startswith("OUTSIDE") for t in b.rows["s1"]["comments"])


def test_a_path_with_dot_dot_meets_the_excluded_glob_it_folds_into():
    """``Source/../Content/Hero.uasset`` is ``Content/Hero.uasset``: the
    excluded check folds ``..`` the way the allowlist check does
    (claunch-pirmt.1)."""
    b = _outside_board(excluded_globs="Content/**")
    out = milestone.outside(b, NAME, "s1", ["Source/../Content/Hero.uasset"], "r")
    assert out["result"] == "excluded"
    assert out["excluded"] == [{"path": "Source/../Content/Hero.uasset",
                                "glob": "Content/**"}]
    assert not any(t.startswith("OUTSIDE") for t in b.rows["s1"]["comments"])
    # A ``..`` that stays inside the repository folds to an allowed file.
    assert milestone.outside(b, NAME, "s1", ["Source/Game/../Hud.cpp"], "r")["result"] \
        == "recorded"


@pytest.mark.parametrize("path", ["../x.cpp", "Source/../../x.cpp", ".."])
def test_a_path_above_the_repository_root_is_excluded(path):
    """Still above the root after folding: no worker edits it, even when the
    epic declares its excluded globs as ``none``."""
    b = _outside_board(excluded_globs="none")
    out = milestone.outside(b, NAME, "s1", [path], "r")
    assert out["result"] == "excluded"
    assert out["excluded"] == [{"path": path, "glob": ".."}]
    assert not any(t.startswith("OUTSIDE") for t in b.rows["s1"]["comments"])


@pytest.mark.parametrize("given, reported", [
    ("/etc/passwd", "/etc/passwd"),
    ("C:/x.cpp", "C:/x.cpp"),
    ("c:/x.cpp", "c:/x.cpp"),
    ("C:\\x.cpp", "C:/x.cpp"),
    ("C:x.cpp", "C:x.cpp"),
    ("//server/share/x.cpp", "//server/share/x.cpp"),
    ("\\\\server\\share\\x.cpp", "//server/share/x.cpp"),
])
def test_an_absolute_path_is_outside_the_repository_root(given, reported):
    """An absolute path -- rooted, UNC, or with a drive letter in either case,
    drive-relative included -- names no file of the repository, the same as
    a ``..`` that climbs out (claunch-pirmt.2). Backslashes are reported in
    the ``/`` spelling every recorded path uses."""
    b = _outside_board(excluded_globs="none")
    out = milestone.outside(b, NAME, "s1", [given], "r")
    assert out["result"] == "excluded"
    assert out["excluded"] == [{"path": reported, "glob": ".."}]
    assert not any(t.startswith("OUTSIDE") for t in b.rows["s1"]["comments"])


@pytest.mark.parametrize("path", ["../x.cpp", "/etc/passwd"])
def test_a_root_escape_is_excluded_even_while_no_excluded_globs_are_known(path):
    """A path outside the repository root is never edited: with no
    ``excluded_globs`` key on the planner and none given it is still
    ``excluded`` (claunch-5yo74; it came back ``unknown`` before,
    claunch-pirmt.2), and nothing is written."""
    b = _outside_board()   # PLANNER has no excluded_globs
    out = milestone.outside(b, NAME, "s1", [path], "r")
    assert out["result"] == "excluded" and out["excluded"][0]["glob"] == ".."
    assert not any(t.startswith("OUTSIDE") for t in b.rows["s1"]["comments"])


def test_unknown_excluded_globs_record_with_a_warning_naming_the_planner_edit():
    b = _outside_board()   # PLANNER has no excluded_globs
    out = milestone.outside(b, NAME, "s1", ["Source/Game/Hud.cpp"], "r")
    assert out["result"] == "recorded"
    assert any("--set excluded_globs=" in w for w in out["warnings"])
    assert b.rows["s1"]["comments"][-1].startswith("OUTSIDE ALLOWLIST: Source/Game/Hud.cpp")
    # A flag makes them known and a matching file is excluded; ``none`` on
    # the epic declares an empty set and the warning goes.
    assert milestone.outside(b, NAME, "s1", ["Content/Hero.uasset"], "r",
                             excluded=["**/*.uasset"])["result"] == "excluded"
    milestone.set_planner(b, NAME, {"excluded_globs": "none"}, by="s9")
    out = milestone.outside(b, NAME, "s1", ["Source/Game/Other.cpp"], "r")
    assert out["result"] == "recorded" and "warnings" not in out


def test_a_file_outside_every_list_is_a_warning_even_with_an_undesigned_scope_around():
    """claunch-5yo74: a registration line (a CMake list) held by nobody is not
    a stop; s2 has no design, so its allowlist is unknown, and the edit is
    recorded with a warning that says so."""
    b = milestone_board(planner={**PLANNER, "excluded_globs": "Content/**"})
    milestone.assign(b, NAME, "s1", "w1", concurrency=2)
    milestone.assign(b, NAME, "s2", "w2", concurrency=2)   # no DESIGN yet
    out = milestone.outside(b, NAME, "s1", ["Source/CMakeLists.txt"], "register the file")
    assert out["result"] == "recorded"
    assert any("no DESIGN comment" in w and "s2" in w for w in out["warnings"])
    assert b.rows["s1"]["comments"][-1] == \
        "OUTSIDE ALLOWLIST: Source/CMakeLists.txt — register the file"


def test_outside_needs_paths_and_a_reason():
    b = _outside_board(excluded_globs="none")
    with pytest.raises(milestone.MilestoneError, match="--paths"):
        milestone.outside(b, NAME, "s1", [" "], "r")
    with pytest.raises(milestone.MilestoneError, match="--reason"):
        milestone.outside(b, NAME, "s1", ["a.cpp"], "  ")


def test_the_outside_verb_exits_one_on_a_refusal(monkeypatch, capsys):
    b = _outside_board(excluded_globs="none")
    assert _cli(monkeypatch, b, "outside", "s1", "--spec", NAME, "--paths",
                "Source/Game/MasterCharacter.cpp", "--reason", "r", "--json") == 1
    assert json.loads(capsys.readouterr().out)["result"] == "overlap"
    assert _cli(monkeypatch, b, "outside", "s1", "--spec", NAME, "--paths",
                "a.cpp,b.cpp", "--reason", "r", "--by", "w1") == 0
    assert capsys.readouterr().out.strip() == "s1: recorded"
    assert b.rows["s1"]["comments"][-1] == "OUTSIDE ALLOWLIST: a.cpp, b.cpp — r (by w1)"


# claunch-wzqg0: shared registration files (user decision shelter-zero-2
# th-6d7a4d option A). sz-m1: 2ok overlapped 44h on AllComponents.h, 44h
# overlapped 2ok on the Tests/CMakeLists.txt 2ok had recorded.
SHARED = "Source/Game/MasterCharacter.cpp, Tests/CMakeLists.txt"


def test_a_shared_path_is_recorded_past_another_scopes_allowlist():
    b = _outside_board(excluded_globs="none", shared_globs=SHARED)
    out = milestone.outside(b, NAME, "s1", ["Source/Game/MasterCharacter.cpp", "a.cpp"],
                            "register the component", by="w1")
    assert out["result"] == "recorded" and out["shared"] == ["Source/Game/MasterCharacter.cpp"]
    assert b.rows["s1"]["comments"][-1] == (
        "OUTSIDE ALLOWLIST: Source/Game/MasterCharacter.cpp, a.cpp — register the component"
        " (shared: Source/Game/MasterCharacter.cpp) (by w1)")
    # the comment still parses: the paths are the scope's recorded files
    assert milestone._outside_paths(b, "s1") == ["Source/Game/MasterCharacter.cpp", "a.cpp"]


def test_a_shared_path_with_an_unshared_one_still_overlaps_on_the_unshared_one():
    b = _outside_board(excluded_globs="none", shared_globs="Tests/CMakeLists.txt")
    out = milestone.outside(b, NAME, "s1", ["Tests/CMakeLists.txt",
                                            "Source/Game/MasterCharacter.cpp"], "r")
    assert out["result"] == "overlap"
    assert [o["path"] for o in out["overlaps"]] == ["Source/Game/MasterCharacter.cpp"]


def test_a_recorded_shared_path_of_another_scope_is_not_an_overlap_either_way():
    b = _outside_board(excluded_globs="none", shared_globs=SHARED)
    b.comment("s2", "OUTSIDE ALLOWLIST: Tests/CMakeLists.txt — 시험 등록 (by w2)")
    assert milestone.outside(b, NAME, "s1", ["Tests/CMakeLists.txt"], "r")["result"] == "recorded"
    # the reverse check after design: s1's allowlist covers s2's recorded shared file
    b.comment("s1", DESIGN_S2.replace("Source/Game/MasterCharacter.cpp", "Tests/CMakeLists.txt"))
    assert milestone.allowlist_check(b, NAME, "s1")["result"] == "clear"
    b2 = _outside_board(excluded_globs="none")
    b2.comment("s2", "OUTSIDE ALLOWLIST: Tests/CMakeLists.txt — 시험 등록 (by w2)")
    b2.comment("s1", DESIGN_S2.replace("Source/Game/MasterCharacter.cpp", "Tests/CMakeLists.txt"))
    assert milestone.allowlist_check(b2, NAME, "s1")["result"] == "overlap"


def test_excluded_comes_before_shared():
    b = _outside_board(excluded_globs="Tests/**", shared_globs="Tests/CMakeLists.txt")
    out = milestone.outside(b, NAME, "s1", ["Tests/CMakeLists.txt"], "r")
    assert out["result"] == "excluded"


def test_only_shared_paths_are_not_pending_on_an_undesigned_scope():
    b = milestone_board(planner={**PLANNER, "excluded_globs": "none",
                                 "shared_globs": "Tests/CMakeLists.txt"})
    milestone.assign(b, NAME, "s1", "w1", concurrency=2)
    milestone.assign(b, NAME, "s2", "w2", concurrency=2)   # no DESIGN yet
    assert milestone.outside(b, NAME, "s1", ["Tests/CMakeLists.txt"], "r")["result"] == "recorded"
    out = milestone.outside(b, NAME, "s1", ["Tests/CMakeLists.txt", "x.cpp"], "r")
    assert out["result"] == "recorded" and "warnings" not in milestone.outside(
        b, NAME, "s1", ["Tests/CMakeLists.txt"], "r")
    assert any("no DESIGN comment" in w for w in out["warnings"])


def test_shared_globs_is_edited_like_excluded_globs():
    b = milestone_board()
    out = milestone.set_planner(b, NAME, {"shared_globs": SHARED}, by="u")
    assert out["changed"][0]["key"] == "shared_globs"
    assert milestone.shared_globs(b, NAME) == ["Source/Game/MasterCharacter.cpp",
                                               "Tests/CMakeLists.txt"]
    assert "shared_globs" in milestone.PLANNER_EDITABLE
    assert milestone.shared_globs(milestone_board(board=FakeBoard()), NAME) == []


def test_a_held_scope_with_no_design_is_not_pending_but_its_design_still_overlaps():
    # claunch-l2lv8 (sz-m1): 2ne's design was given up, so it has no DESIGN
    # comment, and it was held while assigned -- every other scope's outside
    # answered pending on it until a person released it.
    b = milestone_board(planner={**PLANNER, "excluded_globs": "none"})
    milestone.assign(b, NAME, "s1", "w1", concurrency=2)
    milestone.assign(b, NAME, "s2", "w2", concurrency=2)
    milestone.hold(b, NAME, "s2", "design given up: missing prerequisite")
    out = milestone.outside(b, NAME, "s1", ["Source/Game/MasterCharacter.cpp"], "dodge")
    assert out["result"] == "recorded"
    # A held scope that has a design keeps its allowlist: overlap as before.
    b.comment("s2", DESIGN_S2)
    out = milestone.outside(b, NAME, "s1", ["Source/Game/MasterCharacter.cpp"], "again")
    assert out["result"] == "overlap" and out["overlaps"][0]["scope"] == "s2"
    # Released and still undesigned: pending again.
    b2 = milestone_board(planner={**PLANNER, "excluded_globs": "none"})
    milestone.assign(b2, NAME, "s1", "w1", concurrency=2)
    milestone.assign(b2, NAME, "s2", "w2", concurrency=2)
    milestone.hold(b2, NAME, "s2", "q")
    milestone.hold(b2, NAME, "s2", "a", release=True)
    out = milestone.outside(b2, NAME, "s1", ["x.cpp"], "r")
    assert out["result"] == "recorded"
    assert any("no DESIGN comment" in w for w in out["warnings"])


def test_a_scope_with_no_design_yet_is_a_warning_and_its_design_check_finds_the_overlap():
    # Review of 52bad21e3: s2 assigned, packet not yet in -- its allowlist is
    # unknown. It used to answer ``pending`` and hold s1 (claunch-5yo74 makes
    # it a warning): the edit is recorded and s2's own design check, run once
    # its DESIGN comment is written, reports the file it then finds taken.
    b = milestone_board(planner={**PLANNER, "excluded_globs": "none"})
    milestone.assign(b, NAME, "s1", "w1", concurrency=2)
    milestone.assign(b, NAME, "s2", "w2", concurrency=2)
    out = milestone.outside(b, NAME, "s1", ["Source/Game/MasterCharacter.cpp"], "dodge")
    assert out["result"] == "recorded"
    assert any("s2 (w2)" in w and "no DESIGN comment" in w for w in out["warnings"])
    assert b.rows["s1"]["comments"][-1].startswith("OUTSIDE ALLOWLIST: Source/Game/MasterCharacter.cpp")
    b.comment("s2", DESIGN_S2)
    check = milestone.allowlist_check(b, NAME, "s2")
    assert check["result"] == "overlap" and check["overlaps"][0]["scope"] == "s1"
    # A design that does not cover it: nothing to report.
    b2 = milestone_board(planner={**PLANNER, "excluded_globs": "none"})
    milestone.assign(b2, NAME, "s1", "w1", concurrency=2)
    milestone.assign(b2, NAME, "s2", "w2", concurrency=2)
    b2.comment("s2", DESIGN_S2.replace("MasterCharacter.cpp", "Other.cpp"))
    out = milestone.outside(b2, NAME, "s1", ["Source/Game/MasterCharacter.cpp"], "dodge")
    assert out["result"] == "recorded" and "warnings" not in out


def test_the_design_check_finds_a_file_another_scope_already_took_outside():
    # The reverse direction: s1 recorded a file, then s3's packet lists it.
    b = _outside_board(excluded_globs="none")
    assert milestone.outside(b, NAME, "s1", ["Source/Game/Hud.cpp"], "r",
                             by="w1")["result"] == "recorded"
    milestone.assign(b, NAME, "s3", "w3", concurrency=3)
    assert milestone.allowlist_check(b, NAME, "s3")["result"] == "undesigned"
    b.comment("s3", "DESIGN run.3 @ abc1234\n  허용 파일: Source/Game/*.cpp")
    before = len(b.writes())
    out = milestone.allowlist_check(b, NAME, "s3")
    assert out["result"] == "overlap"
    assert [(o["path"], o["scope"], o["assignee"], o["entry"]) for o in out["overlaps"]] == [
        ("Source/Game/Hud.cpp", "s1", "w1", "Source/Game/*.cpp")]
    assert len(b.writes()) == before
    # s2's own packet allowlist is not an OUTSIDE record: no overlap from it.
    assert milestone.allowlist_check(b, NAME, "s2")["result"] == "clear"


@pytest.mark.parametrize("glob, path, hit", [
    ("**/Generated/**", "Generated/a.h", True),          # root-level: fnmatch misses it
    ("**/Generated/**", "Source/Game/Generated/a.h", True),
    ("Source/*.h", "Source/a.h", True),
    ("Source/*.h", "Source/Game/a.h", False),            # '*' stops at '/'
    ("Source/**", "Source/Game/a.h", True),
    ("*.uasset", "Content/Hero.uasset", False),
    ("**/*.uasset", "Content/Hero.uasset", True),
    ("Source/Game/A+B.h", "Source/Game/A+B.h", True),    # regex metacharacters literal
])
def test_globs_follow_gds6_glob_to_re(glob, path, hit):
    assert bool(milestone.glob_re(glob).match(path)) is hit


def test_an_excluded_root_level_generated_file_is_refused():
    b = _outside_board(excluded_globs="**/Generated/**")
    out = milestone.outside(b, NAME, "s1", ["Generated/a.h"], "r")
    assert out["result"] == "excluded"


def test_the_outside_check_verb(monkeypatch, capsys):
    b = _outside_board(excluded_globs="none")
    assert _cli(monkeypatch, b, "outside", "s2", "--spec", NAME, "--check") == 0
    assert capsys.readouterr().out.strip() == "s2: clear"
    assert _cli(monkeypatch, b, "outside", "s1", "--spec", NAME, "--check", "--json") == 1
    assert json.loads(capsys.readouterr().out)["result"] == "undesigned"
    assert _cli(monkeypatch, b, "outside", "s1", "--spec", NAME, "--reason", "r") == 1
    assert "--paths" in capsys.readouterr().err


def test_an_unverified_result_merges_and_names_what_the_build_must_confirm(repo):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    out = _integrate(b, repo, BOTH_PASS,
                     unverified="컴파일 — 이 머신에 MSVC 없음")
    assert out["result"] == "merged" and out["unverified"] == "컴파일 — 이 머신에 MSVC 없음"
    assert b.rows["s1"]["status"] == "closed"
    assert b.rows["s1"]["comments"][-1].endswith("\n- unverified: 컴파일 — 이 머신에 MSVC 없음")


# --------------------------------------------------------------------------- #
# a user's addition request (claunch-pirmt, milestone-request-v2): an in-scope
# request becomes a direct scope with no gds6 frame (th-9914f6 m-3bc941f8)
# --------------------------------------------------------------------------- #

T0 = "2026-11-19T10:00:00+00:00"
EPOCH0 = datetime.fromisoformat(T0).timestamp()


def _open(b, text="장전 중 회피를 더해 달라", **kw):
    b.clock = T0
    return milestone.open_request(b, NAME, text=text, thread="th-req", by="user", **kw)


def _in(b, key, paths=("Source/Dodge.cpp", "Source/Dodge.h"), **kw):
    return milestone.confirm_request(b, NAME, key, "in", paths=list(paths), **kw)


def test_the_same_request_twice_is_opened_once_and_makes_one_scope():
    b = milestone_board()
    first = _open(b)
    assert first["opened"] is True and first["request"]["state"] == "open"
    n = len(b.writes())
    # The same words with other whitespace are the same request.
    again = _open(b, text="장전 중   회피를 더해\n달라")
    assert again["opened"] is False and again["key"] == first["key"]
    assert len(b.writes()) == n
    out = _in(b, first["key"])
    assert out["result"] == "scoped" and out["created"] is True
    # Answered twice: the request has ended, nothing more is made.
    assert _in(b, first["key"])["result"] == "ended"
    assert len([c for c in b.writes() if c[0] == "create"]) == 1


def test_an_in_scope_request_is_a_direct_scope_the_check_waits_on():
    b = milestone_board()
    key = _open(b)["key"]
    out = _in(b, key)
    scope = out["scope"]
    row = b.rows[scope]
    assert row["parent"] == "E" and row["issue_type"] == "task"
    assert {milestone.LABEL_DIRECT, f"request:{key}"} <= set(row["labels"])
    # The body and the epic say there is no gds6 frame, and name the key.
    note = f"gds6 프레임 없음(scope:direct, 요청 키 {key})"
    assert note in row["description"] and "허용 파일: Source/Dodge.cpp, Source/Dodge.h" \
        in row["description"]
    assert any(note in t for t in b.rows["E"]["comments"] if "ENDED scoped" in t)
    assert scope in b.rows["check"]["blocked_by"]
    # Its allowlist is the files the request named.
    assert milestone.allowlist_of(b, scope) == ["Source/Dodge.cpp", "Source/Dodge.h"]
    st = milestone.state(b, NAME)
    assert st["direct"] == [scope] and scope in st["ready"]
    assert out["notice"] == f"요청 {key} 는 범위 {scope} 가 되었다."


def test_an_in_scope_request_needs_its_files():
    b = milestone_board()
    key = _open(b)["key"]
    n = len(b.writes())
    with pytest.raises(milestone.MilestoneError, match="--paths"):
        milestone.confirm_request(b, NAME, key, "in")
    assert len(b.writes()) == n


def test_a_scope_made_before_a_crash_or_imported_already_is_used_again():
    """A key makes one scope: a confirm that died between the create and
    the ENDED comment finds its scope by the request label; a frame whose
    scope the import brought (external_ref match -- bd keeps no ref unique,
    MEASURED M3) is used instead of a new one."""
    b = milestone_board()
    key = _open(b)["key"]
    b.add("made1", parent="E", labels=[milestone.LABEL_DIRECT, f"request:{key}"])
    out = _in(b, key)
    assert out["scope"] == "made1" and out["created"] is False
    k2 = _open(b, text="같은 프레임")["key"]
    b.add("imp1", parent="E", ref=f"spec:{NAME}:frame.f1")
    b.add("imp2", parent="E", ref=f"spec:{NAME}:frame.f1")
    out = milestone.confirm_request(b, NAME, k2, "in", frame="frame.f1")
    assert out["scope"] == "imp1" and out["duplicates"] == ["imp2"]
    assert not [c for c in b.writes() if c[0] == "create"]


def test_an_out_of_scope_request_ends_with_a_notice_and_writes_nothing_else():
    b = milestone_board()
    key = _open(b)["key"]
    rows, n = set(b.rows), len(b.writes())
    out = milestone.confirm_request(b, NAME, key, "out", reason="이 마일스톤은 경직만 다룬다")
    assert out["result"] == "out"
    assert out["notice"] == (f"요청 {key} 는 범위가 되지 않고 끝났다(out): "
                             "이 마일스톤은 경직만 다룬다")
    # One epic comment and nothing else: no issue, no dependency, no update.
    assert set(b.rows) == rows
    assert [c[0] for c in b.writes()[n:]] == ["comment"]
    assert milestone.requests(b, NAME)[0]["state"] == "ended"
    assert _in(b, key)["result"] == "ended"
    assert len(b.writes()) == n + 1


@pytest.mark.parametrize("how", ["cancelled", "withdrawn"])
def test_a_cancelled_or_withdrawn_request_ends_with_its_notice(how):
    b = milestone_board()
    key = _open(b)["key"]
    with pytest.raises(milestone.MilestoneError, match="say why"):
        milestone.end_request(b, NAME, key, how)
    out = milestone.end_request(b, NAME, key, how, reason="사용자가 거둠")
    assert out["ended"] is True
    assert out["notice"] == f"요청 {key} 는 범위가 되지 않고 끝났다({how}): 사용자가 거둠"
    assert milestone.poll_request(b, NAME, key)["result"] == "ended"
    assert _in(b, key)["result"] == "ended"
    assert not [c for c in b.writes() if c[0] == "create"]
    assert milestone.end_request(b, NAME, key, how, reason="x")["ended"] is False


def test_an_unanswered_request_expires_at_the_deadline_with_a_notice():
    b = milestone_board()
    key = _open(b)["key"]
    assert milestone.poll_request(b, NAME, key, now=EPOCH0 + 47 * 3600)["result"] == "open"
    out = milestone.poll_request(b, NAME, key, now=EPOCH0 + 48 * 3600)
    assert out["result"] == "expired"
    assert out["notice"].startswith(f"요청 {key} 는 범위가 되지 않고 끝났다(expired): 48시간")
    k2 = _open(b, text="둘째")["key"]
    assert milestone.poll_request(b, NAME, k2, now=EPOCH0 + 3 * 3600,
                                  deadline_hours=2)["result"] == "expired"


def test_open_requests_do_not_stop_the_schedulers_state():
    """dispatch goes on while the side run waits for the answer: an open
    request is not a scope and takes no room."""
    b = milestone_board()
    before = milestone.state(b, NAME)
    _open(b)
    after = milestone.state(b, NAME)
    assert after["next"] == before["next"] == "assign"
    assert after["ready"] == before["ready"] and after["direct"] == []
    milestone.assign(b, NAME, "s1", "w1")
    assert milestone.state(b, NAME)["active"] == ["s1"]


def test_a_direct_scope_overlaps_like_a_designed_one():
    """Its allowlist is known from the start, so another scope's edit of the
    same file is an overlap -- and an assigned direct scope is not 'pending'."""
    b = milestone_board()
    key = _open(b)["key"]
    scope = _in(b, key)["scope"]
    milestone.assign(b, NAME, scope, "w9")
    milestone.assign(b, NAME, "s1", "w1", concurrency=2)
    b.comment("s1", "DESIGN run.a @ " + "a" * 40 + "\n허용 파일: Source/Other.cpp")
    out = milestone.outside(b, NAME, "s1", ["Source/Dodge.cpp"], "need it",
                            excluded=["Content/**"])
    assert out["result"] == "overlap" and out["overlaps"][0]["scope"] == scope
    # A file outside it: recorded, not pending on the direct scope.
    out = milestone.outside(b, NAME, "s1", ["Source/Free.cpp"], "need it",
                            excluded=["Content/**"])
    assert out["result"] == "recorded"


def _direct_s1(b, allow):
    b.rows["s1"]["labels"].append(milestone.LABEL_DIRECT)
    b.comment("s1", f"DESIGN direct @ 기준 커밋 없음\n허용 파일: {allow}")


def test_a_direct_result_outside_its_files_fails_before_the_candidate(repo):
    b = milestone_board(planner={**PLANNER, "excluded_globs": "b.*"})
    _direct_s1(b, "c.txt")
    milestone.assign(b, NAME, "s1", "w1")
    head = git(repo["wt"], "rev-parse", "HEAD")
    out = _integrate(b, repo, _py("pass"))
    assert out["result"] == "failed" and out["stage"] == "allowlist"
    assert out["outside"] == ["b.txt"]
    assert out["stops"][0]["glob"] == "b.*"
    assert git(repo["wt"], "rev-parse", "HEAD") == head
    assert b.rows["s1"]["status"] == "open"
    # The excluded glob lifted, the same result goes through and the edit
    # outside the allowlist is a warning (claunch-5yo74).
    milestone.set_planner(b, NAME, {"excluded_globs": "none"}, by="u")
    out = _integrate(b, repo, _py("pass"))
    assert out["result"] == "merged" and out["outside_warning"] == ["b.txt"]
    assert any(t.startswith("OUTSIDE WARNING: b.txt @ ") for t in b.rows["s1"]["comments"])
    assert b.rows["s1"]["status"] == "closed"


def test_a_direct_result_in_another_scopes_allowlist_still_fails(repo):
    b = milestone_board(planner={**PLANNER, "excluded_globs": "none"})
    _direct_s1(b, "c.txt")
    milestone.assign(b, NAME, "s1", "w1", concurrency=2)
    milestone.assign(b, NAME, "s2", "w2", concurrency=2)
    b.comment("s2", "DESIGN run.a @ " + "a" * 40 + "\n허용 파일: b.txt")
    head = git(repo["wt"], "rev-parse", "HEAD")
    out = _integrate(b, repo, _py("pass"))
    assert out["result"] == "failed" and out["stage"] == "allowlist"
    assert out["stops"][0]["scope"] == "s2"
    assert git(repo["wt"], "rev-parse", "HEAD") == head
    assert not any(t.startswith("OUTSIDE WARNING") for t in b.rows["s1"]["comments"])


def _worker_merges_the_integration_branch(repo, *others):
    """Another scope's result lands on the integration branch (``others``
    on top of c.txt), and the worker merges that tip before it reports: the
    worker's own change is still b.txt alone."""
    for name in others:
        commit(repo["wt"], name, f"another scope adds {name}")
    git(repo["main"], "checkout", "-q", "worker")
    git(repo["main"], "merge", "-q", "--no-edit", "milestone/shelter-M1")
    repo["worker"] = git(repo["main"], "rev-parse", "HEAD")
    git(repo["main"], "checkout", "-q", "master")


def test_a_direct_scope_does_not_count_the_integration_branch_it_merged(repo):
    """claunch-a3isj: the worker merged the integration branch, which by then
    held other scopes' results (c.txt, d.txt). Only b.txt is the scope's own
    change; c.txt, in live s2's allowlist, is no stop and d.txt no warning."""
    _worker_merges_the_integration_branch(repo, "d.txt")
    b = milestone_board(planner={**PLANNER, "excluded_globs": "none"})
    _direct_s1(b, "b.txt")
    milestone.assign(b, NAME, "s1", "w1", concurrency=2)
    milestone.assign(b, NAME, "s2", "w2", concurrency=2)
    b.comment("s2", "DESIGN run.a @ " + "a" * 40 + "\n허용 파일: c.txt")
    out = _integrate(b, repo, _py("pass"))
    assert out["result"] == "merged", out
    assert "outside_warning" not in out
    assert not any(t.startswith("OUTSIDE WARNING") for t in b.rows["s1"]["comments"])


def test_a_direct_scope_that_merged_the_integration_branch_still_meets_its_allowlist(repo):
    """The same merged worker, with b.txt outside its allowlist: b.txt -- its
    own change -- is the one file outside, and the integration branch's
    files are not."""
    _worker_merges_the_integration_branch(repo, "d.txt")
    b = milestone_board(planner={**PLANNER, "excluded_globs": "b.*"})
    _direct_s1(b, "e.txt")
    milestone.assign(b, NAME, "s1", "w1")
    out = _integrate(b, repo, _py("pass"))
    assert out["result"] == "failed" and out["stage"] == "allowlist"
    assert out["outside"] == ["b.txt"]


def test_a_direct_result_already_partly_on_the_tip_counts_only_the_rest(repo):
    """An earlier result W0 (b.txt) of the scope is already on the
    integration branch, and the scope comes back with W = W0 + e.txt: the
    diff from the tip is e.txt alone -- b.txt was checked when W0 merged."""
    git(repo["wt"], "merge", "-q", "--no-ff", "--no-edit", repo["worker"])
    head = git(repo["wt"], "rev-parse", "HEAD")
    git(repo["main"], "checkout", "-q", "worker")
    w = commit(repo["main"], "e.txt", "worker adds e")
    git(repo["main"], "checkout", "-q", "master")
    b = milestone_board()
    _direct_s1(b, "c.txt")
    assert milestone.direct_outside(b, "s1", str(repo["main"]), head, w) == ["e.txt"]
    assert milestone.direct_outside(b, "s1", str(repo["main"]), repo["base"], w) \
        == ["b.txt", "e.txt"]


def test_a_direct_scope_goes_through_the_same_candidate_test(repo):
    """Inside its files, a direct result meets the same merge candidate test
    as any scope: the merge of b and c fails BOTH_FAIL and nothing moves."""
    b = milestone_board()
    _direct_s1(b, "b.txt")
    milestone.assign(b, NAME, "s1", "w1")
    head = git(repo["wt"], "rev-parse", "HEAD")
    out = _integrate(b, repo, BOTH_FAIL)
    assert out["result"] == "failed" and out["stage"] == "test"
    assert git(repo["wt"], "rev-parse", "HEAD") == head
    assert _integrate(b, repo, _py("pass"))["result"] == "merged"


def _worker_in_dir(repo):
    """The worker's result is one file under ``src/dodge/`` (on top of b.txt)."""
    git(repo["main"], "checkout", "-q", "worker")
    (repo["main"] / "src" / "dodge").mkdir(parents=True)
    repo["worker"] = commit(repo["main"], "src/dodge/x.py", "worker adds src/dodge/x.py")
    git(repo["main"], "checkout", "-q", "master")


@pytest.mark.parametrize("entry", ["src/dodge", "src/dodge/", "src/dodge/**"])
def test_a_direct_scopes_directory_entry_holds_the_files_beneath_it(repo, entry):
    """The request names files *or directories* (--paths). A directory entry,
    with or without a trailing slash, holds every file beneath it: integrate
    merges a result inside it, and a file beside it is still outside."""
    _worker_in_dir(repo)
    b = milestone_board()
    _direct_s1(b, f"b.txt, {entry}")
    milestone.assign(b, NAME, "s1", "w1")
    assert _integrate(b, repo, _py("pass"))["result"] == "merged"


def test_a_directory_entry_does_not_hold_a_sibling_with_the_same_prefix(repo):
    """``src/dodge`` holds ``src/dodge/x.py`` and not ``src/dodgeball.py``:
    the worker's result carries both, and only the sibling is outside."""
    _worker_in_dir(repo)
    git(repo["main"], "checkout", "-q", "worker")
    repo["worker"] = commit(repo["main"], "src/dodgeball.py", "worker adds src/dodgeball.py")
    git(repo["main"], "checkout", "-q", "master")
    b = milestone_board()
    _direct_s1(b, "b.txt, src/dodge")
    assert milestone.direct_outside(b, "s1", str(repo["main"]), repo["base"],
                                    repo["worker"]) == ["src/dodgeball.py"]


@pytest.mark.parametrize("path, entry, held", [
    # a directory
    ("src/a/x.py", "src/a", True),
    ("src/a/deep/y.py", "src/a", True),
    # a directory with a trailing slash
    ("src/a/x.py", "src/a/", True),
    # a sibling that only shares the name's start
    ("src/ab/x.py", "src/a", False),
    ("src/ab.py", "src/a", False),
    ("src/ab/x.py", "src/a/", False),
    # a file, exactly
    ("src/a.py", "src/a.py", True),
    ("src/a.pyc", "src/a.py", False),
    ("src/a.py/x", "src/a.py", True),  # the entry is then a directory by that name
    # a path with ..
    ("src/a/../b.py", "src/a", False),
    ("src/a/../b.py", "src/b.py", True),
    ("src/a/../a/x.py", "src/a", True),
    ("../src/a/x.py", "src/a", False),
    ("src/a/x.py", "src/b/../a", True),
    # globs keep their meaning
    ("src/a/x.py", "src/a/*", True),
    ("src/a/d/x.py", "src/a/*", False),
    ("src/a/d/x.py", "src/a/**", True),
])
def test_an_allowlist_entry_covers_by_path_shape(path, entry, held):
    assert milestone._covers(path, entry) is held
    # Read both ways: a recorded directory holds a listed file just the same.
    assert milestone._covers(entry, path) is held


def test_a_direct_scopes_directory_entry_overlaps_a_file_beneath_it():
    """outside: another scope wanting a file under the direct scope's
    directory is an overlap -- and a recorded directory overlaps a file."""
    b = milestone_board()
    key = _open(b)["key"]
    scope = _in(b, key, paths=["Source/Dodge/"])["scope"]
    milestone.assign(b, NAME, scope, "w9")
    milestone.assign(b, NAME, "s1", "w1", concurrency=2)
    b.comment("s1", "DESIGN run.a @ " + "a" * 40 + "\n허용 파일: Source/Other.cpp")
    out = milestone.outside(b, NAME, "s1", ["Source/Dodge/Roll.cpp"], "need it",
                            excluded=["Content/**"])
    assert out["result"] == "overlap" and out["overlaps"][0]["scope"] == scope
    assert milestone._covers("Source/Dodge", "Source/Dodge/Roll.cpp")


def test_a_scope_added_by_a_request_after_the_confirm_request_makes_it_stale(repo):
    """The confirm was asked at h1; an in-scope request then becomes a scope.
    The check reads scopes-open, and once that scope lands at h2 the h1
    request no longer stands for the HEAD there (request_stale)."""
    b, _ = _landing_board(repo)
    h1 = git(repo["wt"], "rev-parse", "HEAD")
    milestone.request_confirm(b, NAME, h1)
    assert milestone.check_request(b, NAME)["state"] == "awaiting"
    scope = _in(b, _open(b)["key"])["scope"]
    rec = milestone.check_request(b, NAME)
    assert rec["state"] == "scopes-open" and scope in rec["scopes"]["open"]
    b.rows[scope]["status"] = "closed"
    h2 = commit(repo["wt"], "r.txt", "the requested scope lands")
    rec = milestone.check_request(b, NAME)
    assert rec["integration_head"] == h2 and rec["request_stale"] is True
    assert rec["state"] == "not-requested"


# --------------------------------------------------------------------------- #
# environment failures, repeats and retraction (claunch-7rmck)
# --------------------------------------------------------------------------- #

def test_a_test_that_fails_on_the_branch_alone_is_not_the_scopes_failure(repo):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    head = git(repo["wt"], "rev-parse", "HEAD")
    out = _integrate(b, repo, FAIL)
    assert out["result"] == "failed" and out["stage"] == "test-base"
    assert out["uncounted"] is True and out["base"]["result"] == "failed"
    assert out["base"]["command"] == FAIL and out["epic_noted"] is True
    assert milestone.failures(b, "s1")["counted"] == 0
    assert b.rows["s1"]["comments"][-1].startswith(f"CANDIDATE BASE FAILED: @ {head[:12]}")
    epic = [c for c in b.rows["E"]["comments"] if c.startswith("INTEGRATION BASE FAILED")]
    assert len(epic) == 1 and epic[0].startswith(f"INTEGRATION BASE FAILED @ {head[:12]}")
    # Again on the same HEAD: the scope gets its line, the epic not a second one.
    assert isinstance(out["base"]["seconds"], float) and "cached" not in out["base"]
    # Again on the same HEAD: the comparison is not run again (the epic says
    # so already); the scope gets its line, the epic not a second one.
    again = _integrate(b, repo, FAIL)
    assert again["stage"] == "test-base" and again["epic_noted"] is False
    assert again["base"]["cached"] is True and again["base"]["command"] == FAIL
    assert len([c for c in b.rows["E"]["comments"]
                if c.startswith("INTEGRATION BASE FAILED")]) == 1
    assert b.rows["s1"]["status"] == "open"
    assert git(repo["wt"], "rev-parse", "HEAD") == head
    assert list(repo["scratch"].iterdir()) == []
    assert not _TEMP_CHECKOUT.search(git(repo["wt"], "worktree", "list"))


def test_a_failure_the_branch_alone_passes_is_counted_and_says_so(repo):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    out = _integrate(b, repo, BOTH_FAIL)
    assert out["stage"] == "test" and out["base"]["result"] == "passed"
    assert out["counted"] == 1
    assert "(base 대조: pass)" in b.rows["s1"]["comments"][-1]


def test_the_same_candidate_failing_again_counts_once_and_never_defers(repo):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    first = _integrate(b, repo, BOTH_FAIL, limit=2)
    second = _integrate(b, repo, BOTH_FAIL, limit=2)
    assert (first["counted"], second["counted"]) == (1, 1)
    assert second["repeat"] is True and second["deferred"] is False
    assert milestone.failures(b, "s1")["repeated"] == 1
    assert b.rows["s1"]["status"] == "open"
    rows = {r["id"]: r for r in milestone.scope_rows(b, NAME)}
    assert rows["s1"]["failures"] == {"counted": 1, "unreachable": 0}


def test_count_failures_keys_on_head_and_worker_and_takes_retractions_off():
    texts = ["MERGE CANDIDATE FAILED: @ aaaaaaaaaaaa + bbbbbbbbbbbb: merge conflict",
             "MERGE CANDIDATE FAILED: @ aaaaaaaaaaaa + bbbbbbbbbbbb = cc: `t` exit 1",
             "MERGE CANDIDATE FAILED: @ aaaaaaaaaaaa + dddddddddddd: merge conflict",
             "SCOPE FAILED: worker gave up", "SCOPE FAILED: worker gave up",
             "FAILURE RETRACTED by sched: env", "GDS6 UNREACHABLE: x"]
    assert milestone.count_failures(texts) == {
        "counted": 3, "unreachable": 1, "play": 0, "repeated": 1, "retracted": 1}
    # A retraction with nothing counted before it takes nothing off.
    assert milestone.count_failures(["FAILURE RETRACTED by x: y",
                                     "SCOPE FAILED: z"])["counted"] == 1


def test_retract_takes_one_back_with_grounds_and_leaves_a_deferral():
    b = milestone_board()
    with pytest.raises(milestone.MilestoneError, match="no counted failure"):
        milestone.retract_failure(b, NAME, "s1", why="w", by="sched")
    for _ in range(2):
        milestone.record_failure(b, NAME, "s1", "worker", "x", limit=2)
    assert b.rows["s1"]["status"] == "deferred"
    for kw, why in (({"why": " ", "by": "s"}, "--why"), ({"why": "w", "by": ""}, "--by")):
        with pytest.raises(milestone.MilestoneError, match=why):
            milestone.retract_failure(b, NAME, "s1", **kw)
    out = milestone.retract_failure(b, NAME, "s1", why="base 대조 실패: 환경 원인", by="sched",
                                    limit=2)
    assert out["counted"] == 1 and out["retracted"] == 1 and out["deferred"] is True
    assert "br undefer" in out["note"]
    assert b.rows["s1"]["comments"][-1] == "FAILURE RETRACTED by sched: base 대조 실패: 환경 원인"


def test_the_cli_retracts(monkeypatch, capsys):
    import argparse
    from claude_launcher import cli_milestone
    b = milestone_board()
    milestone.record_failure(b, NAME, "s1", "worker", "x")
    monkeypatch.setattr(cli_milestone, "_board", lambda args: b)
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers())
    args = p.parse_args(["milestone", "fail", "s1", "--spec", NAME, "--retract",
                         "--why", "env", "--by", "sched", "--json"])
    assert args.func(args) == 0
    assert json.loads(capsys.readouterr().out)["counted"] == 0
    args = p.parse_args(["milestone", "fail", "s1", "--spec", NAME])
    assert args.func(args) != 0


def test_a_moved_head_measures_the_base_again(repo):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    assert _integrate(b, repo, FAIL)["stage"] == "test-base"
    commit(repo["wt"], "d.txt", "integration adds d")
    # The epic records a base failure for the old HEAD only: BOTH_FAIL passes
    # on the new HEAD alone, so the failure is the scope's and counted.
    out = _integrate(b, repo, BOTH_FAIL)
    assert out["stage"] == "test" and out["base"]["result"] == "passed"
    assert "cached" not in out["base"] and out["counted"] == 1


# --------------------------------------------------------------------------- #
# the repository's worktree create hook (claunch-7rmck 5)
# --------------------------------------------------------------------------- #

HOOK = '''\
import os, shutil, subprocess, sys
root, path, branch = (os.environ[k] for k in ("CLAUNCH_WT_ROOT", "CLAUNCH_WT_PATH", "CLAUNCH_WT_BRANCH"))
if os.path.exists(os.path.join(root, "hook-fails")):
    sys.exit("hook refused")
args = (["worktree", "add", "-b", branch, path] + ([os.environ["CLAUNCH_WT_START"]] if os.environ.get("CLAUNCH_WT_START") else [])
        if os.environ.get("CLAUNCH_WT_NEW_BRANCH") == "1" else ["worktree", "add", path, branch])
subprocess.run(["git", "-C", root] + args, check=True)
shutil.copy(os.path.join(root, "ignored.txt"), os.path.join(path, "ignored.txt"))
'''

NEEDS_IGNORED = _py("import os, sys; sys.exit(not os.path.isfile('ignored.txt'))")


def _hooked(repo, cow=False):
    """The main checkout has a gitignored ``ignored.txt`` and a create hook
    that copies it into every checkout it makes."""
    main = Path(repo["main"])
    (main / ".gitignore").write_text("ignored.txt\nhook.py\n.claunch/\nhook-fails\n",
                                     encoding="utf-8")
    (main / "ignored.txt").write_text("x", encoding="utf-8")
    (main / "hook.py").write_text(HOOK, encoding="utf-8")
    (main / ".claunch").mkdir(exist_ok=True)
    (main / ".claunch" / "worktree.yaml").write_text(
        "create:\n  command: [" + json.dumps(sys.executable) + ", "
        + json.dumps(str(main / "hook.py")) + "]\n  timeout: 60\n"
        + ("  cow: true\n" if cow else ""), encoding="utf-8")
    return main


def test_the_candidate_checkout_is_made_by_the_repositorys_create_hook(repo):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    # Without the hook the gitignored file is not in the candidate.
    assert _integrate(b, repo, NEEDS_IGNORED)["stage"] == "test-base"
    git(repo["wt"], "reset", "-q", "--hard", "HEAD")
    _hooked(repo)
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    out = _integrate(b, repo, NEEDS_IGNORED)
    assert out["result"] == "merged", {k: out.get(k) for k in ("stage", "why", "tail", "base", "checkout")}
    # The hook got the HEAD's SHA as an existing branch: detached, no branch made.
    assert {ln.strip("*+ ") for ln in git(repo["wt"], "branch", "--list").splitlines()} == {
        "master", "milestone/shelter-M1", "worker"}
    assert list(repo["scratch"].iterdir()) == []


def test_a_failing_create_hook_is_stage_setup_and_not_counted(repo):
    main = _hooked(repo)
    (main / "hook-fails").write_text("", encoding="utf-8")
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    head = git(repo["wt"], "rev-parse", "HEAD")
    out = _integrate(b, repo, _py("pass"))
    assert out["result"] == "failed" and out["stage"] == "setup"
    assert out["uncounted"] is True and out["counted"] == 0
    assert "hook refused" in out["why"]
    assert b.rows["s1"]["comments"][-1].startswith(f"CANDIDATE SETUP FAILED: @ {head[:12]}")
    assert git(repo["wt"], "rev-parse", "HEAD") == head
    assert not _TEMP_CHECKOUT.search(git(repo["wt"], "worktree", "list"))


def test_the_integration_worktree_is_made_by_the_create_hook(tmp_path):
    main = tmp_path / "repo"
    main.mkdir()
    git(main, "init", "-q", "-b", "master")
    commit(main, "a.txt", "a")
    _hooked({"main": main})
    out = milestone.ensure_worktree({**PLANNER, "repo": str(main)}, str(tmp_path / "wt"))
    assert out["created"] and (tmp_path / "wt" / "ignored.txt").is_file()
    assert git(tmp_path / "wt", "symbolic-ref", "--short", "HEAD") == "milestone/shelter-M1"


def test_a_block_cloning_hook_gets_checkouts_beside_the_repository(repo, monkeypatch):
    """A cow hook works only on the repository's volume: the candidate and
    base checkouts go under the repository's worktrees directory, not the
    session scratch (claunch-7rmck)."""
    from claude_launcher import worktree as worktree_mod

    monkeypatch.delenv(worktree_mod.WORKTREE_DIR_ENV, raising=False)
    main = _hooked(repo, cow=True)
    seen = []
    real = worktree_mod._run_create_hook

    def spy(root, hook, path, name, **kw):
        seen.append(Path(path))
        return real(root, hook, path, name, **kw)

    monkeypatch.setattr(worktree_mod, "_run_create_hook", spy)
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    out = _integrate(b, repo, FAIL)
    assert out["stage"] == "test-base"
    where = worktree_mod.worktrees_dir(main) / "t"
    assert [p.parent for p in seen] == [where, where]
    assert re.fullmatch(r"c-[0-9a-f]{6}", seen[0].name)
    assert re.fullmatch(r"b-[0-9a-f]{6}", seen[1].name)
    assert not any(p.exists() for p in seen)
    assert list(repo["scratch"].iterdir()) == []


def test_a_cow_hook_moves_an_integration_worktree_on_another_volume(tmp_path, monkeypatch):
    from claude_launcher import worktree as worktree_mod

    monkeypatch.delenv(worktree_mod.WORKTREE_DIR_ENV, raising=False)
    main = tmp_path / "repo"
    main.mkdir()
    git(main, "init", "-q", "-b", "master")
    commit(main, "a.txt", "a")
    _hooked({"main": main}, cow=True)
    asked = tmp_path / "other-volume" / "integration"
    monkeypatch.setattr(milestone, "_volume",
                        lambda p: 1 if str(p).startswith(str(main)) else 2)
    out = milestone.ensure_worktree({**PLANNER, "repo": str(main)}, str(asked))
    want = worktree_mod.worktrees_dir(main) / "integration-milestone-shelter-M1"
    assert out["worktree"] == str(want) and out["moved_from"] == str(asked)
    assert (want / "ignored.txt").is_file() and not asked.exists()
    # Asked again with the same path: the worktree there is reused.
    again = milestone.ensure_worktree({**PLANNER, "repo": str(main)}, str(asked))
    assert again["worktree"] == str(want) and again["created"] is False


def test_a_same_volume_path_or_a_plain_hook_keeps_the_asked_directory(tmp_path, monkeypatch):
    main = tmp_path / "repo"
    main.mkdir()
    git(main, "init", "-q", "-b", "master")
    commit(main, "a.txt", "a")
    _hooked({"main": main}, cow=True)
    out = milestone.ensure_worktree({**PLANNER, "repo": str(main)}, str(tmp_path / "wt"))
    assert out["worktree"] == str(tmp_path / "wt") and "moved_from" not in out



# --------------------------------------------------------------------------- #
# temporary checkouts through worktree.create (claunch-5psuz, claunch-t9ska.3)
# --------------------------------------------------------------------------- #

def _spy_checkouts(monkeypatch):
    seen = []
    real = milestone._temp_checkout

    def spy(cwd, path, at):
        seen.append(Path(path))
        return real(cwd, path, at)

    monkeypatch.setattr(milestone, "_temp_checkout", spy)
    return seen


def test_checkouts_go_under_the_worktrees_dir_with_short_names(repo, monkeypatch):
    from claude_launcher import worktree as worktree_mod

    seen = _spy_checkouts(monkeypatch)
    made = []
    real_create = worktree_mod.create

    def spy_create(*a, **kw):
        wt = real_create(*a, **kw)
        made.append(worktree_mod._read_record(wt.path))
        return wt

    monkeypatch.setattr(worktree_mod, "create", spy_create)
    root = worktree_mod.worktrees_dir(repo["main"]) / "t"
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    out = _integrate(b, repo, FAIL)
    assert out["stage"] == "test-base"
    assert [p.parent for p in seen] == [root, root]
    assert re.fullmatch(r"c-[0-9a-f]{6}", seen[0].name)
    assert re.fullmatch(r"b-[0-9a-f]{6}", seen[1].name)
    assert out["checkout"] == {"root": str(root), "path": str(seen[0]),
                               "path_len": len(str(seen[0]))}
    assert out["base"]["checkout"]["path"] == str(seen[1])
    # Made by worktree.create: a temp creation record naming this process.
    assert [r["purpose"] for r in made] == ["temp", "temp"]
    assert all(r["pid"] == os.getpid() for r in made)
    # Both checkouts are gone, and nothing went to the scratch.
    assert list(root.iterdir()) == []
    assert list(repo["scratch"].iterdir()) == []


def test_a_test_base_answer_carries_the_candidates_tail(repo):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    fail = _py("import sys; print('candidate says why'); sys.exit(3)")
    out = _integrate(b, repo, fail)
    assert out["stage"] == "test-base" and out["exit"] == 3
    assert out["command"] == fail and "candidate says why" in out["tail"]


def _dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _age(path, *, pid, age, host=None):
    """Make the temporary checkout's creation record name ``pid`` on
    ``host``, started ``age`` seconds ago: what an interrupted integrate
    leaves."""
    import socket
    import time

    from claude_launcher import worktree as worktree_mod

    record = worktree_mod._read_record(path)
    record.update(pid=pid, started=time.time() - age, host=host or socket.gethostname())
    worktree_mod._write_record(path, record)


def test_a_dead_owners_old_checkout_is_cleaned_and_nothing_else(repo, tmp_path):
    import socket
    import time

    from claude_launcher import worktree as worktree_mod
    from claude_launcher import worktree_remove

    old = worktree_remove.TEMP_STALE_SECONDS + 60
    dead = _dead_pid()
    # made first, aged after: a temp create reaps before it makes its own
    gone, live, young, elsewhere = (
        worktree_mod.create(repo["main"], n, detach=True, purpose=worktree_mod.PURPOSE_TEMP).path
        for n in ("c-aaaaaa", "c-bbbbbb", "b-cccccc", "b-dddddd"))
    _age(gone, pid=dead, age=old)
    _age(live, pid=os.getpid(), age=old)
    _age(young, pid=dead, age=60)
    _age(elsewhere, pid=dead, age=old, host="another-host")
    unowned = tmp_path / "unowned"
    git(repo["wt"], "worktree", "add", "--detach", str(unowned), "HEAD")
    # A checkout the old C:/cm root left: no creation record, an owner file beside it.
    cm = tmp_path / "cm"
    legacy = cm / "c-ffffff"
    git(repo["wt"], "worktree", "add", "--detach", str(legacy), "HEAD")
    (cm / "c-ffffff.owner.json").write_text(json.dumps(
        {"pid": dead, "host": socket.gethostname(), "session": "s0",
         "started": time.time() - old}), encoding="utf-8")
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    out = _integrate(b, repo, BOTH_PASS)
    assert out["result"] == "merged"
    assert sorted(out["checkout"]["cleaned"]) == sorted([str(gone), str(legacy)])
    assert not gone.exists() and not legacy.exists()
    assert not (cm / "c-ffffff.owner.json").exists()
    for kept in (live, young, elsewhere, unowned):
        assert kept.is_dir(), kept
    listed = git(repo["wt"], "worktree", "list")
    assert "c-aaaaaa" not in listed and "c-bbbbbb" in listed


def test_the_checkout_root_setting_and_the_c_cm_default_are_gone():
    from claude_launcher import store

    assert "milestone_checkout_dir" not in store.DAEMON_DEFAULTS
    for name in ("checkout_root", "WINDOWS_CHECKOUT_ROOT", "_clean_stale", "_place",
                 "OWNER_SUFFIX", "_on_drive"):
        assert not hasattr(milestone, name), name


# --------------------------------------------------------------------------- #
# closing an assigned scope, a refused close, a re-call (claunch-bcbtp)
# --------------------------------------------------------------------------- #

def test_a_merged_scope_is_unassigned_then_closed_and_merged_names_the_worker(repo):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    out = _integrate(b, repo, BOTH_PASS)
    assert out["result"] == "merged"
    assert b.rows["s1"]["status"] == "closed" and b.rows["s1"]["assignee"] == ""
    note = b.rows["s1"]["comments"][-1]
    assert note.startswith("MILESTONE MERGED") and "- worker: w1" in note
    # Unassigned before the close: the order bd needs.
    order = [c[0] if c[0] == "close" else c[2] for c in b.calls
             if c[1] == "s1" and c[0] in ("update", "close")]
    assert order[-2:] == [("--assignee", ""), "close"]


def test_a_refused_close_puts_the_branch_back_and_the_assignee_too(repo):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    head = git(repo["wt"], "rev-parse", "HEAD")
    b.refuse_close = True
    out = _integrate(b, repo, BOTH_PASS)
    assert out["result"] == "failed" and out["stage"] == "board-close"
    assert out["reverted"] is True and out["assignee_restored"] is True
    assert "cannot close s1" in out["error"] and out["merge"] != head
    assert "checkout" in out and out["uncounted"] is True
    assert git(repo["wt"], "rev-parse", "HEAD") == head
    assert git(repo["wt"], "status", "--porcelain") == ""
    assert b.rows["s1"]["status"] == "open" and b.rows["s1"]["assignee"] == "w1"
    assert milestone.failures(b, "s1")["counted"] == 0
    # Accepted the next time: the whole integrate runs again and merges.
    b.refuse_close = False
    assert _integrate(b, repo, BOTH_PASS)["result"] == "merged"


def _merge_left_unrecorded(b, repo):
    """The live state of sz-m1 5tq.2: the branch holds the scope's merge,
    the board does not (the close was refused after the fast-forward)."""
    head = git(repo["wt"], "rev-parse", "HEAD")
    git(repo["wt"], "-c", "user.name=t", "-c", "user.email=t@t", "merge", "--no-ff",
        "-q", "-m", f"milestone {NAME}: merge s1 ({repo['worker'][:12]})", repo["worker"])
    return head, git(repo["wt"], "rev-parse", "HEAD")


def test_a_re_call_after_a_merge_finishes_only_the_board(repo, tmp_path):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    was, merge = _merge_left_unrecorded(b, repo)
    marker = tmp_path / "test-ran"
    out = _integrate(b, repo, _py(f"open(r'{marker}', 'w').close()"))
    assert out["result"] == "merged" and out["recovered"] is True
    assert out["merge"] == merge and out["head"] == was
    assert not marker.exists()                                   # no test run
    assert git(repo["wt"], "rev-parse", "HEAD") == merge         # branch untouched
    assert b.rows["s1"]["status"] == "closed" and b.rows["s1"]["assignee"] == ""
    note = b.rows["s1"]["comments"][-1]
    assert f"- merge: {merge}" in note and f"(was {was})" in note
    assert "- worker: w1" in note and "- recovered:" in note
    with pytest.raises(milestone.MilestoneError, match="already closed"):
        _integrate(b, repo, BOTH_PASS)


def test_a_closed_scope_without_merged_is_recovered_and_names_the_assigned_worker(repo):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    _, merge = _merge_left_unrecorded(b, repo)
    # Closed and unassigned, then the MERGED comment failed.
    b.rows["s1"].update(status="closed", assignee="")
    out = _integrate(b, repo, BOTH_PASS)
    assert out["recovered"] is True
    assert "- worker: w1" in b.rows["s1"]["comments"][-1]
    assert [c for c in b.calls if c[0] == "close"] == []


def test_another_scopes_merge_on_the_branch_is_not_recovered(repo):
    b = milestone_board()
    milestone.assign(b, NAME, "s2", "w1")
    _merge_left_unrecorded(b, repo)   # a merge of s1, not s2
    out = milestone.integrate(
        b, NAME, "s2", worktree=str(repo["wt"]), branch="milestone/shelter-M1",
        worker_sha=repo["worker"], base_sha=repo["base"], test_cmd=_py("pass"),
        scratch=str(repo["scratch"]))
    assert "recovered" not in out


def test_the_land_close_of_an_assigned_check_unassigns_first():
    b = milestone_board()
    b.rows["check"]["assignee"] = "someone"
    milestone._close_check(b, "check", "a1", "m" * 40)
    assert b.rows["check"]["status"] == "closed" and b.rows["check"]["assignee"] == ""



# --------------------------------------------------------------------------- #
# a scope the worker still claims (claunch-5vnz8)
# --------------------------------------------------------------------------- #

def _claim(b, scope, worker):
    b.rows[scope].update(status="in_progress", assignee=worker)


def _release(b, scope, worker):
    """The worker's own release (milestone-worker-v2 report step): status
    only, the assignee stays."""
    sched, b.actor = b.actor, worker
    b.update(scope, "--status", "open")
    b.actor = sched


def test_a_released_and_reported_scope_is_a_candidate_and_not_ready():
    """(a) state sees a result to try; (b) the ready query does not offer the
    scope to another worker (claunch-5vnz8)."""
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    _claim(b, "s1", "w1")
    _release(b, "s1", "w1")
    b.comment("s1", "SCOPE REPORT: abc @ origin/x")
    row = {r["id"]: r for r in milestone.scope_rows(b, NAME)}["s1"]
    assert row["state"] == "candidate" and row["worker"] == "w1"
    assert "s1" not in [r["id"] for r in b.ready("E")]
    assert "s1" not in milestone.state(b, NAME)["ready"]


def test_the_fake_board_refuses_to_reassign_a_live_claim_as_bd_does():
    b = milestone_board()
    _claim(b, "s1", "w1")
    with pytest.raises(milestone.MilestoneError, match="held by w1"):
        b.update("s1", "--assignee", "")
    b.actor = "w1"                          # the holder itself releases it
    b.update("s1", "--status", "open")
    b.actor = "sched"                       # then the scheduler may unassign
    b.update("s1", "--assignee", "")
    assert b.rows["s1"]["assignee"] == "" and b.rows["s1"]["status"] == "open"


def test_a_claimed_scope_is_held_untested_until_the_worker_releases_it(repo, tmp_path):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    _claim(b, "s1", "w1")
    head = git(repo["wt"], "rev-parse", "HEAD")
    marker = tmp_path / "test-ran"
    out = _integrate(b, repo, _py(f"open(r'{marker}', 'w').close()"))
    assert out["result"] == "held" and out["stage"] == "claimed"
    assert out["holder"] == "w1" and out["uncounted"] is True
    assert "--status open (the assignee stays)" in out["why"]
    assert not marker.exists()
    assert git(repo["wt"], "rev-parse", "HEAD") == head
    assert b.rows["s1"]["status"] == "in_progress"
    # The worker releases its claim the way milestone-worker-v2 says: merged,
    # and MERGED names the worker from its assignment.
    _release(b, "s1", "w1")
    out = _integrate(b, repo, BOTH_PASS)
    assert out["result"] == "merged" and b.rows["s1"]["status"] == "closed"
    assert "- worker: w1" in b.rows["s1"]["comments"][-1]


def test_a_claimed_scope_is_not_recovered_either(repo):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    _merge_left_unrecorded(b, repo)
    _claim(b, "s1", "w1")
    out = _integrate(b, repo, BOTH_PASS)
    assert out["stage"] == "claimed" and "recovered" not in out
    _release(b, "s1", "w1")
    assert _integrate(b, repo, BOTH_PASS)["recovered"] is True
    with pytest.raises(milestone.MilestoneError, match="claimed by w1"):
        _claim(b, "s2", "w1")
        milestone._recover(b, "s2", b.rows["s2"], worktree=str(repo["wt"]),
                           branch="milestone/shelter-M1", head="x", base="y",
                           worker="z", fetched="", unverified="")


def _counting_shows(b):
    """Wrap ``b.show`` to count calls per id."""
    seen = []
    real = b.show

    def show(iid):
        seen.append(iid)
        return real(iid)
    b.show = show
    return seen


def test_an_open_sub_issue_holds_the_scope_untested(repo, tmp_path):
    """claunch-po8mi: a sub-issue the worker made under its scope and left
    open holds the merge -- untested, uncounted, with the ids and the commands
    that clear it -- and the merge goes on once it is closed."""
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    b.add("s1.1", parent="s1")
    b.add("s1.2", parent="s1", status="in_progress")
    b.add("s1.3", parent="s1", status="closed")
    head = git(repo["wt"], "rev-parse", "HEAD")
    marker = tmp_path / "test-ran"
    out = _integrate(b, repo, _py(f"open(r'{marker}', 'w').close()"))
    assert out["result"] == "held" and out["stage"] == "subissues"
    assert out["uncounted"] is True
    assert [(s["id"], s["status"]) for s in out["subissues"]] == [
        ("s1.1", "open"), ("s1.2", "in_progress")]
    assert out["commands"] == [f'claunch beads close {i} --reason "<what closed it>"'
                               for i in ("s1.1", "s1.2")]
    assert "s1.1 s1.2" in out["why"] and "partial" in out["why"]
    assert not marker.exists()
    assert git(repo["wt"], "rev-parse", "HEAD") == head
    assert b.rows["s1"]["status"] == "open"
    assert not [c for c in b.rows["s1"]["comments"] if c.startswith(milestone.CANDIDATE_FAILED)]
    for i in ("s1.1", "s1.2"):
        b.rows[i]["status"] = "closed"
    out = _integrate(b, repo, BOTH_PASS)
    assert out["result"] == "merged" and b.rows["s1"]["status"] == "closed"


def test_the_claim_is_judged_before_the_sub_issues(repo):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    _claim(b, "s1", "w1")
    b.add("s1.1", parent="s1")
    assert _integrate(b, repo, BOTH_PASS)["stage"] == "claimed"


def test_the_held_sub_issue_answer_reads_the_scope_once(repo):
    """The sub-issues come off the ``show`` row integrate already reads for the
    scope's comments (claunch-po8mi review 2, ahead of claunch-9t9bt's relay):
    one read of the scope, none per sub-issue."""
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    b.add("s1.1", parent="s1")
    b.add("s1.2", parent="s1")
    seen = _counting_shows(b)
    assert _integrate(b, repo, BOTH_PASS)["stage"] == "subissues"
    assert seen == ["E", "s1"]              # the epic check, then the scope once


@pytest.mark.parametrize("subissue", [None, "closed"])
def test_a_merge_reads_the_board_as_often_with_or_without_sub_issues(repo, subissue):
    """A merge costs the same reads whether or not the scope has (closed)
    sub-issues: the check adds no board call."""
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    if subissue:
        b.add("s1.1", parent="s1", status=subissue)
    seen = _counting_shows(b)
    assert _integrate(b, repo, BOTH_PASS)["result"] == "merged"
    assert seen == ["E", "s1", "s1"]


def test_open_subissues_keeps_parent_child_rows_only():
    shown = {"dependents": [
        {"id": "a", "status": "open", "title": "A", "dependency_type": "parent-child"},
        {"id": "b", "status": "closed", "dependency_type": "parent-child"},
        {"id": "c", "status": "open", "dependency_type": "blocks"},
        {"id": "d", "status": "blocked", "dependency_type": "parent-child"}]}
    assert [s["id"] for s in milestone.open_subissues(shown)] == ["a", "d"]
    assert milestone.open_subissues({}) == []


# --------------------------------------------------------------------------- #
# claunch-thulc: the ready query asks for every row; a cut answer is not
# read as "blocked"
# --------------------------------------------------------------------------- #

def test_the_ready_query_asks_for_every_row():
    """bd's default limit of 100 cut sz-m1's ready set (claunch-thulc)."""
    args = milestone.ready_args("E")
    assert args[-2:] == ["--limit", "0"]
    assert args[:8] == ["ready", "--parent", "E", "--unassigned", "--type", "task",
                        "--sort", "priority"]


class CutBoard(FakeBoard):
    """A board whose ready answer is cut at ``cut`` rows, as a board host on
    older code answers (``ready_cut`` says so, as CliBoard does)."""

    cut = 2

    def ready(self, epic):
        return super().ready(epic)[:self.cut]

    def ready_cut(self, epic):
        return milestone.READY_CUT_WARNING + ": 보드 호스트 h"


def _cut_board():
    b = milestone_board(scopes=("s1", "s2", "s3", "s4", "s5", "s6"), board=CutBoard())
    b.rows["s4"]["blocked_by"] = ["s1"]                 # an open blocker
    b.rows["s5"]["status"] = "in_progress"              # not open: cannot tell
    # a dependency kind bd may hold an issue on by a rule not repeated here
    b.rows["s6"]["dependencies"] = [{"id": "x", "dependency_type": "waits-for"}]
    return b


def test_a_cut_ready_answer_judges_the_rest_by_their_rows():
    st = milestone.state(_cut_board(), NAME)
    assert st["ready"] == ["s1", "s2", "s3"], "s3 is ready by its row, past the cut"
    assert st["blocked"] == ["s4"]
    assert st["unknown"] == ["s5", "s6"]
    assert st["warnings"] == [milestone.READY_CUT_WARNING + ": 보드 호스트 h"]
    assert st["next"] == "assign"


def test_an_unknown_scope_is_assigned_with_the_warning():
    b = _cut_board()
    got = milestone.assign(b, NAME, "s5", "w1")
    assert got["ready_unknown"] is True and got["warnings"]
    assert b.rows["s5"]["assignee"] == "w1"
    assert b.rows["s5"]["comments"][-1].endswith(
        "ready 여부 미확인으로 배정: " + milestone.READY_CUT_WARNING + ": 보드 호스트 h")
    with pytest.raises(milestone.MilestoneError, match="not ready"):
        milestone.assign(b, NAME, "s4", "w2", concurrency=3)


def test_an_unknown_scope_still_waits_for_room():
    b = _cut_board()
    milestone.assign(b, NAME, "s1", "w1")
    with pytest.raises(milestone.MilestoneError, match="in progress already, concurrency 1"):
        milestone.assign(b, NAME, "s5", "w2")


def test_a_whole_ready_answer_leaves_the_rest_blocked_with_no_warning():
    b = milestone_board(scopes=("s1", "s2"))
    b.rows["s2"]["status"] = "in_progress"
    st = milestone.state(b, NAME)
    assert st["blocked"] == ["s2"] and st["unknown"] == [] and st["warnings"] == []


def test_cli_board_reads_the_cut_mark(monkeypatch):
    board = milestone.CliBoard(".")
    answers = iter([{"items": [{"id": "s1"}], "truncated": True, "warning": "W"},
                    [{"id": "s1"}]])
    monkeypatch.setattr(board, "run", lambda args: next(answers))
    assert [r["id"] for r in board.ready("E")] == ["s1"] and board.ready_cut("E") == "W"
    board.ready("E")
    assert board.ready_cut("E") == ""


# --------------------------------------------------------------------------- #
# awaiting-integrate (claunch-0d6c2, sched th-e8db67 m-42746270)
# --------------------------------------------------------------------------- #
def test_awaiting_integrate_is_removed_by_integrate_whatever_the_answer(repo):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    L = milestone.LABEL_AWAITING_INTEGRATE
    # a failing candidate: the label was there, integrate takes it off
    b.rows["s1"]["labels"].append(L)
    out = _integrate(b, repo, BOTH_FAIL)
    assert out["result"] == "failed" and L not in b.rows["s1"]["labels"]
    # a held scope (partial): taken off too
    b.rows["s1"]["labels"].append(L)
    out = _integrate(b, repo, BOTH_PASS, partial=True)
    assert out["result"] == "held" and L not in b.rows["s1"]["labels"]
    # merged: taken off and the scope closed
    b.rows["s1"]["labels"].append(L)
    out = _integrate(b, repo, BOTH_PASS)
    assert out["result"] == "merged" and b.rows["s1"]["status"] == "closed"
    assert L not in b.rows["s1"]["labels"]


def test_awaiting_integrate_is_kept_on_a_stale_integrate(repo, monkeypatch):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    L = milestone.LABEL_AWAITING_INTEGRATE
    b.rows["s1"]["labels"].append(L)

    def fake_run(cmd, checkout, timeout):
        # the integration branch moves while the candidate test runs
        git(repo["wt"], "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-q", "--allow-empty", "-m", "moved")
        return None

    monkeypatch.setattr(milestone, "_run_candidate_tests", fake_run)
    out = _integrate(b, repo, BOTH_PASS)
    assert out["result"] == "stale" and L in b.rows["s1"]["labels"]


def test_mark_candidates_awaiting_labels_only_candidate_scopes():
    b = milestone_board()
    L = milestone.LABEL_AWAITING_INTEGRATE
    milestone.assign(b, NAME, "s1", "w1")
    # s1 reported after its assignment: candidate; s2 is assigned too, no report yet
    b.rows["s1"]["comments"].append(f"{milestone.SCOPE_REPORT}: <result>")
    milestone.assign(b, NAME, "s2", "w2", concurrency=2)
    out = milestone.mark_candidates_awaiting(b, NAME)
    assert out == {"labeled": ["s1"], "already": [], "failed": []}
    assert L in b.rows["s1"]["labels"] and L not in b.rows["s2"]["labels"]
    again = milestone.mark_candidates_awaiting(b, NAME)
    assert again == {"labeled": [], "already": ["s1"], "failed": []}


def test_awaiting_integrate_prints_a_scope_before_the_next_one_is_handled():
    """s1433-bl re-review: each scope's line is out before the next scope
    is written (a buffered on_result that returns at the end fails here)."""
    import argparse
    import contextlib
    import io
    from claude_launcher import cli_milestone

    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    b.rows["s1"]["comments"].append(f"{milestone.SCOPE_REPORT}: <result>")
    milestone.assign(b, NAME, "s2", "w2", concurrency=2)
    b.rows["s2"]["comments"].append(f"{milestone.SCOPE_REPORT}: <result>")
    real_update = b.update
    snapshots = []

    def update(iid, *args):
        if "--add-label" in args and iid == "s2":
            # when the second scope is written: the first scope's outcome is
            # already labeled on the board and its line is already out
            snapshots.append((milestone.LABEL_AWAITING_INTEGRATE in b.rows["s1"]["labels"],
                              buf.getvalue().splitlines()))
        return real_update(iid, *args)

    b.update = update
    parser = argparse.ArgumentParser()
    cli_milestone.register(parser.add_subparsers())
    args = parser.parse_args(["milestone", "awaiting-integrate", "--spec", NAME])
    orig = cli_milestone._board
    cli_milestone._board = lambda a: b
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            code = args.func(args)
    finally:
        cli_milestone._board = orig
    assert code == 0
    (state,) = snapshots
    assert state[0] is True
    assert state[1] == ["awaiting-integrate: s1 labeled"], state[1]


def test_awaiting_integrate_reports_each_scope_at_once_and_keeps_going_after_a_failure():
    """s1433-bl review (1): the one-off command prints each scope as it is
    handled, keeps going when one write fails, and exits non-zero then."""
    import argparse
    from claude_launcher import cli_milestone

    b = milestone_board()
    L = milestone.LABEL_AWAITING_INTEGRATE
    milestone.assign(b, NAME, "s1", "w1")
    b.rows["s1"]["comments"].append(f"{milestone.SCOPE_REPORT}: <result>")
    milestone.assign(b, NAME, "s2", "w2", concurrency=2)
    b.rows["s2"]["comments"].append(f"{milestone.SCOPE_REPORT}: <result>")
    milestone.assign(b, NAME, "s3", "w3", concurrency=3)
    b.rows["s3"]["comments"].append(f"{milestone.SCOPE_REPORT}: <result>")
    real_update = b.update

    def failing_update(iid, *args):
        if iid == "s2" and "--add-label" in args:
            raise milestone.MilestoneError("board refused")
        return real_update(iid, *args)

    b.update = failing_update
    seen = []
    out = milestone.mark_candidates_awaiting(
        b, NAME, on_result=lambda i, st, why="": seen.append((i, st, bool(why))))
    assert out["labeled"] == ["s1", "s3"] and out["already"] == []
    assert [f["scope"] for f in out["failed"]] == ["s2"]
    assert "board refused" in out["failed"][0]["why"]
    assert seen == [("s1", "labeled", False), ("s2", "failed", True), ("s3", "labeled", False)]
    assert L in b.rows["s1"]["labels"] and L not in b.rows["s2"]["labels"]
    assert L in b.rows["s3"]["labels"]
    # through the CLI: one line per scope, exit 1 when a scope failed
    import io
    import contextlib
    b2 = milestone_board()
    milestone.assign(b2, NAME, "s1", "w1")
    b2.rows["s1"]["comments"].append(f"{milestone.SCOPE_REPORT}: <result>")
    milestone.assign(b2, NAME, "s2", "w2", concurrency=2)
    b2.rows["s2"]["comments"].append(f"{milestone.SCOPE_REPORT}: <result>")
    real_update2 = b2.update

    def failing_update2(iid, *args):
        if iid == "s1" and "--add-label" in args:
            raise milestone.MilestoneError("board refused")
        return real_update2(iid, *args)

    b2.update = failing_update2
    parser = argparse.ArgumentParser()
    cli_milestone.register(parser.add_subparsers())
    args = parser.parse_args(["milestone", "awaiting-integrate", "--spec", NAME])
    orig = cli_milestone._board
    cli_milestone._board = lambda a: b2
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            code = args.func(args)
    finally:
        cli_milestone._board = orig
    lines = buf.getvalue().splitlines()
    assert code == 1
    assert lines[0].startswith("awaiting-integrate: s1 failed — ") and "board refused" in lines[0]
    assert lines[1] == "awaiting-integrate: s2 labeled"
    assert lines[2].startswith("awaiting-integrate: labeled s2; already -; failed s1")
    # running it again is safe: s2 is already labeled, s1 is retried
    b2.update = real_update2
    again = milestone.mark_candidates_awaiting(b2, NAME)
    assert again == {"labeled": ["s1"], "already": ["s2"], "failed": []}


def test_publish_marks_a_scope_branch_only(repo, tmp_path):
    b = milestone_board()
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(remote)], check=True)
    git(repo["main"], "remote", "add", "origin", str(remote))
    git(repo["main"], "push", "-q", "origin", "master")
    git(repo["main"], "checkout", "-q", "worker")
    git(repo["main"], "push", "-q", "origin", "HEAD:refs/heads/scope/s1")
    planner = {**PLANNER, "remote": "origin"}
    out = milestone.publish(planner, str(repo["main"]), "scope/s1", board=b)
    assert out["awaiting_integrate"] == "s1" and "warning" not in out
    assert milestone.LABEL_AWAITING_INTEGRATE in b.rows["s1"]["labels"]
    assert milestone.LABEL_AWAITING_INTEGRATE not in b.rows["s2"]["labels"]
    # the integration publish never marks anything
    b.rows["s1"]["labels"].remove(milestone.LABEL_AWAITING_INTEGRATE)
    out2 = milestone.publish({**planner, "integration_branch": "milestone/shelter-M1"},
                             str(repo["wt"]), "milestone/shelter-M1", integration=True,
                             board=b)
    assert "awaiting_integrate" not in out2
    assert milestone.LABEL_AWAITING_INTEGRATE not in b.rows["s1"]["labels"]
    assert milestone.LABEL_AWAITING_INTEGRATE not in b.rows["s2"]["labels"]
