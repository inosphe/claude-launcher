"""Merge train shadow mode (claunch-ary2g.1.2): store, verdicts, runner, clock, CLI.

The train tool (``tools/preview_land.py --train``, claunch-ary2g.1.1) is
replaced at its one subprocess boundary: a fake runner for the unit tests, a
fake ``tools/preview_land.py`` in a scratch git repository for the
integration tests. The tool's output follows the .1.2 INTERFACE CONTRACT:
``train: <n> <ref> -> <tree> exit <code>``.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_launcher import merge_train, merge_train_cli, test_window
from claude_launcher.daemon import merge_train as clock_mod

BASE = "b" * 40
BASE2 = "c" * 40
TIP_A, TIP_B, TIP_C = "a1" * 20, "a2" * 20, "a3" * 20
REPO = "/repo/.git"


def rows(*items):
    return [{"issue": i, "tip": t, "seq": n, "branch": f"br-{i}", "status": s, "leader": "s29"}
            for n, (i, t, s) in enumerate(items, 1)]


def line(n, ref, tree, code):
    return f"train: {n} {ref or '-'} -> {tree or '-'} exit {code}"


@pytest.fixture
def store(tmp_path):
    return merge_train.Store(tmp_path / "mt.sqlite3")


def states(store):
    return {c["issue"]: c["state"] for c in store.status(REPO)["candidates"]}


# --- the tool's output and the verdicts -----------------------------------

def test_parse_lines_reads_contract_lines_and_dashes():
    text = "\n".join(["noise", line(1, "refs/claunch/train/x/1", "t1", 0),
                      line(2, None, "t2", 1), line(3, None, None, 3)])
    assert merge_train.parse_lines(text) == [
        {"n": 1, "ref": "refs/claunch/train/x/1", "tree": "t1", "exit": 0},
        {"n": 2, "ref": None, "tree": "t2", "exit": 1},
        {"n": 3, "ref": None, "tree": None, "exit": 3},
    ]


MEMBERS = [{"issue": "A", "tip": TIP_A}, {"issue": "B", "tip": TIP_B}, {"issue": "C", "tip": TIP_C}]


def test_judge_red_is_attributed_to_the_first_failed_prefix_and_stops():
    v = merge_train.judge(MEMBERS, merge_train.parse_lines(
        "\n".join([line(1, "r1", "t1", 0), line(2, None, "t2", 1)])), 1)
    assert [x["verdict"] for x in v] == ["green", "red", "queued"]
    assert v[1]["note"] == "prefix 2 failed; prefix 1 passed"
    assert "stopped at prefix 2" in v[2]["note"]


def test_judge_conflict_and_cannot_run():
    v = merge_train.judge(MEMBERS, merge_train.parse_lines(line(1, None, None, 3)), 3)
    assert [x["verdict"] for x in v] == ["conflict", "queued", "queued"]
    v = merge_train.judge(MEMBERS, [], 2)
    assert {x["verdict"] for x in v} == {"queued"}
    assert v[0]["note"] == "tool could not run (exit 2)"


def test_judge_a_budget_cut_off_prefix_is_not_red_and_the_train_stops_there():
    """claunch-715fj: a prefix the gate's time budget cut off before any
    failure is not a red. The tool prints its own code for that
    (``preview_land.BUDGET_CANNOT_TELL``), which is neither a pass (0) nor a
    failure (1); an earlier build printed ``MEASURE_FAILED`` (1) instead and
    the receipt's ``exit`` read as a failure nobody saw."""
    v = merge_train.judge(MEMBERS, merge_train.parse_lines(
        "\n".join([line(1, "r1", "t1", 0), line(2, None, "t2", 6)])), 6)
    assert [x["verdict"] for x in v] == ["green", "queued", "queued"]
    assert "budget" in v[1]["note"] and "not green" in v[1]["note"]
    assert "stopped at prefix 2" in v[2]["note"]


def test_a_budget_cut_off_prefix_still_stops_the_train_behind_it():
    """The cut-off prefix was not measured, so the prefixes behind it were not
    either (claunch-715fj)."""
    v = merge_train.judge(MEMBERS, merge_train.parse_lines(line(1, None, "t1", 6)), 6)
    assert [x["verdict"] for x in v] == ["queued", "queued", "queued"]
    assert "stopped at prefix 1" in v[1]["note"]


def test_a_budget_cut_off_stays_queued_and_never_becomes_red(store):
    """The state the store writes is the one a leader acts on: a budget
    cut-off must leave the candidate waiting, not take it out of the queue the
    way red does, and must not spend the one auto-remeasure ``red`` gets
    (claunch-715fj)."""
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested")))
    _measure(store, line(1, None, "t1", 6), 6)
    assert states(store) == {"A": "queued"}
    assert [m["issue"] for m in store.next_members(REPO, BASE)] == ["A"]
    cand = store.status(REPO)["candidates"][0]
    assert cand["remeasures"] == 0 and "budget" in cand["note"]


def test_the_receipt_lists_no_red_prefix_for_a_budget_cut_off(store, tmp_path):
    """``red_prefixes`` is what a reader scans for a failure; a budget cut-off
    belongs to no prefix's failure (claunch-715fj)."""
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    receipt = merge_train.run_train(store, train["id"], str(tmp_path / "s"), command=["tool"],
                                    tool_runner=lambda *a, **k: SimpleNamespace(
                                        returncode=6, stdout=line(1, None, "t1", 6), stderr=""),
                                    acquire=lambda cls, **kw: FakeGrant(),
                                    ensure=lambda *a: True)
    assert receipt["red_prefixes"] == []
    assert receipt["lines"] == [{"n": 1, "ref": None, "tree": "t1", "exit": 6}]


def test_judge_an_exit_one_is_still_the_red_verdict():
    """The other half of claunch-715fj: separating the budget cut-off must not
    weaken red. ``exit 1`` is the tool's "a failure was seen" and stays fatal
    to the candidate -- a receipt with a real red on it keeps that red even
    when a budget line was printed elsewhere in the run's output."""
    text = "\n".join([line(1, "r1", "t1", 0), line(2, None, "t2", 1)])
    v = merge_train.judge(MEMBERS, merge_train.parse_lines(text), 1)
    assert [x["verdict"] for x in v] == ["green", "red", "queued"]
    assert v[1]["note"] == "prefix 2 failed; prefix 1 passed"


def test_train_argv_follows_the_contract():
    assert merge_train.train_argv(["tool"], BASE, [TIP_A, TIP_B], "/s") == [
        "tool", "--train", "--base", BASE, "--branch", TIP_A, "--branch", TIP_B, "--scratch", "/s"]


