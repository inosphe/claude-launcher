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
D7 --train measures the cumulative prefixes in order, leaves
   refs/claunch/train/<base>/<n> for each green one, stops at the first red or
   conflicting prefix, and owns its base's namespace (claunch-ary2g.1.1)
D8 merge_ready takes a train prefix as the candidate's preview once the
   prefixes below it have landed, and not when the target moved past it
D9 --expect-base (the base a merge_ready verdict was judged on): a moved base
   whose merge now conflicts stops with exit 4 before a worktree is built; a
   moved base with a clean merge continues on the current base and prints both
   bases; an unchanged base changes nothing (claunch-az237.32)
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from types import SimpleNamespace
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


def _shell(argv):
    """``argv`` as a command line for the shell the tool hands it to.

    preview_land runs ``--measure-cmd`` with ``shell=True``: ``/bin/sh`` on
    POSIX, ``cmd.exe`` on Windows. cmd does not read POSIX single quotes, so
    ``shlex.join`` split ``-c 'open(...)'`` into words there and Python saw a
    stray ``'`` (SyntaxError, exit 1 for every measurement).
    """
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


# `true` / `false` are not on every host's PATH (the sweep's Windows process has none).
PASS = _shell([Path(sys.executable).as_posix(), "-c", "pass"])
FAIL = _shell([Path(sys.executable).as_posix(), "-c", "raise SystemExit(1)"])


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
    return log, _shell([Path(sys.executable).as_posix(), "-c", code])


def run_expect(repo, scratch, *extra, base="master", measure=PASS):
    """``preview_land.py`` with ``--expect-base``-style extras (claunch-az237.32)."""
    return subprocess.run(
        [sys.executable, str(PREVIEW), "--repo", str(repo), "--base", base,
         "--scratch", str(scratch), "--measure-cmd", measure, *extra],
        capture_output=True, text=True)


def test_a_moved_base_that_conflicts_stops_before_the_worktree(repo, tmp_path):
    """The round-5 waste: the gate judged one base, the preview merged another.

    ``merge_ready`` answered ``1`` on ``0a007935a1``; 72s later the preview
    merged onto a base that had moved and exited 3 -- a worktree and a merge
    attempt spent to learn what one ``merge-tree`` says in place. With the
    judged base passed, preview_land stops first, and the caller re-runs the
    gate, which answers 3 and sends the round to rebase.
    """
    judged = git(repo, "rev-parse", "master")
    commit(repo, "a.txt", "master edit\n", "master edit")
    done = run_expect(repo, tmp_path / "scratch", "--branch", "a", "--expect-base", judged)
    assert done.returncode == 4, done.stdout + done.stderr
    assert "base moved into a conflict" in done.stdout
    assert judged[:12] in done.stdout
    assert git(repo, "rev-parse", "master")[:12] in done.stdout
    assert "no worktree was built" in done.stdout
    assert len(worktrees(repo)) == 1, "the worktree never existed"
    assert subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet",
                           "refs/claunch/preview/a"], capture_output=True).returncode != 0


def test_a_moved_base_with_a_clean_merge_continues_and_names_both_bases(repo, tmp_path):
    judged = git(repo, "rev-parse", "master")
    commit(repo, "other.txt", "unrelated\n", "an unrelated move")
    done = run_expect(repo, tmp_path / "scratch", "--branch", "a", "--expect-base", judged)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "base moved" in done.stdout
    assert judged[:12] in done.stdout
    current = git(repo, "rev-parse", "master")
    head = git(repo, "rev-parse", "refs/claunch/preview/a")
    assert set(git(repo, "log", "-1", "--format=%P", head).split()) == {
        current, git(repo, "rev-parse", "a")}
    assert len(worktrees(repo)) == 1


def test_an_unchanged_base_is_silent_and_behaves_as_before(repo, tmp_path):
    done = run_expect(repo, tmp_path / "scratch", "--branch", "a",
                      "--expect-base", git(repo, "rev-parse", "master"))
    assert done.returncode == 0, done.stdout + done.stderr
    assert "base moved" not in done.stdout
    git(repo, "rev-parse", "refs/claunch/preview/a")


