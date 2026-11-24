"""No board claunch creates is embedded (claunch-f9sd1).

The invariant is the user's (2026-11-20, th-820326): no beads board on this
machine runs embedded. Existing boards were moved by the migration
(claunch-d4z32). This module pins the CREATION side, one test per path a new
board can come from:

* ``init_plan`` -- the one composer of a creating ``bd init``;
* ``create_board`` -- the CLI's ``run()`` first command and the daemon;
* ``init_board`` -- ``init --workspace``, the Settings button and workspace
  registration, on both its plain and its ``issues.jsonl`` rebuild branch;
* ``plan()`` -- the rebuild a ``claunch beads`` call runs on a fresh clone,
  and a hand-typed ``claunch beads init``;
* the daemon's ``Board.create_board``/``Board.init_board``.

**Why there is no switch any more.** claunch-hz61m made the mode a
machine-wide setting, ``beads.shared_server``, off unless someone turned it
on. On 2026-11-24 a new workspace (ue-setup) got an embedded board because
the key was absent on this machine. So every test here runs with the
settings key absent, false AND true, and asserts the same answer: the key
is not read at all (``store.load`` is made to fail where it matters).

Nothing here forks ``bd``: every runner is a recorder, because a real
``bd init --shared-server`` reaches the machine's one shared Dolt server.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from claude_launcher import beads_db, cli_beads, store


def _ref(tmp_path, name="alpha"):
    root = tmp_path / "trees" / name
    root.mkdir(parents=True, exist_ok=True)
    return beads_db.BoardRef(
        name=name, db=str(root / ".beads" / "beads.db"),
        root=str(root), workspace=str(root),
    )


#: The settings a machine may carry: no key (this machine before 15:47 on
#: 2026-11-24), the old switch turned off, and the old switch turned on.
SETTINGS = {
    "absent": None,
    "false": False,
    "true": True,
}


@pytest.fixture(params=sorted(SETTINGS))
def settings(request):
    """Write the isolated home's settings file in one of :data:`SETTINGS`.

    The file is the throwaway one the conftest ``home`` fixture points at --
    the real ``~/.claude-launcher/.claunch.yaml`` is never read or written.
    """
    value = SETTINGS[request.param]

    def _mutate(doc):
        if value is None:
            doc.pop("beads", None)
        else:
            doc.setdefault("beads", {})["shared_server"] = value

    store.update(_mutate)
    return request.param


@pytest.fixture
def no_settings_read(monkeypatch):
    """Make reading the settings file fail, for a call that must not."""
    def boom(*a, **k):  # pragma: no cover -- reaching this is the failure
        raise AssertionError("the settings file was read to decide a board's mode")

    monkeypatch.setattr(store, "load", boom)


def _capturing_runner(seen):
    def runner(argv, cwd):
        seen.append(list(argv))
        if "init" in argv:
            db = Path(argv[argv.index("--db") + 1])
            (db.parent / beads_db.DOLT_DIR_NAME).mkdir(parents=True,
                                                       exist_ok=True)
        return 0, "", ""

    return runner


def _inits(seen):
    return [a for a in seen if "init" in a]


# --------------------------------------------------------------------------- #
# init_plan -- the one composer
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("explicit", [None, True])
def test_init_plan_always_asks_for_the_shared_server(
        tmp_path, settings, explicit):
    plan_ = cli_beads.init_plan(_ref(tmp_path), shared_server=explicit)
    assert plan_.argv == [
        "bd", "--db", plan_.argv[2], "init", "--prefix", "alpha",
        "--shared-server"]
    assert plan_.shared_server is True


def test_init_plan_reads_no_settings(tmp_path, no_settings_read):
    assert "--shared-server" in cli_beads.init_plan(_ref(tmp_path)).argv


def test_init_plan_refuses_an_embedded_board_with_the_reason(tmp_path):
    with pytest.raises(cli_beads.BeadsError) as exc:
        cli_beads.init_plan(_ref(tmp_path), shared_server=False)
    assert cli_beads.EMBEDDED_REFUSAL in str(exc.value)
    assert "alpha" in str(exc.value)


def test_the_inbox_board_is_on_the_shared_server_like_every_other(tmp_path):
    """claunch-k4trz item 4 made ``inbox`` the one board that never depended
    on the switch. It is now the rule for every board; the inbox keeps its
    own test so the board that motivated the rule stays pinned."""
    plan_ = cli_beads.init_plan(_ref(tmp_path, name=beads_db.INBOX_BOARD))
    assert "--shared-server" in plan_.argv
    assert plan_.shared_server is True


# --------------------------------------------------------------------------- #
# create_board -- the automatic paths
# --------------------------------------------------------------------------- #
def test_create_board_makes_a_shared_server_board(tmp_path, settings):
    seen = []
    ref = _ref(tmp_path)
    cli_beads.create_board(ref, _capturing_runner(seen))
    assert _inits(seen) and "--shared-server" in _inits(seen)[0], seen
    meta = json.loads((Path(ref.root) / ".beads" / "metadata.json").read_text())
    assert meta["dolt_mode"] == "server"


def test_create_board_refuses_embedded_before_anything_is_made(tmp_path):
    ref = beads_db.BoardRef(
        name="never", db=str(tmp_path / "never" / ".beads" / "beads.db"),
        root=str(tmp_path / "never"), workspace=str(tmp_path / "never"))

    def runner(argv, cwd):  # pragma: no cover -- reaching this is the failure
        raise AssertionError(f"bd ran for a refused board: {argv}")

    with pytest.raises(cli_beads.BeadsError, match="embedded"):
        cli_beads.create_board(ref, runner, shared_server=False)
    assert not (tmp_path / "never").exists()


def test_init_board_makes_both_branches_on_the_shared_server(tmp_path, settings):
    """The plain path AND the ``issues.jsonl`` rebuild are two separate
    ``create_board`` calls; a fix that reached only one would leave every
    fresh clone rebuilt embedded."""
    plain_root = tmp_path / "trees" / "plain"
    plain_root.mkdir(parents=True)
    plain = beads_db.BoardRef(
        name="plain", db=str(plain_root / ".beads" / "beads.db"),
        root=str(plain_root), workspace=str(plain_root))
    seen = []
    cli_beads.init_board(plain, _capturing_runner(seen))
    assert _inits(seen)[0].count("--shared-server") == 1

    clone_root = tmp_path / "trees" / "clone"
    (clone_root / ".beads").mkdir(parents=True)
    (clone_root / ".beads" / "issues.jsonl").write_text("", encoding="utf-8")
    clone = beads_db.BoardRef(
        name="clone", db=str(clone_root / ".beads" / "beads.db"),
        root=str(clone_root), workspace=str(clone_root))
    seen.clear()
    cli_beads.init_board(clone, _capturing_runner(seen))
    inits = _inits(seen)
    assert inits and all("--shared-server" in a for a in inits), seen


def _registered(monkeypatch, root, name):
    from claude_launcher import workspaces

    row = workspaces.Workspace(name=name, path=str(root))
    monkeypatch.setattr(workspaces, "list_all", lambda doc=None: [row])
    monkeypatch.setattr(workspaces, "get", lambda name, doc=None: row)
    monkeypatch.setattr(cli_beads.workspaces, "owning", lambda p, doc=None: row)
    monkeypatch.setattr(cli_beads.shutil, "which", lambda name: "/usr/bin/bd")


def test_the_clis_first_command_makes_a_shared_server_board(
        tmp_path, monkeypatch, settings):
    """The real automatic path, not ``create_board`` called by hand: the
    first ``claunch beads`` against a registered workspace -- "workspace add
    and then the first use"."""
    root = tmp_path / "trees" / "auto"
    root.mkdir(parents=True)
    _registered(monkeypatch, root, "auto")
    seen = []
    monkeypatch.setattr(cli_beads, "_subprocess_runner",
                        _capturing_runner(seen))
    cli_beads.run(["list"], cwd=str(root))
    inits = _inits(seen)
    assert inits and "--shared-server" in inits[0], inits


