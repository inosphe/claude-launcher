"""A spawned checkout starts on its parent's branch, and the tree record says so
(claunch-lf9ks).

The tree record only carries ``base_branch`` when the spawn caller named a
start (claunch-fnu6g A), and the landing rule reads that record to pick a
target (claunch-fnu6g.7 D8). A worker spawning a child that belongs on its own
branch therefore has to spell ``rebase_onto`` by hand, and a caller that
forgets leaves a tree the rule cannot read.

``spawn.stack_base`` is that decision in one place, and these tests pin the
four answers it can give:

* (a) a parent working in its own linked worktree on its own branch, and the
  request saying ``relation: stacked`` — the child's branch is cut from it and
  ``base_branch`` names it.
* (b) nothing to derive — a parent in the main checkout, on the trunk, or
  detached leaves the previous behaviour exactly as it was: a branch cut from
  the trunk, no ``base_branch`` recorded.
* (c) a main checkout off the trunk never becomes a base (the leak
  claunch-spawn-base-head-3jjn names).
* the branch *name* is not evidence: a parent on ``s7435-y-slug`` is stacked
  the same as one on ``<parent>-work`` (claunch-lf9ks rework).
* an explicit request or an ``independent`` relation still wins, and an empty
  relation is no longer stacked (claunch-7l7z7): the run decides it at goal
  setting, and the default judgment there is independent — a landing on the
  trunk through the leader's queue.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from claude_launcher import spawn

#: The one way a caller asks for a stacked checkout (claunch-7l7z7).
_STACKED = {"cflow_inputs": {"relation": "stacked"}}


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


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    done = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", ancestor, descendant],
        capture_output=True, text=True,
    )
    return done.returncode == 0


def _spawn(parent_cwd: Path, *, parent: str = "p", worktree: str = "kid",
           request: dict | None = None, parent_checkout: Path | None = None) -> dict:
    child = {"cwd": str(parent_cwd), "worktree": worktree}
    return spawn.make_worktree(
        child, request or {}, parent=parent, name=worktree,
        parent_cwd=str(parent_checkout) if parent_checkout is not None else "",
    )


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

    child = _spawn(parent_tree, request=_STACKED)

    assert child["location"]["base_branch"] == "p-work"
    assert child["location"]["base_commit"] == parent_head
    assert _git(Path(child["cwd"]), "rev-parse", "HEAD") == parent_head
    assert _git(Path(child["cwd"]), "rev-parse", "--abbrev-ref", "HEAD") == "kid"


def test_a_parent_branch_cut_from_another_branch_is_the_start(home, tmp_path):
    """claunch-lf9ks.4: the parent's own branch is itself stacked on another
    branch — ``p-base`` holds a commit the trunk does not have. The child
    must begin where the parent works, so it carries that commit; a branch
    cut from the trunk would not. Measured on the child's HEAD rather than on
    the record alone, because the record is derived from the same start."""
    repo = _repo(tmp_path)
    _git(repo, "switch", "-q", "-c", "p-base")
    (repo / "base.txt").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "base.txt")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "-m", "work only p-base has")
    base_tip = _git(repo, "rev-parse", "HEAD")
    parent_tree = _on_branch(repo, "p-live", "p-live")
    _git(repo, "switch", "-q", "master")

    child = _spawn(parent_tree, request=_STACKED)

    assert child["location"]["base_branch"] == "p-live"
    child_head = _git(Path(child["cwd"]), "rev-parse", "HEAD")
    assert child_head == _git(parent_tree, "rev-parse", "HEAD")
    assert _is_ancestor(repo, base_tip, child_head)
    # The measure is worth something only while the alternative differs.
    assert not _is_ancestor(repo, base_tip, "master")


# --------------------------------------------------------------------------- #
# (b) nothing to derive -- the previous behaviour, unchanged
# --------------------------------------------------------------------------- #
def test_a_parent_in_the_main_checkout_records_no_base(home, tmp_path):
    """The previous rule: a spawn from the main checkout is cut as before and
    the record carries no ``base_branch``. Pinned because the landing rule
    must keep reading such a tree by the old rule."""
    repo = _repo(tmp_path)

    child = _spawn(repo, request=_STACKED)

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

    child = _spawn(parent_tree, request=_STACKED)

    assert child["location"]["base_branch"] == "s7435-y-slug"


def test_a_parent_working_on_the_trunk_records_no_base(home, tmp_path):
    """A linked worktree sitting on ``master`` is working where everyone
    works: there is no stack under it, so nothing is claimed."""
    repo = _repo(tmp_path)
    # The main checkout lets go of master so a linked one can hold it.
    _git(repo, "switch", "-q", "-c", "elsewhere")
    parent_tree = repo / ".claude" / "worktrees" / "p-trunk"
    _git(repo, "worktree", "add", "-q", str(parent_tree), "master")

    child = _spawn(parent_tree, request=_STACKED)

    assert "base_branch" not in child["location"]


def test_a_detached_parent_records_no_base(home, tmp_path):
    repo = _repo(tmp_path)
    parent_tree = _on_branch(repo, "p-detached", "p-gone")
    _git(parent_tree, "switch", "-q", "--detach")

    child = _spawn(parent_tree, request=_STACKED)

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

    child = _spawn(repo, request=_STACKED)

    assert "base_branch" not in child["location"]


def test_the_start_is_read_in_the_repository_the_child_is_cut_in(home, tmp_path):
    """The derived branch has to be usable where the child is cut: the
    existence check runs in the arrival repository, so a branch that only
    lived in the parent's checkout is not claimed by name alone."""
    other = _repo(tmp_path / "two")
    parent_tree = _on_branch(other, "p-elsewhere", "p-elsewhere")

    child = _spawn(parent_tree, request=_STACKED)

    assert child["location"]["base_branch"] == "p-elsewhere"
    assert _git(Path(child["cwd"]), "rev-parse", "HEAD") == _git(
        parent_tree, "rev-parse", "HEAD")


