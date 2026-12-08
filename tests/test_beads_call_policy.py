"""The board's call policy — an ALLOW list — and the transport rules beside it.

A board is shared: its cards are other sessions' work and its database is the
tracked record of what was done. Some tracker commands erase that record and
erasure does not come back, so claunch refuses them -- in one place, for both
ways a board is reached (the daemon's ``Board.br`` and ``claunch beads`` in a
shell).

Why this file changed shape
---------------------------
It used to test a DENY list: a table of ``br`` commands claunch would not
send. That table cannot survive the move to ``bd``. It was written in ``br``'s
vocabulary and ``bd`` answers to different words for the same acts --
``sweep`` does not exist at all, ``memories forget`` is the top-level
``forget``, ``sync --import-only`` is ``import``. Every entry would have gone
on "biting" while matching nothing, and every command ``bd`` gained would
have been allowed by default.

So the table inverted: :data:`cli_beads.BOARD_CALL_ALLOWED` names the verbs
claunch calls, and anything else is refused. The tests that measured the old
table's per-command rules (``history prune`` is erasure, ``sync --repair``
writes, ``config unset`` is ``config delete``) are gone with the rules --
those verbs are now simply not on the list. What survives is everything that
measures the mechanism rather than the table: the normalizer's shape
coverage, the two doors, the transport rules, and the capability filter.

Measured, not asserted
----------------------
``br`` and ``bd`` both reject a name they do not know, so a test that asserts
"an error was raised" would pass with the whole policy deleted. Every refusal
here is therefore measured twice: the message says what was refused and
where, AND the backend's ``run`` was never called.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from claude_launcher import cli_beads, beads_db
from claude_launcher.daemon import beads as beads_mod


# --------------------------------------------------------------------------- #
# a backend that answers without a tracker
# --------------------------------------------------------------------------- #
class FakeRemote:
    """A BoardBackend standing in for a ``bd serve`` on another host.

    It records what it was asked to do so a test can tell "refused" from
    "sent to the tracker and refused there", and ``transport`` is what makes
    :meth:`beads_mod.Board._ensure_policy` skip the status declaration.
    """

    transport = "remote"

    def __init__(self):
        self.runs: list = []
        self.ensures: list = []

    async def run(self, argv, cwd):
        self.runs.append(list(argv))
        return 0, "[]", ""

    async def exists(self, ref):
        return True

    async def ensure(self, beads_dir):
        self.ensures.append(Path(beads_dir))
        return True

    def available(self):
        return True

    async def capabilities(self):
        # A tracker that advertises everything it can do, including the
        # operation this daemon refuses. Exposure must not repeat that claim.
        return {"issues.list", "issues.show", "issues.sweep", "issues.delete"}


class FakeLocal(FakeRemote):
    """The same recorder, on the board's own host.

    Used as the control in every transport test: the same call, the same
    board, and only ``transport`` differs -- so a difference in the observed
    behaviour can only come from that attribute.
    """

    transport = "local"


def _ref(root: Path) -> beads_db.BoardRef:
    return beads_mod.beads_db.BoardRef(
        root=str(root), db=str(root / ".beads" / "beads.db")
    )


def _board(backend, root):
    return beads_mod.Board(
        None, root_for=lambda cwd: root if cwd else None, backend=backend,
    )


def _populated(root: Path) -> Path:
    """Make ``root`` look like a board that already exists on disk.

    ``cli_beads.plan`` reads ``ref.exists()`` off the filesystem (not off the
    backend) when it decides whether the database has to be created first, so
    a fake backend alone still trips the "no board here" refusal. The tests
    that are about the POLICY should not also be tests of board creation.
    """
    (root / ".beads").mkdir(parents=True, exist_ok=True)
    (root / ".beads" / "beads.db").write_bytes(b"")
    return root


# --------------------------------------------------------------------------- #
# the table itself
# --------------------------------------------------------------------------- #
def test_every_allowed_verb_names_a_call_site():
    """Each row says WHERE this repository calls the verb, and why.

    The allow list's whole claim is mechanical -- "a verb is allowed because
    something here calls it" -- and a row without a ``where`` breaks that
    claim: it would be a permission nobody could re-check, and the next
    reader could not tell it from a guess.
    """
    seen = set()
    for row in cli_beads.BOARD_CALL_ALLOWED:
        assert row["verb"], row
        assert row["where"].strip(), f"{row['verb']} names no call site"
        assert row["why"].strip(), f"{row['verb']} says nothing about why"
        assert row["call_sites"] in ("code", "docs", "migration"), row
        assert row["verb"] not in seen, f"{row['verb']} is listed twice"
        seen.add(row["verb"])
    # The four helpers that spawn a board command are named in the table's
    # own note; a verb whose only caller is one of them must still be here.
    assert {"list", "show", "create", "update", "close", "comments",
            "dep"} <= seen


def test_the_allow_list_refuses_by_default():
    """A verb nobody here calls does not run.

    This is the inversion itself, measured on names ``bd`` really has rather
    than on invented ones: ``delete``, ``prune``, ``purge``, ``gc``,
    ``rename-prefix`` and ``sql`` are all top-level ``bd`` commands, and each
    of them erases or rewrites something a board keeps. ``delete`` is listed
    since claunch-0h6d4 but only with ids and ``--dry-run``/``--force``
    (``BOARD_CALL_REQUIRED_FLAGS``), so the bare word is still refused.
    """
    for verb in ("delete", "prune", "purge", "gc", "compact", "flatten",
                 "rename-prefix", "sql", "admin", "backup", "forget",
                 "restore", "sync", "import", "mol"):
        assert cli_beads.call_policy_reason([verb]) is not None, verb


def test_the_allow_list_is_shared_not_copied():
    """``daemon.beads`` reads the table from ``cli_beads``; it does not keep
    a second copy that can drift from the CLI's."""
    assert beads_mod.BOARD_CALL_ALLOWED is cli_beads.BOARD_CALL_ALLOWED
    assert (beads_mod.BOARD_CALL_ALLOWED_OPERATIONS
            is cli_beads.BOARD_CALL_ALLOWED_OPERATIONS)
    assert beads_mod.call_policy_reason is cli_beads.call_policy_reason
    assert (
        beads_mod.call_policy_operation_reason
        is cli_beads.call_policy_operation_reason
    )


