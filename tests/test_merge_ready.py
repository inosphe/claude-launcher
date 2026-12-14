"""The gate that answers what the leader's rejection used to answer.

``tools/merge_ready.py`` exists to take one round trip out of the loop: the
worker files a landing request, the target moves while it waits, and the
leader spends a turn measuring divergence by hand and sending it back. The
measurement is two git commands, so it belongs to a machine.

What these pin is the part that is easy to get wrong -- **which** answer comes
back. The leader's ruling (board ``claunch-mde``) splits the old single
"rebase first" into two, and the split is the whole value:

* a text conflict forces a rebase (``3``)
* a moved baseline does not -- it invalidates the *evidence*, and a
  re-measurement on the merge that will actually happen settles it (``1``,
  cleared by a preview merge)

The measured case behind the second one is from this repository: a branch
adding a rule for every gate under ``tools/``, and a fifth gate landing on
master meanwhile that broke it. Different files, clean ``merge-tree``, red
merged tree (fixed in ``90a07a9``). ``test_a_clean_merge_still_demands_a_re_measurement``
is that case's stand-in, and it is the test that would fail first if somebody
later "simplified" the two verdicts back into one.

The scenarios are branch pairs in one repository, built once, for the reason
``test_mergecheck`` gives: on Windows every git call is a process, and this
suite runs inside a sweep the whole fleet queues for.
"""

from __future__ import annotations

import importlib.util
import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "src" / "claude_launcher" / "gates" / "merge_ready.py"


