"""tools/preview_land.py: the preview merge merge_ready reads, as one command.

D1 a green measurement leaves refs/claunch/preview/<branch> on a merge whose
   parents are the candidate's tip and --base, and no worktree is left
D2 a failed measurement or a conflict leaves no ref and no worktree
D4 several --branch are measured once and each gets its own two-parent ref; a
   red bundle falls back to one by one, a conflicting candidate is left out
D5 --only reaches changed_tests.py --only
D6 --worktree merges the uncommitted working tree (untracked files included)
   onto --base, measures it, prints the landing tree and writes no ref; the
   tree is the one merge-tree writes once the same content is committed
D3 a preview made before another change landed on other paths is accepted by
   merge_ready --allow-target-advance after the target moved
"""

from __future__ import annotations

import shlex
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PREVIEW = ROOT / "tools" / "preview_land.py"
READY = ROOT / "tools" / "merge_ready.py"


def git(repo, *args):
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def commit(repo, name, text, message):
    (repo / name).write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", message)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "master")
    git(r, "config", "user.name", "t")
    git(r, "config", "user.email", "t@example.invalid")
    commit(r, "base.txt", "base\n", "base")
    for name in ("a", "b"):
        git(r, "switch", "-q", "-c", name, "master")
        commit(r, f"{name}.txt", f"{name}\n", name)
        git(r, "switch", "-q", "master")
    return r


# `true` / `false` are not on every host's PATH (the sweep's Windows process has none).
PASS = shlex.join([Path(sys.executable).as_posix(), "-c", "pass"])
FAIL = shlex.join([Path(sys.executable).as_posix(), "-c", "raise SystemExit(1)"])


def run_preview(repo, scratch, branch, measure=PASS, base="master"):
    return subprocess.run(
        [sys.executable, str(PREVIEW), "--repo", str(repo), "--branch", branch, "--base", base,
         "--scratch", str(scratch), "--measure-cmd", measure],
        capture_output=True, text=True)


def worktrees(repo):
    return [l for l in git(repo, "worktree", "list", "--porcelain").splitlines() if l.startswith("worktree ")]


def test_green_measurement_leaves_a_two_parent_preview_ref(repo, tmp_path):
    done = run_preview(repo, tmp_path / "scratch", "a")
    assert done.returncode == 0, done.stderr
    head = git(repo, "rev-parse", "refs/claunch/preview/a")
    parents = git(repo, "log", "-1", "--format=%P", head).split()
    assert set(parents) == {git(repo, "rev-parse", "master"), git(repo, "rev-parse", "a")}
    assert len(worktrees(repo)) == 1


def test_failed_measurement_and_conflict_leave_no_ref(repo, tmp_path):
    red = run_preview(repo, tmp_path / "scratch", "a", measure=FAIL)
    assert red.returncode == 1
    git(repo, "switch", "-q", "-c", "clash", "master")
    commit(repo, "a.txt", "other\n", "clash")
    git(repo, "switch", "-q", "master")
    commit(repo, "a.txt", "master edit\n", "master edit")
    conflict = run_preview(repo, tmp_path / "scratch", "clash")
    assert conflict.returncode == 3
    for name in ("a", "clash"):
        assert subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet",
                               f"refs/claunch/preview/{name}"], capture_output=True).returncode != 0
    assert len(worktrees(repo)) == 1


def test_older_preview_is_accepted_after_the_target_moves_on_other_paths(repo, tmp_path):
    assert run_preview(repo, tmp_path / "scratch", "b").returncode == 0
    git(repo, "merge", "-q", "--no-ff", "-m", "land a", "a")
    ready = subprocess.run(
        [sys.executable, str(READY), "--repo", str(repo), "--branch", "b", "--allow-target-advance"],
        capture_output=True, text=True)
    assert ready.returncode == 0, ready.stdout + ready.stderr
    without = subprocess.run(
        [sys.executable, str(READY), "--repo", str(repo), "--branch", "b"],
        capture_output=True, text=True)
    assert without.returncode == 1, without.stdout + without.stderr