def test_the_worktree_preview_also_stops_before_a_conflicting_move(repo, tmp_path):
    """The other call site (``--worktree --base``, targeted-test)."""
    judged = git(repo, "rev-parse", "master")
    git(repo, "switch", "-q", "-c", "moved", "master")
    commit(repo, "a.txt", "moved\n", "the target moves")
    git(repo, "switch", "-q", "master")
    (repo / "a.txt").write_text("mine\n")  # an uncommitted edit that now collides
    try:
        done = run_expect(repo, tmp_path / "scratch", "--worktree",
                          "--base", "moved", "--expect-base", judged)
        assert done.returncode == 4, done.stdout + done.stderr
        assert "base moved into a conflict" in done.stdout
        assert "no worktree was built" in done.stdout
        assert len(worktrees(repo)) == 1
    finally:
        (repo / "a.txt").unlink()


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


def test_the_measurement_asks_the_gate_not_to_defer():
    """A landing-tree measurement is never deferrable (claunch-tp3ih.1).

    Defer is on by default for the gate now, and this run cannot honour it: the
    tree it measured lives in a temporary worktree that ``_preview_one`` deletes
    afterwards, so a runner handed this grant would have nothing to measure.
    The preview lands that measurement for a person to defer itself, in
    claunch-az237.8.4.
    """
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
        assert preview_land._measure("/w", "base", None) == 0
    finally:
        preview_land.subprocess.run = real
    gate = next(step for step in seen if "tools/changed_tests.py" in step)
    assert "--no-defer" in gate
    # The same gate still names the tree and base it measures.
    assert gate[gate.index("--repo") + 1] == "/w"
    assert gate[gate.index("--base") + 1] == "base"


