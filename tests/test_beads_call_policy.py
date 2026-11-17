"""The board's call policy, and the transport exception beneath it.

A board is shared: its cards are other sessions' work and its database is the
tracked record of what was done. Some tracker commands erase that record and
erasure does not come back, so claunch refuses them -- in one place, for both
ways a board is reached (the daemon's ``Board.br`` and ``claunch beads`` in a
shell).

What these tests are careful about, and why
-------------------------------------------
Two of the refused names are NOT br subcommands. Measured on br 0.7.1
(``br capabilities --format json``, 46 commands): ``sweep``, ``memories``,
``forget``, ``prune`` and ``purge`` are absent, and ``br sweep`` ends at
``error: unrecognized subcommand 'sweep'``. Only ``delete`` and ``config``
exist locally; the rest are the tracker's HTTP operation names, which a remote
backend will call in a later step.

So a test that asserts "an error was raised" would pass with the whole policy
deleted -- ``br`` itself rejects a name it does not know. Every refusal here
is therefore measured twice: the message says what was refused and where, AND
the backend's ``run`` was never called. A rejection that let the command
through to a tracker which happens to refuse it too is not this policy
working.

Measured that way, the two vocabularies cannot silently drift apart: drop
``"sweep"`` from the argv column and the ``run == 0`` assertion fails, because
the fake runner is happy to accept any argv.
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
def test_every_refused_entry_names_both_vocabularies():
    """Each entry says which argv it refuses AND which operation it refuses.

    Two columns, and every row fills both. A row whose ``argv`` is empty
    cannot be reached from a shell at all, and a row whose ``operation`` is
    empty cannot be reached by a remote backend -- either shape is a rule
    that silently does not bite on one of the two paths.
    """
    for rule in cli_beads.BOARD_CALL_POLICY:
        assert rule["operation"], rule
        assert rule["why"].strip(), rule
        assert rule["argv"], (
            f"{rule['operation']} needs an argv prefix or it cannot be "
            f"refused on the local path"
        )


def test_a_side_limited_entry_says_which_side():
    """``transport`` is the third column, and it is what keeps the config
    entries from breaking claunch's own board use.

    Two facts are asserted together because either alone is a policy that
    reads right and does the wrong thing: every off-host entry is limited to
    the remote side (so a person in the board's own repository can still
    configure and repair it), and no erasure entry is limited at all (so
    moving a board behind a network cannot make erasing it acceptable).
    """
    erasure = {"issues.sweep", "issues.delete", "memories.forget",
               "history.prune"}
    off_host = {"config.set", "config.delete", "config.edit",
                "history.restore", "board.repair", "board.sync-rebuild"}
    for rule in cli_beads.BOARD_CALL_POLICY:
        op = rule["operation"]
        if op in erasure:
            assert "transport" not in rule, (
                f"{op} must be refused on BOTH sides; limiting it to "
                f"{rule.get('transport')!r} lets the other side erase"
            )
        elif op in off_host:
            assert rule.get("transport") == "remote", (
                f"{op} is a host-side operation; refused only off-host"
            )
        else:
            pytest.fail(f"unclassified operation {op!r} -- say which side")


def test_the_policy_is_shared_not_copied():
    """``daemon.beads`` reads the table from ``cli_beads``; it does not keep
    a second copy that can drift from the CLI's."""
    assert beads_mod.BOARD_CALL_POLICY is cli_beads.BOARD_CALL_POLICY
    assert beads_mod.call_policy_reason is cli_beads.call_policy_reason
    assert (
        beads_mod.call_policy_operation_reason
        is cli_beads.call_policy_operation_reason
    )


# --------------------------------------------------------------------------- #
# refusal, and — just as important — everything that is NOT refused
# --------------------------------------------------------------------------- #
REFUSED = [
    (["sweep"], "undo"),
    (["delete", "cl-abc"], "tombstone"),
    (["memories", "forget", "k"], "irrevocably"),
]