def _load():
    spec = importlib.util.spec_from_file_location("merge_ready_under_test", GATE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


merge_ready = _load()


# --------------------------------------------------------------------------- #
# one repository, every scenario
# --------------------------------------------------------------------------- #
def _git(repo, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def _identity(repo) -> None:
    """Give this repository its own committer identity.

    A tested run does not always inherit one: the delayed sweep and the
    engine's own children start without ``GIT_CONFIG_GLOBAL``, and ``git
    commit`` in a scratch repository then dies with "Author identity
    unknown". That was recorded beside a ``[gw1] linux`` run as well as a
    Windows one, so this is not a platform guard -- every repository this
    module creates configures its own name and address (claunch-aojyf.2).
    """
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")


def _commit(repo, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").strip()


def _write(repo, path: str, text: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _scenario(repo, name: str, *, target_adds: dict, branch_adds: dict) -> None:
    """``<name>-target`` and ``<name>-branch``, forked from a shared root.

    Each scenario gets its own orphan root so they cannot see each other's
    files. ``target_adds`` lands on the target *after* the fork, which is what
    makes the branch behind; empty means the target never moved.
    """
    _git(repo, "checkout", "-q", "--orphan", f"{name}-target")
    _git(repo, "rm", "-rqf", "--ignore-unmatch", ".")
    _write(repo, "shared.py", "def helper():\n    return 1\n")
    _commit(repo, f"{name}: root")
    _git(repo, "checkout", "-q", "-b", f"{name}-branch")
    for path, text in branch_adds.items():
        _write(repo, path, text)
    if branch_adds:
        _commit(repo, f"{name}: branch work")
    _git(repo, "checkout", "-q", f"{name}-target")
    for path, text in target_adds.items():
        _write(repo, path, text)
    if target_adds:
        _commit(repo, f"{name}: target moved")


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    path = tmp_path_factory.mktemp("merge-ready")
    _git(path, "init", "-q", "-b", "master")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "t")
    # master has to be a real branch, not the unborn one `git init` names:
    # every scenario below starts with an orphan checkout, so without this
    # commit master never gets one and returning to it fails.
    _write(path, "README", "root\n")
    _commit(path, "root")

    # The branch is up to date with its target: nothing to ask for.
    _scenario(path, "aligned", target_adds={}, branch_adds={"mine.py": "x = 1\n"})

    # The target moved, but in another file. git is quiet; the evidence is not.
    _scenario(
        path,
        "clean",
        target_adds={"theirs.py": "y = 2\n"},
        branch_adds={"mine.py": "x = 1\n"},
    )

    # Both sides rewrote the same lines: only a rebase gets past this.
    _scenario(
        path,
        "conflict",
        target_adds={"shared.py": "def helper():\n    return 'theirs'\n"},
        branch_adds={"shared.py": "def helper():\n    return 'mine'\n"},
    )

    # Same shape as "clean" -- used by the preview-merge tests, which need a
    # scenario they can leave refs on without disturbing the others.
    _scenario(
        path,
        "preview",
        target_adds={"theirs.py": "y = 2\n"},
        branch_adds={"mine.py": "x = 1\n"},
    )

    # The branch was merged into the target: the target is ahead of the tip,
    # and that must not read as a moved baseline.
    _scenario(
        path,
        "landed",
        target_adds={},
        branch_adds={"mine.py": "x = 1\n"},
    )
    _git(path, "checkout", "-q", "landed-target")
    _git(path, "merge", "-q", "--no-ff", "-m", "landed: merged", "landed-branch")

    # Cut and never committed on, and the target moved: the tip is an ancestor
    # of the target exactly as a landed one is, and nothing ever landed.
    _scenario(path, "empty", target_adds={"theirs.py": "y = 2\n"}, branch_adds={})

    # A distance big enough for --max-behind to have something to exceed.
    _scenario(
        path,
        "far",
        target_adds={"theirs.py": "y = 2\n"},
        branch_adds={"mine.py": "x = 1\n"},
    )
    for n in range(3):
        _write(path, f"more{n}.py", f"z = {n}\n")
        _commit(path, f"far: target moved {n}")

    # The tree the merge would run in. Three files with three fates: the
    # merge rewrites `written.py`, creates `made.py`, and never touches
    # `untouched.py` -- which is what makes the negative controls below
    # possible at all.
    _git(path, "checkout", "-q", "--orphan", "tree-target")
    _git(path, "rm", "-rqf", "--ignore-unmatch", ".")
    _write(path, "written.py", "x = 1\n")
    _write(path, "untouched.py", "y = 1\n")
    _commit(path, "tree: root")
    # Behind the target, clean merge: this one gets the "re-measure" verdict,
    # and it is there so the tree check can be watched on a branch the gate
    # is NOT passing. It has to fork from the same root as the target -- two
    # orphan histories have no merge base, and the tree check would answer
    # "cannot tell" for a reason that has nothing to do with what is dirty.
    _git(path, "checkout", "-q", "-b", "tree-branch")
    _write(path, "written.py", "x = 2\n")
    _write(path, "made.py", "z = 1\n")
    _commit(path, "tree: branch work")
    _git(path, "checkout", "-q", "tree-target")
    _write(path, "theirs.py", "t = 1\n")
    _commit(path, "tree: target moved")
    # Forked from the same root and colliding with the target's move: this
    # one gets the "rebase" verdict, the other not-ready code the leader
    # reads. Both sides add `theirs.py` with different contents.
    _git(path, "branch", "-q", "tree-conflict", "tree-branch")
    _git(path, "checkout", "-q", "tree-conflict")
    _write(path, "theirs.py", "t = 'mine'\n")
    _commit(path, "tree: conflicting work")
    _git(path, "checkout", "-q", "tree-target")

    # Ready on every check above the tree one: this is the branch the old
    # gate answered 0 for while the merge could not start.
    _git(path, "checkout", "-q", "-b", "tree-aligned")
    _write(path, "written.py", "x = 2\n")
    _write(path, "made.py", "z = 1\n")
    _commit(path, "tree: aligned work")

    _git(path, "checkout", "-q", "master")

    # A second checkout, sitting on the target -- the shape this repository is
    # actually in: one tree with master checked out, many sessions sharing it.
    _git(path, "worktree", "add", "-q", str(path.parent / "tree-checkout"), "tree-target")
    return path


@pytest.fixture
def checkout_tree(repo):
    """The worktree on ``tree-target``, handed back clean after each test."""
    where = repo.parent / "tree-checkout"
    yield where
    # ``reset`` first, and it is not belt-and-braces: a test that staged
    # something leaves the index ahead of HEAD, and ``checkout -- .`` restores
    # the working tree *from the index*, so it would hand the next test the
    # staged content back as if it were clean.
    _git(where, "reset", "-q")
    _git(where, "checkout", "-q", "--", ".")
    _git(where, "clean", "-qfd")


def _run(repo, *argv) -> int:
    return merge_ready.main(["--repo", str(repo), *argv])


def _verdict(repo, capsys, *argv):
    code = _run(repo, *argv)
    out = capsys.readouterr()
    return code, (out.out + out.err)


# --------------------------------------------------------------------------- #
# the two ready answers
# --------------------------------------------------------------------------- #
def test_aligned_is_ready(repo, capsys):
    """``behind == 0``: the target is an ancestor, so a --no-ff merge is safe.

    This is the case the leader agreed is an empty demand -- there is nothing
    on the target side left to collide with, and asking for a rebase here only
    changes the tip the reviewer signed off on.
    """
    code, out = _verdict(
        repo, capsys, "--branch", "aligned-branch", "--target", "aligned-target"
    )
    assert code == merge_ready.READY, out
    assert "aligned" in out


def test_a_ready_verdict_names_the_base_it_judged(repo, capsys):
    """``judged-base:`` is the commit the verdict was judged on (claunch-az237.32).

    ``preview_land.py --expect-base`` reads it: the target may move between this
    verdict and the preview merge, and a preview built on a base nobody judged
    spends a worktree and a merge attempt on what this line lets it stop in
    place. One sha, on code 0 and code 1, because the round-5 incident's gate
    answered 1.
    """
    code, out = _verdict(
        repo, capsys, "--branch", "aligned-branch", "--target", "aligned-target"
    )
    assert code == merge_ready.READY, out
    target_tip = _git(repo, "rev-parse", "aligned-target").strip()
    assert f"judged-base: {target_tip}" in out.splitlines()


def test_a_re_measure_verdict_names_the_base_it_judged(repo, capsys):
    code, out = _verdict(
        repo, capsys, "--branch", "clean-branch", "--target", "clean-target"
    )
    assert code == merge_ready.REMEASURE, out
    target_tip = _git(repo, "rev-parse", "clean-target").strip()
    assert f"judged-base: {target_tip}" in out.splitlines()


def test_a_landed_branch_is_not_a_moved_baseline(repo, capsys):
    """After a --no-ff landing the target IS ahead of the frozen tip.

    The naive "is the target ahead of me" probe flips to stale at the exact
    moment the work succeeded. Under ``awaits`` that flip is a notification,
    so this would wake a worker to rebase onto a target that already contains
    it -- and ``await-landing`` is precisely where the probe runs.
    """
    code, out = _verdict(
        repo, capsys, "--branch", "landed-branch", "--target", "landed-target"
    )
    assert code == merge_ready.READY, out
    assert "landed" in out


def test_landed_exit_gives_the_landing_its_own_code(repo, capsys):
    """Under ``awaits`` only a changed exit code is heard (claunch-dlq0o).

    Ready before the merge and landed after it were both ``0``, so the
    await-landing probe never told the waiting worker that it had landed.
    With ``--landed-exit`` the landing is ``5``; a branch not yet in its
    target keeps answering what it answered before.
    """
    code, out = _verdict(
        repo, capsys, "--landed-exit",
        "--branch", "landed-branch", "--target", "landed-target",
    )
    assert code == merge_ready.LANDED, out
    assert "landed" in out

    code, out = _verdict(
        repo, capsys, "--landed-exit",
        "--branch", "aligned-branch", "--target", "aligned-target",
    )
    assert code == merge_ready.READY, out


def test_a_branch_with_nothing_on_it_is_not_a_landing(repo, capsys):
    """Ancestry alone cannot tell a landing from a branch never committed on.

    Both leave the tip inside the target once the target moves (claunch-gzi50).
    Calling the second one landed sent the worker's rebase gate to 5 and its
    instructions to ``request_goto landed`` for work that never existed. The
    landed tip came in through a merge's second parent; this one is on the
    target's own first-parent line.
    """
    code, out = _verdict(
        repo, capsys, "--landed-exit",
        "--branch", "empty-branch", "--target", "empty-target",
    )
    assert code == merge_ready.READY, out
    assert "nothing to land" in out
    assert "landed --" not in out

    code, out = _verdict(
        repo, capsys, "--landed-exit",
        "--branch", "landed-branch", "--target", "landed-target",
    )
    assert code == merge_ready.LANDED, out


# --------------------------------------------------------------------------- #
# the split: conflict vs moved baseline
# --------------------------------------------------------------------------- #
def test_a_conflict_asks_for_a_rebase(repo, capsys):
    code, out = _verdict(
        repo, capsys, "--branch", "conflict-branch", "--target", "conflict-target"
    )
    assert code == merge_ready.REBASE, out
    assert "rebase" in out


def test_a_clean_merge_still_demands_a_re_measurement(repo, capsys):
    """The case ``90a07a9`` was: no text conflict, and the merged tree red.

    The two sides here touch different files, so ``merge-tree`` is clean and a
    conflict-only gate would pass. What is stale is the worker's targeted test
    numbers: they were taken on a base the target has since moved off. This is
    the verdict the leader added, and it is deliberately NOT ``REBASE`` -- the
    branch merges fine, so forcing it to move would cost the reviewed tip for
    nothing.
    """
    code, out = _verdict(
        repo, capsys, "--branch", "clean-branch", "--target", "clean-target"
    )
    assert code == merge_ready.REMEASURE, out
    assert "re-measure" in out
    # The cheaper remedy is spelled out where the verdict is read, or the
    # worker rebases by default and the concession is worth nothing.
    assert "tools/preview_land.py --branch clean-branch --base clean-target" in out
    assert "refs/claunch/preview/clean-branch" in out


def test_the_recipe_is_the_one_command_that_measures_the_preview_tree(repo, capsys):
    """``claunch-873ys`` / ``claunch-az237.8.4``: the hint is ``preview_land.py``.

    The five hand-run lines (worktree, merge, sync, changed_tests, update-ref) could
    not be deferred: the gate's runner outlives the root that exits 75, and ``<tmp>``
    was deleted by hand. ``preview_land.py`` does those steps with ``--repo`` and a
    ``uv sync`` of its own, so the hint is one line against the target it judged,
    and the worker is not told to run the targeted tests in its own tree.
    """
    code, out = _verdict(
        repo, capsys, "--branch", "clean-branch", "--target", "clean-target"
    )
    assert code == merge_ready.REMEASURE, out
    lines = [line.strip() for line in out.splitlines()]
    command = ("uv run --no-sync python tools/preview_land.py --branch clean-branch "
               "--base clean-target")
    assert command in lines, out
    assert "--no-defer" not in out and "git worktree add" not in out
    assert "run the targeted tests in <tmp>" not in out


def test_the_docstring_keeps_the_hand_run_recipe_and_names_the_command_that_defers():
    """The module docstring defines what the ref means with the hand-run steps; the
    command that can be deferred is named beside it."""
    doc = merge_ready.__doc__
    assert "uv sync --extra test --directory <tmp>" in doc
    assert "tools/changed_tests.py --repo <tmp> --base <target> --no-defer" in doc
    assert "tools/preview_land.py" in doc
    assert "<run the targeted tests in <tmp>>" not in doc


def test_the_two_failures_do_not_share_an_exit_code(repo, capsys):
    """``awaits.probe`` compares exit codes and ignores output by contract.

    ``cflow/model.py``'s ``Awaits`` says so outright: "The exit code is the
    fact. Output is carried into the signal as evidence and is deliberately
    not part of the comparison." Folded into one code, a branch that went from
    stale to conflicted while it waited would flip nothing and the daemon
    would say nothing -- which is the exact silence this gate exists to break.
    """
    assert merge_ready.REMEASURE != merge_ready.REBASE
    assert merge_ready.CANNOT_TELL not in (merge_ready.REMEASURE, merge_ready.REBASE)


# --------------------------------------------------------------------------- #
# the preview merge: re-measuring without moving the branch
# --------------------------------------------------------------------------- #
def _preview(repo, branch: str, target: str, ref: str) -> str:
    """Build the merge that would actually happen and leave it at ``ref``.

    Exactly the recipe the gate prints, minus the tests -- done with a
    temporary branch rather than a worktree so the test does not depend on
    ``git worktree`` cleanup on Windows.
    """
    _git(repo, "checkout", "-q", "-B", "tmp-preview", target)
    _git(repo, "merge", "-q", "--no-ff", "-m", "preview", branch)
    head = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "update-ref", ref, head)
    _git(repo, "checkout", "-q", "master")
    _git(repo, "branch", "-q", "-D", "tmp-preview")
    return head


def test_a_preview_merge_of_this_pair_clears_the_re_measurement(repo, capsys):
    ref = "refs/claunch/preview/preview-branch"
    head = _preview(repo, "preview-branch", "preview-target", ref)
    code, out = _verdict(
        repo,
        capsys,
        "--branch",
        "preview-branch",
        "--target",
        "preview-target",
        "--preview-ref",
        ref,
    )
    assert code == merge_ready.READY, out
    assert "re-measured" in out
    assert head[:12] in out


def test_a_preview_merge_of_the_old_pair_does_not(repo, capsys):
    """The property the design turns on: the preview goes stale by itself.

    The worker re-measures, the target moves again, and the numbers are stale
    again -- with nobody watching. Pinning the preview to the exact pair means
    the verdict returns to ``re-measure`` on its own, which is what makes the
    ``awaits`` probe worth running at all.
    """
    ref = "refs/claunch/preview/preview-branch"
    _preview(repo, "preview-branch", "preview-target", ref)
    _git(repo, "checkout", "-q", "preview-target")
    _write(repo, "later.py", "w = 3\n")
    _commit(repo, "preview: target moved again")
    _git(repo, "checkout", "-q", "master")

    code, out = _verdict(
        repo,
        capsys,
        "--branch",
        "preview-branch",
        "--target",
        "preview-target",
        "--preview-ref",
        ref,
    )
    assert code == merge_ready.REMEASURE, out


def test_a_green_preview_accepts_an_additive_target_advance(repo, capsys):
    """A target commit may land during a window without spending it twice."""
    ref = "refs/claunch/preview/preview-branch"
    preview = _preview(repo, "preview-branch", "preview-target", ref)
    preview_tree = _git(repo, "rev-parse", f"{preview}^{{tree}}").strip()
    _git(repo, "checkout", "-q", "preview-target")
    _write(repo, "accepted_advance.py", "w = 3\n")
    _commit(repo, "preview: target moved again")
    _git(repo, "checkout", "-q", "master")

    code, out = _verdict(
        repo,
        capsys,
        "--branch",
        "preview-branch",
        "--target",
        "preview-target",
        "--preview-ref",
        ref,
        "--allow-target-advance",
    )
    assert code == merge_ready.READY, out
    assert "target advance is additive" in out


def test_an_interacting_target_advance_still_requires_a_rebase(repo, capsys):
    ref = "refs/claunch/preview/preview-branch"
    preview = _preview(repo, "preview-branch", "preview-target", ref)
    preview_tree = _git(repo, "rev-parse", f"{preview}^{{tree}}").strip()
    _git(repo, "checkout", "-q", "preview-target")
    _write(repo, "mine.py", "changed = True\n")
    _commit(repo, "preview: target changes branch file")
    _git(repo, "checkout", "-q", "master")

    code, out = _verdict(
        repo,
        capsys,
        "--branch",
        "preview-branch",
        "--target",
        "preview-target",
        "--preview-ref",
        ref,
        "--allow-target-advance",
    )
    assert code == merge_ready.REBASE, out


def _fresh_repo(tmp_path, name: str):
    path = tmp_path / name
    path.mkdir()
    _git(path, "init", "-q", "-b", "master")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "t")
    _write(path, "README", "root\n")
    _commit(path, "root")
    return path


def _korean_advance(tmp_path, *, target_text: str):
    """A green preview of a branch with Korean in it, then a target advance
    that also carries Korean -- the shape of every board write here."""
    repo = _fresh_repo(tmp_path, "korean")
    _scenario(
        repo,
        "ko",
        target_adds={"theirs.md": "상대 쪽 첫 변경\n"},
        branch_adds={"mine.md": "이 브랜치의 변경 — 한글\n"},
    )
    ref = "refs/claunch/preview/ko-branch"
    _preview(repo, "ko-branch", "ko-target", ref)
    _git(repo, "checkout", "-q", "ko-target")
    _write(repo, "board.jsonl", target_text)
    _commit(repo, "ko: target moved again")
    _git(repo, "checkout", "-q", "master")
    return repo, ref


def test_a_korean_diff_has_a_patch_id(tmp_path):
    """claunch-xuzcw. The diff was decoded with the locale (cp949 here), the
    reader thread died on the first Korean byte, and the id came back None."""
    repo = _fresh_repo(tmp_path, "ids")
    before = _git(repo, "rev-parse", "HEAD^{tree}").strip()
    _write(repo, "note.md", "이슈 본문 — 한글과 em dash\n")
    _commit(repo, "ko")
    after = _git(repo, "rev-parse", "HEAD^{tree}").strip()
    pid = merge_ready._patch_id(repo, before, after)
    assert pid and len(pid) == 40 and int(pid, 16) >= 0


def test_two_diffs_that_differ_in_undecodable_bytes_hash_apart(tmp_path):
    """The diff reaches patch-id as bytes. Any decoding on the way -- the
    locale's, or a UTF-8 that replaces what it cannot read -- folds 0xfe and
    0xff into one character, and two different diffs would hash alike."""
    repo = _fresh_repo(tmp_path, "bytes")
    root = _git(repo, "rev-parse", "HEAD^{tree}").strip()
    ids = []
    for byte in (b"\xfe", b"\xff"):
        (repo / "raw.txt").write_bytes(b"value " + byte + b"\n")
        _commit(repo, f"raw {byte!r}")
        tree = _git(repo, "rev-parse", "HEAD^{tree}").strip()
        ids.append(merge_ready._patch_id(repo, root, tree))
    assert None not in ids
    assert ids[0] != ids[1]


def test_a_korean_additive_advance_is_still_recognised(tmp_path, capsys):
    repo, ref = _korean_advance(tmp_path, target_text='{"title": "보드 쓰기"}\n')
    code, out = _verdict(
        repo, capsys,
        "--branch", "ko-branch", "--target", "ko-target",
        "--preview-ref", ref, "--allow-target-advance",
    )
    assert code == merge_ready.READY, out
    assert "target advance is additive" in out


def test_ids_that_could_not_be_computed_are_not_equal_ids(tmp_path, capsys, monkeypatch):
    """claunch-xuzcw. Both sides failing to hash used to compare equal, and
    the gate answered 'additive' for an advance it never compared."""
    repo, ref = _korean_advance(tmp_path, target_text='{"title": "보드 쓰기"}\n')
    monkeypatch.setattr(merge_ready, "_patch_id", lambda *a, **k: None)
    code, out = _verdict(
        repo, capsys,
        "--branch", "ko-branch", "--target", "ko-target",
        "--preview-ref", ref, "--allow-target-advance",
    )
    assert code == merge_ready.REMEASURE, out
    assert "additive" not in out


def test_a_ref_that_is_not_a_merge_of_the_pair_is_ignored(repo, capsys):
    """A gate satisfied by any ref at the right name would be no gate at all."""
    ref = "refs/claunch/preview/decoy"
    tip = _git(repo, "rev-parse", "clean-branch").strip()
    _git(repo, "update-ref", ref, tip)
    code, out = _verdict(
        repo,
        capsys,
        "--branch",
        "clean-branch",
        "--target",
        "clean-target",
        "--preview-ref",
        ref,
    )
    assert code == merge_ready.REMEASURE, out


# --------------------------------------------------------------------------- #
# the sweep receipt: the re-measurement was already run
# --------------------------------------------------------------------------- #
def _landing_tree(repo, branch: str, target: str) -> str:
    """The tree ``git merge-tree --write-tree`` says the merge would write."""
    out = _git(repo, "merge-tree", "--write-tree", branch, target)
    return out.strip().splitlines()[0]


def _file_receipt(repo, sha_name: str, **fields) -> Path:
    """A receipt the way ``sweep.py run`` files it, under the test's home.

    The name has to be a full sha plus ``.json``: any other name is refused
    on sight as hand-written, which is the property being borrowed here.
    """
    sweep = merge_ready.sweep
    directory = sweep.receipts_dir(Path(repo))
    directory.mkdir(parents=True, exist_ok=True)
    receipt = {
        "commit": sha_name,
        "tree": fields.pop("tree"),
        "code_tree": fields.pop("code_tree", None),
        "branch": "preview",
        "exit_code": 0,
        "counts": {"passed": 12, "skipped": 1},
        "failures": [],
        "dirty": False,
        "session": "t",
        "finished_at": "2026-08-29T00:00:00+00:00",
        **fields,
    }
    path = directory / f"{sha_name}.json"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    return path


def test_a_green_sweep_receipt_for_the_landing_tree_clears_the_re_measurement(
    repo, capsys
):
    """Board ``claunch-ol3b``: wide answers narrow.

    The leader's preview sweep ran the full suite on the merge commit's tree;
    the branch's targeted selection is a subset of that suite, so the moved
    baseline's question is already answered and asking for it again burns a
    measurement window on a number nobody needs.
    """
    tree = _landing_tree(repo, "clean-branch", "clean-target")
    sha = "a" * 40
    _file_receipt(repo, sha, tree=tree)
    code, out = _verdict(
        repo, capsys, "--branch", "clean-branch", "--target", "clean-target"
    )
    assert code == merge_ready.READY, out
    assert "swept green" in out
    assert f"via the receipt for {sha[:12]}" in out
    assert f"same tree {tree[:12]}" in out
    # Nothing was taken out of this receipt's verdict, so nothing says so.
    assert "known failure" not in out


def test_a_swept_green_receipt_names_the_known_failures_it_excluded(repo, capsys):
    """``counts`` keeps every failure, so a receipt the pool judged green
    past its platform's known failures reads "2 failed": the summary says
    how many were taken out and on which baseline (claunch-i5bqz.11)."""
    tree = _landing_tree(repo, "clean-branch", "clean-target")
    _file_receipt(
        repo, "a" * 40, tree=tree, counts={"passed": 10, "failed": 2},
        known_failures={"excluded": 2, "nodeids": ["t::a", "t::b"],
                        "keys": ["claunch/windows-py3.12"]},
    )
    code, out = _verdict(
        repo, capsys, "--branch", "clean-branch", "--target", "clean-target"
    )
    assert code == merge_ready.READY, out
    lines = out.splitlines()
    at = next(i for i, line in enumerate(lines) if "2 failed, 10 passed" in line)
    assert lines[at + 1] == (
        "  2 known failure(s) excluded (baseline claunch/windows-py3.12)"
    )


def test_a_receipt_for_a_board_only_difference_still_answers(repo, capsys):
    """The weaker rung: the trees differ, but only in ``.beads``.

    The board commit lands after the sweep every round by construction, so a
    gate that demanded byte-identical trees would send the fleet to re-measure
    over a file the suite never reads (the ``claunch-etr7`` instance).
    """
    sweep = merge_ready.sweep
    tree = _landing_tree(repo, "clean-branch", "clean-target")
    code = sweep.code_tree(Path(repo), tree)
    sha = "b" * 40
    _file_receipt(repo, sha, tree="c" * 40, code_tree=code)
    code_, out = _verdict(
        repo, capsys, "--branch", "clean-branch", "--target", "clean-target"
    )
    assert code_ == merge_ready.READY, out
    assert "identical outside" in out


def test_a_receipt_for_another_tree_does_not_answer(repo, capsys):
    """A green run of some other content is not evidence about this landing."""
    _file_receipt(repo, "d" * 40, tree="e" * 40, code_tree="f" * 40)
    code, out = _verdict(
        repo, capsys, "--branch", "clean-branch", "--target", "clean-target"
    )
    assert code == merge_ready.REMEASURE, out
    # The empty answer prints its denominator (claunch-peyn).
    assert "no green sweep receipt for the landing tree" in out


def test_a_red_receipt_does_not_answer(repo, capsys):
    """A receipt that found failures is a verdict, and the verdict is red --
    not a pass for the branch side.
    """
    tree = _landing_tree(repo, "clean-branch", "clean-target")
    _file_receipt(repo, "1" * 40, tree=tree, counts={"passed": 11, "failed": 1})
    code, out = _verdict(
        repo, capsys, "--branch", "clean-branch", "--target", "clean-target"
    )
    assert code == merge_ready.REMEASURE, out


# --------------------------------------------------------------------------- #
# the landing tree measured before the commit (claunch-ary2g.2)
# --------------------------------------------------------------------------- #
def _file_landing_receipt(repo, tip, target="master", **fields):
    """A targeted receipt the way ``preview_land.py --worktree`` leaves it:
    the tree is the landing tree, the run's merge base is the target's tip."""
    ct = merge_ready._load_changed_tests()
    target_tip = _git(repo, "rev-parse", target).strip()
    tree = _git(repo, "merge-tree", "--write-tree", tip, target_tip).strip().splitlines()[0]
    paths = _git(repo, "diff", "--name-only", target_tip, tree).split()
    files = ct.select(repo, paths)
    receipt = {"tree": tree, "selection": files, "deselected": [], "exit_code": 0,
               "counts": {"passed": len(files)},
               ct.REUSE_FIELD: {"tree": tree, "base_commit": target_tip}, **fields}
    path = ct.receipt_path(repo, tree, files)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(receipt), encoding="utf-8")
    return tree


