"""The landed gate: did the parent actually merge this worker's branch?

``improv-worker`` used to end a round at "requested". ``integration-request``
froze the branch, filed the request, and routed straight to ``wrapup`` --
which tells the session to kill itself in the same turn it files its report.
The run reached ``done`` and the session ceased to exist while the branch was
still sitting in somebody else's queue, so a request that was rejected, sent
back for a rebase, or quietly dropped from a batch had nobody left to notice.
The ``landed`` step is the gate that closes it, and ``tools/landed_check.py``
is what the gate runs.

The interesting half is *which question it asks*. "Does any branch contain my
tip" is the obvious one and it is wrong: a child branch stacked on the tip
contains it while integrating nothing, and in a nested formation children
stacked on a parent are the normal shape rather than an edge case. That false
green was measured on a live mesh before this test existed, which is why
:func:`test_a_child_stacked_on_the_tip_is_not_a_landing` is the case this file
exists for. The contract everywhere in the workflow is a ``--no-ff`` merge, so
the exact question is whether a *merge commit* on another branch lists this tip
among its parents.

Exit codes are the interface (0 landed, 1 not yet, 2 cannot tell), and the
"cannot tell" cases matter for the same reason they do in
``test_deploy_check``: a gate that reports a missing branch as "not landed"
teaches people to pass it with a trailing "or true".
"""

from __future__ import annotations

import json

import importlib.util
import subprocess

import pytest
import sys
from pathlib import Path

CHECK = Path(__file__).resolve().parents[1] / "tools" / "landed_check.py"


