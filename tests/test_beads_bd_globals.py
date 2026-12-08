"""The call policy reads ``bd``'s global options too (claunch-nw6b1).

The policy finds the SUBCOMMAND by skipping the leading global options, so
an option it does not know becomes the subcommand and the refused verb
behind it walks through. Measured on a scratch bd 1.3.4 board:
``bd --sandbox delete <id> --force`` deleted the issue for good, while the
policy (which knew only br 0.7.1's globals) answered no reason to refuse.
"""
from __future__ import annotations

import re
import shutil
import subprocess

import pytest

from claude_launcher import cli_beads
from claude_launcher.daemon import beads as beads_mod

TRANSPORTS = ("local", "remote")


def _forms():
    forms = []
    for flag in cli_beads.BD_GLOBAL_FLAGS:
        if flag in cli_beads.BD_GLOBAL_VALUE_FLAGS:
            forms += [[flag, "x"], [flag + "=x"]]
        else:
            forms.append([flag])
    forms.append(["-C", "/some/dir"])
    return forms


def _harmless_forms():
    """``_forms()`` without the globals this module refuses outright.

    ``--global`` is in :data:`cli_beads.BOARD_CALL_REFUSED_GLOBALS` because
    it names a different database, so it is refused before the verb is read
    -- by design, and a "the verb still reads as list" assertion cannot hold
    for it. Every other global is dropped by the normalizer and must leave
    the verb alone. Measured on bd 1.3.4: ``--readonly list`` and
    ``--sandbox list`` both exit 0 and return the same rows as a plain
    ``list``, which is why those two are not in the refused set.
    """
    refused = set(cli_beads.BOARD_CALL_REFUSED_GLOBALS)
    return [
        form for form in _forms()
        if not (form[0].split("=", 1)[0] in refused)
    ]


#: ``delete`` is on the allow list since claunch-0h6d4, in the shapes
#: spec_delete writes (``delete <ids> --dry-run`` / ``--force``). The argv
#: these tests carry past a global is the shape that stays refused --
#: ``--cascade`` -- so they still measure that the policy reads the verb
#: and its flags behind every global, not that ``delete`` is refused.
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_a_bd_global_in_front_does_not_carry_delete_past_the_policy(transport):
    leaked = [
        form for form in _forms()
        if cli_beads.call_policy_reason(form + ["delete", "x-1", "--cascade", "--force"],
                                        transport) is None
    ]
    assert leaked == [], f"{transport}: delete allowed behind {leaked}"


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_the_sandbox_shape_measured_on_bd_is_refused(transport):
    """The exact argv that deleted an issue on the scratch board."""
    assert cli_beads.call_policy_reason(
        ["--sandbox", "delete", "x-1", "--force"], transport) is not None


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_a_bd_global_in_front_of_a_read_is_still_a_read(transport):
    """The control: knowing the option must not refuse what it precedes."""
    for form in _harmless_forms():
        argv = form + ["list", "--all"]
        assert cli_beads.call_policy_reason(argv, transport) is None, argv
        assert cli_beads.call_subcommand(argv)[0] == "list", argv


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_the_one_refused_global_is_refused_before_the_verb_is_read(transport):
    """``--global`` names a different database, so it is refused whatever it
    precedes -- including a read that would otherwise be allowed.

    Measured on bd 1.3.4: ``bd --global list --json`` exits 1 with
    ``--global requires shared-server mode`` on this machine; where shared
    server mode IS configured it names ``beads_global``, a database this
    repository does not own. Either way the call is not about this board."""
    argv = ["--global", "list", "--all"]
    reason = cli_beads.call_policy_reason(argv, transport)
    assert reason is not None and "--global" in reason
    assert cli_beads.BOARD_CALL_REFUSED_GLOBALS == ("--global", "--sandbox")


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("verb", ["list", "create", "update", "close", "comments"])
def test_sandbox_is_refused_on_every_verb_because_it_lets_the_write_through(
        transport, verb):
    """``--sandbox`` suppresses Dolt's auto-PUSH. It does not hold the write.

    Measured on bd 1.3.4 in an isolated home, fresh board:

    .. code-block:: text

        bd --sandbox create --title "y"   -> rc=0
        bd list --all --json              -> 1 row ['y']   (the real board)
        bd --sandbox list --all --json    -> 1 row ['y']

    So the row is in the real board either way and its remote never gets it.
    An earlier revision allowed ``--sandbox`` on read verbs on the strength of
    "``bd --sandbox list`` returns the same rows" -- true, and irrelevant: a
    read exercises no write, so it could not exclude the write behaviour the
    allowance was granting. Refusing it everywhere costs nothing (nothing in
    this repository passes ``--sandbox``) and cannot drift.
    """
    reason = cli_beads.call_policy_reason(
        ["--sandbox", verb, "x-1", "--title", "t"], transport)
    assert reason is not None and "--sandbox" in reason, verb
    # The ``=`` spelling is the same global and must not be a way around it.
    assert cli_beads.call_policy_reason(
        ["--sandbox=1", verb, "x-1", "--title", "t"], transport) is not None


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("verb", sorted(
    {row["verb"] for row in cli_beads.BOARD_CALL_ALLOWED}
    | {"delete", "assign", "priority", "tag", "note", "edit", "reopen"}), ids=str)
