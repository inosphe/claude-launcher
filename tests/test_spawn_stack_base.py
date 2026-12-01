"""A spawned checkout starts on its parent's branch, and the tree record says so
(claunch-lf9ks).

The tree record only carries ``base_branch`` when the spawn caller named a
start (claunch-fnu6g A), and the landing rule reads that record to pick a
target (claunch-fnu6g.7 D8). A worker spawning a child that belongs on its own
branch therefore has to spell ``rebase_onto`` by hand, and a caller that
forgets leaves a tree the rule cannot read.

``spawn.stack_base`` is that decision in one place, and these tests pin the
four answers it can give:

* (a) a parent working in its own linked worktree on its own branch — the
  child's branch is cut from it and ``base_branch`` names it.
* (b) nothing to derive — a parent in the main checkout, on the trunk, or
  detached leaves the previous behaviour exactly as it was: a branch cut from
  the trunk, no ``base_branch`` recorded.
* (c) a main checkout off the trunk never becomes a base (the leak
  claunch-spawn-base-head-3jjn names).
* the branch *name* is not evidence: a parent on ``s7435-y-slug`` is stacked
  the same as one on ``<parent>-work`` (claunch-lf9ks rework).
* an explicit request, or an ``independent`` relation, still wins.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from claude_launcher import spawn


def _git(path: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "--allow-empty", "-m", "init")
    return repo


def _on_branch(repo: Path, name: str, branch: str) -> Path:
    """A linked worktree of ``repo`` checked out on ``branch``."""
    path = repo / ".claude" / "worktrees" / name
    _git(repo, "worktree", "add", "-q", "-b", branch, str(path))
    return path


def _spawn(parent_cwd: Path, *, parent: str = "p", worktree: str = "kid",
           request: dict | None = None) -> dict:
    child = {"cwd": str(parent_cwd), "worktree": worktree}
    return spawn.make_worktree(child, request or {}, parent=parent, name=worktree)


# --------------------------------------------------------------------------- #
# (a) the parent's own branch is the start, and the record names it
# --------------------------------------------------------------------------- #
def test_a_child_of_a_worker_starts_on_its_branch(home, tmp_path):
    """A worker in its own worktree spawns a child: the child's branch is cut
    from the worker's branch, not from the trunk, and ``base_branch`` names
    it so the landing rule can read where the work belongs."""
    repo = _repo(tmp_path)
    parent_tree = _on_branch(repo, "p-work", "p-work")
    parent_head = _git(parent_tree, "rev-parse", "HEAD")

    child = _spawn(parent_tree)

    assert child["location"]["base_branch"] == "p-work"
    assert child["location"]["base_commit"] == parent_head
    assert _git(Path(child["cwd"]), "rev-parse", "HEAD") == parent_head
    assert _git(Path(child["cwd"]), "rev-parse", "--abbrev-ref", "HEAD") == "kid"


def test_the_stack_branch_of_a_parent_is_a_base_too(home, tmp_path):
    """``<parent>-stack`` is a branch named after the parent, so a child cut
    on a session stack does not have to spell it out either."""
    repo = _repo(tmp_path)
    parent_tree = _on_branch(repo, "p-live", "p-live")
    _git(repo, "branch", "p-stack", _git(parent_tree, "rev-parse", "HEAD"))

    child = _spawn(parent_tree)

    assert child["location"]["base_branch"] == "p-live"


# --------------------------------------------------------------------------- #
# (b) nothing to derive -- the previous behaviour, unchanged
# --------------------------------------------------------------------------- #
def test_a_parent_in_the_main_checkout_records_no_base(home, tmp_path):
    """The previous rule: a spawn from the main checkout is cut as before and
    the record carries no ``base_branch``. Pinned because the landing rule
    must keep reading such a tree by the old rule."""
    repo = _repo(tmp_path)

    child = _spawn(repo)

    assert "base_branch" not in child["location"]
    assert child["location"]["base_commit"] == _git(repo, "rev-parse", "master")


def test_a_branch_not_named_after_the_parent_is_still_the_base(home, tmp_path):
    """The stack is the checkout, not the spelling (claunch-lf9ks rework).

    A person may have checked the session out on a name that says nothing
    about the session (``s7435-y-slug``, a hotfix branch, a partner's name).
    The decision reads the three facts — linked worktree, not the trunk,
    stacked relation — and never the branch name, so this branch is the base.
    Pinned because an earlier version of the rule matched the session prefix
    and would have recorded no base here."""
    repo = _repo(tmp_path)
    parent_tree = _on_branch(repo, "p-odd", "s7435-y-slug")

    child = _spawn(parent_tree)

    assert child["location"]["base_branch"] == "s7435-y-slug"


def test_a_parent_working_on_the_trunk_records_no_base(home, tmp_path):
    """A linked worktree sitting on ``master`` is working where everyone
    works: there is no stack under it, so nothing is claimed."""
    repo = _repo(tmp_path)
    # The main checkout lets go of master so a linked one can hold it.
    _git(repo, "switch", "-q", "-c", "elsewhere")
    parent_tree = repo / ".claude" / "worktrees" / "p-trunk"
    _git(repo, "worktree", "add", "-q", str(parent_tree), "master")

    child = _spawn(parent_tree)

    assert "base_branch" not in child["location"]


def test_a_detached_parent_records_no_base(home, tmp_path):
    repo = _repo(tmp_path)
    parent_tree = _on_branch(repo, "p-detached", "p-gone")
    _git(parent_tree, "switch", "-q", "--detach")

    child = _spawn(parent_tree)

    assert "base_branch" not in child["location"]


# --------------------------------------------------------------------------- #
# (c) the main checkout's HEAD never leaks, in either shape
# --------------------------------------------------------------------------- #
def test_a_main_checkout_off_the_trunk_does_not_become_a_base(home, tmp_path):
    """claunch-spawn-base-head-3jjn's shape: the main checkout sits on a
    feature branch. Its HEAD is a checkout state, not the parent's branch, so
    it must not be recorded as the child's base -- and it must not be claimed
    for a child's branch either."""
    repo = _repo(tmp_path)
    _git(repo, "switch", "-q", "-c", "p-main-letter")

    child = _spawn(repo)

    assert "base_branch" not in child["location"]


def test_the_start_is_read_in_the_repository_the_child_is_cut_in(home, tmp_path):
    """A child sent to another workspace is cut in that workspace's repository,
    so the branch that counts is the parent's there -- not a name that only
    exists in the checkout the parent came from."""
    other = _repo(tmp_path / "two")
    parent_tree = _on_branch(other, "p-elsewhere", "p-elsewhere")

    child = _spawn(parent_tree)

    assert child["location"]["base_branch"] == "p-elsewhere"
    assert _git(Path(child["cwd"]), "rev-parse", "HEAD") == _git(
        parent_tree, "rev-parse", "HEAD")


# --------------------------------------------------------------------------- #
# what the caller says still wins
# --------------------------------------------------------------------------- #
def test_an_explicit_start_wins_over_the_derived_one(home, tmp_path):
    repo = _repo(tmp_path)
    parent_tree = _on_branch(repo, "p-work", "p-work")
    _git(repo, "branch", "release", _git(repo, "rev-parse", "master"))

    child = _spawn(parent_tree, request={"rebase_onto": "release"})

    assert child["location"]["base_branch"] == "release"
    assert _git(Path(child["cwd"]), "rev-parse", "HEAD") == _git(
        repo, "rev-parse", "release")


def test_an_independent_child_is_not_stacked(home, tmp_path):
    """An independent child lands on the trunk through the leader's queue, so
    starting it on its parent's branch would send its landing elsewhere."""
    repo = _repo(tmp_path)
    parent_tree = _on_branch(repo, "p-work", "p-work")

    child = _spawn(parent_tree, request={"cflow_inputs": {"relation": "independent"}})

    assert "base_branch" not in child["location"]


def test_a_request_without_cflow_inputs_is_stacked(home, tmp_path):
    """Absent inputs mean the workflow default (stacked), which is what the
    decision fills -- the same wiring both connector shapes go through."""
    repo = _repo(tmp_path)
    parent_tree = _on_branch(repo, "p-work", "p-work")

    child = _spawn(parent_tree, request={"cflow_inputs": None})

    assert child["location"]["base_branch"] == "p-work"


# --------------------------------------------------------------------------- #
# the record is what the landing rule reads, not just a field on a dict
# --------------------------------------------------------------------------- #
def test_the_derived_base_is_what_the_landing_gate_reads(home, tmp_path):
    """The daemon writes the location's values into the tree record verbatim
    (``Manager._record_location``), and the landing rule reads that record.
    This is that chain, without a live daemon."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    import landing_target as gate  # noqa: E402

    from claude_launcher.daemon import tree_access

    repo = _repo(tmp_path)
    parent_tree = _on_branch(repo, "p-work", "p-work")
    child = _spawn(parent_tree)
    loc = child["location"]
    tree_access.record_owner(loc["path"], "kid", source=loc["source"],
                             base_branch=loc["base_branch"],
                             base_commit=loc["base_commit"])

    record, why = gate.base_record(loc["path"])

    assert why == "" and record["recorded"] is True
    assert record["branch"] == "p-work"
    assert record["commit"] == _git(parent_tree, "rev-parse", "HEAD")
