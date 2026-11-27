"""The one-way board backup (claunch-v9bpb).

The rules under test are the user's, not mine: backup only, never adopt,
never force, never write ``sync.remote``, and push only after the board has
been quiet.

Nothing here goes near a real board or a real remote: every runner is a stub
and every path is ``tmp_path``. ``bd`` is never forked.
"""
import ast
import asyncio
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
        if "remote" in argv and "list" in argv:
            return 0, "origin  file:///r.git\n", ""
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

    **It cannot see what the module only NAMES** (review s7073-b, tip
    8b0026adc). ``bd`` writes ``sync.remote`` itself, at run time, so no line
    of this source carries it. This test therefore answers "no claunch code
    writes the key"; the advice the refusal hands a person is a different
    proposition, pinned by
    ``test_the_refusal_warns_that_the_command_writes_sync_remote``.
    """
    src = Path(bk.__file__).read_text(encoding="utf-8")
    # The key may be NAMED -- in the docstring, and in the refusal message
    # that warns a person bd's own command writes it. What must not exist is
    # an argv this module BUILDS. A line-based token test cannot tell those
    # apart (it fired on the warning prose when it was added, measured at
    # 8b0026adc), so the check is on argv literals in the syntax tree.
    argv = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, (ast.List, ast.Tuple)):
            # NOT "every element is a constant": an argv built with a real
            # path in it (``[..., str(board.db), "config", ...]``) then
            # escapes the check, which is how the first version of this
            # guard let a planted command through (mutation B, 8b0026adc).
            hits = [e.value for e in node.elts
                    if isinstance(e, ast.Constant) and isinstance(e.value, str)
                    and "sync.remote" in e.value]
            if hits:
                argv.append(hits)
    assert argv == [], (
        "this module must never build a command against sync.remote (the "
        f"user had it removed from all four boards): {argv}")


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
        if "remote" in argv and "list" in argv:
            return 0, "origin  file:///r.git\n", ""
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
        if "remote" in argv and "list" in argv:
            return 0, "origin  file:///r.git\n", ""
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
        if "remote" in argv and "list" in argv:
            return 0, "origin  file:///r.git\n", ""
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
        if "remote" in argv and "list" in argv:
            return 0, "origin  file:///r.git\n", ""
        board = Path(cwd).name
        return (1, "", "boom") if board == "bad" else (0, "ok", "")

    results = bk.sweep(boards, {}, now=10_000.0, runner=runner)
    assert [r["pushed"] for r in results] == [False, True]


def test_a_failure_then_success_clears_the_error(tmp_path):
    board = _board(tmp_path, last_write=0.0)
    state = {"alpha": {"last_error": "old failure"}}

    def ok_runner(argv, cwd, **kw):
        if "config" in argv:
            return 0, "on\n", ""
        if "remote" in argv and "list" in argv:
            return 0, "origin  file:///r.git\n", ""
        return 0, "Push complete.", ""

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


def _away_from_the_real_home(tmp_path, monkeypatch):
    """Point ``HOME`` (and ``USERPROFILE``) at ``tmp_path`` too.

    The ``home`` fixture moves ``CLAUDE_LAUNCHER_HOME`` but not ``HOME``. On
    the code before claunch-qtycu, ``state_path()`` expanded
    ``~/.claude-launcher`` itself, so running these tests against that code
    would write the machine's real state file. Moving ``HOME`` keeps the red
    run harmless. On Windows ``expanduser`` reads ``USERPROFILE``, not
    ``HOME``, so both move (claunch-jtiaw.1.1.4).
    """
    monkeypatch.setenv("HOME", str(tmp_path / "user-home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "user-home"))
    # The premise of the red run: the old default now lands under tmp_path.
    import os
    old_default = Path(os.path.expanduser("~/.claude-launcher"))
    assert old_default == tmp_path / "user-home" / ".claude-launcher"
    return old_default


def test_each_launcher_home_gets_its_own_state_file(tmp_path, monkeypatch):
    """Two daemon instances with different launcher homes keep separate
    stamps (claunch-qtycu). Before the fix both wrote ~/.claude-launcher."""
    _away_from_the_real_home(tmp_path, monkeypatch)
    a, b = tmp_path / "home-a", tmp_path / "home-b"
    monkeypatch.setenv("CLAUDE_LAUNCHER_HOME", str(a))
    assert bk.note_write("board-a", now=1.0) is True
    monkeypatch.setenv("CLAUDE_LAUNCHER_HOME", str(b))
    assert bk.note_write("board-b", now=2.0) is True

    assert bk.state_path() == b / "beads-backup.json"
    assert set(bk.load_state(a / "beads-backup.json")) == {"board-a"}
    assert set(bk.load_state(b / "beads-backup.json")) == {"board-b"}


def test_a_real_launcher_home_is_refused_in_a_test(tmp_path, monkeypatch):
    """The claunch-gziru guard covers the backup state file: a test whose
    launcher home resolves to a home the suite marked as real fails instead
    of stamping fake boards into the developer's state file (claunch-qtycu).
    """
    from claude_launcher import config

    # The marked home is the very path the old code computed, so the old code
    # walks into it and this test is red there.
    real = _away_from_the_real_home(tmp_path, monkeypatch)
    monkeypatch.setenv("CLAUDE_LAUNCHER_HOME", str(real))
    monkeypatch.setenv(config.TEST_REAL_HOMES_ENV, str(real))

    with pytest.raises(config.RealHomeInTest):
        bk.state_path()
    # note_write swallows ordinary failures; this one must surface, or a test
    # that lost its isolation passes with only a log line.
    with pytest.raises(config.RealHomeInTest):
        bk.note_write("claunch-default", now=1.0)
    assert not (real / "beads-backup.json").exists()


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


# --------------------------------------------------------------------------- #
# the trigger's input side
# --------------------------------------------------------------------------- #
def test_a_write_marks_the_board_and_a_read_does_not():
    """Reads are most of the traffic. Marking them would make every board
    perpetually "just written" and therefore never quiet."""
    for verb in ("create", "update", "close", "comment", "dep", "import"):
        assert bk.marks_a_write([verb, "x"]) is True, verb
    for verb in ("list", "show", "export", "ready", "search", "count"):
        assert bk.marks_a_write([verb]) is False, verb


def test_a_flag_before_the_verb_does_not_hide_it():
    """``bd --db X create`` is the shape claunch actually runs."""
    assert bk.marks_a_write(["--db", "/p/beads.db", "create", "--title", "t"])


def test_record_write_stamps_in_place():
    state = {}
    bk.record_write("alpha", state, 1234.0)
    assert state["alpha"]["last_write"] == 1234.0


def test_the_server_check_never_stops_anything(tmp_path):
    """Step 1 of a restore asks only whether the server is stopped.

    Daemon and server shutdown is a person's (the standing rule). This pins
    that the check is a PROBE: it answers, it does not act.
    """
    import inspect
    src = inspect.getsource(bk)
    # No shutdown path anywhere in this module.
    for forbidden in ("daemon stop", "daemon restart", "shutdown(", "kill(",
                      "SIGTERM", "SIGKILL", "terminate()"):
        assert forbidden not in src, (
            f"{forbidden!r} appears in beads_backup -- a backup module must "
            f"never stop a server or the daemon")


def test_the_restore_step_table_names_a_person_for_the_server_stop():
    """The steps are the contract; step 1 is a person's.

    Kept as a test because the table lives in a board comment (outside this
    repo) and the rule -- never auto-stop -- is what the code must not grow.
    """
    steps = bk.RESTORE_STEPS
    first = steps[0]
    assert first["needs_server_stopped"] is True
    assert first["by"] == "person"
    # And the destructive step keeps the old store aside rather than deleting.
    store = next(s for s in steps if s.get("touches_data_root"))
    assert store["action"].startswith("mv")
    assert "rm" not in store["action"]


def test_the_verb_survives_every_global_flag_claunch_passes():
    """The CLI's own invocations, verbatim shapes."""
    cases = {
        ("--db", "/p/beads.db", "create", "--title", "t"): "create",
        ("--db", "/p/beads.db", "--actor", "s1", "close", "x"): "close",
        ("-C", "/p", "list"): "list",
        ("--db", "/p/beads.db", "comments", "add", "x", "hi"): "comments",
    }
    for argv, want in cases.items():
        assert bk.verb_of(argv) == want, (argv, bk.verb_of(argv))