@pytest.mark.parametrize("args,phrase", REFUSED)
def test_a_refused_command_is_never_sent_to_the_backend(args, phrase, tmp_path):
    """The refusal happens before any tracker sees the command.

    Both halves matter. The message must say WHY ("undo"/"tombstone"/...)
    and WHERE (the policy site). And the backend's ``run`` count must be
    zero: br would refuse ``sweep`` and ``memories`` on its own with a
    different message, so "an error was raised" alone proves nothing.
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


def test_sweep_and_memories_are_refused_locally_too():
    """The policy is not a remote-only courtesy.

    The whole point of putting it at ``Board.br`` rather than at a relay route
    is that the board's own host is refused too -- otherwise the two paths
    have different policies and the local one is an open door. This board's
    backend IS local; the refusal must be identical.
    """
    local = FakeLocal()
    board = _board(local, Path("/tmp/does-not-matter"))
    for args in (["sweep"], ["delete", "x"], ["memories", "forget", "k"]):
        with pytest.raises(cli_beads.BeadsError) as caught:
            asyncio.run(board.br(Path("/tmp/does-not-matter"), list(args)))
        assert "call policy" in str(caught.value)
    assert local.runs == []


ALLOWED = [
    ["list", "--all", "--limit", "0"],
    ["show", "cl-abc"],
    ["comments", "add", "cl-abc", "a note"],
    ["update", "cl-abc", "--assignee", "s1"],
    ["close", "cl-abc", "--reason", "done"],
    ["dep", "add", "cl-a", "cl-b"],
]


@pytest.mark.parametrize("args", ALLOWED)
def test_ordinary_commands_still_pass(args, tmp_path):
    """The regression the issue names: the commands sessions use every day
    are untouched. This is what would break if the refusal were written too
    loosely -- a prefix match on ``c`` would catch ``comments``/``close``,
    and a substring match anywhere would catch ``delete`` inside a version
    string."""
    local = FakeLocal()
    board = _board(local, _populated(tmp_path))
    asyncio.run(board.br(tmp_path, list(args)))
    assert len(local.runs) == 1, f"{args} did not run exactly once"
    assert list(args)[0] in local.runs[0]


def test_a_word_that_merely_contains_a_refused_name_passes():
    """ ``update <id> --description '...delete...'`` is ordinary work.

    The match is a word-by-word prefix on the argv, so a refused name
    appearing inside a value is not a refusal. Getting this wrong would
    refuse edits that merely mention a blocked command.
    """
    assert cli_beads.call_policy_reason(
        ["update", "cl-a", "--description", "we must never delete this"]
    ) is None
    assert cli_beads.call_policy_reason(
        ["comments", "add", "cl-a", "why sweep is refused"]
    ) is None


#: Every shape a refused command can arrive in. ``br`` parses global options
#: on either side of the subcommand (``br --json delete --help`` exits 0), and
#: ``plan`` appends the caller's argv to its own ``br --db …`` base without
#: reordering it, so ``claunch beads --json delete <id>`` really does reach
#: the tracker. A policy that matched only the first word refused the plain
#: spelling and let every one of these through -- measured by the reviewer
#: before any of it was written.
LEADING_FLAG_SHAPES = [
    ["--json", "delete", "cl-abc"],
    ["--actor", "me", "delete", "cl-abc"],
    ["--db", "/x/beads.db", "delete", "cl-abc"],
    ["--db=/x/beads.db", "delete", "cl-abc"],
    ["-q", "delete", "cl-abc"],
    ["--no-color", "sweep"],
    ["--lock-timeout", "500", "delete", "cl-abc"],
    ["--json", "memories", "forget", "k"],
    ["-vv", "sweep"],
    # Bundled short booleans. br accepts any RUN of its short global letters
    # before a subcommand, not just a repeated one: ``br -vq delete <id>``
    # was run on a scratch board and left a tombstone. An earlier version of
    # this policy dropped ``-vv`` and let every one of these through.
    ["-qv", "delete", "cl-abc"],
    ["-vq", "sweep"],
    ["-qvv", "delete", "cl-abc"],
    ["-vqv", "sweep"],
    ["-qvvv", "memories", "forget", "k"],
    ["-h", "delete", "cl-abc"],
    ["-V", "delete", "cl-abc"],
]


def test_a_global_flag_INSIDE_the_command_words_does_not_bypass():
    """The eighth form of the same hole, and the first about POSITION.

    ``br`` parses its global options on either side of any word, so
    ``br config --json set k v`` runs a ``config set`` exactly as
    ``br config set k v`` does -- measured on 0.7.1: it exits 0 and writes
    the key. The reader stripped only the LEADING run of options, so a flag
    sitting between two words of a two-word prefix survived, no prefix
    matched, and the rule never fired.

    ``LEADING_FLAG_SHAPES`` could not catch it by construction: every shape
    there is at the FRONT. So this is an axis test -- every refused prefix
    × every documented global option × every insertion position, with the
    read controls asserted in the same loop. Enumerated here rather than
    hand-listed because the hand-list is what kept missing.
    """
    prefixes = (
        ["config", "set"], ["config", "delete"], ["config", "edit"],
        ["history", "prune"], ["history", "restore"],
        ["memories", "forget"], ["sweep"], ["delete"],
    )
    forms = []
    for flag in cli_beads.BR_GLOBAL_FLAGS:
        if flag in cli_beads.BR_GLOBAL_VALUE_FLAGS:
            # Both spellings of a value-taking flag, and both well-formed:
            # a value-taking flag with NO value consumes the next word, which
            # is a malformed call br itself refuses.
            forms += [[flag, "/x"], [flag + "=/x"]]
        else:
            forms.append([flag])
    for short in ("-q", "-v", "-h", "-V", "-vq", "-qv", "-qvv", "-vqv"):
        forms.append([short])

    leaked = []
    for prefix in prefixes:
        for position in range(len(prefix) + 1):
            for form in forms:
                argv = list(prefix)
                argv[position:position] = form
                argv += ["k", "v"]
                if cli_beads.call_policy_reason(argv, "remote") is None:
                    leaked.append(argv)
    assert not leaked, (
        f"{len(leaked)} insertion(s) walked a refused command past the "
        f"policy, e.g. {leaked[:3]}"
    )


def test_a_global_flag_inside_an_ordinary_command_still_passes():
    """The control for the test above.

    Dropping options everywhere would also be able to drop a VALUE or a
    subcommand word if the option table were wrong. These are the reads the
    daemon and the dashboard actually run, with a global option interposed
    -- a false refusal here takes the board page down for whoever is
    reaching it over a network.
    """
    ordinary = (
        ["config", "get"], ["config", "list"], ["config", "schema"],
        ["history", "list"], ["history", "diff"], ["show"], ["list"],
        ["update"], ["comments", "add"],
    )
    for prefix in ordinary:
        for flag in ("--json", "--no-color", "-q", "-vq"):
            argv = list(prefix) + [flag] + ["k", "v"]
            assert cli_beads.call_policy_reason(argv, "remote") is None, argv
            assert cli_beads.call_policy_reason(argv, "local") is None, argv


def test_every_short_global_letter_is_covered():
    """The axis, closed rather than patched.

    Three rounds of review found the same shape: a rule written against the
    forms the author happened to know, with a neighbour left outside. So
    this asserts the LETTER SET, not a list of spellings — every single-letter
    form br documents as a boolean must be in it, and every bundle made of
    those letters must be dropped by the reader.

    ``br --help``'s Options block lists the shorts: ``-v/--verbose``,
    ``-q/--quiet``, ``-h/--help``, ``-V/--version``. br has no value-taking
    short global, so a bundle is always made of booleans alone.
    """
    documented = {"v", "q", "h", "V"}
    assert cli_beads.BR_GLOBAL_SHORT_LETTERS == documented
    for letter in documented:
        assert f"-{letter}" in cli_beads.BR_GLOBAL_SHORT_BOOLEANS
        assert cli_beads.call_subcommand([f"-{letter}", "delete"]) == ("delete",)
    # Every two-letter bundle, both orders and repeats.
    for a in documented:
        for b in documented:
            bundle = f"-{a}{b}"
            assert cli_beads.call_subcommand([bundle, "delete"]) == ("delete",), bundle
    # A letter outside the set is NOT silently dropped -- that would hide a
    # subcommand behind a typo. br refuses such a word itself.
    assert cli_beads.call_subcommand(["-k", "list"]) == ("-k", "list")
    assert cli_beads.call_subcommand(["-qk", "list"]) == ("-qk", "list")


def test_the_global_flag_lists_match_what_br_itself_documents():
    """The axis, read off br rather than off memory.

    Three reviews found the same failure shape: a rule written against the
    forms the author knew, leaving a neighbour outside. The neighbours are
    not guessable -- they are whatever ``br --help`` lists -- so this reads
    that list and compares. A br upgrade that adds a global option, a short,
    or a value-taking flag fails here instead of quietly opening a way past
    the policy.

    Skipped (not failed) when br is not installed: the policy is still
    exercised by the shape tests, and a machine without br cannot answer
    this question. That is a weaker check, not a false green -- the tests
    that actually refuse commands run either way.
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

    # bd's globals are read too (claunch-nw6b1; tests/test_beads_bd_globals.py
    # pins them against ``bd --help``), so br's own are the list minus those.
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
    # The bundle set follows from the shorts, so a new short opens a new
    # bundle by definition -- which is why the assertion above is the one
    # that matters and this is only its restatement.
    assert cli_beads.BR_GLOBAL_SHORT_LETTERS == {
        s[1] for s in shorts
    }, "the bundle letters must be exactly br's documented shorts"


