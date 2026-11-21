"""The one-way board backup (claunch-v9bpb).

The rules under test are the user's, not mine: backup only, never adopt,
never force, never write ``sync.remote``, and push only after the board has
been quiet.

Nothing here goes near a real board or a real remote: every runner is a stub
and every path is ``tmp_path``. ``bd`` is never forked.
"""
import json
from pathlib import Path

import pytest

from claude_launcher import beads_backup as bk


def _board(tmp_path, name="alpha", **kw):
    root = tmp_path / name
    root.mkdir()
    return bk.BoardBackup(name=name, root=root, db=root / ".beads" / "beads.db",
                          **kw)


# --------------------------------------------------------------------------- #
# the two rules that would do damage if they slipped
# --------------------------------------------------------------------------- #
def test_the_push_argv_never_adopts_and_never_forces(tmp_path):
    """``--no-adopt`` always, ``--force`` never.

    Adoption is how a wrapper silently registers a remote nobody asked for;
    ``--force`` is how it overwrites a remote that moved on. Both are pinned
    by argv, because a future refactor that "simplifies" the flags would not
    change any message this module prints.
    """
    seen = []

    def runner(argv, cwd, **kw):
        seen.append(list(argv))
        if "config" in argv:
            return 0, "on\n", ""
        return 0, "Push complete.", ""

    board = _board(tmp_path)
    message, ok = bk.push(board, runner=runner)
    assert ok, message

    pushes = [a for a in seen if "push" in a]
    assert pushes, seen
    assert "--no-adopt" in pushes[0], pushes[0]
    assert "--force" not in pushes[0], pushes[0]
    assert pushes[0][pushes[0].index("--remote") + 1] == bk.REMOTE_NAME


def test_nothing_in_this_module_writes_sync_remote(tmp_path):
    """The user had ``sync.remote`` removed from all four boards.

    The guard is on the SOURCE, because the failure would be a line someone
    adds later, not a value this run computes.
    """
    src = Path(bk.__file__).read_text()
    # The key may be NAMED (the module docstring says it is never written);
    # what must not exist is a command that sets it.
    writes = [line.strip() for line in src.splitlines()
              if "sync.remote" in line
              and ("set" in line or "config" in line)]
    assert writes == [], (
        "this module must never write sync.remote back (the user had it "
        f"removed from all four boards): {writes}")


# --------------------------------------------------------------------------- #
# the debounce
# --------------------------------------------------------------------------- #
def test_a_write_that_went_quiet_is_due():
    board = bk.BoardBackup(name="a", root=Path("/x"), db=Path("/x/b"),
                           last_write=1000.0)
    assert board.due(1000.0 + 599) is False, "still quiet window"
    assert board.due(1000.0 + 600) is True


def test_no_write_means_only_the_daily_safety_net():
    board = bk.BoardBackup(name="a", root=Path("/x"), db=Path("/x/b"),
                           last_write=None, last_push=1000.0)
    assert board.due(1000.0 + 86399) is False
    assert board.due(1000.0 + 86400) is True


def test_a_board_never_pushed_and_never_written_is_not_due():
    """Nothing to send and no schedule to keep. Pushing it would be a push
    nobody asked for on a board that never changed."""
    board = bk.BoardBackup(name="a", root=Path("/x"), db=Path("/x/b"))
    assert board.due(10_000_000.0) is False


# --------------------------------------------------------------------------- #
# auto-commit: push sends commits, not working-set changes
# --------------------------------------------------------------------------- #
def test_a_board_with_auto_commit_off_is_committed_first(tmp_path):
    """Measured: ``dolt.auto-commit`` defaults to ``on``. A board that turned
    it off would push nothing and still report "Push complete"."""
    seen = []

    def runner(argv, cwd, **kw):
        seen.append(list(argv))
        if "config" in argv:
            return 0, "off\n", ""
        return 0, "ok", ""

    board = _board(tmp_path)
    message, ok = bk.push(board, runner=runner)
    assert ok, message
    assert any("commit" in a for a in seen), seen
    # and the commit comes BEFORE the push
    commit_at = next(i for i, a in enumerate(seen) if "commit" in a)
    push_at = next(i for i, a in enumerate(seen) if "push" in a)
    assert commit_at < push_at