def _load():
    """``tools/`` is not a package -- load the script the way a script is."""
    spec = importlib.util.spec_from_file_location("landed_check", CHECK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


landed_check = _load()


@pytest.fixture(autouse=True)
def no_fleet(monkeypatch):
    """The record-driven checkout lookup asks the daemon for its worktree
    inventory. A unit test is not on that machine's fleet, so the inventory is
    empty unless a test gives one -- which also keeps a live daemon out of the
    assertions below (gds6-zvwm.3.1)."""
    from claude_launcher.gates import landed_check as impl

    monkeypatch.setattr(impl, "_record_worktrees", lambda: ([], ""))


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def _commit(repo: Path, name: str) -> None:
    (repo / name).write_text(name, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-m", name)


def _build_base(repo: Path) -> None:
    _git(repo, "init", "-b", "master")
    _commit(repo, "base")
    _git(repo, "checkout", "-b", "feature")
    _commit(repo, "work")


@pytest.fixture
def base(tmp_path, repo_template) -> Path:
    """A repo on ``master`` with one commit and a ``feature`` branch on top."""
    return repo_template("landed-base", _build_base, tmp_path / "base")


def _verdicts(out: str) -> list:
    """The verdict word of each verdict line (``landed`` / ``not yet``).
    Read from the line's head, so a path in the line -- the checkout the
    answer is about, under a basetemp that may itself hold "landed" -- is
    not taken for a verdict (claunch-dy8vy)."""
    return [line.split(":", 1)[0] for line in out.splitlines()
            if line.startswith(("landed:", "not yet:"))]


def _run(repo: Path, *extra: str) -> int:
    return landed_check.main(["--repo", str(repo), *extra])


# --------------------------------------------------------------------------- #
# not yet
# --------------------------------------------------------------------------- #
def test_a_frozen_branch_nobody_merged_is_not_landed(base):
    repo = base
    assert _run(repo) == 1
    assert _run(repo, "--target", "master") == 1


def test_a_child_stacked_on_the_tip_is_not_a_landing(base, capsys):
    """The false green this gate exists to avoid.

    A worker under a nested worker gets children of its own stacked on its
    branch. Those children *contain* its tip -- they were cut from it -- while
    nothing has been integrated anywhere. Measured on a live mesh: a worker
    froze a tip with nothing landed, and a containment test answered "landed"
    because its own child branch sat on top of it.
    """
    repo = base
    _git(repo, "checkout", "-b", "child")
    _commit(repo, "child-work")
    _git(repo, "checkout", "feature")

    # `child` contains feature's tip ...
    tip = _git(repo, "rev-parse", "HEAD").strip()
    assert "child" in _git(repo, "branch", "--contains", tip)
    # ... and that is still not a landing.
    assert _run(repo) == 1
    out = capsys.readouterr().out
    assert "not yet" in out
    assert "child" in out, "the descendant that made it look landed is named"


# --------------------------------------------------------------------------- #
# landed
# --------------------------------------------------------------------------- #
def test_a_no_ff_merge_into_the_target_is_a_landing(base):
    repo = base
    _git(repo, "checkout", "master")
    _git(repo, "merge", "--no-ff", "feature", "-m", "merge feature")
    _git(repo, "checkout", "feature")
    assert _run(repo) == 0
    assert _run(repo, "--target", "master") == 0


def test_a_landing_is_seen_past_a_child_that_also_contains_the_tip(
    base,
):
    """Both shapes at once: the real merge is found, the descendant ignored."""
    repo = base
    _git(repo, "checkout", "-b", "child")
    _commit(repo, "child-work")
    _git(repo, "checkout", "master")
    _git(repo, "merge", "--no-ff", "feature", "-m", "merge feature")
    _git(repo, "checkout", "feature")
    assert _run(repo) == 0


def test_a_nested_worker_measures_against_its_parents_branch(base):
    """A stacked worker's target is the parent branch, never master."""
    repo = base
    _git(repo, "checkout", "-b", "parent-area")
    _commit(repo, "area")
    _git(repo, "checkout", "-b", "leaf")
    _commit(repo, "leaf-work")
    # The parent takes the leaf in; master knows nothing about any of it.
    _git(repo, "checkout", "parent-area")
    _git(repo, "merge", "--no-ff", "leaf", "-m", "merge leaf")
    _git(repo, "checkout", "leaf")
    assert _run(repo, "--target", "parent-area") == 0
    assert _run(repo, "--target", "master") == 1


def test_a_fast_forward_landing_is_a_landing_without_a_target(base, capsys):
    """The leader fast-forwarded master onto the tip: no merge commit exists.

    Measured on run-139a13c1 (master ff'd to 8337cd2e): the no-argument form
    answered "not yet" for as long as the run stood.
    """
    repo = base
    _git(repo, "checkout", "master")
    _git(repo, "merge", "--ff-only", "feature")
    _git(repo, "checkout", "feature")
    assert _run(repo) == 0
    assert "fast-forward" in capsys.readouterr().out
    assert _run(repo, "--target", "master") == 0


def test_a_fast_forward_is_read_past_a_child_stacked_on_the_tip(base):
    repo = base
    _git(repo, "checkout", "-b", "child")
    _commit(repo, "child-work")
    _git(repo, "checkout", "master")
    _git(repo, "merge", "--ff-only", "feature")
    _git(repo, "checkout", "feature")
    assert _run(repo) == 0


def test_a_stack_round_lands_as_a_merge_on_the_stack_branch_not_master(base):
    """Target is not master: the no-argument form must still pass, unpinned."""
    repo = base
    _git(repo, "checkout", "-b", "parent-stack", "master")
    _commit(repo, "stack-work")
    _git(repo, "merge", "--no-ff", "feature", "-m", "merge feature into stack")
    _git(repo, "checkout", "feature")
    assert _run(repo) == 0
    # master has not taken the tip in, so pinning master would have said no.
    assert _run(repo, "--target", "master") == 1


def test_a_branch_with_no_commit_of_its_own_is_not_a_fast_forward(tmp_path, repo_template, capsys):
    """Cut from master and never advanced: inside master from the start."""

    def build(repo: Path) -> None:
        _git(repo, "init", "-b", "master")
        _commit(repo, "base")
        _git(repo, "checkout", "-b", "empty")

    repo = repo_template("landed-empty", build, tmp_path / "empty")
    assert _run(repo) == landed_check.CANNOT_TELL
    assert "no commit of its own" in capsys.readouterr().err


def test_no_local_master_leaves_the_fast_forward_reading_off(tmp_path, repo_template):
    def build(repo: Path) -> None:
        _git(repo, "init", "-b", "trunk")
        _commit(repo, "base")
        _git(repo, "checkout", "-b", "feature")
        _commit(repo, "work")
        _git(repo, "checkout", "trunk")
        _git(repo, "merge", "--ff-only", "feature")
        _git(repo, "checkout", "feature")

    repo = repo_template("landed-trunk", build, tmp_path / "trunk")
    assert _run(repo) == 1
    assert _run(repo, "--target", "trunk") == 0


# --------------------------------------------------------------------------- #
# cannot tell -- distinct from "not yet" on purpose
# --------------------------------------------------------------------------- #
def test_an_unknown_target_cannot_tell_rather_than_denying(base):
    repo = base
    assert _run(repo, "--target", "no-such-branch") == landed_check.CANNOT_TELL


def test_a_directory_that_is_not_a_repository_cannot_tell(tmp_path):
    assert _run(tmp_path) == landed_check.CANNOT_TELL


# --------------------------------------------------------------------------- #
# the way the verify actually calls it
# --------------------------------------------------------------------------- #
def test_the_exit_status_reaches_a_shell(base):
    """The ``verify:`` line runs this as a script, so the status must escape."""
    repo = base
    proc = subprocess.run(
        [sys.executable, str(CHECK), "--repo", str(repo)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 1, proc.stderr

    # Merge, then step back onto the branch that landed. Leaving HEAD on
    # master was how this test used to reach exit 0, and that reading was
    # empty: the tip it compared was master's own, so "landed: master
    # contains <master tip>" is true of every repository at every moment.
    # A worker is on its own branch when the gate runs, which is the case
    # worth pinning here.
    _git(repo, "checkout", "master")
    _git(repo, "merge", "--no-ff", "feature", "-m", "merge feature")
    _git(repo, "checkout", "feature")
    proc = subprocess.run(
        [sys.executable, str(CHECK), "--repo", str(repo), "--target", "master"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 0, proc.stderr


# --------------------------------------------------------------------------- #
# whose branch the gate asks about
# --------------------------------------------------------------------------- #
# A cflow run is keyed to the directory it was started in, and its ``verify``
# executes there. Nothing required that directory to be the worker's own
# checkout, and when it was not, this gate read the wrong HEAD and said so
# with confidence. Measured on a live mesh (run ``run-1a318163``): branch
# ``s192-persist-session-flags``, tip ``b847cb7``, merged as ``774c964``
# (``^2 b847cb7``) -- landed by every test git has. Called in the branch's
# worktree the gate said "landed", exit 0; called at the repository root,
# where the run happened to be keyed, it said
#
#     not yet: no merge on any branch but branch master took 0505c8dd7dc3 in
#
# exit 1, and the round could not leave the step. The sentence names the
# worker's branch nowhere and is read as "your branch did not land", which is
# where that round's time went. No test drew "run directory != the worker's
# tree", which is why the defect survived.
from claude_launcher.cflow import checkout  # noqa: E402


def _root_and_worktree(tmp_path_factory, label):
    """A repo on ``master``; the work is on ``feature`` in a linked worktree.

    ``feature`` is merged with ``--no-ff``, so the true answer is "landed" --
    and the repository root, where the run is keyed, is standing on master.
    """
    root = tmp_path_factory.mktemp(label)
    _git(root, "init", "-b", "master")
    _commit(root, "base")
    wt = root.parent / (root.name + "-wt")
    _git(root, "worktree", "add", "-b", "feature", str(wt))
    _commit(wt, "work")
    _git(root, "merge", "--no-ff", "-m", "Merge branch 'feature'", "feature")
    return root, wt


def test_the_run_directory_is_not_taken_for_the_workers_tree(
    tmp_path_factory, monkeypatch, capsys
):
    """The rescue: the gate asks the daemon where this session stands."""
    root, wt = _root_and_worktree(tmp_path_factory, "keyed-away")
    monkeypatch.setattr(
        checkout, "own_checkout", lambda *a, **k: (str(wt), checkout.SESSION)
    )
    monkeypatch.chdir(root)
    assert landed_check.main([]) == 0
    assert "landed" in capsys.readouterr().out


def test_standing_on_the_integration_target_is_not_an_answer(
    tmp_path_factory, capsys
):
    """The half no lookup can rescue, so it must not be answered confidently.

    A session whose recorded directory is not the tree it works in leaves no
    machine fact linking the run to its branch: the daemon records a session's
    cwd when it is created, and only an operator migration (stop, relaunch)
    changes it. Naming that beats "not yet", which sends the reader to look
    for a fault in a branch the gate never read.
    """
    root, _ = _root_and_worktree(tmp_path_factory, "on-target")
    assert _run(root) == landed_check.CANNOT_TELL
    err = capsys.readouterr().err
    assert "integration target itself" in err
    assert "master" in err


def test_naming_this_very_branch_as_the_target_is_not_a_landing(
    tmp_path_factory, capsys
):
    """``--target`` made the same mistake green rather than red.

    Ancestry is reflexive: ``merge-base --is-ancestor master master`` exits 0,
    so the gate printed "landed: master contains <tip>" and passed a step
    whose branch it had never looked at. Confidently wrong in the other
    direction, and worse -- a red gate stops the run and gets investigated.
    """
    root, _ = _root_and_worktree(tmp_path_factory, "target-self")
    assert _run(root, "--target", "master") == landed_check.CANNOT_TELL
    assert "integration target itself" in capsys.readouterr().err


def _repo_with_origin_master(tmp_path: Path, label: str) -> Path:
    """A clone standing ON its own ``master``, with ``origin/master`` present.

    The shape the observation was taken in: the checkout is the integration
    target, and the caller spells the target the way the workflow does
    (``--target origin/master``) rather than by the local branch name.
    ``master`` tracks ``origin/master`` here, because ``@{upstream}`` is one
    of the spellings the workflow uses and it resolves to nothing without it.
    """
    bare = tmp_path / (label + "-remote.git")
    _git(tmp_path, "init", "--bare", "-b", "master", str(bare))
    repo = tmp_path / label
    _git(tmp_path, "init", "-b", "master", str(repo))
    _commit(repo, "base")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-q", "origin", "master:refs/heads/master")
    _git(repo, "fetch", "-q", "origin")
    _git(repo, "branch", "--set-upstream-to=origin/master", "master")
    return repo


def test_a_remote_name_for_the_target_is_still_the_target_itself(tmp_path, capsys):
    """The guard compared a name, so the caller's spelling walked past it.

    ``--target master`` was refused ("this checkout is on master, the
    integration target itself"), but ``--target origin/master`` — the spelling
    the workflow's own probe uses — reached the ancestry test, where a branch
    trivially contains itself. Same checkout, same fact, opposite answer.
    """
    repo = _repo_with_origin_master(tmp_path, "remote-target")
    assert _run(repo, "--target", "origin/master") == landed_check.CANNOT_TELL
    assert "integration target itself" in capsys.readouterr().err


@pytest.mark.parametrize("spelling", ["master", "refs/heads/master", "@{upstream}"])
def test_every_spelling_of_the_target_reaches_the_guard(tmp_path, capsys, spelling):
    """Three ways to name the same branch, and the guard has to see all three.

    The first cut read only the remote-tracking form, so ``refs/heads/master``
    still walked past and answered "landed" about a checkout that IS the
    target. A spelling the guard cannot resolve is left off on purpose — but
    these three resolve, so leaving one out is a hole rather than caution.
    """
    repo = _repo_with_origin_master(tmp_path, "spell-" + spelling.replace("/", "_"))
    assert _run(repo, "--target", spelling) == landed_check.CANNOT_TELL
    assert "integration target itself" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# the cross product: where the checkout stands x how the target is named
# --------------------------------------------------------------------------- #
# Round 8 fixed the spelling axis and left the checkout axis untested; round 9
# then found a detached HEAD walking past the same guard. That is not two
# bugs, it is one axis left blank in the table. These cases pin every cell so
# the next round that touches the guard cannot fix one column and break
# another without a red test.
_TARGET_SPELLINGS = ["master", "refs/heads/master", "origin/master", "@{upstream}"]
_DETACHED_TARGET_TIP = "detached at the target's own tip"
_BRANCH_ON_TARGET = "on the target's branch"


def _repo_with_detached_master(tmp_path: Path, label: str) -> Path:
    """A clone standing on a DETACHED HEAD at its own ``master`` tip.

    The round 9 observation: a checkout with no branch at all, at the commit
    the integration target names. ``origin/master`` and ``@{upstream}`` exist
    so the spelling axis is measured against the same repository the branch
    cases use.
    """
    bare = tmp_path / (label + "-remote.git")
    _git(tmp_path, "init", "--bare", "-b", "master", str(bare))
    repo = tmp_path / label
    _git(tmp_path, "init", "-b", "master", str(repo))
    _commit(repo, "base")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-q", "origin", "master:refs/heads/master")
    _git(repo, "fetch", "-q", "origin")
    _git(repo, "branch", "--set-upstream-to=origin/master", "master")
    _git(repo, "checkout", "--detach", "HEAD")
    return repo


@pytest.mark.parametrize("standing", [_BRANCH_ON_TARGET, _DETACHED_TARGET_TIP])
@pytest.mark.parametrize("spelling", _TARGET_SPELLINGS)
def test_standing_on_the_target_is_cannot_tell_however_named(
    tmp_path, capsys, standing, spelling
):
    """Every cell of ``where it stands`` x ``what the target is called``.

    Both rows owe the same exit code (``cannot tell``): the checkout IS the
    target, so "did it land" has none. The branch row was round 8's fix; the
    detached row is round 9's (claunch-sywjb), where it read exit 0 and
    ``landed: master contains <the target's own tip>``.

    One cell carries a different sentence rather than the guard's: a detached
    HEAD has no branch and therefore no ``@{upstream}``, so that spelling names
    nothing in that checkout. The honest answer is still exit 2, but it is
    "no such branch '@{upstream}'" -- saying "you are standing on the target"
    would claim a resolution that did not happen.
    """
    label = spelling.replace("/", "_").replace("{", "").replace("}", "")
    if standing == _DETACHED_TARGET_TIP:
        repo = _repo_with_detached_master(tmp_path, "x-" + label)
        if spelling == "@{upstream}":
            assert _run(repo, "--target", spelling) == landed_check.CANNOT_TELL
            err = capsys.readouterr().err
            assert "no such branch" in err
            assert "integration target itself" not in err
            return
    else:
        repo = _repo_with_origin_master(tmp_path, "b-" + label)
    assert _run(repo, "--target", spelling) == landed_check.CANNOT_TELL
    err = capsys.readouterr().err
    assert "integration target itself" in err
    assert "no such branch" not in err


def test_a_detached_head_on_the_target_is_refused_without_a_target(tmp_path, capsys):
    """The no-argument form read a raw git error on a detached checkout.

    ``git branch --contains`` lists a ``(HEAD detached at ...)`` pseudo-entry
    for people, and this module fed it to ``rev-list`` as a branch name, so the
    answer was git's argument-parser complaint rather than a verdict. It exited
    2, which is also ``cannot tell``, so nothing distinguished the two.
    """
    repo = _repo_with_detached_master(tmp_path, "detached-noarg")
    assert _run(repo) == landed_check.CANNOT_TELL
    err = capsys.readouterr().err
    assert "integration target itself" in err
    assert "ambiguous argument" not in err
    assert "could not walk" not in err


def test_a_detached_head_inside_the_target_still_answers_about_the_tip(
    tmp_path, capsys
):
    """Containment is not the test -- equality is.

    A detached checkout at a commit that is merely *inside* the target (an
    older master, say) is asking a real question about that commit. Reading
    "the target contains HEAD" would refuse it and call a landed commit
    unreadable, so the guard asks whether HEAD's commit IS the target's.
    """
    repo = tmp_path / "detached-inside"
    _git(tmp_path, "init", "-b", "master", str(repo))
    _commit(repo, "base")
    older = _git(repo, "rev-parse", "HEAD").strip()
    _commit(repo, "later")
    _git(repo, "checkout", "--detach", older)
    assert _run(repo, "--target", "master") == 0
    assert "landed" in capsys.readouterr().out


def test_a_detached_head_below_the_target_tip_gets_a_verdict_not_a_git_error(
    tmp_path, capsys
):
    """The branch listing feeds the merge scan, so it must not carry for-people text.

    This case takes the no-``--target`` path (the guard stays off because HEAD
    is not the target's commit), and that path lists the branches containing
    the tip and walks ``rev-list <tip>..<branch>`` for each. ``git branch
    --contains`` lists a ``(HEAD detached at ...)`` pseudo-entry for people on
    a detached checkout; handed to ``rev-list`` as a branch name it is an
    argument-parser error. The answer then is not a verdict at all, and it
    exits 2 -- the same code as ``cannot tell``, so only the sentence tells
    them apart (claunch-sywjb).
    """
    repo = tmp_path / "detached-below-tip"
    _git(tmp_path, "init", "-b", "master", str(repo))
    _commit(repo, "base")
    older = _git(repo, "rev-parse", "HEAD").strip()
    _commit(repo, "later")
    _git(repo, "checkout", "--detach", older)
    assert _run(repo) == 0
    captured = capsys.readouterr()
    assert "landed" in captured.out
    # git's own complaint must never stand where a verdict belongs.
    assert "ambiguous argument" not in captured.err
    assert "could not walk" not in captured.err
    assert "HEAD detached" not in captured.err


def test_a_branch_merely_level_with_the_target_is_not_refused(tmp_path, capsys):
    """The branch half keeps round 8's rule: only the target's OWN name refuses.

    A feature branch whose head happens to equal master's commit still has a
    name that is not the target's, and the existing "no commit of its own"
    reading covers it. Widening the guard to commit equality for branches
    would replace that specific refusal with a misleading one.
    """
    repo = tmp_path / "level-branch"
    _git(tmp_path, "init", "-b", "master", str(repo))
    _commit(repo, "base")
    _git(repo, "checkout", "-b", "feature")
    assert _run(repo, "--tip", "HEAD") == landed_check.CANNOT_TELL
    err = capsys.readouterr().err
    assert "integration target itself" not in err



def test_the_verdict_says_which_checkout_and_which_tip_it_answered_about(
    tmp_path_factory, capsys
):
    """A verdict with no subject reads as a fact about the caller's branch.

    The observation: a worktree's gate printed "landed: origin/master contains
    e0fe3e9369c0", where that hash was the *main checkout's* HEAD and not the
    branch the round was about. The exit code alone cannot carry the
    distinction, so the sentence has to name the tree and the commit.
    """
    bare = tmp_path_factory.mktemp("verdict-target") / "remote.git"
    _git(bare.parent, "init", "--bare", "-b", "master", str(bare))
    root = bare.parent / "repo"
    _git(bare.parent, "init", "-b", "master", str(root))
    _commit(root, "base")
    wt = bare.parent / "repo-wt"
    _git(root, "worktree", "add", "-b", "feature", str(wt))
    _commit(wt, "work")
    _git(root, "merge", "--no-ff", "-m", "Merge branch 'feature'", "feature")
    tip = _git(wt, "rev-parse", "HEAD").strip()

    assert _run(wt, "--target", "master") == 0
    out = capsys.readouterr().out
    assert str(wt) in out, f"the verdict must name the checkout it measured: {out!r}"
    assert tip[:12] in out, f"and the commit: {out!r}"


def test_an_explicit_repo_survives_the_lookup_failing(
    tmp_path_factory, monkeypatch, capsys
):
    """``--repo`` is the escape the gate tells people to use.

    It may not depend on a daemon: the case where someone reaches for it is
    the case where the machine could not work the tree out by itself.
    """
    _, wt = _root_and_worktree(tmp_path_factory, "explicit")

    def boom(*a, **k):
        raise RuntimeError("no daemon")

    monkeypatch.setattr(checkout, "own_checkout", boom)
    assert _run(wt) == 0
    assert "landed" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# --fetch: a landing that happened as a pull request lives on the remote
# --------------------------------------------------------------------------- #
def _build_pr_landing(tmp_path: Path):
    """A worker clone whose upstream is ``<remote>/master``, and a merge of its
    tip that exists ONLY on the remote -- the shape improv-worker-remote's
    landed gate stands in front of."""
    bare = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "-b", "master", str(bare))
    worker = tmp_path / "worker"
    _git(tmp_path, "init", "-b", "master", str(worker))
    _commit(worker, "base")
    _git(worker, "remote", "add", "ghe", str(bare))
    _git(worker, "push", "-q", "ghe", "master:refs/heads/master")
    _git(worker, "checkout", "-q", "-b", "feature")
    _commit(worker, "work")
    _git(worker, "push", "-q", "ghe", "HEAD:refs/heads/feature")
    _git(worker, "fetch", "-q", "ghe")
    _git(worker, "branch", "-q", "--set-upstream-to=ghe/master")
    # the "leader" merges the PR elsewhere: a second clone, --no-ff, pushed
    leader = tmp_path / "leader"
    _git(tmp_path, "clone", "-q", str(bare), str(leader))
    _git(leader, "merge", "-q", "--no-ff", "-m", "merge feature", "origin/feature")
    _git(leader, "push", "-q", "origin", "master:refs/heads/master")
    return worker


def test_a_pr_landing_is_seen_only_after_a_fetch(tmp_path, capsys):
    worker = _build_pr_landing(tmp_path)
    # stale remote-tracking ref: nothing here knows the merge happened
    assert _run(worker, "--target", "@{upstream}") == 1
    # --fetch refreshes the upstream's remote before asking, and the merge is there
    assert _run(worker, "--fetch", "--target", "@{upstream}") == 0
    out = capsys.readouterr().out
    assert "landed" in out


def test_a_v2_pr_landing_record_asks_the_remote_base_with_a_fetch(tmp_path, capsys):
    """improv-worker-v2's landed-wait passes ``--landing "${data.landing}"``:
    a record with medium 'pr' turns into --target <remote>/<base> --fetch, so
    the merge made on the remote by ``gh pr merge`` is seen (claunch-yq80p.4)."""
    worker = _build_pr_landing(tmp_path)
    rec = json.dumps({"medium": "pr", "remote": "ghe", "base": "master",
                      "pr_url": "https://example/pull/1", "pr_number": 1})
    assert _run(worker, "--landing", rec) == 0
    assert "landed: ghe/master" in capsys.readouterr().out


def test_a_bare_landing_flag_reads_the_record_from_the_probe_env(tmp_path, capsys, monkeypatch):
    """The landed-wait probe says ``--landing`` with no value so no shell has
    to expand ``$CFLOW_DATA_LANDING`` (cmd.exe does not): the record is read
    from the environment (claunch-yq80p.13)."""
    worker = _build_pr_landing(tmp_path)
    monkeypatch.setenv(landed_check.LANDING_ENV, json.dumps(
        {"medium": "pr", "remote": "ghe", "base": "master"}))
    assert _run(worker, "--landing") == 0
    assert "landed: ghe/master" in capsys.readouterr().out
    monkeypatch.delenv(landed_check.LANDING_ENV)
    assert _run(worker, "--landing") == 1  # no record: the local question


def test_a_local_landing_record_keeps_the_local_question(base):
    # medium local (or no record yet): the merge-parent scan as before
    for rec in ('{"medium": "local", "remote": null, "base": null}', "null", ""):
        assert _run(base, "--landing", rec) == 1


def test_a_pr_record_without_remote_or_base_cannot_tell(base, capsys):
    rec = json.dumps({"medium": "pr", "remote": None, "base": "master"})
    assert _run(base, "--landing", rec) == landed_check.CANNOT_TELL
    assert "names no remote/base" in capsys.readouterr().err
    assert _run(base, "--landing", "{not json") == landed_check.CANNOT_TELL


def test_an_explicit_target_wins_over_the_landing_record(tmp_path):
    worker = _build_pr_landing(tmp_path)
    rec = json.dumps({"medium": "pr", "remote": "ghe", "base": "master"})
    # the stale local tracking ref, no fetch: the record did not override --target
    assert _run(worker, "--landing", rec, "--target", "ghe/master") == 1


# --------------------------------------------------------------------------- #
# a stacked base that never received the merge (claunch-n95vg.1)
#
# A stacked child's record names its parent's branch as ``base``, but the work
# can land on the trunk instead -- the PR was retargeted to master, or the
# stack went straight there. Asking only ``<remote>/<base>`` then reads "not
# yet" forever while the ``landed`` node, which asks master, already answered
# "landed" (s7458-n, run 20261130-073915-12b25b: base
# s7458-k-persist-snapshot-offloop, merge cccc48788 on master). The gate asks
# the record's remote default target too and says which ref answered.
# --------------------------------------------------------------------------- #
def _build_stacked_pr_landing(tmp_path: Path, *, merge: bool = True):
    """A stacked child whose base branch exists on the remote and never moves;
    its tip is merged into master only when ``merge`` is true."""
    bare = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "-b", "master", str(bare))
    worker = tmp_path / "worker"
    _git(tmp_path, "init", "-b", "master", str(worker))
    _commit(worker, "base")
    _git(worker, "remote", "add", "ghe", str(bare))
    _git(worker, "push", "-q", "ghe", "master:refs/heads/master")
    # the stacked base is on the remote and stays where it was cut
    _git(worker, "push", "-q", "ghe", "master:refs/heads/stack")
    _git(worker, "checkout", "-q", "-b", "feature")
    _commit(worker, "work")
    _git(worker, "push", "-q", "ghe", "HEAD:refs/heads/feature")
    _git(worker, "fetch", "-q", "ghe")
    _git(worker, "branch", "-q", "--set-upstream-to=ghe/master")
    if merge:
        leader = tmp_path / "leader"
        _git(tmp_path, "clone", "-q", str(bare), str(leader))
        _git(leader, "merge", "-q", "--no-ff", "-m", "merge feature", "origin/feature")
        _git(leader, "push", "-q", "origin", "master:refs/heads/master")
    return worker


def test_a_stacked_base_that_never_got_the_merge_is_answered_by_master(tmp_path, capsys):
    worker = _build_stacked_pr_landing(tmp_path)
    rec = json.dumps({"medium": "pr", "remote": "ghe", "base": "stack"})
    assert _run(worker, "--landing", rec) == 0
    captured = capsys.readouterr()
    assert "landed: ghe/master contains" in captured.out
    assert "landed via ghe/master" in captured.err
    assert "base ghe/stack did not contain" in captured.err


def test_neither_the_stacked_base_nor_master_took_the_tip(tmp_path, capsys):
    """The fallback must not leak into "landed": both refs are asked and
    neither holds the tip, so the answer stays `not yet` (exit 1)."""
    worker = _build_stacked_pr_landing(tmp_path, merge=False)
    rec = json.dumps({"medium": "pr", "remote": "ghe", "base": "stack"})
    assert _run(worker, "--landing", rec) == 1
    captured = capsys.readouterr()
    assert "not yet: ghe/stack does not contain" in captured.out
    assert "landed via" not in captured.err


def test_an_explicit_target_never_falls_back_to_master(tmp_path):
    """``--target`` names the ref the caller wants measured; the record's
    fallback exists only for the target the record itself built."""
    worker = _build_stacked_pr_landing(tmp_path)
    rec = json.dumps({"medium": "pr", "remote": "ghe", "base": "stack"})
    assert _run(worker, "--landing", rec, "--target", "ghe/stack") == 1


def test_a_record_whose_base_is_master_is_not_asked_twice(tmp_path, capsys):
    worker = _build_stacked_pr_landing(tmp_path)
    rec = json.dumps({"medium": "pr", "remote": "ghe", "base": "master"})
    assert _run(worker, "--landing", rec) == 0
    captured = capsys.readouterr()
    assert "landed: ghe/master contains" in captured.out
    assert "landed via" not in captured.err


# --------------------------------------------------------------------------- #
# the merge the round made, compared directly (gds6-zvwm.3.1 spec 3)
#
# A frozen tip is a proxy for "did this land": the real question is whether
# the merge that carried the round in is on the target. self-merge-apply names
# that merge and improv-worker-v2 writes it back into the landing record, so
# the gate can answer the real question -- and still answer it after a rebase
# or a retip replaced the tip the record froze.
# --------------------------------------------------------------------------- #
def _merge_into(base: Path, branch: str, name: str) -> str:
    """``--no-ff``-merge ``branch`` into the current branch, returning the M."""
    _git(base, "merge", "-q", "--no-ff", "-m", name, branch)
    return _git(base, "rev-parse", "HEAD").strip()


def _merge_record(medium: str, base_branch: str, merge: str) -> str:
    return json.dumps({"medium": medium, "base": base_branch, "merge": merge})


def test_a_recorded_merge_on_the_target_is_landed(base, capsys):
    _git(base, "checkout", "-q", "master")
    merge = _merge_into(base, "feature", "merge feature")
    rec = _merge_record("local", "master", merge)
    assert _run(base, "--landing", rec) == 0
    assert f"landed: master contains merge {merge[:12]}" in capsys.readouterr().out


def test_a_recorded_merge_that_did_not_reach_the_target_is_not_yet(base, capsys):
    """The merge exists here, but on a branch that never went back to master:
    a round that merged and then lost the target reads "not yet", not "landed"."""
    _git(base, "checkout", "-q", "-b", "sidetrack", "master")
    merge = _merge_into(base, "feature", "merge feature elsewhere")
    _git(base, "checkout", "-q", "master")
    rec = _merge_record("local", "master", merge)
    assert _run(base, "--landing", rec) == 1
    assert f"not yet: master does not contain merge {merge[:12]}" in capsys.readouterr().out


def test_a_recorded_merge_this_repository_does_not_hold_cannot_tell(base, capsys):
    """Nothing was measured, so the answer is 2 -- a commit this checkout does
    not have is not a branch that did not land."""
    rec = _merge_record("local", "master", "0" * 40)
    assert _run(base, "--landing", rec) == landed_check.CANNOT_TELL
    assert "is not a commit in" in capsys.readouterr().err


def test_a_pr_record_with_a_merge_is_asked_after_the_fetch(tmp_path, capsys):
    """A PR landing's merge commit lives on the remote base until fetched --
    the record's merge is compared there, not in the local branch."""
    worker = _build_pr_landing(tmp_path)
    leader_merge = _git(tmp_path / "leader", "rev-parse", "HEAD").strip()
    rec = json.dumps({"medium": "pr", "remote": "ghe", "base": "master",
                      "merge": leader_merge})
    assert _run(worker, "--landing", rec) == 0
    assert "landed: ghe/master contains merge" in capsys.readouterr().out


def test_without_a_merge_the_record_still_answers_by_tip(base):
    """The proxy is not removed for records that carry no merge -- every
    other landing shape keeps the frozen-tip question."""
    rec = json.dumps({"medium": "local", "base": "master"})
    assert _run(base, "--landing", rec) == 1


# --------------------------------------------------------------------------- #
# a local landing lands on the local branch, not the remote-tracking name
#
# `remote-setup` records `base` as the branch a PR would target, which in a
# repository with a remote is `origin/master`. A local medium never pushes:
# self-merge-apply merges into refs/heads/master. Comparing the recorded merge
# against `origin/master` therefore reads "not yet" for as long as the remote
# is behind -- forever, in a local-only arrangement -- and the run's
# landed-wait probe never goes green (claunch-ustcm, measured on s7091 where
# the merge landed on `master` with origin/master 14 commits behind).
# --------------------------------------------------------------------------- #
def _build_local_landing(tmp_path: Path) -> Path:
    """A clone whose local master is ahead of its remote and carries a
    ``--no-ff`` merge -- the shape a local medium leaves behind."""
    bare = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "-b", "master", str(bare))
    worker = tmp_path / "worker"
    _git(tmp_path, "init", "-b", "master", str(worker))
    _commit(worker, "base")
    _git(worker, "remote", "add", "origin", str(bare))
    _git(worker, "push", "-q", "origin", "master:refs/heads/master")
    _commit(worker, "unpushed")
    _git(worker, "checkout", "-q", "-b", "feature")
    _commit(worker, "work")
    _git(worker, "checkout", "-q", "master")
    _git(worker, "fetch", "-q", "origin")
    _merge_into(worker, "feature", "merge feature")
    return worker


def test_a_local_merge_is_found_on_the_local_branch_when_the_remote_is_behind(tmp_path, capsys):
    worker = _build_local_landing(tmp_path)
    merge = _git(worker, "rev-parse", "master").strip()
    # the remote really is behind: the merge is not reachable from origin/master
    assert _git(worker, "rev-list", "--count", "origin/master..master").strip() != "0"
    rec = json.dumps({"medium": "local", "base": "origin/master", "merge": merge})
    assert _run(worker, "--landing", rec) == 0
    captured = capsys.readouterr()
    assert f"landed: master contains merge {merge[:12]}" in captured.out
    # and it says which ref it asked and what the record had named
    assert "origin/master" in captured.err
    assert "asking the local branch 'master'" in captured.err


def test_an_explicit_target_still_wins_over_the_local_branch(tmp_path):
    """--target is the caller naming the ref it wants measured: the
    substitution is for the record's own base, not for that."""
    worker = _build_local_landing(tmp_path)
    merge = _git(worker, "rev-parse", "master").strip()
    rec = json.dumps({"medium": "local", "base": "origin/master", "merge": merge})
    assert _run(worker, "--landing", rec, "--target", "origin/master") == 1


def test_a_base_that_is_not_a_remote_of_this_repository_is_asked_as_written(base, capsys):
    """A stack branch is named `origin/s7073-stack` by remote-setup too, but
    when the branch is not a local one here nothing is substituted -- the
    answer stays "cannot tell" and names what was asked."""
    _git(base, "checkout", "-q", "master")
    merge = _merge_into(base, "feature", "merge feature")
    rec = json.dumps({"medium": "local", "base": "origin/nope", "merge": merge})
    assert _run(base, "--landing", rec) == landed_check.CANNOT_TELL
    err = capsys.readouterr().err
    assert "no branch 'origin/nope'" in err


def test_a_remote_branch_with_no_local_namesake_is_asked_as_written(tmp_path, capsys):
    """The stack shape: `origin/<parent>-stack` exists on the remote (the
    parent pushed it) but this checkout has no local branch of that name.
    Substituting would measure something that is not here; the recorded ref is
    asked instead, and since a local landing never pushes, that is "not yet"."""
    worker = _build_local_landing(tmp_path)
    _git(worker, "push", "-q", "origin", "feature:refs/heads/s7073-stack")
    _git(worker, "fetch", "-q", "origin")
    # the remote-tracking ref is here, the local branch is not
    assert _git(worker, "rev-parse", "--verify", "--quiet",
                "refs/remotes/origin/s7073-stack").strip()
    has_local = subprocess.run(
        ["git", "-C", str(worker), "rev-parse", "--verify", "--quiet",
         "refs/heads/s7073-stack"],
        capture_output=True, text=True,
    ).returncode
    assert has_local != 0
    merge = _git(worker, "rev-parse", "master").strip()
    rec = json.dumps({"medium": "local", "base": "origin/s7073-stack", "merge": merge})
    assert _run(worker, "--landing", rec) == 1
    captured = capsys.readouterr()
    assert "not yet: origin/s7073-stack does not contain merge" in captured.out
    assert "asking the local branch" not in captured.err


def test_the_local_branch_substitution_is_off_for_a_pr_record(tmp_path, capsys):
    """A PR landing's merge is on the remote by construction; the local
    branch of the same name must not be consulted for it."""
    worker = _build_pr_landing(tmp_path)
    leader_merge = _git(tmp_path / "leader", "rev-parse", "HEAD").strip()
    rec = json.dumps({"medium": "pr", "remote": "ghe", "base": "master",
                      "merge": leader_merge})
    assert _run(worker, "--landing", rec) == 0
    captured = capsys.readouterr()
    assert "landed: ghe/master contains merge" in captured.out
    assert "asking the local branch" not in captured.err


# --------------------------------------------------------------------------- #
# the local comparison is one-way: a merge that is only on the remote base
#
# The local branch is the right question for the ordinary local landing (the
# worker merged here and never pushed). It is the wrong *only* question when
# the local branch is behind the remote the record names: another machine
# landed the same work, or this checkout only fetched. Answering "not yet"
# from the local ref alone reports "not here" as "nowhere" (claunch-ustcm.2).
# --------------------------------------------------------------------------- #
def _build_remote_only_landing(tmp_path: Path):
    """A clone whose local ``master`` is behind ``origin/master``, and a
    ``--no-ff`` merge that exists only on the remote -- landed by another
    machine and fetched here, never merged into the local branch."""
    bare = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "-b", "master", str(bare))
    worker = tmp_path / "worker"
    _git(tmp_path, "init", "-b", "master", str(worker))
    _commit(worker, "base")
    _git(worker, "remote", "add", "origin", str(bare))
    _git(worker, "push", "-q", "origin", "master:refs/heads/master")
    _git(worker, "checkout", "-q", "-b", "feature")
    _commit(worker, "work")
    _git(worker, "push", "-q", "origin", "feature:refs/heads/feature")
    # the other machine merges there and pushes; this clone only fetches
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(bare), str(other))
    _git(other, "merge", "-q", "--no-ff", "-m", "merge feature", "origin/feature")
    _git(other, "push", "-q", "origin", "master:refs/heads/master")
    _git(worker, "fetch", "-q", "origin")
    _git(worker, "checkout", "-q", "master")
    merge = _git(other, "rev-parse", "HEAD").strip()
    return worker, merge


def test_a_merge_on_the_remote_base_alone_reads_landed(tmp_path, capsys):
    """The case the local-only comparison could not answer: local ``master``
    never saw the merge, ``origin/master`` has it."""
    worker, merge = _build_remote_only_landing(tmp_path)
    # the local branch really is behind: the merge is not reachable from it
    local_has = subprocess.run(
        ["git", "-C", str(worker), "merge-base", "--is-ancestor", merge, "master"],
        capture_output=True, text=True,
    ).returncode
    assert local_has != 0
    rec = json.dumps({"medium": "local", "base": "origin/master", "merge": merge})
    assert _run(worker, "--landing", rec) == 0
    captured = capsys.readouterr()
    # the verdict names the ref it actually found the merge on
    assert f"landed: origin/master contains merge {merge[:12]}" in captured.out
    # and says the local branch it asked first did not have it
    assert "'master'" in captured.err and "behind" in captured.err


def test_the_behind_ref_is_the_one_named_behind_not_the_one_that_has_it(
        tmp_path, capsys):
    """The stderr sentence names the *behind* ref as behind (claunch-ustcm.2.1).

    ``master`` is the ref that lacks the merge; ``origin/master`` is the ref
    that holds it. The sentence used to make ``origin/master`` the subject of
    "is behind", which states the opposite of what was measured. It is a
    message only -- the exit code (0) and the ``landed:`` line are unchanged
    -- but a reader deciding what to do about a stale checkout is misled by
    it.
    """
    worker, merge = _build_remote_only_landing(tmp_path)
    rec = json.dumps({"medium": "local", "base": "origin/master", "merge": merge})
    assert _run(worker, "--landing", rec) == 0
    captured = capsys.readouterr()
    sentence = captured.err
    assert (
        "the merge is not on 'master', which this checkout holds, "
        "but on 'origin/master' -- 'master' is behind and the landing "
        "happened through the ref that has it"
    ) in sentence
    # the ref that HAS the merge is not called behind: the only "is behind"
    # in the sentence belongs to the first ref
    assert "'origin/master' is behind" not in sentence
    assert sentence.count("is behind") == 1


def test_a_merge_nowhere_still_reads_not_yet(tmp_path, capsys):
    """The fallback must not turn "nowhere" into "landed": when neither the
    local branch nor the remote base holds the merge, the answer is 1, and
    both refs that were asked are named."""
    worker, _merge = _build_remote_only_landing(tmp_path)
    _git(worker, "checkout", "-q", "-b", "unmerged")
    _commit(worker, "not landed anywhere")
    nowhere = _git(worker, "rev-parse", "HEAD").strip()
    _git(worker, "checkout", "-q", "master")
    rec = json.dumps({"medium": "local", "base": "origin/master", "merge": nowhere})
    assert _run(worker, "--landing", rec) == 1
    captured = capsys.readouterr()
    assert f"not yet: master does not contain merge {nowhere[:12]}" in captured.out
    assert "origin/master" in captured.err


def test_an_explicit_target_is_the_only_ref_asked(tmp_path):
    """--target is the caller naming one ref: the remote fallback is for the
    record's own base, not a second guess at what the caller meant."""
    worker, merge = _build_remote_only_landing(tmp_path)
    rec = json.dumps({"medium": "local", "base": "origin/master", "merge": merge})
    assert _run(worker, "--landing", rec, "--target", "master") == 1


def test_a_remote_base_this_checkout_lacks_is_named_and_skipped(tmp_path, capsys):
    """A record naming a remote-tracking ref this checkout never fetched: the
    fallback was never asked, and the output says so instead of reading as
    "the remote base does not have it"."""
    worker, merge = _build_remote_only_landing(tmp_path)
    # the object is here (it was fetched) but the ref is not
    _git(worker, "update-ref", "-d", "refs/remotes/origin/master")
    rec = json.dumps({"medium": "local", "base": "origin/master", "merge": merge})
    assert _run(worker, "--landing", rec) == 1
    captured = capsys.readouterr()
    assert "not a ref" in captured.err and "origin/master" in captured.err



# --------------------------------------------------------------------------- #
# the frozen half, asked in the checkout the landing is measured in
#
# The probe used to be `claunch gate landed-check --landing && git diff --quiet
# && git diff --cached --quiet`. The shell half ran in the run's cwd, which is
# a different repository whenever the record names one -- so a dirty unrelated
# tree could hold a confirmed landing at "not yet" forever, and a clean one
# could pass over the branch it was meant to freeze (gds6-zvwm.3.3).
# --------------------------------------------------------------------------- #
def test_require_clean_is_answered_in_the_measured_checkout(base, capsys):
    _git(base, "checkout", "-q", "master")
    merge = _merge_into(base, "feature", "merge feature")
    rec = _merge_record("local", "master", merge)
    assert _run(base, "--landing", rec, "--require-clean") == 0
    capsys.readouterr()
    (base / "base").write_text("edited\n", encoding="utf-8")
    assert _run(base, "--landing", rec, "--require-clean") == 1
    assert "is not clean" in capsys.readouterr().err


def test_require_clean_cannot_tell_when_git_cannot_read_the_tree(base, capsys):
    _git(base, "checkout", "-q", "master")
    merge = _merge_into(base, "feature", "merge feature")
    rec = _merge_record("local", "master", merge)
    (base / ".git" / "index").write_text("not an index\n", encoding="utf-8")
    assert _run(base, "--landing", rec, "--require-clean") == landed_check.CANNOT_TELL
    assert "could not read" in capsys.readouterr().err


def test_fetch_of_a_local_only_target_cannot_tell(base, capsys):
    """A local branch tracks no remote; refreshing it is a wrong question,
    not a silent no-op -- the gate says so instead of measuring stale state."""
    assert _run(base, "--fetch", "--target", "master") == landed_check.CANNOT_TELL
    assert "not a remote-tracking branch" in capsys.readouterr().err


def test_fetch_without_a_target_cannot_tell(base, capsys):
    assert _run(base, "--fetch") == landed_check.CANNOT_TELL
    assert "--target" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# the landing record names the repository (gds6-zvwm.1)
# --------------------------------------------------------------------------- #
# A session standing in repository A whose branch was published to repository
# B: the probe resolved A's checkout and asked whether B's base contained A's
# HEAD. That reads "not yet" (1) forever, and 1 never turns the wait
# undecidable, so the round sat out the 24-hour clock. Measured: PR #965 had
# landed as 49d2a68 while a gds6 checkout kept answering 'not yet'.
def _with_url(repo: Path, remote: str, url: str) -> Path:
    _git(repo, "remote", "add", remote, url)
    return repo


def test_a_record_for_another_repository_cannot_tell(base, capsys):
    _with_url(base, "origin", "git@ghe.example:org/gds6.git")
    rec = json.dumps({"medium": "pr", "remote": "origin", "base": "master",
                      "repo": "ghe.example/org/claunch"})
    assert _run(base, "--landing", rec) == landed_check.CANNOT_TELL
    err = capsys.readouterr().err
    assert "ghe.example/org/gds6" in err and "ghe.example/org/claunch" in err


def test_a_record_naming_a_remote_this_checkout_lacks_cannot_tell(base, capsys):
    rec = json.dumps({"medium": "pr", "remote": "origin", "base": "master",
                      "repo": "ghe.example/org/claunch"})
    assert _run(base, "--landing", rec) == landed_check.CANNOT_TELL
    assert "no such remote" in capsys.readouterr().err


def test_a_record_tip_this_checkout_does_not_have_cannot_tell(base, capsys):
    rec = json.dumps({"medium": "local", "tip": "3e537ff2d" + "0" * 31})
    assert _run(base, "--landing", rec) == landed_check.CANNOT_TELL
    assert "not a commit in this checkout" in capsys.readouterr().err


def test_a_record_for_this_repository_keeps_the_question(base):
    """Same repository under another URL spelling (https vs scp, case, .git):
    the check goes on to the usual question -- here 'not yet'."""
    _with_url(base, "origin", "https://GHE.example/org/claunch.git")
    tip = _git(base, "rev-parse", "HEAD").strip()
    rec = json.dumps({"medium": "local", "remote": "origin",
                      "repo": "ghe.example/org/claunch", "tip": tip})
    assert _run(base, "--landing", rec) == 1


def test_a_record_without_the_host_is_this_repository(base):
    """claunch-qyl62: a record that names ``owner/repo`` (the spelling
    ``gh -R`` takes) is the checkout's ``host/owner/repo`` -- the probe
    goes on to the usual question instead of answering 'cannot tell'."""
    _with_url(base, "origin", "https://GHE.example/Org/claunch.git")
    tip = _git(base, "rev-parse", "HEAD").strip()
    rec = json.dumps({"medium": "local", "remote": "origin",
                      "repo": "Org/claunch", "tip": tip})
    assert _run(base, "--landing", rec) == 1


def test_a_record_without_the_host_for_another_owner_cannot_tell(base, capsys):
    """Leaving the host out drops only the host: another owner is still
    another repository."""
    _with_url(base, "origin", "https://ghe.example/org/claunch.git")
    rec = json.dumps({"medium": "pr", "remote": "origin", "base": "master",
                      "repo": "fork/claunch"})
    assert _run(base, "--landing", rec) == landed_check.CANNOT_TELL
    assert "another repository" in capsys.readouterr().err


@pytest.mark.parametrize("have, want, same", [
    ("ghe.example/org/claunch", "ghe.example/org/claunch", True),
    ("ghe.example/org/claunch", "org/claunch", True),
    ("ghe.example/org/claunch", "ORG/Claunch", True),
    ("ghe.example/org/claunch", "fork/claunch", False),
    ("ghe.example/org/claunch", "org/gds6", False),
    ("ghe.example/org/claunch", "other.example/org/claunch", False),
    ("ghe.example/org/claunch", "claunch", False),
])
def test_same_repo_drops_only_the_host(have, want, same):
    assert landed_check._same_repo(have, want) is same


def test_a_local_path_remote_is_not_compared(tmp_path):
    """A remote that is a path names no host/owner/repo; nothing contradicts
    the record, so the PR question runs as before."""
    worker = _build_pr_landing(tmp_path)
    rec = json.dumps({"medium": "pr", "remote": "ghe", "base": "master",
                      "repo": "ghe.example/org/claunch"})
    assert _run(worker, "--landing", rec) == 0


# --------------------------------------------------------------------------- #
# the record's repository is not this checkout (gds6-zvwm.3.1)
# --------------------------------------------------------------------------- #
# Measured on a live round: the session stood in gds6, its branch was published
# to claunch, and the wait probe answered 2 on every poll -- so the round
# stopped at a person's confirmed/held question although git had the landing.
# The gate now asks the question in a checkout of the record's repository.
def _other_repo(tmp_path: Path, landed: bool) -> Path:
    """A repository that fetches from the record's ``repo``, with a ``feature``
    branch that landed into ``master`` as a ``--no-ff`` merge (or did not)."""
    repo = tmp_path / "other"
    repo.mkdir()
    _git(repo, "init", "-b", "master")
    _commit(repo, "base")
    _with_url(repo, "origin", "git@ghe.example:org/claunch.git")
    _git(repo, "checkout", "-b", "feature")
    _commit(repo, "work")
    if landed:
        _git(repo, "checkout", "master")
        _git(repo, "merge", "--no-ff", "-m", "land feature", "feature")
        _git(repo, "checkout", "feature")
    return repo


def _inventory(*paths: Path) -> list:
    rows = []
    for path in paths:
        head = _git(path, "rev-parse", "HEAD").strip()
        rows.append({"root": str(path), "path": str(path), "head": head[:12],
                     "branch": "feature", "sessions": []})
    return rows


def _record(repo: Path, **extra) -> str:
    return json.dumps({"medium": "local", "remote": "origin",
                       "repo": "ghe.example/org/claunch",
                       "tip": _git(repo, "rev-parse", "feature").strip(), **extra})


def test_a_record_for_another_repository_is_asked_there(base, tmp_path, monkeypatch, capsys):
    """This checkout is gds6 and the record is about claunch: the frozen tip is
    not here, and the daemon's inventory names the claunch worktree that has
    it. The answer is that worktree's, not "cannot tell"."""
    from claude_launcher.gates import landed_check as impl

    other = _other_repo(tmp_path, landed=False)
    monkeypatch.setattr(impl, "_record_worktrees", lambda: (_inventory(other), ""))
    assert _run(base, "--landing", _record(other)) == 1
    assert capsys.readouterr().err == ""


def test_the_landing_it_finds_there_reads_landed(base, tmp_path, monkeypatch, capsys):
    from claude_launcher.gates import landed_check as impl

    other = _other_repo(tmp_path, landed=True)
    monkeypatch.setattr(impl, "_record_worktrees", lambda: (_inventory(other), ""))
    assert _run(base, "--landing", _record(other)) == 0
    assert "landed" in capsys.readouterr().out


def test_the_record_s_own_worktree_is_used_before_the_inventory(base, tmp_path, capsys):
    """A run that recorded where its branch lives needs no daemon at all."""
    other = _other_repo(tmp_path, landed=True)
    assert _run(base, "--landing", _record(other, worktree=str(other))) == 0
    assert "landed" in capsys.readouterr().out


def test_a_worktree_of_another_repository_is_not_taken_for_it(base, tmp_path, monkeypatch, capsys):
    """The inventory's rows are named, not trusted: a worktree that does not
    fetch from the record's repository cannot move the question into it."""
    from claude_launcher.gates import landed_check as impl

    other = _other_repo(tmp_path, landed=True)
    _git(other, "remote", "set-url", "origin", "git@ghe.example:org/gds6.git")
    monkeypatch.setattr(impl, "_record_worktrees", lambda: (_inventory(other), ""))
    assert _run(base, "--landing", _record(other)) == landed_check.CANNOT_TELL
    assert "no checkout of ghe.example/org/claunch" in capsys.readouterr().err


def test_the_frozen_tip_comes_from_the_runs_commit_when_the_record_has_none(
        base, tmp_path, monkeypatch, capsys):
    """``data.landing`` says where and how, ``data.commit`` says which commit;
    the probe carries both, and the search for the branch needs the tip."""
    from claude_launcher.gates import landed_check as impl

    _with_url(base, "origin", "git@ghe.example:org/gds6.git")
    other = _other_repo(tmp_path, landed=True)
    monkeypatch.setattr(impl, "_record_worktrees", lambda: (_inventory(other), ""))
    monkeypatch.setenv(impl.COMMIT_ENV,
                       json.dumps({"tip": _git(other, "rev-parse", "feature").strip()}))
    rec = json.dumps({"medium": "local", "remote": "origin",
                      "repo": "ghe.example/org/claunch"})
    assert _run(base, "--landing", rec) == 0
    assert "landed" in capsys.readouterr().out


def test_when_no_checkout_of_it_is_known_the_answer_stays_cannot_tell(base, tmp_path, capsys):
    _with_url(base, "origin", "git@ghe.example:org/gds6.git")
    other = _other_repo(tmp_path, landed=True)
    assert _run(base, "--landing", _record(other)) == landed_check.CANNOT_TELL
    err = capsys.readouterr().err
    assert "another repository" in err and "no checkout of it was found" in err


# --------------------------------------------------------------------------- #
# the record's tip is older than the branch it names (gds6-bjqm)
# --------------------------------------------------------------------------- #
# ``data.landing.tip`` is written when the pull request opens. A review rework
# pushes another commit onto the same branch and the record is never rewritten
# (measured on gds6-9wwj: the record froze 8d36c113, the merge carried
# 50b973460, and the wait probe answered "no checkout carrying the record's
# tip is known here" -- exit 2, a person's question, although the landing had
# happened). The recorded tip is an ancestor of what was pushed, so a checkout
# whose HEAD descends from it is still the branch that lands.
def test_a_commit_after_the_record_froze_is_what_the_check_measures(
        base, tmp_path, monkeypatch, capsys):
    """(a) A rework on the same branch is measured, not the tip the record
    froze: the branch's head is the commit the merge has to carry."""
    from claude_launcher.gates import landed_check as impl

    other = _other_repo(tmp_path, landed=True)
    frozen = _git(other, "rev-parse", "feature").strip()
    _commit(other, "rework")
    merged = _git(other, "rev-parse", "feature").strip()
    _git(other, "checkout", "-q", "master")
    _git(other, "merge", "-q", "--no-ff", "-m", "land rework", "feature")
    _git(other, "checkout", "-q", "feature")

    monkeypatch.setattr(impl, "_record_worktrees", lambda: (_inventory(other), ""))
    assert _run(base, "--landing", _record(other, tip=frozen)) == 0
    out = capsys.readouterr().out
    assert merged[:12] in out
    assert frozen[:12] not in out


def test_a_stale_tip_does_not_read_landed_for_a_commit_nobody_merged(
        base, tmp_path, monkeypatch, capsys):
    """(b) The other half of the same fact. The stale tip was merged at some
    point and a preview checkout still sits on it, while the branch's head --
    the commit the landing is about -- was never merged. Read off the exact
    tip that is a false "landed"; the branch's head is asked first."""
    from claude_launcher.gates import landed_check as impl

    other = _other_repo(tmp_path, landed=True)
    frozen = _git(other, "rev-parse", "feature").strip()
    _commit(other, "rework")                    # pushed, never merged
    head = _git(other, "rev-parse", "feature").strip()
    stale = tmp_path / "stale"
    _git(other, "worktree", "add", "-q", "--detach", str(stale), frozen)

    rows = [{"root": str(other), "path": str(stale), "head": frozen[:12],
             "branch": "", "sessions": []}] + _inventory(other)
    monkeypatch.setattr(impl, "_record_worktrees", lambda: (rows, ""))
    assert _run(base, "--landing", _record(other, tip=frozen)) == 1
    out = capsys.readouterr().out
    assert _verdicts(out) == ["not yet"]
    assert head[:12] in out


def test_a_merged_child_of_the_tip_listed_first_is_not_the_landing(
        base, tmp_path, monkeypatch, capsys):
    """Descending from the tip is not the same as being the branch.

    A child cut from the frozen tip and merged into master is also a
    descendant of it. When the inventory lists that child's worktree before
    the branch's, an undivided "descendants first" reads the child's head as
    the landing -- "landed" for a commit nobody merged, while the branch's own
    head is still unmerged. Measured by the peer reviewer of the first cut
    (s6535-rev): the same rows in the other order answered "not yet", so the
    answer depended on the daemon's row order.
    """
    from claude_launcher.gates import landed_check as impl

    other = _other_repo(tmp_path, landed=True)
    frozen = _git(other, "rev-parse", "feature").strip()
    _commit(other, "rework")                    # the branch's head, unmerged
    head = _git(other, "rev-parse", "feature").strip()
    _git(other, "checkout", "-q", "-b", "child", frozen)
    _commit(other, "child-work")
    child = _git(other, "rev-parse", "child").strip()
    _git(other, "checkout", "-q", "master")
    _git(other, "merge", "-q", "--no-ff", "-m", "land child", "child")
    child_wt = tmp_path / "child-wt"
    _git(other, "worktree", "add", "-q", str(child_wt), "child")
    _git(other, "checkout", "-q", "feature")    # the branch's working copy

    rows = [{"root": str(other), "path": str(child_wt), "head": child[:12],
             "branch": "child", "sessions": []}] + _inventory(other)
    monkeypatch.setattr(impl, "_record_worktrees", lambda: (rows, ""))
    assert _run(base, "--landing", _record(other, tip=frozen)) == 1
    out = capsys.readouterr().out
    assert _verdicts(out) == ["not yet"]
    assert head[:12] in out


def test_rows_of_another_repository_are_never_probed(
        base, tmp_path, monkeypatch, capsys):
    """The inventory is fleet-wide; a row that is not the record's repository
    cannot change the answer, so it costs no ``git`` call (s6535-rev: 603 rows
    x merge-base was 2.48s in a probe the workflow polls every 60 seconds)."""
    from claude_launcher.gates import landed_check as impl

    other = _other_repo(tmp_path, landed=False)
    bystander = tmp_path / "bystander"
    bystander.mkdir()
    _git(bystander, "init", "-q", "-b", "master")
    _commit(bystander, "base")
    _git(bystander, "checkout", "-q", "-b", "feature")
    # A commit of its own: identical content would hash to the record's own
    # commit, and the row would be read as an exact-tip copy without a probe.
    _commit(bystander, "only-here")

    rows = _inventory(bystander) + _inventory(other)
    monkeypatch.setattr(impl, "_record_worktrees", lambda: (rows, ""))

    probed = []
    real = impl._git

    def spy(repo, *args):
        if args and args[0] == "merge-base":
            probed.append(str(repo))
        return real(repo, *args)

    monkeypatch.setattr(impl, "_git", spy)
    assert _run(base, "--landing", _record(other)) == 1
    assert capsys.readouterr().err == ""
    assert probed, "the record's own repository must still be probed"
    assert all(str(bystander) not in path for path in probed)


# --------------------------------------------------------------------------- #
# which repository has the branch (the gate that is told a branch, not a record)
# --------------------------------------------------------------------------- #
# ``landed_check`` reads the branch out of a landing record; ``merge_ready`` is
# told one and resolves a checkout first, so its half of gds6-zvwm.3.1 is this
# lookup: no record to carry the repository, only the daemon's inventory.
def _inert_repo(tmp_path: Path, name: str) -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-b", "master")
    _commit(repo, "base")
    return repo


def test_the_checkout_holding_a_branch_is_found_through_the_inventory(
    tmp_path, monkeypatch
):
    """The branch is not checked out anywhere -- only ``refs/heads`` has it,
    and refs are shared across a repository's worktrees, so the root answers."""
    from claude_launcher.gates import landed_check as impl

    holder = _other_repo(tmp_path, landed=False)
    _git(holder, "checkout", "master")
    inert = _inert_repo(tmp_path, "inert")
    monkeypatch.setattr(
        impl, "_record_worktrees", lambda: (_inventory(holder, inert), "")
    )
    where, how = impl.checkout_holding("feature")
    assert where == holder
    assert "another repository" in how


def test_a_branch_no_known_repository_has_says_so(tmp_path, monkeypatch):
    from claude_launcher.gates import landed_check as impl

    monkeypatch.setattr(
        impl, "_record_worktrees",
        lambda: (_inventory(_inert_repo(tmp_path, "one")), ""),
    )
    where, why = impl.checkout_holding("nowhere")
    assert where is None
    assert "no repository the daemon knows" in why and "nowhere" in why


def test_two_repositories_holding_the_same_name_are_both_named(tmp_path, monkeypatch):
    from claude_launcher.gates import landed_check as impl

    first = _other_repo(tmp_path, landed=False)
    (tmp_path / "b").mkdir()
    second = _other_repo(tmp_path / "b", landed=False)
    monkeypatch.setattr(
        impl, "_record_worktrees", lambda: (_inventory(first, second), "")
    )
    where, why = impl.checkout_holding("feature")
    assert where is None
    assert str(first) in why and str(second) in why


# --------------------------------------------------------------------------- #
# git's output is read as UTF-8 (claunch-gds6-subprocess-decode-cp949-ja5ih)
# --------------------------------------------------------------------------- #
def test_a_korean_subject_is_read_whole(tmp_path):
    """git writes UTF-8. Read with the locale codec (cp949 on this machine),
    the first Korean byte kills subprocess.run's reader thread: stdout comes
    back ``None`` or cut short while the exit code stays 0."""
    repo = tmp_path / "ko"
    repo.mkdir()
    _git(repo, "init", "-b", "master")
    (repo / "a").write_text("a", encoding="utf-8")
    _git(repo, "add", "a")
    _git(repo, "commit", "-m", "착지 게이트가 한글 제목을 읽는다")

    proc = landed_check._git(repo, "log", "-1", "--format=%s")

    assert proc.returncode == 0
    assert proc.stdout.strip() == "착지 게이트가 한글 제목을 읽는다"


# --------------------------------------------------------------------------- #
# --tip: an agent names the commit it believes landed (claunch-gukrf)
# --------------------------------------------------------------------------- #
def test_a_named_tip_already_in_the_target_is_landed(base):
    """The workflow asks this question from a checkout that may have moved on
    since the round committed (improv-worker-v2's ``no-target`` branch), so the
    commit is named rather than read from HEAD."""
    repo = base
    tip = _git(repo, "rev-parse", "feature").strip()
    _git(repo, "checkout", "master")
    _git(repo, "merge", "--no-ff", "feature", "-m", "merge feature")
    # HEAD is master here: a HEAD-relative question would answer about master
    # itself, which is why --tip exists.
    assert _run(repo, "--tip", tip) == 0


def test_a_named_tip_nobody_merged_is_not_landed(base):
    repo = base
    tip = _git(repo, "rev-parse", "feature").strip()
    assert _run(repo, "--tip", tip) == 1


def test_a_named_tip_this_checkout_does_not_have_cannot_tell(base):
    """A missing object is a fact nobody measured. Reading it as ``not yet``
    would be a verdict about a commit this repository cannot see."""
    assert _run(base, "--tip", "0" * 40) == landed_check.CANNOT_TELL


def test_a_named_tip_wins_over_head(base):
    """Naming a different commit changes the answer, so the value is read.

    The branch carries a commit made after the merge, so the plain HEAD
    question is "not yet" while the named, landed commit answers 0."""
    repo = base
    landed_tip = _git(repo, "rev-parse", "feature").strip()
    _git(repo, "checkout", "master")
    _git(repo, "merge", "--no-ff", "feature", "-m", "merge feature")
    _git(repo, "checkout", "feature")
    _commit(repo, "after-the-merge")
    assert _run(repo) == 1
    assert _run(repo, "--tip", landed_tip) == 0


def test_a_named_tip_is_still_guarded_from_the_fast_forward_reading(base, capsys):
    """The reflog guard is not weakened by naming the tip: a commit that is in
    master only because this branch was cut from it is still ``cannot tell``."""
    repo = base
    cut_from = _git(repo, "rev-parse", "master").strip()
    assert _run(repo, "--tip", cut_from) == landed_check.CANNOT_TELL
    assert "has no commit of its own" in capsys.readouterr().err


def test_a_bare_tip_reads_the_runs_commit_record(base, monkeypatch, capsys):
    """``--tip`` with no value takes the run's ``data.commit.tip`` from the
    probe environment -- the same way ``--landing`` takes its record, so no
    shell has to expand a JSON map."""
    import json

    repo = base
    tip = _git(repo, "rev-parse", "feature").strip()
    _git(repo, "checkout", "master")
    _git(repo, "merge", "--no-ff", "feature", "-m", "merge feature")
    monkeypatch.setenv(landed_check.COMMIT_ENV,
                       json.dumps({"commits": [tip], "tip": tip}))
    assert _run(repo, "--tip") == 0


def test_a_bare_tip_without_a_commit_record_cannot_tell(base, monkeypatch, capsys):
    """A run whose commit step never answered has no commit to ask about. That
    is ``cannot tell``, not ``not yet`` -- the same rule as a missing object."""
    monkeypatch.delenv(landed_check.COMMIT_ENV, raising=False)
    assert _run(base, "--tip") == landed_check.CANNOT_TELL
    assert "CFLOW_DATA_COMMIT" in capsys.readouterr().err


def test_the_tip_flag_does_not_change_the_head_question(base):
    """Without ``--tip`` nothing about the old reading moved."""
    repo = base
    tip = _git(repo, "rev-parse", "feature").strip()
    _git(repo, "checkout", "master")
    _git(repo, "merge", "--no-ff", "feature", "-m", "merge feature")
    _git(repo, "checkout", "feature")
    assert _run(repo) == 0
    assert _git(repo, "rev-parse", "HEAD").strip() == tip


# --------------------------------------------------------------------------- #
# the record names another worktree of this same repository (claunch-rr6ij)
# --------------------------------------------------------------------------- #
# The cflow2 self-extend loop polls the landed-wait probe from the run's store
# directory without CLAUNCH_SESSION, so the checkout resolves to the run's cwd
# -- a parent worktree of the same repository. Both worktrees share objects,
# so the record's tip is a commit there and nothing looked wrong: the gate
# read the parent branch's HEAD and answered "not yet ee14317311d5" (exit 1)
# for a branch that had landed as a7ecab387776 (measured on s7175-qf2).
def _parent_and_child(tmp_path_factory, label):
    """``master`` at the root; ``parent`` (unlanded) and ``child`` (merged
    into master with --no-ff) each in a linked worktree."""
    root = tmp_path_factory.mktemp(label)
    _git(root, "init", "-b", "master")
    _commit(root, "base")
    parent = root.parent / (root.name + "-parent")
    _git(root, "worktree", "add", "-b", "parent", str(parent))
    _commit(parent, "parent-work")
    child = root.parent / (root.name + "-child")
    _git(root, "worktree", "add", "-b", "child", str(child), "master")
    _commit(child, "child-work")
    _git(root, "merge", "--no-ff", "-m", "Merge branch 'child'", "child")
    return root, parent, child


def _from_run_cwd(monkeypatch, where: Path):
    monkeypatch.setattr(
        checkout, "own_checkout", lambda *a, **k: (str(where), checkout.RUN_CWD))
    monkeypatch.chdir(where)


def test_a_record_naming_a_sibling_worktree_is_asked_there(
        tmp_path_factory, monkeypatch, capsys):
    _, parent, child = _parent_and_child(tmp_path_factory, "rr6ij-named")
    _from_run_cwd(monkeypatch, parent)
    tip = _git(child, "rev-parse", "HEAD").strip()
    rec = json.dumps({"medium": "local", "tip": tip, "worktree": str(child)})
    assert landed_check.main(["--landing", rec]) == 0
    captured = capsys.readouterr()
    assert "landed" in captured.out
    assert str(child) in captured.err


def test_a_record_tip_the_cwd_head_does_not_carry_is_asked_where_it_lives(
        tmp_path_factory, monkeypatch, capsys):
    """No ``worktree`` in the record: the tip alone says the cwd's HEAD is
    not the branch, and the inventory names the checkout that carries it."""
    from claude_launcher.gates import landed_check as impl

    _, parent, child = _parent_and_child(tmp_path_factory, "rr6ij-tip")
    _from_run_cwd(monkeypatch, parent)
    monkeypatch.setattr(impl, "_record_worktrees",
                        lambda: (_inventory(parent, child), ""))
    tip = _git(child, "rev-parse", "HEAD").strip()
    rec = json.dumps({"medium": "local", "tip": tip})
    assert landed_check.main(["--landing", rec]) == 0
    assert "landed" in capsys.readouterr().out


def test_an_explicit_repo_is_not_moved_to_the_record_s_worktree(
        tmp_path_factory, capsys):
    _, parent, child = _parent_and_child(tmp_path_factory, "rr6ij-explicit")
    tip = _git(child, "rev-parse", "HEAD").strip()
    rec = json.dumps({"medium": "local", "tip": tip, "worktree": str(child)})
    assert _run(parent, "--landing", rec) == 1
    assert str(child) not in capsys.readouterr().err


def test_no_checkout_carrying_the_tip_leaves_the_question_where_it_was(
        tmp_path_factory, monkeypatch, capsys):
    """A rebase leaves the record's tip off the branch; with nowhere better
    to ask, the resolved checkout still answers (here: not landed)."""
    _, parent, child = _parent_and_child(tmp_path_factory, "rr6ij-none")
    _from_run_cwd(monkeypatch, parent)
    tip = _git(child, "rev-parse", "HEAD").strip()
    rec = json.dumps({"medium": "local", "tip": tip})
    assert landed_check.main(["--landing", rec]) == 1
    assert "asking in" not in capsys.readouterr().err


def test_the_record_s_own_worktree_is_not_a_move(
        tmp_path_factory, monkeypatch, capsys):
    _, _, child = _parent_and_child(tmp_path_factory, "rr6ij-same")
    _from_run_cwd(monkeypatch, child)
    tip = _git(child, "rev-parse", "HEAD").strip()
    rec = json.dumps({"medium": "local", "tip": tip, "worktree": str(child)})
    assert landed_check.main(["--landing", rec]) == 0
    assert "asking in" not in capsys.readouterr().err
