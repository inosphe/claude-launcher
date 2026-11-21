"""The machine-wide switch: boards claunch creates by itself go on the
shared Dolt server when it is on (claunch-hz61m).

**Why a switch at all.** ``claunch-w7s0y`` makes a PERSON typing ``claunch
beads init --workspace`` say which storage mode they want. It cannot reach
the other way a board appears: the first ``claunch beads`` against a
registered workspace creates one, from ``cli_beads.run()`` and from the
daemon alike. Nobody is there to type a flag, so the decision has to live
somewhere a machine can read it. That is this switch.

**Why ``None`` rather than ``False``.** ``init_plan``'s parameter used to be
``bool = False``. Under that type an explicit "no" and "nobody said" are the
same value, so the automatic path could only pass a constant and the switch
could never have reached it. The parameter is now
``Optional[bool] = None``: ``None`` asks the switch, True/False override it.
Both halves of that split are pinned below, in both directions.

**The refusal branch** (what happens when the switch is on and the board is
already embedded) is decided by the user and answered separately; the test
for it is at the bottom under its own heading and is written for whichever
answer arrives.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from claude_launcher import beads_db, cli_beads


@pytest.fixture
def switch(tmp_path):
    """A board ref, plus a switch the test sets directly.

    No file is written: ``init_plan`` takes the switch as a callable, which
    is the injection style ``beads_service`` already uses for its probes.
    """

    class _S:
        value = False

        def __call__(self):
            return self.value

    return _S()


def _ref(tmp_path, name="alpha"):
    root = tmp_path / "trees" / name
    root.mkdir(parents=True, exist_ok=True)
    return beads_db.BoardRef(
        name=name, db=str(root / ".beads" / "beads.db"),
        root=str(root), workspace=str(root),
    )


# --------------------------------------------------------------------------- #
# 1 / 2 -- the switch reaches init_plan's argv
# --------------------------------------------------------------------------- #
def test_a_switch_that_is_off_writes_no_flag(tmp_path, switch):
    switch.value = False
    assert "--shared-server" not in cli_beads.init_plan(
        _ref(tmp_path), switch=switch).argv


def test_a_switch_that_is_on_writes_the_flag(tmp_path, switch):
    switch.value = True
    assert "--shared-server" in cli_beads.init_plan(
        _ref(tmp_path), switch=switch).argv


def test_the_switch_is_not_read_when_the_parameter_is_given(tmp_path):
    """The split's other half: an explicit value must not consult the switch.

    A version that read the switch anyway would let a machine setting
    silently override a person's ``--shared-server`` -- the flag they just
    typed would be the one thing that did not decide the board's mode.
    """
    def boom():  # pragma: no cover -- reaching this is the failure
        raise AssertionError("the switch was read although a value was given")

    for explicit in (True, False):
        cli_beads.init_plan(_ref(tmp_path), shared_server=explicit,
                            switch=boom)


# --------------------------------------------------------------------------- #
# 3 -- explicit overrides the switch, both directions
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("switch_value, explicit, expected", [
    (True, False, False),   # switch on, person says no
    (False, True, True),    # switch off, person says yes
])
def test_an_explicit_value_beats_the_switch(
        tmp_path, switch, switch_value, explicit, expected):
    switch.value = switch_value
    argv = cli_beads.init_plan(
        _ref(tmp_path), shared_server=explicit, switch=switch).argv
    assert ("--shared-server" in argv) is expected


# --------------------------------------------------------------------------- #
# 4 -- the automatic-creation path reflects the switch
# --------------------------------------------------------------------------- #
def _capturing_runner(seen):
    def runner(argv, cwd):
        seen.append(list(argv))
        if "init" in argv:
            db = Path(argv[argv.index("--db") + 1])
            (db.parent / beads_db.DOLT_DIR_NAME).mkdir(parents=True,
                                                       exist_ok=True)
        return 0, "", ""

    return runner


def test_automatic_creation_follows_the_switch_where_it_is(tmp_path, switch):
    """``create_board`` is the ONE site both automatic paths pass through
    (``cli_beads.run``'s first-command branch and ``daemon/beads.py``), so a
    board made by a session that never typed a flag is decided here."""
    switch.value = True
    seen = []
    cli_beads.create_board(_ref(tmp_path), _capturing_runner(seen),
                           switch=switch)
    assert seen and "--shared-server" in seen[0], seen

    other = tmp_path / "trees" / "beta"
    other.mkdir(parents=True)
    beta = beads_db.BoardRef(
        name="beta", db=str(other / ".beads" / "beads.db"),
        root=str(other), workspace=str(other))
    switch.value = False
    seen.clear()
    cli_beads.create_board(beta, _capturing_runner(seen), switch=switch)
    assert seen and "--shared-server" not in seen[0], seen


def test_init_board_carries_the_switch_to_both_branches(tmp_path, switch):
    """The plain path AND the ``issues.jsonl`` rebuild. They are two separate
    ``create_board`` calls, and a fix that reached only one would leave every
    fresh clone rebuilt in the other mode."""
    switch.value = True

    plain_root = tmp_path / "trees" / "plain"
    plain_root.mkdir(parents=True)
    plain = beads_db.BoardRef(
        name="plain", db=str(plain_root / ".beads" / "beads.db"),
        root=str(plain_root), workspace=str(plain_root))
    seen = []
    cli_beads.init_board(plain, _capturing_runner(seen), switch=switch)
    assert [a for a in seen if "init" in a][0].count("--shared-server") == 1

    clone_root = tmp_path / "trees" / "clone"
    (clone_root / ".beads").mkdir(parents=True)
    (clone_root / ".beads" / "issues.jsonl").write_text("", encoding="utf-8")
    clone = beads_db.BoardRef(
        name="clone", db=str(clone_root / ".beads" / "beads.db"),
        root=str(clone_root), workspace=str(clone_root))
    seen.clear()
    cli_beads.init_board(clone, _capturing_runner(seen), switch=switch)
    inits = [a for a in seen if "init" in a]
    assert inits and all("--shared-server" in a for a in inits), seen


# --------------------------------------------------------------------------- #
# the switch itself: stored in the machine's settings, read back
# --------------------------------------------------------------------------- #
def test_the_switch_is_off_until_someone_turns_it_on():
    """Absent means off. Every board that existed before this setting was
    embedded, and a switch that defaulted on would change the storage mode
    of boards nobody asked it to touch."""
    assert beads_db.shared_server_enabled() is False


def test_turning_the_switch_on_is_visible_to_the_next_read():
    assert beads_db.set_shared_server(True) is True
    assert beads_db.shared_server_enabled() is True
    assert beads_db.set_shared_server(False) is False
    assert beads_db.shared_server_enabled() is False


def test_the_switch_lives_in_the_beads_section():
    """Not a new section of its own: it is a fact about boards, and the
    settings file is already where a person looks for one. Pinned because a
    key in the wrong section reads as absent -- silently off -- and no test
    of ``shared_server_enabled`` alone would say which section it wanted."""
    from claude_launcher import store

    beads_db.set_shared_server(True)
    doc = store.load()
    assert doc["beads"][beads_db.SHARED_SERVER_KEY] is True


def test_turning_it_off_removes_the_key_rather_than_storing_false():
    """An untouched file and a switched-off file then read the same, which
    is what lets the file itself answer "was this decided here?"."""
    from claude_launcher import store

    beads_db.set_shared_server(True)
    beads_db.set_shared_server(False)
    doc = store.load()
    assert beads_db.SHARED_SERVER_KEY not in (doc.get("beads") or {})


@pytest.mark.parametrize("stored", ["false", "False", 0, "", None, [], {}])
def test_only_a_real_true_turns_the_switch_on(stored):
    """``bool("false")`` is True, and YAML produces exactly that string from
    a quoted value. A switch that turned itself ON when someone wrote
    ``false`` is the wrong failure direction: it would make boards in a mode
    the file says not to."""
    doc = {"beads": {beads_db.SHARED_SERVER_KEY: stored}}
    assert beads_db.shared_server_enabled(doc) is False


def test_a_settings_file_with_no_beads_section_reads_off():
    assert beads_db.shared_server_enabled({}) is False
    assert beads_db.shared_server_enabled({"beads": None}) is False
    assert beads_db.shared_server_enabled({"beads": []}) is False


def test_the_switch_survives_another_settings_write():
    """``set_shared_server`` goes through ``store.update``, the same
    read-modify-write the board registry uses; a value written beside it must
    not be dropped by the next unrelated save."""
    beads_db.set_shared_server(True)
    beads_db.set_db("alpha", "/tmp/alpha.db")
    assert beads_db.shared_server_enabled() is True
    assert beads_db.configured("alpha") == "/tmp/alpha.db"


def test_the_clis_first_command_makes_its_board_by_the_switch(
        tmp_path, monkeypatch):
    """The real automatic path, not ``create_board`` called by hand.

    ``cli_beads.run()`` creates a board for a registered workspace on its
    FIRST command, and that branch (``create_board(ref, _subprocess_runner)``)
    passes no ``shared_server`` -- so what it does is whatever the switch
    says. This drives ``run()`` itself with the switch on and asserts the
    argv the runner was handed, which is the only place the answer shows.

    Pinned separately from the ``create_board`` test because the two can
    drift: ``run()`` could start passing an explicit ``False``, and every
    test that calls ``create_board`` directly would stay green.
    """
    from claude_launcher import workspaces

    root = tmp_path / "trees" / "auto"
    root.mkdir(parents=True)
    row = workspaces.Workspace(name="auto", path=str(root))
    monkeypatch.setattr(workspaces, "list_all", lambda doc=None: [row])
    monkeypatch.setattr(workspaces, "get", lambda name, doc=None: row)
    monkeypatch.setattr(cli_beads.workspaces, "owning", lambda p, doc=None: row)
    monkeypatch.setattr(cli_beads.shutil, "which", lambda name: "/usr/bin/bd")

    seen = []
    monkeypatch.setattr(cli_beads, "_subprocess_runner",
                        _capturing_runner(seen))
    beads_db.set_shared_server(True)
    cli_beads.run(["list"], cwd=str(root))
    inits = [a for a in seen if "init" in a]
    assert inits, seen
    assert "--shared-server" in inits[0], inits


def test_the_clis_first_command_leaves_it_off_when_the_switch_is_off(
        tmp_path, monkeypatch):
    from claude_launcher import workspaces

    root = tmp_path / "trees" / "auto2"
    root.mkdir(parents=True)
    row = workspaces.Workspace(name="auto2", path=str(root))
    monkeypatch.setattr(workspaces, "list_all", lambda doc=None: [row])
    monkeypatch.setattr(workspaces, "get", lambda name, doc=None: row)
    monkeypatch.setattr(cli_beads.workspaces, "owning", lambda p, doc=None: row)
    monkeypatch.setattr(cli_beads.shutil, "which", lambda name: "/usr/bin/bd")

    seen = []
    monkeypatch.setattr(cli_beads, "_subprocess_runner",
                        _capturing_runner(seen))
    beads_db.set_shared_server(False)
    cli_beads.run(["list"], cwd=str(root))
    inits = [a for a in seen if "init" in a]
    assert inits, seen
    assert "--shared-server" not in inits[0], inits


# --------------------------------------------------------------------------- #
# 6 -- the command
# --------------------------------------------------------------------------- #
def test_enable_and_status_talk_to_the_settings_file(capsys):
    assert cli_beads.shared_server_command(["enable"]) == 0
    out = capsys.readouterr().out
    assert "on" in out
    assert beads_db.shared_server_enabled() is True

    assert cli_beads.shared_server_command([]) == 0
    assert "on" in capsys.readouterr().out

    assert cli_beads.shared_server_command(["disable"]) == 0
    assert "off" in capsys.readouterr().out
    assert beads_db.shared_server_enabled() is False


def test_status_answers_json(capsys):
    import json

    cli_beads.shared_server_command(["enable"])
    capsys.readouterr()
    assert cli_beads.shared_server_command(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"shared_server": True}


def test_the_command_is_reachable_as_a_beads_verb(monkeypatch, capsys):
    """Through the real dispatch, not the function alone: ``beads`` hands
    every word to ``bd``, so a verb that is not intercepted here never runs.
    """
    class _Args:
        args = ["shared-server", "enable"]
        board_cwd = None

    assert cli_beads._cmd(_Args()) == 0
    assert "on" in capsys.readouterr().out
    assert beads_db.shared_server_enabled() is True


def test_a_word_beside_shared_server_is_not_swallowed(monkeypatch):
    """``shared-server`` is intercepted by its exact spelling. Anything else
    still belongs to ``bd`` -- the same rule ``service`` follows, so a board
    whose ``bd`` grows a verb of either name is reached with ``--``."""
    assert cli_beads.wants_workspace_init(
        ["init", "--workspace", "inner"]) is True
    # And the other direction: a command that merely CONTAINS the word is
    # not the switch.
    assert cli_beads.wants_workspace_init(
        ["list", "--shared-server"]) is False


# --------------------------------------------------------------------------- #
# 5 -- the refusal branch: switch on, board already embedded (decision (ii))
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


def test_an_embedded_board_under_a_live_switch_warns_and_does_nothing(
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


def test_the_switch_alone_is_enough_to_produce_the_warning(
        tmp_path, capsys, switch):
    """The automatic paths pass no ``shared_server`` at all; the warning has
    to come from the switch for them, or the one case it exists for -- a
    session's first command against a pre-existing embedded board -- would
    be the one case that stayed silent."""
    root = tmp_path / "trees" / "auto-embedded"
    root.mkdir(parents=True)
    _embedded_board(root)
    ref = beads_db.BoardRef(
        name="auto-embedded", db=str(root / ".beads" / "beads.db"),
        root=str(root), workspace=str(root))
    switch.value = True
    cli_beads.create_board(ref, lambda a, c: (0, "", ""), switch=switch)
    assert "warn:" in capsys.readouterr().err


def test_a_server_board_under_a_live_switch_says_nothing(tmp_path, capsys):
    """The warning must be about a MISMATCH. A board already on the server is
    exactly what the switch wants, and warning about it would make every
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


def test_an_embedded_board_with_the_switch_off_says_nothing(tmp_path, capsys):
    """Nothing was expected to change, so nothing is missing. The switch is
    off for every machine that has not opted in, and a warning there would
    fire on every board on every machine."""
    root = tmp_path / "trees" / "off"
    root.mkdir(parents=True)
    _embedded_board(root)
    ref = beads_db.BoardRef(
        name="off", db=str(root / ".beads" / "beads.db"),
        root=str(root), workspace=str(root))
    cli_beads.create_board(ref, lambda a, c: (0, "", ""), shared_server=False)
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


def test_the_inbox_board_is_shared_server_even_with_the_switch_off(tmp_path,
                                                                  switch):
    """The one board the switch does not decide (claunch-k4trz item 4).

    ``inbox`` lives outside any repository and exists to be the board that
    never needs migrating: an embedded one would be a board no ``bd serve``
    can answer for, which is the defect this round is about. So its creation
    takes the flag whatever the machine-wide switch says — and every OTHER
    board still follows the switch, which is what the assertion below it
    pins.
    """
    switch.value = False
    plan_ = cli_beads.init_plan(_ref(tmp_path, name=beads_db.INBOX_BOARD),
                                switch=switch)
    assert "--shared-server" in plan_.argv
    assert plan_.shared_server is True

    # The control: a normal board with the same switch is still embedded, so
    # this is the inbox rule and not a switch that stopped being read.
    other = cli_beads.init_plan(_ref(tmp_path, name="alpha"), switch=switch)
    assert "--shared-server" not in other.argv