def test_every_alias_br_documents_is_normalized():
    """The third spelling axis, read off br rather than off memory.

    ``config unset`` is ``config delete``; ``doctor --fix`` is
    ``doctor --repair``. br documents both in its own ``--help``. Each was
    found by someone trying it after the previous one was fixed -- a leading
    global flag, then a bundled short, then an alias -- so this reads br's
    list instead of trusting a hand-written one.

    The test walks every subcommand that carries an ``[alias: …]`` line and
    requires the policy's alias table to know it. A br upgrade that adds one
    fails here rather than quietly reopening the hole.
    """
    import re
    import shutil
    import subprocess

    if shutil.which("br") is None:
        pytest.skip("br is not installed here; the shape tests still run")

    # The subcommands whose aliases matter to this policy: the ones it
    # refuses or narrows. Others' aliases cannot open a hole.
    guarded = ("config", "doctor", "history", "sync", "delete", "memories")
    documented = {}
    for cmd in guarded:
        proc = subprocess.run(["br", cmd, "--help"], capture_output=True, text=True)
        if proc.returncode != 0:
            continue
        # One line at a time, and the alias may be a bare word (`unset`) or a
        # long flag (`--fix`) -- so the dash is optional. Both mistakes were
        # in the first version of this parse: `--?` required a dash and
        # dropped `config unset`, and `\s+` crossed newlines and matched the
        # word `skeletons` in `doctor --help`'s prose. A parser that finds
        # the wrong answer is worse than none, so the found set is asserted
        # non-empty below.
        for line in proc.stdout.splitlines():
            found = re.search(r"\[alias: (--?[\w-]+)\]", line)
            if not found:
                continue
            word = line.strip().split()[0]
            documented[(cmd, found.group(1))] = word

    assert documented, "the alias parse found nothing; br's help changed shape"
    known_words = {
        (cmd, alias) for cmd, alias in documented
        if not alias.startswith("--")
    }
    known_flags = {alias for _, alias in documented if alias.startswith("--")}

    missing_words = known_words - set(cli_beads.BR_ALIASES)
    assert not missing_words, (
        "br documents word aliases the policy does not normalize: "
        f"{sorted(missing_words)} -- add them to BR_ALIASES"
    )
    assert known_flags <= set(cli_beads.BR_FLAG_ALIASES), (
        "br documents flag aliases the policy does not normalize: "
        f"{sorted(known_flags - set(cli_beads.BR_FLAG_ALIASES))} -- add "
        f"them to BR_FLAG_ALIASES"
    )
    # And the normalization actually reaches the refusal, both sides.
    assert cli_beads.call_policy_reason(["config", "unset", "k"], "remote")
    assert cli_beads.call_policy_reason(["doctor", "--fix"], "remote")
    assert cli_beads.call_policy_reason(["config", "unset", "k"], "local") is None