# --------------------------------------------------------------------------- #
# (d) the parent's checkout decides, not the directory the child lands in
# (claunch-lf9ks.5)
# --------------------------------------------------------------------------- #
def test_an_arrival_worktree_branch_is_not_the_parents_base(home, tmp_path):
    """A child sent to another workspace arrives with that workspace's
    checkout on the branch that workspace happened to be working on. That
    branch is not the parent's line of work, so it must not become the
    child's base — the parent's own branch does."""
    repo = _repo(tmp_path)
    parent_tree = _on_branch(repo, "p-work", "p-work")
    arrival = _on_branch(repo, "where-the-child-lands", "b-arrival")

    child = _spawn(arrival, request=_STACKED, parent_checkout=parent_tree)

    assert child["location"]["base_branch"] == "p-work"
    assert child["location"]["base_branch"] != "b-arrival"
    assert _git(Path(child["cwd"]), "rev-parse", "HEAD") == _git(
        parent_tree, "rev-parse", "HEAD")


def test_an_arrival_branch_without_the_parents_branch_claims_nothing(home, tmp_path):
    """When the arrival repository does not have the parent's branch at all,
    there is nothing to start from: the record carries no base, and the
    arrival checkout's branch is not recorded in its place."""
    parent_repo = _repo(tmp_path / "one")
    parent_tree = _on_branch(parent_repo, "p-work", "p-work")
    arrival_repo = _repo(tmp_path / "two")
    arrival = _on_branch(arrival_repo, "where-the-child-lands", "b-arrival")

    child = _spawn(arrival, request=_STACKED, parent_checkout=parent_tree)

    assert "base_branch" not in child["location"]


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


def test_a_request_without_cflow_inputs_is_not_stacked(home, tmp_path):
    """A spawn that names no relation gets no base (claunch-7l7z7).

    An empty relation belongs to the run: goal setting reads it and writes the
    judgment once, and the default judgment there is independent — a landing
    on the trunk through the leader's queue. A checkout cut from the parent's
    branch would record a base the landing rule reads first, so the run would
    land on a target it never chose. The previous contract read absence as the
    workflow default, stacked; removing that default is what this pins."""
    repo = _repo(tmp_path)
    parent_tree = _on_branch(repo, "p-work", "p-work")

    child = _spawn(parent_tree, request={"cflow_inputs": None})

    assert "base_branch" not in child["location"]


def test_an_empty_relation_is_not_stacked(home, tmp_path):
    """The same reading when the key is present and empty — the shape a
    spawner that passes the start input through without a value sends."""
    repo = _repo(tmp_path)
    parent_tree = _on_branch(repo, "p-work", "p-work")

    child = _spawn(parent_tree, request={"cflow_inputs": {"relation": ""}})

    assert "base_branch" not in child["location"]


