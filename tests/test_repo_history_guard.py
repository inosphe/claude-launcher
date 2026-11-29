"""The guard that keeps tree-reuse honest -- and the proof that it is armed.

``tools/sweep.py`` and ``tools/changed_tests.py`` both accept a green receipt
recorded for a *different commit with the same tree*. That is only sound
while no test in this suite can tell two same-tree commits apart, i.e. while
nothing reads this repository's HEAD or its refs.

That premise used to be a paragraph in ``tools/sweep.py``, grepped by hand.
``tests/_repo_history_guard.py`` makes it a machine's job; this file is the
broken-variant check for the machine. The first test IS the dummy violation
the premise's failure mode would look like -- a test reading the real
repository's ``git log`` -- and it passes only because the guard stops it.
Take the autouse fixture out of ``tests/conftest.py`` and this file is the
one that goes red.

The rest pins the line the guard draws, because the interesting part is not
that it refuses things: it is *which* things. Naming an object by its hash is
allowed on purpose, and one real test depends on that
(``tests/test_mergecheck.py::test_the_real_commits``).
"""

from __future__ import annotations

import subprocess
from collections import namedtuple
from pathlib import Path

import pytest

from _repo_history_guard import (
    UNKNOWN_CALLER,
    Guard,
    RepoHistoryRead,
    decide,
    offending,
)

ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- #
# the broken variant: a test that really does read this repository's history
# --------------------------------------------------------------------------- #
def test_reading_this_repositorys_log_is_stopped_where_it_happens():
    """The guard is installed in this session, and it fires on a real call.

    This is deliberately a live ``subprocess.run``, not a call to
    :func:`offending`. A pure function that returns the right answer while
    nothing is wired to it is the exact shape of a check that looks present
    and watches nothing, and this repository has been bitten by that before
    (``tools/changed_tests.py``'s rule 3, first version).

    Failing here means the suite is once again free to read HEAD, and every
    green receipt reused across a same-tree pair is a guess.
    """
    with pytest.raises(RepoHistoryRead) as caught:
        subprocess.run(["git", "log", "-1"], cwd=str(ROOT), capture_output=True)

    assert "read" in str(caught.value)
    assert "tests/_repo_history_guard.py" in str(caught.value)


def test_the_fixture_hands_over_the_guard_it_installed(repo_history_guard):
    """The session fixture yields the live Guard, rooted at this checkout.

    It records what it refused, which is how a violation is known to have
    gone *through* the guard rather than round it. The violation is raised
    here rather than borrowed from the test above: under ``-n`` the two do
    not share a process, and under ``-p randomly`` they do not share an
    order either.
    """
    assert repo_history_guard.root == ROOT
    before = len(repo_history_guard.seen)
    with pytest.raises(RepoHistoryRead):
        subprocess.run(["git", "describe"], cwd=str(ROOT), capture_output=True)
    assert any(
        "git describe" in seen for seen in repo_history_guard.seen[before:]
    )


# --------------------------------------------------------------------------- #
# where the line is
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "argv",
    [
        ["git", "log", "-1"],                       # implicit HEAD
        ["git", "rev-parse", "HEAD"],
        ["git", "rev-parse", "master^{tree}"],      # a branch, not an object
        ["git", "describe", "--tags"],
        ["git", "status", "--porcelain"],
        ["git", "diff", "--name-only", "master...HEAD"],
        ["git", "merge-base", "master", "HEAD"],
        ["git", "for-each-ref"],
        ["git", "show", "HEAD~1"],
        # the shapes mergecheck uses, aimed at a *ref* instead of a hash
        ["git", "show", "master:tests/test_x.py"],
        ["git", "diff", "--unified=0", f"{'0' * 40}...master"],
        ["git", "diff", "--unified=0", "..41fcfc8"],   # empty side means HEAD
    ],
)
def test_history_reads_against_this_repository_are_refused(argv):
    problem = offending(argv, str(ROOT), ROOT)
    assert problem is not None, argv
    assert " ".join(argv) in problem


