"""The landing target reads the base a worktree was cut from (claunch-fnu6g.7).

Epic ``claunch-fnu6g`` decision D8 put landing rules in the workflow, not in
the worktree layer: A records ``base_branch``/``base_commit`` on every linked
worktree, and this round makes ``improv-worker-v2`` read them. Three answers
are pinned here.

* **recorded and standing** -- the recorded branch is a local ref and the
  recorded commit is an ancestor of it: the run's landing branch is that
  branch, and ``remote-setup`` picks it (``data.landing.base``) unless it is
  the trunk, in which case the previous rule stands.
* **no record** -- a worktree cut without ``rebase_onto``/``branch_from`` has
  no ``base_branch``. The gate's reading does not change, so no round that
  behaved before behaves differently.
* **a record that no longer holds** -- the branch is gone (landed, pruned) or
  it moved off the recorded commit. The gate says *could not tell* (2) and
  names which of the two it is. Before this change such a round read 0 or 1
  from the routing alone; pinning that here keeps the change visible.

The record is the daemon's state, so the gate reads it for the checkout the
daemon *measured*, not the one the gate process stands in -- and an answer
that names no measured checkout is ``2`` rather than a reason to fall back to
the gate's own tree. A record store that cannot be read is ``2`` and never
"no record": the silent default is the guess this evidence exists to stop.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import landing_target as gate  # noqa: E402  (the tools/ entry, as a gate runs it)

import claude_launcher  # noqa: E402  (the tree under test, via PYTHONPATH)
from claude_launcher.daemon import tree_access  # noqa: E402

V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-worker-v2.yaml"


# --------------------------------------------------------------------------- #
# a repository with a trunk, a feature branch and a worktree cut from it
# --------------------------------------------------------------------------- #
def _git(cwd, *args) -> str:
    out = subprocess.run(["git", "-C", str(cwd), *args], check=True,
                         capture_output=True, text=True)
    return out.stdout.strip()


def _commit(cwd, message: str) -> str:
    _git(cwd, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
         "--allow-empty", "-m", message)
    return _git(cwd, "rev-parse", "HEAD")


@pytest.fixture
def tree(tmp_path):
    """``(main, worktree, feature tip, master tip)`` — the worktree is a
    linked worktree cut from ``feature``."""
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q", "-b", "master")
    master = _commit(main, "init")
    _git(main, "switch", "-q", "-c", "feature")
    feature = _commit(main, "feature work")
    _git(main, "switch", "-q", "master")
    work = tmp_path / "work"
    _git(main, "worktree", "add", "-q", "-b", "work", str(work), "feature")
    return main, work, feature, master


def _record(work, *, branch: str, commit: str, owner: str = "w1") -> None:
    rec, outcome = tree_access.record_owner(
        str(work), owner, source=tree_access.SOURCE_SPAWN_WORKTREE,
        base_branch=branch, base_commit=commit)
    assert outcome == "recorded" and rec is not None


def _target(measured: str = "", **over) -> Dict[str, Any]:
    doc = {"owner": "lead1", "holder": {"cwd": "/repo", "run": "main",
                                        "main": True, "version": "v2"},
           "why": "", "passed": [], "refused": [], "undecidable": False,
           "measured": measured}
    doc.update(over)
    return doc


def _nobody(measured: str = "") -> Dict[str, Any]:
    return {"owner": None, "holder": None, "why": "nobody can merge",
            "passed": [], "refused": [], "undecidable": False,
            "measured": measured}


# --------------------------------------------------------------------------- #
# (a) recorded and standing -- this is the new behaviour
# --------------------------------------------------------------------------- #
def test_a_recorded_feature_base_is_read_and_reported(home, tree):
    _main, work, feature, _master = tree
    _record(work, branch="feature", commit=feature)

    record, why = gate.base_record(str(work))

    assert why == ""
    assert record["recorded"] is True
    assert record["branch"] == "feature"
    assert record["commit"] == feature
    assert record["trunk"] is False
    assert record["consistent"] is True


def test_a_recorded_trunk_base_keeps_the_previous_reading(home, tree):
    """A tree cut from master is the ordinary case; its record must not move
    any verdict."""
    _main, work, _feature, master = tree
    _record(work, branch="master", commit=master)

    record, _why = gate.base_record(str(work))
    assert record["trunk"] is True and record["consistent"] is True

    doc = gate.attach_base(_target(str(work)))
    assert gate.verdict(doc) == gate.TARGET


def test_the_answer_is_judged_on_the_base_it_carries(home, tree):
    """The exit code is the routing verdict plus the base's standing: a
    recorded, standing feature base leaves 0/1 exactly as the routing said."""
    _main, work, feature, _master = tree
    _record(work, branch="feature", commit=feature)

    assert gate.verdict(gate.attach_base(_target(str(work)))) == gate.TARGET
    assert gate.verdict(gate.attach_base(_nobody(str(work)))) == gate.NO_TARGET


# --------------------------------------------------------------------------- #
# (b) no record -- the previous rule, unchanged
# --------------------------------------------------------------------------- #
def test_a_worktree_with_no_record_names_no_base(home, tree):
    _main, work, _feature, _master = tree
    assert tree_access.tree_of(str(work)) is None

    record, why = gate.base_record(str(work))

    assert why == "" and record is not None
    assert record["recorded"] is False and record["branch"] is None
    assert gate.verdict(gate.attach_base(_target(str(work)))) == gate.TARGET
    assert gate.verdict(gate.attach_base(_nobody(str(work)))) == gate.NO_TARGET


def test_a_tree_whose_record_names_no_branch_is_no_record(home, tree):
    """``spawn.make_worktree`` only writes ``base_branch`` when it was told
    what to cut from; a plain cut leaves the commit alone. That tree keeps
    the previous rule rather than reading a base nobody stated."""
    _main, work, _feature, _master = tree
    tree_access.record_owner(str(work), "w1", source=tree_access.SOURCE_SPAWN_WORKTREE,
                             base_commit=_git(work, "rev-parse", "HEAD"))

    record, _why = gate.base_record(str(work))
    assert record["recorded"] is False and record["commit"]
    assert "names no base branch" in record["why"]


# --------------------------------------------------------------------------- #
# (c) a record that no longer holds -- 2, with the two faces kept apart
# --------------------------------------------------------------------------- #
def test_a_base_branch_that_is_gone_is_not_an_ancestor_test(home, tree):
    _main, work, feature, _master = tree
    _record(work, branch="ghost-branch", commit=feature)

    record, why = gate.base_record(str(work))

    assert why == "" and record["recorded"] is True
    assert record["consistent"] is False
    assert "not a local ref" in record["why"]


def test_a_branch_that_moved_off_its_base_says_so(home, tree):
    _main, work, feature, _master = tree
    _git(work, "switch", "-q", "-c", "other")
    other = _commit(work, "an unrelated commit")
    _git(work, "switch", "-q", "work")
    _record(work, branch="work", commit=other)

    record, _why = gate.base_record(str(work))

    assert record["consistent"] is False
    assert "not an ancestor" in record["why"]


def test_a_record_that_does_not_hold_is_could_not_tell(home, tree):
    """Pinned against the previous readings: 0 (a target) and 1 (nobody) both
    become 2 once the base cannot be established."""
    _main, work, feature, _master = tree
    _record(work, branch="ghost-branch", commit=feature)

    assert gate.verdict(gate.attach_base(_target(str(work)))) == gate.CANNOT_TELL
    assert gate.verdict(gate.attach_base(_nobody(str(work)))) == gate.CANNOT_TELL


def test_the_stale_line_names_the_branch(home, tree):
    """The routing walk read fine here -- it named a target. The sentence a
    reader gets must name the base as the reason and must not claim the walk
    could not be read (claunch-fnu6g.7 rework)."""
    _main, work, feature, _master = tree
    _record(work, branch="ghost-branch", commit=feature)

    doc = gate.attach_base(_target(str(work)))
    line = gate._render(doc, gate.verdict(doc))
    assert line.startswith("cannot tell: the base record no longer holds")
    assert "the walk could not be read" not in line
    assert "ghost-branch" in line and "no longer holds" in line


# --------------------------------------------------------------------------- #
# a store that cannot be read is not "no record"
# --------------------------------------------------------------------------- #
def test_an_unreadable_store_is_could_not_tell_not_no_record(home, tree):
    _main, work, _feature, _master = tree
    path = tree_access.trees_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")

    record, why = gate.base_record(str(work))

    assert record is None and "not readable JSON" in why
    doc = gate.attach_base(_target(str(work)))
    assert doc["base"] is None and doc["base_error"]
    assert gate.verdict(doc) == gate.CANNOT_TELL
    line = gate._render(doc, gate.verdict(doc))
    assert line.startswith("cannot tell: the tree record could not be read")
    assert "the walk could not be read" not in line
    # said once: the sentence is the reason, the clause beside it is not
    # repeated (peer review, claunch-fnu6g.7)
    assert line.count("could not be read") == 1


def test_a_router_sentence_and_a_base_error_both_stand(home, tree):
    """When the Router has its own sentence the record is evidence *beside*
    it, so both are printed -- the suppression above is only for the case
    where the record is the reason."""
    _main, work, _feature, _master = tree
    path = tree_access.trees_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")

    doc = gate.attach_base(_target(str(work), why="the roster could not be read",
                                   undecidable=True))
    line = gate._render(doc, gate.verdict(doc))

    assert line.startswith("cannot tell: the roster could not be read")
    assert " -- base: cannot tell (" in line


def test_an_answer_without_a_measured_checkout_is_could_not_tell(home, tree):
    """An answer that names no measured checkout is *2*, even though this
    process stands in a tree that has a record: the record of this tree is
    not evidence about the tree the run pushes (claunch-fnu6g.7 rework).

    The tree here carries a non-trunk base on purpose -- reading it would
    not read as "no record", it would install `feature` as the landing
    branch."""
    _main, work, feature, _master = tree
    _record(work, branch="feature", commit=feature)

    doc = gate.attach_base(_target(""))

    assert doc["base"] is None and doc["base_error"]
    assert "no measured checkout" in doc["base_error"]
    assert gate.verdict(doc) == gate.CANNOT_TELL
    assert gate.verdict(gate.attach_base(_nobody(""))) == gate.CANNOT_TELL


def test_the_record_is_read_for_the_measured_checkout(home, tree, tmp_path):
    """The run can land from another worktree than the one the gate stands
    in; the base has to be the record of the tree being pushed, and only
    that one. Both trees carry a record here, naming different branches."""
    main, work, feature, master = tree
    _record(work, branch="feature", commit=feature)
    other = tmp_path / "other"
    _git(main, "worktree", "add", "-q", "-b", "elsewhere", str(other), "master")
    _record(other, branch="elsewhere", commit=master, owner="w2")

    doc = gate.attach_base(_target(str(work)))

    assert doc["base"]["branch"] == "feature" and doc["base"]["consistent"] is True
    assert gate.attach_base(_target(str(other)))["base"]["branch"] == "elsewhere"


# --------------------------------------------------------------------------- #
# the workflow wiring
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def workflow() -> Dict[str, Any]:
    return yaml.safe_load(V2.read_text(encoding="utf-8"))


def _find(tree: Any, key: str, value: Any) -> Any:
    if isinstance(tree, dict):
        if tree.get(key) == value:
            return tree
        for item in tree.values():
            found = _find(item, key, value)
            if found is not None:
                return found
    elif isinstance(tree, list):
        for item in tree:
            found = _find(item, key, value)
            if found is not None:
                return found
    return None


def test_remote_setup_picks_the_recorded_base_first(workflow):
    prompt = workflow["nodes"]["remote-setup"]["prompt"]
    assert "0. 착지 브랜치" in prompt
    assert "base.consistent" in prompt and "base.branch" in prompt
    # the fallback, when the recorded branch is not on the remote
    assert "원격에 없으면" in prompt and "--base" in prompt
    # and the value keeps flowing to the landing record the rest reads
    assert "data.landing.base" in prompt


def test_the_evidence_collects_the_base_and_its_returns_grow(workflow):
    node = workflow["nodes"]["landing-target-evidence"]
    assert "5. 착지 브랜치" in node["prompt"]
    returns = node["returns"]["ok"]
    # additive only: every previous key is still there, with the same type
    assert returns["why"] == "str" and returns["members"] == "str"
    assert returns["relation"] == "str?" and returns["owner"] == "str?"
    assert returns["base"] == "str?"


def test_the_evidence_checks_the_base_against_the_runs_own_landing_base(workflow):
    prompt = workflow["nodes"]["landing-target-evidence"]["prompt"]
    assert "data.landing.base" in prompt
    assert "consistent" in prompt


def test_the_question_shows_the_landing_branch(workflow):
    proc = workflow["procedures"]["landing-target-gate"]
    choice = _find(proc["body"], "id", "landing-target-choice")
    assert choice is not None
    with_ = _find(choice, "call", "ask-user")
    assert with_ is not None
    assert "base" in with_["with"]["topic"]
    assert "consistent" in with_["with"]["topic"]