@pytest.mark.parametrize("args", LEADING_FLAG_SHAPES)
def test_a_global_flag_in_front_does_not_smuggle_a_refused_command(args, tmp_path):
    """The bypass the reviewer found, pinned.

    ``--json delete x`` and ``delete x`` are the same br command. Matching on
    the literal first word refused one and allowed the other, so this test
    exists to make that difference fail loudly if the reading ever goes back
    to ``args[0]``.
    """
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
    """Only LEADING globals are dropped. A ``--json`` after the subcommand
    belongs to that subcommand, and a word after ``--`` is the subcommand by
    definition."""
    assert cli_beads.call_subcommand(["--json", "delete", "x"]) == ("delete", "x")
    assert cli_beads.call_subcommand(["delete", "--json", "x"]) == (
        "delete", "--json", "x")
    assert cli_beads.call_subcommand(["--", "delete", "x"]) == ("delete", "x")
    assert cli_beads.call_subcommand([]) == ()


def test_a_value_taking_global_does_not_swallow_the_subcommand():
    """``--db`` takes the NEXT word as its value. Reading it as a boolean
    would make ``--db delete x`` look like the subcommand ``delete`` -- a
    false refusal -- and reading a boolean as value-taking would skip past a
    real subcommand -- a missed one. Both directions are wrong, so the two
    lists are kept apart and this pins them."""
    assert cli_beads.call_subcommand(["--db", "/x/y.db", "list"]) == ("list",)
    assert cli_beads.call_subcommand(["--lock-timeout", "500", "list"]) == ("list",)
    assert cli_beads.call_subcommand(["--actor", "me", "list"]) == ("list",)
    # A boolean global consumes only itself.
    assert cli_beads.call_subcommand(["--json", "delete"]) == ("delete",)