def test_the_verb_comes_from_the_existing_policy_layer():
    """A second parser is a second answer. This asks the policy layer.

    The shapes below are the ones an ad-hoc scan gets WRONG: an option after
    the first word, an inline ``=`` value, and a value-taking global whose
    value looks like a verb.
    """
    from claude_launcher import cli_beads

    for argv in (
        ("--db", "/p/beads.db", "create", "--title", "t"),
        ("--db", "/p/beads.db", "--actor", "s1", "close", "x"),
        ("config", "--json", "set", "k", "v"),
        ("--db=/p/beads.db", "update", "x"),
        ("-C", "/p", "list"),
        ("-C/p", "create", "x"),
    ):
        assert bk.verb_of(argv) == cli_beads.normalized_for_policy(argv)[0], argv


def test_an_inline_value_and_a_value_that_looks_like_a_read_agree():
    """``--actor list`` must not make a write look like a read.

    This is the shape that separates a real policy layer from a scan: the
    word after a value-taking global is a VALUE, not the subcommand.
    """
    assert bk.verb_of(("--actor", "list", "create", "x")) == "create"
    assert bk.marks_a_write(("--actor", "list", "create", "x")) is True
    assert bk.marks_a_write(("--actor", "create", "list")) is False


# --------------------------------------------------------------------------- #
# the worker: the clock and the state file, not the decision
# --------------------------------------------------------------------------- #
def test_one_sweep_writes_state_and_reports(tmp_path):
    """``sweep_once`` is the whole pass; the loop adds only the clock."""
    state_file = tmp_path / "state.json"
    board = _board(tmp_path, last_write=0.0)

    def runner(argv, cwd, **kw):
        if "config" in argv:
            return 0, "on\n", ""
        if "remote" in argv and "list" in argv:
            return 0, "origin  file:///r.git\n", ""
        return 0, "Push complete.", ""

    worker = bk.BackupWorker(quiet=600, daily=86400, state_file=state_file,
                             runner=runner, boards=lambda st: [board],
                             clock=lambda: 10_000.0)
    results = worker.sweep_once()

    assert results == [{"board": "alpha", "pushed": True,
                        "message": "Push complete."}]
    assert bk.load_state(state_file)["alpha"]["last_push"] == 10_000.0
    assert worker.last is results


