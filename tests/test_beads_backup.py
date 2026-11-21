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
        text = path.read_text()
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