def test_a_landing_tree_receipt_measured_on_the_target_is_the_preview(tmp_path, capsys):
    repo, tip = _layout_repo(
        tmp_path, branch={"src/pkg/alpha.py": "A = 2\n"}, advance={"src/pkg/beta.py": "B = 2\n"},
        receipt=False,
    )
    tree = _file_landing_receipt(repo, tip)
    code, out = _verdict(repo, capsys, "--branch", "cand", "--target", "master")
    assert code == merge_ready.READY, out
    assert f"the landing tree {tree[:12]} was measured before the commit" in out


@pytest.mark.parametrize(
    "fields",
    [{"exit_code": 1, "counts": {"failed": 1}},
     {"deselected": ["tests/test_alpha.py::t"]},
     {"selection": []},
     {"reuse": {"base_commit": "0" * 40}},
     {"reuse": None}],
    ids=["red", "deselected", "smaller-selection", "other-base", "no-base"],
)
def test_a_landing_receipt_that_is_not_the_preview_does_not_count(tmp_path, capsys, fields):
    repo, tip = _layout_repo(
        tmp_path, branch={"src/pkg/alpha.py": "A = 2\n"}, advance={"src/pkg/beta.py": "B = 2\n"},
        receipt=False,
    )
    _file_landing_receipt(repo, tip, **fields)
    code, out = _verdict(repo, capsys, "--branch", "cand", "--target", "master")
    assert code == merge_ready.REMEASURE, out
    assert "no passing targeted receipt for the landing tree" in out


_CUT_OFF = {"seconds": 300.0, "verdict": "cannot_tell",
            "dropped": {"tests/test_mesh.py": {"tests": 40, "predicted_seconds": 90.0}}}


def test_a_landing_receipt_the_budget_cut_off_settles_with_its_note(tmp_path, capsys):
    """claunch-hnv43: a run the time budget ended before any failure exits 2
    and is not green, yet it does not hold the landing back; the verdict says
    the post-landing sweep judges it."""
    repo, tip = _layout_repo(
        tmp_path, branch={"src/pkg/alpha.py": "A = 2\n"}, advance={"src/pkg/beta.py": "B = 2\n"},
        receipt=False,
    )
    _file_landing_receipt(repo, tip, exit_code=2, budget=_CUT_OFF)
    code, out = _verdict(repo, capsys, "--branch", "cand", "--target", "master")
    assert code == merge_ready.READY, out
    assert "budget: cannot tell -- cut off at 300.0s" in out
    assert "(1 module(s) left out by the 300.0s budget)" in out


_WORKER = {"machine": "pool:win-1", "platform": "Windows", "worker": "win-1",
           "worker_id": "w-1", "job_id": "g-7.1"}
_KNOWN = {"excluded": 2, "nodeids": ["tests/t.py::a", "tests/t.py::b"],
          "key": "claunch/windows", "commit": "b" * 40}


def test_a_landing_receipt_a_worker_ran_says_where_and_what_was_excluded(tmp_path, capsys):
    """claunch-i5bqz.9: the verdict stands on another platform's run, so the
    landing evidence names the worker, its platform and the exclusions."""
    repo, tip = _layout_repo(
        tmp_path, branch={"src/pkg/alpha.py": "A = 2\n"}, advance={"src/pkg/beta.py": "B = 2\n"},
        receipt=False,
    )
    _file_landing_receipt(repo, tip, counts={"failed": 2, "passed": 5}, remote=_WORKER,
                          known_failures=_KNOWN)
    code, out = _verdict(repo, capsys, "--branch", "cand", "--target", "master")
    assert code == merge_ready.READY, out
    assert "ran remotely on win-1 (Windows, job g-7.1)" in out
    assert "2 known failure(s) excluded (baseline claunch/windows)" in out


def test_a_local_receipt_has_no_remote_note():
    assert merge_ready.remote_note({"exit_code": 0, "counts": {}}) is None
    assert merge_ready.remote_note({"remote": _WORKER, "known_failures": "tests/known.txt"}) == (
        "ran remotely on win-1 (Windows, job g-7.1)")


def test_a_budget_cut_off_with_a_failure_is_red(tmp_path, capsys):
    repo, tip = _layout_repo(
        tmp_path, branch={"src/pkg/alpha.py": "A = 2\n"}, advance={"src/pkg/beta.py": "B = 2\n"},
        receipt=False,
    )
    _file_landing_receipt(repo, tip, exit_code=1, counts={"failed": 1},
                          budget={**_CUT_OFF, "verdict": "red_at_cutoff"})
    code, out = _verdict(repo, capsys, "--branch", "cand", "--target", "master")
    assert code == merge_ready.REMEASURE, out


def test_a_budget_cut_off_receipt_is_neither_green_nor_reused():
    ct = merge_ready._load_changed_tests()
    cut = {"exit_code": 2, "counts": {}, "budget": _CUT_OFF}
    assert ct.receipt_settles(cut)
    assert not ct.receipt_passes(cut)
    red = {"exit_code": 1, "counts": {"failed": 1}, "budget": {**_CUT_OFF, "verdict": "red_at_cutoff"}}
    assert not ct.receipt_settles(red)
    trimmed = {"exit_code": 0, "counts": {"passed": 3}, "budget": {**_CUT_OFF, "verdict": "trimmed"}}
    assert ct.receipt_passes(trimmed)
    assert merge_ready.budget_note(trimmed) == (
        "budget: 1 module(s) left out by the 300.0s budget; the post-landing sweep judges them"
    )
    assert merge_ready.budget_note({"exit_code": 0, "counts": {}}) is None


def test_a_promoted_sampled_landing_receipt_is_the_preview(tmp_path, capsys):
    """claunch-3j2lj.1: a harness-promoted sampling run files under its own key.

    The receipt the preview leaves for a promoted sampling run is keyed
    ``sampling:<rate>+tail`` -- neither the core key nor the promoted-whole
    ``tail`` -- and the landing lookup reads every key of the landing tree, so
    that green is what the landing stands on, like any other sampled green.
    """
    repo, tip = _landing_layout(tmp_path)
    ct = merge_ready._load_changed_tests()
    tree = _file_landing_receipt(repo, tip)
    (core,) = ct.receipts_dir(repo).glob(f"{tree}-*.json")
    body = json.loads(core.read_text(encoding="utf-8"))
    core.unlink()
    variant = ct.receipt_variant("sampling", "sampling:0.25", True)
    assert variant == "sampling:0.25+tail"
    promoted = ct.receipt_path(repo, tree, body["selection"], variant=variant)
    assert promoted != core
    promoted.write_text(json.dumps({
        **body, "variant": variant, "mode": "sampling", "pass": 1,
        "tail_reason": "harness", "tail_excluded": False,
    }), encoding="utf-8")

    code, out = _verdict(repo, capsys, "--branch", "cand", "--target", "master")
    assert code == merge_ready.READY, out
    assert f"the landing tree {tree[:12]} was measured before the commit" in out


def _landing_layout(tmp_path):
    return _layout_repo(
        tmp_path, branch={"src/pkg/alpha.py": "A = 2\n"}, advance={"src/pkg/beta.py": "B = 2\n"},
        receipt=False,
    )


def _parents(repo, rev):
    return _git(repo, "rev-list", "--parents", "--max-count=1", rev).split()[1:]


def test_a_landing_receipt_hit_leaves_the_preview_ref_it_stands_for(tmp_path, capsys):
    """Review of 750a28c21: the leader's advance checks read the preview ref,
    so the hit writes one -- the landing tree, parents target tip and tip."""
    repo, tip = _landing_layout(tmp_path)
    tree = _file_landing_receipt(repo, tip)
    target_tip = _git(repo, "rev-parse", "master").strip()
    code, out = _verdict(repo, capsys, "--branch", "cand", "--target", "master")
    assert code == merge_ready.READY, out
    ref = f"{merge_ready.PREVIEW_NS}/cand"
    assert f"preview ref {ref} ->" in out
    assert set(_parents(repo, ref)) == {tip, target_tip}
    assert _git(repo, "rev-parse", f"{ref}^{{tree}}").strip() == tree


def test_a_landing_receipt_carries_an_additive_advance_at_the_leader(tmp_path, capsys):
    """The case the ref is for: master moves after the worker's gate answered,
    and the leader's --allow-target-advance passes it as additive."""
    repo, tip = _landing_layout(tmp_path)
    _file_landing_receipt(repo, tip)
    code, out = _verdict(repo, capsys, "--branch", "cand", "--target", "master")
    assert code == merge_ready.READY, out
    _write(repo, "src/pkg/hub.py", "from . import beta\nH = 2\n")
    _commit(repo, "target moves after the worker's gate")
    code, out = _verdict(repo, capsys, "--branch", "cand", "--target", "master",
                         "--allow-target-advance")
    assert code == merge_ready.READY, out
    assert "target advance is additive to green preview" in out


def test_a_preview_ref_on_a_newer_target_is_kept(tmp_path, capsys):
    repo, tip = _landing_layout(tmp_path)
    tree = _file_landing_receipt(repo, tip)
    target_tip = _git(repo, "rev-parse", "master").strip()
    _git(repo, "checkout", "-q", "-b", "newer")
    _write(repo, "src/pkg/hub.py", "from . import beta\nH = 3\n")
    newer = _commit(repo, "a newer target")
    _git(repo, "checkout", "-q", "master")
    ref = f"{merge_ready.PREVIEW_NS}/cand"
    kept = _git(repo, "commit-tree", tree, "-p", newer, "-p", tip, "-m", "newer preview").strip()
    _git(repo, "update-ref", ref, kept)
    code, out = _verdict(repo, capsys, "--branch", "cand", "--target", "master")
    assert code == merge_ready.READY, out
    assert "kept" in out
    assert _git(repo, "rev-parse", ref).strip() == kept
    assert newer != target_tip


def test_a_stale_preview_ref_is_replaced(tmp_path, capsys):
    repo, tip = _landing_layout(tmp_path)
    _file_landing_receipt(repo, tip)
    target_tip = _git(repo, "rev-parse", "master").strip()
    fork = _git(repo, "merge-base", tip, "master").strip()
    ref = f"{merge_ready.PREVIEW_NS}/cand"
    stale = _git(repo, "commit-tree", f"{fork}^{{tree}}", "-p", fork, "-p", tip,
                 "-m", "preview on the old target").strip()
    _git(repo, "update-ref", ref, stale)
    code, out = _verdict(repo, capsys, "--branch", "cand", "--target", "master")
    assert code == merge_ready.READY, out
    assert set(_parents(repo, ref)) == {tip, target_tip}


def test_a_failed_preview_ref_write_for_another_reason_keeps_the_verdict(tmp_path, capsys):
    """claunch-hq7aw scopes the new ``2`` to a missing identity: a write that
    fails for any other reason keeps ``0`` and its printed line, which is the
    contract the other gates read. The bad ref name here fails ``update-ref``
    with an identity configured and resolving.
    """
    repo, tip = _landing_layout(tmp_path)
    _file_landing_receipt(repo, tip)
    code, out = _verdict(repo, capsys, "--branch", "cand", "--target", "master",
                         "--preview-ref", "refs/claunch/preview/bad..name")
    assert code == merge_ready.READY, out
    assert "not written" in out and "cannot tell" not in out


def test_a_preview_ref_fails_as_a_cannot_tell_without_a_git_identity(
        tmp_path, capsys, monkeypatch):
    """The measured case: the daemon starts without ``GIT_CONFIG_GLOBAL``, so
    ``commit-tree`` answered "Author identity unknown" and the gate still said
    ``ready`` (claunch-hq7aw). Nothing is left at the ref, so the answer says
    so."""
    repo, tip = _landing_layout(tmp_path)
    _file_landing_receipt(repo, tip)
    for key in ("user.name", "user.email"):
        _git(repo, "config", "--unset", key)
    # Git for Windows derives a name and address from the Windows account
    # when no config gives one, so removing the config is not enough there;
    # ``useConfigOnly`` turns that guess off on every platform.
    _git(repo, "config", "user.useConfigOnly", "true")
    home = tmp_path / "bare-home"
    home.mkdir()
    for name in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_AUTHOR_NAME",
                 "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(home))

    code, out = _verdict(repo, capsys, "--branch", "cand", "--target", "master")
    assert code == merge_ready.CANNOT_TELL, out
    assert "cannot tell" in out and "not written" in out and "identity" in out
    assert merge_ready._resolve(repo, f"{merge_ready.PREVIEW_NS}/cand") is None