def test_the_jsonl_rebuild_plan_asks_for_the_shared_server(tmp_path, settings):
    """``plan()``'s own rebuild branch composes the init itself (a list of
    commands, not ``create_board``)."""
    root = tmp_path / "clone"
    (root / ".beads").mkdir(parents=True)
    (root / ".beads" / "issues.jsonl").write_text(
        '{"id": "clone-1", "title": "t"}\n', encoding="utf-8")
    cmds = cli_beads.plan(["list"], root, None,
                          db_exists=False, jsonl_exists=True)
    inits = _inits(cmds)
    assert inits and inits[0][-1] == "--shared-server", cmds


# --------------------------------------------------------------------------- #
# the hand-typed `claunch beads init`
# --------------------------------------------------------------------------- #
def test_a_direct_init_without_the_flag_is_refused(tmp_path, settings):
    with pytest.raises(cli_beads.BeadsError) as exc:
        cli_beads.plan(["init", "--prefix", "x"], tmp_path, None,
                       db_exists=False, jsonl_exists=False)
    text = str(exc.value)
    assert cli_beads.EMBEDDED_REFUSAL in text
    assert "claunch beads init --prefix x --shared-server" in text


@pytest.mark.parametrize("spelling", ["--shared-server", "--shared-server=true"])
def test_a_direct_init_with_the_flag_passes_as_typed(tmp_path, spelling):
    cmds = cli_beads.plan(["init", "--prefix", "x", spelling], tmp_path, None,
                          db_exists=False, jsonl_exists=False)
    assert cmds == [["bd", "--db", cmds[0][2], "init", "--prefix", "x",
                     spelling]]