def run_bundle(repo, scratch, branches, measure=PASS, *extra):
    argv = [sys.executable, str(PREVIEW), "--repo", str(repo), "--base", "master",
            "--scratch", str(scratch), "--measure-cmd", measure, *extra]
    for b in branches:
        argv += ["--branch", b]
    return subprocess.run(argv, capture_output=True, text=True)


def counting(tmp_path, body=""):
    """A measure command that logs each run, optionally failing on ``body``."""
    log = tmp_path / "runs.log"
    code = f"open({str(log)!r}, 'a').write('x'); " + (body or "pass")
    return log, shlex.join([Path(sys.executable).as_posix(), "-c", code])


def test_a_bundle_is_measured_once_and_each_candidate_gets_its_own_ref(repo, tmp_path):
    log, measure = counting(tmp_path)
    done = run_bundle(repo, tmp_path / "scratch", ["a", "b"], measure)
    assert done.returncode == 0, done.stdout + done.stderr
    assert log.read_text() == "x", "one measurement for the bundle"
    for name in ("a", "b"):
        head = git(repo, "rev-parse", f"refs/claunch/preview/{name}")
        parents = git(repo, "log", "-1", "--format=%P", head).split()
        assert set(parents) == {git(repo, "rev-parse", "master"), git(repo, "rev-parse", name)}
    assert len(worktrees(repo)) == 1


def test_a_red_bundle_is_measured_one_by_one(repo, tmp_path):
    # red only when both candidates are present together
    log, measure = counting(
        tmp_path, "import os; raise SystemExit(1 if os.path.exists('a.txt') and os.path.exists('b.txt') else 0)")
    done = run_bundle(repo, tmp_path / "scratch", ["a", "b"], measure)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "measuring them one by one" in done.stdout
    assert log.read_text() == "xxx", "the bundle, then each candidate"
    for name in ("a", "b"):
        git(repo, "rev-parse", "--verify", f"refs/claunch/preview/{name}")
    assert len(worktrees(repo)) == 1


def test_a_candidate_that_conflicts_is_left_out_of_the_bundle(repo, tmp_path):
    git(repo, "switch", "-q", "-c", "clash", "master")
    commit(repo, "a.txt", "other\n", "clash with a")
    git(repo, "switch", "-q", "master")
    done = run_bundle(repo, tmp_path / "scratch", ["a", "clash", "b"])
    assert done.returncode == 3, done.stdout + done.stderr
    assert "left out of the bundle" in done.stdout
    git(repo, "rev-parse", "--verify", "refs/claunch/preview/a")
    git(repo, "rev-parse", "--verify", "refs/claunch/preview/b")
    assert subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet",
                           "refs/claunch/preview/clash"], capture_output=True).returncode != 0


def test_preview_ref_with_several_branches_is_refused(repo, tmp_path):
    done = run_bundle(repo, tmp_path / "scratch", ["a", "b"], PASS, "--preview-ref", "refs/x")
    assert done.returncode == 2
    assert "names one ref" in done.stderr


def test_only_is_passed_to_the_changed_tests_gate(tmp_path):
    sys.path.insert(0, str(ROOT / "tools"))
    try:
        import preview_land
    finally:
        sys.path.remove(str(ROOT / "tools"))
    seen = []
    real = subprocess.run
    preview_land.subprocess.run = lambda step, *a, **k: (
        seen.append(step) or subprocess.CompletedProcess(step, 0))
    try:
        assert preview_land._measure("/w", "base", None, None, ["tests/test_x.py", "tests/test_y.py"]) == 0
    finally:
        preview_land.subprocess.run = real
    gate = seen[-1]
    assert gate[gate.index("--only") + 1] == "tests/test_x.py"
    assert gate.count("--only") == 2