# --------------------------------------------------------------------------- #
# refusal, and — just as important — everything that is NOT refused
# --------------------------------------------------------------------------- #
#: (argv, a phrase the refusal must carry). The phrase is the verb itself:
#: the message quotes it, so a table typo that refuses the wrong word fails.
REFUSED = [
    (["delete", "cl-abc"], "'delete'"),
    (["prune"], "'prune'"),
    (["purge", "cl-abc"], "'purge'"),
    (["sql", "select 1"], "'sql'"),
    (["rename-prefix", "x", "y"], "'rename-prefix'"),
    (["forget", "k"], "'forget'"),
    (["sync"], "'sync'"),
]


@pytest.mark.parametrize("args,phrase", REFUSED)
def test_a_refused_command_is_never_sent_to_the_backend(args, phrase, tmp_path):
    """The refusal happens before any tracker sees the command.

    Both halves matter. The message must say WHY and WHERE (the policy site),
    and the backend's ``run`` count must be zero: ``bd`` would refuse an
    invented name on its own with a different message, so "an error was
    raised" alone proves nothing.
    """
    remote = FakeRemote()
    board = _board(remote, tmp_path)

    with pytest.raises(cli_beads.BeadsError) as caught:
        asyncio.run(board.br(tmp_path, list(args)))

    message = str(caught.value)
    assert "call policy" in message
    assert cli_beads.CALL_POLICY_SITE in message
    assert phrase in message
    assert remote.runs == [], f"the command reached the backend: {remote.runs}"


def test_a_refused_verb_is_refused_on_the_boards_own_host_too():
    """The policy is not a remote-only courtesy.

    The whole point of putting it at ``Board.br`` rather than at a relay route
    is that the board's own host is refused too -- otherwise the two paths
    have different policies and the local one is an open door.
    """
    local = FakeLocal()
    board = _board(local, Path("/tmp/does-not-matter"))
    for args in (["delete", "x"], ["prune"], ["sql", "select 1"]):
        with pytest.raises(cli_beads.BeadsError) as caught:
            asyncio.run(board.br(Path("/tmp/does-not-matter"), list(args)))
        assert "call policy" in str(caught.value)
    assert local.runs == []


ALLOWED = [
    ["list", "--all", "--limit", "0"],
    ["show", "cl-abc"],
    ["search", "query", "--json"],
    ["comments", "add", "cl-abc", "a note"],
    ["comments", "cl-abc"],
    ["update", "cl-abc", "--assignee", "s1"],
    ["close", "cl-abc", "--reason", "done"],
    ["dep", "add", "cl-a", "cl-b"],
    ["dep", "list", "cl-a"],
    ["ready", "--json"],
    ["where", "--json"],
    ["create", "--title", "t"],
]


@pytest.mark.parametrize("args", ALLOWED)
def test_ordinary_commands_still_pass(args, tmp_path):
    """The regression the issue names: the commands sessions use every day
    are untouched. This is what would break if the list were written too
    narrowly -- a missing verb is a refusal on the path the daemon takes for
    every board page."""
    local = FakeLocal()
    board = _board(local, _populated(tmp_path))
    asyncio.run(board.br(tmp_path, list(args)))
    assert len(local.runs) == 1, f"{args} did not run exactly once"
    assert list(args)[0] in local.runs[0]


def test_a_word_that_merely_contains_a_refused_name_passes():
    """ ``update <id> --description '...delete...'`` is ordinary work.

    The match is on the verb -- the first word after the globals -- so a
    refused name appearing inside a value is not a refusal. Getting this
    wrong would refuse edits that merely mention a blocked command.
    """
    assert cli_beads.call_policy_reason(
        ["update", "cl-a", "--description", "we must never delete this"]
    ) is None
    assert cli_beads.call_policy_reason(
        ["comments", "add", "cl-a", "why sweep is refused"]
    ) is None


#: Every shape a refused command can arrive in. ``bd`` parses global options
#: on either side of the verb (``bd --json delete --help`` exits 0), and
#: ``plan`` appends the caller's argv to its own ``bd --db …`` base without
#: reordering it, so ``claunch beads --json delete <id>`` really does reach
#: the tracker. A policy that matched only the first word refused the plain
#: spelling and let every one of these through.
LEADING_FLAG_SHAPES = [
    ["--json", "delete", "cl-abc"],
    ["--actor", "me", "delete", "cl-abc"],
    ["--db", "/x/beads.db", "delete", "cl-abc"],
    ["--db=/x/beads.db", "delete", "cl-abc"],
    ["-q", "delete", "cl-abc"],
    ["--no-color", "prune"],
    ["--json", "sql", "select 1"],
    ["-v", "delete", "cl-abc"],
    # Bundled short booleans: bd accepts any RUN of its short global letters
    # before a verb, not just a repeated one.
    ["-qv", "delete", "cl-abc"],
    ["-vq", "prune"],
    ["-qvv", "delete", "cl-abc"],
    ["-h", "delete", "cl-abc"],
    ["-V", "delete", "cl-abc"],
]