def test_a_budget_cut_off_exit_means_the_same_across_the_two_modules():
    """The code is the tool's, the reading is the store's: one constant, both
    sides import it (claunch-715fj)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "preview_land", Path(__file__).resolve().parent.parent / "tools" / "preview_land.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    assert merge_train.BUDGET_CANNOT_TELL == tool.BUDGET_CANNOT_TELL
    assert merge_train.classify_line({"n": 1, "ref": None, "tree": "t", "exit": 6}) == (
        "budget_cannot_tell")


def test_an_unknown_exit_is_queued_where_the_tool_printed_nothing_it_knows():
    """A code this store has no rule for stops the train and keeps the
    candidate waiting (the else branch that was already there)."""
    assert merge_train.classify_line({"n": 1, "ref": None, "tree": "t", "exit": 9}) == (
        "cannot_tell")
    v = merge_train.judge(MEMBERS, merge_train.parse_lines(line(1, None, "t1", 9)), 9)
    assert v[0]["verdict"] == "queued" and "exit 9" in v[0]["note"]


# --- reconcile: queued, invalid, stale, left ------------------------------

def test_reconcile_queues_unsettled_rows_in_seq_order(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(
        ("A", TIP_A, "requested"), ("B", TIP_B, "deferred"), ("X", TIP_C, "landed")))
    cands = store.status(REPO)["candidates"]
    assert [(c["issue"], c["pos"], c["state"]) for c in cands] == [("A", 1, "queued"),
                                                                   ("B", 2, "queued")]


def test_repush_goes_to_the_back_of_the_queue(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested"),
                                                      ("B", TIP_B, "requested")))
    later = [{"issue": "A", "tip": TIP_A, "seq": 9, "status": "requested"},
             {"issue": "B", "tip": TIP_B, "seq": 2, "status": "requested"}]
    store.reconcile(REPO, "/co", "master", BASE, later)
    assert [c["issue"] for c in store.status(REPO)["candidates"]] == ["B", "A"]


#: The store's default bundle length is 1 — one candidate per train, because a
#: prefix costs the whole selection and a longer bundle outruns the tool's hour.
#: The tests that exercise how several prefixes are ordered, attributed and
#: measured ask for the multi-candidate bundle by name instead of leaning on
#: the default.
BUNDLE = 3


def _measure(store, output, code, length=3, repo=REPO):
    members = store.next_members(repo, BASE, length)
    train = store.begin(repo, BASE, members)
    store.finish(train["id"], code, output)
    return train


def test_the_default_bundle_is_one_candidate(store):
    """The hard-coded default is 1 (operator's decision, 2026-11-30): every
    prefix costs the whole selection, so a bundle of three spends the tool's
    hour before its later prefixes are measured and returns no verdict at all.
    A repository whose measurement is cheap still raises it explicitly."""
    from claude_launcher.store import DAEMON_DEFAULTS
    assert DAEMON_DEFAULTS["merge_train_length"] == 1
    assert merge_train.DEFAULT_LENGTH == 1
    store.reconcile(REPO, "/co", "master", BASE, rows(
        ("A", TIP_A, "requested"), ("B", TIP_B, "requested"), ("C", TIP_C, "requested")))
    assert [m["issue"] for m in store.next_members(REPO, BASE)] == ["A"]


def test_tip_change_marks_invalid_and_cancels_the_running_train(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested"),
                                                      ("B", TIP_B, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    cancel = store.reconcile(REPO, "/co", "master", BASE,
                             rows(("A", TIP_C, "requested"), ("B", TIP_B, "requested")))
    assert cancel == [train["id"]]
    assert store.train(train["id"])["status"] == "cancelled"
    assert states(store) == {"A": "invalid", "B": "queued"}
    a = store.status(REPO)["candidates"][0]
    assert a["tip"] == TIP_C and "after the request" in a["note"]
    # the cancelled train's late result changes nothing
    assert store.finish(train["id"], 0, line(1, "r", "t", 0)) == []
    assert states(store) == {"A": "invalid", "B": "queued"}


def test_base_move_makes_green_stale_and_cancels_a_running_train(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested")))
    _measure(store, line(1, "r1", "t1", 0), 0)
    assert states(store) == {"A": "green"}
    store.reconcile(REPO, "/co", "master", BASE2, rows(("A", TIP_A, "requested"),
                                                       ("B", TIP_B, "requested")))
    assert states(store) == {"A": "stale", "B": "queued"}
    train = store.begin(REPO, BASE2, store.next_members(REPO, BASE2, BUNDLE))
    assert store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested"),
                                                             ("B", TIP_B, "requested"))) == [train["id"]]
    assert states(store) == {"A": "stale", "B": "stale"}


def test_settled_or_removed_rows_leave_with_an_event(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested")))
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "landed")))
    assert states(store) == {}
    assert store.events(REPO)[0]["state"] == "left"


# --- verdicts recorded by finish -------------------------------------------

def test_green_prefix_red_attribution_and_one_auto_remeasure(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(
        ("A", TIP_A, "requested"), ("B", TIP_B, "waiting"), ("C", TIP_C, "requested")))
    out = "\n".join([line(1, f"refs/claunch/train/{BASE}/1", "t1", 0), line(2, None, "t2", 1)])
    _measure(store, out, 1)
    # B red once: measured again first; C was not measured
    assert states(store) == {"A": "green", "B": "queued", "C": "queued"}
    _measure(store, out, 1)
    assert states(store) == {"A": "green", "B": "red", "C": "queued"}
    # red is out of the next train; A (green) stays in front of C as the prefix
    assert [m["issue"] for m in store.next_members(REPO, BASE, BUNDLE)] == ["A", "C"]


def test_conflict_sticks_until_the_tip_changes(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested"),
                                                      ("B", TIP_B, "requested")))
    _measure(store, line(1, None, None, 3), 3)
    assert states(store) == {"A": "conflict", "B": "queued"}
    assert [m["issue"] for m in store.next_members(REPO, BASE)] == ["B"]
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_C, "requested"),
                                                      ("B", TIP_B, "requested")))
    assert states(store)["A"] == "invalid"


def test_nothing_to_measure_when_every_member_is_green(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested")))
    _measure(store, line(1, "r", "t", 0), 0)
    assert store.next_members(REPO, BASE) == []


def test_ready_is_the_green_prefix_on_the_current_tip(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(
        ("A", TIP_A, "requested"), ("B", TIP_B, "requested"), ("C", TIP_C, "requested")))
    _measure(store, "\n".join([line(1, "r1", "t1", 0), line(2, None, None, 3)]), 3)
    assert [r["issue"] for r in store.ready(current_base=lambda co, t: BASE, alone=_alone)] == ["A"]
    assert store.ready(current_base=lambda co, t: BASE2) == []
    # a row carries the base it was measured on: that one value is what the
    # leader's comparison 2 reads (claunch-5yike); skipped_prefix is the other
    # field the leader reads (claunch-memfz)
    assert store.ready(current_base=lambda co, t: BASE, alone=_alone)[0] == {
        "repo": REPO, "issue": "A", "tip": TIP_A, "train_ref": "r1", "tree": "t1",
        "base": BASE, "skipped_prefix": []}


# --- a red or conflict row does not hold back the green behind it (claunch-memfz)

TIP_D, TIP_E = "a4" * 20, "a5" * 20


def _alone(*_args):
    """``ready``'s "measured alone" probe, answered yes: these queues carry
    synthetic tips that git cannot merge, and the probe itself is measured
    against a real repository in ``test_ready_withholds_a_green_measured_on_a_
    longer_prefix`` and ``test_a_green_measured_alone_is_offered_past_a_red_row``."""
    return True


def _member(store, issue):
    """One candidate as a train member, without asking next_members for it
    (next_members leaves red/conflict out, and these tests need to measure a
    chosen row on its own)."""
    cand = next(c for c in store.status(REPO)["candidates"] if c["issue"] == issue)
    return dict(cand, issues=[issue])


def _red(store, issue, tip):
    """Measure one candidate alone until red sticks (the auto remeasure used)."""
    for _ in range(merge_train.AUTO_REMEASURE_LIMIT + 1):
        train = store.begin(REPO, BASE, [_member(store, issue)])
        store.finish(train["id"], 1, line(1, None, f"tree-{issue}", 1))


def _green(store, issue, tip):
    train = store.begin(REPO, BASE, [_member(store, issue)])
    store.finish(train["id"], 0, line(1, f"refs/claunch/train/{BASE}/1", f"tree-{issue}", 0))


def _r19_queue(store, *, with_waiting=()):
    """The measured queue: A red, B red, C green, optionally D/E waiting/green."""
    items = [("A", TIP_A, "requested"), ("B", TIP_B, "requested"), ("C", TIP_C, "requested")]
    items += [(i, t, "requested") for i, t in with_waiting]
    store.reconcile(REPO, "/co", "master", BASE, rows(*items))
    return items


def test_ready_steps_over_rows_with_a_verdict_and_stops_at_a_row_still_waiting(store):
    """claunch-memfz: red and conflict rows already have a verdict, so a green
    behind them is measured against ``base`` without them and its ``tree`` is
    the batch a leader merges past them. A queued row has no verdict yet: a
    green behind it was never measured on the prefix that row will contribute,
    so the walk stops there and that green is not offered."""
    _r19_queue(store, with_waiting=[("D", TIP_D), ("E", TIP_E)])
    _red(store, "A", TIP_A)
    _red(store, "B", TIP_B)
    _green(store, "C", TIP_C)
    _green(store, "E", TIP_E)          # measured directly; D was never measured
    assert [c["issue"] for c in store.status(REPO)["candidates"]] == ["A", "B", "C", "D", "E"]
    assert states(store) == {"A": "red", "B": "red", "C": "green", "D": "queued",
                             "E": "green"}
    # D (queued, no verdict) is where the walk stops: C comes out, E does not.
    assert [r["issue"] for r in store.ready(current_base=lambda co, t: BASE,
                                            alone=_alone)] == ["C"]


def test_ready_reaches_a_green_behind_two_red_rows_r19(store):
    """The r19 shape that started claunch-memfz: pos 1 and pos 2 red with their
    auto remeasure spent, pos 3 green on the same base. Before the fix this
    answered [] and the green could never be merged."""
    _r19_queue(store)
    _red(store, "A", TIP_A)
    _red(store, "B", TIP_B)
    _green(store, "C", TIP_C)
    assert states(store) == {"A": "red", "B": "red", "C": "green"}
    assert [c["remeasures"] for c in store.status(REPO)["candidates"]] == [1, 1, 0]
    ready = store.ready(current_base=lambda co, t: BASE, alone=_alone)
    assert [r["issue"] for r in ready] == ["C"]
    assert ready[0]["tree"] == "tree-C" and ready[0]["train_ref"] == \
        f"refs/claunch/train/{BASE}/1"


def test_ready_offers_one_green_past_a_skipped_row_because_two_do_not_compose(store, repo):
    """Two greens measured behind the same skipped row were each measured on
    ``base`` alone (bundle length 1), so their trees are separate merges and a
    leader that merged both would miss compare 4 on the second: merging
    ``base + first + second`` does not produce ``base + second`` (measured with
    git below). The first is offered; the second waits for the moved base to
    make it stale and re-measured."""
    _r19_queue(store, with_waiting=[("D", TIP_D)])
    _red(store, "A", TIP_A)
    _green(store, "C", TIP_C)
    _green(store, "D", TIP_D)
    assert states(store) == {"A": "red", "B": "queued", "C": "green", "D": "green"}
    # B (queued) stops the walk before C; drop B from the landing rows so C and
    # D are the greens behind the red A
    store.reconcile(REPO, "/co", "master", BASE, rows(
        ("A", TIP_A, "requested"), ("C", TIP_C, "requested"), ("D", TIP_D, "requested")))
    assert [c["issue"] for c in store.status(REPO)["candidates"]] == ["A", "C", "D"]
    ready = store.ready(current_base=lambda co, t: BASE, alone=_alone)
    assert [r["issue"] for r in ready] == ["C"]
    assert ready[0]["skipped_prefix"] == [{"issue": "A", "state": "red"}]
    # the composition the second green would need, refused by git
    base = git(repo, "rev-parse", "master")
    for name in ("c", "d"):
        git(repo, "checkout", "-q", "-b", name, "master")
        (repo / f"{name}.txt").write_text(name)
        git(repo, "add", f"{name}.txt")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", name)
    c, d = git(repo, "rev-parse", "c"), git(repo, "rev-parse", "d")
    tree_c = git(repo, "merge-tree", "--write-tree", base, c).split()[0]
    tree_d = git(repo, "merge-tree", "--write-tree", base, d).split()[0]
    first = git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit-tree",
                tree_c, "-p", base, "-p", c, "-m", "train 1")
    assert git(repo, "merge-tree", "--write-tree", first, d).split()[0] != tree_d


def test_ready_stops_at_a_skip_that_would_follow_a_listed_green(store, repo):
    """The reviewer's second blocker on claunch-memfz: a skip may start the
    list and may not continue one. In ``A green, B red, C green`` both greens
    were measured alone on ``base``, so listing C after A would have the leader
    merge A first and then C on top of it -- ``base + A + C``, which is not C's
    ``tree`` and fails compare 4 (measured with git below). The walk stops at
    B, so the batch is A alone and C waits for the moved base."""
    _r19_queue(store)
    _green(store, "A", TIP_A)
    _red(store, "B", TIP_B)
    _green(store, "C", TIP_C)
    assert states(store) == {"A": "green", "B": "red", "C": "green"}
    ready = store.ready(current_base=lambda co, t: BASE, alone=_alone)
    assert [r["issue"] for r in ready] == ["A"]
    assert ready[0]["skipped_prefix"] == []
    # the r19 shape is untouched: skips that start the queue still reach C
    store2 = merge_train.Store(store.database.parent / "r19.sqlite3")
    store2.reconcile(REPO, "/co", "master", BASE,
                     rows(("A", TIP_A, "requested"), ("B", TIP_B, "requested"),
                          ("C", TIP_C, "requested")))
    _red(store2, "A", TIP_A)
    _red(store2, "B", TIP_B)
    train_c = store2.begin(REPO, BASE, [_member(store2, "C")])
    store2.finish(train_c["id"], 0, line(1, f"refs/claunch/train/{BASE}/1", "tree-C", 0))
    assert [r["issue"] for r in store2.ready(current_base=lambda co, t: BASE,
                                             alone=_alone)] == ["C"]
    # two skips after a listed green behave the same as one (s469's request):
    # A green, B red, C red, D green -> [A], because B and C are skipped only
    # if they start the list
    store3 = merge_train.Store(store.database.parent / "greens.sqlite3")
    store3.reconcile(REPO, "/co", "master", BASE,
                     rows(("A", TIP_A, "requested"), ("B", TIP_B, "requested"),
                          ("C", TIP_C, "requested"), ("D", TIP_D, "requested")))
    for issue, tip in (("A", TIP_A), ("D", TIP_D)):
        train = store3.begin(REPO, BASE, [_member(store3, issue)])
        store3.finish(train["id"], 0,
                      line(1, f"refs/claunch/train/{BASE}/1", f"tree-{issue}", 0))
    _red(store3, "B", TIP_B)
    _red(store3, "C", TIP_C)
    assert states(store3) == {"A": "green", "B": "red", "C": "red", "D": "green"}
    ready3 = store3.ready(current_base=lambda co, t: BASE, alone=_alone)
    assert [r["issue"] for r in ready3] == ["A"]
    assert ready3[0]["skipped_prefix"] == []
    # the composition the refused shape would need, refused by git
    base = git(repo, "rev-parse", "master")
    for name in ("a", "c"):
        git(repo, "checkout", "-q", "-b", name, "master")
        (repo / f"{name}.txt").write_text(name)
        git(repo, "add", f"{name}.txt")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", name)
    a, c = git(repo, "rev-parse", "a"), git(repo, "rev-parse", "c")
    tree_a = git(repo, "merge-tree", "--write-tree", base, a).split()[0]
    tree_c = git(repo, "merge-tree", "--write-tree", base, c).split()[0]
    first = git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit-tree",
                tree_a, "-p", base, "-p", a, "-m", "train 1")
    assert git(repo, "merge-tree", "--write-tree", first, c).split()[0] != tree_c


def test_ready_continues_a_contiguous_run_of_greens_after_the_first(store):
    """Nothing skipped: a green run from the front is offered whole (the old
    behaviour is unchanged), and each row's ``skipped_prefix`` is empty."""
    _r19_queue(store, with_waiting=[("D", TIP_D)])
    _red(store, "A", TIP_A)
    _red(store, "B", TIP_B)
    _green(store, "C", TIP_C)
    _green(store, "D", TIP_D)
    ready = store.ready(current_base=lambda co, t: BASE, alone=_alone)
    # A and B are red, so C is behind skipped rows: only C is offered
    assert [r["issue"] for r in ready] == ["C"]
    assert ready[0]["skipped_prefix"] == [{"issue": "A", "state": "red"},
                                          {"issue": "B", "state": "red"}]
    # with nothing skipped, an unbroken green run comes out whole
    store2 = merge_train.Store(store.database.parent / "plain.sqlite3")
    store2.reconcile(REPO, "/co", "master", BASE, rows(("C", TIP_C, "requested"),
                                                       ("D", TIP_D, "requested")))
    for issue in ("C", "D"):
        store2.finish(store2.begin(REPO, BASE, [_member(store2, issue)])["id"], 0,
                      line(1, "r", f"tree-{issue}", 0))
    out = store2.ready(current_base=lambda co, t: BASE, alone=_alone)
    assert [r["issue"] for r in out] == ["C", "D"]
    assert all(r["skipped_prefix"] == [] for r in out)


def test_ready_names_the_rows_it_stepped_over(store):
    """The leader merges a batch that omits rows the queue still holds, so each
    row says which rows it stepped over -- ``skipped_prefix`` is machine
    readable (note text is not), in queue order, with the row's state."""
    _r19_queue(store, with_waiting=[("D", TIP_D)])
    _red(store, "A", TIP_A)
    _red(store, "B", TIP_B)
    store.finish(store.begin(REPO, BASE, [_member(store, "C")])["id"], 3,
                 line(1, None, None, 3))       # C conflicts: skippable too
    _green(store, "D", TIP_D)
    ready = store.ready(current_base=lambda co, t: BASE, alone=_alone)
    assert [(r["issue"], r["skipped_prefix"]) for r in ready] == [
        ("D", [{"issue": "A", "state": "red"}, {"issue": "B", "state": "red"},
               {"issue": "C", "state": "conflict"}])]


def test_ready_answers_nothing_when_the_tip_cannot_be_read(store):
    """A null tip answered no rows before and still does (nothing to compare a
    measured tree against)."""
    _r19_queue(store)
    _red(store, "A", TIP_A)
    store.finish(store.begin(REPO, BASE, [_member(store, "C")])["id"], 0,
                 line(1, "r1", "t1", 0))
    assert store.ready(current_base=lambda co, t: None) == []


def test_alone_on_base_reads_the_tree_a_single_merge_leaves(repo):
    """The probe ``ready`` uses: true exactly when the measured tree is
    ``base`` merged with that tip alone. A green measured on a longer prefix
    carries a cumulative tree, and that is the value this refuses -- the
    reviewer's shape on claunch-memfz, where ``C``'s tree was ``base + A + C``
    while ``ready`` called it the green past ``A``."""
    def commit(branch, name):
        git(repo, "checkout", "-q", "-b", branch, "master")
        (repo / name).write_text(name)
        git(repo, "add", name)
        git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", name)
        return git(repo, "rev-parse", "HEAD")

    base = git(repo, "rev-parse", "master")
    alone = commit("alone", "alone.txt")
    first = commit("first", "first.txt")
    # C built on top of A: the tree a length-2 train leaves for it
    second = commit("second", "second.txt")

    tree_a = git(repo, "merge-tree", "--write-tree", base, alone).split()[0]
    assert merge_train.alone_on_base(str(repo), base, alone, tree_a) is True
    prefix = git(repo, "merge-tree", "--write-tree", base, first).split()[0]
    merged = git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit-tree",
                 prefix, "-p", base, "-p", first, "-m", "train 1")
    cumulative = git(repo, "merge-tree", "--write-tree", merged, second).split()[0]
    # C's own tree alone is a different value: the measured one is cumulative
    assert merge_train.alone_on_base(str(repo), base, second, cumulative) is False
    # unreadable answers are not "measured alone"
    assert merge_train.alone_on_base(str(repo), base, second, None) is False
    assert merge_train.alone_on_base(str(repo), base, "f" * 40, tree_a) is False