def test_sandbox_is_refused_wherever_it_sits_and_whatever_the_verb(transport, verb):
    """Every verb on the allow list, plus verbs that are NOT on it, refused
    under ``--sandbox`` -- and in every token position.

    The verbs off the allow list are here because ``--sandbox`` must not be a
    door to them either: measured on bd 1.3.4, ``bd --sandbox delete <id>
    --force`` exits 0 and the row is gone afterwards, and ``assign``,
    ``priority``, ``tag`` and ``note`` all exit 0 and change the row. A
    hand-maintained set of "write verbs" cannot keep up with that -- bd 1.3.4
    has 121 top-level commands -- so the refusal is by GLOBAL, not by verb,
    and this test names the verbs a listener would expect to leak.
    """
    for argv in (
        ["--sandbox", verb],
        [verb, "--sandbox"],
        ["--sandbox=1", verb],
        [verb, "--sandbox=1"],
        ["-q", verb, "--sandbox"],
    ):
        reason = cli_beads.call_policy_reason(argv, transport)
        assert reason is not None, argv


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_readonly_is_left_to_bd_because_bd_refuses_the_write_itself(transport):
    """``--readonly`` is not ours to refuse: bd already does, in words that
    name the operation (measured: ``bd --readonly create`` exits 1 with
    ``operation 'create' is not allowed in read-only mode``). That refusal
    stands ahead of this policy, so the two do not need to agree -- and
    refusing the read commands too would move a clear failure to a place
    nobody can act on, because the call would never reach bd."""
    assert cli_beads.call_policy_reason(
        ["--readonly", "list", "--json"], transport) is None
    assert cli_beads.call_policy_reason(
        ["--readonly", "create", "--title", "t"], transport) is None


#: bd's parser (cobra/pflag) takes ``-C`` with its value attached, and after
#: a bundle of boolean shorts. Measured on bd 1.3.4: ``bd -C/nonexistent
#: version``, ``bd -qC/nonexistent version`` and ``bd -vqC/nonexistent
#: version`` all fail with ``cannot use -C directory "/nonexistent"`` -- the
#: same error as ``bd -C /nonexistent version``. None of these words has a
#: name the policy split on, so each read as the subcommand and
#: ``-C<dir> delete <id> --force`` passed (review of claunch-nw6b1 @ 94182def2).
ATTACHED_FORMS = (
    ["-C/some/dir"],
    ["-qC/some/dir"],
    ["-vqC/some/dir"],
    ["-qC", "/some/dir"],
)


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("form", ATTACHED_FORMS, ids=" ".join)
def test_an_attached_short_global_does_not_carry_delete_past_the_policy(
        transport, form):
    assert cli_beads.call_policy_reason(
        form + ["delete", "x-1", "--cascade", "--force"], transport) is not None


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("form", ATTACHED_FORMS, ids=" ".join)
def test_an_attached_short_global_between_two_rule_words_is_dropped(
        transport, form):
    """The second scan (globals after the first word) reads it too.

    A one-word rule such as ``delete`` cannot show this: it matches on the
    first word whatever follows. A two-word rule can -- ``history -C<dir>
    prune`` is ``history prune`` to bd, refused on both transports.
    """
    assert cli_beads.call_policy_reason(
        ["history"] + form + ["prune"], transport) is not None
    assert cli_beads.call_policy_reason(
        ["memories"] + form + ["forget", "x"], transport) is not None


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("form", ATTACHED_FORMS, ids=" ".join)
def test_an_attached_short_global_in_front_of_a_read_is_still_a_read(
        transport, form):
    """The control: the word is consumed as an option, not as the verb."""
    argv = form + ["list", "--all"]
    assert cli_beads.call_policy_reason(argv, transport) is None, argv
    assert cli_beads.call_subcommand(argv)[0] == "list", argv