def test_the_preview_ref_is_named_after_the_branch_as_given(tmp_path, capsys):
    """A leader that judges ``origin/<branch>`` derives
    ``PREVIEW_NS/origin/<branch>``; the gate writes the name its caller derives."""
    repo, tip = _landing_layout(tmp_path)
    _file_landing_receipt(repo, tip)
    _git(repo, "update-ref", "refs/remotes/origin/cand", tip)
    code, out = _verdict(repo, capsys, "--branch", "origin/cand", "--target", "master")
    assert code == merge_ready.READY, out
    assert _resolve_ok(repo, f"{merge_ready.PREVIEW_NS}/origin/cand")


def _resolve_ok(repo, ref):
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "-q", ref],
                          capture_output=True).returncode == 0


def test_a_landing_receipt_goes_stale_when_the_target_moves_again(tmp_path, capsys):
    repo, tip = _layout_repo(
        tmp_path, branch={"src/pkg/alpha.py": "A = 2\n"}, advance={"src/pkg/beta.py": "B = 2\n"},
        receipt=False,
    )
    _file_landing_receipt(repo, tip)
    _write(repo, "src/pkg/hub.py", "from . import beta\nH = 2\n")
    _commit(repo, "target moves again")
    code, out = _verdict(repo, capsys, "--branch", "cand", "--target", "master")
    assert code == merge_ready.REMEASURE, out


# --------------------------------------------------------------------------- #
# distance, when a leader wants it to count
# --------------------------------------------------------------------------- #
def test_distance_alone_is_not_a_rebase_by_default(repo, capsys):
    code, _ = _verdict(
        repo, capsys, "--branch", "far-branch", "--target", "far-target"
    )
    assert code == merge_ready.REMEASURE


def test_max_behind_escalates_a_clean_merge_to_a_rebase(repo, capsys):
    """The leader's threshold, with a number in it.

    ``improv-leader``'s written rule was "뒤처짐이 뚜렷하면 (예: master가 수 개
    이상 커밋 앞섬)" -- a threshold with no number, which is what cannot be
    moved into a machine as written. This is where the number goes when a
    leader wants one; off by default.
    """
    code, out = _verdict(
        repo,
        capsys,
        "--branch",
        "far-branch",
        "--target",
        "far-target",
        "--max-behind",
        "1",
    )
    assert code == merge_ready.REBASE, out
    assert "max-behind" in out


# --------------------------------------------------------------------------- #
# not being able to tell is its own answer
# --------------------------------------------------------------------------- #
def test_an_unknown_target_cannot_tell(repo, capsys):
    """Never "ready", and never quietly "not yet" either.

    ``landed_check.py`` set this convention and it is worth keeping: a gate
    that reports "cannot tell" as "no" teaches people to append ``|| true``,
    and a gate that reports it as "yes" is the silent green.
    """
    code, out = _verdict(
        repo, capsys, "--branch", "clean-branch", "--target", "no-such-branch"
    )
    assert code == merge_ready.CANNOT_TELL, out
    assert "cannot tell" in out


def test_an_unknown_branch_cannot_tell(repo, capsys):
    code, out = _verdict(
        repo, capsys, "--branch", "no-such-branch", "--target", "clean-target"
    )
    assert code == merge_ready.CANNOT_TELL, out


# --------------------------------------------------------------------------- #
# which target the gate asks about
# --------------------------------------------------------------------------- #
def test_the_upstream_names_the_target_when_no_flag_does(repo, capsys):
    """A static ``verify`` string cannot know a nested worker's target.

    A worker under the leader integrates into master; a worker stacked under a
    middle worker integrates into its parent's branch. Git already records
    "the branch mine is based on", so the gate asks that before falling back
    to master -- otherwise the one static command in the workflow file would
    demand every stacked worker rebase onto a branch it does not land in.
    """
    _git(repo, "branch", "-q", "--set-upstream-to", "clean-target", "clean-branch")
    try:
        code, out = _verdict(repo, capsys, "--branch", "clean-branch")
        assert code == merge_ready.REMEASURE, out
        assert "clean-target" in out
        assert "(upstream)" in out
    finally:
        _git(repo, "branch", "-q", "--unset-upstream", "clean-branch")


def test_master_is_the_target_when_nothing_says_otherwise(repo, capsys):
    code, out = _verdict(repo, capsys, "--branch", "clean-branch")
    assert "(default)" in out
    assert merge_ready.DEFAULT_TARGET in out


# --------------------------------------------------------------------------- #
# whose branch the gate asks about
# --------------------------------------------------------------------------- #
# The same premise ``landed_check`` carried, failing in the opposite
# direction. Both gates read ``--repo`` default ``.`` -- the directory the
# cflow run was keyed to -- as "my branch". When the run was keyed at the
# repository root while the worker stood in a worktree, ``landed_check``
# answered exit 1 and stopped the round; this one answered exit 0 about a
# branch it had never read, and so stayed quiet. Measured at the root of a
# live repository, by two different routes to the same wrong pass:
#
#     ready: nothing to land -- HEAD is master (3cf8ced92a10)
#     ready: aligned -- target origin/master (upstream) +0 / branch +660
#
# The second is why the check compares branches rather than names: with the
# upstream set, the target arrives spelled ``origin/master`` and an equality
# test against ``master`` does not fire.
from claude_launcher import posix_shell  # noqa: E402
from claude_launcher.cflow import checkout  # noqa: E402


def _root_and_worktree(tmp_path_factory, label):
    """A repo on ``master``; the candidate branch is in a linked worktree."""
    root = tmp_path_factory.mktemp(label)
    _git(root, "init", "-b", "master")
    _identity(root)
    _write(root, "base.py", "base = 1\n")
    _commit(root, "base")
    wt = root.parent / (root.name + "-wt")
    _git(root, "worktree", "add", "-b", "feature", str(wt))
    _write(wt, "mine.py", "x = 1\n")
    _commit(wt, "work")
    return root, wt


def test_standing_on_the_integration_target_is_not_a_pass(
    tmp_path_factory, capsys
):
    root, _ = _root_and_worktree(tmp_path_factory, "on-target")
    code, out = _verdict(root, capsys)
    assert code == merge_ready.CANNOT_TELL, out
    assert "integration target itself" in out


def test_the_target_arriving_as_a_remote_name_still_fires(
    tmp_path_factory, capsys
):
    """``master`` tracking ``origin/master`` is one branch under two names.

    This spelling is what a real checkout has, and it is the one the first
    version of the check missed -- it compared the names for equality, so the
    gate went on to read ``behind == 0`` and print ``ready: aligned``.
    """
    root, _ = _root_and_worktree(tmp_path_factory, "upstream")
    clone = root.parent / (root.name + "-clone")
    _git(root, "clone", str(root), str(clone))
    assert "origin/master" in _git(clone, "rev-parse", "--abbrev-ref", "master@{upstream}")
    code, out = _verdict(clone, capsys)
    assert code == merge_ready.CANNOT_TELL, out
    assert "integration target itself" in out


def test_a_branch_cut_and_not_committed_on_is_still_ready(
    tmp_path_factory, capsys
):
    """The case the ``tip == target_tip`` shortcut was written for.

    It must keep answering ``ready``: this checkout holds a real candidate
    branch, it simply has nothing on it yet. Only a checkout standing on the
    target itself is the ill-posed question.
    """
    root, _ = _root_and_worktree(tmp_path_factory, "fresh-cut")
    _git(root, "checkout", "-b", "fresh")
    code, out = _verdict(root, capsys)
    assert code == merge_ready.READY, out
    assert "nothing to land" in out


def test_head_is_the_tree_the_command_was_run_in(
    tmp_path_factory, monkeypatch, capsys
):
    """``--branch HEAD`` names the tree the gate runs in, not the session's.

    The daemon registers a checkout for the session, and that checkout is the
    wrong tree for this question whenever the run is keyed at a workspace root
    while the round's branch lives in another repository's worktree: measured
    that way the gate read an unrelated HEAD and answered ``ready: nothing to
    land``, exit 0 (gds6-zvwm.3.3 -- the third sighting of this shape).
    """
    _, wt = _root_and_worktree(tmp_path_factory, "cwd-wins")
    elsewhere = _another_repository(tmp_path_factory, "cwd-elsewhere")
    monkeypatch.setattr(
        checkout, "own_checkout", lambda *a, **k: (str(elsewhere), checkout.SESSION)
    )
    monkeypatch.chdir(wt)
    code = merge_ready.main([])
    out = capsys.readouterr()
    assert code == merge_ready.READY, out.out + out.err
    assert "aligned" in out.out


def test_head_falls_back_to_the_session_checkout_outside_a_worktree(
    tmp_path_factory, monkeypatch, capsys
):
    """A directory that is not a git working tree answers nothing, so the
    session's checkout keeps the question -- the answer this always gave."""
    _, wt = _root_and_worktree(tmp_path_factory, "outside-a-tree")
    plain = tmp_path_factory.mktemp("plain-dir")
    monkeypatch.setattr(
        checkout, "own_checkout", lambda *a, **k: (str(wt), checkout.SESSION)
    )
    monkeypatch.chdir(plain)
    code = merge_ready.main([])
    out = capsys.readouterr()
    assert code == merge_ready.READY, out.out + out.err
    assert "aligned" in out.out


def test_standing_on_the_target_in_the_run_directory_says_so(
    tmp_path_factory, monkeypatch, capsys
):
    """The inversion the rule brings: when the command's own tree IS the
    target, HEAD is that tree and "did it land" has no answer. The gate used
    to answer ``nothing to land`` here (confident, and about the wrong tree);
    it now names the real cause."""
    root, wt = _root_and_worktree(tmp_path_factory, "keyed-away")
    monkeypatch.setattr(
        checkout, "own_checkout", lambda *a, **k: (str(wt), checkout.SESSION)
    )
    monkeypatch.chdir(root)
    code = merge_ready.main([])
    out = capsys.readouterr()
    assert code == merge_ready.CANNOT_TELL, out.out + out.err
    assert "integration target itself" in out.err


def test_an_explicit_repo_still_wins_over_the_run_directory(
    tmp_path_factory, monkeypatch, capsys
):
    """``--repo`` names the tree to answer for; the command's own directory
    is a default, not a precedence."""
    _, wt = _root_and_worktree(tmp_path_factory, "explicit-vs-cwd")
    root, _ = _root_and_worktree(tmp_path_factory, "cwd-on-target")
    monkeypatch.chdir(root)
    code, out = _verdict(wt, capsys)
    assert code == merge_ready.READY, out
    assert "aligned" in out


def test_an_explicit_repo_survives_the_lookup_failing(
    tmp_path_factory, monkeypatch, capsys
):
    _, wt = _root_and_worktree(tmp_path_factory, "explicit")

    def boom(*a, **k):
        raise RuntimeError("no daemon")

    monkeypatch.setattr(checkout, "own_checkout", boom)
    code, out = _verdict(wt, capsys)
    assert code == merge_ready.READY, out


# --------------------------------------------------------------------------- #
# the branch is in another repository
#
# The same defect one layer out (gds6-zvwm.3.1). A cflow run keyed at a
# workspace root -- a gds6 session landing code in claunch -- resolves its own
# checkout perfectly well; that checkout just does not have the branch. The
# gate then answered "cannot tell: no commit 's6912-...' in <this repo>": true,
# and useless, because the branch was two repositories away. The daemon's
# worktree inventory is the only map of the rest of the fleet, so the gate asks
# git which of the repositories it names holds the branch.
# --------------------------------------------------------------------------- #
def _another_repository(tmp_path_factory, label, branch="elsewhere-feature"):
    """A second repository that has ``branch`` and is not checked out on it."""
    other = tmp_path_factory.mktemp(label)
    _git(other, "init", "-q", "-b", "master")
    _identity(other)
    _write(other, "base.py", "base = 1\n")
    _commit(other, "base")
    _git(other, "checkout", "-q", "-b", branch)
    _write(other, "mine.py", "x = 1\n")
    _commit(other, "work")
    _git(other, "checkout", "-q", "master")
    return other


def _inventory(*roots):
    """What ``landed_check._record_worktrees`` returns: flattened rows."""
    return (
        [
            {"root": str(r), "path": str(r), "branch": None, "head": "",
             "sessions": []}
            for r in roots
        ],
        "",
    )


def _verdict_here(capsys, *argv):
    """Run the gate the way a run does -- no ``--repo``, so the resolution runs."""
    code = merge_ready.main([*argv])
    out = capsys.readouterr()
    return code, (out.out + out.err)


def test_a_branch_in_another_repository_is_measured_there(
    tmp_path_factory, monkeypatch, capsys
):
    holder, _ = _root_and_worktree(tmp_path_factory, "holder")
    elsewhere = _another_repository(tmp_path_factory, "elsewhere-repo")
    monkeypatch.setattr(
        checkout, "own_checkout", lambda *a, **k: (str(elsewhere), "run cwd")
    )
    from claude_launcher.gates import landed_check

    monkeypatch.setattr(
        landed_check, "_record_worktrees", lambda: _inventory(elsewhere, holder)
    )
    code, out = _verdict_here(capsys, "--branch", "feature")
    # The answer is the holder's: ``elsewhere`` has no ``feature`` at all, so
    # "aligned" can only have been measured in the repository that does.
    assert code == merge_ready.READY, out
    assert "aligned" in out and "clean-target" not in out