def test_ready_withholds_a_green_measured_on_a_longer_prefix(repo, tmp_path):
    """The blocker the reviewer found on claunch-memfz: with
    ``merge_train_length`` above one, a green's tree is the cumulative prefix.
    A row of that prefix turning red leaves a green that is green but was not
    measured alone, and offering it past the red row makes the leader's
    compare 4 miss *after* master advanced. ``ready`` must not offer it."""
    def commit(branch, name):
        git(repo, "checkout", "-q", "-b", branch, "master")
        (repo / name).write_text(name)
        git(repo, "add", name)
        git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", name)
        return git(repo, "rev-parse", "HEAD")

    base = git(repo, "rev-parse", "master")
    a = commit("a", "a.txt")
    # C is its own candidate off master (not stacked on A): inside the [A, C]
    # train its tree carries A's change too, which is the reviewer's shape
    c = commit("c", "c.txt")
    # the train that measured [A, C]: prefix 1 = A, prefix 2 = A + C
    tree_a = git(repo, "merge-tree", "--write-tree", base, a).split()[0]
    first = git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit-tree",
                tree_a, "-p", base, "-p", a, "-m", "train 1")
    tree_ac = git(repo, "merge-tree", "--write-tree", first, c).split()[0]

    store = merge_train.Store(tmp_path / "mt.sqlite3")
    repo_path = str(repo)
    store.reconcile(repo_path, repo_path, "master", base, rows(
        ("A", a, "requested"), ("C", c, "requested")))
    members = store.next_members(repo_path, base, 2)
    assert [m["issue"] for m in members] == ["A", "C"]
    train = store.begin(repo_path, base, members)
    store.finish(train["id"], 0, "\n".join([
        line(1, f"refs/claunch/train/{base}/1", tree_a, 0),
        line(2, f"refs/claunch/train/{base}/2", tree_ac, 0)]))
    assert {c["issue"]: c["state"] for c in store.status(repo_path)["candidates"]} == \
        {"A": "green", "C": "green"}
    # A is measured again on its own and turns red (its auto remeasure spent):
    # C keeps the tree of the [A, C] prefix it was measured as
    cand_a = next(c for c in store.status(repo_path)["candidates"] if c["issue"] == "A")
    for _ in range(merge_train.AUTO_REMEASURE_LIMIT + 1):
        store.finish(store.begin(repo_path, base, [dict(cand_a, issues=["A"])])["id"], 1,
                     line(1, None, tree_a, 1))
        cand_a = next(c for c in store.status(repo_path)["candidates"] if c["issue"] == "A")
    assert {c["issue"]: (c["state"], c["tree"])
            for c in store.status(repo_path)["candidates"]} == \
        {"A": ("red", tree_a), "C": ("green", tree_ac)}
    # measured with git: C's tree is not base + C, so it was not measured alone
    assert merge_train.alone_on_base(repo_path, base, c, tree_ac) is False
    # ... and ready refuses to offer it as "the green past A"
    assert store.ready(current_base=lambda co, t: base) == []
    # the guard is what withholds it: with the probe answered yes, ready would
    # hand this row over as the green past A -- the blocker this test pins
    assert [r["issue"] for r in store.ready(current_base=lambda co, t: base,
                                            alone=lambda *a: True)] == ["C"]
    # the probe is not a blanket refusal: A alone would be offered
    assert merge_train.alone_on_base(repo_path, base, a, tree_a) is True


def test_a_batch_that_omits_the_red_rows_has_the_measured_tree(repo):
    """Why stepping over a red row is safe, measured with git: each candidate's
    tree is ``base`` plus that candidate alone (one candidate per train), so a
    leader that merges the green onto ``base`` lands on exactly that tree
    (compare 4), and a batch that also merged a red row in front lands on a
    different one. The red row's failure is in the test result, not in the tree
    the green was measured on."""
    def commit(branch, name, text):
        git(repo, "checkout", "-q", "-b", branch, "master")
        (repo / name).write_text(text)
        git(repo, "add", name)
        git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", name)
        return git(repo, "rev-parse", "HEAD")

    base = git(repo, "rev-parse", "master")
    red1 = commit("red1", "red1.txt", "x")
    green = commit("green", "green.txt", "y")

    def tree_of(a, b):
        return git(repo, "merge-tree", "--write-tree", a, b).split()[0]

    def merge_commit(tree, first, second, msg):
        return git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit-tree",
                   tree, "-p", first, "-p", second, "-m", msg)

    green_tree = tree_of(base, green)
    red_tree = tree_of(base, red1)
    assert green_tree != red_tree
    # the train's "prefix 1" for the green alone is base + green, and its tree
    # is what a leader's `rev-parse master^{tree}` must equal after the merge
    git(repo, "update-ref", f"refs/claunch/train/{base}/1", merge_commit(
        green_tree, base, green, "train 1"))
    assert git(repo, "rev-parse", f"refs/claunch/train/{base}/1^{{tree}}") == green_tree
    # a batch that merged the red row first builds on a different tree, so the
    # compare would fail there -- the red rows must stay out of the batch
    assert tree_of(merge_commit(red_tree, base, red1, "r1"), green) != green_tree



# --- one tip, one prefix (claunch-ary2g.1.5) --------------------------------

def test_issues_sharing_a_tip_are_one_prefix_and_share_its_verdict(store):
    # PR #1462 carried claunch-58gv7 and claunch-a60hb at one tip: it was
    # measured as prefixes 1 and 2 of the same train
    store.reconcile(REPO, "/co", "master", BASE, rows(
        ("A", TIP_A, "requested"), ("A2", TIP_A, "requested"), ("B", TIP_B, "requested")))
    members = store.next_members(REPO, BASE, BUNDLE)
    assert [(m["tip"], m["issues"]) for m in members] == [(TIP_A, ["A", "A2"]),
                                                           (TIP_B, ["B"])]
    train = store.begin(REPO, BASE, members)
    assert [m["issues"] for m in train["members"]] == [["A", "A2"], ["B"]]
    assert states(store) == {"A": "measuring", "A2": "measuring", "B": "measuring"}
    store.finish(train["id"], 1, "\n".join([line(1, "r1", "t1", 0), line(2, None, "t2", 1)]))
    assert states(store) == {"A": "green", "A2": "green", "B": "queued"}
    assert {c["issue"]: c["ref"] for c in store.status(REPO)["candidates"]
            if c["state"] == "green"} == {"A": "r1", "A2": "r1"}


def test_the_length_counts_tips_not_issues(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(
        ("A", TIP_A, "requested"), ("A2", TIP_A, "requested"), ("B", TIP_B, "requested"),
        ("C", TIP_C, "requested")))
    assert [m["tip"] for m in store.next_members(REPO, BASE, 2)] == [TIP_A, TIP_B]


# --- a green measured on the base takes no slot (claunch-vbict) -----------
#
# The slot rule, one line per state (reviewer s469-cq-1, thread th-985a30):
#   green, base == current base   -> no slot; nothing to measure
#   green, base != current base   -> a slot; measure it on the current base
#   queued / stale / invalid      -> a slot; measure it
#
# A carried green (the advance check judged it valid on the new base) is the
# second row: the advance check answers only whether the move touched code
# paths the train read, and that does not make the two bases' trees equal --
# measured 2026-12-08, an old-base prefix ``6641d4741f`` against the leader's
# merge ``13cce27e73`` (claunch-vbict, claunch-5yike).

def _carry(store, issues_tips, base):
    """Measure one train on ``BASE`` green, then carry its greens to ``base``.

    The advance check said the move reaches nothing the train read, so each
    green keeps its ``ref``/``tree`` and gains ``valid_base == base``."""
    store.reconcile(REPO, "/co", "master", BASE,
                    rows(*[(i, t, "requested") for i, t in issues_tips]))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE, BUNDLE))
    store.finish(train["id"], 0, "\n".join(
        line(n, f"refs/claunch/train/{BASE}/{n}", f"t{n}", 0)
        for n in range(1, len(train["members"]) + 1)))
    store.reconcile(REPO, "/co", "master", base,
                    rows(*[(i, t, "requested") for i, t in issues_tips]), defer_moved=True)
    for job in store.advance_jobs(REPO, base):
        store.advance_result(REPO, job, base, 0, note="advance: skip")
    return train


def test_a_green_measured_on_the_base_does_not_hold_the_one_slot(store):
    """merge_train_length=1 (the default): [A green on BASE, B queued]. Counting
    the green spent the whole bundle, and ``return []`` left B unmeasured
    forever -- the measured state of claunch-tbsay.2 on 2026-12-08."""
    store.reconcile(REPO, "/co", "master", BASE,
                    rows(("A", TIP_A, "requested"), ("B", TIP_B, "requested")))
    _measure(store, line(1, "r1", "t1", 0), 0)          # A green on BASE
    assert states(store) == {"A": "green", "B": "queued"}
    # A stays in the chain -- the tool stacks members in order and the leader
    # merges A first -- but it spends no slot, so B is measured in this train
    assert [m["issue"] for m in store.next_members(REPO, BASE)] == ["A", "B"]


def test_a_green_measured_on_the_base_costs_no_slot_in_a_longer_bundle(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(
        ("A", TIP_A, "requested"), ("B", TIP_B, "requested"), ("C", TIP_C, "requested")))
    _measure(store, line(1, "r1", "t1", 0), 0)
    # two waiting slots: B and C; A is carried ahead of them without counting
    assert [m["issue"] for m in store.next_members(REPO, BASE, 2)] == ["A", "B", "C"]


def test_length_counts_measurements_not_members(store):
    """s469's ruling 2026-12-08: a carried green spends no slot of ``length``
    because it needs no measurement of its own, and it still rides in the chain
    because the tool stacks the prefixes the leader merges. Five greens on the
    base in front of one waiting row are 6 members at the default length of 1 --
    the five greens the chain is built on plus the one row to measure. What
    ``length`` bounds is how many rows get a measurement, not the size of the
    chain the tool is handed."""
    tips = ["g%d" % n for n in range(1, 6)]
    store.reconcile(REPO, "/co", "master", BASE,
                    rows(*[(t, t * 20, "requested") for t in tips + ["B"]]))
    with store.connect() as db:  # five greens measured on BASE, then one waiting
        db.execute("UPDATE candidates SET state='green', base=?, tree='t', "
                   "ref='refs/claunch/train/" + BASE + "/1' WHERE repo=? AND issue!=?",
                   (BASE, REPO, "B"))
    members = store.next_members(REPO, BASE)          # the default length: 1
    # the chain the tool stacks is every member up to the row being measured;
    # what ``length`` bounds is how far down the queue it goes for a measurement
    assert [m["issue"] for m in members][-1] == "B"
    assert len(members) == 6                          # all five greens + B


def test_ready_lists_the_greens_above_a_measuring_row_and_stops_there(store):
    """s469's ruling 2026-12-08, reviewer axis 2. The prefix is what the leader
    merges row by row and it must be contiguous from row 1 (improv-leader-v2's
    contiguity rule, claunch-ary2g.1.3.1). A row in the train ends it: offering
    a green that sits below a measuring row would make it row 1 of a prefix it
    is really row 3 of, and the leader would merge it onto a base the train
    never measured. The greens above it are still listed -- they are a prefix
    the leader can merge now."""
    store.reconcile(REPO, "/co", "master", BASE2,
                    rows(("A", TIP_A, "requested"), ("B", TIP_B, "requested"),
                         ("C", TIP_C, "requested")))
    with store.connect() as db:  # row 1 green, row 2 in the train, row 3 green
        db.execute("UPDATE candidates SET state='green', base=?, tree='t', "
                   "ref='refs/claunch/train/" + BASE2 + "/1' "
                   "WHERE repo=? AND issue IN ('A','C')", (BASE2, REPO))
        db.execute("UPDATE candidates SET state='measuring', base=? "
                   "WHERE repo=? AND issue='B'", (BASE2, REPO))
    # the greens above the measuring row are listed; the green below it is not,
    # or the leader would merge C as row 1 of a prefix it is row 3 of
    assert [r["issue"] for r in store.ready(current_base=lambda co, t: BASE2)] == ["A"]


def test_a_cancelled_train_leaves_the_carried_green_green(store):
    """s469's ruling 2026-12-08, reviewer axis 3: ``_cancel`` puts every
    ``measuring`` row back to ``queued``. A row the advance check already
    carried stands on the new base, so undoing the train is not evidence
    against it -- it goes back to green with its ``valid_base``."""
    _carry(store, [("A", TIP_A)], BASE2)              # A green on BASE, carried
    store.reconcile(REPO, "/co", "master", BASE2,
                    rows(("A", TIP_A, "requested"), ("B", TIP_B, "requested")))
    train = store.begin(REPO, BASE2, store.next_members(REPO, BASE2))
    store.cancel(train["id"], "superseded: a member changed")
    cands = {c["issue"]: c for c in store.status(REPO)["candidates"]}
    assert (cands["A"]["state"], cands["A"]["valid_base"]) == ("green", BASE2)
    assert cands["B"]["state"] == "queued"


def test_a_carried_green_is_measured_again_on_the_base(store):
    """The advance check carried A to BASE2. ``valid_base`` is read as a reason
    *to* measure, never as a reason to skip: the row takes the slot and the
    train is built from BASE2."""
    _carry(store, [("A", TIP_A)], BASE2)
    store.reconcile(REPO, "/co", "master", BASE2,
                    rows(("A", TIP_A, "requested"), ("B", TIP_B, "requested")))
    green = store.status(REPO)["candidates"][0]
    assert (green["state"], green["base"], green["valid_base"]) == ("green", BASE, BASE2)
    [member] = store.next_members(REPO, BASE2)
    assert member["issue"] == "A" and member["base"] == BASE
    back = store.begin(REPO, BASE2, [member])
    # a train has one base and one tree: what it merges onto is what its
    # receipt names, and no separate field carries a different commit
    assert back["base"] == BASE2 and "merge_base" not in back
    assert [m["issue"] for m in back["members"]] == ["A"]


def test_the_candidate_behind_a_carried_green_is_measured_in_the_next_round(store):
    """The defect's own sequence: carried green in front, queued candidate
    behind. Round 1 re-measures the green on BASE2; round 2 measures B. Neither
    round answers []."""
    _carry(store, [("A", TIP_A)], BASE2)
    store.reconcile(REPO, "/co", "master", BASE2,
                    rows(("A", TIP_A, "requested"), ("B", TIP_B, "requested")))
    first = store.begin(REPO, BASE2, store.next_members(REPO, BASE2))
    assert [m["issue"] for m in first["members"]] == ["A"]
    store.finish(first["id"], 0, line(1, "refs/claunch/train/%s/1" % BASE2, "t9", 0))
    assert states(store) == {"A": "green", "B": "queued"}
    second = store.next_members(REPO, BASE2)
    # A is green on BASE2 now, so it holds no slot; it stays in the chain ahead
    # of B because the leader merges it first
    assert [m["issue"] for m in second] == ["A", "B"]
    store.begin(REPO, BASE2, second)
    assert states(store) == {"A": "measuring", "B": "measuring"}


def test_ready_lists_a_carried_green_with_the_base_it_was_measured_on(store):
    """``ready()`` keeps queue order and reports the true base of every row, so
    the leader's comparison of ``p == 1`` against master (integrate comparison
    2) stops on an unmeasured-on-master green. That stop is the comparison
    working: the row is not merged before it is measured on master
    (claunch-5yike)."""
    _carry(store, [("A", TIP_A)], BASE2)
    store.reconcile(REPO, "/co", "master", BASE2,
                    rows(("A", TIP_A, "requested"), ("B", TIP_B, "requested")))
    with store.connect() as db:  # B green on BASE2, as a real second train leaves it
        db.execute("UPDATE candidates SET state='green', base=?, tree='t2', "
                   "ref='refs/claunch/train/" + BASE2 + "/1' WHERE repo=? AND issue=?",
                   (BASE2, REPO, "B"))
    assert store.ready(current_base=lambda co, t: BASE2) == [
        {"repo": REPO, "issue": "A", "tip": TIP_A,
         "train_ref": "refs/claunch/train/%s/1" % BASE, "tree": "t1", "base": BASE,
         "skipped_prefix": []},
        {"repo": REPO, "issue": "B", "tip": TIP_B,
         "train_ref": "refs/claunch/train/%s/1" % BASE2, "tree": "t2", "base": BASE2,
         "skipped_prefix": []}]