@pytest.mark.parametrize(
    "argv",
    [
        # object names: the object database is shared by every commit of this
        # repository, so two same-tree commits cannot disagree about these.
        ["git", "cat-file", "-e", "41fcfc8^{commit}"],
        ["git", "merge-base", "41fcfc8", "744e88d"],
        ["git", "diff", "41fcfc8", "744e88d"],
        ["git", "log", "41fcfc8"],
        # questions about the checkout's shape, not its history
        ["git", "rev-parse", "--show-toplevel"],
        ["git", "rev-parse", "--absolute-git-dir"],
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        ["git", "ls-files", "--others", "--exclude-standard"],
        ["git", "diff", "--name-only"],
        # not git at all
        ["python", "-m", "pytest", "tests", "-q"],
    ],
)
def test_reads_that_two_same_tree_commits_agree_about_are_allowed(argv):
    assert offending(argv, str(ROOT), ROOT) is None, argv


def test_the_real_commits_test_is_still_legal():
    """``test_mergecheck.py::test_the_real_commits`` must keep working.

    It is the counter-example to the sentence ``tools/sweep.py`` used to
    carry -- a test that reads the *real* repository on purpose -- and it is
    safe for a reason worth pinning rather than remembering: it names its two
    commits by hash. ``mergecheck.check_pair`` then asks ``git merge-base``
    of those two fixed objects, which is a walk over a subgraph every commit
    of this repository holds identically.

    If a future tightening of the guard makes this red, that test goes red
    with it, and the tightening is wrong rather than that test.
    """
    base = "0" * 40
    for argv in (
        # what the test itself runs
        ["git", "cat-file", "-e", "41fcfc8^{commit}"],
        # ...and what mergecheck.check_pair runs underneath it, in order
        ["git", "merge-base", "41fcfc8", "744e88d"],
        ["git", "diff", "--unified=0", f"{base}...41fcfc8"],
        ["git", "show", "41fcfc8:tests/test_session_queued_api.py"],
    ):
        assert offending(argv, str(ROOT), ROOT) is None, argv


def test_a_throwaway_repository_is_not_this_repository(tmp_path):
    """The good case: the same reads, dug under ``tmp_path``, are fine.

    Both spellings the suite uses -- ``-C <repo>`` and ``cwd=<repo>`` -- and
    the guard must recognise each, or the five git-touching test modules go
    red for doing the right thing.
    """
    scratch = tmp_path / "repo"
    scratch.mkdir()
    assert offending(["git", "-C", str(scratch), "log", "-1"], str(ROOT), ROOT) is None
    assert offending(["git", "log", "-1"], str(scratch), ROOT) is None


def test_a_worktree_of_this_repository_counts_as_this_repository(tmp_path):
    """Worktrees live under ``.claude/worktrees/`` and share the history.

    Every worker runs in one, so a guard that only knew the main checkout
    would be off in every session that matters.
    """
    inside = ROOT / ".claude" / "worktrees" / "whatever"
    assert offending(["git", "log", "-1"], str(inside), ROOT) is not None


def test_the_guard_comes_back_off(tmp_path):
    """``uninstall`` restores the real ``Popen``, so the patch is not sticky.

    The session fixture removes it in a ``finally``; without this, a leak
    would only ever show up as somebody else's mysterious failure.
    """
    real = subprocess.Popen
    guard = Guard(tmp_path).install()
    assert subprocess.Popen is not real
    guard.uninstall()
    assert subprocess.Popen is real


# --------------------------------------------------------------------------- #
# the one exemption, and the fact that it is on the caller
# --------------------------------------------------------------------------- #
#: Every row this table is allowed to hold, and what each one has to carry.
#: Written out here rather than derived from ``EXEMPT_CALLERS`` itself: a test
#: that read the table to check the table would pass over anything the table
#: says, which is the one thing it must not do.
EXPECTED_EXEMPTIONS = (
    (
        ("claude_launcher/daemon/runtime_state.py", "code_snapshot"),
        ("rev-parse", "HEAD"),
        "claunch-p865",
    ),
)