def test_a_direct_init_with_the_flag_set_false_is_refused(tmp_path):
    with pytest.raises(cli_beads.BeadsError, match="needs --shared-server"):
        cli_beads.plan(["init", "--prefix", "x", "--shared-server=false"],
                       tmp_path, None, db_exists=False, jsonl_exists=False)


def test_a_direct_init_without_the_flag_exits_non_zero_before_bd_runs(
        tmp_path, monkeypatch, capsys):
    """Through the command's own dispatch: exit != 0, the reason on stderr,
    and ``bd`` never forked (ue-setup's board came from this call)."""
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=str(tmp_path), check=True)
    real_run = subprocess.run

    def guarded(argv, *a, **k):
        if argv and Path(str(argv[0])).name in ("bd", cli_beads.BINARY):
            raise AssertionError(f"bd was run: {argv}")
        return real_run(argv, *a, **k)

    monkeypatch.setattr(subprocess, "run", guarded)
    monkeypatch.setattr(cli_beads.shutil, "which", lambda name: "/usr/bin/bd")

    class _Args:
        args = ["init", "--prefix", "ue_setup"]
        board_cwd = str(tmp_path)

    assert cli_beads._cmd(_Args()) != 0
    err = capsys.readouterr().err
    assert "needs --shared-server" in err
    assert cli_beads.EMBEDDED_REFUSAL in err
    assert not (tmp_path / ".beads").exists()


# --------------------------------------------------------------------------- #
# the daemon (workspace registration, the Settings button, first use)
# --------------------------------------------------------------------------- #
def test_the_daemons_board_creation_asks_for_the_shared_server(
        tmp_path, settings):
    from claude_launcher.daemon import beads as beads_mod

    seen = []

    class Backend(beads_mod.LocalBackend):
        async def run(self, argv, cwd):
            seen.append(list(argv))
            if "init" in argv:
                db = Path(argv[argv.index("--db") + 1])
                (db.parent / beads_db.DOLT_DIR_NAME).mkdir(
                    parents=True, exist_ok=True)
            return 0, "", ""

        def available(self):
            return True

    board = beads_mod.Board(None, root_for=lambda cwd: cwd, backend=Backend())
    board.available = lambda: True

    asyncio.run(board.init_board(_ref(tmp_path, "registered")))
    asyncio.run(board.create_board(_ref(tmp_path, "first-use")))
    inits = _inits(seen)
    assert len(inits) == 2, seen
    assert all(a[-1] == "--shared-server" for a in inits), inits


# --------------------------------------------------------------------------- #
# the old switch's command and key
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("action", [[], ["status"], ["enable"]])
def test_the_command_answers_on_whatever_the_file_says(
        capsys, settings, action):
    before = store.load()
    assert cli_beads.shared_server_command(action) == 0
    assert "on (fixed)" in capsys.readouterr().out
    assert store.load() == before, "the command wrote the settings file"


def test_status_answers_json(capsys, settings):
    assert cli_beads.shared_server_command(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"shared_server": True}


def test_disable_is_refused_with_the_reason(capsys, settings):
    before = store.load()
    assert cli_beads.shared_server_command(["disable"]) == 1
    err = capsys.readouterr().err
    assert cli_beads.EMBEDDED_REFUSAL in err
    assert store.load() == before


