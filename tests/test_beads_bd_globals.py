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


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_a_bd_global_in_front_does_not_carry_delete_past_the_policy(transport):
    leaked = [
        form for form in _forms()
        if cli_beads.call_policy_reason(form + ["delete", "x-1", "--force"],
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
    for form in _forms():
        argv = form + ["list", "--all"]
        assert cli_beads.call_policy_reason(argv, transport) is None, argv
        assert cli_beads.call_subcommand(argv)[0] == "list", argv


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
        form + ["delete", "x-1", "--force"], transport) is not None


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
    ``-`` onto ``--title``/``--message``; ``-Cats are fine`` is such a
    text. Reading it there as ``-C ats are fine`` would hand it to bd as a
    directory instead -- so ``_positional_slots`` keeps counting it as a
    positional, and this pins that the fix stayed on the policy side.
    """
    assert cli_beads.flag_text_positionals(["create", "-Cats are fine"]) == [
        "create", "--title=-Cats are fine"]
    assert cli_beads.flag_text_positionals(
        ["comments", "add", "x-1", "-Cool idea"]) == [
        "comments", "add", "x-1", "--message=-Cool idea"]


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


def test_comments_add_is_a_write_in_either_spelling():
    assert beads_mod._reads_only(["comments", "add", "x-1", "-m", "hi"]) is False