def test_config_writes_pass_on_the_board_host_and_are_refused_off_it():
    """The same argv, two sides, two answers -- the whole point of the
    ``transport`` column.

    A person running ``claunch beads config set`` in the checkout that owns
    the board is the board's host configuring itself; that has always been
    allowed and still is. The same call arriving with a remote transport is
    the case the policy names. Both halves are asserted here because the
    permissive half alone passes with the column deleted, and the refusing
    half alone passes with a rule that breaks local use.
    """
    argv = ["config", "set", "status.custom", "in_ready:active"]
    assert cli_beads.call_policy_reason(argv, "local") is None
    assert cli_beads.call_policy_reason(argv) is None, (
        "the default must stay 'local': a shell is a person's own checkout"
    )
    refused = cli_beads.call_policy_reason(argv, "remote")
    assert refused is not None and "configuration" in refused

    for other in (["config", "delete", "status.custom"], ["config", "edit"]):
        assert cli_beads.call_policy_reason(other, "local") is None, other
        assert cli_beads.call_policy_reason(other, "remote") is not None, other

    # Reads are not restricted anywhere: hiding a board's configuration from
    # a remote caller would hide the very thing this rule is about.
    for read in (["config", "get", "output.format"], ["config", "list"],
                 ["config", "schema"], ["config", "path"]):
        assert cli_beads.call_policy_reason(read, "remote") is None, read


def test_an_erasure_entry_ignores_the_transport():
    """``delete`` is not a configuration write.

    A board behind a network is still a board, and erasing it is no more
    acceptable from across the wire than from beside it. If the transport
    column ever leaked into these rows, one side would start letting a
    delete through.
    """
    for args in (["delete", "cl-a"], ["sweep"], ["memories", "forget", "k"]):
        assert cli_beads.call_policy_reason(args, "local") is not None, args
        assert cli_beads.call_policy_reason(args, "remote") is not None, args


# --------------------------------------------------------------------------- #
# the operation vocabulary — the column a remote backend calls
# --------------------------------------------------------------------------- #
def test_the_operation_column_actually_refuses():
    """The table says it holds two vocabularies; this is the second one
    biting.

    Before this, ``operation`` was read only to filter the advertised
    capability list, so a remote backend naming ``issues.sweep`` had no
    function to call and the table's claim was true of one column only.
    """
    assert cli_beads.call_policy_operation_reason("issues.sweep")
    assert cli_beads.call_policy_operation_reason("issues.delete")
    assert cli_beads.call_policy_operation_reason("memories.forget")
    assert cli_beads.call_policy_operation_reason("config.set")
    assert cli_beads.call_policy_operation_reason("issues.list") is None
    assert cli_beads.call_policy_operation_reason("comments.add") is None


def test_the_two_columns_cannot_disagree():
    """Every entry answers by operation and by argv, from the same row.

    A row added with a name in one column only is a rule that bites on one
    path; this fails on it rather than waiting for a remote backend to be
    written and to find the hole.

    A row that carries ``flags`` is measured with one of its flags attached,
    because its argv prefix alone is a command the policy means to allow
    (``br sync`` is how claunch rebuilds a board; only ``--rebuild`` is
    refused).
    """
    for rule in cli_beads.BOARD_CALL_POLICY:
        by_operation = cli_beads.call_policy_operation_reason(rule["operation"])
        assert by_operation is not None, rule["operation"]
        argv = list(rule["argv"]) + list(rule.get("flags") or ())
        by_argv = cli_beads.call_policy_reason(argv, "remote")
        assert by_argv is not None, (
            f"{rule['operation']} names {rule['argv']} "
            f"{'with ' + str(rule.get('flags')) if rule.get('flags') else ''}"
            f" but argv does not refuse it"
        )
        # And the bare prefix on its own must NOT be refused when flags
        # narrow the rule -- otherwise the narrow rule is really a broad one
        # and the "legitimate sync" it exists to spare is blocked anyway.
        if rule.get("flags"):
            assert cli_beads.call_policy_reason(rule["argv"], "remote") is None, (
                f"{rule['operation']} refuses its own bare prefix; "
                f"claunch's rebuild of a board is blocked by it"
            )