def test_the_command_is_reachable_as_a_beads_verb(capsys):
    """Through the real dispatch, not the function alone: ``beads`` hands
    every word to ``bd``, so a verb that is not intercepted here never runs."""
    class _Args:
        args = ["shared-server", "disable"]
        board_cwd = None

    assert cli_beads._cmd(_Args()) == 1
    assert "cannot be turned off" in capsys.readouterr().err


def test_the_switch_accessors_are_gone():
    """A reader left behind would be a second place the mode is decided."""
    for name in ("shared_server_enabled", "set_shared_server",
                 "SHARED_SERVER_KEY"):
        assert not hasattr(beads_db, name), name


def test_a_stale_key_changes_nothing_and_prints_nothing(
        tmp_path, capsys):
    """This machine's file carries ``beads.shared_server: true`` from
    2026-11-24 15:47. Left in place, it is ignored without a word."""
    store.update(lambda doc: doc.setdefault("beads", {}).update(
        {"shared_server": True}))
    seen = []
    cli_beads.create_board(_ref(tmp_path), _capturing_runner(seen))
    assert "--shared-server" in _inits(seen)[0]
    captured = capsys.readouterr()
    assert captured.err == "" and captured.out == ""


# --------------------------------------------------------------------------- #
# an existing embedded board: warned about, left alone (decision (ii))
# --------------------------------------------------------------------------- #
def _embedded_board(root):
    """A ``.beads/`` that says, in the file ``bd`` writes, that it is
    embedded -- the state every board on this machine is in today."""
    import json

    beads = Path(root) / ".beads"
    beads.mkdir(parents=True, exist_ok=True)
    (beads / "metadata.json").write_text(json.dumps({"dolt_mode": "embedded"}))
    (beads / "embeddeddolt").mkdir(exist_ok=True)
    return beads


def test_an_embedded_board_warns_and_does_nothing(
        tmp_path, capsys):
    """**(ii)**: one ``warn:`` line, ``bd`` called zero times, nothing changed.

    The two halves are one test on purpose. "runner was not called" alone is
    satisfied by the old silent behaviour, and "a warning appeared" alone is
    satisfied by a version that then went ahead and tried to migrate. The
    decision was "warn, and otherwise leave it exactly as it was", so both
    are asserted against the same call.

    A behaviour that REFUSED would also pass a warning-only assertion -- so
    the absence of an exception is part of the pin: this must return
    normally, because option (iii) was rejected (an operator holding only
    embedded boards could then create nothing).
    """
    root = tmp_path / "trees" / "embedded"
    root.mkdir(parents=True)
    _embedded_board(root)
    ref = beads_db.BoardRef(
        name="embedded", db=str(root / ".beads" / "beads.db"),
        root=str(root), workspace=str(root))
    seen = []

    def runner(argv, cwd):  # pragma: no cover -- reaching this is the failure
        seen.append(list(argv))
        raise AssertionError(f"bd was asked to work on an existing board: {argv}")

    # No exception: option (iii) was rejected.
    cli_beads.create_board(ref, runner, shared_server=True)
    err = capsys.readouterr().err
    assert seen == [], seen
    assert err.startswith("warn:"), err
    assert "embedded" in err
    # The message names what the operator would have to run to fix it, which
    # is the whole reason a warning is worth printing.
    assert "claunch-e0sop" in err
    assert "left alone" in err


def test_an_automatic_call_on_an_embedded_board_warns_too(
        tmp_path, capsys, settings):
    """The automatic paths pass no ``shared_server`` at all; the warning has
    to come for them too, or the one case it exists for -- a session's first
    command against a pre-existing embedded board -- would stay silent.
    The old switch decided this; now nothing does, whatever the file says."""
    root = tmp_path / "trees" / "auto-embedded"
    root.mkdir(parents=True)
    _embedded_board(root)
    ref = beads_db.BoardRef(
        name="auto-embedded", db=str(root / ".beads" / "beads.db"),
        root=str(root), workspace=str(root))
    cli_beads.create_board(ref, lambda a, c: (0, "", ""))
    assert "warn:" in capsys.readouterr().err