def test_the_dashboard_rows_show_last_success_and_last_failure(tmp_path):
    state = {"good": {"last_push": 100.0, "last_error": ""},
             "bad": {"last_error": "push failed (1): boom"}}
    boards = [_board(tmp_path, "good"), _board(tmp_path, "bad")]
    worker = bk.BackupWorker(state_file=tmp_path / "s.json",
                             runner=lambda *a, **k: (0, "", ""),
                             boards=lambda st: boards)
    rows = {r["board"]: r for r in worker.report(state)}
    assert rows["good"]["last_push"] == 100.0
    assert rows["good"]["last_error"] == ""
    assert "boom" in rows["bad"]["last_error"]
    assert rows["bad"]["last_push"] is None


def test_a_sweep_that_raises_does_not_kill_the_worker(tmp_path, monkeypatch):
    """The next pass is the only thing that would back the boards up."""
    import asyncio

    calls = {"n": 0}

    def runner(argv, cwd, **kw):
        calls["n"] += 1
        raise RuntimeError("bd exploded")

    board = _board(tmp_path, last_write=0.0)
    worker = bk.BackupWorker(quiet=600, daily=86400,
                             state_file=tmp_path / "s.json", runner=runner,
                             boards=lambda st: [board],
                             clock=lambda: 10_000.0)
    # sweep() turns a raising runner into a result, so this exercises the
    # worker's own guard rather than sweep's.
    monkeypatch.setattr(bk, "sweep", lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError("sweep itself failed")))
    worker.interval = 0.01

    async def go():
        worker.start()
        await asyncio.sleep(0.1)
        await worker.stop()

    asyncio.run(go())          # must not raise


# --------------------------------------------------------------------------- #
# nothing happens until a person turns it on and names the target
# --------------------------------------------------------------------------- #
def test_backup_is_OFF_by_default():
    """A merged editable install IS the deploy.

    If this default were ``True``, the next daemon restart after the merge
    would start pushing boards nobody had chosen to back up. The person turns
    it on; until then every sweep finds nothing to do.
    """
    from claude_launcher import store
    assert store.DAEMON_DEFAULTS["backup_enabled"] is False