def test_deferred_base_move_keeps_the_train_and_its_greens_for_the_advance_check(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested")))
    _measure(store, line(1, "r1", "t1", 0), 0)
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested"),
                                                      ("B", TIP_B, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE, BUNDLE))
    assert store.reconcile(REPO, "/co", "master", BASE2, rows(
        ("A", TIP_A, "requested"), ("B", TIP_B, "requested")), defer_moved=True) == []
    assert store.train(train["id"])["status"] == "running"
    assert states(store) == {"A": "measuring", "B": "measuring"}
    jobs = store.advance_jobs(REPO, BASE2)
    assert jobs == [{"kind": "train", "train": train["id"], "old": BASE,
                     "tips": [TIP_A, TIP_B]}]
    # the advance reaches nothing the train read: it runs on, asked once
    assert store.advance_result(REPO, jobs[0], BASE2, 0, note="advance: skip") is None
    assert store.advance_jobs(REPO, BASE2) == []
    store.finish(train["id"], 0, "\n".join([line(1, "r1", "t1", 0), line(2, "r2", "t2", 0)]))
    cands = {c["issue"]: c for c in store.status(REPO)["candidates"]}
    assert {i: (c["state"], c["base"], c["valid_base"]) for i, c in cands.items()} == {
        "A": ("green", BASE, BASE2), "B": ("green", BASE, BASE2)}
    assert [r["issue"] for r in store.ready(current_base=lambda co, t: BASE2)] == ["A", "B"]
    # The advance kept the greens, but they were measured on BASE: they go back
    # into the train to be measured on BASE2 (claunch-vbict). This line used to
    # read ``== []``, which is what "carried, not re-measured" meant; the two
    # assertions above and the advance_jobs ones are the advance behaviour this
    # test exists to fix and they are unchanged.
    # the default length is 1, and a carried green spends that one slot
    assert [m["issue"] for m in store.next_members(REPO, BASE2)] == ["A"]
    assert store.kept_bases(REPO) == {BASE}


def test_an_advance_that_reaches_the_train_stops_it_and_makes_its_members_stale(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    store.reconcile(REPO, "/co", "master", BASE2, rows(("A", TIP_A, "requested")),
                    defer_moved=True)
    [job] = store.advance_jobs(REPO, BASE2)
    assert store.advance_result(REPO, job, BASE2, 1, note="advance: overlap") == train["id"]
    assert store.train(train["id"])["status"] == "cancelled"
    assert states(store) == {"A": "stale"}
    assert [m["issue"] for m in store.next_members(REPO, BASE2)] == ["A"]


@pytest.mark.parametrize("code, state", [(0, "green"), (1, "stale"), (2, "stale"), (3, "stale")])
def test_greens_left_on_an_older_base_are_carried_or_made_stale(store, code, state):
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested"),
                                                      ("B", TIP_B, "requested")))
    train = _measure(store, "\n".join([line(1, "r1", "t1", 0), line(2, "r2", "t2", 0)]), 0)
    store.reconcile(REPO, "/co", "master", BASE2, rows(("A", TIP_A, "requested"),
                                                       ("B", TIP_B, "requested")),
                    defer_moved=True)
    assert states(store) == {"A": "green", "B": "green"}
    [job] = store.advance_jobs(REPO, BASE2)
    assert job == {"kind": "green", "train": train["id"], "old": BASE,
                   "tips": [TIP_A, TIP_B], "issues": ["A", "B"]}
    store.advance_result(REPO, job, BASE2, code)
    assert states(store) == {"A": state, "B": state}
    assert store.advance_jobs(REPO, BASE2) == []
    carried = [e for e in store.events(REPO) if e["state"] == "carried"]
    assert len(carried) == (2 if code == 0 else 0)


def test_without_the_advance_mode_a_moved_base_still_undoes_everything(store):
    # the old rule, for a checkout whose tool has no --advance-to
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested")))
    _measure(store, line(1, "r1", "t1", 0), 0)
    store.reconcile(REPO, "/co", "master", BASE2, rows(("A", TIP_A, "requested")))
    assert states(store) == {"A": "stale"}


def test_advance_argv_follows_the_tool():
    assert merge_train.advance_argv(["tool"], BASE, BASE2, [TIP_A, TIP_B], "/s") == [
        "tool", "--train", "--base", BASE, "--advance-to", BASE2, "--branch", TIP_A,
        "--branch", TIP_B, "--scratch", "/s"]


def test_a_store_from_before_gains_the_new_columns(tmp_path):
    import sqlite3
    db = sqlite3.connect(str(tmp_path / "old.sqlite3"))
    db.executescript("""
        CREATE TABLE candidates (repo TEXT NOT NULL, checkout TEXT NOT NULL,
            target TEXT NOT NULL, issue TEXT NOT NULL, leader TEXT NOT NULL DEFAULT '',
            branch TEXT NOT NULL DEFAULT '', tip TEXT NOT NULL,
            seq INTEGER NOT NULL DEFAULT 0, requested_at TEXT NOT NULL DEFAULT '',
            row_status TEXT NOT NULL DEFAULT '', state TEXT NOT NULL,
            pos INTEGER NOT NULL DEFAULT 0, base TEXT NOT NULL DEFAULT '', tree TEXT,
            ref TEXT, train TEXT, receipt TEXT, note TEXT NOT NULL DEFAULT '',
            remeasures INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL,
            updated REAL NOT NULL, PRIMARY KEY (repo, issue));
        CREATE TABLE trains (id TEXT PRIMARY KEY, repo TEXT NOT NULL, checkout TEXT NOT NULL,
            target TEXT NOT NULL, base TEXT NOT NULL, members TEXT NOT NULL,
            status TEXT NOT NULL, pid INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL,
            started REAL NOT NULL DEFAULT 0, finished REAL NOT NULL DEFAULT 0, exit INTEGER,
            output TEXT NOT NULL DEFAULT '', receipt TEXT, detail TEXT NOT NULL DEFAULT '');
    """)
    db.close()
    store = merge_train.Store(tmp_path / "old.sqlite3")
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested")))
    assert store.status(REPO)["candidates"][0]["valid_base"] == ""
    assert store.begin(REPO, BASE, store.next_members(REPO, BASE))["checked_base"] == ""


# --- the runner: one grant, one tool call, a receipt -----------------------

class FakeGrant:
    def __init__(self):
        self.grant_id, self.advisory_n, self.wait_seconds = "g1", 2, 0.0
        self.released = False
        self.cls = test_window.TARGETED

    child_env = test_window.WindowGrant.child_env

    def release(self):
        self.released = True


def test_run_train_takes_one_targeted_grant_and_calls_the_tool_once(store, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUNCH_SESSION", "should-not-reach-the-tool")
    monkeypatch.setenv("PYTHON_GIL", "0")
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested"),
                                                              ("B", TIP_B, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE, BUNDLE))
    grants, calls = [], []

    def acquire(cls, **kw):
        grants.append((cls, kw))
        g = FakeGrant()
        grants.append(g)
        return g

    def runner(argv, **kw):
        calls.append((argv, kw))
        return SimpleNamespace(returncode=0, stdout="\n".join(
            [line(1, "r1", "t1", 0), line(2, "r2", "t2", 0)]), stderr="")

    receipt = merge_train.run_train(store, train["id"], str(tmp_path / "s"), command=["tool"],
                                    tool_runner=runner, acquire=acquire,
                                    ensure=lambda *a: True)
    assert len(calls) == 1 and grants[0][0] == test_window.TARGETED
    assert grants[0][1]["session"] is None and grants[1].released
    # a shadow measurement queues behind default-priority runs and spends one
    # worker of the budget (claunch-ary2g.1.5, user decision d-prio)
    assert grants[0][1]["priority"] == -1 and grants[0][1]["workers"] == 1
    argv, kw = calls[0]
    assert argv[:4] == ["tool", "--train", "--base", BASE]
    assert argv[4:8] == ["--branch", TIP_A, "--branch", TIP_B]
    env = kw["env"]
    assert env[test_window.WINDOW_GRANT_ENV] == "g1"
    assert env[test_window.WINDOW_REQUESTED_BY_ENV] == merge_train.PRINCIPAL
    assert test_window.WINDOW_REPORT_ENV not in env
    assert "CLAUNCH_SESSION" not in env and "PYTHON_GIL" not in env
    # The train's own basetemp identity rides along instead (claunch-sav1d):
    # without it the tool fell back to ``worker``, every train shared one
    # basetemp namespace, and a later train's prune deleted a live train's
    # tree out from under it.
    assert env[merge_train.BASETEMP_SESSION_ENV] == f"train-{train['id']}"
    assert receipt["exit"] == 0 and Path(merge_train.receipt_path(str(tmp_path / "s"),
                                                                  train["id"])).is_file()
    assert states(store) == {"A": "green", "B": "green"}


def test_the_tool_is_given_the_trains_base_and_the_receipt_says_the_same(store, tmp_path):
    """One base, one tree (claunch-vbict): what the tool merges onto is the base
    the candidates were judged against, and the receipt names that same commit.
    A carried green is re-measured here rather than merged onto its old ref, so
    there is no second base for a reader to reconcile."""
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    assert train["base"] == BASE and "merge_base" not in train
    calls = []
    receipt = merge_train.run_train(
        store, train["id"], str(tmp_path / "s"), command=["tool"],
        tool_runner=lambda argv, **kw: (calls.append(argv), SimpleNamespace(
            returncode=0, stdout=line(1, "r1", "t1", 0), stderr=""))[1],
        acquire=lambda cls, **kw: FakeGrant(), ensure=lambda *a: True)
    assert calls[0][:4] == ["tool", "--train", "--base", BASE]
    assert receipt["base"] == BASE and "merge_base" not in receipt
    stored = json.loads(Path(merge_train.receipt_path(str(tmp_path / "s"),
                                                      train["id"])).read_text(encoding="utf-8"))
    assert stored["base"] == BASE and "merge_base" not in stored


def test_tool_env_carries_the_trains_identity_and_no_stale_one():
    """A value the daemon happened to carry never reaches the tool; only the
    train's own identity does (claunch-sav1d)."""
    base = {
        "PATH": "/bin",
        "CLAUNCH_SESSION": "dev1",
        merge_train.BASETEMP_SESSION_ENV: "train-from-the-daemon",
    }
    assert "CLAUNCH_SESSION" not in merge_train.tool_env(base)
    assert merge_train.BASETEMP_SESSION_ENV not in merge_train.tool_env(base)
    assert (merge_train.tool_env(base, session="train-abc")[
        merge_train.BASETEMP_SESSION_ENV]) == "train-abc"


def test_run_train_without_a_grant_or_a_commit_puts_members_back(store, tmp_path):
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))

    def refuse(cls, **kw):
        raise test_window.WindowUnavailable("busy")

    r = merge_train.run_train(store, train["id"], str(tmp_path), acquire=refuse,
                              ensure=lambda *a: True,
                              tool_runner=lambda *a, **k: pytest.fail("tool ran"))
    assert r["exit"] == 2 and states(store) == {"A": "queued"}
    assert store.train(train["id"])["status"] == "failed"
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    r = merge_train.run_train(store, train["id"], str(tmp_path), ensure=lambda *a: False,
                              acquire=lambda *a, **k: pytest.fail("grant taken"))
    assert "cannot resolve" in r["output_tail"] and states(store) == {"A": "queued"}


def test_run_tool_timeout_and_missing_binary_are_exit_2(tmp_path):
    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 1)

    assert merge_train.run_tool(["x"], cwd=str(tmp_path), runner=slow)["exit"] == 2
    assert merge_train.run_tool(["/no/such/tool"], cwd=str(tmp_path))["exit"] == 2


# --- preparation happens outside the window grant (claunch-zi78r) ----------

def _checkout_with_prepare(tmp_path):
    """A checkout whose tool answers ``--prepare``, as the file probe reads it."""
    tools = tmp_path / "tools"
    tools.mkdir(exist_ok=True)
    (tools / "preview_land.py").write_text(
        'ap.add_argument("--train", action="store_true")\n'
        'ap.add_argument("--prepare", action="store_true")\n', encoding="utf-8")
    return str(tmp_path)