def test_a_server_board_says_nothing(tmp_path, capsys):
    """The warning must be about a MISMATCH. A board already on the server is
    exactly what claunch makes, and warning about it would make every
    command of every correct board noisy."""
    import json

    root = tmp_path / "trees" / "on-server"
    root.mkdir(parents=True)
    beads = Path(root) / ".beads"
    beads.mkdir(parents=True)
    # BOTH files: a board genuinely on the shared server since claunch-d4z32.
    # This fixture used to write metadata alone -- which is a MISMATCH, and
    # the test passed only because `exists()` then said False, so
    # `create_board` took the creation path and the warning branch never ran.
    # Fixing `exists()` turned the warning on and showed the fixture was
    # never describing the board the test names.
    (beads / "metadata.json").write_text(json.dumps({"dolt_mode": "server"}))
    (beads / "config.yaml").write_text(
        "dolt:\n    shared-server: true\n", encoding="utf-8")
    ref = beads_db.BoardRef(
        name="on-server", db=str(beads / "beads.db"),
        root=str(root), workspace=str(root))
    cli_beads.create_board(ref, lambda a, c: (0, "", ""), shared_server=True)
    assert capsys.readouterr().err == ""


def test_a_board_that_cannot_say_what_it_is_says_nothing(tmp_path, capsys):
    """No ``metadata.json`` is a HALF-WRITTEN board, not an embedded one.

    ``board_uses_shared_server`` answers False for a missing file because it
    must never make a daemon refuse to start. Reused here without that
    distinction, it would warn on every command of a board whose metadata has
    not been written yet -- the loudest possible line, on the board that is
    in the middle of being created.
    """
    root = tmp_path / "trees" / "half"
    beads = root / ".beads"
    beads.mkdir(parents=True)
    # The board must EXIST as something other than its metadata, or
    # create_board takes the creation path and never reaches the warning --
    # which is exactly how this test was vacuous the first time it was
    # written (the mutant that removed the metadata check survived it).
    (beads / "embeddeddolt").mkdir()
    ref = beads_db.BoardRef(
        name="half", db=str(root / ".beads" / "beads.db"),
        root=str(root), workspace=str(root))
    cli_beads.create_board(ref, lambda a, c: (0, "", ""), shared_server=True)
    assert capsys.readouterr().err == ""