def test_the_leader_workflow_names_the_flags_and_the_line_the_tools_print():
    """The canonical text and the tools are one contract (claunch-hu29j): the
    flag the leader is told to pass, and the line it is told to look for."""
    text = (ROOT / "src" / "claude_launcher" / "workflows" / "v2"
            / "improv-leader-v2.yaml").read_text(encoding="utf-8")
    assert "--auto-narrow" in text and "narrow-modules:" in text
    helped = subprocess.run([sys.executable, str(PREVIEW), "--help"], capture_output=True, text=True)
    assert "--auto-narrow" in helped.stdout
    assert "narrow-modules: " in (ROOT / "tools" / "merge_ready.py").read_text(encoding="utf-8")


def run_worktree(repo, scratch, measure=PASS, base="master", *extra):
    return subprocess.run(
        [sys.executable, str(PREVIEW), "--repo", str(repo), "--worktree", "--base", base,
         "--scratch", str(scratch), "--measure-cmd", measure, *extra],
        capture_output=True, text=True)


def test_worktree_measures_the_uncommitted_work_on_the_base_and_writes_no_ref(repo, tmp_path):
    git(repo, "switch", "-q", "a")
    commit(repo, "a.txt", "a edited\n", "a edit")       # not yet on master
    git(repo, "switch", "-q", "master")
    commit(repo, "m.txt", "master moved\n", "master moves")
    git(repo, "switch", "-q", "a")                        # the branch is behind
    (repo / "a.txt").write_text("a uncommitted\n")       # tracked, modified
    (repo / "new.txt").write_text("untracked\n")         # untracked, not ignored
    probe = shlex.join([Path(sys.executable).as_posix(), "-c",
                        "import pathlib,sys; ok = pathlib.Path('m.txt').exists() and "
                        "pathlib.Path('new.txt').exists() and "
                        "pathlib.Path('a.txt').read_text() == 'a uncommitted\\n'; "
                        "sys.exit(0 if ok else 1)"])
    done = run_worktree(repo, tmp_path / "scratch", probe)
    assert done.returncode == 0, done.stdout + done.stderr
    line = next(l for l in done.stdout.splitlines() if l.startswith("landing tree: "))
    measured = line.split()[2]
    assert subprocess.run(["git", "-C", str(repo), "for-each-ref", "refs/claunch/preview"],
                          capture_output=True, text=True).stdout == ""
    assert len(worktrees(repo)) == 1
    # commit exactly the snapshot: the merge the gate computes writes the measured tree
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "the round's commit")
    landing = git(repo, "merge-tree", "--write-tree", "a", "master").splitlines()[0]
    assert landing == measured


def test_worktree_leaves_the_real_index_alone(repo, tmp_path):
    git(repo, "switch", "-q", "a")
    (repo / "new.txt").write_text("untracked\n")
    before = git(repo, "status", "--porcelain")
    assert run_worktree(repo, tmp_path / "scratch").returncode == 0
    assert git(repo, "status", "--porcelain") == before == "?? new.txt"


def test_worktree_conflict_and_failure_are_reported_like_a_branch(repo, tmp_path):
    git(repo, "switch", "-q", "a")
    assert run_worktree(repo, tmp_path / "scratch", FAIL).returncode == 1
    git(repo, "switch", "-q", "master")
    commit(repo, "a.txt", "master edit\n", "master edit")
    git(repo, "switch", "-q", "a")
    (repo / "a.txt").write_text("worktree edit\n")
    assert run_worktree(repo, tmp_path / "scratch").returncode == 3
    assert len(worktrees(repo)) == 1


def test_worktree_refuses_a_branch_or_a_preview_ref(repo, tmp_path):
    done = run_worktree(repo, tmp_path / "scratch", PASS, "master", "--branch", "a")
    assert done.returncode == 2 and "--worktree measures the checkout itself" in done.stderr