def test_a_board_with_auto_commit_on_is_not_committed(tmp_path):
    seen = []

    def runner(argv, cwd, **kw):
        seen.append(list(argv))
        if "config" in argv:
            return 0, "on\n", ""
        return 0, "Push complete.", ""

    bk.push(_board(tmp_path), runner=runner)
    assert not any("commit" in a for a in seen), seen


# --------------------------------------------------------------------------- #
# failure is a result, not an exception
# --------------------------------------------------------------------------- #
def test_a_refused_push_is_reported_and_not_retried(tmp_path):
    """A remote that moved on is a person's decision. The wrapper reports it
    and moves to the next board; it does not force and does not retry."""
    calls = []

    def runner(argv, cwd, **kw):
        calls.append(list(argv))
        if "config" in argv:
            return 0, "on\n", ""
        return 1, "", "Error: remote has changes; --force to overwrite"

    board = _board(tmp_path, last_write=0.0)
    state = {}
    results = bk.sweep([board], state, now=10_000.0, runner=runner)
    assert results[0]["pushed"] is False
    assert "force" in results[0]["message"].lower()
    # Exactly one push attempt: no retry.
    assert len([c for c in calls if "push" in c]) == 1
    # And no --force was appended anywhere.
    assert not any("--force" in c for c in calls)
    assert state["alpha"]["last_error"]


def test_one_failing_board_does_not_stop_the_sweep(tmp_path):
    """An exception would end the sweep and leave the rest unbacked."""
    boards = [_board(tmp_path, "bad", last_write=0.0),
              _board(tmp_path, "good", last_write=0.0)]

    def runner(argv, cwd, **kw):
        if "config" in argv:
            return 0, "on\n", ""
        board = Path(cwd).name
        return (1, "", "boom") if board == "bad" else (0, "ok", "")

    results = bk.sweep(boards, {}, now=10_000.0, runner=runner)
    assert [r["pushed"] for r in results] == [False, True]


def test_a_failure_then_success_clears_the_error(tmp_path):
    board = _board(tmp_path, last_write=0.0)
    state = {"alpha": {"last_error": "old failure"}}

    def ok_runner(argv, cwd, **kw):
        return (0, "on\n", "") if "config" in argv else (0, "Push complete.", "")

    bk.sweep([board], state, now=10_000.0, runner=ok_runner)
    assert state["alpha"]["last_error"] == ""
    assert state["alpha"]["last_push"] == 10_000.0


# --------------------------------------------------------------------------- #
# state file
# --------------------------------------------------------------------------- #
def test_a_corrupt_state_file_reads_as_empty(tmp_path):
    """Refusing to start would cost the backup; one extra push does not."""
    p = tmp_path / "state.json"
    p.write_text("{not json")
    assert bk.load_state(p) == {}


def test_state_round_trips(tmp_path):
    p = tmp_path / "state.json"
    bk.save_state({"a": {"last_push": 5}}, p)
    assert bk.load_state(p) == {"a": {"last_push": 5}}


def test_the_remote_is_registered_with_allow_git_origin(tmp_path):
    """Our URL IS the git origin on purpose, so the flag is the documented
    way through, not a workaround."""
    seen = []

    def runner(argv, cwd, **kw):
        seen.append(list(argv))
        return 0, "", ""

    name = bk.register_remote(_board(tmp_path), "file:///r.git", runner=runner)
    assert name == bk.REMOTE_NAME
    assert "--allow-git-origin" in seen[0], seen[0]
    # the name and URL are positional, BEFORE the trailing flag
    assert seen[0][-3:-1] == [bk.REMOTE_NAME, "file:///r.git"], seen[0]