def test_the_preparation_runs_before_the_grant_and_takes_none(store, tmp_path):
    """The install is not a test run: it is measured before the grant, so no
    other targeted run waits for it (claunch-zi78r)."""
    checkout = _checkout_with_prepare(tmp_path)
    store.reconcile(REPO, checkout, "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    events = []

    def runner(argv, **kw):
        events.append(("prepare" if "--prepare" in argv else "measure", kw.get("env")))
        return SimpleNamespace(returncode=0, stdout=line(1, "r1", "t1", 0), stderr="")

    def acquire(cls, **kw):
        events.append(("acquire", kw))
        return FakeGrant()

    receipt = merge_train.run_train(store, train["id"], str(tmp_path / "s"),
                                    command=["tool"], tool_runner=runner, acquire=acquire,
                                    ensure=lambda *a: True)
    assert [kind for kind, _ in events] == ["prepare", "acquire", "measure"]
    prep_env, measure_env = events[0][1], events[2][1]
    # The prepare run holds no grant; the measurement carries the one it was given.
    assert test_window.WINDOW_GRANT_ENV not in prep_env
    assert measure_env[test_window.WINDOW_GRANT_ENV] == "g1"
    assert receipt["prepare"]["exit"] == 0 and receipt["prepare_seconds"] >= 0
    assert receipt["exit"] == 0
    assert states(store) == {"A": "green"}


def test_a_failed_preparation_leaves_the_grant_untaken(store, tmp_path):
    checkout = _checkout_with_prepare(tmp_path)
    store.reconcile(REPO, checkout, "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))

    r = merge_train.run_train(
        store, train["id"], str(tmp_path / "s"), command=["tool"],
        acquire=lambda *a, **k: pytest.fail("grant taken"),
        tool_runner=lambda argv, **kw: SimpleNamespace(returncode=3, stdout="",
                                                       stderr="npm ci failed"),
        ensure=lambda *a: True)
    assert r["exit"] == 3 and "preparation failed" in r["output_tail"]
    assert states(store) == {"A": "queued"}


def test_a_tool_without_the_prepare_mode_keeps_the_old_order(store, tmp_path):
    """An older checkout cannot answer --prepare; asking would fail the train."""
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    calls = []

    def runner(argv, **kw):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=line(1, "r1", "t1", 0), stderr="")

    receipt = merge_train.run_train(store, train["id"], str(tmp_path / "s"),
                                    command=["tool"], tool_runner=runner,
                                    acquire=lambda *a, **k: FakeGrant(),
                                    ensure=lambda *a: True)
    assert len(calls) == 1 and "--prepare" not in calls[0]
    assert "prepare" not in receipt and states(store) == {"A": "green"}


# --- restart: recompute from the receipt or the queue ----------------------

def test_recover_applies_a_receipt_left_by_a_dead_runner(store, tmp_path):
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    merge_train.receipt_path(str(tmp_path), train["id"]).write_text(json.dumps(
        {"exit": 0, "lines": [{"n": 1, "ref": "r1", "tree": "t1", "exit": 0}]}))
    assert merge_train.recover(store, train, str(tmp_path)) == "applied"
    assert states(store) == {"A": "green"}


def test_recover_without_a_receipt_requeues(store, tmp_path):
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    assert merge_train.recover(store, train, str(tmp_path)) == "requeued"
    assert states(store) == {"A": "queued"}
    assert store.train(train["id"])["status"] == "cancelled"


# --- the clock ---------------------------------------------------------------

class FakeProc:
    def __init__(self, pid):
        self.pid = pid

    def poll(self):
        return None


def make_clock(store, tmp_path, groups, *, alive, base=lambda co, t: BASE, supports=True,
               advance=None):
    spawned, stopped = [], []

    def spawn(argv, env):
        spawned.append(argv)
        return FakeProc(1000 + len(spawned))

    clock = clock_mod.Clock(
        None, store=store, requests=lambda: groups, spawn=spawn, alive=alive,
        stop=stopped.append, base_of=base, supports=lambda co: supports,
        supports_advance=lambda co: advance is not None, advance=advance,
        prune=lambda *a: [], cfg={"merge_train_shadow": True, "merge_train_length": 2},
        scratch=tmp_path / "scratch")
    return clock, spawned, stopped


def test_clock_runs_one_train_at_a_time_and_recovers_after_restart(store, tmp_path):
    groups = {REPO: {"checkout": str(tmp_path), "rows": rows(
        ("A", TIP_A, "requested"), ("B", TIP_B, "requested"), ("C", TIP_C, "requested"))}}
    live = {"pid": True}
    clock, spawned, _ = make_clock(store, tmp_path, groups, alive=lambda pid: live["pid"])
    asyncio.run(clock.tick())
    assert len(spawned) == 1
    argv = spawned[0]
    assert "run-one" in argv and argv[argv.index("--database") + 1] == str(store.database)
    assert states(store) == {"A": "measuring", "B": "measuring", "C": "queued"}
    asyncio.run(clock.tick())
    assert len(spawned) == 1  # one train, one grant: nothing else starts
    # a new clock (daemon restart) finds the runner dead and no receipt
    live["pid"] = False
    clock2, spawned2, _ = make_clock(store, tmp_path, groups, alive=lambda pid: False)
    asyncio.run(clock2.tick())
    assert len(spawned2) == 1  # requeued and measured again
    assert len(store.running()) == 1


def test_clock_stops_a_runner_when_the_base_moves(store, tmp_path):
    groups = {REPO: {"checkout": str(tmp_path), "rows": rows(("A", TIP_A, "requested"))}}
    base = {"sha": BASE}
    clock, spawned, stopped = make_clock(store, tmp_path, groups, alive=lambda pid: True,
                                         base=lambda co, t: base["sha"])
    asyncio.run(clock.tick())
    base["sha"] = BASE2
    asyncio.run(clock.tick())
    assert stopped == [1001]
    assert len(spawned) == 2 and store.running()[0]["base"] == BASE2


@pytest.mark.parametrize("code, stops", [(0, False), (1, True), (2, True)])
def test_clock_asks_the_tool_before_it_stops_a_train_whose_base_moved(store, tmp_path,
                                                                        code, stops):
    groups = {REPO: {"checkout": str(tmp_path), "rows": rows(("A", TIP_A, "requested"))}}
    base = {"sha": BASE}
    asked = []

    def advance(argv, **kw):
        asked.append(argv)
        return {"exit": code, "output": "advance: skip" if code == 0 else "advance: overlap"}

    clock, spawned, stopped = make_clock(store, tmp_path, groups, alive=lambda pid: True,
                                         base=lambda co, t: base["sha"], advance=advance)
    asyncio.run(clock.tick())
    assert asked == []
    base["sha"] = BASE2
    asyncio.run(clock.tick())
    assert len(asked) == 1
    argv = asked[0]
    assert argv[argv.index("--base") + 1] == BASE and argv[argv.index("--advance-to") + 1] == BASE2
    assert argv[argv.index("--branch") + 1] == TIP_A
    if stops:
        assert stopped == [1001] and len(spawned) == 2
        assert store.running()[0]["base"] == BASE2
    else:
        assert stopped == [] and len(spawned) == 1
        assert store.running()[0]["base"] == BASE
        asyncio.run(clock.tick())
        assert len(asked) == 1  # judged once per base


def test_clock_skips_a_checkout_without_train_mode(store, tmp_path):
    groups = {REPO: {"checkout": str(tmp_path), "rows": rows(("A", TIP_A, "requested"))}}
    clock, spawned, _ = make_clock(store, tmp_path, groups, alive=lambda pid: True,
                                   supports=False)
    asyncio.run(clock.tick())
    assert spawned == [] and states(store) == {}
    assert "no --train" in store.status()["repos"][0]["note"]


def test_clock_is_off_when_the_setting_is_off(store, tmp_path):
    groups = {REPO: {"checkout": str(tmp_path), "rows": rows(("A", TIP_A, "requested"))}}
    clock, spawned, _ = make_clock(store, tmp_path, groups, alive=lambda pid: True)
    clock.cfg = {"merge_train_shadow": False}
    asyncio.run(clock.tick())
    assert spawned == []


def test_collect_requests_reads_leader_runs_only():
    manager = SimpleNamespace(list=lambda: [SimpleNamespace(
        sdef=SimpleNamespace(name="s29", cwd="/co", project=""), archived_at=None,
        exited=False)])
    mesh = SimpleNamespace(meshes_for_session=lambda n: [{"roles": ["leader"]}])
    runs = [{"workflow": "improv-leader-v2", "landing": [
                {"issue": "A", "tip": TIP_A, "seq": 3, "branch": "x", "status": "waiting"}]},
            {"workflow": "improv-worker-v2", "landing": [{"issue": "Z", "tip": TIP_C}]}]
    out = clock_mod.collect_requests(manager, mesh, runs_of=lambda cwd, s: runs,
                                     common_of=lambda cwd: REPO)
    # session_candidates normalises the cwd: "/co" is "\co" on Windows.
    assert out == {REPO: {"checkout": os.path.normpath("/co"), "rows": [
        {"issue": "A", "tip": TIP_A, "seq": 3, "branch": "x", "status": "waiting",
         "leader": "s29", "at": ""}]}}


# --- use_preview_test=false: no train from that leader's rows (claunch-q3fvj) ---

def _one_leader(name="s29", cwd="/co"):
    manager = SimpleNamespace(list=lambda: [SimpleNamespace(
        sdef=SimpleNamespace(name=name, cwd=cwd, project=""), archived_at=None,
        exited=False)])
    mesh = SimpleNamespace(meshes_for_session=lambda n: [{"roles": ["leader"]}])
    return manager, mesh


def test_collect_requests_leaves_out_the_rows_of_a_run_with_the_train_off():
    manager, mesh = _one_leader()
    runs = [{"workflow": "improv-leader-v2", "preview_test": False,
             "landing": [{"issue": "B", "tip": TIP_B, "status": "requested"}]},
            {"workflow": "improv-leader-v2", "preview_test": True,
             "landing": [{"issue": "A", "tip": TIP_A, "status": "requested"}]}]
    out = clock_mod.collect_requests(manager, mesh, runs_of=lambda cwd, s: runs,
                                     common_of=lambda cwd: REPO)
    assert [r["issue"] for r in out[REPO]["rows"]] == ["A"]
    assert out[REPO]["preview_off"] == ["s29"]


def test_collect_requests_reads_the_switch_from_the_real_run_state(tmp_path, monkeypatch):
    """The value a person writes into the leader run (set_input, the run page's
    checkbox) is the value the clock reads -- through the same leader_runs the
    merge status tab uses."""
    from claude_launcher.cflow2 import executors, layers, runtime
    from claude_launcher.daemon import merge_status

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    executors.register(None)
    cwd = str(tmp_path / "co")
    Path(cwd).mkdir()
    runtime.start(layers.load("improv-leader-v2"), cwd=cwd, scope="s29@main", caps={},
                  now=1_000_000.0, driver="s29")
    runtime.collection_op("push", "landing", cwd=cwd, scope="s29@main", principal="driver",
                          session="s29", now=1_000_001.0,
                          item={"issue": "A", "branch": "s1-a", "tip": TIP_A,
                                "requested_by": "s1"})
    manager, mesh = _one_leader(cwd=cwd)

    def collect():
        return clock_mod.collect_requests(
            manager, mesh, runs_of=lambda c, s: merge_status.leader_runs(c, s),
            common_of=lambda c: REPO)

    on = collect()[REPO]
    assert [r["issue"] for r in on["rows"]] == ["A"] and "preview_off" not in on
    runtime.set_input("use_preview_test", False, caller=runtime.CALLER_USER, cwd=cwd,
                      scope="s29@main", now=1_000_002.0)
    off = collect()[REPO]
    assert off["rows"] == [] and off["preview_off"] == ["s29"]
    executors.register(None)


def test_collect_requests_reads_no_chart_of_a_run_that_is_not_a_leader_run(tmp_path, monkeypatch):
    """Every session's main run is listed on each tick; only the leader runs are
    kept. Their charts were read first and dropped after -- 276 charts, 88% of
    a step's CPU (claunch-1jy63.3). The rows are the same; the other charts
    are not read."""
    from claude_launcher.cflow2 import executors, layers, runtime, store as store2

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    executors.register(None)
    cwd = str(tmp_path / "co")
    Path(cwd).mkdir()
    runtime.start(layers.load("improv-leader-v2"), cwd=cwd, scope="s29@main", caps={},
                  now=1_000_000.0, driver="s29")
    runtime.collection_op("push", "landing", cwd=cwd, scope="s29@main", principal="driver",
                          session="s29", now=1_000_001.0,
                          item={"issue": "A", "branch": "s1-a", "tip": TIP_A,
                                "requested_by": "s1"})
    runtime.start(layers.load("local-sync-v2"), cwd=cwd, scope="s1@main", caps={},
                  inputs={"request_id": "r1", "epoch": "1"}, now=1_000_002.0, driver="s1")
    sessions = [SimpleNamespace(sdef=SimpleNamespace(name=name, cwd=cwd, project=""),
                                archived_at=None, exited=False) for name in ("s29", "s1")]
    manager = SimpleNamespace(list=lambda: sessions)
    mesh = SimpleNamespace(meshes_for_session=lambda n: [{"roles": ["leader"]}] if n == "s29"
                           else [{"roles": ["worker"]}])
    charts = []
    load_chart = store2.RunStore.load_chart
    monkeypatch.setattr(store2.RunStore, "load_chart",
                        lambda self: charts.append(self.scope) or load_chart(self))

    out = clock_mod.collect_requests(manager, mesh, common_of=lambda c: REPO)

    assert [r["issue"] for r in out[REPO]["rows"]] == ["A"]
    assert charts == ["s29@main"]
    executors.register(None)


def test_preview_test_is_on_unless_the_run_says_false():
    from claude_launcher.daemon import merge_status

    assert merge_status.preview_test_on({}) is True
    assert merge_status.preview_test_on({"data": {"inputs": {}}}) is True
    assert merge_status.preview_test_on({"data": {"inputs": {"use_preview_test": True}}})
    assert not merge_status.preview_test_on({"data": {"inputs": {"use_preview_test": False}}})


def test_the_clock_builds_no_train_for_a_leader_with_the_train_off(store, tmp_path, capsys):
    groups = {REPO: {"checkout": str(tmp_path), "rows": rows(("A", TIP_A, "requested"))}}
    clock, spawned, stopped = make_clock(store, tmp_path, groups, alive=lambda pid: True)
    asyncio.run(clock.tick())
    assert len(spawned) == 1 and states(store) == {"A": "measuring"}
    # the person turns the leader's switch off: its rows leave the store, the
    # running train is stopped, and nothing new starts
    groups[REPO] = {"checkout": str(tmp_path), "rows": [], "preview_off": ["s29"]}
    asyncio.run(clock.tick())
    assert stopped == [1001] and store.running() == [] and states(store) == {}
    asyncio.run(clock.tick())
    assert len(spawned) == 1
    note = store.status()["repos"][0]["note"]
    assert "use_preview_test=false" in note and "s29" in note
    # `claunch merge-train status` says why no train stands
    assert merge_train_cli.main(["status", "--database", str(store.database)]) == 0
    assert "note: use_preview_test=false" in capsys.readouterr().out
    # turned back on: the rows queue again and a train starts
    groups[REPO] = {"checkout": str(tmp_path), "rows": rows(("A", TIP_A, "requested"))}
    asyncio.run(clock.tick())
    assert len(spawned) == 2 and store.status()["repos"][0]["note"] == ""


def test_a_second_leader_with_the_train_off_leaves_the_first_ones_train(store, tmp_path):
    # Each run follows its own value: the train holds the rows of the leaders
    # that read it, and the repository carries no note while it has rows.
    groups = {REPO: {"checkout": str(tmp_path), "rows": rows(("A", TIP_A, "requested")),
                     "preview_off": ["s15"]}}
    clock, spawned, _ = make_clock(store, tmp_path, groups, alive=lambda pid: True)
    asyncio.run(clock.tick())
    assert len(spawned) == 1 and states(store) == {"A": "measuring"}
    assert store.status()["repos"][0]["note"] == ""


# --- emergency-merge and aborted leader runs give no rows (claunch-m8yfr) ---

def _leader_run(issue, tip, **view):
    return dict({"workflow": "improv-leader-v2", "status": "running",
                 "landing": [{"issue": issue, "tip": tip, "status": "requested"}]}, **view)


def _collected(runs):
    manager, mesh = _one_leader()
    out = clock_mod.collect_requests(manager, mesh, runs_of=lambda cwd, s: runs,
                                     common_of=lambda cwd: REPO)
    return [r["issue"] for r in out[REPO]["rows"]]


def test_collect_requests_leaves_out_an_emergency_merge_run():
    assert _collected([_leader_run("B", TIP_B, emergency_merge=True),
                       _leader_run("A", TIP_A, emergency_merge=False)]) == ["A"]


def test_collect_requests_leaves_out_an_aborted_run():
    assert _collected([_leader_run("B", TIP_B, status="aborted"),
                       _leader_run("A", TIP_A)]) == ["A"]


def test_collect_requests_keeps_a_done_run_in_the_gap_before_the_next_round():
    # improv-leader-v2 recurs: round N is done and round N+1 has not started
    # yet. Its rows stay, so a train measuring them is not cancelled in the gap.
    assert _collected([_leader_run("A", TIP_A, status="done")]) == ["A"]
    # round N+1 runs and has adopted the rows: they stay candidates
    assert _collected([_leader_run("A", TIP_A, status="running")]) == ["A"]


def test_emergency_merge_is_on_only_when_the_run_says_true():
    from claude_launcher.daemon import merge_status

    assert merge_status.emergency_merge_on({}) is False
    assert merge_status.emergency_merge_on({"data": {"inputs": {}}}) is False
    assert merge_status.emergency_merge_on({"data": {"inputs": {"emergency_merge": False}}}) is False
    assert merge_status.emergency_merge_on({"data": {"inputs": {"emergency_merge": True}}}) is True


def test_collect_requests_reads_emergency_merge_and_abort_from_the_real_run(
        tmp_path, monkeypatch):
    from claude_launcher.cflow2 import executors, layers, runtime
    from claude_launcher.daemon import merge_status

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    executors.register(None)
    cwd = str(tmp_path / "co")
    Path(cwd).mkdir()
    runtime.start(layers.load("improv-leader-v2"), cwd=cwd, scope="s29@main", caps={},
                  now=1_000_000.0, driver="s29")
    runtime.collection_op("push", "landing", cwd=cwd, scope="s29@main", principal="driver",
                          session="s29", now=1_000_001.0,
                          item={"issue": "A", "branch": "s1-a", "tip": TIP_A,
                                "requested_by": "s1"})
    manager, mesh = _one_leader(cwd=cwd)

    def collect():
        return clock_mod.collect_requests(
            manager, mesh, runs_of=lambda c, s: merge_status.leader_runs(c, s),
            common_of=lambda c: REPO)[REPO]["rows"]

    assert [r["issue"] for r in collect()] == ["A"]
    runtime.set_input("emergency_merge", True, caller=runtime.CALLER_USER, cwd=cwd,
                      scope="s29@main", now=1_000_002.0)
    assert collect() == []
    runtime.set_input("emergency_merge", False, caller=runtime.CALLER_USER, cwd=cwd,
                      scope="s29@main", now=1_000_003.0)
    assert [r["issue"] for r in collect()] == ["A"]
    executors.register(None)


@pytest.mark.parametrize("view", [{"emergency_merge": True}, {"status": "aborted"}])
def test_the_clock_stops_the_train_of_a_leader_run_that_left(store, tmp_path, view):
    # The rows of the emergency-merge or aborted run leave the store as `left`
    # and the train measuring them is stopped.
    manager, mesh = _one_leader()
    runs = [_leader_run("A", TIP_A)]

    def collect():
        return clock_mod.collect_requests(manager, mesh, runs_of=lambda cwd, s: runs,
                                          common_of=lambda cwd: REPO)

    groups = collect()
    groups[REPO]["checkout"] = str(tmp_path)
    clock, spawned, stopped = make_clock(store, tmp_path, groups, alive=lambda pid: True)
    asyncio.run(clock.tick())
    assert len(spawned) == 1 and states(store) == {"A": "measuring"}
    runs[0].update(view)
    groups[REPO] = dict(collect()[REPO], checkout=str(tmp_path))
    asyncio.run(clock.tick())
    assert stopped == [1001] and store.running() == [] and states(store) == {}
    assert [e["state"] for e in store.events(REPO) if e["issue"] == "A"][0] == "left"
    asyncio.run(clock.tick())
    assert len(spawned) == 1


# --- CLI -------------------------------------------------------------------

def test_cli_status_and_ready_json(store, capsys, monkeypatch):
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested")))
    _measure(store, line(1, "r1", "t1", 0), 0)
    assert merge_train_cli.main(["status", "--json", "--database", str(store.database)]) == 0
    body = json.loads(capsys.readouterr().out)
    row = body["candidates"][0]
    assert {k: row[k] for k in ("issue", "tip", "pos", "state", "base", "measured_tree")} == {
        "issue": "A", "tip": TIP_A, "pos": 1, "state": "green", "base": BASE,
        "measured_tree": "t1"}
    assert body["shadow"] is True and "receipt" in row and "note" in row
    monkeypatch.setattr(merge_train, "rev", lambda co, t: BASE)
    assert merge_train_cli.main(["ready", "--json", "--database", str(store.database)]) == 0
    assert [r["issue"] for r in json.loads(capsys.readouterr().out)] == ["A"]


def test_claunch_merge_train_is_registered(store, capsys):
    from claude_launcher import cli

    try:
        code = cli.main(["merge-train", "status", "--database", str(store.database)])
    except SystemExit as exc:
        code = exc.code
    assert code in (0, None)
    assert "no candidates" in capsys.readouterr().out


# --- --repo: a checkout path and its git dir are the same repository -------

def _scratch_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    (path / "f.txt").write_text("x")
    git(path, "add", ".")
    git(path, "-c", "user.email=t@example.com", "-c", "user.name=t",
        "commit", "-q", "-m", "init")
    return path


def test_cli_repo_accepts_a_checkout_path_or_its_git_dir(store, tmp_path, capsys, monkeypatch):
    """claunch-naian: the rows are keyed by the git common dir, and the leader's
    prompt hands ``--repo`` the checkout path (``git rev-parse
    --show-toplevel``). Measured on master e870bbc4e, the same command answered
    ``[]`` for the checkout and two rows for ``<checkout>/.git``."""
    from claude_launcher.cflow import landing as cflow_landing

    repo = _scratch_repo(tmp_path / "co")
    key = cflow_landing.common_dir(str(repo))
    assert key and key != str(repo)
    store.reconcile(key, str(repo), "master", BASE, rows(("A", TIP_A, "requested")))
    _measure(store, line(1, "r1", "t1", 0), 0, repo=key)
    monkeypatch.setattr(merge_train, "rev", lambda co, t: BASE)

    def run(path, action="ready"):
        code = merge_train_cli.main([action, "--json", "--database", str(store.database),
                                     "--repo", str(path)])
        assert code == 0
        return json.loads(capsys.readouterr().out)

    assert [r["issue"] for r in run(repo)] == ["A"]
    assert [r["issue"] for r in run(repo / ".git")] == ["A"]
    for path in (repo, repo / ".git"):
        body = run(path, "status")
        assert [c["issue"] for c in body["candidates"]] == ["A"]
        assert [r["repo"] for r in body["repos"]] == [key]


def test_cli_repo_unknown_path_is_an_error_not_an_empty_list(store, tmp_path, capsys):
    """A path that is not a git repository is told apart from a repository with
    no candidates: the former exits non-zero and says why, the latter stays an
    empty answer (claunch-naian)."""
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested")))
    plain = tmp_path / "plain"
    plain.mkdir()
    for path in (plain, tmp_path / "missing"):
        for action in ("status", "ready", "events"):
            code = merge_train_cli.main([action, "--json", "--database",
                                         str(store.database), "--repo", str(path)])
            assert code == 2
            out, err = capsys.readouterr()
            assert out == "" and "not a git repository" in err
    # A repository the store knows, with nothing in it, is still an empty answer.
    empty = _scratch_repo(tmp_path / "empty")
    assert merge_train_cli.main(["ready", "--json", "--database", str(store.database),
                                 "--repo", str(empty)]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_cli_repo_absent_lists_every_repository(store, tmp_path, capsys):
    """No ``--repo`` keeps its meaning: every repository in the store."""
    from claude_launcher.cflow import landing as cflow_landing

    for name, issue, tip in (("a", "A", TIP_A), ("b", "B", TIP_B)):
        repo = _scratch_repo(tmp_path / name)
        store.reconcile(cflow_landing.common_dir(str(repo)), str(repo), "master", BASE,
                        rows((issue, tip, "requested")))
    assert merge_train_cli.main(["status", "--json", "--database",
                                 str(store.database)]) == 0
    body = json.loads(capsys.readouterr().out)
    assert sorted(c["issue"] for c in body["candidates"]) == ["A", "B"]
    assert len(body["repos"]) == 2


# --- integration: a scratch repository and a fake train tool ---------------

def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


FAKE_TOOL = textwrap.dedent('''
    import subprocess, sys
    # the train mode marker merge_train.supports_train looks for: "--train"
    args = sys.argv[1:]
    base = args[args.index("--base") + 1]
    tips = [args[i + 1] for i, a in enumerate(args) if a == "--branch"]
    for n, tip in enumerate(tips, 1):
        ref = f"refs/claunch/train/{base}/{n}"
        subprocess.run(["git", "update-ref", ref, tip], check=True)
        print(f"train: {n} {ref} -> {'%040d' % n} exit 0")
''')


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "master")
    git(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "0")
    (r / "tools").mkdir()
    (r / "tools" / "preview_land.py").write_text(FAKE_TOOL)
    return r


def test_integration_run_train_with_a_real_subprocess(store, repo, tmp_path):
    base = git(repo, "rev-parse", "master")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty",
        "-m", "a")
    tip = git(repo, "rev-parse", "HEAD")
    assert merge_train.supports_train(str(repo))
    store.reconcile(REPO, str(repo), "master", base, rows(("A", tip, "requested")))
    train = store.begin(REPO, base, store.next_members(REPO, base))
    r = merge_train.run_train(store, train["id"], str(tmp_path / "s"),
                              command=[sys.executable, "tools/preview_land.py"],
                              acquire=lambda cls, **kw: FakeGrant())
    assert r["exit"] == 0, r["output_tail"]
    assert states(store) == {"A": "green"}
    assert store.status(REPO)["candidates"][0]["ref"] == f"refs/claunch/train/{base}/1"