def test_every_read_of_the_flag_agrees_with_the_default():
    """Two places read this flag and they must give the same answer.

    The daemon's startup asks ``daemon_config().get("backup_enabled", X)``.
    While ``X`` was ``True`` the default was False only because
    ``daemon_config()`` merges ``DAEMON_DEFAULTS`` -- correct today, wrong the
    moment a path reads the raw block, and the prose and the literal pointed
    opposite ways. This test reads the SOURCE, because the defect is a
    disagreement between two literals rather than a value any run produces.
    """
    from claude_launcher import store
    import re
    src = Path(__file__).resolve().parents[1] / "src" / "claude_launcher"
    default = store.DAEMON_DEFAULTS["backup_enabled"]
    literal = "True" if default else "False"

    offenders = []
    for path in (src / "daemon" / "api.py", src / "beads_backup.py"):
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r'get\(\s*"backup_enabled"\s*,\s*(True|False)\s*\)',
                             text):
            if m.group(1) != literal:
                offenders.append(f"{path.name}: {m.group(0)}")
    assert offenders == [], (
        f"these reads fall back to the opposite of the default "
        f"({default}): {offenders}")


def test_a_board_with_no_registered_remote_is_not_pushed(tmp_path):
    """``--no-adopt`` stops bd DERIVING a remote; it does not stop a wrapper
    from pushing at a board whose owner never chose a target."""
    seen = []

    def runner(argv, cwd, **kw):
        seen.append(list(argv))
        if "remote" in argv and "list" in argv:
            return 0, "No remotes configured.\n", ""
        if "config" in argv:
            return 0, "on\n", ""
        return 0, "Push complete.", ""

    message, ok = bk.push(_board(tmp_path), runner=runner)
    assert ok is False, message
    assert "no Dolt remote is registered" in message
    # And nothing was sent: no push, no commit.
    assert not any("push" in a for a in seen), seen
    assert not any("commit" in a for a in seen), seen


def test_a_sweep_over_unregistered_boards_sends_nothing(tmp_path):
    """The whole path a merged-but-not-enabled machine walks."""
    seen = []

    def runner(argv, cwd, **kw):
        seen.append(list(argv))
        if "remote" in argv and "list" in argv:
            return 0, "No remotes configured.\n", ""
        if "config" in argv:
            return 0, "on\n", ""
        return 0, "Push complete.", ""

    boards = [_board(tmp_path, "a", last_write=0.0),
              _board(tmp_path, "b", last_write=0.0)]
    results = bk.sweep(boards, {}, now=10_000.0, runner=runner)
    assert [r["pushed"] for r in results] == [False, False]
    assert not any("push" in a for a in seen), seen


def test_a_registered_remote_is_recognised_and_pushed(tmp_path):
    """The other half: with the remote present, the push does happen."""
    seen = []

    def runner(argv, cwd, **kw):
        seen.append(list(argv))
        if "remote" in argv and "list" in argv:
            return 0, "origin  file:///r.git\n", ""
        if "config" in argv:
            return 0, "on\n", ""
        return 0, "Push complete.", ""

    _, ok = bk.push(_board(tmp_path), runner=runner)
    assert ok
    assert any("push" in a for a in seen)


def test_a_banner_line_is_not_mistaken_for_a_registered_remote():
    """bd's promo banner has no URL-shaped field, so it is not a remote."""
    board_root = Path("/x")
    board = bk.BoardBackup(name="a", root=board_root, db=board_root / "b")

    def runner(argv, cwd, **kw):
        return 0, ("Thanks for using bd! Quick heads-up: bd shares anonymous\n"
                   "   just which commands get run, never your issues\n"), ""

    assert bk.registered_remotes(board, runner=runner) == ()


# --------------------------------------------------------------------------- #
# the trigger must be able to FIRE (measured 2026-11-21)
# --------------------------------------------------------------------------- #
# Two breaks were found by probe before the dashboard was written. Either one
# alone leaves every board pushed never:
#
#  1. `record_write` has no production caller, so no `last_write` is ever
#     stamped;
#  2. `boards_from_registry` does not read `last_write` from the state file
#     the way it reads `last_push`, so even a stamp in the file would be
#     dropped when the worker rebuilds its boards each sweep.
#
# With both, `due()` answers False forever and the only remaining arm is the
# daily net -- which needs a `last_push` that a never-pushing worker never
# sets. The feature would push nothing, and a dashboard reading `report()`
# would draw "never" for every board as though that were normal.
def test_a_write_stamp_in_the_state_file_survives_into_the_board():
    """The state file is the carrier. A board built from it must know when it
    was last written, or `due()` cannot see the quiet window at all."""
    state = {}
    bk.record_write("alpha", state, 1_000_000.0)
    saved = {k: dict(v) for k, v in state.items()}

    board = bk.board_from_state("alpha", Path("/w/alpha"), Path("/w/a/b.db"),
                                saved)
    assert board.last_write == 1_000_000.0, (
        "the write stamp in the state file did not reach the board, so the "
        "quiet window can never elapse")
    assert board.due(1_000_600.0, quiet=600, daily=86400) is True