def test_two_repositories_holding_the_same_branch_name_are_not_guessed(
    tmp_path_factory, monkeypatch, capsys
):
    """A branch name shared by two repositories is not a coin to flip.

    ``s<session>-...`` names are all but unique, but "all but" is not the
    property a gate needs: measuring the wrong repository answers about a
    branch nobody asked about, and the caller cannot tell it happened.
    """
    first, _ = _root_and_worktree(tmp_path_factory, "twin-a")
    second = _another_repository(tmp_path_factory, "twin-b", branch="feature")
    elsewhere = _another_repository(tmp_path_factory, "twin-c")
    monkeypatch.setattr(
        checkout, "own_checkout", lambda *a, **k: (str(elsewhere), "run cwd")
    )
    from claude_launcher.gates import landed_check

    monkeypatch.setattr(
        landed_check, "_record_worktrees",
        lambda: _inventory(elsewhere, first, second),
    )
    code, out = _verdict_here(capsys, "--branch", "feature")
    assert code == merge_ready.CANNOT_TELL, out
    assert str(first) in out and str(second) in out


def test_an_explicit_repo_is_not_overridden_by_a_branch_elsewhere(
    tmp_path_factory, monkeypatch, capsys
):
    """``--repo`` names the tree to answer for; a gate that quietly measured
    another repository would be worse than one that refuses."""
    holder, _ = _root_and_worktree(tmp_path_factory, "explicit-holder")
    elsewhere = _another_repository(tmp_path_factory, "explicit-elsewhere")
    from claude_launcher.gates import landed_check

    monkeypatch.setattr(
        landed_check, "_record_worktrees", lambda: _inventory(elsewhere, holder)
    )
    code, out = _verdict(elsewhere, capsys, "--branch", "feature")
    assert code == merge_ready.CANNOT_TELL, out
    assert "the branch lives in another repository" not in out


# --------------------------------------------------------------------------- #
# the tree the merge runs in
#
# Everything above asks about two commits. A merge happens in a working tree,
# and git refuses to start one whose result would write a file that tree is
# dirty on -- no conflict, nothing the branch's owner can fix, and the gate
# used to answer 0 straight through it. It bit two consecutive integration
# rounds in this repository (board
# ``claunch-merge-ready-dirty-checkout-7w7g``), found by hand both times.
#
# The refusal rule these pin was measured, not assumed (git 2.48.1): a merge
# that updates ``a.py`` is refused when ``a.py`` is locally modified, runs
# when an untouched ``b.py`` is modified, is refused when an untracked file
# sits where the merge would create one, and is refused even when the local
# edit is byte-identical to what the merge would write. So the predicate is a
# path-set intersection and nothing else.
# --------------------------------------------------------------------------- #
def test_a_dirty_file_the_merge_writes_stops_a_branch_that_is_otherwise_ready(
    repo, checkout_tree, capsys
):
    """The positive control, and the whole reason this option exists.

    ``tree-branch`` is aligned -- the target never moved, so every check above
    this one passes and the old gate answered ``0``. The merge cannot start.
    """
    _write(checkout_tree, "written.py", "x = LOCAL\n")
    code, out = _verdict(
        repo,
        capsys,
        "--branch",
        "tree-aligned",
        "--target",
        "tree-target",
        "--checkout",
        str(checkout_tree),
    )
    assert code == merge_ready.DIRTY_CHECKOUT, out
    assert "written.py" in out
    # the branch side really was ready: this is not a rebase or a re-measure
    assert "ready: aligned" in out


def test_an_untracked_file_in_the_way_stops_it_too(repo, checkout_tree, capsys):
    """git refuses on untracked files as well, with a different message.

    Reading only tracked modifications would pass this, and the merge would
    still be refused -- ``The following untracked working tree files would be
    overwritten by merge``.
    """
    _write(checkout_tree, "made.py", "something else\n")
    code, out = _verdict(
        repo,
        capsys,
        "--branch",
        "tree-aligned",
        "--target",
        "tree-target",
        "--checkout",
        str(checkout_tree),
    )
    assert code == merge_ready.DIRTY_CHECKOUT, out
    assert "made.py" in out


def test_a_dirty_file_the_merge_never_touches_is_not_in_the_way(
    repo, checkout_tree, capsys
):
    """First negative control: dirty is not the question, *which files* is.

    A gate that answered ``4`` for any dirty tree would be useless here --
    this repository's shared checkout is almost never completely clean.
    """
    _write(checkout_tree, "untouched.py", "y = LOCAL\n")
    code, out = _verdict(
        repo,
        capsys,
        "--branch",
        "tree-aligned",
        "--target",
        "tree-target",
        "--checkout",
        str(checkout_tree),
    )
    assert code == merge_ready.READY, out
    assert "untouched.py" not in out
    # rule 1 of claunch-peyn: the empty answer carries its denominator, so
    # "nothing blocked" cannot be confused with "nothing was looked at"
    assert "0 of 2 blocked" in out
    assert "1 dirty entry" in out


def test_a_staged_change_to_an_untouched_file_stops_the_merge_all_the_same(
    repo, checkout_tree, capsys
):
    """The index is not a per-path question, and the intersection missed that.

    Measured on git 2.48.1, the same tree and the same file, twice:

    * ``untouched.py`` modified in the working tree -> the merge runs
      (the test above)
    * ``untouched.py`` modified **and staged** -> ``error: Your local changes
      to the following files would be overwritten by merge``, exit 2

    ``untouched.py`` is not in the merge's path set either time, so the
    intersection this check was built on answers ``0 of 2 blocked`` for both
    -- and the second one is a merge that cannot start. Board
    ``claunch-tsh7``: the gate answered ``0`` for ``s390-codex-enter`` while
    another session had two unrelated files staged in the shared checkout,
    and ``git merge`` refused on exactly those two.

    A ``--no-ff`` merge is what this repository lands with (``improv-leader``
    and the ``stack`` sub run both spell it out), and it requires the whole index to
    match ``HEAD`` before it will begin. So a staged entry blocks whatever
    path it sits on.
    """
    _write(checkout_tree, "untouched.py", "y = LOCAL\n")
    _git(checkout_tree, "add", "untouched.py")
    code, out = _verdict(
        repo,
        capsys,
        "--branch",
        "tree-aligned",
        "--target",
        "tree-target",
        "--checkout",
        str(checkout_tree),
    )
    assert code == merge_ready.DIRTY_CHECKOUT, out
    assert "untouched.py" in out
    # and it says *why* this one blocks, because the reader who goes looking
    # for untouched.py in the merge's diff will not find it there
    assert "staged" in out
    # the branch side really was ready -- same as the positive control above
    assert "ready: aligned" in out


def test_a_staged_entry_is_reported_apart_from_the_files_the_merge_writes(
    repo, checkout_tree, capsys
):
    """Two blockers, two reasons, and the report keeps them apart.

    ``written.py`` is in the merge's path set and ``untouched.py`` is not.
    Both stop the merge and the remedies are identical, but a report that
    merged them into one list would tell the reader that ``untouched.py`` is
    a file this merge writes -- which is the fact they would go and check.
    """
    _write(checkout_tree, "written.py", "x = LOCAL\n")
    _write(checkout_tree, "untouched.py", "y = LOCAL\n")
    _git(checkout_tree, "add", "untouched.py")
    code, out = _verdict(
        repo,
        capsys,
        "--branch",
        "tree-aligned",
        "--target",
        "tree-target",
        "--checkout",
        str(checkout_tree),
    )
    assert code == merge_ready.DIRTY_CHECKOUT, out
    assert "written.py" in out
    assert "untouched.py" in out
    # the merge writes two files and exactly one of them is dirty; the staged
    # entry is counted on its own line rather than folded into that ratio
    assert "1 of 2" in out
    assert "1 staged" in out


def test_the_workers_own_dirty_worktree_does_not_change_the_verdict(
    repo, checkout_tree, capsys
):
    """Second negative control, and the one that decides the default.

    This same script is the worker's alignment gate, run from the worker's
    own worktree -- which is dirty *because the worker is working*. If the
    tree check were on by default, every worker in the mesh would be answered
    ``4`` for doing its job and the step this gate exists to open would never
    open. The same tree, the same dirt, the same branch: the only difference
    is the flag.
    """
    _write(checkout_tree, "written.py", "x = LOCAL\n")

    without = _verdict(
        checkout_tree, capsys, "--branch", "tree-aligned", "--target", "tree-target"
    )
    assert without[0] == merge_ready.READY, without[1]
    assert "dirty" not in without[1]

    with_flag = _verdict(
        checkout_tree,
        capsys,
        "--branch",
        "tree-aligned",
        "--target",
        "tree-target",
        "--checkout",
        str(checkout_tree),
    )
    assert with_flag[0] == merge_ready.DIRTY_CHECKOUT, with_flag[1]


def test_the_live_shape_only_the_overlapping_files_are_named(
    repo, checkout_tree, capsys
):
    """Third negative control: the condition that was actually standing.

    The round this was filed in had another session holding 19 uncommitted
    entries in the checkout master sits in, of which four were files the
    pending merge writes. What the gate has to do there is name those four
    and not the other fifteen -- a verdict that dumped the whole dirty list
    would send the reader after files nobody has to touch.
    """
    _write(checkout_tree, "written.py", "x = LOCAL\n")
    _write(checkout_tree, "made.py", "in the way\n")
    _write(checkout_tree, "untouched.py", "y = LOCAL\n")
    _write(checkout_tree, "unrelated.py", "nobody cares\n")
    code, out = _verdict(
        repo,
        capsys,
        "--branch",
        "tree-aligned",
        "--target",
        "tree-target",
        "--checkout",
        str(checkout_tree),
    )
    assert code == merge_ready.DIRTY_CHECKOUT, out
    assert "2 of 2" in out
    assert "4 dirty entry" in out
    assert "written.py" in out and "made.py" in out
    assert "untouched.py" not in out and "unrelated.py" not in out


def test_the_tree_is_found_from_the_target_when_no_path_is_given(
    repo, checkout_tree, capsys
):
    """``--checkout`` bare: git knows which worktree holds the target.

    Passing a path means the caller is remembering where the target lives,
    and that memory is the thing that goes stale -- master moves between
    checkouts and an integration branch is often checked out nowhere at all.
    """
    _write(checkout_tree, "written.py", "x = LOCAL\n")
    code, out = _verdict(
        repo,
        capsys,
        "--branch",
        "tree-aligned",
        "--target",
        "tree-target",
        "--checkout",
        merge_ready.DERIVE_FROM_TARGET,
    )
    assert code == merge_ready.DIRTY_CHECKOUT, out
    assert "written.py" in out


def test_a_target_no_checkout_holds_is_not_measured_and_does_not_pass(repo, capsys):
    """No worktree on the target: the check did not run, so it is not green.

    This answered ``READY`` first, with "no working tree can refuse this
    merge", and that sentence claims more than was measured -- a tree that
    does not hold the target *now* can be switched onto it later and refuse
    then. Rule 3 of ``claunch-peyn`` is the one that settles it: a check that
    did not run does not count towards a green, and the count of what did not
    run belongs in the output.

    The denominator survives the change (rule 1): "none of N worktree(s)"
    says how many were examined to reach the empty answer.
    """
    code, out = _verdict(
        repo,
        capsys,
        "--branch",
        "aligned-branch",
        "--target",
        "aligned-target",
        "--checkout",
        merge_ready.DERIVE_FROM_TARGET,
    )
    assert code == merge_ready.CANNOT_TELL, out
    assert "worktree(s) has aligned-target checked out" in out
    assert "none of 2" in out
    # and it says what would answer it, rather than only what it could not do
    assert "--checkout <path>" in out


def test_a_merge_that_writes_nothing_needs_no_tree(repo, capsys):
    """The one case where a missing checkout really is a pass, measured.

    ``landed-branch`` is already inside its target, so the merge writes no
    files at all -- and a merge that writes nothing cannot be refused by any
    working tree, whether or not one is standing on the target. Separating
    this from the case above keeps the honest ``2`` from firing on every
    already-landed branch, which is common enough that folding the two would
    make the verdict noise.
    """
    code, out = _verdict(
        repo,
        capsys,
        "--branch",
        "landed-branch",
        "--target",
        "landed-target",
        "--checkout",
        merge_ready.DERIVE_FROM_TARGET,
    )
    assert code == merge_ready.READY, out
    assert "writes 0 files" in out


def test_removing_the_worktree_changes_the_answer_on_the_same_commits(
    repo, checkout_tree, capsys
):
    """This verdict is a function of live trees, not of commits.

    Every other answer this gate gives is decided by two commits, so quoting
    one later is quoting something that is either still true or visibly stale
    from the hashes. This one is decided by who is standing where and what
    they have not committed, so the same code and the same two commits give
    different answers minutes apart. Measured in the real repository during
    the round this was written: ``4``, then ``0``, because a worktree was
    removed in between.

    The test pins the property rather than a remedy, because there is no
    remedy -- what it demands is that a ``checkout:`` line be cited with the
    time it was printed.
    """
    _write(checkout_tree, "written.py", "x = LOCAL\n")
    blocked, blocked_out = _verdict(
        repo,
        capsys,
        "--branch",
        "tree-aligned",
        "--target",
        "tree-target",
        "--checkout",
        str(checkout_tree),
    )
    assert blocked == merge_ready.DIRTY_CHECKOUT, blocked_out

    _git(checkout_tree, "checkout", "-q", "--", ".")
    cleared, cleared_out = _verdict(
        repo,
        capsys,
        "--branch",
        "tree-aligned",
        "--target",
        "tree-target",
        "--checkout",
        str(checkout_tree),
    )
    assert cleared == merge_ready.READY, cleared_out