def test_prune_train_refs_keeps_only_bases_in_use(repo):
    head = git(repo, "rev-parse", "HEAD")
    for b in (BASE, BASE2):
        git(repo, "update-ref", f"refs/claunch/train/{b}/1", head)
    gone = merge_train.prune_train_refs(str(repo), {BASE2})
    assert gone == [f"refs/claunch/train/{BASE}/1"]
    assert git(repo, "for-each-ref", "--format=%(refname)", "refs/claunch/train") == \
        f"refs/claunch/train/{BASE2}/1"


def test_ensure_commit_fetches_a_tip_only_the_remote_has(tmp_path, repo):
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True)
    git(repo, "checkout", "-q", "-b", "feat")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty",
        "-m", "f")
    tip = git(repo, "rev-parse", "HEAD")
    assert merge_train.rev(str(clone), tip) is None
    assert merge_train.ensure_commit(str(clone), tip, "feat")
    assert not merge_train.ensure_commit(str(clone), "d" * 40, "")


# claunch-9k0nf: a landing row may store an abbreviated tip. `rev` answers with
# the full 40 characters, so the old `rev(repo, tip) == tip` test was false for
# every short tip and six trains exited 2 on the row that reported this.
#
# The regression is a ternary lock in one test rather than three because the
# three answers are what tells the fix apart from the two wrong ones: always
# True passes the short-tip case alone, and the old comparison passes the other
# two alone.

def test_ensure_commit_resolves_an_abbreviated_tip(repo):
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty",
        "-m", "a")
    tip = git(repo, "rev-parse", "HEAD")
    short = tip[:12]
    # the abbreviation is a spec rev-parse expands, not the string it returns
    assert merge_train.rev(str(repo), short) == tip != short
    assert merge_train.ensure_commit(str(repo), short)
    assert merge_train.ensure_commit(str(repo), tip)
    # a spec the store does not have stays false, abbreviated or not: "d" * 12
    # is all-d and "deadbeef" is a plausible-looking abbreviation, so neither
    # can be resolved by shape alone
    assert merge_train.rev(str(repo), "deadbeef") is None
    assert not merge_train.ensure_commit(str(repo), "deadbeef")
    assert not merge_train.ensure_commit(str(repo), "d" * 12)
    assert not merge_train.ensure_commit(str(repo), "d" * 40)


# --- the two bounds a train runs under (claunch-cg39l) --------------------

def test_config_carries_the_bounds_and_keeps_the_defaults():
    defaults = clock_mod.config({})
    assert defaults["timeout"] == merge_train.TOOL_TIMEOUT
    assert defaults["window_wait"] == merge_train.TOOL_TIMEOUT
    assert defaults["workers"] == merge_train.WORKERS
    raised = clock_mod.config({"merge_train_timeout": 5400, "merge_train_window_wait": 1800,
                               "merge_train_workers": 2})
    assert raised["timeout"] == 5400.0 and raised["window_wait"] == 1800.0
    assert raised["workers"] == 2
    # raising the tool bound must not lengthen the queue for a window grant
    assert clock_mod.config({"merge_train_timeout": 5400})["window_wait"] == \
        merge_train.TOOL_TIMEOUT
    # a value nobody can use falls back to the constant rather than the clock
    # starting a train that measures for -1 seconds or with zero workers, and
    # inf/nan (which float() accepts) are not bounds a runner can honour
    for bad in ("soon", -5, 0, float("inf"), float("nan"), "inf", "nan"):
        cfg = clock_mod.config({"merge_train_timeout": bad, "merge_train_window_wait": bad})
        assert cfg["timeout"] == merge_train.TOOL_TIMEOUT, bad
        assert cfg["window_wait"] == merge_train.TOOL_TIMEOUT, bad
    assert clock_mod.config({"merge_train_workers": 0})["workers"] == 1