# --------------------------------------------------------------------------- #
# the destructive verbs beside the four -- measured, then scoped in or out
# --------------------------------------------------------------------------- #
def test_history_prune_is_refused_because_it_removes_the_way_back():
    """``history prune --keep 0`` deletes every backup, and a backup is the
    only thing ``delete``'s tombstone story has to restore from.

    Measured on br 0.7.1: ``br history prune --keep 100`` is the default and
    ``--keep 0`` is accepted, printing ``Pruned 1 backup(s)``. That is
    erasure, so it is refused on BOTH sides like ``delete`` -- a board behind
    a network is still a board.
    """
    for args in (["history", "prune"], ["history", "prune", "--keep", "0"],
                 ["history", "prune", "--older-than", "0"]):
        assert cli_beads.call_policy_reason(args, "local") is not None, args
        assert cli_beads.call_policy_reason(args, "remote") is not None, args


def test_history_restore_is_refused_off_host_and_allowed_on_it():
    """The recovery side of the same story.

    ``history restore`` overwrites the database from a backup -- exactly how
    a mistaken delete is undone, so refusing it outright would refuse the
    recovery. Off-host it is replacing the host's database, which is the
    host's own act.
    """
    assert cli_beads.call_policy_reason(["history", "restore", "b1"], "local") is None
    assert cli_beads.call_policy_reason(["history", "restore", "b1"], "remote") is not None
    # Reads around it stay allowed everywhere.
    for read in (["history", "list"], ["history", "diff", "b1"]):
        assert cli_beads.call_policy_reason(read, "local") is None, read
        assert cli_beads.call_policy_reason(read, "remote") is None, read


def test_doctor_repair_is_refused_off_host_but_diagnosis_is_not():
    """``br doctor`` is DIAGNOSTICS; only its repair modes write.

    Measured on br 0.7.1: a bare ``br doctor`` and ``br doctor --json``
    write nothing and exit 1 for "findings present; --repair not
    requested". Refusing the whole subcommand off-host -- the first version
    of this rule -- took away a remote caller's ability to ask why its board
    is unhealthy, which is the question that precedes a bad write rather
    than following one. So the rule narrows to the writing shapes, like
    ``sync``.

    ``undo`` is a subcommand rather than a flag, and ``doctor explain undo``
    is a read that merely NAMES it -- both facts are asserted here because
    matching a subcommand anywhere in the argv would refuse that read.
    """
    reads = (["doctor"], ["doctor", "--json"], ["doctor", "health"],
             ["doctor", "capabilities"], ["doctor", "ls"],
             ["doctor", "explain", "x"], ["doctor", "explain", "undo"],
             ["doctor", "robot-docs"])
    for read in reads:
        assert cli_beads.call_policy_reason(read, "local") is None, read
        assert cli_beads.call_policy_reason(read, "remote") is None, read

    writes = (["doctor", "--repair"], ["doctor", "--repair=true"],
              ["doctor", "-v", "--repair"], ["doctor", "--repair-indexes"],
              ["doctor", "undo"], ["doctor", "undo", "latest"],
              ["doctor", "--json", "undo"], ["doctor", "migrate-schema"])
    for write in writes:
        # Allowed on the board's own host (a person repairing their board),
        # refused across the network.
        assert cli_beads.call_policy_reason(write, "local") is None, write
        assert cli_beads.call_policy_reason(write, "remote") is not None, write


def test_sync_is_refused_by_flag_not_by_subcommand():
    """The narrowest of the four, and the one that had to be checked by hand.

    claunch itself runs ``br sync --import-only`` to rebuild a board from its
    tracked JSONL (:func:`cli_beads.create_board`, and ``init_board``'s
    path). Refusing the subcommand would refuse the daemon's own recovery.
    ``--rebuild`` is the variant that treats the JSONL as authoritative and
    removes database entries the JSONL lacks, so the flag is what is refused.

    Both spellings of the flag are matched because br accepts both.
    """
    assert cli_beads.call_policy_reason(["sync", "--import-only"], "local") is None
    assert cli_beads.call_policy_reason(["sync", "--import-only"], "remote") is not None
    assert cli_beads.call_policy_reason(["sync", "--rebuild"], "remote") is not None
    assert cli_beads.call_policy_reason(
        ["sync", "--import-only", "--skip-invalid-records"], "remote") is not None
    # The bare subcommand and its export/read modes stay open: they are how
    # a board is written out, not how it is replaced.
    assert cli_beads.call_policy_reason(["sync", "--flush-only"], "remote") is None
    assert cli_beads.call_policy_reason(["sync", "--status"], "remote") is None
    assert cli_beads.call_policy_reason(["sync", "--witness"], "remote") is None