def test_the_workflow_that_measures_reads_the_line_the_gate_prints():
    """The canonical text and the tools are one contract (claunch-hu29j): the
    line a caller is told to look for, and the tool that prints it.

    The leader was that caller until claunch-ary2g.1.3: its integrate-preflight
    now takes its batch from the merge train's green prefix and measures no
    candidate, so the line lives with the worker's re-measure just before its
    request. There the contract is `--only`: the gate prints `narrow-modules:`
    space-separated and `preview_land.py --only` takes one comma-separated
    argument, and the worker is told to convert between them.

    `--auto-narrow` is not part of it any more -- no v2 definition tells a
    caller to pass it, and the only mention left is the sentence forbidding it.
    That is asserted as a negative, so a green here means the prohibition is
    still in force rather than that the flag is endorsed."""
    worker = (ROOT / "src" / "claude_launcher" / "workflows" / "v2"
              / "improv-worker-v2.yaml").read_text(encoding="utf-8")
    # positive: the gate's line, and the flag the narrowed list is passed to
    assert "narrow-modules: <모듈…>" in worker
    assert "--only tests/test_a.py,tests/test_b.py" in worker
    assert "**쉼표 구분 한 인자**" in worker
    leader = (ROOT / "src" / "claude_launcher" / "workflows" / "v2"
              / "improv-leader-v2.yaml").read_text(encoding="utf-8")
    # the leader no longer measures a candidate one at a time
    assert "narrow-modules:" not in leader
    # negative: no definition tells anyone to pass --auto-narrow; the only
    # surviving mention is the prohibition, so it must say so on its line
    for name, text in (("improv-leader-v2", leader), ("improv-worker-v2", worker)):
        for line in text.splitlines():
            if "--auto-narrow" in line:
                assert "쓰지 않는다" in line, f"{name}: {line.strip()}"
    helped = subprocess.run([sys.executable, str(PREVIEW), "--help"], capture_output=True, text=True)
    assert "--auto-narrow" in helped.stdout
    assert "narrow-modules: " in (ROOT / "src" / "claude_launcher" / "gates" / "merge_ready.py").read_text(encoding="utf-8")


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
    probe = _shell([Path(sys.executable).as_posix(), "-c",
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


# -- D7/D8: the merge train (claunch-ary2g.1.1) ---------------------------------------


def run_train(repo, scratch, branches, measure=PASS, *extra):
    return run_bundle(repo, scratch, branches, measure, "--train", *extra)


def train_ref(repo, n, base="master"):
    return f"refs/claunch/train/{git(repo, 'rev-parse', base)}/{n}"


def has_ref(repo, ref):
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", ref],
                          capture_output=True).returncode == 0


def listing(tmp_path, body=""):
    """A measure command that logs the files of each tree it measures."""
    log = tmp_path / "trees.log"
    code = (f"import os; open({str(log)!r}, 'a').write("
            f"','.join(sorted(f for f in os.listdir('.') if f.endswith('.txt'))) + '\\n'); "
            + (body or "pass"))
    return log, _shell([Path(sys.executable).as_posix(), "-c", code])


def branch(repo, name, path, text):
    git(repo, "switch", "-q", "-c", name, "master")
    commit(repo, path, text, name)
    git(repo, "switch", "-q", "master")


def test_a_train_measures_each_cumulative_prefix_and_leaves_a_ref_for_each(repo, tmp_path):
    log, measure = listing(tmp_path)
    done = run_train(repo, tmp_path / "scratch", ["a", "b"], measure)
    assert done.returncode == 0, done.stdout + done.stderr
    assert log.read_text().splitlines() == ["a.txt,base.txt", "a.txt,b.txt,base.txt"]
    master, a, b = (git(repo, "rev-parse", r) for r in ("master", "a", "b"))
    one, two = git(repo, "rev-parse", train_ref(repo, 1)), git(repo, "rev-parse", train_ref(repo, 2))
    assert git(repo, "log", "-1", "--format=%P", one).split() == [master, a]
    assert git(repo, "log", "-1", "--format=%P", two).split() == [one, b]
    # each prefix tree is the cumulative merge a leader writes by landing them in order
    m1 = git(repo, "merge-tree", "--write-tree", master, a).split()[0]
    assert git(repo, "rev-parse", f"{one}^{{tree}}") == m1
    m2 = git(repo, "merge-tree", "--write-tree", one, b).split()[0]
    assert git(repo, "rev-parse", f"{two}^{{tree}}") == m2
    lines = [l for l in done.stdout.splitlines() if l.startswith("train: ")]
    assert lines == [f"train: 1 {train_ref(repo, 1)} -> {m1} exit 0",
                     f"train: 2 {train_ref(repo, 2)} -> {m2} exit 0"]
    assert len(worktrees(repo)) == 1


def test_a_train_stops_at_the_first_red_prefix(repo, tmp_path):
    branch(repo, "c", "c.txt", "c\n")
    log, measure = listing(tmp_path, "import os; raise SystemExit(1 if os.path.exists('b.txt') else 0)")
    done = run_train(repo, tmp_path / "scratch", ["a", "b", "c"], measure)
    assert done.returncode == 1, done.stdout + done.stderr
    assert len(log.read_text().splitlines()) == 2, "c is not measured behind a red prefix"
    assert has_ref(repo, train_ref(repo, 1))
    assert not has_ref(repo, train_ref(repo, 2)) and not has_ref(repo, train_ref(repo, 3))
    assert any(l.startswith("train: 2 - -> ") and l.endswith(" exit 1") for l in done.stdout.splitlines())
    assert not any(l.startswith("train: 3") for l in done.stdout.splitlines())
    assert len(worktrees(repo)) == 1


def test_a_train_stops_at_the_first_conflicting_prefix(repo, tmp_path):
    branch(repo, "clash", "a.txt", "other\n")
    log, measure = listing(tmp_path)
    done = run_train(repo, tmp_path / "scratch", ["a", "clash", "b"], measure)
    assert done.returncode == 3, done.stdout + done.stderr
    assert "train: 2 - -> - exit 3" in done.stdout.splitlines()
    assert len(log.read_text().splitlines()) == 1
    assert has_ref(repo, train_ref(repo, 1))
    assert not has_ref(repo, train_ref(repo, 2)) and not has_ref(repo, train_ref(repo, 3))
    assert len(worktrees(repo)) == 1


def test_a_new_train_on_the_same_base_removes_the_old_refs(repo, tmp_path):
    assert run_train(repo, tmp_path / "scratch", ["a", "b"]).returncode == 0
    assert run_train(repo, tmp_path / "scratch", ["b"]).returncode == 0
    one = git(repo, "rev-parse", train_ref(repo, 1))
    assert git(repo, "log", "-1", "--format=%P", one).split()[1] == git(repo, "rev-parse", "b")
    assert not has_ref(repo, train_ref(repo, 2)), "a ref of the old queue order outlived it"


def test_a_train_on_another_base_leaves_the_first_alone(repo, tmp_path):
    assert run_train(repo, tmp_path / "scratch", ["a"]).returncode == 0
    first = train_ref(repo, 1)
    commit(repo, "m.txt", "m\n", "master moves")
    assert run_train(repo, tmp_path / "scratch", ["b"]).returncode == 0
    assert has_ref(repo, first) and has_ref(repo, train_ref(repo, 1)) and first != train_ref(repo, 1)


# -- D10: the preparation that happens before the window grant (claunch-zi78r) ------

def run_prepare(repo, scratch, branches, prepare_cmd, base="master"):
    argv = [sys.executable, str(PREVIEW), "--repo", str(repo), "--base", base,
            "--scratch", str(scratch), "--train", "--prepare",
            "--prepare-cmd", prepare_cmd]
    for b in branches:
        argv += ["--branch", b]
    return subprocess.run(argv, capture_output=True, text=True)


INSTALL = _shell([Path(sys.executable).as_posix(), "-c",
                  "open('installed.txt', 'w').write('done')"])


def test_a_prepared_worktree_is_reused_by_the_train_that_measures(repo, tmp_path):
    scratch = tmp_path / "scratch"
    done = run_prepare(repo, scratch, ["a"], INSTALL)
    assert done.returncode == 0, done.stdout + done.stderr
    assert (scratch / "train-wt" / "installed.txt").is_file()
    assert (scratch / "train-prepared.json").is_file()
    # the measurement sees what the preparation installed, and the worktree it
    # sees is the same one (the file is there only because of the prepare run)
    seen = tmp_path / "seen.log"
    measure = _shell([Path(sys.executable).as_posix(), "-c",
                      f"import os; open({str(seen)!r}, 'a').write(str(os.path.exists('installed.txt')) + '\\n')"])
    run = run_train(repo, scratch, ["a"], measure, "--prepare-cmd", INSTALL)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "train: reusing the prepared worktree" in run.stdout
    assert seen.read_text().splitlines() == ["True"]
    # the measured run cleans up after itself, the marker included
    assert not (scratch / "train-prepared.json").exists()
    assert len(worktrees(repo)) == 1


def test_a_preparation_for_another_base_is_not_reused(repo, tmp_path):
    scratch = tmp_path / "scratch"
    assert run_prepare(repo, scratch, ["a"], INSTALL).returncode == 0
    commit(repo, "m.txt", "m\n", "master moves")
    run = run_train(repo, scratch, ["a"], PASS, "--prepare-cmd", INSTALL)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "reusing the prepared worktree" not in run.stdout


def test_a_failed_preparation_measures_nothing(repo, tmp_path):
    scratch = tmp_path / "scratch"
    done = run_prepare(repo, scratch, ["a"], FAIL)
    assert done.returncode == 1
    assert "prepare: failed" in done.stdout
    run = run_train(repo, scratch, ["a"], PASS, "--prepare-cmd", FAIL)
    assert run.returncode == 0, "the marker was not written, so the train measures in its own worktree"


def test_prepare_needs_the_train_mode(repo, tmp_path):
    done = subprocess.run(
        [sys.executable, str(PREVIEW), "--repo", str(repo), "--branch", "a",
         "--scratch", str(tmp_path / "s"), "--prepare"],
        capture_output=True, text=True)
    assert done.returncode == 2 and "--prepare and --prepare-cmd" in done.stderr


@pytest.mark.parametrize("extra", [["--only", "tests/test_x.py"], ["--auto-narrow"],
                                   ["--preview-ref", "refs/x"]])
def test_train_refuses_options_that_narrow_or_rename(repo, tmp_path, extra):
    done = run_train(repo, tmp_path / "scratch", ["a"], PASS, *extra)
    assert done.returncode == 2 and "--train measures whole prefixes" in done.stderr


def ready(repo, name):
    return subprocess.run([sys.executable, str(READY), "--repo", str(repo), "--branch", name],
                          capture_output=True, text=True)


def test_merge_ready_takes_each_train_prefix_as_it_lands(repo, tmp_path):
    commit(repo, "m.txt", "m\n", "master moves so both candidates are behind")
    assert run_train(repo, tmp_path / "scratch", ["a", "b"]).returncode == 0
    first = ready(repo, "a")
    assert first.returncode == 0, first.stdout + first.stderr
    assert f"train {train_ref(repo, 1)}" in first.stdout
    # the leader lands prefix 1; the target is now its merge commit, not the train's
    git(repo, "merge", "-q", "--no-ff", "-m", "land a", "a")
    second = ready(repo, "b")
    assert second.returncode == 0, second.stdout + second.stderr
    assert "measured in a merge train" in second.stdout


def test_merge_ready_ignores_a_train_the_target_moved_past(repo, tmp_path):
    commit(repo, "m.txt", "m\n", "master moves")
    assert run_train(repo, tmp_path / "scratch", ["a", "b"]).returncode == 0
    git(repo, "merge", "-q", "--no-ff", "-m", "land a", "a")
    commit(repo, "n.txt", "n\n", "something outside the train lands")
    done = ready(repo, "b")
    assert done.returncode == 1, done.stdout + done.stderr


def test_merge_ready_ignores_a_train_landed_out_of_order(repo, tmp_path):
    commit(repo, "m.txt", "m\n", "master moves")
    assert run_train(repo, tmp_path / "scratch", ["a", "b"]).returncode == 0
    # b is prefix 2 (measured on top of a); with a not landed its tree is not b's landing tree
    done = ready(repo, "b")
    assert done.returncode == 1, done.stdout + done.stderr


def _gate_exits_two(repo, capsys, budget):
    """``_measure`` with the changed_tests gate exiting 2 after filing a
    receipt for ``repo``'s tree that carries ``budget``."""
    sys.path.insert(0, str(ROOT / "tools"))
    try:
        import preview_land
    finally:
        sys.path.remove(str(ROOT / "tools"))
    ct = preview_land._load_merge_ready()._load_changed_tests()
    tree = ct.worktree_tree(repo)
    path = ct.receipt_path(repo, tree, ["tests/test_x.py"], variant="budget")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"tree": tree, "selection": ["tests/test_x.py"],
                                "exit_code": 2, "counts": {}, "budget": budget}), encoding="utf-8")
    real = subprocess.run

    def run(step, *a, **k):
        if "tools/changed_tests.py" in step:
            return subprocess.CompletedProcess(step, 2)
        return real(step, *a, **k)

    preview_land.subprocess.run = run
    try:
        code = preview_land._measure(str(repo), "base", None, prepared=True)
    finally:
        preview_land.subprocess.run = real
    return code, capsys.readouterr().out