def test_the_exemption_table_is_short_and_says_why():
    """An exception you can count is not one that is absent because nobody looked.

    The size assertion is the point: a table that grows without anybody
    noticing is how the premise stops being watched while still looking
    watched. Each entry is a place somebody had to say out loud that it was
    needed, and the record of having said so is worth more than the size.

    The row for ``code_snapshot`` was added on 2026-08-27 (the daemon
    recording which commit it booted on), under a ruling that named five
    conditions -- one of which is this test: checking only
    ``EXEMPT_CALLERS[0]``, as it used to, would have let a second row through
    unexamined, so it now runs over every row.

    ``worktree.current_branch`` was the other row until it stopped spawning
    git and started reading the checkout's ``HEAD`` file. An exemption whose
    caller no longer makes the call is an exception to nothing; keeping it
    would license a command nothing runs and hide the next caller that did.
    That entry's follow-up, claunch-l8lh, is closed by the removal.

    The ceiling stays spelled as the value ``1``, on both tables, rather than
    as ``len(EXPECTED_EXEMPTIONS)`` or a named constant. Derived, it would
    move whenever somebody edited the table it is supposed to hold still, and
    the pair would go on agreeing with each other while agreeing with nothing
    anybody decided. The number is the record of a decision, so it is written
    where the decision has to be re-made to change it.
    """
    from _repo_history_guard import EXEMPT_CALLERS

    assert len(EXEMPT_CALLERS) == 1, EXEMPT_CALLERS
    assert len(EXPECTED_EXEMPTIONS) == 1, EXPECTED_EXEMPTIONS
    for entry, expected in zip(EXEMPT_CALLERS, EXPECTED_EXEMPTIONS):
        module, func, command, why = entry
        who, allowed, follow_up = expected
        assert (module, func) == who
        assert command == allowed, f"{func} may make one command, not {command}"
        assert follow_up in why, "an exemption has to point at its own follow-up"


@pytest.mark.parametrize(
    "command", [allowed for _, allowed, _ in EXPECTED_EXEMPTIONS]
)
def test_the_same_command_from_a_test_is_still_refused(command):
    """The exemption is on the caller, not on the command.

    Without this, adding a caller to the table would quietly bless its command
    everywhere, and the next test that asserts on this repository's HEAD would
    sail through. Parametrised over the table so that growing it cannot skip
    this: each new row's command has to be refused here too, from a test
    frame, before the row means anything narrower than "allowed".
    """
    with pytest.raises(RepoHistoryRead):
        subprocess.run(
            ["git", *command],
            cwd=str(ROOT),
            capture_output=True,
        )