def test_a_global_flag_INSIDE_the_command_words_does_not_bypass():
    """The axis: every refused verb × every global option × every position.

    ``bd`` parses its global options on either side of any word, so
    ``bd --json delete`` and ``bd delete`` are the same command however the
    options are interleaved. The reader strips globals from every position,
    and this enumerates that rather than listing the spellings someone
    happened to try -- the hand-list is what kept missing.
    """
    verbs = (["delete"], ["prune"], ["sql"], ["rename-prefix"],
             ["forget"], ["sync"], ["import"])
    forms = []
    for flag in cli_beads.BR_GLOBAL_FLAGS:
        if flag in cli_beads.BR_GLOBAL_VALUE_FLAGS:
            forms += [[flag, "/x"], [flag + "=/x"]]
        else:
            forms.append([flag])
    for short in ("-q", "-v", "-h", "-V", "-vq", "-qv", "-qvv", "-vqv"):
        forms.append([short])

    leaked = []
    for prefix in verbs:
        for position in range(len(prefix) + 1):
            for form in forms:
                argv = list(prefix)
                argv[position:position] = form
                argv += ["k"]
                if cli_beads.call_policy_reason(argv, "remote") is None:
                    leaked.append(argv)
    assert not leaked, (
        f"{len(leaked)} insertion(s) walked a refused command past the "
        f"policy, e.g. {leaked[:3]}"
    )


def test_a_global_flag_inside_an_ordinary_command_still_passes():
    """The control for the test above.

    Dropping options everywhere would also be able to drop a VALUE or a verb
    if the option table were wrong. These are the reads the daemon and the
    dashboard actually run, with a global option interposed -- a false
    refusal here takes the board page down for whoever is reaching it over a
    network.
    """
    ordinary = (
        ["show"], ["list"], ["update"], ["comments", "add"], ["dep", "list"],
        ["ready"], ["where"], ["search"],
    )
    for prefix in ordinary:
        for flag in ("--json", "--no-color", "-q", "-vq"):
            argv = list(prefix) + [flag] + ["k"]
            assert cli_beads.call_policy_reason(argv, "remote") is None, argv
            assert cli_beads.call_policy_reason(argv, "local") is None, argv


def test_every_short_global_letter_is_covered():
    """The axis, closed rather than patched.

    Three rounds of review found the same shape: a rule written against the
    forms the author happened to know, with a neighbour left outside. So this
    asserts the LETTER SET, not a list of spellings -- every single-letter
    form the parser documents as a boolean must be in it, and every bundle
    made of those letters must be dropped by the reader.
    """
    documented = {"v", "q", "h", "V"}
    assert cli_beads.BR_GLOBAL_SHORT_LETTERS == documented
    for letter in documented:
        assert f"-{letter}" in cli_beads.BR_GLOBAL_SHORT_BOOLEANS
        assert cli_beads.call_subcommand([f"-{letter}", "delete"]) == ("delete",)
    for a in documented:
        for b in documented:
            bundle = f"-{a}{b}"
            assert cli_beads.call_subcommand([bundle, "delete"]) == ("delete",), bundle
    # A letter outside the set is NOT silently dropped -- that would hide a
    # verb behind a typo. bd refuses such a word itself.
    assert cli_beads.call_subcommand(["-k", "list"]) == ("-k", "list")
    assert cli_beads.call_subcommand(["-qk", "list"]) == ("-qk", "list")