def test_sync_apply_is_refused_because_it_commits_the_plan():
    """The reviewed modes are read-only UNTIL ``--apply``.

    br's own help: "Apply a reviewed reconciliation or migration plan
    transactionally ... Without this flag, reviewed migration/reconciliation
    modes only print their dry-run plan." So the dry run is legitimate off
    host and the apply is not -- the same split ``--import-only`` has, one
    level further in.
    """
    for dry in (["sync", "--reconcile-additive"],
                ["sync", "--reconcile"],
                ["sync", "--migrate-source-repo-path", "/p"],
                ["sync", "--reconcile", "--dry-run"]):
        assert cli_beads.call_policy_reason(dry, "remote") is None, dry
        assert cli_beads.call_policy_reason(dry, "local") is None, dry
    for apply in (["sync", "--reconcile-additive", "--apply"],
                  ["sync", "--reconcile", "--apply", "--expect-plan-sha256", "x"],
                  ["sync", "--migrate-source-repo-path", "/p", "--apply"],
                  ["sync", "--apply"]):
        assert cli_beads.call_policy_reason(apply, "remote") is not None, apply
        assert cli_beads.call_policy_reason(apply, "local") is None, apply


def test_the_help_alias_is_refused_like_the_flag_it_aliases():
    """``--fix`` is ``--repair``.

    br documents it as ``[alias: --fix]`` right on the ``--repair`` option.
    A rule keyed on ``--repair`` alone let the alias through -- which is the
    fourth spelling of the same hole (global flag, bundled short, subcommand
    alias, flag alias), so the normalization table closes all of them rather
    than adding one more name to one more rule.
    """
    assert cli_beads.call_policy_reason(["doctor", "--fix"], "remote") is not None
    assert cli_beads.call_policy_reason(["doctor", "--fix=true"], "remote") is not None
    assert cli_beads.call_policy_reason(["doctor", "--repair"], "remote") is not None
    # And --fix alone is still a plain word to a read.
    assert cli_beads.call_policy_reason(["show", "--fix"], "remote") is None


def test_a_glued_alias_the_parser_rejects_needs_no_refusal():
    """``config unset=k`` is not a ``config delete``, and br says so.

    The alias table keys on whole words, so ``unset=k`` does not normalize.
    That surface hole is harmless: br parses ``config`` subcommands as
    separate words and rejects the glued form as ``unrecognized subcommand``
    (measured on 0.7.1), so the call never reaches the write. Pinned here so
    a later reader does not "fix" it by splitting on ``=`` and accidentally
    start refusing ``config get k=v``-shaped reads.
    """
    assert cli_beads.call_policy_reason(["config", "unset=k"], "remote") is None
    # The word forms do normalize, so the alias axis itself is still closed.
    assert cli_beads.call_policy_reason(["config", "unset", "k"], "remote") is not None


def test_the_narrow_rules_do_not_touch_the_ordinary_commands():
    """The direction the erasure tests cannot measure: a rule that refuses
    too much passes every "it was refused" test.

    Every command the daemon and the dashboard actually run, on the remote
    side where the narrow rules are live. A false refusal here would take
    the board page down for whoever is reaching it over a network.
    """
    ordinary = (
        ["list"], ["show", "x"], ["comments", "add", "x", "-m", "y"],
        ["update", "x", "--status", "open"], ["close", "x"],
        ["dep", "add", "a", "b"], ["dep", "list", "x"], ["create", "--title", "t"],
        ["config", "get", "k"], ["config", "list"], ["config", "schema"],
        ["config", "path"], ["history", "list"], ["history", "diff", "b"],
    )
    for args in ordinary:
        assert cli_beads.call_policy_reason(args, "local") is None, args
        assert cli_beads.call_policy_reason(args, "remote") is None, args