def test_sweep_reads_the_write_stamp_from_the_state_file(tmp_path):
    """A sweep given a stale stamp in `state` must see it, even though it
    rebuilds nothing: `sweep` is what the thread calls each pass."""
    calls = []

    def runner(argv, cwd, **kw):
        calls.append(list(argv))
        if "remote" in argv and "list" in argv:
            return 0, "origin  file:///r.git\n", ""
        if "config" in argv:
            return 0, "on\n", ""
        return 0, "Push complete.", ""

    board = bk.BoardBackup(name="alpha", root=tmp_path, db=tmp_path / "b.db")
    state = {"alpha": {"last_write": 1_000_000.0}}
    results = bk.sweep([board], state, 1_000_600.0, quiet=600, daily=86400,
                       runner=runner)
    assert results[0]["pushed"] is True, (
        "a board whose last write is an hour old was not due: the stamp in "
        f"the state file was not read ({results})")
    assert any("push" in a for a in calls)


def test_the_seam_that_stamps_a_write_is_wired_into_both_call_paths():
    """Wiring, read off the source: the two places a board is written must
    both stamp. One of them alone leaves half the traffic invisible.

    Read from the SOURCE, because the defect this pins is an absent CALL, not
    a wrong value: a test that builds the hook itself (the way the rag tests
    do) proves the seam works and says nothing about whether anything hangs
    on it -- which is exactly how `record_write` ended up with no caller.
    """
    import claude_launcher.cli_beads as cli
    pkg = Path(bk.__file__).parent
    api_src = (pkg / "daemon" / "api.py").read_text(encoding="utf-8")
    cli_src = Path(cli.__file__).read_text(encoding="utf-8")
    # The daemon's wiring is the hook REGISTRATION, not the call: the call
    # lives in `write_hook` and is pinned by the two tests above. Asserting on
    # the call's spelling here would go red on a refactor that kept the hook.
    assert "board.write_hooks.append(beads_backup.write_hook(board))" in api_src, (
        "no daemon write path stamps the backup's write clock, so every "
        "write the dashboard makes is invisible to the debounce")
    assert "beads_backup.note_write" in cli_src, (
        "`claunch beads` never stamps the backup's write clock, so every "
        "write a session makes is invisible to the debounce")


def test_the_daemon_hook_fires_with_the_board_name_the_state_file_uses(
        tmp_path, monkeypatch):
    """The hook is wired to the name `report()` and `due()` are keyed by.

    A hook that stamps `root.name` for a board whose board-name is different
    writes a second entry nobody reads: the file gains rows, `report` gains
    nothing, and the board stays "not due" while looking stamped.
    """
    from claude_launcher import beads_db

    stamped = []
    monkeypatch.setattr(bk, "note_write",
                        lambda name, **kw: stamped.append(name) or True)

    class FakeBoard:
        def ref_for(self, root):
            # Deliberately DIFFERENT from the directory's own name: that is
            # the shape that makes `root.name` a plausible-looking wrong
            # answer.
            return beads_db.BoardRef(
                name="claunch", db=str(tmp_path / "b.db"), root=str(root))

    hook = bk.write_hook(FakeBoard())
    hook(Path("/some/dir/named/alpha"))
    assert stamped == ["claunch"], (
        "the daemon's write hook did not stamp the BOARD's name")


def test_the_daemon_hook_says_nothing_when_the_root_resolves_to_no_board(
        monkeypatch):
    """A hook that stamped a guess would create a row for a board that does
    not exist, and no sweep would ever clear it."""
    stamped = []
    monkeypatch.setattr(bk, "note_write",
                        lambda name, **kw: stamped.append(name) or True)

    class NoBoard:
        def ref_for(self, root):
            return None

    bk.write_hook(NoBoard())(Path("/nowhere"))
    assert stamped == []