# --------------------------------------------------------------------------- #
# the single writer (claunch-d4z32 item 1)
# --------------------------------------------------------------------------- #
def test_only_one_function_writes_a_boards_mode():
    """**The writer is one function, and this is the check that keeps it so.**

    A board's mode lives in two files that do not update each other:
    ``config.yaml``'s ``dolt.shared-server`` (what bd obeys) and
    ``metadata.json``'s ``dolt_mode`` (the copy claunch reads). Every writer
    that shipped before this touched one of them -- ``bd config set`` the
    yaml alone, a hand-run ``bd init --server`` the metadata alone -- and the
    result was a board the two disagreed about.

    Asserted over the AST rather than by grep, because the thing being
    forbidden is a WRITE and the words appear in help text and docstrings.
    Two narrower readings were tried and discarded:

    * matching the whole containing statement flagged
      ``shared_server_command``'s ``argparse.ArgumentParser(description=...)``
      -- help text that names the setting, not a board write;
    * matching every string inside the statement had the same problem, since
      the argparse call is nested in its assignment.

    So each candidate is reduced to the strings that can reach the file: the
    right-hand side of an assignment (its own constants, not those of calls
    inside it), or the arguments of a ``write_text``/``dump`` call.

    **An argv list is not file content.** ``beads_board_migrate`` builds
    ``["bd", ..., "init", "--shared-server"]`` and this test used to read
    that as a write of the string ``--shared-server``. A list assigned to a
    NAME is a command (or any other sequence), never a file body; only a
    subscript or attribute target -- ``doc["dolt_mode"]`` -- is a file
    being built. The argv is also the honest answer to "who writes a
    rebuilt board's mode": bd does, and the migration's job is to check it
    (see ``switch_to_server``).
    """
    import ast
    import pathlib

    def written_strings(node):
        out = set()
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            value = node.value
            targets = (node.targets if isinstance(node, ast.Assign)
                       else [node.target])
            # ``argv = [...]`` / ``argv = [x for x in y]``: a sequence bound
            # to a name. It is a command line, not a document -- nothing in
            # it becomes a file's contents.
            if all(isinstance(t, ast.Name) for t in targets) and isinstance(
                    value, (ast.List, ast.ListComp, ast.Call)):
                return out
            # A call on the RHS is constructing something (`argparse.
            # ArgumentParser(description=...)`) -- its strings are inputs to
            # that call, not to the file. Only a literal that IS the assigned
            # value, or sits inside a dict/subscript being built, counts.
            if isinstance(value, ast.Call):
                return out
            for sub in ast.walk(value):
                if isinstance(sub, ast.Call):
                    continue
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    out.add(sub.value)
            # ``doc["dolt_mode"] = ...`` -- the KEY is a constant too.
            for target in targets:
                for sub in ast.walk(target):
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                        out.add(sub.value)
            return out
        for arg in node.args:
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                out.add(arg.value)
        return out

    root = pathlib.Path(__file__).resolve().parents[1] / "src" / "claude_launcher"
    offenders = []
    for path in sorted(root.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "dolt_mode" not in source and "shared-server" not in source:
            continue
        tree = ast.parse(source)
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if path.name == "beads_service.py" and func.name == "write_board_mode":
                continue
            for inner in ast.walk(func):
                writes_text = (
                    isinstance(inner, ast.Call)
                    and isinstance(inner.func, ast.Attribute)
                    and inner.func.attr in ("write_text", "dump", "safe_dump"))
                if not (isinstance(inner, (ast.Assign, ast.AnnAssign))
                        or writes_text):
                    continue
                if any("dolt_mode" in s or "shared-server" in s
                       for s in written_strings(inner)):
                    offenders.append(
                        f"{path.name}:{func.name}: "
                        f"{(ast.get_source_segment(source, inner) or '')[:70]}")
    assert offenders == [], (
        "a board's mode must be written only by "
        "beads_service.write_board_mode; found:\n" + "\n".join(offenders))


def test_the_single_writer_writes_both_files_every_time(tmp_path):
    """Whatever the mode, BOTH files are written -- including for a new
    embedded board, which is what ``bd init`` alone leaves half-recorded."""
    from claude_launcher import beads_service

    beads = tmp_path / ".beads"
    beads.mkdir()
    (beads / "metadata.json").write_text('{"dolt_mode": "embedded"}')
    (beads / "config.yaml").write_text("issue-prefix: ''\n")

    beads_service.write_board_mode(beads, shared_server=True)
    assert "shared-server: true" in (beads / "config.yaml").read_text()
    assert '"server"' in (beads / "metadata.json").read_text()
    assert beads_service.board_board_mode(beads) == beads_service.BOARD_SERVER

    beads_service.write_board_mode(beads, shared_server=False)
    assert "shared-server" not in (beads / "config.yaml").read_text()
    assert '"embedded"' in (beads / "metadata.json").read_text()
    assert beads_service.board_board_mode(beads) == beads_service.BOARD_EMBEDDED


# --------------------------------------------------------------------------- #
# the suite's own guard: no test reaches the real shared server
# --------------------------------------------------------------------------- #
def test_the_suite_refuses_a_real_shared_server_init(tmp_path):
    """``tests/conftest.py``'s ``no_real_shared_server_init`` -- the reason a
    forgotten recorder fails loudly instead of creating a database on the
    machine's shared Dolt server. Both real runners are checked, because the
    CLI and the daemon fork ``bd`` through different functions."""
    from claude_launcher.daemon import beads as daemon_beads

    argv = ["bd", "--db", str(tmp_path / "b.db"), "init", "--prefix", "p",
            "--shared-server"]
    with pytest.raises(AssertionError, match="real shared-server bd init"):
        cli_beads._subprocess_runner(argv, str(tmp_path))
    with pytest.raises(AssertionError, match="real shared-server bd init"):
        asyncio.run(daemon_beads._run_with_deadline(argv, str(tmp_path), 5.0))
    # A throwaway server named by port is not the machine's: not refused
    # by the guard (the runner below is a recorder, so nothing forks).
    from conftest import _is_shared_server_init

    assert _is_shared_server_init(argv) is True
    assert _is_shared_server_init(argv + ["--server-port", "47000"]) is False
    # The automatic path, end to end, with no recorder handed in.
    with pytest.raises(AssertionError, match="real shared-server bd init"):
        cli_beads.create_board(_ref(tmp_path, "unrecorded"),
                               cli_beads._subprocess_runner)