def test_a_checkout_that_is_not_one_is_refused_rather_than_passed(
    repo, tmp_path, capsys
):
    """Rule 2 of ``claunch-peyn``: an input it cannot read is not a pass.

    The cheap failure here would be an unreadable path producing an empty
    dirty set and therefore an empty intersection -- exit ``0``, output
    indistinguishable from a clean tree.
    """
    code, out = _verdict(
        repo,
        capsys,
        "--branch",
        "tree-aligned",
        "--target",
        "tree-target",
        "--checkout",
        str(tmp_path / "no-such-tree"),
    )
    assert code == merge_ready.CANNOT_TELL, out
    assert "not a git checkout" in out


def test_a_not_ready_verdict_keeps_its_code_and_still_reports_the_tree(
    repo, checkout_tree, capsys
):
    """A conflict is still a conflict, and the dirty tree still gets said.

    The two are independent problems with different owners: the branch's
    owner fixes the conflict, and only the session holding the uncommitted
    work can clear the tree. Holding the tree finding back until the branch
    side happens to be ready would rebuild the delay this whole option exists
    to remove -- both times the gap bit, the cost was the hours between the
    gate answering and somebody running ``git status`` on a hunch.
    """
    _write(checkout_tree, "written.py", "x = LOCAL\n")
    code, out = _verdict(
        repo,
        capsys,
        "--branch",
        "tree-branch",
        "--target",
        "tree-target",
        "--checkout",
        str(checkout_tree),
    )
    assert code == merge_ready.REMEASURE, out
    assert "also, the working tree this merge would run in" in out
    assert "written.py" in out
    assert "second, independent problem" in out


def test_the_note_beside_a_not_ready_verdict_is_never_an_empty_heading(
    repo, checkout_tree, capsys
):
    """A clean tree and an unexamined tree must not print the same thing.

    The note prints a heading and then what it found, and the heading is on
    stdout. So a body that went to stderr -- or that was empty because there
    was nothing to say -- would leave a reader with a heading and nothing
    under it, which reads as a tree that was examined and found clean. That
    is rule 1 of ``claunch-peyn`` (an empty answer carries its denominator)
    landing one step away from where it was first fixed.

    Three states, three outputs: not asked -> no heading at all; asked and
    clean -> the heading and a count out of a total; asked and blocked ->
    the heading and the files.
    """
    not_asked = _verdict(
        repo, capsys, "--branch", "tree-branch", "--target", "tree-target"
    )
    assert not_asked[0] == merge_ready.REMEASURE, not_asked[1]
    assert "also, the working tree" not in not_asked[1]

    # asked, and the tree is clean: still says so, with the denominator
    clean = _verdict(
        repo,
        capsys,
        "--branch",
        "tree-branch",
        "--target",
        "tree-target",
        "--checkout",
        str(checkout_tree),
    )
    assert clean[0] == merge_ready.REMEASURE, clean[1]
    assert "also, the working tree" in clean[1]
    assert "blocked" in clean[1]
    assert "0 dirty entry" in clean[1]


def test_every_answer_the_tree_check_can_give_says_something(repo, checkout_tree):
    """No route through the tree check returns without a line to print.

    The property the test above pins for one route, held for all of them:
    the pair of line lists is never both empty, so the heading can never be
    the whole output.
    """
    tip = _git(repo, "rev-parse", "tree-aligned").strip()
    cases = [
        (str(checkout_tree), "tree-target"),  # a real tree
        (merge_ready.DERIVE_FROM_TARGET, "tree-target"),  # found from the target
        (merge_ready.DERIVE_FROM_TARGET, "aligned-target"),  # held by no tree
        (str(repo / "not-a-tree"), "tree-target"),  # unreadable
    ]
    for where, target in cases:
        _code, out, err = merge_ready._checkout_check(
            repo, where, "tree-aligned", target, tip
        )
        assert out or err, f"{where} / {target} answered with nothing"


def test_a_conflict_keeps_exit_three_and_the_tree_check_says_it_cannot_answer(
    repo, checkout_tree, capsys
):
    """The other not-ready code: ``3`` stays ``3``, and the tree check says why
    it has nothing.

    Measured, and not what was expected when this test was written. A
    conflicting merge has no result tree, so "which files would this merge
    write" has no answer for it -- the check cannot be run here at all,
    however dirty the tree is. What matters is that it says so instead of
    printing nothing: a silent note under its own heading would read as a
    tree that was examined and found clean, which is the exact defect this
    whole option was written against.
    """
    _write(checkout_tree, "written.py", "x = LOCAL\n")
    code, out = _verdict(
        repo,
        capsys,
        "--branch",
        "tree-conflict",
        "--target",
        "tree-target",
        "--checkout",
        str(checkout_tree),
    )
    assert code == merge_ready.REBASE, out
    assert "also, the working tree this merge would run in" in out
    assert "could not work out which files the merge writes" in out
    assert "reports the merge conflicts" in out


def test_the_five_checkout_answers_are_all_distinguishable_in_the_record(
    repo, checkout_tree
):
    """Every state this check can reach leaves a different record.

    The exit code is not enough on its own: two of these five are ``0`` and
    two are ``2``, and that is correct -- ``0`` means the merge can start and
    ``2`` means this gate did not measure it, whatever the reason. What must
    not collapse is the *record*, because that is what somebody reads back
    later when they are asking why a green was green.

    The shape of the question comes from ``claunch-64hs`` (worker-64hs, this
    round): a red-because-the-write-failed receipt and a red-because-it-was-
    always-red receipt came out byte-identical, so the gate answered both the
    same way and the only trace of the difference was a warning on stderr --
    which the gate does not read and which dies with the terminal. Checking
    "does it go green" would not have found that; checking "do the two
    records differ" is what found it.

    Limit, stated rather than papered over: this gate writes no file, so its
    whole record is the exit code and the printed lines. There is no
    persisted artifact to compare byte-for-byte the way 64hs could, and
    nothing here pins what a *reader* does with the lines.
    """
    tip = _git(repo, "rev-parse", "tree-aligned").strip()
    seen = {}

    def record(label, where, target):
        code, out, err = merge_ready._checkout_check(
            repo, where, "tree-aligned", target, tip
        )
        seen[label] = (code, "\n".join(out + err))

    # 1. a tree holds the target and is dirty on a file the merge writes
    _write(checkout_tree, "written.py", "x = LOCAL\n")
    record("found-dirty", str(checkout_tree), "tree-target")

    # 2. the same tree, clean
    _git(checkout_tree, "checkout", "-q", "--", ".")
    record("found-clean", str(checkout_tree), "tree-target")

    # 3. no tree holds the target, and the merge does write files
    record("absent-writes", merge_ready.DERIVE_FROM_TARGET, "aligned-target")

    # 4. no tree holds the target, and the merge writes nothing
    landed = _git(repo, "rev-parse", "landed-branch").strip()
    code, out, err = merge_ready._checkout_check(
        repo, merge_ready.DERIVE_FROM_TARGET, "landed-branch", "landed-target", landed
    )
    seen["absent-empty"] = (code, "\n".join(out + err))

    # 5. a path was named and it is not a checkout at all
    record("not-a-checkout", str(repo / "nowhere"), "tree-target")

    assert seen["found-dirty"][0] == merge_ready.DIRTY_CHECKOUT, seen["found-dirty"]
    assert seen["found-clean"][0] == merge_ready.READY, seen["found-clean"]
    assert seen["absent-writes"][0] == merge_ready.CANNOT_TELL, seen["absent-writes"]
    assert seen["absent-empty"][0] == merge_ready.READY, seen["absent-empty"]
    assert seen["not-a-checkout"][0] == merge_ready.CANNOT_TELL, seen["not-a-checkout"]

    texts = {label: text for label, (_code, text) in seen.items()}
    for label, text in texts.items():
        assert text.strip(), f"{label} left no record at all"
    assert len(set(texts.values())) == len(texts), (
        "two states left the same record: "
        + repr({k: v[:80] for k, v in texts.items()})
    )

    # and the two pairs that share an exit code say which is which in words,
    # since the code alone cannot carry it
    assert "blocked" in texts["found-clean"]
    assert "writes 0 files" in texts["absent-empty"]
    assert "none of" in texts["absent-writes"]
    assert "not a git checkout" in texts["not-a-checkout"]


# --------------------------------------------------------------------------- #
# --fetch: the target is a remote base that moves on the remote
# --------------------------------------------------------------------------- #
def _build_remote_base(tmp_path):
    """A worker clone with upstream ``ghe/master``, and master advanced on the
    remote by somebody else -- what improv-worker-remote's wait probe faces."""
    bare = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "-b", "master", str(bare))
    worker = tmp_path / "worker"
    _git(tmp_path, "init", "-b", "master", str(worker))
    _identity(worker)
    _write(worker, "base.txt", "base\n")
    _git(worker, "add", "base.txt")
    _git(worker, "commit", "-q", "-m", "base")
    _git(worker, "remote", "add", "ghe", str(bare))
    _git(worker, "push", "-q", "ghe", "master:refs/heads/master")
    _git(worker, "checkout", "-q", "-b", "feature")
    _write(worker, "work.txt", "work\n")
    _git(worker, "add", "work.txt")
    _git(worker, "commit", "-q", "-m", "work")
    _git(worker, "fetch", "-q", "ghe")
    _git(worker, "branch", "-q", "--set-upstream-to=ghe/master")
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(bare), str(other))
    _identity(other)
    _write(other, "other.txt", "other\n")
    _git(other, "add", "other.txt")
    _git(other, "commit", "-q", "-m", "other")
    _git(other, "push", "-q", "origin", "master:refs/heads/master")
    return worker


def test_fetch_sees_a_remote_base_that_moved(tmp_path, capsys):
    worker = _build_remote_base(tmp_path)
    # without a fetch the stale ghe/master still reads as aligned
    assert _run(worker) == merge_ready.READY
    capsys.readouterr()
    # with it the moved baseline is what the probe reports
    code = _run(worker, "--fetch")
    out = capsys.readouterr().out
    assert code == merge_ready.REMEASURE, out
    assert "ghe/master (upstream)" in out


def test_fetch_of_a_local_only_target_cannot_tell(repo, capsys):
    code = _run(repo, "--branch", "clean-branch", "--target", "clean-target", "--fetch")
    assert code == merge_ready.CANNOT_TELL
    assert "not a remote-tracking branch" in capsys.readouterr().err


def test_fetch_if_remote_takes_a_local_target_without_refusing(repo, capsys):
    """improv-worker-v2's merge-measure probe runs one command for every
    landing medium (claunch-1uvx5.5): a local target is measured as is."""
    plain = _run(repo, "--branch", "clean-branch", "--target", "clean-target")
    capsys.readouterr()
    code = _run(repo, "--branch", "clean-branch", "--target", "clean-target",
                "--fetch-if-remote")
    assert code == plain != merge_ready.CANNOT_TELL
    assert "not a remote-tracking branch" not in capsys.readouterr().err


def test_fetch_if_remote_fetches_a_remote_target(tmp_path, capsys):
    worker = _build_remote_base(tmp_path)
    code = _run(worker, "--fetch-if-remote")
    out = capsys.readouterr().out
    assert code == merge_ready.REMEASURE, out


# --------------------------------------------------------------------------- #
# an advance the candidate's tests do not read (claunch-qwp1g)
# --------------------------------------------------------------------------- #
# A miniature of this repository's layout, so changed_tests.py's own rules do
# the selecting: alpha and beta are read by their same-named tests, and hub
# imports beta, so test_hub is one import hop from beta.
_LAYOUT = {
    "src/pkg/__init__.py": "",
    "src/pkg/alpha.py": "A = 1\n" + "\n" * 6 + "Z = 0\n",
    "src/pkg/beta.py": "B = 1\n",
    "src/pkg/hub.py": "from . import beta\n",
    "tests/test_alpha.py": "from pkg import alpha\n",
    "tests/test_beta.py": "from pkg import beta\n",
    "tests/test_hub.py": "from pkg import hub\n",
    "notes/free.txt": "nobody reads this\n",
}


def _layout_repo(tmp_path, *, branch: dict, advance=None, receipt: bool = True):
    """master advanced past a branch; a green receipt for the branch's tip.

    ``advance`` edits the target after the fork: ``{path: text}`` writes,
    ``{path: None}`` deletes. Returns ``(repo, tip)``.
    """
    repo = _fresh_repo(tmp_path, "layout")
    for path, text in _LAYOUT.items():
        _write(repo, path, text)
    _commit(repo, "layout")
    _git(repo, "checkout", "-q", "-b", "cand")
    for path, text in branch.items():
        _write(repo, path, text)
    tip = _commit(repo, "candidate work")
    _git(repo, "checkout", "-q", "master")
    for path, text in (advance or {}).items():
        if text is None:
            _git(repo, "rm", "-q", path)
        else:
            _write(repo, path, text)
    if advance:
        _commit(repo, "target advance")
    if receipt:
        _file_tip_receipt(repo, tip)
    return repo, tip


def _file_tip_receipt(repo, tip, **fields):
    """The worker's passing targeted receipt for ``tip``'s tree."""
    ct = merge_ready._load_changed_tests()
    tree = _git(repo, "rev-parse", f"{tip}^{{tree}}").strip()
    merge_base = _git(repo, "merge-base", tip, "master").strip()
    paths = _git(repo, "diff", "--name-only", merge_base, tip).split()
    files = ct.select(repo, paths)
    receipt = {"tree": tree, "selection": files, "deselected": [], "exit_code": 0,
               "counts": {"passed": len(files)}, **fields}
    path = ct.receipt_path(repo, tree, files)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(receipt), encoding="utf-8")


def _advance_verdict(repo, capsys, *extra):
    return _verdict(repo, capsys, "--branch", "cand", "--target", "master",
                    "--allow-target-advance", *extra)