def test_a_gate_the_budget_cut_off_counts_as_measured_with_its_note(repo, capsys):
    """claunch-hnv43: the targeted run exits 2 when its time budget ends it
    before any failure. That does not hold the preview back, as a person's
    ``skip`` does not; the output says it is not green.

    ``_measure`` answers with its own code for it (claunch-715fj): the train
    prints that code and its receipt keeps a number that is neither a pass nor
    a failure. Every caller that leaves a preview ref treats it as a pass."""
    code, out = _gate_exits_two(repo, capsys, {"seconds": 300.0, "verdict": "cannot_tell"})
    assert code == _preview_land().BUDGET_CANNOT_TELL
    assert "budget: cannot tell -- cut off at 300.0s" in out


def test_any_other_exit_two_of_the_gate_still_fails(repo, capsys):
    code, out = _gate_exits_two(repo, capsys, None)
    assert code == 2
    assert "budget" not in out


def test_a_train_prints_the_budget_cut_off_on_its_own_code(repo, tmp_path, capsys):
    """claunch-715fj: the prefix's line keeps a code a reader can tell from a
    failure, so the merge train's receipt does not file a red nobody saw. The
    train stops there and leaves no ref for that prefix."""
    pl = _preview_land()
    ct = pl._load_merge_ready()._load_changed_tests()
    real = subprocess.run

    def run(step, *a, **k):
        if isinstance(step, list) and "tools/changed_tests.py" in step:
            # The gate's own tree is the train worktree it was handed.
            where = Path(step[step.index("--directory") + 1])
            tree = ct.worktree_tree(where)
            path = ct.receipt_path(where, tree, ["tests/test_x.py"], variant="budget")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"tree": tree, "selection": ["tests/test_x.py"],
                                        "exit_code": 2, "counts": {},
                                        "budget": {"seconds": 300.0,
                                                   "verdict": "cannot_tell"}}),
                            encoding="utf-8")
            return subprocess.CompletedProcess(step, 2)
        if isinstance(step, list) and step[:1] == ["uv"] and "sync" in step:
            return subprocess.CompletedProcess(step, 0)
        return real(step, *a, **k)

    pl.subprocess.run = run
    try:
        code = pl.main(["--repo", str(repo), "--base", "master", "--train",
                        "--branch", "a", "--branch", "b",
                        "--scratch", str(tmp_path / "scratch")])
    finally:
        pl.subprocess.run = real
    out = capsys.readouterr().out
    assert code == pl.BUDGET_CANNOT_TELL
    assert " exit 6" in out and "measure failed" not in out
    assert "not green, not red" in out
    assert not has_ref(repo, train_ref(repo, 1))