def test_text_that_begins_with_dash_c_is_still_moved_onto_its_flag():
    """The attached reading is the POLICY's, not the text rescue's.

    ``flag_text_positionals`` moves a title or comment that begins with
    ``-`` out of the positional slot; ``-Cats are fine`` is such a text.
    Reading it there as ``-C ats are fine`` would hand it to bd as a
    directory instead -- so ``_positional_slots`` keeps counting it as a
    positional, and this pins that the fix stayed on the policy side.

    The two verbs move it DIFFERENTLY, measured on bd 1.3.4: ``create`` has
    ``--title`` and refuses a dash-leading positional even after ``--``, so
    the text goes onto the flag; ``comments add`` has no ``--message`` at all
    (``unknown flag``), so the text goes behind ``--``.
    """
    assert cli_beads.flag_text_positionals(["create", "-Cats are fine"]) == [
        "create", "--title=-Cats are fine"]
    assert cli_beads.flag_text_positionals(
        ["comments", "add", "x-1", "-Cool idea"]) == [
        "comments", "add", "x-1", "--", "-Cool idea"]


def test_bd_help_documents_no_global_the_policy_does_not_read():
    """Pinned against the binary, like the br test beside it: a bd upgrade
    that adds a global goes red here instead of opening the hole again.

    Skipped (not failed) when bd is not installed.
    """
    if shutil.which("bd") is None:
        pytest.skip("bd is not installed here")
    out = subprocess.run(["bd", "--help"], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    flags = out.stdout.split("Flags:", 1)[1]
    longs = set(re.findall(r"(?<![\w-])--[a-z][a-z-]+", flags))
    value_longs = set(re.findall(r"(--[a-z][a-z-]+) string", flags))
    known = set(cli_beads.BR_GLOBAL_FLAGS)
    assert longs <= known, f"bd globals the policy does not read: {sorted(longs - known)}"
    assert value_longs <= set(cli_beads.BR_GLOBAL_VALUE_FLAGS), (
        f"value-taking bd globals read as booleans: "
        f"{sorted(value_longs - set(cli_beads.BR_GLOBAL_VALUE_FLAGS))}"
    )
    shorts = set(re.findall(r"^\s+(-[A-Za-z]),", flags, re.M))
    value_shorts = set(re.findall(r"^\s+(-[A-Za-z]), --[a-z-]+ string", flags, re.M))
    assert value_shorts <= set(cli_beads.BR_GLOBAL_VALUE_FLAGS)
    assert shorts - value_shorts <= set(cli_beads.BR_GLOBAL_SHORT_BOOLEANS)


# --------------------------------------------------------------------------- #
# _reads_only: which argv invalidates the listing cache (shared by transports)
# --------------------------------------------------------------------------- #
def test_bd_comments_on_an_id_is_a_read():
    """bd spells the read ``comments <id>`` (no ``list``). It is a read
    because the second word is not ``add`` -- pinned here so that holds on
    purpose, not because an id happens not to be spelled ``add``."""
    assert beads_mod._reads_only(["comments", "claunch-nw6b1"]) is True
    assert beads_mod._reads_only(["comments", "list", "claunch-nw6b1"]) is True


def test_export_is_a_read():
    """The corpus export writes a file and nothing on the board (claunch-lrt95.11)."""
    assert beads_mod._reads_only(["export", "-o", "/x/corpus.jsonl"]) is True
    assert beads_mod._reads_only(["export"]) is True


def test_comments_add_is_a_write_in_either_spelling():
    assert beads_mod._reads_only(["comments", "add", "x-1", "-m", "hi"]) is False