# --------------------------------------------------------------------------- #
# the dashboard's rows must let three "not backed up" states be told apart
# --------------------------------------------------------------------------- #
# The screen can print whatever the daemon sends; what it CANNOT compute is
# why a board is not due. "never pushed", "nothing to send" and "the last
# attempt failed" all draw as an empty second column, and they call for three
# different actions. So the sentence is decided here.
def test_report_says_an_idle_board_has_nothing_to_send(tmp_path):
    worker = bk.BackupWorker(
        state_file=tmp_path / "s.json", clock=lambda: 10_000.0,
        boards=lambda st: [_board(tmp_path, "alpha")])
    rows = worker.report({}, now=10_000.0)
    assert rows[0]["due"] is False
    assert "nothing to send" in rows[0]["why"], rows[0]["why"]


def test_report_says_a_failed_board_is_waiting_for_a_retry(tmp_path):
    board = _board(tmp_path, "alpha")
    worker = bk.BackupWorker(
        state_file=tmp_path / "s.json", clock=lambda: 10_000.0,
        boards=lambda st: [board])
    state = {"alpha": {"last_error": "push failed (1): rejected"}}
    rows = worker.report(state, now=10_000.0)
    assert "retried" in rows[0]["why"], rows[0]["why"]
    assert rows[0]["last_error"] == "push failed (1): rejected"


def test_report_counts_down_a_quiet_window(tmp_path):
    worker = bk.BackupWorker(
        quiet=600, state_file=tmp_path / "s.json", clock=lambda: 10_000.0,
        boards=lambda st: [_board(tmp_path, "alpha")])
    state = {"alpha": {"last_write": 10_000.0 - 100}}
    rows = worker.report(state, now=10_000.0)
    assert rows[0]["due"] is False
    assert "500s to go" in rows[0]["why"], rows[0]["why"]


def test_report_says_due_now_when_the_window_has_passed(tmp_path):
    worker = bk.BackupWorker(
        quiet=600, state_file=tmp_path / "s.json", clock=lambda: 10_000.0,
        boards=lambda st: [_board(tmp_path, "alpha")])
    state = {"alpha": {"last_write": 10_000.0 - 601}}
    rows = worker.report(state, now=10_000.0)
    assert rows[0]["due"] is True
    assert rows[0]["why"] == "due now"


def test_report_reads_the_write_clock_the_same_way_sweep_does(tmp_path):
    """report() must not answer about a different board than sweep() uses:
    the dashboard showing "nothing to send" while the sweep is about to push
    is the disagreement this pins."""
    worker = bk.BackupWorker(
        quiet=600, state_file=tmp_path / "s.json", clock=lambda: 10_000.0,
        boards=lambda st: [_board(tmp_path, "alpha")])
    state = {"alpha": {"last_write": 10_000.0 - 601}}
    assert worker.report(state, now=10_000.0)[0]["due"] is True
    calls = []

    def runner(argv, cwd, **kw):
        calls.append(list(argv))
        if "remote" in argv and "list" in argv:
            return 0, "origin  file:///r.git\n", ""
        if "config" in argv:
            return 0, "on\n", ""
        return 0, "Push complete.", ""

    bk.sweep([bk.BoardBackup(name="alpha", root=tmp_path,
                             db=tmp_path / "b.db")], dict(state), 10_000.0,
             quiet=600, runner=runner)
    assert any("push" in a for a in calls), (
        "report() said due but the sweep skipped it")


# --------------------------------------------------------------------------- #
# the routes the dashboard calls
# --------------------------------------------------------------------------- #
# The worker's answers are tested above; these pin what the SCREEN receives.
# Both routes are what the card draws from, and an absent worker is the
# default state (`backup_enabled: false`), so it must be answered rather than
# 404'd -- a card that gets a 404 draws an error where "off" belongs.
def _serve(tmp_path, board=None, worker=None):
    from aiohttp.test_utils import TestClient, TestServer
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager
    import time as _time

    mgr = SessionManager(idle_threshold=0.5, scrollback=200,
                         restore_default=True)
    mm = MeshManager(mgr, root=tmp_path / "mesh")
    app = build_app(mgr, "sekrit", started_at=_time.monotonic(),
                    mesh=mm, beads=board)
    if worker is not None:
        app["beads_backup"] = worker
    return TestClient(TestServer(app)), app