def test_an_explicitly_stacked_child_is_stacked(home, tmp_path):
    """The other half of the contract: only a caller that says the child
    belongs on its branch derives a base, and that is what it gets."""
    repo = _repo(tmp_path)
    parent_tree = _on_branch(repo, "p-work", "p-work")

    child = _spawn(parent_tree, request=_STACKED)

    assert child["location"]["base_branch"] == "p-work"


def test_an_empty_relation_leaves_the_landing_rule_on_the_trunk(home, tmp_path):
    """Why the empty value must record no base: remote-setup reads the tree
    record first and the relation second. With no base recorded, an
    independent run's landing base is the trunk (master), not the parent's
    branch — the combination the review asked to pin."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    import landing_target as gate  # noqa: E402

    from claude_launcher.daemon import tree_access

    repo = _repo(tmp_path)
    parent_tree = _on_branch(repo, "p-work", "p-work")
    child = _spawn(parent_tree)
    loc = child["location"]
    tree_access.record_owner(loc["path"], "kid", source=loc["source"],
                             base_branch=loc.get("base_branch") or "",
                             base_commit=loc["base_commit"])

    record, why = gate.base_record(loc["path"])

    assert why == "" and record["recorded"] is False
    assert record["branch"] is None
    assert "names no base branch" in record["why"]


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
    child = _spawn(parent_tree, request=_STACKED)
    loc = child["location"]
    tree_access.record_owner(loc["path"], "kid", source=loc["source"],
                             base_branch=loc["base_branch"],
                             base_commit=loc["base_commit"])

    record, why = gate.base_record(loc["path"])

    assert why == "" and record["recorded"] is True
    assert record["branch"] == "p-work"
    assert record["commit"] == _git(parent_tree, "rev-parse", "HEAD")


# --------------------------------------------------------------------------- #
# (e) a checkout that was not cut keeps no base in its record
# (claunch-lf9ks.1.1)
# --------------------------------------------------------------------------- #
def test_a_reused_checkout_records_no_base(home, tmp_path):
    """A spawn that names an existing checkout reuses it: ``worktree.create``
    keeps the branch it has and ``cut_from`` is never applied, so the derived
    start is not the basis of anything and the record must not carry it.

    Pinned by the value the landing rule reads: a phantom ``base_branch``
    here sends D8 to a branch this tree was not cut from."""
    repo = _repo(tmp_path)
    parent_tree = _on_branch(repo, "p-work", "p-work")
    existing = _on_branch(repo, "already", "already-own")

    child = _spawn(parent_tree, request=_STACKED, worktree="already")

    assert child["cwd"] == str(existing)
    assert _git(existing, "rev-parse", "--abbrev-ref", "HEAD") == "already-own"
    assert "base_branch" not in child["location"]


def test_a_pre_existing_branch_is_not_cut_from_the_derived_start(home, tmp_path):
    """The other reuse shape: the checkout is new but the branch of that name
    already exists, so git checks it out as it stands and ignores the start.
    Nothing was cut, so nothing is recorded."""
    repo = _repo(tmp_path)
    parent_tree = _on_branch(repo, "p-work", "p-work")
    _git(repo, "branch", "kid-old", _git(repo, "rev-parse", "master"))

    child = _spawn(parent_tree, request=_STACKED, worktree="kid-old")

    assert _git(Path(child["cwd"]), "rev-parse", "--abbrev-ref", "HEAD") == "kid-old"
    assert "base_branch" not in child["location"]


def test_a_reused_checkout_leaves_the_landing_gate_with_no_base(home, tmp_path):
    """The record is what the landing gate reads (D8). A reused checkout's
    record carries no base branch, so the gate keeps the previous rule for it
    instead of being sent to the branch the parent happened to be on."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    import landing_target as gate  # noqa: E402

    from claude_launcher.daemon import tree_access

    repo = _repo(tmp_path)
    parent_tree = _on_branch(repo, "p-work", "p-work")
    _on_branch(repo, "already", "already-own")
    child = _spawn(parent_tree, request=_STACKED, worktree="already")
    loc = child["location"]
    tree_access.record_owner(loc["path"], "kid", source=loc["source"],
                             base_branch=loc.get("base_branch") or "",
                             base_commit=loc["base_commit"])

    record, why = gate.base_record(loc["path"])

    assert why == "" and record["recorded"] is False
    assert record["branch"] is None
    assert "names no base branch" in record["why"]