def test_the_global_flag_lists_match_what_the_binaries_document():
    """The axis, read off the binary rather than off memory.

    Skipped (not failed) when neither binary is installed: the policy is
    still exercised by the shape tests, and a machine without one cannot
    answer this question.
    """
    import re
    import shutil
    import subprocess

    if shutil.which("br") is None:
        pytest.skip("br is not installed here; the shape tests still run")

    out = subprocess.run(["br", "--help"], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    options = out.stdout.split("Options:")[1]

    longs = set(re.findall(r"--[a-z][a-z-]+", options))
    shorts = set(re.findall(r"(?<![\w-])-[A-Za-z](?![\w-])", options))
    value_flags = set(re.findall(r"(--[a-z-]+) <[A-Z_]+>", options))

    # bd's globals are read too (tests/test_beads_bd_globals.py pins them
    # against ``bd --help``), so br's own are the list minus those.
    br_longs = set(cli_beads.BR_GLOBAL_FLAGS) - set(cli_beads.BD_GLOBAL_FLAGS)
    assert longs == br_longs, (
        "br documents global options the policy does not read: "
        f"{sorted(longs - br_longs)}"
    )
    assert shorts == set(cli_beads.BR_GLOBAL_SHORT_BOOLEANS), (
        "br documents short globals the policy does not read: "
        f"{sorted(shorts - set(cli_beads.BR_GLOBAL_SHORT_BOOLEANS))}"
    )
    br_values = (set(cli_beads.BR_GLOBAL_VALUE_FLAGS)
                 - set(cli_beads.BD_GLOBAL_VALUE_FLAGS))
    assert value_flags == br_values, (
        "the value-taking globals changed: "
        f"{sorted(value_flags ^ br_values)}"
    )


def test_the_alias_table_still_makes_the_normalizer_read_the_real_verb():
    """``config unset`` is ``config delete``; the normalizer rewrites it.

    The verb is refused either way now (neither ``config`` nor ``delete`` is
    on the allow list), so this no longer measures a policy rule -- it
    measures that the rewrite still happens, which is what keeps a future
    alias of an ALLOWED verb from being read as an unknown one.
    """
    assert cli_beads.normalized_for_policy(["config", "unset", "k"]) == (
        "config", "delete", "k")
    assert cli_beads.normalized_for_policy(["doctor", "--fix"]) == (
        "doctor", "--repair")
    # And a refused verb stays refused whichever spelling arrives.
    assert cli_beads.call_policy_reason(["config", "unset", "k"]) is not None
    assert cli_beads.call_policy_reason(["doctor", "--fix"]) is not None


@pytest.mark.parametrize("args", LEADING_FLAG_SHAPES)
def test_a_global_flag_in_front_does_not_smuggle_a_refused_command(args, tmp_path):
    """``--json delete x`` and ``delete x`` are the same bd command."""
    remote = FakeRemote()
    board = _board(remote, tmp_path)
    with pytest.raises(cli_beads.BeadsError) as caught:
        asyncio.run(board.br(tmp_path, list(args)))
    assert "call policy" in str(caught.value)
    assert remote.runs == [], f"the command reached the backend: {remote.runs}"


@pytest.mark.parametrize("args", [
    ["--json", "list"],
    ["--json", "comments", "add", "cl-a", "note"],
    ["-vv", "show", "cl-a"],
    ["--no-color", "update", "cl-a", "--assignee", "s1"],
])
def test_a_global_flag_in_front_does_not_block_ordinary_commands(args, tmp_path):
    """The other half: normalization must not turn every flagged call into a
    refusal. ``--json list`` is how most callers ask."""
    local = FakeLocal()
    board = _board(local, _populated(tmp_path))
    asyncio.run(board.br(tmp_path, list(args)))
    assert len(local.runs) == 1


def test_the_subcommand_reader_stops_at_the_first_word_that_is_not_a_flag():
    """Only LEADING globals are dropped. A ``--json`` after the verb belongs
    to that verb, and a word after ``--`` is the verb by definition."""
    assert cli_beads.call_subcommand(["--json", "delete", "x"]) == ("delete", "x")
    assert cli_beads.call_subcommand(["delete", "--json", "x"]) == (
        "delete", "--json", "x")
    assert cli_beads.call_subcommand(["--", "delete", "x"]) == ("delete", "x")
    assert cli_beads.call_subcommand([]) == ()


def test_a_value_taking_global_does_not_swallow_the_subcommand():
    """``--db`` takes the NEXT word as its value. Reading it as a boolean
    would make ``--db delete x`` look like the verb ``delete`` -- a false
    refusal -- and reading a boolean as value-taking would skip past a real
    verb -- a missed one. Both directions are wrong, so the two lists are
    kept apart and this pins them."""
    assert cli_beads.call_subcommand(["--db", "/x/y.db", "list"]) == ("list",)
    assert cli_beads.call_subcommand(["--lock-timeout", "500", "list"]) == ("list",)
    assert cli_beads.call_subcommand(["--actor", "me", "list"]) == ("list",)
    assert cli_beads.call_subcommand(["--json", "delete"]) == ("delete",)


# --------------------------------------------------------------------------- #
# the refused globals -- they change WHICH board the command reaches, or let a
# write through that the session believes was stopped
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("flag", ["--global", "--sandbox"])
def test_a_board_switching_global_is_refused_before_the_verb_is_read(flag):
    """``bd --sandbox delete x`` deleted an issue for real.

    The normalizer drops every global option -- correct for reading WHICH
    command this is, wrong for these, which the normalizer must not be
    allowed to hide.

    ``--global`` names a different database. ``--sandbox`` suppresses Dolt's
    auto-PUSH and nothing else: measured on 1.3.4, ``bd --sandbox delete <id>
    --force`` exits 0 and the row is gone, and ``assign``/``priority``/``tag``
    /``note`` likewise change the row. So a sandboxed write lands in the real
    board and its remote never hears of it.

    ``--readonly`` is deliberately NOT here -- see
    ``test_readonly_is_left_to_bd_because_bd_refuses_the_write_itself``. bd
    refuses that write itself, ahead of this policy, in words that name the
    operation.
    """
    reason = cli_beads.call_policy_reason([flag, "list"])
    assert reason is not None
    assert flag in reason
    # And it is the GLOBAL that is named, not the verb behind it: the message
    # must not claim ``list`` was refused when ``list`` is allowed.
    assert "list" not in reason


def test_a_board_switching_global_in_any_position_is_refused():
    """Position does not matter -- the check reads every word.

    ``bd list --sandbox`` and ``bd --sandbox list`` are one command to bd (the
    flag is persistent), and ``--db=x --global`` reaches the global board.
    """
    for argv in (["--global", "list"], ["list", "--global"],
                 ["--sandbox", "delete", "x"], ["delete", "x", "--sandbox"],
                 ["--sandbox=1", "create", "--title", "t"],
                 ["--db", "/x", "--global", "list"]):
        assert cli_beads.call_policy_reason(argv) is not None, argv


def test_readonly_is_left_to_bd_because_bd_refuses_the_write_itself():
    """``--readonly`` is not ours to refuse: bd already does.

    Measured on 1.3.4: ``bd --readonly create`` exits 1 with ``operation
    'create' is not allowed in read-only mode`` and no row is written. That
    refusal stands ahead of this policy, so the two need not agree -- and
    refusing ``--readonly`` reads here would also stop the READ commands,
    moving a clear failure to a place nobody can act on."""
    assert cli_beads.call_policy_reason(["--readonly", "list"]) is None
    assert cli_beads.call_policy_reason(["--readonly", "create", "--title", "t"]) is None


# --------------------------------------------------------------------------- #
# the flags of an allowed verb that change what it does
# --------------------------------------------------------------------------- #
def test_init_allows_the_first_init_and_refuses_every_other_shape():
    """``init`` is judged by SHAPE, and this is the test that made it so.

    It began as a deny list of five destructive flags. ``bd``'s own reason
    for refusing ``--server`` is broader than destruction -- it changes the
    board's STORAGE MODE, and a board made that way cannot be read by the
    embedded engine this repository runs. The same reason covers
    ``--proxied-server``, ``--external``, ``--server-socket`` and the rest,
    none of which were named, and ``plan()`` hands ``init`` straight through
    on a first board creation. So the table became an allow list of the
    flags :func:`init_plan` writes.

    The standalone form here is the shape claunch actually composes:
    ``init_plan`` writes ``[BINARY, "--db", <path>, "init", "--prefix", <p>]``
    and the normalizer drops the ``--db`` global, so what the policy sees is
    ``("init", "--prefix", <p>)``.
    """
    assert cli_beads.call_policy_reason(["init", "--prefix", "p"]) is None
    assert cli_beads.call_policy_reason(["init"]) is None
    # A prefix whose VALUE looks like a flag is still a prefix, not a flag.
    assert cli_beads.call_policy_reason(["init", "--prefix", "--weird"]) is None
    assert cli_beads.call_policy_reason(["init", "--non-interactive"]) is None


def test_the_shared_server_flag_is_on_the_allow_list_not_merely_unrefused():
    """``--shared-server`` was the FIRST name in the "storage mode" row, and
    it is now the only one of those spellings that is allowed.

    The reason the row gave is still true of the others and stopped being
    true of this one: on this machine the shared Dolt server is the mode
    every board is meant to use, so an embedded board is the one that needs
    migrating (claunch-w7s0y). What makes this test worth its lines is the
    PATH asymmetry it closes -- ``create_board`` forks ``bd`` directly and
    never reaches this table, while ``plan()``'s rebuild path does, so
    without the entry the same argv would be refused on one route and run
    on the other. The neighbours below still refuse.
    """
    assert "--shared-server" in cli_beads.BOARD_CALL_ALLOWED_FLAGS["init"]
    assert cli_beads.call_policy_reason(
        ["init", "--prefix", "p", "--shared-server"]) is None
    for still_refused in ("--server", "--external", "--proxied-server"):
        assert cli_beads.call_policy_reason(
            ["init", "--prefix", "p", still_refused]) is not None, still_refused


@pytest.mark.parametrize("flag", [
    # destruction of an existing board
    "--force", "--reinit-local", "--destroy-token", "--discard-remote",
    # storage mode: a board the embedded engine cannot read
    "--server", "--proxied-server", "--external",
    "--server-host", "--server-port", "--server-socket", "--server-user",
    "--server-tls", "--team-server", "--backend", "--debug",
    # which database / which rows
    "--remote", "--from-jsonl",
    # a proxied-server tunable, to keep one of the six in the list
    "--proxied-server-root-path",
])
def test_every_init_flag_outside_the_shape_is_refused(flag):
    """The reason named five flags and six more walked through.

    Each of these is a spelling of the SAME reason ``--server`` is refused
    for, which is why the shape has to carry it rather than a list. A deny
    list can only refuse what someone thought of; the next ``bd`` release
    adds more of these (1.3.4 already has 45 init flags).
    """
    assert cli_beads.call_policy_reason(["init", flag, "x"]) is not None, flag
    assert cli_beads.call_policy_reason(["init", f"{flag}=x"]) is not None, flag


def test_a_refused_flag_does_not_refuse_the_verb_that_does_not_own_it():
    """The shape belongs to ``init``, not to every verb.

    ``--force`` is also a real ``bd create``/``delete`` flag. Refusing it on
    every verb would refuse a legitimate ``create --force`` (used when the
    prefix does not match the database), which is why the shape carries its
    verb.
    """
    assert cli_beads.call_policy_reason(["create", "--title", "t", "--force"]) is None


# --------------------------------------------------------------------------- #
# the operation vocabulary — the column a remote backend calls
# --------------------------------------------------------------------------- #
def test_the_operation_column_actually_refuses():
    """The table holds two vocabularies; this is the second one biting.

    Before this, ``operation`` was read only to filter the advertised
    capability list, so a remote backend naming ``issues.sweep`` had no
    function to call and the table's claim was true of one column only.
    """
    assert cli_beads.call_policy_operation_reason("issues.sweep")
    assert cli_beads.call_policy_operation_reason("issues.delete")
    assert cli_beads.call_policy_operation_reason("memories.forget")
    assert cli_beads.call_policy_operation_reason("issues.list") is None
    assert cli_beads.call_policy_operation_reason("comments.add") is None


def test_the_operation_list_names_what_the_relay_actually_sends():
    """Read off ``daemon/beads_relay.py``'s ``OPERATIONS`` table, not guessed.

    A name the relay sends but the policy omits is a real read the daemon
    refuses -- the same failure the old deny list had, in the other
    direction. This is the assertion that catches it.
    """
    from claude_launcher.daemon import beads_relay

    for operation in beads_relay.OPERATIONS:
        assert cli_beads.call_policy_operation_reason(operation) is None, (
            f"the relay sends {operation!r} and the policy refuses it"
        )


# --------------------------------------------------------------------------- #
# the shell path
# --------------------------------------------------------------------------- #
def test_the_shell_path_refuses_before_resolving_a_board(tmp_path, monkeypatch):
    """``claunch beads delete`` never reaches ``bd``.

    ``cli_beads.run`` passes the caller's own words straight through
    (``argparse.REMAINDER``), so without this check ``claunch beads delete
    <id>`` had nothing in its way. The runner is replaced with one that
    records, so "refused" means "forked nothing" rather than "bd said no".
    """
    forked = []

    def counting(cmd, **kw):
        forked.append(list(cmd))
        class P:
            returncode = 0
            stdout = "[]"
            stderr = ""
        return P()

    monkeypatch.setattr(cli_beads.subprocess, "run", counting)
    with pytest.raises(cli_beads.BeadsError) as caught:
        cli_beads.run(["delete", "cl-abc"], cwd=str(tmp_path))
    assert "call policy" in str(caught.value)
    assert forked == [], f"the shell path forked: {forked}"


def test_the_shell_path_refusal_names_the_same_site():
    """One message, both doors. A reader who sees a refusal in a log should
    not have to work out which entry point produced it."""
    with pytest.raises(cli_beads.BeadsError) as caught:
        cli_beads.check_call_policy(["delete"])
    assert cli_beads.CALL_POLICY_SITE in str(caught.value)


# --------------------------------------------------------------------------- #
# the transport exception — the daemon path
# --------------------------------------------------------------------------- #
def test_a_remote_board_does_not_declare_statuses_but_still_reads(tmp_path):
    """The status declaration is skipped on a remote backend, and that is a
    SKIP rather than a raise.

    :meth:`Board._ensure_policy` runs in front of every ``br`` call, and
    raising there would take every read and write down with the one command
    it means to refuse. The test therefore asserts both halves at once --
    ``ensure`` zero times, ``run`` once -- because either alone passes under
    a broken implementation.
    """
    remote = FakeRemote()
    board = _board(remote, _populated(tmp_path))
    asyncio.run(board.br(tmp_path, ["list"]))

    assert remote.ensures == [], "a remote backend wrote the board's config"
    assert len(remote.runs) == 1, "the ordinary read was blocked"


def test_a_local_board_does_declare_statuses(tmp_path):
    """The control for the test above: same call, same board, only
    ``transport`` differs. A green result there means nothing without this
    one, since an implementation that never called ``ensure`` at all would
    pass it."""
    local = FakeLocal()
    board = _board(local, _populated(tmp_path))
    asyncio.run(board.br(tmp_path, ["list"]))
    assert len(local.ensures) == 1
    assert len(local.runs) == 1


# --------------------------------------------------------------------------- #
# a backend that does not say which side it is on
# --------------------------------------------------------------------------- #
class FakeSilent:
    """A backend that forgot to declare ``transport``.

    This is what a ``RemoteBackend`` looks like on the day someone writes it
    from the method list and misses the class attribute. The question these
    tests answer is which way that omission falls.
    """

    def __init__(self):
        self.runs: list = []
        self.ensures: list = []

    async def run(self, argv, cwd):
        self.runs.append(list(argv))
        return 0, "[]", ""

    async def exists(self, ref):
        return True

    async def ensure(self, beads_dir):
        self.ensures.append(Path(beads_dir))
        return True

    def available(self):
        return True

    async def capabilities(self):
        return set()


def test_a_backend_that_does_not_declare_its_transport_is_refused():
    """Fail CLOSED, at construction, with a message that says what to add.

    The permissive default would be ``"local"``, and what that means in
    practice is that a remote backend someone forgot to annotate gets to
    write another host's board configuration. Refusing puts the omission
    where its author sees it.
    """
    with pytest.raises(cli_beads.BeadsError) as caught:
        _board(FakeSilent(), "/repo")
    message = str(caught.value)
    assert "transport" in message
    assert "local" in message and "remote" in message
    assert "FakeSilent" in message


def test_a_transport_that_is_not_one_of_the_two_is_refused():
    """A typo must not land in the permissive branch either."""
    class Misspelt(FakeSilent):
        transport = "Remote"

    with pytest.raises(cli_beads.BeadsError) as caught:
        _board(Misspelt(), "/repo")
    assert "Remote" in str(caught.value)


def test_the_declared_transport_is_what_the_board_reads(tmp_path):
    """The injected value is the one the policy consults -- measured through
    behaviour (the ensure count), not through the attribute alone."""
    silent = FakeSilent()
    silent.transport = "remote"
    board = _board(silent, _populated(tmp_path))
    assert board.transport == "remote"
    asyncio.run(board.br(tmp_path, ["list"]))
    assert silent.ensures == [], "a declared-remote backend wrote the config"
    assert len(silent.runs) == 1


def test_a_remote_write_is_not_blocked_by_the_skip(tmp_path):
    """The other half of "not a gate": a remote ``update`` must still run.

    Reading is the easy case. A write is what would break first if the skip
    were ever turned back into a raise, because the write path also runs
    ``_ensure_policy`` -- inside the board's lock, where an exception would
    also leave the lock's work half done.
    """
    remote = FakeRemote()
    board = _board(remote, _populated(tmp_path))
    asyncio.run(board.br(tmp_path, ["update", "cl-a", "--assignee", "s1"]))
    assert remote.ensures == []
    assert len(remote.runs) == 1


# --------------------------------------------------------------------------- #
# capabilities — the tracker's claims are not this daemon's promises
# --------------------------------------------------------------------------- #
def test_advertised_capabilities_are_filtered_through_the_policy():
    """A tracker that advertises ``issues.sweep`` does not make sweeping an
    available capability: the next call would be refused, so listing it
    would be a claim that breaks on use."""
    asserted = beads_mod.exposed_capabilities(
        {"issues.list", "issues.show", "issues.sweep", "issues.delete",
         "memories.forget", "config.set"}
    )
    assert asserted == {"issues.list", "issues.show"}


def test_an_uncatalogued_capability_is_dropped_with_the_allow_list():
    """The shape changed with the allow list, and this pins the new one.

    Under the DENY list an unknown name passed through -- "the tracker says
    it can do this and we have no rule against it". Under the ALLOW list the
    same name is refused by :func:`cli_beads.call_policy_operation_reason`,
    which is the single answer the RELAY also reads; advertising it would be
    a claim that breaks on use, which is the opposite of what this filter is
    for.

    The cost is real and named: a genuine new ``bd serve`` operation is
    hidden until it is added to the allow list -- and that is the same edit
    that makes it callable, so a board and the daemon cannot disagree about
    it.
    """
    passed = {"issues.list", "context"}
    assert beads_mod.exposed_capabilities(passed) == passed
    # The known-bad half still works in the same call.
    assert beads_mod.exposed_capabilities(
        passed | {"some.future"}
    ) == passed


def test_board_capabilities_reports_the_intersection(tmp_path):
    """``Board.capabilities`` is the exposed set, not the backend's raw
    answer -- the layer a route reads must be the filtered one."""
    board = _board(FakeRemote(), tmp_path)
    got = asyncio.run(board.capabilities())
    assert got == {"issues.list", "issues.show"}
    assert "issues.sweep" not in got


# --------------------------------------------------------------------------- #
# the third door — a module that forks the tracker on its own
# --------------------------------------------------------------------------- #
def test_the_landing_helpers_third_entry_point_also_consults_the_policy(
    tmp_path, monkeypatch
):
    """``cflow/landing.py`` forks the tracker itself.

    There are three ways this codebase reaches a board: ``Board.br``,
    ``cli_beads.run``, and ``cflow.landing._board_rows``, which builds its
    own argv and calls ``subprocess``. The first two consult the policy; the
    third did not, so "the refusal is in one place" was true of two places.

    Measured, not asserted from the reading: the subprocess is replaced with
    one that records, so ``None`` alone would not prove anything (the helper
    answers ``None`` for half a dozen reasons).
    """
    from claude_launcher.cflow import landing

    forked = []

    def counting(cmd, **kw):
        forked.append(list(cmd))
        class P:
            returncode = 0
            stdout = "[]"
            stderr = ""
        return P()

    (tmp_path / ".beads").mkdir()
    (tmp_path / ".beads" / "beads.db").write_bytes(b"")
    monkeypatch.setattr(landing.subprocess, "run", counting)
    monkeypatch.setattr(landing.shutil, "which", lambda name: "/usr/bin/bd")

    class Ref:
        root = str(tmp_path)
        db = str(tmp_path / ".beads" / "beads.db")
        def exists(self):
            return True

    monkeypatch.setattr(cli_beads, "resolve", lambda repo: Ref())
    monkeypatch.setattr(cli_beads, "ensure_policy", lambda d: False)
    monkeypatch.setattr(cli_beads, "declaration_commands", lambda ref, runner: [])

    assert landing._board_rows(str(tmp_path), ["delete", "cl-a"]) is None
    assert forked == [], f"the third door forked: {forked}"

    # And the ordinary read it actually uses still goes through, so the
    # check cannot be satisfied by refusing everything.
    assert landing._board_rows(str(tmp_path), ["list", "--all", "--limit", "0"]) == []
    assert len(forked) == 1


def test_the_general_server_mode_stays_refused_while_the_shared_one_is_allowed():
    """**claunch's own paths take the shared server, not a server address.**

    ``--server`` and its host/port are refused by the init shape (they let a
    caller pin a board to some other Dolt server), while ``--shared-server``
    is allowed because it names THE machine server this repository's boards
    all use. Both halves are asserted together: the pair is the decision, and
    a future widening that admitted ``--server`` alongside it would look like
    a small convenience in a diff.

    This is the regression the migration relies on -- its isolated exercise
    reaches address mode by calling a function, never by spelling it in an
    argv that has to pass here.
    """
    assert cli_beads.call_policy_reason(
        ["init", "--prefix", "p", "--shared-server"]) is None
    for refused in ("--server", "--server-host", "--server-port"):
        assert cli_beads.call_policy_reason(
            ["init", "--prefix", "p", refused, "x"]) is not None, refused


# --------------------------------------------------------------------------- #
# bd's shorthands (claunch-nngk1.2)
# --------------------------------------------------------------------------- #
def test_the_comment_shorthand_is_run_as_comments_add():
    """``bd comment <id> <text>`` is bd's shorthand for ``comments add``; the
    argv that RUNS is rewritten, leading globals kept where they were."""
    assert cli_beads.expand_shorthand(["comment", "cl-1", "hello"]) == [
        "comments", "add", "cl-1", "hello"]
    assert cli_beads.expand_shorthand(
        ["--json", "comment", "cl-1", "--file", "n.txt"]) == [
        "--json", "comments", "add", "cl-1", "--file", "n.txt"]
    # Not a shorthand, or already the long form: untouched.
    assert cli_beads.expand_shorthand(["comments", "add", "cl-1", "x"]) == [
        "comments", "add", "cl-1", "x"]
    assert cli_beads.expand_shorthand(["show", "comment"]) == ["show", "comment"]
    assert cli_beads.expand_shorthand([]) == []
    assert cli_beads.call_policy_reason(
        cli_beads.expand_shorthand(["comment", "cl-1", "hello"])) is None


def test_the_expanded_shorthand_gets_the_comments_add_text_guards(tmp_path):
    """The reason the rewrite is in the run argv rather than BR_ALIASES: a
    dash-leading body goes behind ``--`` and a ``--``-leading one is refused,
    exactly as for ``comments add`` (claunch-dwstn)."""
    args = cli_beads.expand_shorthand(["comment", "cl-1", "- branch: x"])
    (cmd,) = cli_beads.plan(args, tmp_path, None, True, False,
                            db=str(tmp_path / "b.db"))
    assert cmd[-4:] == ["add", "cl-1", "--", "- branch: x"]
    with pytest.raises(cli_beads.BeadsError, match="not an option bd has"):
        cli_beads.plan(cli_beads.expand_shorthand(
            ["comment", "cl-1", "--text", "x"]), tmp_path, None, True, False,
            db=str(tmp_path / "b.db"))


def test_a_shorthand_only_option_is_refused_with_the_long_spelling():
    """``comment --stdin`` has no ``comments add`` form, so it is not
    rewritten; the refusal names the spelling that works."""
    args = ["comment", "cl-1", "--stdin"]
    assert cli_beads.expand_shorthand(args) == args
    reason = cli_beads.call_policy_reason(args)
    assert reason is not None
    assert "'claunch beads comments add <id> <text>'" in reason
    assert "--stdin" in reason and "--file <path>" in reason
    # A ``--stdin`` after ``--`` is body text, not the option.
    assert cli_beads.expand_shorthand(["comment", "cl-1", "--", "--stdin"]) == [
        "comments", "add", "cl-1", "--", "--stdin"]


def test_a_refused_verb_without_a_shorthand_gets_no_hint():
    reason = cli_beads.call_policy_reason(["delete", "cl-1"])
    assert reason is not None and "shorthand" not in reason


def test_the_shell_path_expands_before_the_policy(monkeypatch, tmp_path):
    """``cli_beads.run`` hands the policy the long form, so ``claunch beads
    comment`` is no longer refused at the door."""
    seen = []

    class Stop(Exception):
        pass

    def policy(args, transport="local"):
        seen.append(list(args))
        raise Stop

    monkeypatch.setattr(cli_beads, "_require_br", lambda: None)
    monkeypatch.setattr(cli_beads, "check_call_policy", policy)
    with pytest.raises(Stop):
        cli_beads.run(["comment", "cl-1", "hello"], cwd=str(tmp_path))
    assert seen == [["comments", "add", "cl-1", "hello"]]


def test_export_is_allowed_only_as_the_corpus_writes_it():
    """``export -o <file>`` is the search corpus's read (claunch-lrt95.11);
    the flags that add memories or infrastructure records are not."""
    assert cli_beads.call_policy_reason(["export", "-o", "/d/corpus.jsonl"]) is None
    assert cli_beads.call_policy_reason(
        ["export", "-o", "/d/corpus.jsonl", "--json"]) is None
    for flag in ("--all", "--include-memories", "--include-infra", "--scrub"):
        reason = cli_beads.call_policy_reason(["export", flag, "-o", "/d/x.jsonl"])
        assert reason is not None and flag in reason, flag


def test_batch_is_allowed_only_as_the_spec_import_writes_it(tmp_path):
    """``batch -f <file>`` whose lines are blocks edges is the spec import's
    edge write (claunch-g980s); another option of ``bd batch`` is outside
    that shape, and so is stdin, whose lines the check cannot read."""
    ops = tmp_path / "ops.txt"
    ops.write_text("# spec import\ndep add x-1 x-2 blocks\n\n"
                   "dep add x-3 x-2\n", encoding="utf-8")
    assert cli_beads.call_policy_reason(["batch", "-f", str(ops)]) is None
    assert cli_beads.call_policy_reason(
        ["batch", f"--file={ops}", "--json"]) is None
    reason = cli_beads.call_policy_reason(["batch", "--bogus", "-f", str(ops)])
    assert reason is not None and "--bogus" in reason
    assert cli_beads.call_policy_reason(["batch"]) is not None
    assert cli_beads.call_policy_reason(["batch", "--json"]) is not None


@pytest.mark.parametrize("line", [
    "close x-1 done",
    "update x-1 status=closed force=true",
    "update x-1 assignee=someone",
    "create task 2 a new issue",
    "dep remove x-1 x-2",
    "dep add x-1 x-2 related",
    "dep add x-1 x-2 blocks extra",
    'dep add "x-1" x-2',
])
def test_a_batch_line_other_than_a_blocks_edge_is_refused(tmp_path, line):
    """The writes ``bd batch`` takes besides ``dep add`` are ones the
    one-at-a-time verbs judge by their own shape (``close --force`` is
    refused at the shell): through a batch file they would skip that.
    The whole call is refused, naming the line."""
    ops = tmp_path / "ops.txt"
    ops.write_text(f"dep add x-1 x-2 blocks\n{line}\n", encoding="utf-8")
    reason = cli_beads.call_policy_reason(["batch", "-f", str(ops)])
    assert reason is not None and "line 2" in reason, reason


def test_a_batch_file_that_cannot_be_read_is_refused(tmp_path):
    reason = cli_beads.call_policy_reason(
        ["batch", "-f", str(tmp_path / "missing.txt")])
    assert reason is not None and "cannot be read" in reason


def test_a_relative_batch_file_is_read_from_the_callers_directory(
        tmp_path, monkeypatch):
    (tmp_path / "ops.txt").write_text("close x-1\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    reason = cli_beads.call_policy_reason(["batch", "-f", "ops.txt"])
    assert reason is not None and "line 1" in reason


def test_the_import_backends_batch_passes_the_policy(tmp_path, monkeypatch):
    """What ``DaemonBackend.add_deps`` writes is what the shell door lets
    through: the import reaches ``claunch beads`` from a subprocess, so it
    comes in at the shell door, not the daemon's."""
    from claude_launcher import workspec_import as wi
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(tmp_path))
    backend = wi.DaemonBackend.__new__(wi.DaemonBackend)
    reasons = []
    backend._beads = lambda args: reasons.append(
        cli_beads.call_policy_reason(args, door="shell"))
    backend.add_deps([("cl-a1.2", "cl-b3"), ("cl-c", "cl-a1.2")])
    assert reasons == [None]


def test_create_graph_passes_the_policy_and_the_title_rewrite():
    """``create --graph <file>`` carries no title: the policy lets it
    through and the positional-title rewrite leaves it as written."""
    args = ["create", "--graph", "/d/plan.json", "--json"]
    assert cli_beads.call_policy_reason(args) is None
    assert cli_beads.flag_text_positionals(list(args)) == args