async def _connection_doc(client):
    """The backup block off /api/beads/connection.

    Freshness: the view computes in a background task, so the FIRST answer is
    `computing` with no value. A second read after a short wait is the shape
    the tab actually draws, and asserting on the first would pass while the
    block was never computed.

    An ASYNC helper, not one that calls `asyncio.run`: every caller is already
    inside a loop, and a nested run raises. (Measured: the first version did
    exactly that and left an un-awaited coroutine warning behind.)
    """
    doc = {}
    for _ in range(50):
        doc = await (await client.get("/api/beads/connection",
                                      headers=BEARER)).json()
        if not doc.get("computing"):
            return doc
        await asyncio.sleep(0.05)
    return doc


BEARER = {"Authorization": "Bearer sekrit"}


def test_the_connection_answer_carries_off_when_no_worker_runs(tmp_path):
    """The default state, on the answer the tab already draws.

    Off is ANSWERED rather than omitted: a card that draws nothing looks like
    a daemon too old to have the feature, and the operator then goes looking
    for a setting that is simply off.
    """
    async def run():
        client, _app = _serve(tmp_path)
        await client.start_server()
        try:
            doc = await _connection_doc(client)
            backup = doc["backup"]
            assert backup["enabled"] is False, backup
            assert backup["boards"] == []
            assert "backup_enabled" in backup["why"], backup
        finally:
            await client.close()

    asyncio.run(run())


def test_the_standalone_backup_route_still_answers_off(tmp_path):
    """Kept for a caller that wants the state WITHOUT the whole tab answer;
    the card itself uses `/api/beads/connection`."""
    async def run():
        client, _app = _serve(tmp_path)
        await client.start_server()
        try:
            doc = await (await client.get("/api/beads/backup",
                                          headers=BEARER)).json()
            assert doc["enabled"] is False, doc
            assert doc["boards"] == []
            assert "backup_enabled" in doc["why"], doc
        finally:
            await client.close()

    asyncio.run(run())


def test_the_manual_route_refuses_when_no_worker_runs(tmp_path):
    """409, with the reason the card shows -- not a 200 that did nothing."""
    async def run():
        client, _app = _serve(tmp_path)
        await client.start_server()
        try:
            resp = await client.post("/api/beads/backup/now", headers=BEARER)
            doc = await resp.json()
            assert resp.status == 409, doc
            assert doc["requested"] is False
            assert "not running" in doc["why"]
        finally:
            await client.close()

    asyncio.run(run())


def test_the_manual_route_asks_the_worker_and_answers_at_once(tmp_path):
    """The button must not hold the response for a push: ``bd`` forks, and
    the worker sweeps in a thread."""
    asked = []

    class Worker:
        last_at = None
        last = []

        def request_now(self):
            asked.append(True)

        def report(self, state):
            return [{"board": "claunch", "last_push": None, "last_write": None,
                     "last_error": "", "last_message": "", "due": False,
                     "why": "nothing to send"}]

    async def run():
        client, _app = _serve(tmp_path, worker=Worker())
        await client.start_server()
        try:
            # The card's source is the connection answer, so that is what is
            # checked here: a worker whose rows never reached it would leave
            # the screen on "loading backup state…" forever.
            doc = await _connection_doc(client)
            assert doc["backup"]["enabled"] is True, doc["backup"]
            assert doc["backup"]["boards"][0]["board"] == "claunch"
            assert doc["backup"]["boards"][0]["why"] == "nothing to send"

            resp = await client.post("/api/beads/backup/now", headers=BEARER)
            body = await resp.json()
            assert resp.status == 200, body
            assert body["requested"] is True
            assert asked == [True]
        finally:
            await client.close()

    asyncio.run(run())