def test_a_measurement_a_person_skipped_leaves_the_ref_and_names_the_verdict(repo, tmp_path):
    """``changed_tests.py`` exits 0 on a ``skip`` (claunch-az237.8), so the ref
    is left as for a green run; the preview's output names the verdict from
    the receipt filed under the landing tree."""
    script = tmp_path / "skip_measure.py"
    script.write_text(
        "import importlib.util, json, subprocess, sys\n"
        f"sys.path.insert(0, {str(ROOT / 'src')!r})\n"
        f"spec = importlib.util.spec_from_file_location('ct', {str(ROOT / 'tools' / 'changed_tests.py')!r})\n"
        "ct = importlib.util.module_from_spec(spec); spec.loader.exec_module(ct)\n"
        "from pathlib import Path\n"
        "wt = Path('.').resolve()\n"
        "tree = subprocess.run(['git', 'rev-parse', 'HEAD^{tree}'], capture_output=True,"
        " text=True).stdout.strip()\n"
        "path = ct.receipt_path(wt, tree, ['tests/test_x.py'])\n"
        "path.parent.mkdir(parents=True, exist_ok=True)\n"
        "path.write_text(json.dumps({'tree': tree, 'selection': ['tests/test_x.py'],"
        " 'exit_code': 0, 'counts': {}, 'ran': False, 'human_verdict': {'verdict': 'skip',"
        " 'by': 'user (web)', 'at': 'now', 'reason': ''}}))\n",
        encoding="utf-8")
    measure = _shell([Path(sys.executable).as_posix(), script.as_posix()])
    done = run_preview(repo, tmp_path / "scratch", "a", measure=measure)
    assert done.returncode == 0, done.stdout + done.stderr
    git(repo, "rev-parse", "refs/claunch/preview/a")
    assert "HUMAN VERDICT skip by user (web)" in done.stdout