def test_an_advance_no_selected_test_reads_skips_the_re_measurement(tmp_path, capsys):
    repo, _ = _layout_repo(
        tmp_path, branch={"src/pkg/alpha.py": "A = 2\n"}, advance={"src/pkg/beta.py": "B = 2\n"}
    )
    code, out = _advance_verdict(repo, capsys)
    assert code == merge_ready.READY, out
    assert "target advance does not reach this candidate's tests" in out
    # the evidence the skip stands on is printed with it
    assert "advance " in out and "src/pkg/beta.py" in out
    assert "candidate: 1 code path(s): src/pkg/alpha.py" in out
    assert "measured: receipt " in out
    assert "rule: " in out


def test_without_the_flag_the_same_advance_still_re_measures(tmp_path, capsys):
    repo, _ = _layout_repo(
        tmp_path, branch={"src/pkg/alpha.py": "A = 2\n"}, advance={"src/pkg/beta.py": "B = 2\n"}
    )
    code, out = _verdict(repo, capsys, "--branch", "cand", "--target", "master")
    assert code == merge_ready.REMEASURE, out


@pytest.mark.parametrize(
    "branch, advance, why",
    [
        # both sides change the same file, in different places
        ({"src/pkg/alpha.py": "A = 2\n" + "\n" * 6 + "Z = 0\n"},
         {"src/pkg/alpha.py": "A = 1\n" + "\n" * 6 + "Z = 1\n"},
         "both sides change src/pkg/alpha.py"),
        # the advance rewrites a test module the candidate's selection runs
        ({"src/pkg/alpha.py": "A = 2\n"}, {"tests/test_alpha.py": "from pkg import alpha\nX = 1\n"},
         "includes advanced test module(s): tests/test_alpha.py"),
        # a selected module imports the advanced one directly
        ({"tests/test_beta.py": "from pkg import beta\nY = 1\n"}, {"src/pkg/beta.py": "B = 2\n"},
         "read by selected module(s): tests/test_beta.py"),
        # one import hop: test_hub -> hub -> beta
        ({"src/pkg/hub.py": "from . import beta\nH = 1\n"}, {"src/pkg/beta.py": "B = 2\n"},
         "one import hop from selected module(s): tests/test_hub.py"),
    ],
    ids=["same-path", "selected-test", "read-by-selected", "one-hop"],
)
def test_an_advance_that_reaches_the_candidate_re_measures(tmp_path, capsys, branch, advance, why):
    repo, _ = _layout_repo(tmp_path, branch=branch, advance=advance)
    code, out = _advance_verdict(repo, capsys)
    assert code == merge_ready.REMEASURE, out
    assert f"advance check: overlap -- " in out and why in out, out


# --- claunch-ary2g.1.5: the same advance rules asked about a merge train -------

def _preview_land():
    spec = importlib.util.spec_from_file_location(
        "preview_land_for_advance", Path(__file__).resolve().parents[1] / "tools" / "preview_land.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "branch, advance, code, verdict",
    [
        ({"src/pkg/alpha.py": "A = 2\n"}, {"src/pkg/beta.py": "B = 2\n"}, 0, "skip"),
        ({"src/pkg/alpha.py": "A = 2\n" + "\n" * 6 + "Z = 0\n"},
         {"src/pkg/alpha.py": "A = 1\n" + "\n" * 6 + "Z = 1\n"}, 1, "overlap"),
        ({"tests/test_beta.py": "from pkg import beta\nY = 1\n"}, {"src/pkg/beta.py": "B = 2\n"},
         1, "overlap"),
        ({"src/pkg/alpha.py": "A = 2\n"}, {"src/pkg/new.py": "N = 1\n"}, 2, "unsure"),
    ],
    ids=["disjoint", "same-path", "read-by-selected", "added-path"],
)
def test_a_train_measured_on_an_older_base_is_judged_by_the_same_rules(
        tmp_path, capsys, branch, advance, code, verdict):
    repo, tip = _layout_repo(tmp_path, branch=branch, advance=advance, receipt=False)
    old = _git(repo, "merge-base", tip, "master").strip()
    target = _git(repo, "rev-parse", "master").strip()
    assert _preview_land()._train_advance(str(repo), [tip], old, target) == code
    out = capsys.readouterr().out
    assert out.strip().splitlines()[-1] == f"advance: {verdict}", out
    if code == 0:
        assert f"measured: train of 1 on {old[:12]}" in out


def test_a_train_whose_tips_conflict_on_the_new_base_is_exit_3(tmp_path, capsys):
    repo, tip = _layout_repo(tmp_path, branch={"src/pkg/alpha.py": "A = 2\n"},
                             advance={"src/pkg/alpha.py": "A = 3\n"}, receipt=False)
    old = _git(repo, "merge-base", tip, "master").strip()
    target = _git(repo, "rev-parse", "master").strip()
    assert _preview_land()._train_advance(str(repo), [tip], old, target) == 3
    assert "advance: conflict" in capsys.readouterr().out


def test_advance_to_needs_train(tmp_path, capsys):
    assert _preview_land().main(["--branch", "x", "--advance-to", "master"]) == 2


# --- claunch-hu29j: an overlap that only rewritten test modules cause is narrowed
def test_an_advance_through_a_rewritten_test_module_narrows_the_re_measurement(tmp_path, capsys):
    repo, _ = _layout_repo(
        tmp_path,
        branch={"src/pkg/alpha.py": "A = 2\n", "src/pkg/beta.py": "B = 2\n"},
        advance={"tests/test_alpha.py": "from pkg import alpha\nX = 1\n"},
    )
    code, out = _advance_verdict(repo, capsys)
    assert code == merge_ready.REMEASURE, out
    # the old overlap line stays, and the narrowed list is machine readable
    assert "advance check: overlap -- " in out
    assert "includes advanced test module(s): tests/test_alpha.py" in out
    assert "advance check: narrow -- only 1 of 2 selected module(s)" in out
    assert "narrow-modules: tests/test_alpha.py\n" in out
    assert "--only tests/test_alpha.py" in out
    assert merge_ready.narrow_modules(
        repo, None, _git(repo, "rev-parse", "cand").strip(),
        _git(repo, "rev-parse", "master").strip(),
    ) == ["tests/test_alpha.py"]


def test_a_selected_module_that_imports_an_advanced_test_module_is_not_skipped(tmp_path, capsys):
    # review of 719e729f8: test_beta (selected) imports test_alpha (advanced,
    # outside the selection). The base ruled this overlap; it must never be skip
    repo, _ = _layout_repo(
        tmp_path,
        branch={"src/pkg/beta.py": "B = 2\n",
                "tests/test_beta.py": "from test_alpha import helper\nY = 1\n"},
        advance={"tests/test_alpha.py": "def helper(x):\n    return x\n"},
    )
    code, out = _advance_verdict(repo, capsys)
    assert code == merge_ready.REMEASURE, out
    assert "advance check: skip" not in out and "ready" not in out.splitlines()[0]
    assert "selected module(s) import an advanced test module: tests/test_beta.py" in out


def test_a_source_the_selection_reads_keeps_the_whole_re_measurement(tmp_path, capsys):
    # the advance rewrites a test module AND a source a selected module reads:
    # narrowing would hide the second, so it is a plain overlap
    repo, _ = _layout_repo(
        tmp_path,
        branch={"src/pkg/alpha.py": "A = 2\n", "tests/test_beta.py": "from pkg import beta\nY = 1\n"},
        advance={"tests/test_alpha.py": "from pkg import alpha\nX = 1\n", "src/pkg/beta.py": "B = 2\n"},
    )
    code, out = _advance_verdict(repo, capsys)
    assert code == merge_ready.REMEASURE, out
    assert "read by selected module(s): tests/test_beta.py" in out
    assert "narrow-modules:" not in out


@pytest.mark.parametrize(
    "branch, advance, why",
    [
        ({"src/pkg/alpha.py": "A = 2\n"}, {"src/pkg/gamma.py": "G = 1\n"},
         "adds, deletes or renames src/pkg/gamma.py"),
        ({"src/pkg/alpha.py": "A = 2\n"}, {"notes/free.txt": None},
         "adds, deletes or renames notes/free.txt"),
        ({"src/pkg/alpha.py": "A = 2\n"}, {"notes/free.txt": "edited\n"},
         "no rule maps notes/free.txt to a test"),
        ({"src/pkg/alpha.py": "A = 2\n"}, {"pyproject.toml": "[project]\n"},
         "adds, deletes or renames pyproject.toml"),
        ({"notes/free.txt": "mine\n"}, {"src/pkg/beta.py": "B = 2\n"},
         "the candidate selects no test module"),
    ],
    ids=["added", "deleted", "unmapped", "suite-wide-added", "empty-selection"],
)
def test_an_advance_the_rules_cannot_judge_re_measures(tmp_path, capsys, branch, advance, why):
    repo, _ = _layout_repo(tmp_path, branch=branch, advance=advance)
    code, out = _advance_verdict(repo, capsys)
    assert code == merge_ready.REMEASURE, out
    assert "advance check: unsure, re-measuring -- " in out and why in out, out


def test_a_renamed_path_in_the_advance_re_measures(tmp_path, capsys):
    repo, _ = _layout_repo(tmp_path, branch={"src/pkg/alpha.py": "A = 2\n"})
    _git(repo, "mv", "notes/free.txt", "notes/moved.txt")
    _commit(repo, "rename")
    code, out = _advance_verdict(repo, capsys)
    assert code == merge_ready.REMEASURE, out
    assert "adds, deletes or renames notes/free.txt, notes/moved.txt" in out


def test_a_modified_suite_wide_file_re_measures(tmp_path, capsys):
    repo = _fresh_repo(tmp_path, "layout")
    for path, text in {**_LAYOUT, "tests/conftest.py": "X = 1\n"}.items():
        _write(repo, path, text)
    _commit(repo, "layout")
    _git(repo, "checkout", "-q", "-b", "cand")
    _write(repo, "src/pkg/alpha.py", "A = 2\n")
    tip = _commit(repo, "candidate work")
    _git(repo, "checkout", "-q", "master")
    _write(repo, "tests/conftest.py", "X = 2\n")
    _commit(repo, "conftest")
    _file_tip_receipt(repo, tip)
    code, out = _advance_verdict(repo, capsys)
    assert code == merge_ready.REMEASURE, out
    assert "tests/conftest.py reach(es) tests no rule names" in out


def test_no_receipt_for_the_tip_re_measures(tmp_path, capsys):
    repo, _ = _layout_repo(
        tmp_path, branch={"src/pkg/alpha.py": "A = 2\n"}, advance={"src/pkg/beta.py": "B = 2\n"},
        receipt=False,
    )
    code, out = _advance_verdict(repo, capsys)
    assert code == merge_ready.REMEASURE, out
    assert "no passing receipt for the tip's tree" in out


@pytest.mark.parametrize(
    "fields",
    [{"exit_code": 1, "counts": {"failed": 1}}, {"deselected": ["tests/test_alpha.py::t"]},
     {"selection": []}],
    ids=["red", "deselected", "smaller-selection"],
)
def test_a_receipt_that_is_not_the_measurement_does_not_count(tmp_path, capsys, fields):
    repo, tip = _layout_repo(
        tmp_path, branch={"src/pkg/alpha.py": "A = 2\n"}, advance={"src/pkg/beta.py": "B = 2\n"},
        receipt=False,
    )
    _file_tip_receipt(repo, tip, **fields)
    code, out = _advance_verdict(repo, capsys)
    assert code == merge_ready.REMEASURE, out
    assert "no passing receipt for the tip's tree" in out


def test_a_preview_on_an_older_target_is_a_measurement_too(tmp_path, capsys, monkeypatch):
    """The preview anchor: no receipt, and the advance is measured from the
    preview's target, not from the fork point. The additive rule above would
    accept this pair first, so it is switched off to reach the new one."""
    monkeypatch.setattr(merge_ready, "_advanced_target_is_covered", lambda *a: None)
    repo, tip = _layout_repo(
        tmp_path, branch={"src/pkg/alpha.py": "A = 2\n"}, advance={"src/pkg/beta.py": "B = 2\n"},
        receipt=False,
    )
    ref = "refs/claunch/preview/cand"
    _preview(repo, "cand", "master", ref)
    _write(repo, "src/pkg/hub.py", "from . import beta\nH = 2\n")
    _commit(repo, "advance after the preview")
    code, out = _advance_verdict(repo, capsys, "--preview-ref", ref)
    assert code == merge_ready.READY, out
    assert "measured: preview refs/claunch/preview/cand" in out
    assert "src/pkg/hub.py" in out and "src/pkg/beta.py" not in out.split("candidate:")[0]


def test_the_selection_rules_failing_to_load_re_measures(tmp_path, capsys, monkeypatch):
    repo, _ = _layout_repo(
        tmp_path, branch={"src/pkg/alpha.py": "A = 2\n"}, advance={"src/pkg/beta.py": "B = 2\n"}
    )

    def broken():
        raise ImportError("no changed_tests")

    monkeypatch.setattr(merge_ready, "_load_changed_tests", broken)
    code, out = _advance_verdict(repo, capsys)
    assert code == merge_ready.REMEASURE, out
    assert "the selection rules could not run (no changed_tests)" in out


# --------------------------------------------------------------------------- #
# the exit code in the output: a pipe throws ``$?`` away
#
# Board ``claunch-gate-exit-code-masked-by-pipe-a4ny``. The gate is read
# through a pipe as often as not -- ``uv run`` prints a warning to stderr and
# the natural way to drop it is ``| grep -v '^warning:'`` -- and ``$?`` after
# a pipeline is the *last* command's status. Measured three times in one day,
# once with the verdict reversed: ``0`` read through a pipe where the gate had
# answered ``1`` and was refusing the landing. ``$?`` stays the contract; the
# gate now writes the same number as its last output line so ``tail -1``
# carries it through the pipe.
#
# These measure the shell, so they read the code two ways on purpose: through
# the pipe (where it must arrive in the text) and without one (where ``$?``
# must still be the gate's own value). Neither reads ``$?`` *after* a pipe --
# that is the defect this whole section is about.
# --------------------------------------------------------------------------- #
BASH = posix_shell.find_posix_bash()