def test_runner_argv_passes_the_bounds_only_when_it_has_them():
    plain = clock_mod.runner_argv("/db", "tid", "/scratch")
    assert "--timeout" not in plain and "--workers" not in plain
    assert "--window-wait" not in plain
    given = clock_mod.runner_argv("/db", "tid", "/scratch", timeout=5400, workers=2,
                                  window_wait=1800)
    assert given[given.index("--timeout") + 1] == "5400.0"
    assert given[given.index("--workers") + 1] == "2"
    assert given[given.index("--window-wait") + 1] == "1800.0"


def test_the_store_defaults_are_the_tool_constants():
    from claude_launcher import store as cfg_store

    assert cfg_store.DAEMON_DEFAULTS["merge_train_timeout"] == merge_train.TOOL_TIMEOUT
    assert cfg_store.DAEMON_DEFAULTS["merge_train_window_wait"] == merge_train.TOOL_TIMEOUT
    assert cfg_store.DAEMON_DEFAULTS["merge_train_workers"] == merge_train.WORKERS


def test_run_train_asks_the_grant_for_the_workers_it_was_given(store, tmp_path):
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    grants = []

    def acquire(cls, **kw):
        grants.append(kw)
        return FakeGrant()

    merge_train.run_train(store, train["id"], str(tmp_path / "s"), command=["tool"],
                          tool_runner=lambda *a, **k: SimpleNamespace(
                              returncode=0, stdout=line(1, "r1", "t1", 0), stderr=""),
                          acquire=acquire, ensure=lambda *a: True, workers=2)
    assert grants and grants[0]["workers"] == 2


def test_the_receipt_records_wait_tool_and_duration(store, tmp_path):
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    receipt = merge_train.run_train(store, train["id"], str(tmp_path / "s"), command=["tool"],
                                    tool_runner=lambda *a, **k: SimpleNamespace(
                                        returncode=0, stdout=line(1, "r1", "t1", 0), stderr=""),
                                    acquire=lambda cls, **kw: FakeGrant(),
                                    ensure=lambda *a: True)
    assert "measuring_seconds" not in receipt
    assert receipt["wait_seconds"] >= 0 and receipt["tool_seconds"] >= 0
    assert receipt["duration_seconds"] >= receipt["tool_seconds"]
    on_disk = json.loads(Path(merge_train.receipt_path(str(tmp_path / "s"),
                                                       train["id"])).read_text())
    for key in ("wait_seconds", "tool_seconds", "duration_seconds"):
        assert key in on_disk


def test_run_train_bounds_the_window_wait_separately(store, tmp_path):
    """The grant's wait is its own bound: raising the tool's must not make a
    stuck train sit twice as long in the window queue (s7431 review)."""
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    grants = []

    def acquire(cls, **kw):
        grants.append(kw)
        return FakeGrant()

    merge_train.run_train(store, train["id"], str(tmp_path / "s"), command=["tool"],
                          tool_runner=lambda *a, **k: SimpleNamespace(
                              returncode=0, stdout=line(1, "r1", "t1", 0), stderr=""),
                          acquire=acquire, ensure=lambda *a: True,
                          timeout=5400, window_wait=1800)
    assert grants[0]["wait"] == 1800
    grants.clear()
    store.reconcile(REPO, str(tmp_path), "master", BASE,
                    rows(("A", TIP_A, "requested"), ("B", TIP_B, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE, BUNDLE))
    merge_train.run_train(store, train["id"], str(tmp_path / "s2"), command=["tool"],
                          tool_runner=lambda *a, **k: SimpleNamespace(
                              returncode=0, stdout=line(1, "r1", "t1", 0), stderr=""),
                          acquire=acquire, ensure=lambda *a: True, timeout=5400)
    assert grants[0]["wait"] == 5400  # unset: the tool's bound, as before


def test_the_clock_hands_its_settings_to_the_runner(store, tmp_path):
    """The wiring itself, not just the parser: a settings value that never
    reaches the runner's argv is a green config test over a broken default
    (s7431 review)."""
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested")))
    spawned = []

    def spawn(argv, env):
        spawned.append(list(argv))
        return SimpleNamespace(pid=4242)

    clock = clock_mod.Clock(manager=None, store=store, spawn=spawn, scratch=tmp_path / "s")
    settings = {"enabled": True, "length": 3, "target": "master",
                "timeout": 5400.0, "window_wait": 1800.0, "workers": 2}
    train = clock.pick(store, settings)
    assert train is not None
    asyncio.run(clock.launch(store, train, tmp_path / "s", settings))
    argv = spawned[0]
    assert argv[argv.index("--timeout") + 1] == "5400.0"
    assert argv[argv.index("--window-wait") + 1] == "1800.0"
    assert argv[argv.index("--workers") + 1] == "2"
def test_a_receipt_for_a_tool_that_never_ran_has_no_tool_seconds(store, tmp_path):
    """The wait before a grant is not a measurement (s7431 review): a run that
    never reached the tool records wait/duration and tool_seconds=None."""
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))

    def refuse(cls, **kw):
        raise test_window.WindowUnavailable("busy")

    receipt = merge_train.run_train(store, train["id"], str(tmp_path), acquire=refuse,
                                    ensure=lambda *a: True,
                                    tool_runner=lambda *a, **k: pytest.fail("tool ran"))
    assert receipt["tool_ran"] is False and receipt["tool_seconds"] is None
    assert receipt["wait_seconds"] >= 0 and receipt["duration_seconds"] >= 0


# --- the stored output keeps both ends and names the failure (claunch-o1icw) --

def test_keep_output_keeps_both_ends_and_says_what_was_cut():
    text = "HEAD " + "h" * 200 + " MIDDLE " + "m" * 400 + " TAIL"
    kept, meta = merge_train.keep_output(text, 100, 100)
    assert kept.startswith("HEAD") and kept.endswith("TAIL")
    assert "MIDDLE" not in kept
    assert meta == {"from": "head+tail", "chars": len(kept), "of": len(text)}
    whole, whole_meta = merge_train.keep_output("short", 100, 100)
    assert whole == "short"
    assert whole_meta == {"from": "whole", "chars": 5, "of": 5}


def test_failing_lines_name_the_test_in_either_runner():
    pytest_text = "\n".join([
        "collected 3 items",
        "tests/x.py::test_a PASSED",
        "tests/x.py::test_b FAILED",
        "______________________ test_b ______________________",
        "    assert 1 == 2",
        "E   assert 1 == 2",
        "FAILED tests/x.py::test_b - assert 1 == 2",
        "= 2 passed, 1 failed in 1.0s =",
    ])
    got = [entry["text"] for entry in merge_train.failing_lines(pytest_text)]
    assert any(line.startswith("FAILED tests/x.py::test_b") for line in got)
    assert "    assert 1 == 2" in got              # the context lines either side
    assert len(got) == len(set(got))               # each line once

    node_text = "\n".join([
        "✖ writes are ordered by creation (12.3ms)",
        "  AssertionError [ERR_ASSERTION]: expected values to be strictly deep-equal:",
        "  actual: 1",
        "  expected: 2",
        "failing tests:",
        "✖ writes are ordered by creation",
    ])
    node = [entry["text"] for entry in merge_train.failing_lines(node_text)]
    assert node[0].startswith("✖ writes are ordered by creation")
    assert "  actual: 1" in node


def test_failing_lines_are_capped_and_numbered():
    text = "\n".join(f"FAILED tests/x.py::test_{i}" for i in range(500))
    got = merge_train.failing_lines(text)
    assert len(got) == merge_train.FAILED_MAX_LINES
    assert got[0]["at"] == 1 and all(isinstance(e["at"], int) for e in got)
    assert sum(len(e["text"]) + 1 for e in got) <= merge_train.FAILED_MAX_BYTES


def test_the_receipt_keeps_both_ends_and_names_the_red_prefix(store, tmp_path):
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    # A failing section printed first, the verdict lines last; long enough that a
    # tail-only copy would lose the name.
    output = ("=== failing package (exit 1) ===\n"
              "FAILED tests/deep.py::test_name - assert 1 == 2\n"
              + "x" * 6000 +
              "\ntrain: 1 - -> f34a3a82 exit 1\n")
    receipt = merge_train.run_train(store, train["id"], str(tmp_path / "s"), command=["tool"],
                                    tool_runner=lambda *a, **k: SimpleNamespace(
                                        returncode=1, stdout=output, stderr=""),
                                    acquire=lambda cls, **kw: FakeGrant(),
                                    ensure=lambda *a: True)
    assert receipt["output_head"].startswith("=== failing package")
    assert "train: 1 - -> f34a3a82 exit 1" in receipt["output_tail"]
    assert receipt["output_kept"]["from"] == "head+tail"
    assert receipt["red_prefixes"] == [1]
    assert any("test_name" in entry["text"] for entry in receipt["failed"])


def test_the_store_keeps_the_head_of_a_long_output(store, tmp_path):
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    output = "FIRST-LINE-FAILED\n" + "m" * 60000 + "\ntrain: 1 - -> f34a3a82 exit 1\n"
    store.finish(train["id"], 1, output)
    stored = store.train(train["id"])["output"]
    assert stored.startswith("FIRST-LINE-FAILED")
    assert stored.rstrip().endswith("exit 1")
    assert len(stored) < len(output)


# --- fairness between repositories (claunch-hfcgw) ------------------------

def test_the_clock_picks_the_least_recently_measured_repository(store, tmp_path):
    """One train at a time across repositories, so the pick must rotate: a
    repository that re-forms a train the moment its last one ends must not
    keep the clock forever (measured 2026-11-30: gds6 began a new train within
    seconds of its last, twice, while claunch's candidates were never picked).
    """
    other = "/other/repo/.git"
    for repo in (REPO, other):
        store.reconcile(repo, str(tmp_path / "c"), "master", BASE,
                        rows(("A", TIP_A, "requested")))
    for repo, when in ((REPO, 1000.0), (other, 2000.0)):
        train = store.begin(repo, BASE, store.next_members(repo, BASE), now=when)
        # exit 2: the member stays queued, and the repository is free again
        store.finish(train["id"], 2, "", now=when + 10)
    assert store.last_clock_release()[REPO] == 1010.0
    clock = clock_mod.Clock(manager=None, store=store, scratch=tmp_path / "s")
    settings = {"enabled": True, "length": 3, "target": "master",
                "timeout": 1.0, "window_wait": 1.0, "workers": 1}
    picked = clock.pick(store, settings)
    assert picked is not None and picked["repo"] == REPO


def test_one_repository_is_never_picked_twice_in_a_row(store, tmp_path):
    """The alternation itself: with both repositories waiting, consecutive
    picks go back and forth instead of draining the first one (s6451's
    regression case: 19:18 train ends, 19:37 the same repository starts)."""
    other = "/other/repo/.git"
    for repo in (REPO, other):
        store.reconcile(repo, str(tmp_path / "c"), "master", BASE,
                        rows(("A", TIP_A, "requested")))
    clock = clock_mod.Clock(manager=None, store=store, scratch=tmp_path / "s")
    settings = {"enabled": True, "length": 3, "target": "master",
                "timeout": 1.0, "window_wait": 1.0, "workers": 1}
    picks = []
    for step in range(4):
        picked = clock.pick(store, settings)
        assert picked is not None
        picks.append(picked["repo"])
        # the runner fails to measure, so the member stays queued and the
        # repository is eligible again immediately
        store.finish(picked["id"], 2, "")
    assert picks[0] != picks[1] and picks[1] != picks[2] and picks[2] != picks[3], picks
    assert set(picks) == {REPO, other}


def test_a_long_train_does_not_hand_the_clock_back_to_its_repository(store, tmp_path):
    """Ordering by creation alone would: REPO ran a long train (created early,
    released late), so its creation time is the oldest and it would be picked
    again the moment it lets go (s7431 review)."""
    other = "/other/repo/.git"
    for repo in (REPO, other):
        store.reconcile(repo, str(tmp_path / "c"), "master", BASE,
                        rows(("A", TIP_A, "requested")))
    slow = store.begin(REPO, BASE, store.next_members(REPO, BASE), now=1000.0)
    store.finish(slow["id"], 2, "", now=1100.0)        # created 1000, released 1100
    quick = store.begin(other, BASE, store.next_members(other, BASE), now=2000.0)
    store.finish(quick["id"], 2, "", now=2100.0)       # created 2000, released 2100
    assert store.last_clock_release()[REPO] == 1100.0  # the release, not 1000
    clock = clock_mod.Clock(manager=None, store=store, scratch=tmp_path / "s")
    settings = {"enabled": True, "length": 3, "target": "master",
                "timeout": 1.0, "window_wait": 1.0, "workers": 1}
    picked = clock.pick(store, settings)
    assert picked is not None and picked["repo"] == REPO  # 1100 < 2100: REPO is due
    store.finish(picked["id"], 2, "", now=1150.0)  # it lets go again

    # and the case the review named: a long train (created oldest, released
    # most recently) must not be picked next. The state below cannot arise in
    # operation -- trains are created one at a time (pick returns while one
    # runs) -- so it pins the ordering rule itself, not a schedule.
    store.reconcile(REPO, str(tmp_path / "c"), "master", BASE,
                    rows(("A", TIP_A, "requested")))
    store.reconcile(other, str(tmp_path / "c"), "master", BASE,
                    rows(("A", TIP_A, "requested")))
    long_train = store.begin(REPO, BASE, store.next_members(REPO, BASE), now=3000.0)
    store.finish(long_train["id"], 2, "", now=5000.0)  # created 3000, released 5000
    short = store.begin(other, BASE, store.next_members(other, BASE), now=2100.0)
    store.finish(short["id"], 2, "", now=2200.0)       # created 2100, released 2200
    picked = clock.pick(store, settings)
    assert picked is not None and picked["repo"] == other
# --- the two bounds a train runs under (claunch-cg39l) --------------------