def test_train_window_line_names_a_worker_with_spaces_as_one_token(monkeypatch, capsys, tmp_path):
    """claunch-i5bqz.19.1 N1: the runner parses ``train-window:`` by whitespace,
    so a worker name with spaces must not drop its prefix from the receipt."""
    from claude_launcher import merge_train

    sys.path.insert(0, str(ROOT / "tools"))
    try:
        import preview_land
    finally:
        sys.path.remove(str(ROOT / "tools"))
    receipt = {"remote": {"worker": "Win Box 1"}, "known_failures": {"excluded": ["a", "b"]}}
    ct = SimpleNamespace(newest_receipt=lambda wt, tree: receipt,
                         worktree_tree=lambda wt: "tree")
    monkeypatch.setattr(preview_land, "_load_merge_ready",
                        lambda: SimpleNamespace(_load_changed_tests=lambda: ct))
    preview_land._say_window(2, str(tmp_path), None)
    out = capsys.readouterr().out
    assert merge_train.parse_window_lines(out) == [
        {"n": 2, "where": "worker:Win_Box_1", "excluded": 2}]


# ---- a person's defer reaches the landing-tree measurement (claunch-az237.8.4) ---------- #
#
# D10 the measurement passes the gate ``--then-json`` (its ref and its clean-up run in
#     the process that measured) and no ``--no-defer``; a bundle or a train, whose tree
#     is deleted right after, keeps ``--no-defer``
# D11 a root whose measurement was deferred (exit 75) leaves the worktree to the runner;
#     every other exit removes it
# D12 the step ``--then-json`` runs writes the ref only for a green measurement whose
#     candidate tip and base are still the ones the measurement started from, and removes
#     the worktree on every path (success, red, cancelled or timed out wait)
# D13 a worktree whose measurement died (no runner ever started) is removed by the next
#     preview once its lease is old


def _preview_land():
    sys.path.insert(0, str(ROOT / "tools"))
    try:
        import preview_land
    finally:
        sys.path.remove(str(ROOT / "tools"))
    return preview_land


def _one(pl, repo, scratch, branch="a", **kw):
    return pl._preview_one(
        str(repo), str(scratch), branch, git(repo, "rev-parse", branch),
        git(repo, "rev-parse", "master"), "master", f"refs/claunch/preview/{branch}",
        None, None, None, **kw)


def _then_runs(pl, monkeypatch, code, before=None):
    """A gate that exits ``code`` and runs the step it was given, as the real one does."""
    def measure(wt, base_tip, custom, test_mode=None, only=None, prepared=False, then=None):
        if before:
            before()
        return subprocess.run([*then, "--exit", str(code)]).returncode if then else code
    monkeypatch.setattr(pl, "_measure", measure)


def _no_preview_ref(repo, branch="a"):
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet",
         f"refs/claunch/preview/{branch}"], capture_output=True).returncode != 0


def test_the_deferrable_measurement_hands_its_ref_and_cleanup_to_the_gate():
    pl = _preview_land()
    seen = []
    real = subprocess.run
    pl.subprocess.run = lambda step, *a, **k: (
        seen.append(step) or subprocess.CompletedProcess(step, 0))
    try:
        assert pl._measure("/w", "base", None, then=["finish", "--finish-preview", "{}"]) == 0
        assert pl._measure("/w", "base", None) == 0
    finally:
        pl.subprocess.run = real
    gates = [step for step in seen if "tools/changed_tests.py" in step]
    deferrable, plain = gates
    assert "--no-defer" not in deferrable
    assert json.loads(deferrable[deferrable.index("--then-json") + 1]) == [
        "finish", "--finish-preview", "{}"]
    assert "--no-defer" in plain and "--then-json" not in plain