needs_shell = pytest.mark.skipif(
    BASH is None, reason="no POSIX shell on this machine to build the pipe with"
)


def _gate_command(repo, *argv) -> str:
    """The gate as a shell would type it, with every path quoted."""
    return shlex.join([sys.executable, str(GATE), "--repo", str(repo), *argv])


def _shell(script: str):
    return subprocess.run(
        [BASH, "-c", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )


def _gate(repo, *argv):
    """The gate as a caller without a shell runs it: the code is ``$?``."""
    return subprocess.run(
        [sys.executable, str(GATE), "--repo", str(repo), *argv],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )


def _last_line(text: str) -> str:
    return text.strip().splitlines()[-1]


@pytest.mark.parametrize(
    "branch, target, code",
    [
        ("aligned-branch", "aligned-target", merge_ready.READY),
        ("clean-branch", "clean-target", merge_ready.REMEASURE),
        ("conflict-branch", "conflict-target", merge_ready.REBASE),
        ("clean-branch", "no-such-target", merge_ready.CANNOT_TELL),
    ],
    ids=["ready-0", "re-measure-1", "rebase-3", "cannot-tell-2"],
)
def test_every_verdict_writes_its_own_number_as_the_last_line(repo, branch, target, code):
    """The meaning of each code is untouched; the text now carries it too.

    Four of the six codes, each together with the exit status a caller reads
    without a pipe. Sameness between the returncode and the printed number is
    the whole property: a line that disagreed with ``$?`` would be worse than
    no line at all, because it would be believed.

    ``CANNOT_TELL`` is the case where stdout holds *only* the number -- the
    gate writes its reason to stderr, because there the exit code is what
    distinguishes the verdict (:func:`_checkout_note` says why stdout and
    stderr are split that way). So "the number is last on stdout" is the
    property, and "a verdict line precedes it" only holds where the gate
    wrote one; asserting the stronger form failed here and taught the
    difference.
    """
    done = _gate(repo, "--branch", branch, "--target", target)
    assert done.returncode == code, done.stdout + done.stderr
    assert _last_line(done.stdout) == f"exit: {code}", done.stdout
    if len(done.stdout.strip().splitlines()) > 1:
        assert done.stdout.strip().splitlines()[0] != f"exit: {code}", (
            "the number belongs at the end: a reader takes the first line as "
            "the verdict and the last as its code\n" + done.stdout
        )


@needs_shell
def test_the_code_survives_the_pipe_that_would_have_hidden_it(repo):
    """The measured case, at the code the round actually had.

    ``clean-branch`` against ``clean-target`` is ``1``: the merge is clean and
    the numbers are stale, which is a refusal to merge. Through a filter that
    succeeds, ``$?`` says ``0`` -- the filter's status -- and the gate's own
    word for the same run is the last line.
    """
    command = _gate_command(repo, "--branch", "clean-branch", "--target", "clean-target")
    done = _shell(f"{command} 2>&1 | tail -1")
    assert done.stdout.strip() == f"exit: {merge_ready.REMEASURE}", (
        f"the last line through a pipe was {done.stdout!r}, not the gate's code\n"
        f"stderr: {done.stderr}"
    )


@needs_shell
def test_the_pipe_really_does_report_the_filter(repo):
    """The premise of the change, measured rather than asserted.

    Without this the test above could pass for the wrong reason -- a shell
    that propagated the left side's status would make ``tail -1`` unnecessary,
    and the line would be a fact with no defect behind it.
    """
    command = _gate_command(repo, "--branch", "clean-branch", "--target", "clean-target")
    done = _shell(f"{command} 2>&1 | tail -1 > /dev/null; echo $?")
    assert done.stdout.strip() == "0", (
        "the pipeline did not report the filter's status, so this machine's "
        f"shell does not lose the gate's code and the premise is wrong: {done.stdout!r}"
    )


@needs_shell
def test_a_filter_that_drops_the_warning_line_keeps_the_code(repo):
    """The shape the issue names: ``| grep -v`` to silence ``uv run``.

    Reproduced with a line the gate actually writes rather than a warning, so
    the test needs no ``uv`` -- the property is about where the status comes
    from, not about which program printed the line that was dropped.
    """
    command = _gate_command(repo, "--branch", "clean-branch", "--target", "clean-target")
    done = _shell(f'{command} 2>&1 | grep -v "^  " | tail -1')
    assert done.stdout.strip() == f"exit: {merge_ready.REMEASURE}", done.stdout + done.stderr


@needs_shell
def test_the_code_without_a_pipe_is_the_gates_own(repo):
    """The old contract, unchanged -- and read the way the issue says to.

    ``out=$(cmd); rc=$?`` keeps the gate's status because the command
    substitution's status IS the command's; a trailing pipe would not. The
    two answers have to agree, or a caller has to know which one to trust.
    """
    command = _gate_command(repo, "--branch", "clean-branch", "--target", "clean-target")
    done = _shell(f'out=$({command}); rc=$?; echo "rc=$rc last=$(printf %s "$out" | tail -1)"')
    assert done.stdout.strip() == f"rc={merge_ready.REMEASURE} last=exit: {merge_ready.REMEASURE}", (
        done.stdout + done.stderr
    )


def test_argparse_help_also_ends_with_a_number(repo):
    """``--help`` never reaches the verdict, and still leaves a last line.

    A reader that has learned to take ``tail -1`` would otherwise read the
    usage text's final sentence as the code, which is the same class of error
    as reading a filter's status: the text stops being the answer while still
    looking like one.
    """
    done = _gate(repo, "--help")
    assert done.returncode == 0, done.stderr
    assert _last_line(done.stdout) == "exit: 0", done.stdout[-400:]


def test_a_usage_error_ends_with_a_number_too(repo):
    """argparse's ``2`` for a bad flag, printed by the same wrapper.

    It shares a number with ``CANNOT_TELL`` and that is fine -- both mean
    "no verdict about the branch", which is what a caller acts on.
    """
    done = _gate(repo, "--no-such-flag")
    assert done.returncode == 2, done.stderr
    assert _last_line(done.stdout) == "exit: 2", done.stdout[-400:]


def test_the_line_is_written_by_main_and_not_by_the_verdict(repo, capsys):
    """``_answer`` keeps returning the code; ``main`` writes the line once.

    In-process callers (this suite, any script that imports the gate) read the
    return value, and a second print inside the verdict paths would put the
    line somewhere a reader of ``out.splitlines()[0]`` could mistake for it.
    """
    code = merge_ready.main(["--repo", str(repo), "--branch", "clean-branch",
                             "--target", "clean-target"])
    out = capsys.readouterr()
    assert code == merge_ready.REMEASURE, out.out + out.err
    assert _last_line(out.out) == f"exit: {code}"
    assert out.out.count("exit: ") == 1, out.out


# --------------------------------------------------------------------------- #
# the browser tier is owed, never run here (claunch-ry8in)
# --------------------------------------------------------------------------- #
def _browser_scenario(tmp_path, branch_adds: dict, target_adds: dict):
    path = _fresh_repo(tmp_path, "browser")
    _git(path, "checkout", "-q", "-b", "cand")
    for name, text in branch_adds.items():
        _write(path, name, text)
    _commit(path, "branch work")
    _git(path, "checkout", "-q", "master")
    for name, text in target_adds.items():
        _write(path, name, text)
    if target_adds:
        _commit(path, "target moved")
    return path


def test_a_moved_target_keeps_the_browser_line(tmp_path, capsys):
    """A re-measure answer carries the line beside its verdict."""
    repo = _browser_scenario(
        tmp_path, {"tests/web/x_browser.cjs": "//\n"}, {"theirs.py": "y = 2\n"}
    )
    got, out = _verdict(repo, capsys, "--branch", "cand", "--target", "master")
    assert got == merge_ready.REMEASURE, out
    assert out.startswith("re-measure:"), out
    assert "browser: not run here: separate job" in out
    assert "tools/browser_job.py --post-landing" in out


# --------------------------------------------------------------------------- #
# the browser harnesses no longer gate a landing (claunch-rq1x6): the delayed
# sweep runs them on the landed tip
# --------------------------------------------------------------------------- #
def _harness_branch(tmp_path):
    repo = _browser_scenario(tmp_path, {"tests/web/x_browser.cjs": "//\n"}, {})
    tip = _git(repo, "rev-parse", "cand").strip()
    return repo, tip


def test_a_harness_branch_without_a_browser_receipt_is_ready(tmp_path, capsys):
    """Before claunch-rq1x6 this answered 6 (blocked: browser job no receipt)."""
    repo, _tip = _harness_branch(tmp_path)
    got, out = _verdict(repo, capsys, "--branch", "cand", "--target", "master")
    assert got == merge_ready.READY, out
    assert out.startswith("ready: aligned"), out
    assert "blocked: browser" not in out
    assert "browser: not run here" in out and "--post-landing" in out


def test_exit_six_is_retired_and_not_reused():
    codes = {merge_ready.READY, merge_ready.REMEASURE, merge_ready.CANNOT_TELL,
             merge_ready.REBASE, merge_ready.DIRTY_CHECKOUT, merge_ready.LANDED}
    assert 6 not in codes
    assert not hasattr(merge_ready, "BROWSER_BLOCKED")
    assert not hasattr(merge_ready, "browser_gate")


def test_browser_skip_is_accepted_and_changes_nothing(tmp_path, capsys):
    """A workflow copy that still passes it must not fail on argparse."""
    repo, _tip = _harness_branch(tmp_path)
    got, out = _verdict(repo, capsys, "--branch", "cand", "--target", "master",
                        "--browser-skip", "old marker")
    assert got == merge_ready.READY, out
    assert "old marker" not in out


def test_a_branch_without_a_harness_change_has_no_browser_line(tmp_path, capsys):
    repo = _browser_scenario(tmp_path, {"mine.py": "x = 1\n"}, {})
    got, out = _verdict(repo, capsys, "--branch", "cand", "--target", "master")
    assert got == merge_ready.READY, out
    assert "browser:" not in out


def test_the_browser_line_is_the_tiers_own_question(tmp_path):
    """Same predicate as the receipt: ``test_tiers.promotes_tail`` of the diff."""
    repo = _browser_scenario(
        tmp_path, {"src/claude_launcher/web/static/app.js": "//\n"}, {}
    )
    tip = _git(repo, "rev-parse", "cand").strip()
    line = merge_ready.browser_line(repo, tip, "master")
    assert line is not None and line.startswith("browser: not run here")
    assert merge_ready.browser_line(repo, _git(repo, "rev-parse", "master").strip(),
                                    "master") is None


# --------------------------------------------------------------------------- #
# a person's window verdict stays on the evidence line (claunch-az237.8)
# --------------------------------------------------------------------------- #
_SKIP = {"verdict": "skip", "by": "user (web)", "at": "2026-11-23T00:00:00+00:00",
         "reason": "flaky harness"}


def test_a_skipped_landing_receipt_is_ready_and_says_who_skipped(tmp_path, capsys):
    repo, tip = _layout_repo(
        tmp_path, branch={"src/pkg/alpha.py": "A = 2\n"}, advance={"src/pkg/beta.py": "B = 2\n"},
        receipt=False,
    )
    _file_landing_receipt(repo, tip, counts={"passed": 1, "failed": 1},
                          human_verdict=_SKIP)
    code, out = _verdict(repo, capsys, "--branch", "cand", "--target", "master")
    assert code == merge_ready.READY, out
    assert "HUMAN VERDICT skip by user (web)" in out and "flaky harness" in out


def test_a_rejected_landing_receipt_does_not_count(tmp_path, capsys):
    repo, tip = _layout_repo(
        tmp_path, branch={"src/pkg/alpha.py": "A = 2\n"}, advance={"src/pkg/beta.py": "B = 2\n"},
        receipt=False,
    )
    _file_landing_receipt(repo, tip, human_verdict={**_SKIP, "verdict": "reject"})
    code, out = _verdict(repo, capsys, "--branch", "cand", "--target", "master")
    assert code != merge_ready.READY, out


def test_a_preview_whose_measurement_was_skipped_names_the_verdict(repo, capsys):
    # Its own pair: the module-scoped repo's "preview" pair is moved by the
    # target-advance tests above (one writes mine.py on the target), so a
    # preview of it here would conflict when they ran first.
    _scenario(repo, "judged", target_adds={"theirs.py": "y = 2\n"},
              branch_adds={"mine.py": "x = 1\n"})
    ref = "refs/claunch/preview/judged-branch"
    head = _preview(repo, "judged-branch", "judged-target", ref)
    tree = _git(repo, "rev-parse", f"{head}^{{tree}}").strip()
    ct = merge_ready._load_changed_tests()
    path = ct.receipt_path(Path(repo), tree, ["tests/test_x.py"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"tree": tree, "selection": ["tests/test_x.py"],
                                "exit_code": 0, "counts": {}, "ran": False,
                                "human_verdict": _SKIP}), encoding="utf-8")
    code, out = _verdict(repo, capsys, "--branch", "judged-branch",
                         "--target", "judged-target", "--preview-ref", ref)
    assert code == merge_ready.READY, out
    assert "HUMAN VERDICT skip by user (web)" in out
    assert "(the tests did not run)" in out


def test_the_verdict_note_is_absent_without_a_verdict(tmp_path):
    assert merge_ready.human_verdict_note({"exit_code": 0, "counts": {"passed": 1}}) is None
    assert merge_ready.human_verdict_note(tmp_path / "missing.json") is None
    assert merge_ready.tree_verdict_note(Path(tmp_path), None) is None