def test_config_carries_the_bounds_and_keeps_the_defaults():
    defaults = clock_mod.config({})
    assert defaults["timeout"] == merge_train.TOOL_TIMEOUT
    assert defaults["window_wait"] == merge_train.TOOL_TIMEOUT
    assert defaults["workers"] == merge_train.WORKERS
    raised = clock_mod.config({"merge_train_timeout": 5400, "merge_train_window_wait": 1800,
                               "merge_train_workers": 2})
    assert raised["timeout"] == 5400.0 and raised["window_wait"] == 1800.0
    assert raised["workers"] == 2
    # raising the tool bound must not lengthen the queue for a window grant
    assert clock_mod.config({"merge_train_timeout": 5400})["window_wait"] == \
        merge_train.TOOL_TIMEOUT
    # a value nobody can use falls back to the constant rather than the clock
    # starting a train that measures for -1 seconds or with zero workers, and
    # inf/nan (which float() accepts) are not bounds a runner can honour
    for bad in ("soon", -5, 0, float("inf"), float("nan"), "inf", "nan"):
        cfg = clock_mod.config({"merge_train_timeout": bad, "merge_train_window_wait": bad})
        assert cfg["timeout"] == merge_train.TOOL_TIMEOUT, bad
        assert cfg["window_wait"] == merge_train.TOOL_TIMEOUT, bad
    assert clock_mod.config({"merge_train_workers": 0})["workers"] == 1


def test_runner_argv_passes_the_bounds_only_when_it_has_them():
    plain = clock_mod.runner_argv("/db", "tid", "/scratch")
    assert "--timeout" not in plain and "--workers" not in plain
    assert "--window-wait" not in plain
    given = clock_mod.runner_argv("/db", "tid", "/scratch", timeout=5400, workers=2,
                                  window_wait=1800)
    assert given[given.index("--timeout") + 1] == "5400.0"
    assert given[given.index("--workers") + 1] == "2"
    assert given[given.index("--window-wait") + 1] == "1800.0"


def test_the_store_defaults_are_the_tool_constants():
    from claude_launcher import store as cfg_store

    assert cfg_store.DAEMON_DEFAULTS["merge_train_timeout"] == merge_train.TOOL_TIMEOUT
    assert cfg_store.DAEMON_DEFAULTS["merge_train_window_wait"] == merge_train.TOOL_TIMEOUT
    assert cfg_store.DAEMON_DEFAULTS["merge_train_workers"] == merge_train.WORKERS


def test_run_train_asks_the_grant_for_the_workers_it_was_given(store, tmp_path):
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    grants = []

    def acquire(cls, **kw):
        grants.append(kw)
        return FakeGrant()

    merge_train.run_train(store, train["id"], str(tmp_path / "s"), command=["tool"],
                          tool_runner=lambda *a, **k: SimpleNamespace(
                              returncode=0, stdout=line(1, "r1", "t1", 0), stderr=""),
                          acquire=acquire, ensure=lambda *a: True, workers=2)
    assert grants and grants[0]["workers"] == 2


def test_the_receipt_records_wait_tool_and_duration(store, tmp_path):
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    receipt = merge_train.run_train(store, train["id"], str(tmp_path / "s"), command=["tool"],
                                    tool_runner=lambda *a, **k: SimpleNamespace(
                                        returncode=0, stdout=line(1, "r1", "t1", 0), stderr=""),
                                    acquire=lambda cls, **kw: FakeGrant(),
                                    ensure=lambda *a: True)
    assert "measuring_seconds" not in receipt
    assert receipt["wait_seconds"] >= 0 and receipt["tool_seconds"] >= 0
    assert receipt["duration_seconds"] >= receipt["tool_seconds"]
    on_disk = json.loads(Path(merge_train.receipt_path(str(tmp_path / "s"),
                                                       train["id"])).read_text())
    for key in ("wait_seconds", "tool_seconds", "duration_seconds"):
        assert key in on_disk


def test_run_train_bounds_the_window_wait_separately(store, tmp_path):
    """The grant's wait is its own bound: raising the tool's must not make a
    stuck train sit twice as long in the window queue (s7431 review)."""
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    grants = []

    def acquire(cls, **kw):
        grants.append(kw)
        return FakeGrant()

    merge_train.run_train(store, train["id"], str(tmp_path / "s"), command=["tool"],
                          tool_runner=lambda *a, **k: SimpleNamespace(
                              returncode=0, stdout=line(1, "r1", "t1", 0), stderr=""),
                          acquire=acquire, ensure=lambda *a: True,
                          timeout=5400, window_wait=1800)
    assert grants[0]["wait"] == 1800
    grants.clear()
    store.reconcile(REPO, str(tmp_path), "master", BASE,
                    rows(("A", TIP_A, "requested"), ("B", TIP_B, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE, BUNDLE))
    merge_train.run_train(store, train["id"], str(tmp_path / "s2"), command=["tool"],
                          tool_runner=lambda *a, **k: SimpleNamespace(
                              returncode=0, stdout=line(1, "r1", "t1", 0), stderr=""),
                          acquire=acquire, ensure=lambda *a: True, timeout=5400)
    assert grants[0]["wait"] == 5400  # unset: the tool's bound, as before


def test_the_clock_hands_its_settings_to_the_runner(store, tmp_path):
    """The wiring itself, not just the parser: a settings value that never
    reaches the runner's argv is a green config test over a broken default
    (s7431 review)."""
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested")))
    spawned = []

    def spawn(argv, env):
        spawned.append(list(argv))
        return SimpleNamespace(pid=4242)

    clock = clock_mod.Clock(manager=None, store=store, spawn=spawn, scratch=tmp_path / "s")
    settings = {"enabled": True, "length": 3, "target": "master",
                "timeout": 5400.0, "window_wait": 1800.0, "workers": 2}
    train = clock.pick(store, settings)
    assert train is not None
    asyncio.run(clock.launch(store, train, tmp_path / "s", settings))
    argv = spawned[0]
    assert argv[argv.index("--timeout") + 1] == "5400.0"
    assert argv[argv.index("--window-wait") + 1] == "1800.0"
    assert argv[argv.index("--workers") + 1] == "2"
def test_a_receipt_for_a_tool_that_never_ran_has_no_tool_seconds(store, tmp_path):
    """The wait before a grant is not a measurement (s7431 review): a run that
    never reached the tool records wait/duration and tool_seconds=None."""
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))

    def refuse(cls, **kw):
        raise test_window.WindowUnavailable("busy")

    receipt = merge_train.run_train(store, train["id"], str(tmp_path), acquire=refuse,
                                    ensure=lambda *a: True,
                                    tool_runner=lambda *a, **k: pytest.fail("tool ran"))
    assert receipt["tool_ran"] is False and receipt["tool_seconds"] is None
    assert receipt["wait_seconds"] >= 0 and receipt["duration_seconds"] >= 0


# --- concurrency between repositories (claunch-pe24z) ----------------------

def _other_repo(store, tmp_path, other="/other/repo/.git"):
    for repo in (REPO, other):
        store.reconcile(repo, str(tmp_path / "c"), "master", BASE,
                        rows(("A", TIP_A, "requested")))
    return other


def _clock_settings(**extra):
    settings = {"enabled": True, "length": 3, "target": "master",
                "timeout": 1.0, "window_wait": 1.0, "workers": 1}
    settings.update(extra)
    return settings


def test_config_carries_the_concurrency_with_one_as_the_default():
    assert clock_mod.config({})["concurrent"] == 1
    assert clock_mod.config({"merge_train_concurrent": 3})["concurrent"] == 3
    # nobody can use values outside the cap; the default keeps today's behaviour
    assert clock_mod.config({"merge_train_concurrent": 0})["concurrent"] == 1
    assert clock_mod.config({"merge_train_concurrent": -2})["concurrent"] == 1
    assert clock_mod.config({"merge_train_concurrent": 99})["concurrent"] == \
        clock_mod.CONCURRENT_MAX
    for bad in ("soon", float("inf"), float("nan")):
        assert clock_mod.config({"merge_train_concurrent": bad})["concurrent"] == 1, bad


def test_the_store_default_is_one_train_at_a_time():
    from claude_launcher import store as cfg_store

    assert cfg_store.DAEMON_DEFAULTS["merge_train_concurrent"] == 1


def test_the_clock_fills_the_free_slots_one_train_per_repository(store, tmp_path):
    other = _other_repo(store, tmp_path)
    spawned = []

    def spawn(argv, env):
        spawned.append(list(argv))
        return SimpleNamespace(pid=4242)

    clock = clock_mod.Clock(manager=None, store=store, spawn=spawn, scratch=tmp_path / "s")
    asyncio.run(clock.start_trains(store, _clock_settings(concurrent=2), tmp_path / "s"))
    assert len(spawned) == 2
    assert {t["repo"] for t in store.running()} == {REPO, other}


def test_the_clock_starts_no_more_than_the_cap(store, tmp_path):
    other = _other_repo(store, tmp_path)
    spawned = []

    def spawn(argv, env):
        spawned.append(list(argv))
        return SimpleNamespace(pid=4242)

    clock = clock_mod.Clock(manager=None, store=store, spawn=spawn, scratch=tmp_path / "s")
    asyncio.run(clock.start_trains(store, _clock_settings(concurrent=1), tmp_path / "s"))
    assert len(spawned) == 1
    assert [t["repo"] for t in store.running()] == [REPO]


def test_a_repository_with_a_running_train_is_not_picked_again(store, tmp_path):
    other = _other_repo(store, tmp_path)
    store.begin(REPO, BASE, store.next_members(REPO, BASE))
    clock = clock_mod.Clock(manager=None, store=store, scratch=tmp_path / "s")
    picked = clock.pick(store, _clock_settings(concurrent=2))
    assert picked is not None and picked["repo"] == other


def test_the_clock_does_not_wait_for_another_train(store, tmp_path):
    """The deadlock property (claunch-pe24z): a slot that is not free is not
    waited for. With the cap reached, ``pick`` answers None and the tick ends --
    no edge points at another train's completion."""
    _other_repo(store, tmp_path)
    store.begin(REPO, BASE, store.next_members(REPO, BASE))
    spawned = []

    def spawn(argv, env):
        spawned.append(list(argv))
        return SimpleNamespace(pid=4242)

    clock = clock_mod.Clock(manager=None, store=store, spawn=spawn, scratch=tmp_path / "s")
    settings = _clock_settings(concurrent=1)
    assert clock.pick(store, settings) is None
    asyncio.run(clock.start_trains(store, settings, tmp_path / "s"))
    assert spawned == [] and len(store.running()) == 1


def test_the_grant_is_released_before_the_receipt_is_recorded(store, tmp_path):
    """The other half of the deadlock property (claunch-pe24z): the window grant
    is not held while the result is written, so two trains cannot wait on each
    other's lock."""
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    grant = FakeGrant()
    seen = []
    real_finish = store.finish

    def finish(tid, code, output, receipt=None, detail="", now=None):
        seen.append(grant.released)
        return real_finish(tid, code, output, receipt=receipt, detail=detail, now=now)

    store.finish = finish
    merge_train.run_train(store, train["id"], str(tmp_path / "s"), command=["tool"],
                          tool_runner=lambda *a, **k: SimpleNamespace(
                              returncode=0, stdout=line(1, "r1", "t1", 0), stderr=""),
                          acquire=lambda cls, **kw: grant, ensure=lambda *a: True)
    assert seen == [True]


def test_the_receipt_says_how_many_trains_measured_at_once(store, tmp_path):
    other = _other_repo(store, tmp_path)
    store.begin(other, BASE, store.next_members(other, BASE))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    receipt = merge_train.run_train(store, train["id"], str(tmp_path / "s"), command=["tool"],
                                    tool_runner=lambda *a, **k: SimpleNamespace(
                                        returncode=0, stdout=line(1, "r1", "t1", 0), stderr=""),
                                    acquire=lambda cls, **kw: FakeGrant(),
                                    ensure=lambda *a: True)
    assert receipt["concurrent"] == 2


# --- per-prefix window requests (claunch-i5bqz.19.1) ------------------------

def _checkout_with_window_env(tmp_path, *, names=True):
    src = tmp_path / "src" / "claude_launcher"
    src.mkdir(parents=True)
    body = ("CLAUNCH_WINDOW_PRIORITY CLAUNCH_WINDOW_WAIT CLAUNCH_WINDOW_MAX_WORKERS\n"
            if names else "# an older window\n")
    (src / "test_window.py").write_text(body, encoding="utf-8")
    return tmp_path


def test_run_train_asks_no_grant_when_the_checkout_reads_request_defaults(store, tmp_path):
    """Each prefix queues its own window request: the train sets the request
    defaults in the tool's env and holds no grant, so a prefix can be lent."""
    _checkout_with_window_env(tmp_path)
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested"),
                                                              ("B", TIP_B, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE, BUNDLE))
    calls = []

    def runner(argv, **kw):
        calls.append((argv, kw))
        return SimpleNamespace(returncode=0, stdout="\n".join(
            ["train-window: 1 worker:w1 excluded 2", line(1, "r1", "t1", 0),
             "train-window: 2 local excluded 0", line(2, "r2", "t2", 0)]), stderr="")

    receipt = merge_train.run_train(
        store, train["id"], str(tmp_path / "s"), command=["tool"], tool_runner=runner,
        acquire=lambda *a, **k: pytest.fail("a train-wide grant was taken"),
        ensure=lambda *a: True, timeout=100, window_wait=30)
    assert len(calls) == 1
    env = calls[0][1]["env"]
    assert env[test_window.WINDOW_PRIORITY_ENV] == "-1"
    assert env[test_window.WINDOW_WAIT_ENV] == "30"
    assert env[test_window.WINDOW_MAX_WORKERS_ENV] == "1"
    assert env[test_window.WINDOW_REQUESTED_BY_ENV] == merge_train.PRINCIPAL
    assert test_window.WINDOW_GRANT_ENV not in env
    # the tool may wait the window once per prefix on top of its own time
    assert calls[0][1]["timeout"] == 100 + 30 * 2
    assert receipt["grants"]["mode"] == "per-prefix" and "grant" not in receipt
    # where each prefix ran, and how many known failures its judge excluded
    assert receipt["grants"]["prefixes"] == [
        {"n": 1, "where": "worker:w1", "excluded": 2},
        {"n": 2, "where": "local", "excluded": 0}]
    assert receipt["exit"] == 0


def test_run_train_keeps_the_train_wide_grant_for_an_older_checkout(store, tmp_path):
    _checkout_with_window_env(tmp_path, names=False)
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE, BUNDLE))
    receipt = merge_train.run_train(
        store, train["id"], str(tmp_path / "s"), command=["tool"],
        tool_runner=lambda argv, **kw: SimpleNamespace(
            returncode=0, stdout=line(1, "r1", "t1", 0), stderr=""),
        acquire=lambda cls, **kw: FakeGrant(), ensure=lambda *a: True)
    assert receipt["grant"]["id"] == "g1" and receipt["grants"]["mode"] == "train-wide"