def test_a_deferred_measurement_leaves_its_worktree_to_the_runner(repo, tmp_path, monkeypatch):
    pl = _preview_land()
    monkeypatch.setattr(pl, "_measure", lambda *a, **k: pl.DEFER_EXIT)
    assert _one(pl, repo, tmp_path / "scratch") == 75
    assert len(worktrees(repo)) == 2          # the checkout and the measured merge
    assert len(list((tmp_path / "scratch").glob("preview-*.lease"))) == 1
    assert _no_preview_ref(repo)


@pytest.mark.parametrize("code,final,ref", [(0, 0, True), (1, 1, False), (2, 1, False),
                                            (130, 1, False)])
def test_the_step_the_gate_runs_cleans_up_on_every_exit(repo, tmp_path, monkeypatch,
                                                         code, final, ref):
    """Success, a red run, a wait that timed out (2) and one that was cancelled (130):
    the worktree is gone and only a green run leaves the ref; the root reports the
    step's exit, which is what a deferred run's done file carries."""
    pl = _preview_land()
    _then_runs(pl, monkeypatch, code)
    assert _one(pl, repo, tmp_path / "scratch") == final
    assert len(worktrees(repo)) == 1
    assert _no_preview_ref(repo) is (not ref)
    assert list((tmp_path / "scratch").glob("preview-*")) == []


@pytest.mark.parametrize("moved", ["a", "master"])
def test_a_ref_is_not_written_once_the_tip_or_the_base_moved(repo, tmp_path, monkeypatch, moved):
    pl = _preview_land()

    def move():
        git(repo, "switch", "-q", moved)
        commit(repo, "moved.txt", "moved\n", "moved")
        git(repo, "switch", "-q", "master")
    _then_runs(pl, monkeypatch, 0, before=move)
    assert _one(pl, repo, tmp_path / "scratch") == pl.TIPS_MOVED
    assert _no_preview_ref(repo)
    assert len(worktrees(repo)) == 1


def test_a_gate_that_never_reached_the_step_is_concluded_by_the_root(repo, tmp_path, monkeypatch):
    """The dependency step failed before the gate started: nobody ran ``--then-json``."""
    pl = _preview_land()
    monkeypatch.setattr(pl, "_measure", lambda *a, **k: 1)
    assert _one(pl, repo, tmp_path / "scratch") == 1
    assert _no_preview_ref(repo) and len(worktrees(repo)) == 1


def test_a_bundle_measures_each_candidate_without_a_deferral(repo, tmp_path, monkeypatch):
    pl = _preview_land()
    asked = []

    def one(*args, **kw):
        asked.append(kw.get("defer"))
        return 0
    monkeypatch.setattr(pl, "_measure", lambda *a, **k: 1)
    monkeypatch.setattr(pl, "_preview_one", one)
    tips = [(n, git(repo, "rev-parse", n), f"refs/claunch/preview/{n}") for n in ("a", "b")]
    pl._bundle(str(repo), str(tmp_path / "scratch"), tips, git(repo, "rev-parse", "master"),
               "master", None, None, {})
    assert asked == [False, False]


def test_stale_worktrees_are_removed_by_the_next_preview(repo, tmp_path):
    pl = _preview_land()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    old, fresh = scratch / "preview-old", scratch / "preview-fresh"
    for wt in (old, fresh):
        git(repo, "worktree", "add", "-q", "--detach", str(wt), "master")
        pl._lease(str(wt)).write_text("1\n")
    stale = pl._lease(str(old))
    os.utime(stale, (1, 1))
    assert pl._sweep_stale(str(repo), str(scratch)) == [str(old)]
    assert not old.exists() and not stale.exists()
    assert fresh.exists() and pl._lease(str(fresh)).exists()
    assert len(worktrees(repo)) == 2