def test_the_daemon_actually_starts_the_worker_when_it_is_enabled(tmp_path):
    """The worker must be STARTED, not merely constructible.

    Measured 2026-11-21: this block said ``from . import beads_backup`` -- the
    daemon's own package, where the module does not exist. The ImportError was
    swallowed by the ``except`` that exists so a bad backup cannot stop the
    daemon, so the feature was dead in production with every unit test green
    (they build ``BackupWorker`` directly). So this asserts on the app's own
    key and on the absence of the warning, not on the class.
    """
    import logging

    from claude_launcher import store

    real = store.daemon_config

    def enabled():
        cfg = dict(real())
        cfg["backup_enabled"] = True
        return cfg

    store.daemon_config = enabled
    records = []

    class Grab(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = Grab()
    log = logging.getLogger("claunch.daemon.api")
    log.addHandler(handler)
    try:
        async def run():
            client, app = _serve(tmp_path)
            await client.start_server()
            try:
                return app
            finally:
                await client.close()

        app = asyncio.run(run())
    finally:
        store.daemon_config = real
        log.removeHandler(handler)

    assert app.get("beads_backup") is not None, (
        "the daemon did not start the backup worker even with the flag on: "
        f"{[m for m in records if 'backup' in m]}")
    assert not [m for m in records if "backup worker did not start" in m], (
        f"the worker failed to start: {records}")


# --------------------------------------------------------------------------- #
# the refusal must name a command that EXISTS (review, s7073-b, 45d734ad4)
# --------------------------------------------------------------------------- #
# The message used to say "set it up with `claunch beads backup setup`". That
# subcommand does not exist: `cli_beads._cmd` special-cases only
# service/shared-server/migrate, so `backup` fell through to bd and was
# refused by the call policy. Enabling the flag would then have left every
# board recording that refusal on every sweep, with the dashboard drawing
# "on" and nothing saying why. The old test asserted only the first clause,
# so the defect sat behind a green suite.
#
# These three pin the property rather than the wording: the command named in
# the message is one claunch actually dispatches, and it is runnable.
def _refusal_message(tmp_path):
    def runner(argv, cwd, **kw):
        if "remote" in argv and "list" in argv:
            return 0, "No remotes configured.\n", ""
        return 0, "", ""
    message, ok = bk.push(_board(tmp_path), runner=runner)
    assert ok is False
    return message


def test_the_refusal_does_not_name_a_claunch_subcommand_that_does_not_exist(
        tmp_path):
    """A `claunch ...` command in the message must be one claunch dispatches.

    Read from the source the way a caller would experience it: the words
    `claunch beads <word>` in the message are looked up in `_cmd`'s
    special-case list. A command that is not there goes to bd and is refused.
    """
    import re
    import claude_launcher.cli_beads as cli

    message = _refusal_message(tmp_path)
    src = Path(cli.__file__).read_text(encoding="utf-8")
    named = re.findall(r"`claunch beads (\w+)", message)
    assert named == [], (
        "the refusal names a claunch subcommand it must not: the message "
        f"sent the reader to `claunch beads {named[0] if named else ''}`, "
        "and no such subcommand is dispatched. Measured on 45d734ad4: "
        "`claunch beads backup setup` -> refused by the board call policy, "
        "because `backup` has no call site and falls through to bd. "
        f"message was: {message!r}")
    assert 'words[:1] == ["backup"]' not in src, (
        "a backup subcommand now exists -- the message may name it again, "
        "and this test should be updated to check it is dispatched")


def test_the_refusal_names_a_bd_command_a_person_can_run(tmp_path):
    """The message must point at bd's own `dolt remote add`, with the real path.

    That is the one route that exists on this branch, and it carries the
    board's database path so the reader does not have to derive it.
    """
    message = _refusal_message(tmp_path)
    assert "dolt remote add" in message, message
    assert str(tmp_path) in message, (
        f"the message does not carry the board's db path: {message!r}")
    assert "--allow-git-origin" in message, (
        "bd refuses a remote URL equal to the git origin without this flag, "
        f"so omitting it sends the reader into a second refusal: {message!r}")


def test_the_refusal_warns_that_the_command_writes_sync_remote(tmp_path):
    """The user had ``sync.remote`` removed from all four boards.

    Review s7073-b measured, on an isolated board, that ``bd dolt remote add``
    writes ``sync.remote: <url>`` into ``config.yaml`` -- regardless of
    ``--allow-git-origin``. This module's other guard only reads its own
    source, so it cannot see a command it merely NAMES: whether claunch writes
    the key and whether the advice it hands the reader writes it are two
    different propositions. The reader cannot predict this, so the message
    says it, with the one command that undoes it.
    """
    message = _refusal_message(tmp_path)
    assert "sync.remote" in message, (
        "the advised command writes sync.remote (bd behaviour), and the "
        f"refusal does not say so: {message!r}")
    assert "config unset sync.remote" in message, (
        "the warning names the side effect but not the command that undoes "
        f"it: {message!r}")


def test_the_message_is_a_result_not_an_exception(tmp_path):
    """Still a result: a raise here would end the sweep for every other board."""
    message = _refusal_message(tmp_path)
    assert isinstance(message, str) and message