# --------------------------------------------------------------------------- #
# the transport exception — the shell path
# --------------------------------------------------------------------------- #
def test_the_shell_path_refuses_before_resolving_a_board(tmp_path, monkeypatch):
    """``claunch beads delete`` never reaches ``br``.

    ``cli_beads.run`` passes the caller's own words straight through
    (``argparse.REMAINDER``), so without this check ``claunch beads delete
    <id>`` had nothing in its way. The runner is replaced with one that
    records, so "refused" means "forked nothing" rather than "br said no".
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
        cli_beads.check_call_policy(["sweep"])
    assert cli_beads.CALL_POLICY_SITE in str(caught.value)


# --------------------------------------------------------------------------- #
# the transport exception — the daemon path
# --------------------------------------------------------------------------- #
def test_a_remote_board_never_receives_a_config_write(tmp_path):
    """``config set`` on a remote board is refused BEFORE the backend runs.

    This is the case the first version of this policy missed: skipping the
    automatic ``ensure`` meant a *caller's* ``config set`` still reached the
    tracker. Measured the only way that distinguishes the two implementations
    -- the backend's ``run`` never sees the argv -- because a fake backend
    would happily accept it.

    The local control is in this test rather than in its own because the two
    halves must hold at once: a rule that refuses centrally would break the
    board host's own configuration.
    """
    for verb in (["config", "set", "status.custom", "x"],
                 ["config", "delete", "status.custom"],
                 ["config", "edit"]):
        remote = FakeRemote()
        with pytest.raises(cli_beads.BeadsError) as caught:
            asyncio.run(_board(remote, _populated(tmp_path)).br(tmp_path, list(verb)))
        assert "configuration" in str(caught.value) or "can edit" in str(caught.value)
        assert remote.runs == [], f"{verb} reached the backend: {remote.runs}"

        local = FakeLocal()
        asyncio.run(_board(local, _populated(tmp_path)).br(tmp_path, list(verb)))
        assert len(local.runs) == 1, f"{verb} was blocked on the board's own host"


def test_a_remote_board_does_not_declare_statuses_but_still_reads(tmp_path):
    """The ``config.set`` exception, measured where it happens.

    A remote backend must not write the board's configuration -- the host
    already has a policy and a process across a network has no claim on it.
    So ``ensure`` is never called. But this must be a SKIP, not a raise:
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

    This is what step 3's ``RemoteBackend`` looks like on the day someone
    writes it from the method list and misses the class attribute. The
    question these tests answer is which way that omission falls.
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
    write another host's board configuration -- a policy whose whole purpose
    is "not from across the network" failing open on exactly the backend it
    was written for. Refusing puts the omission where its author sees it.
    """
    with pytest.raises(cli_beads.BeadsError) as caught:
        _board(FakeSilent(), "/repo")
    message = str(caught.value)
    assert "transport" in message
    assert "local" in message and "remote" in message
    assert "FakeSilent" in message


def test_a_transport_that_is_not_one_of_the_two_is_refused():
    """A typo must not land in the permissive branch either.

    ``"Remote"`` or ``"http"`` is neither ``"local"`` nor the value the
    remote entries name, so a naive implementation would treat it as local
    and let the write through -- the same fail-open shape, arrived at by a
    different mistake.
    """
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


def test_a_remote_writes_are_not_blocked_by_the_skip(tmp_path):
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


def test_hiding_is_not_the_same_as_refusing():
    """Everything not refused passes through untouched.

    This is a filter, not a second opinion about the tracker: a capability
    claunch has no policy about is reported exactly as the tracker reported
    it. An implementation that returned a fixed allow-list instead would
    quietly drop every future capability nobody had thought about yet.
    """
    passed = {"issues.list", "issues.create", "comments.add", "some.future"}
    assert beads_mod.exposed_capabilities(passed) == passed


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
    """``cflow/landing.py`` forks ``br`` itself.

    There are three ways this codebase reaches a board: ``Board.br``,
    ``cli_beads.run``, and ``cflow.landing._board_rows``, which builds its
    own argv and calls ``subprocess``. The first two consult the policy; the
    third did not, so "the refusal is in one place" was true of two places.
    Its callers pass a hard-coded ``list`` today, so nothing could go wrong
    yet -- which is exactly the kind of gap that becomes real when someone
    later widens the helper.

    Measured, not asserted from the reading: the subprocess is replaced with
    one that records, so a return of ``None`` alone would not prove anything
    (the helper answers ``None`` for half a dozen reasons).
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
    monkeypatch.setattr(landing.shutil, "which", lambda name: "/usr/bin/br")

    class Ref:
        root = str(tmp_path)
        db = str(tmp_path / ".beads" / "beads.db")
        def exists(self):
            return True

    monkeypatch.setattr(cli_beads, "resolve", lambda repo: Ref())
    monkeypatch.setattr(cli_beads, "ensure_policy", lambda d: False)

    assert landing._board_rows(str(tmp_path), ["delete", "cl-a"]) is None
    assert forked == [], f"the third door forked: {forked}"

    # And the ordinary read it actually uses still goes through, so the
    # check cannot be satisfied by refusing everything.
    assert landing._board_rows(str(tmp_path), ["list", "--all", "--limit", "0"]) == []
    assert len(forked) == 1
