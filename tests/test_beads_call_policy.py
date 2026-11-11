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

    ``config.set`` is the documented exception on the argv side -- claunch's
    own status declaration is a legitimate ``config set`` -- so its ``argv``
    is empty on purpose. Every other entry must name both, because a rule
    that names one cannot bite on the other path.
    """
    for rule in cli_beads.BOARD_CALL_POLICY:
        assert rule["operation"], rule
        assert rule["why"].strip(), rule
        if rule["operation"] == "config.set":
            assert rule["argv"] == (), (
                "config.set must not be refused by argv: claunch's own "
                "ensure_policy writes the same command"
            )
        else:
            assert rule["argv"], (
                f"{rule['operation']} needs an argv prefix or it cannot be "
                f"refused on the local path"
            )


def test_the_policy_is_shared_not_copied():
    """``daemon.beads`` reads the table from ``cli_beads``; it does not keep
    a second copy that can drift from the CLI's."""
    assert beads_mod.BOARD_CALL_POLICY is cli_beads.BOARD_CALL_POLICY
    assert beads_mod.call_policy_reason is cli_beads.call_policy_reason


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

    assert longs == set(cli_beads.BR_GLOBAL_FLAGS), (
        "br documents global options the policy does not read: "
        f"{sorted(longs - set(cli_beads.BR_GLOBAL_FLAGS))}"
    )
    assert shorts == set(cli_beads.BR_GLOBAL_SHORT_BOOLEANS), (
        "br documents short globals the policy does not read: "
        f"{sorted(shorts - set(cli_beads.BR_GLOBAL_SHORT_BOOLEANS))}"
    )
    assert value_flags == set(cli_beads.BR_GLOBAL_VALUE_FLAGS), (
        "the value-taking globals changed: "
        f"{sorted(value_flags ^ set(cli_beads.BR_GLOBAL_VALUE_FLAGS))}"
    )
    # The bundle set follows from the shorts, so a new short opens a new
    # bundle by definition -- which is why the assertion above is the one
    # that matters and this is only its restatement.
    assert cli_beads.BR_GLOBAL_SHORT_LETTERS == {
        s[1] for s in shorts
    }, "the bundle letters must be exactly br's documented shorts"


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


def test_config_set_is_not_refused_by_argv():
    """Declaring the statuses IS a ``config set``.

    ``ensure_policy`` writes the same command on every board call, so
    refusing it by argv would refuse claunch's own housekeeping. The
    exception is drawn by transport instead -- see the tests below.
    """
    assert cli_beads.call_policy_reason(["config", "set", "status.custom", "x"]) is None
    assert cli_beads.call_policy_reason(["config", "get", "output.format"]) is None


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