def test_the_gate_in_the_measured_worktree_accepts_the_step_preview_land_names(
    repo, tmp_path, monkeypatch
):
    """The step is named from the checkout preview_land.py runs in, while the gate
    that gets it is the scratch worktree's ``tools/changed_tests.py``: two files in
    two directories. A check that compared them by path refused every real
    measurement (the reviewer's finding on d57d84a2e); this runs the argv
    ``_preview_one`` builds through the gate's own check, with no mock of it."""
    pl = _preview_land()
    seen = []
    monkeypatch.setattr(pl, "_measure", lambda *a, then=None, **k: seen.append(then) or 0)
    _one(pl, repo, tmp_path / "scratch")
    (then,) = seen
    ct = pl._load_merge_ready()._load_changed_tests()
    scratch_gate = tmp_path / "scratch" / "wt" / "tools" / "changed_tests.py"
    monkeypatch.setattr(ct, "__file__", str(scratch_gate))
    assert Path(then[1]).parent != scratch_gate.parent
    assert ct._then_allowed(then)


def test_the_finish_command_line_writes_the_ref_a_runner_would(repo, tmp_path, monkeypatch):
    """The real command line ``--then-json`` names, run as a subprocess the way the gate runs it."""
    pl = _preview_land()
    real = subprocess.run

    def measure(wt, base_tip, custom, test_mode=None, only=None, prepared=False, then=None):
        assert then[1:3] == [str(PREVIEW), "--finish-preview"]
        return real([*then, "--exit", "0"]).returncode
    monkeypatch.setattr(pl, "_measure", measure)
    assert _one(pl, repo, tmp_path / "scratch") == 0
    head = git(repo, "rev-parse", "refs/claunch/preview/a")
    assert set(git(repo, "log", "-1", "--format=%P", head).split()) == {
        git(repo, "rev-parse", "master"), git(repo, "rev-parse", "a")}
    assert len(worktrees(repo)) == 1


@pytest.mark.parametrize("code", [0, 1])
def test_a_runners_finish_step_names_the_landing_tree_beside_its_done_file(
    repo, tmp_path, monkeypatch, code
):
    """claunch-az237.8.4: ``pending_verdict`` finds a deferred row's receipt from
    ``<done>.tree``; the step writes it in the runner (the env the window gives it
    names the done file), green or red, before the worktree is removed."""
    pl = _preview_land()
    done = tmp_path / "window-defer" / "g.done"
    done.parent.mkdir()
    # The runner's own path: ``acquire`` takes the window's spec out of the
    # environment, and the gate's ``run_then`` hands the done file to the step.
    ct = pl._load_merge_ready()._load_changed_tests()
    # State this test sets is the test's own: other tests in the process read the
    # module-level runner state and the gate's step list.
    monkeypatch.setattr(ct.test_window, "_runner_state", {})
    monkeypatch.setattr(ct, "_THEN", [])
    monkeypatch.setattr(ct, "_HANDED_TO_RUNNER", [])
    monkeypatch.setenv(ct.test_window.WINDOW_DEFER_RUNNER_ENV, json.dumps(
        {"grant_id": "g", "cls": "targeted", "done": str(done)}))
    assert ct.test_window._runner_grant() is not None
    assert ct.test_window.WINDOW_DEFER_RUNNER_ENV not in os.environ
    real = subprocess.run
    seen = []

    def measure(wt, base_tip, custom, test_mode=None, only=None, prepared=False, then=None):
        seen.append(git(wt, "rev-parse", "HEAD^{tree}"))
        ct._THEN.append(then)
        return ct.run_then(code)
    monkeypatch.setattr(pl, "_measure", measure)
    _one(pl, repo, tmp_path / "scratch")
    assert Path(str(done) + ".tree").read_text().strip() == seen[0]


def test_the_finish_command_refuses_a_malformed_spec(tmp_path):
    done = subprocess.run([sys.executable, str(PREVIEW), "--finish-preview", "not json"],
                          capture_output=True, text=True)
    assert done.returncode == 2


def test_a_deferred_runners_worktree_is_not_swept_while_it_can_still_be_running(repo, tmp_path):
    """The lease is a time bound, not a pid check: the root that wrote it has exited 75
    by design, so a dead root pid says nothing. The longest a measurement can take is the
    window wait (``DEFAULT_WAIT``, 5400 s) plus the gate's own budget; the sweep waits
    ``STALE_SECONDS`` (6 h), several times that, and a lease just under it is kept."""
    import time

    from claude_launcher import test_window

    pl = _preview_land()
    assert pl.STALE_SECONDS >= 3 * test_window.DEFAULT_WAIT
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    wt = scratch / "preview-waiting"
    git(repo, "worktree", "add", "-q", "--detach", str(wt), "master")
    pl._lease(str(wt)).write_text("999999\n")     # a pid nobody has
    os.utime(pl._lease(str(wt)), (time.time() - pl.STALE_SECONDS + 600,) * 2)
    assert pl._sweep_stale(str(repo), str(scratch)) == []
    assert wt.exists()