def test_current_branch_no_longer_reads_this_repositorys_history(monkeypatch):
    """The old refusal is gone because the read it guarded is gone.

    ``worktree.current_branch`` used to be the other ``EXEMPT_CALLERS`` row,
    and this file used to pin that a test calling it on THIS repository was
    refused ``RepoHistoryRead``. That assertion is gone along with the
    exemption: ``current_branch`` reads the checkout's ``HEAD`` file and
    spawns no git at all, so there is no subprocess for the guard to inspect
    and nothing history-shaped for it to refuse.

    What is pinned now is the stronger fact: from a test module, on this
    repository, ``current_branch`` answers without raising AND without
    starting a process. ``subprocess.run`` is made to raise, so an answer can
    only come from the file; the value is checked against the branch named by
    the checkout's own ``HEAD`` file, reached through
    ``git rev-parse --absolute-git-dir`` (a checkout-shape question the guard
    allows) so the assertion does not borrow the implementation it tests.
    """
    from claude_launcher import worktree

    gitdir = Path(
        subprocess.run(
            ["git", "rev-parse", "--absolute-git-dir"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    )
    head = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
    prefix = "ref: refs/heads/"
    expected = head[len(prefix):] if head.startswith(prefix) else ""

    def boom(*args, **kwargs):
        raise AssertionError(f"current_branch started git: {args}")

    monkeypatch.setattr(worktree.subprocess, "run", boom)

    # No ``pytest.raises``: not raising is the assertion. Reading the branch
    # no longer resolves a ref through git, so the guard has nothing to see.
    answer = worktree.current_branch(ROOT)
    assert answer == expected, "the branch this checkout's HEAD file names"


# --------------------------------------------------------------------------- #
# the exemption's rule, as stack shapes
# --------------------------------------------------------------------------- #
_GUARD = "F:/x/tests/_repo_history_guard.py"
_RS = "F:/x/src/claude_launcher/daemon/runtime_state.py"
_BOOT = "F:/x/src/claude_launcher/daemon/__main__.py"
_OTHER = "F:/x/src/claude_launcher/other.py"

_Frame = namedtuple("_Frame", "filename function")


def _stack(*pairs):
    """A stack as ``decide`` sees it: nearest frame first, plumbing on top."""
    plumbing = [
        _Frame(_GUARD, "exempt"),
        _Frame(_GUARD, "__init__"),
        _Frame(subprocess.__file__, "run"),
    ]
    return plumbing + [_Frame(f, n) for f, n in pairs]


@pytest.mark.parametrize(
    "exempted, name, frames",
    [
        (
            True,
            "the boot path: a test drives _serve, which records the snapshot",
            _stack(
                (_RS, "_git"),
                (_RS, "code_snapshot"),
                (_BOOT, "_serve"),
                ("F:/x/tests/test_restart_gate.py", "test_boot"),
            ),
        ),
        (
            True,
            # A test that monkeypatches ``subprocess.run`` puts its own shim
            # between the real ``run`` and the product code's ``_git``, and
            # reading that shim as a foreign caller turned three green tests
            # red once already.
            "...with the test's own subprocess.run shim in the middle",
            _stack(
                ("F:/x/tests/test_x.py", "fake_run"),
                (_RS, "_git"),
                (_RS, "code_snapshot"),
                (_BOOT, "_serve"),
                ("F:/x/tests/test_x.py", "test_boot"),
            ),
        ),
        (
            False,
            # The table names the function ``code_snapshot``, not the module
            # ``runtime_state``: a test that reaches the same module's ``_git``
            # helper has no exempt frame at all. ``worktree``'s same-module
            # wrapper shape (pane_label -> current_branch) has no analogue
            # here -- runtime_state has no function above code_snapshot that
            # calls it -- so this row pins the nearest real one.
            "a test calls the module's git helper itself",
            _stack(
                (_RS, "_git"),
                ("F:/x/tests/test_x.py", "test_git"),
            ),
        ),
        (
            False,
            "a test calls code_snapshot itself",
            _stack(
                (_RS, "_git"),
                (_RS, "code_snapshot"),
                ("F:/x/tests/test_x.py", "test_snapshot"),
            ),
        ),
        (
            False,
            # Helpers are where people actually put this call.
            "a test asks through a tests/ helper",
            _stack(
                (_RS, "_git"),
                (_RS, "code_snapshot"),
                ("F:/x/tests/conftest.py", "helper"),
                ("F:/x/tests/test_x.py", "test_snapshot"),
            ),
        ),
        (
            False,
            # What (a) is for: the exemption must not spread to whatever else
            # runs git while code_snapshot happens to be on the stack.
            "a different module's git call, under an exempt frame",
            _stack(
                (_OTHER, "sneak"),
                (_RS, "code_snapshot"),
                (_BOOT, "_serve"),
                ("F:/x/tests/test_x.py", "test_boot"),
            ),
        ),
        (
            False,
            # Rule (c). The read has been moved onto a worker thread, so the
            # test that drove it is on another stack. Before (c) this granted
            # the exemption -- silently, for every call.
            "the read has been moved onto a worker thread",
            _stack(
                (_RS, "_git"),
                (_RS, "code_snapshot"),
                ("C:/Python313/Lib/concurrent/futures/thread.py", "run"),
                ("C:/Python313/Lib/threading.py", "_bootstrap_inner"),
                ("C:/Python313/Lib/threading.py", "_bootstrap"),
            ),
        ),
        (
            False,
            # Rule (c), the other way to lose the caller: nothing above the
            # exempt frame at all.
            "nothing above the exempt frame to attribute the call to",
            _stack((_RS, "_git"), (_RS, "code_snapshot")),
        ),
    ],
)
def test_the_exemption_reads_the_stack_shape(exempted, name, frames):
    """Every shape the rule has to tell apart, as data.

    A table rather than live calls, because these are *stack shapes* and the
    interesting ones are awkward to produce for real -- the shim case only
    appears when a test has monkeypatched ``subprocess.run``, and two of the
    refusals cannot be staged at all without writing the very test they
    forbid. Each row here is a mistake this rule made before it stopped
    making it.

    One shape from the retired ``current_branch`` row has no analogue and is
    not expressed here: a *same-module wrapper above the exempt function*
    (``test -> pane_label -> current_branch``). ``runtime_state`` has no
    function above ``code_snapshot`` that calls it -- the boot path is in
    another module and ``code_snapshot``'s only same-module helper, ``_git``,
    sits below it -- so there is no real chain to build that row from. The
    row for ``_git`` instead pins that the exemption attaches to the named
    function rather than to its module.
    """
    verdict = decide(frames)
    # Only a real entry is a grant. ``UNKNOWN_CALLER`` is not ``None``, and
    # an ``is not None`` test would have read it as one -- the same collapse
    # of "cannot tell" into "fine" that rule (c) exists to stop.
    assert (isinstance(verdict, tuple)) is exempted, name


def test_an_unreachable_caller_is_refused_and_says_why(tmp_path):
    """Rule (c), and the message that makes its cause findable.

    This is the shape the guard is one refactor away from meeting: move the
    boot snapshot off the startup path onto a worker thread, and the test
    that drove the boot is on another stack. Before rule (c) that granted the
    exemption for *every* call -- the exempt frame was found, no test frame
    was visible above it (the test is on another stack), so (b) concluded
    "no test asked". The guard would have gone on reporting green while
    enforcing nothing, and the premise it protects is the one tree-hash
    receipt reuse stands on.

    Two things are pinned. The verdict is a third value, not ``None``, so no
    caller can collapse it back into "refused for the ordinary reason". And
    the refusal says which question went unanswered, because the person who
    moved the read is the only one who can hand the caller down to it, and a
    bare "read the repository's history" would send them looking at the read
    instead of at the move.
    """
    threaded = [
        _Frame(_RS, "_git"),
        _Frame(_RS, "code_snapshot"),
        _Frame("C:/Python313/Lib/concurrent/futures/thread.py", "run"),
        _Frame("C:/Python313/Lib/threading.py", "_bootstrap_inner"),
    ]
    assert decide(threaded) is UNKNOWN_CALLER
    assert decide(threaded) is not None, (
        "must not read as the ordinary refusal -- the cause is different"
    )

    # The raise site, with the verdict forced: staging the real thread path
    # would mean moving product code onto a thread inside a test, and what
    # is under test here is what the guard *says* when it gets this verdict.
    import _repo_history_guard as guard_module

    real_exempt = guard_module.exempt
    guard_module.exempt = lambda: UNKNOWN_CALLER
    guard = Guard(tmp_path).install()
    try:
        with pytest.raises(RepoHistoryRead) as caught:
            subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(tmp_path),
                capture_output=True,
            )
    finally:
        guard.uninstall()
        guard_module.exempt = real_exempt

    message = str(caught.value)
    assert "thread" in message, "the cause has to name the thread boundary"
    assert "could not be" in message, "it has to say the question went unanswered"


def test_an_exempt_frame_does_not_license_a_different_command(tmp_path):
    """The exemption is a caller AND a command, so it cannot spread.

    Rule (a) skips test frames on purpose -- a test that installs a
    ``subprocess.run`` shim puts it in the middle of the real chain, and
    counting it as a foreign caller turned three green tests red. That
    deliberate hole means a shim could dispatch *some other* read of this
    repository and ride through on ``code_snapshot``'s exemption. Naming the
    command in the table closes it: nothing today does this, and nothing
    later can start.
    """
    from _repo_history_guard import Guard, decide

    guard = Guard(tmp_path).install()          # tmp_path: the live one stays on
    try:
        entry = decide(
            [
                _Frame(_GUARD, "exempt"),
                _Frame(subprocess.__file__, "run"),
                _Frame(_RS, "_git"),
                _Frame(_RS, "code_snapshot"),
                _Frame(_BOOT, "_serve"),
                _Frame("F:/x/tests/test_restart_gate.py", "test_boot"),
            ]
        )
        assert entry is not None
        assert tuple(["rev-parse", "HEAD"]) == entry[2]
        assert tuple(["log", "-1"]) != entry[2], (
            "a second command under the same caller must not match the entry"
        )
    finally:
        guard.uninstall()
