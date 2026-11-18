"""``claunch beads ...`` — the workspace's issue board, reached from any worktree.

The board is `beads <https://github.com/steveyegge/beads>`_ driven through its
``br`` binary; this module adds nothing to it but *where it is*. ``br`` finds
its database by looking for ``.beads/*.db`` in the current directory, which
is right for a checkout and wrong for a fleet: a session working in a git
worktree has the tracked ``.beads/issues.jsonl`` there but no database, so
``br`` would quietly initialise a second, empty board in the worktree and
the fleet would end up with one board per checkout. One workspace has one
board, and every call — from whichever worktree the caller stands in —
names it with ``--db``.

Which board that is comes from :func:`resolve`, and the answer is the
registered **workspace** the caller's directory lives in (a worktree at
``<repo>/.claude/worktrees/<name>`` resolves to the repository that was
registered). Its database is ``<workspace>/.beads/beads.db`` unless the
settings point that board's name somewhere else
(:mod:`claude_launcher.beads_db`). A checkout nobody registered keeps the
board it already holds, and anything else files on
:data:`claude_launcher.beads_db.DEFAULT_BOARD`, which is the board the
daemon was using before workspaces had boards of their own.

The rest of the job: stamp writes with the calling session's name as
``--actor`` so the audit trail says which agent did what, and hand the rest
of the argument list to ``br`` untouched. Two bootstraps run before the
caller's command when the database is not there yet. When the tracked JSONL
is beside it — a fresh clone, or the main checkout right after the board's
first merge — the database is rebuilt from the JSONL (:func:`plan`). When
there is nothing to rebuild from and the board belongs to a registered
workspace or to a database path set by hand, it is created
(:func:`create_board`) under a prefix made from the board's name. Neither
step is something the caller has to know about; a directory that is merely
where someone was standing still gets the refusal it always got.

What this deliberately is not: a wrapper that re-spells ``br``'s commands.
The improv workflows teach ``claunch beads <br arguments>`` and nothing
else, so ``br``'s own ``--help`` stays the reference.

There is one exception, and it refuses rather than re-spells: a
``--status`` value that is not a status. ``br`` matches the string
literally without checking it against anything, so ``--status
in_progress,in_review`` reads as one status nothing is in and answers
``total: 0`` with exit 0 — indistinguishable from a board with nothing
active — while ``update --status in_reviw`` stores the typo and drops
that issue out of every status filter and out of ``ready``. Both are the
same failure: the answer to "I could not read your question" and the
answer to "there is nothing" arrive identical. So the value is checked
here, before ``br`` sees it. That one named check is the whole of the
validation — no other argument is judged, and this is not a place to grow
a general validation layer.

Two rewrites sit beside that check, and they change spelling rather than
meaning. ``br``'s parser reads any value that begins with ``-`` as another
option, so free text written by a person or an agent is refused whenever it
opens with one: a description carrying the workspace's YAML front matter
(``---``), an evidence bundle whose first line is a markdown list item, a
title that starts with a dash. :func:`bind_text_values` binds such a value
to its option with ``=``, and :func:`flag_text_positionals` moves such a
positional onto the flag ``br`` offers for the same text. Both leave every
other call exactly as it was written, and both stand down whenever the
argument list can be read more than one way, so what a caller gets back in
that case is ``br``'s own refusal rather than a rewritten command.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, NamedTuple, Optional, Sequence, Tuple

import yaml

from . import atomic, beads_db, workspaces

#: The board's directory and files, as ``br init`` lays them out. The
#: first two come from :mod:`claude_launcher.beads_db`, which composes the
#: default database path from them; they are re-exported here because
#: every caller of this module already spells them with this prefix.
BEADS_DIR = beads_db.BEADS_DIR
DB_NAME = beads_db.DB_NAME
JSONL_NAME = "issues.jsonl"
CONFIG_NAME = "config.yaml"

#: The session name every claunch-managed session carries; it becomes the
#: ``--actor`` on every ``br`` write so the audit trail names the agent.
SESSION_ENV = "CLAUNCH_SESSION"

#: The binary the local backend runs. ``bd`` is the older Go implementation
#: of the same tracker and reads the same files differently, so a process
#: never mixes the two: the :class:`claude_launcher.daemon.beads.BoardBackend`
#: a board is given picks one implementation and only that one answers for
#: it. This module's own command line is the local half of that split and
#: only ever spells ``br`` here; a backend that reaches another host is the
#: other half, and it speaks to whatever that host runs (claunch-6hhbz).
BINARY = "br"


class BeadsError(Exception):
    """The command cannot go to ``br`` — no root, no board, no ``br``, or a
    ``--status`` value that is not a status. The command surfaces it as
    exit 2 with the message on stderr."""


#: The statuses this repository's own protocol names. The improv
#: workflows are where they are declared — an issue opens, leader triage
#: moves it to ``in_ready``, an assignee takes it to ``in_progress``, a
#: landing request moves it to ``in_review``, a gate parks it at ``blocked``,
#: and ``br close`` ends it at ``closed`` — and every value the tracked board
#: carries is one of them (``.beads/issues.jsonl``). Those two are the source; a test in
#: ``tests/test_cli_beads.py`` reads both and fails if either grows a
#: value this tuple does not have, so the list cannot go stale quietly.
PROTOCOL_STATUSES = (
    "open",
    "in_ready",
    "in_progress",
    "in_review",
    "blocked",
    "closed",
)

#: Statuses ``br`` itself declares that the protocol above never names.
#: Accepted, so a question about an issue actually in one of them can be
#: asked — refusing a real status would be this same defect with the sides
#: swapped. Read wide, write narrow: what costs is an unreal value being
#: stored, and a real one being unaskable.
#:
#: Where each comes from, checked against **br 0.2.14** (``br <cmd>
#: --help``, ``br schema issue``); br 0.7.1 names the same eight built-in
#: statuses (:data:`BR_BUILTIN_STATUSES`):
#:
#: ==========  ============================================================
#: deferred    ``br defer`` (``br undefer`` takes it back)
#: tombstone   ``br delete`` — the tombstone it leaves behind
#: draft       no subcommand found that writes it; it appears only in the
#:             schema enum. Origin unrecorded.
#: pinned      same — schema enum only, no writer found.
#: ==========  ============================================================
#:
#: A ``br`` that changes this list changes it silently, so the source note
#: above is what a later reader checks it against. Which of the two sets is
#: authoritative is an open divergence, filed as claunch-dx5j.
UNUSED_BR_STATUSES = (
    "deferred",
    "draft",
    "tombstone",
    "pinned",
)

#: What ``--status`` is allowed to carry.
STATUSES = PROTOCOL_STATUSES + UNUSED_BR_STATUSES

#: The statuses ``br`` knows without being told — the list its own
#: ``unknown status`` refusal prints, read off **br 0.7.1**.
BR_BUILTIN_STATUSES = (
    "open", "in_progress", "blocked", "deferred",
    "draft", "closed", "tombstone", "pinned",
)

#: The protocol's statuses ``br`` does not know by itself: ``in_ready`` and
#: ``in_review``. br 0.7 refuses a ``--status`` filter naming one of them
#: (``VALIDATION_FAILED``, exit 4) unless the board's policy declares it or
#: some issue happens to be in it right now. The second condition is what
#: made the refusal look random: the Beads page's ``in_review`` column and
#: the leader's landing queue worked while a landing request stood and
#: failed the moment the last one closed, and the improv queue command
#: (``--status open --status in_ready``) failed on every board with nothing
#: triaged. Writing a custom status never needed the declaration, so the
#: board never looked wrong. :func:`ensure_policy` writes the declaration.
CUSTOM_STATUSES = tuple(s for s in PROTOCOL_STATUSES if s not in BR_BUILTIN_STATUSES)

#: ``br``'s own project policy file, beside the database in ``.beads/``.
#: br reads it from the ``.beads/`` directory it resolves — the database's
#: own directory when that is a ``.beads/``, which is the default layout.
#: ``br init`` does not write one and no ``br`` command edits it.
POLICY_NAME = "policy.yaml"

#: The commands claunch will not send to a board, and why.
#:
#: The board is shared: its cards are other sessions' work, and its database
#: is the tracked record of what was done. Some commands erase that record
#: instead of adding to it, and erasure does not come back. The policy names
#: them once, here, because a check placed at any one entry point is a check
#: some other entry point goes around — a board is reached two ways: the
#: daemon's :meth:`claude_launcher.daemon.beads.Board.br`, and ``claunch
#: beads`` in a session, which shells out with the caller's own words
#: (:func:`run` passes ``argparse.REMAINDER`` straight through). Both consult
#: this table.
#:
#: Each entry carries the two vocabularies a call can arrive in:
#:
#: ``argv``
#:     A prefix of the argv after ``br --db <path> [--actor <who>]``. Matched
#:     word by word, so ``("delete",)`` catches ``br delete <id>`` and leaves
#:     ``br list`` alone.
#: ``operation``
#:     A ``bd serve`` HTTP operation name, matched against the name a remote
#:     backend reports for the call it is about to make.
#:
#: Both spellings are needed and neither is optional. Measured on br 0.7.1
#: (``br capabilities --format json``, 46 commands): ``sweep``, ``memories``,
#: ``forget``, ``prune`` and ``purge`` are NOT br subcommands — ``br sweep``
#: ends at ``error: unrecognized subcommand 'sweep'`` — while ``delete`` and
#: ``config`` are. The first group exists only as the tracker's HTTP
#: operations, which is what a remote backend will be calling in step 3 of
#: claunch-6hhbz. A policy keyed on only one vocabulary would silently not
#: bite on the other path, and a test that only asserted "an error was
#: raised" would stay green with this whole table deleted, because ``br``
#: itself rejects a name it does not know.
#:
#: A third key, ``transport``, narrows an entry to one side of the network.
#: It is absent on the three erasure entries: those are refused everywhere,
#: because nothing about a board's location makes erasing it acceptable. It
#: is present on the configuration entries, which are refused only where the
#: board's own host is somewhere else. Writing a board's configuration is the
#: board host's own housekeeping; a process that was told about the board
#: over a network has no claim on it, and the host already has a policy.
#: The value names the side the entry fires on, so ``"remote"`` means
#: "refused when the transport is not local".
#:
#: The setup side of that exception is not argv at all: :func:`ensure_policy`
#: writes ``policy.yaml`` itself (see :func:`policy_text`), it never runs
#: ``br config set``. So refusing the argv cannot block claunch's own status
#: declaration, and a local ``claunch beads config set`` keeps working. The
#: daemon's second door (``Board._ensure_policy``) skips the backend's
#: ``ensure`` on a remote transport as well, because a remote backend's
#: implementation of ``ensure`` is exactly a ``bd config set`` over HTTP.
BOARD_CALL_POLICY: Tuple[dict, ...] = (
    {
        "argv": ("sweep",),
        "operation": "issues.sweep",
        "why": "sweep deletes every closed issue on the board; it cannot be "
               "undone",
    },
    {
        "argv": ("delete",),
        "operation": "issues.delete",
        "why": "delete removes an issue and leaves only a tombstone",
    },
    {
        "argv": ("memories", "forget"),
        "operation": "memories.forget",
        "why": "forget drops a memory entry irrevocably",
    },
    {
        # Refused on a remote transport only; a local board's own host may
        # set its configuration (a person runs ``claunch beads config set``
        # in the repository that owns the board). ``config get``/``list``/
        # ``schema``/``path`` are reads and stay allowed everywhere --
        # refusing them would hide from a remote caller the very
        # configuration this rule is about.
        "argv": ("config", "set"),
        "operation": "config.set",
        "transport": "remote",
        "why": "the board's configuration belongs to the host that owns the "
               "board; a process reaching it over the network has no reason "
               "to write it",
    },
    {
        "argv": ("config", "delete"),
        "operation": "config.delete",
        "transport": "remote",
        "why": "the board's configuration belongs to the host that owns the "
               "board; a process reaching it over the network has no reason "
               "to remove from it",
    },
    {
        # ``config edit`` opens the file in ``$EDITOR``; on a remote board
        # there is no such file to open, and the edit would land wherever
        # this process's config happens to live.
        "argv": ("config", "edit"),
        "operation": "config.edit",
        "transport": "remote",
        "why": "a remote board's configuration is not a file this process "
               "can edit",
    },
    {
        # ``history prune`` deletes the backups ``delete``'s tombstone story
        # depends on. A ``--keep 0`` leaves nothing to restore from, which is
        # erasure by another name and is refused everywhere for the same
        # reason. Narrower prunes (``--older-than``) still erase, so the
        # whole subcommand is refused: there is no pruning of the record of
        # what was done that this policy is willing to call safe.
        "argv": ("history", "prune"),
        "operation": "history.prune",
        "why": "prune removes the backups that are the only way back from a "
               "delete; --keep 0 leaves none",
    },
    {
        # ``history restore`` overwrites the live database from a backup. It
        # is the read side of the same story and is how a mistaken delete is
        # undone, so refusing it outright would refuse the recovery this
        # policy exists to keep available. Refused on a remote transport
        # only, on the same reasoning as the config entries: replacing a
        # board's database is the host's own act.
        "argv": ("history", "restore"),
        "operation": "history.restore",
        "transport": "remote",
        "why": "restoring a backup replaces the board's database; that is "
               "the board host's own act",
    },
    {
        # ``br doctor`` is DIAGNOSTICS by default -- measured on 0.7.1: a
        # bare ``br doctor`` and ``br doctor --json`` write nothing and exit
        # 1 when they find something ("findings present; --repair not
        # requested"). Only ``--repair``/``--repair-indexes`` (and the
        # ``undo``/``migrate-schema`` subcommands) write, and ``undo`` is
        # the way back from a repair. So this is a FLAG rule, like ``sync``:
        # refusing the subcommand would take away a remote caller's ability
        # to ask why its board is unhealthy, which is what leads to a bad
        # write in the first place.
        "argv": ("doctor",),
        "operation": "board.repair",
        "transport": "remote",
        # ``--fix`` is not listed: it is an alias of ``--repair`` and
        # :func:`normalized_for_policy` rewrites it before this tuple is
        # consulted. Listing both would be two places to forget one.
        "flags": ("--repair", "--repair-indexes"),
        "subcommands": ("undo", "migrate-schema"),
        "why": "doctor's repair modes rebuild the board's database from the "
               "JSONL; a process across a network has no claim on the host's "
               "recovery",
    },
    {
        # ``sync --import-only`` is what claunch itself runs to rebuild a
        # board from its tracked JSONL, and refusing it would refuse
        # :func:`create_board`'s own recovery. ``--rebuild`` is the same
        # import with the JSONL treated as authoritative -- it removes
        # database entries the JSONL does not have -- and that is the shape
        # worth refusing off-host. Refused by FLAG rather than by
        # subcommand, because the subcommand is legitimate.
        "argv": ("sync",),
        "operation": "board.sync-rebuild",
        "transport": "remote",
        # ``--apply`` belongs here with them: br's own help calls it "apply a
        # reviewed reconciliation or migration plan transactionally", and
        # ``--reconcile-additive`` / ``--migrate-source-repo-path`` are
        # read-only until it is given. The names are spelled out rather than
        # matched loosely on purpose -- see ``BR_ALIASES`` for the other
        # axis of the same problem.
        "flags": ("--import-only", "--rebuild", "--apply"),
        "why": "importing the JSONL over a remote board replaces entries the "
               "host's database has; that rebuild is the host's own act",
    },
)

#: Where a refused call was stopped, for the error text. Named in one place
#: so every refusal says the same thing and a reader (or a test) can match on
#: it without depending on how the caller phrased the request.
CALL_POLICY_SITE = "cli_beads.BOARD_CALL_POLICY, at the board call entry point"


#: Run-of-the-same-hole protection: br spells one command two ways.
#:
#: Three times now a refused command has walked past this policy under a
#: second spelling -- a leading global flag (``--json delete``), a bundled
#: short (``-vq delete``), and ``config unset`` for ``config delete``. Each
#: was found by someone trying it, which is not a way to keep a policy
#: closed. The first two are closed by normalizing the argv; this is the
#: third, and the reason it is a table rather than a second name on each
#: row: a per-row alias is exactly the shape that leaves the next alias out.
#:
#: Read from ``br <cmd> --help`` on 0.7.1, which writes an alias as
#: ``[alias: name]`` or, for a long flag, ``[alias: --name]``. A word alias
#: is rewritten to its canonical word; a long-flag alias is rewritten to its
#: canonical flag. Both are applied by :func:`normalized_for_policy` before
#: any rule is matched, so a rule never has to know an alias exists.
#:
#: Not folded into ``BR_GLOBAL_FLAGS``: those are dropped because they carry
#: no meaning for the policy, while these must be REWRITTEN -- dropping
#: ``unset`` would turn ``config unset k`` into ``config k``.
BR_ALIASES = {
    ("config", "unset"): ("config", "delete"),
}

#: Single flags br documents as an alias of another flag, rewritten in place.
BR_FLAG_ALIASES = {
    "--fix": "--repair",
}


def normalized_for_policy(words: Sequence[str]) -> Tuple[str, ...]:
    """``words`` with br's global options dropped and its aliases rewritten.

    Three passes, all positional rather than pattern-based:

    - **every** global option is dropped, not only the leading run. This is
      the eighth form of the same hole and the first one that is about
      POSITION rather than spelling: br parses its global options on either
      side of any word, so ``config --json set k v`` runs a ``config set``
      exactly as ``config set k v`` does. ``call_subcommand`` only strips a
      leading run, so it left ``('config', '--json', 'set')`` intact, no
      two-word prefix matched, and the rule never fired. Measured on br
      0.7.1: ``br config --json set k v`` exits 0 and writes the key.
    - the leading words are then checked against :data:`BR_ALIASES`, longest
      first, so a two-word alias is tried before a one-word one;
    - every remaining word is rewritten through :data:`BR_FLAG_ALIASES`,
      keeping a ``--flag=value`` tail intact.

    Dropping the options everywhere is safe because the policy matches on
    SUBCOMMAND words and options are never those. It is also the only
    reading that survives ``--db``/``--actor`` being value-taking: those are
    consumed with their value so a path is not mistaken for a word.

    ``--`` still ends the option scan: what follows it is positional to br,
    and a ``--status`` after it is a value rather than a global.
    """
    out = list(call_subcommand(words))
    # Drop any option that appears AFTER the first word too. ``call_subcommand``
    # already removed the leading run, so this walks what is left.
    if out:
        kept = [out[0]]
        i = 1
        while i < len(out):
            word = out[i]
            if word == "--":
                kept.extend(out[i:])
                break
            name = word.split("=", 1)[0]
            if name in BR_GLOBAL_VALUE_FLAGS:
                i += 1 if "=" in word else 2
                continue
            width = _short_value_width(word, BR_GLOBAL_VALUE_FLAGS)
            if width:
                i += width
                continue
            if name in BR_GLOBAL_FLAGS or word in BR_GLOBAL_SHORT_BOOLEANS:
                i += 1
                continue
            if (
                word.startswith("-") and not word.startswith("--")
                and len(word) > 1 and set(word[1:]) <= BR_GLOBAL_SHORT_LETTERS
            ):
                i += 1
                continue
            kept.append(word)
            i += 1
        out = kept
    for alias in sorted(BR_ALIASES, key=len, reverse=True):
        if tuple(out[: len(alias)]) == alias:
            rest = out[len(alias):]
            out = list(BR_ALIASES[alias]) + rest
            break
    rewritten = []
    for word in out:
        name, sep, value = word.partition("=")
        if name in BR_FLAG_ALIASES:
            word = BR_FLAG_ALIASES[name] + sep + value
        rewritten.append(word)
    return tuple(rewritten)


#: ``br``'s global options -- the ones it accepts BEFORE the subcommand.
#: Read from ``br --help`` on 0.7.1; the list is spelled out rather than
#: imported because there is nothing to import it from.
#:
#: This is not cosmetic. ``br --json delete <id>`` runs a delete: br parses
#: global options on either side of the subcommand, and ``plan`` appends the
#: caller's argv to its own ``br --db <path>`` base without reordering it. A
#: policy that matched only the first word would therefore let
#: ``claunch beads --json delete <id>`` through, which is the same shape of
#: hole as the two vocabularies above -- a rule that looks right and does not
#: bite on the path callers actually take.
#:
#: ``bd``'s globals are here too (claunch-nw6b1, read from ``bd --help`` on
#: 1.3.4). The two binaries coexist through the migration, and a global the
#: policy does not know reads as the SUBCOMMAND: measured on a scratch
#: board, ``bd --sandbox delete <id> --force`` deleted the issue for good
#: while this policy, missing ``--sandbox``, answered no reason to refuse.
#: A union is safe in the other direction: a bd-only global handed to br
#: is an unknown flag br refuses on its own.
BD_GLOBAL_FLAGS = (
    "--database", "--directory", "--dolt-auto-commit", "--mem-profile",
    "--cpu-profile", "--global", "--ignore-schema-skew", "--readonly",
    "--sandbox",
)
BR_GLOBAL_FLAGS = (
    "--db", "--actor", "--json", "--no-daemon", "--no-auto-flush",
    "--no-auto-import", "--allow-stale", "--lock-timeout", "--no-db",
    "--verbose", "--quiet", "--no-color", "--help", "--version",
) + BD_GLOBAL_FLAGS

#: The global options above that take a value in the NEXT word. Everything
#: else is a boolean. Spelled out separately because getting one wrong moves
#: the policy's reading of the argv by a word: treating ``--json`` as
#: value-taking would swallow ``delete`` as its value. ``-C`` is bd's short
#: ``--directory``; it is the one short global that takes a value.
BD_GLOBAL_VALUE_FLAGS = (
    "--database", "--directory", "-C", "--dolt-auto-commit", "--mem-profile",
)
BR_GLOBAL_VALUE_FLAGS = ("--db", "--actor", "--lock-timeout") + BD_GLOBAL_VALUE_FLAGS

#: Short forms of the boolean globals. Any BUNDLE of these is also a global
#: run of flags in br -- ``-vq``, ``-qvv``, ``-vqv`` all parse and all are
#: accepted before a subcommand. Measured: ``br -vq delete <id>`` exited 0
#: and left the issue a ``tombstone`` on a scratch board.
BR_GLOBAL_SHORT_BOOLEANS = ("-q", "-v", "-h", "-V")

#: The letters a bundled short global may be made of -- ``-vq`` is
#: ``-v -q``, so a bundle is any word of two or more of these. Kept as a set
#: rather than checking ``set(word[1:]) == {word[1]}``: that only caught a
#: flag repeated (``-vv``) and let mixed bundles through, which is how
#: ``claunch beads -vq delete <id>`` deleted an issue while the policy
#: reported no reason to refuse it.
BR_GLOBAL_SHORT_LETTERS = frozenset("qvhV")


def _short_value_width(word: str, value_options) -> int:
    """How many words a SHORT option word carrying a value option consumes.

    ``0`` when ``word`` is not one. The scans already read ``-C <dir>`` and
    ``-C=<dir>``; both split on the option's NAME. bd's parser (cobra/pflag)
    takes two more spellings, measured on bd 1.3.4 against a missing dir
    (both answer ``cannot use -C directory "/nonexistent"``):

    - attached: ``-C/nonexistent`` -- the value is the rest of the word;
    - bundled: ``-qC/nonexistent``, ``-vqC/nonexistent`` -- boolean short
      flags first, the value option last, its value attached or (``-qC``)
      in the next word.

    Neither has a name the scans knew, so the word read as the subcommand
    and ``claunch beads -C<dir> delete <id> --force`` passed the policy
    (review of claunch-nw6b1 @ 94182def2). Attached, the word consumes only
    itself; a bundle ending on the value option consumes the next word too.
    """
    if len(word) < 2 or word[0] != "-" or word[1] == "-":
        return 0
    letters = word[1:]
    for i, letter in enumerate(letters):
        if "-" + letter in value_options:
            if i == 0 and len(letters) == 1:
                return 0  # plain ``-C``: the name-based reading already has it
            return 1 if letters[i + 1:] else 2
        if letter not in BR_GLOBAL_SHORT_LETTERS:
            return 0
    return 0


def call_subcommand(args: Sequence[str]) -> Tuple[str, ...]:
    """``args`` with its leading global options removed.

    The policy matches on a subcommand, and a subcommand is not always the
    first word: ``br --json delete x`` and ``br delete x`` are the same
    command. Both spellings occur -- a person typing ``claunch beads --json
    delete <id>``, and a later argv normalizer -- so the reading has to
    start where br starts reading.

    Options are dropped only while they LEAD. Once a word that is not a
    global option appears, that word is the subcommand and everything from
    it on is returned untouched: a later ``--json`` belongs to the
    subcommand and is not this function's business.

    ``--`` ends the options explicitly, as it does everywhere; what follows
    it is the subcommand.
    """
    words = list(args or ())
    i = 0
    while i < len(words):
        word = words[i]
        if word == "--":
            return tuple(words[i + 1:])
        # --opt=value carries its value inline, so it consumes one word.
        name = word.split("=", 1)[0]
        if name in BR_GLOBAL_VALUE_FLAGS:
            i += 2 if "=" not in word else 1
            continue
        width = _short_value_width(word, BR_GLOBAL_VALUE_FLAGS)
        if width:
            i += width
            continue
        if name in BR_GLOBAL_FLAGS:
            i += 1
            continue
        if word in BR_GLOBAL_SHORT_BOOLEANS:
            i += 1
            continue
        # A bundle of short booleans: ``-vv``, ``-vq``, ``-qvv``, ``-vqv``.
        # br accepts any run of these letters before a subcommand, so the
        # test is on the letter SET, not on a repeated letter. The narrower
        # test (every letter equal to the first) let mixed bundles through
        # while still dropping ``-vv``, and ``br -vq delete`` deletes.
        if (
            word.startswith("-") and not word.startswith("--")
            and len(word) > 1 and set(word[1:]) <= BR_GLOBAL_SHORT_LETTERS
        ):
            i += 1
            continue
        break
    return tuple(words[i:])


def call_policy_reason(args: Sequence[str],
                       transport: str = "local") -> Optional[str]:
    """Why :data:`BOARD_CALL_POLICY` refuses this argv, or ``None`` to allow it.

    ``args`` is the argv after ``br --db <path> [--actor <who>]`` — the list
    :func:`plan` composes the invocations from. The comparison is on
    :func:`call_subcommand`, not on ``args`` directly, so a global option in
    front of the subcommand cannot walk a refused command past the table.
    The refusal is raised through :func:`call_policy_refusal`, so the message
    a caller sees and the message a test matches are the same one.

    ``transport`` is the side the call would be made from, defaulting to
    ``"local"`` -- the safe default here is the OPPOSITE of the one
    :func:`_transport_of` enforces for a backend, and the difference is
    deliberate. A caller that does not know its transport is a shell in a
    checkout the person is standing in, so ``local`` lets its ``config set``
    through, exactly as ``claunch beads config set`` has always worked. A
    backend that does not say is a different case: nothing in this codebase
    builds a remote backend yet, and the one that will is the one whose
    omission must fail closed (see ``_transport_of``).

    An entry with no ``transport`` key is refused everywhere. An entry that
    names one is refused only on that side.

    An entry with a ``flags`` key fires only when one of those options is
    present after the subcommand. ``("sync",)`` alone would refuse the
    import claunch itself runs to rebuild a board; ``("sync",)`` plus
    ``flags: ("--rebuild",)`` refuses the variant that removes entries. A
    flag is matched as a word or as ``--flag=value``, the two spellings br
    accepts for one.
    """
    words = normalized_for_policy(args)
    for rule in BOARD_CALL_POLICY:
        head = rule["argv"]
        if not head or words[: len(head)] != head:
            continue
        side = rule.get("transport")
        if side is not None and side != transport:
            continue
        # ``flags`` and ``subcommands`` are alternatives, not conditions that
        # must all hold: an entry narrowed by both fires when EITHER shape is
        # present. ``doctor`` is the case -- ``--repair`` is a flag on the
        # bare command and ``undo`` is a subcommand of it, and each alone is
        # the write this entry refuses.
        narrowed = False
        rest = words[len(head):]
        wanted = rule.get("flags")
        if wanted:
            names = {w.split("=", 1)[0] for w in rest}
            if names.intersection(wanted):
                narrowed = True
            elif not rule.get("subcommands"):
                continue
        subcommands = rule.get("subcommands")
        if subcommands and not narrowed:
            # Only the FIRST word after the prefix can be the subcommand of
            # the command just matched -- but br takes global options there
            # too (``br doctor --json undo`` runs undo), so the same
            # normalization the outer match used is applied again to the
            # rest. Matching anywhere would refuse ``doctor explain undo``,
            # a read that merely names a subcommand; that is why this is
            # separate from ``flags``.
            inner = call_subcommand(rest)
            if not (inner and inner[0] in subcommands):
                continue
        return str(rule["why"])
    return None


def call_policy_operation_reason(operation: str) -> Optional[str]:
    """Why :data:`BOARD_CALL_POLICY` refuses this tracker operation, or
    ``None``.

    The other half of the same table, and the half a remote backend needs:
    a ``bd serve`` caller names what it is about to do (``issues.sweep``),
    not an argv. :func:`exposed_capabilities` already reads this column to
    decide what this daemon will advertise; this makes the same column bind
    the call itself, so "the operation column is required" is a claim code
    enforces rather than a comment.

    Read by :func:`exposed_capabilities` for the advertisement and available
    to a backend's guard. It is deliberately written over the same entries:
    a rule that is refused by argv and advertised as a capability is exactly
    the inconsistency the two columns exist to prevent.
    """
    for rule in BOARD_CALL_POLICY:
        if rule["operation"] and rule["operation"] == operation:
            return str(rule["why"])
    return None


def call_policy_refusal(reason: str) -> BeadsError:
    """The error a refused call raises: what was refused, why, and where.

    All three go in one message on purpose. "Refused" alone leaves the caller
    guessing whether the board was unreachable, the command misspelled or the
    policy at fault; the site is there so whoever reads the log can find the
    one place this decision is made instead of hunting each entry point.
    """
    return BeadsError(
        f"refused by the board call policy: {reason} "
        f"(stopped at {CALL_POLICY_SITE})"
    )


def check_call_policy(args: Sequence[str],
                      transport: str = "local") -> None:
    """Refuse ``args`` in place if :data:`BOARD_CALL_POLICY` names it.

    The shell path's half of the check. It runs before anything is resolved
    or run, so a refused command forks no ``br`` at all — which is also what
    makes it measurable: a test can count runner calls and see zero. The
    shell always passes the default ``local``: it is a person's own checkout.
    """
    reason = call_policy_reason(args, transport)
    if reason is not None:
        raise call_policy_refusal(reason)

#: What a policy file this module creates opens with, so the reader of a
#: repository that suddenly carries one knows who wrote it and why.
POLICY_HEADER = (
    "# br project policy. claunch declares the statuses its workflows use\n"
    "# beyond br's built-in ones, so a '--status' filter naming one is\n"
    "# accepted even while no issue is in it (br 0.7+). Anything else here is\n"
    "# yours; claunch only ever adds to workflow.statuses.\n"
)


def policy_text(current: Optional[str]) -> Optional[str]:
    """``policy.yaml`` with :data:`CUSTOM_STATUSES` declared, or ``None``.

    ``current`` is the file's text, ``None`` when there is no file. ``None``
    back means leave the file as it is: either every custom status is already
    declared, or the file is not a policy this can extend without guessing
    (malformed YAML, a top level or a ``workflow`` that is not a mapping, a
    ``statuses`` that is not a list). ``br`` refuses such a file itself, with
    its own words, and rewriting someone's broken file into a working one of
    our own is not this function's call.

    A file with no ``workflow`` key keeps its text byte for byte and gets the
    block appended. Otherwise the document is re-emitted — which keeps every
    key and value but not the comments, a cost paid only when the file
    already had a ``workflow`` section missing one of these statuses.
    """
    wanted = list(CUSTOM_STATUSES)
    block = yaml.safe_dump(
        {"workflow": {"statuses": wanted}}, sort_keys=False,
        default_flow_style=False,
    )
    if current is None or not current.strip():
        return POLICY_HEADER + block
    try:
        doc = yaml.safe_load(current)
    except yaml.YAMLError:
        return None
    if doc is None:
        doc = {}
    if not isinstance(doc, dict):
        return None
    if "workflow" not in doc:
        return current + ("" if current.endswith("\n") else "\n") + block
    workflow = doc["workflow"]
    if workflow is None:
        workflow = doc["workflow"] = {}
    if not isinstance(workflow, dict):
        return None
    declared = workflow.get("statuses")
    if declared is None:
        declared = []
    if not isinstance(declared, list):
        return None
    missing = [s for s in wanted if s not in declared]
    if not missing:
        return None
    workflow["statuses"] = declared + missing
    return POLICY_HEADER + yaml.safe_dump(
        doc, sort_keys=False, default_flow_style=False, allow_unicode=True
    )


def ensure_policy(beads_dir: Path) -> bool:
    """Declare :data:`CUSTOM_STATUSES` in ``beads_dir``'s ``policy.yaml``.

    Answers whether the file was written. A missing ``beads_dir`` is left
    missing — a board that is not there yet gets its policy when it is
    created (:func:`create_board`). The write is atomic, so a ``br``
    reading the file while two writers race sees one whole document.
    """
    if not beads_dir.is_dir():
        return False
    target = beads_dir / POLICY_NAME
    try:
        current = target.read_text(encoding="utf-8") if target.is_file() else None
    except OSError:
        return False
    text = policy_text(current)
    if text is None:
        return False
    with atomic.scratch(target) as tmp:
        tmp.write_text(text, encoding="utf-8")
        atomic.replace(tmp, target)
    return True


def status_values(args: List[str]) -> List[str]:
    """Every value given to ``--status``/``-s`` in ``args``, in order.

    The spellings read are the ones clap accepts as a token of their own:
    ``--status V``, ``--status=V``, ``-s V``, ``-sV`` (and ``-s=V``). A
    bundled short group such as ``-as V`` is not read — telling a bundle
    from a word needs ``br``'s per-subcommand flag table, and a filter that
    goes unchecked is a smaller cost than a valid call refused. Parsing
    stops at a bare ``--``, after which everything is a positional.
    """
    values: List[str] = []
    i = 0
    while i < len(args):
        token = args[i]
        if token == "--":
            break
        if token in ("--status", "-s"):
            if i + 1 < len(args):
                values.append(args[i + 1])
            i += 2
            continue
        if token.startswith("--status="):
            values.append(token[len("--status=") :])
        elif token.startswith("-s") and not token.startswith("--") and len(token) > 2:
            values.append(token[2:].lstrip("="))
        i += 1
    return values


def check_statuses(args: List[str]) -> None:
    """Refuse a ``--status`` value that is not one of :data:`STATUSES`.

    Raises :class:`BeadsError`, which the command surfaces as exit 2. A
    value carrying a comma or a space gets the extra line, because that is
    the shape the workflows kept writing and the one whose silent answer
    cost the most: several statuses are a repeated flag, not a list.
    """
    for value in status_values(args):
        if value in STATUSES:
            continue
        hint = ""
        if "," in value or " " in value:
            hint = (
                " — several statuses are a repeated flag, not a list: "
                "'--status open --status in_progress'"
            )
        raise BeadsError(
            f"unknown status {value!r}{hint}; "
            f"valid: {', '.join(STATUSES)}"
        )


#: Options whose value is free text — a description, a title, a close
#: reason, a comment body. What they carry is written by a person or an
#: agent, so it may begin with ``-``, and ``br``'s parser reads a value that
#: begins with ``-`` as another option: a description that opens with a
#: YAML front matter fence (``---``) is refused with ``unexpected
#: argument '---...' found`` before anything is written. That is how
#: every issue the daemon minted in a registered workspace failed: the
#: workspace front matter opens with that fence
#: (:mod:`claude_launcher.beads_meta`), and the create never ran.
#: :func:`bind_text_values` binds those values to their option with ``=``,
#: the one spelling clap reads as a value whatever it starts with.
#:
#: Every spelling of each option is listed, aliases and short forms
#: included, because the pair is recognised by an exact match. Read against
#: **br 0.2.14** and again against **br 0.7.1** (``br create|update|close|
#: comments add --help``), which added the text options from
#: ``--prerequisites`` on and ``comments add -m``. An option missing from
#: this tuple is not broken — it only keeps the behaviour it had, which is a
#: refusal when its value begins with ``-``.
TEXT_OPTIONS = (
    "--description", "-d", "--body",
    "--title",
    "--design",
    "--acceptance-criteria", "--acceptance",
    "--notes",
    "--reason", "-r",
    "--bypass-reason",
    "--message", "-m",
    "--prerequisites",
    "--add-acceptance", "--check-acceptance", "--uncheck-acceptance",
    "--append-notes",
    "--transition-comment",
)


def bind_text_values(args: List[str]) -> List[str]:
    """``args`` with each free-text option value bound to its option by ``=``.

    Only a value that begins with ``-`` is bound, so an ordinary call keeps
    the argument list it always had and a failing ``br`` command still reads
    the way it was written. Parsing stops at a bare ``--``: everything after
    it is a positional and none of it is an option's value.

    What this does not reach: a *positional* that begins with ``-`` — a
    comment body whose first line is a markdown list item, as
    ``comments add <id> "- branch: x"``. There is no ``=`` to bind a
    positional with. :func:`flag_text_positionals` handles that case
    separately, by moving the text onto the flag ``br`` offers for it.
    """
    bound: List[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            bound.extend(args[index:])
            break
        if (
            token in TEXT_OPTIONS
            and index + 1 < len(args)
            and args[index + 1].startswith("-")
        ):
            bound.append(f"{token}={args[index + 1]}")
            index += 2
            continue
        bound.append(token)
        index += 1
    return bound


#: The options ``br`` carries on every subcommand. They are split by whether
#: they consume the token after them, because that is the only thing
#: :func:`_positional_slots` needs from them: an option that takes a value
#: hides the token behind it, and reading that token as a positional is how
#: a scan goes wrong. Read against **br 0.2.14**; unchanged in **br 0.7.1**.
#: ``bd``'s globals (1.3.4) are added for the same reason as in
#: :data:`BR_GLOBAL_FLAGS`: an unknown value-taking global would leave its
#: value to be read as a positional.
GLOBAL_VALUE_OPTIONS = ("--db", "--actor", "--lock-timeout") + BD_GLOBAL_VALUE_FLAGS
GLOBAL_FLAGS = (
    "--json", "--no-daemon", "--no-auto-flush", "--no-auto-import",
    "--allow-stale", "--no-db", "--verbose", "-v", "--quiet", "-q",
    "--no-color", "--help", "-h",
) + tuple(f for f in BD_GLOBAL_FLAGS if f not in BD_GLOBAL_VALUE_FLAGS)

#: The same split for ``br create`` (``br create --help``, br 0.2.14; the
#: options from ``--description-file`` on are br 0.7.1's).
CREATE_VALUE_OPTIONS = GLOBAL_VALUE_OPTIONS + (
    "--title",
    "--type", "-t",
    "--slug",
    "--priority", "-p",
    "--description", "-d", "--body",
    "--assignee", "-a",
    "--owner",
    "--labels", "-l",
    "--parent",
    "--deps",
    "--estimate", "-e",
    "--due",
    "--defer",
    "--external-ref",
    "--status", "-s",
    "--file", "-f",
    "--description-file",
    "--acceptance-criteria",
    "--prerequisites",
    "--agent-context",
    "--agent-name", "--harness", "--model",
)
CREATE_FLAGS = GLOBAL_FLAGS + ("--ephemeral", "--dry-run", "--silent")

#: And for ``br comments add`` (``br comments add --help``, br 0.2.14;
#: ``-m`` is br 0.7.1's short form of ``--message``). A missing ``-m`` was
#: not a refusal but a corruption: ``comments add <id> -m hello`` read
#: ``-m`` as the first word of a positional body and was rewritten to
#: ``--message=-m hello``.
COMMENTS_ADD_VALUE_OPTIONS = GLOBAL_VALUE_OPTIONS + (
    "--file", "-f",
    "--author",
    "--message", "-m",
)
COMMENTS_ADD_FLAGS = GLOBAL_FLAGS


def _positional_slots(
    args: List[str], value_options, flags
) -> Optional[List[int]]:
    """Indices in ``args`` that ``br`` would read as positional arguments.

    ``None`` means the question cannot be answered here: a bare ``--`` was
    found, after which everything is a positional and the call already
    reaches ``br`` intact.

    A token that begins with ``-`` and is in neither table is counted as a
    positional, because that is exactly the case being looked for — ``br``'s
    parser would read it as an option and refuse the command. The cost of
    the tables being incomplete is therefore a real option counted as a
    positional, and :func:`flag_text_positionals` guards against acting on
    that by refusing to transform a call whose slots do not have the shape
    the subcommand declares.
    """
    slots: List[int] = []
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            return None
        if token.startswith("-") and token != "-":
            name = token.split("=", 1)[0]
            if name in value_options:
                index += 1 if "=" in token else 2
                continue
            if name in flags:
                index += 1
                continue
        slots.append(index)
        index += 1
    return slots


def flag_text_positionals(args: List[str]) -> List[str]:
    """``args`` with positional free text moved onto the flag ``br`` offers.

    Two subcommands take their free text as a positional argument, and a
    positional that begins with ``-`` is read by ``br``'s parser as an
    option and refuses the command: ``create "-로 시작하는 제목"`` and
    ``comments add <id> "- branch: x"``. The second is an ordinary input in
    this repository, because the workflows ask for evidence bundles written
    as lines of ``(axis, tree, value)`` and such a line opens with ``-``.

    ``br`` 0.2.14 offers a flag for both — ``create --title`` and
    ``comments add --message`` — and a flag's value is bound with ``=``,
    which clap reads as a value whatever it starts with. So the text is
    moved there. Both flags are already in :data:`TEXT_OPTIONS`, and the
    positional and its flag are mutually exclusive in ``br``, so the
    positional is removed rather than kept alongside.

    Only a call whose slots have the shape the subcommand declares is
    transformed — one title for ``create``, an id followed by a contiguous
    run of text for ``comments add`` — and only when one of those text
    slots begins with ``-``. Anything else is handed on unchanged and gets
    whatever ``br`` makes of it, which for the failing shapes is the same
    refusal as before with ``br``'s own message in front of the caller.
    That is the deliberate fallback for an option this module's tables do
    not know: an unknown option lands in a slot, the shape stops matching,
    and nothing is rewritten.

    Text in several positionals is joined with one space, which is what
    ``br`` itself does with them (``comments add <id> "alpha" "beta"``
    stores ``"alpha beta"``).
    """
    if args[:1] == ["create"]:
        head, flag = 1, "--title"
        value_options, flags = CREATE_VALUE_OPTIONS, CREATE_FLAGS
        id_first = False
    elif args[:2] == ["comments", "add"]:
        head, flag = 2, "--message"
        value_options, flags = COMMENTS_ADD_VALUE_OPTIONS, COMMENTS_ADD_FLAGS
        id_first = True
    else:
        return args

    rest = args[head:]
    # The text is already somewhere else: on its own flag, or in a file.
    for token in rest:
        if token.split("=", 1)[0] in (flag, "--file", "-f"):
            return args

    slots = _positional_slots(rest, value_options, flags)
    if slots is None:
        return args
    if id_first:
        # The issue id is the first positional and is never the text.
        if not slots or rest[slots[0]].startswith("-"):
            return args
        text_slots = slots[1:]
    else:
        # ``create`` declares one positional. More means a token was read
        # as a positional that is not one.
        if len(slots) != 1:
            return args
        text_slots = slots
    if not text_slots:
        return args
    if not any(rest[i].startswith("-") for i in text_slots):
        return args
    if text_slots != list(range(text_slots[0], text_slots[-1] + 1)):
        return args

    joined = " ".join(rest[i] for i in text_slots)
    moved = (
        rest[: text_slots[0]]
        + [f"{flag}={joined}"]
        + rest[text_slots[-1] + 1 :]
    )
    return args[:head] + moved


def repo_root(cwd: Optional[str] = None) -> Optional[Path]:
    """The directory that owns the board for ``cwd``, or ``None``.

    Git first: ``--git-common-dir`` is the one answer that is the same from
    the main checkout and from every worktree cut from it, which is exactly
    the property a single board needs. The registered workspaces are the
    fallback for a directory git does not claim — ``workspaces.owning`` was
    written for the same containment question.
    """
    here = cwd or os.getcwd()
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=here, capture_output=True, text=True, check=False,
            encoding="utf-8", errors="replace",
        )
    except OSError:
        proc = None
    if proc is not None and proc.returncode == 0 and proc.stdout.strip():
        return Path(proc.stdout.strip()).parent
    owner = workspaces.owning(here)
    if owner is not None:
        return Path(owner.path)
    return None


def resolve(cwd: Optional[str] = None) -> Optional[beads_db.BoardRef]:
    """The board a directory files its issues on, or ``None``.

    Three rules, in this order:

    1. **The registered workspace the directory lives in.** Its board is
       ``<workspace>/.beads/beads.db`` unless ``beads.boards.<name>`` says
       otherwise (:mod:`claude_launcher.beads_db`). This is first, and not
       git, because a workspace registered *inside* another checkout
       (``design-projection`` under ``gds5``) is a separate body of work with
       a board of its own; asking git would hand both of them the outer
       repository's board. A worktree answers the same way it did before —
       ``workspaces.owning`` resolves ``<repo>/.claude/worktrees/<name>`` to
       the repository that was registered.
    2. **A git repository that already holds a board.** A checkout nobody
       registered keeps the board it has rather than having its issues filed
       somewhere else.
    3. **:data:`claude_launcher.beads_db.DEFAULT_BOARD`, for a directory
       inside its root.** It is the board the daemon was already using,
       pinned at startup
       (:func:`claude_launcher.beads_db.ensure_default`), so a directory in
       that tree that rules 1 and 2 do not claim keeps filing where it has
       been filing and nothing that was filed before has moved.

       The containment test is what keeps the rule from reaching further
       than that. Without it every directory on the machine with no board of
       its own — a scratch directory, a checkout of an unrelated project,
       a test's temporary tree — would file its issues into this one board.
       Refusing those is the answer they got before boards were per
       workspace, and it is the answer they get now.

    ``None`` means no rule matched: the caller is standing somewhere no
    board can be derived from. Registering the directory as a workspace is
    what gives it one.
    """
    here = cwd or os.getcwd()
    owner = workspaces.owning(here)
    if owner is not None:
        return beads_db.workspace_ref(owner)
    root = repo_root(here)
    if root is not None:
        beads_dir = root / BEADS_DIR
        if (beads_dir / DB_NAME).is_file() or (beads_dir / JSONL_NAME).is_file():
            return beads_db.plain_ref(root)
    fallback = beads_db.default_ref(root)
    if fallback is not None and beads_db.within(here, fallback.root):
        return fallback
    return None


#: What ``br init`` will and will not do, measured against **br 0.2.14**, and
#: the reason creating a board is a step of its own rather than another argv
#: in :func:`plan`:
#:
#: * ``init`` **ignores** ``--db``. It always writes
#:   ``<cwd>/.beads/beads.db``, whatever path the option names.
#: * ``init`` refuses when ``<cwd>/.beads/beads.db`` already **exists**
#:   ("Already initialized"). A ``.beads/`` directory without the database —
#:   a fresh clone carrying only the tracked ``issues.jsonl`` — is fine,
#:   which is what keeps the rebuild path in :func:`plan` working.
#: * every other subcommand honours ``--db`` for any filename, but still
#:   needs a ``.beads/`` directory discoverable from ``<cwd>``: without one
#:   it answers ``NOT_INITIALIZED`` whatever ``--db`` says.
#:
#: So a board's root always holds a ``.beads/``, and what the setting moves
#: is which database file is read. Creating a board that is set to another
#: path therefore runs ``init`` where ``br`` will accept it and then moves
#: the file ``br`` wrote onto the path the board is set to.
class InitPlan(NamedTuple):
    """How to bring one board's database into being — pure, so a test can
    read it without a filesystem."""

    #: The ``br init`` to run, and the directory to run it in.
    argv: List[str]
    cwd: str
    #: The file ``br`` will have written, to be moved onto the board's own
    #: path. ``None`` when ``br`` already writes it where the board is.
    move_from: Optional[str]
    #: A directory made only to hold that ``init``, to remove afterwards.
    discard: Optional[str]


#: The directory an ``init`` is staged in when ``br`` would refuse to run it
#: in the board's own root. Inside the root, so the move onto the board's
#: path stays on one volume.
STAGING_DIR = ".claunch-board-init"

#: The files that belong to a database and move with it. SQLite's own three
#: first: a database moved without them loses whatever the write-ahead log
#: still holds. Then br 0.7's engine (frankensqlite): the WAL's durability
#: certificates and the multi-process namespace pair are written beside the
#: database from its first open, and the migration bookkeeping beside that.
#: A move that left those behind would leave orphans next to where ``br
#: init`` ran — in the board's own ``.beads/`` when the path is set elsewhere.
DB_SIDECARS = (
    "-wal", "-shm", "-journal",
    "-wal-cert", "-wal-cert-head",
    "-fsqlite-ns-gate", "-fsqlite-ns-use",
    ".fsqlite-migration-state",
)

#: ``.gitignore`` lines a board's ``.beads/`` needs for what br 0.7 writes
#: there, each with the reason a reader will look for. A board made before
#: br 0.7 carries the ``.gitignore`` its ``br init`` wrote then, which covers
#: SQLite's sidecars and none of these, so every one of them shows up as
#: untracked in ``git status`` — where committing them is one ``git add .``
#: away. The first five are what br 0.7.1's own ``init`` writes; the last is
#: the directory br leaves when it sets aside a shared-memory index another
#: SQLite reader initialised (``.br-wal-index-*/``), which it does not list.
GITIGNORE_LINES = (
    ("*.db-wal*", "WAL plus the engine's -wal-cert / -wal-cert-head"),
    ("*-fsqlite-ns-gate", "engine multi-process namespace sidecars"),
    ("*-fsqlite-ns-use", None),
    ("*.vacuum-wal-cert*", None),
    ("*.fsqlite-migration-state", "engine-upgrade bookkeeping"),
    (".write-waiters.lock/", "br's write-lock queue"),
    (".br-wal-index-*/", "WAL indexes br quarantined"),
)
GITIGNORE_NAME = ".gitignore"


def gitignore_text(current: Optional[str]) -> Optional[str]:
    """``current`` with :data:`GITIGNORE_LINES` appended, or ``None``.

    ``None`` when every pattern is already a line of its own. Nothing is
    reordered or removed — only a block of the missing lines is added at
    the end, under one comment saying where they come from.
    """
    present = {
        line.strip() for line in (current or "").splitlines() if line.strip()
    }
    missing = [(p, why) for p, why in GITIGNORE_LINES if p not in present]
    if not missing:
        return None
    out = [] if not current else [current.rstrip("\n"), ""]
    out.append("# br 0.7+ (frankensqlite) files — added by claunch beads init")
    for pattern, why in missing:
        if why:
            out.append(f"# {why}")
        out.append(pattern)
    return "\n".join(out) + "\n"


def ensure_gitignore(beads_dir: Path) -> bool:
    """Add :data:`GITIGNORE_LINES` to ``beads_dir``'s ``.gitignore``.

    Answers whether the file was written; a missing ``beads_dir`` is left
    alone. Unlike the policy this is not done on every command: it is a
    file the repository tracks, so it changes only when someone asks for the
    board to be set up (``claunch beads init``, the Settings page's button).
    """
    if not beads_dir.is_dir():
        return False
    target = beads_dir / GITIGNORE_NAME
    try:
        current = target.read_text(encoding="utf-8") if target.is_file() else None
    except OSError:
        return False
    text = gitignore_text(current)
    if text is None:
        return False
    with atomic.scratch(target) as tmp:
        tmp.write_text(text, encoding="utf-8")
        atomic.replace(tmp, target)
    return True


def init_plan(
    ref: beads_db.BoardRef, *, default_db_exists: bool,
    prefix: Optional[str] = None,
) -> InitPlan:
    """The steps that create ``ref``'s database. See the note above.

    ``default_db_exists`` is whether ``<root>/.beads/beads.db`` is already a
    file — the one state ``br init`` refuses, and the only reason this needs
    a staging directory. ``prefix`` is the issue prefix to mint under; left
    out, it is the board's own name.
    """
    argv = [BINARY, "init", "--prefix", prefix or beads_db.prefix_for(ref.name)]
    root = Path(ref.root)
    written = root / BEADS_DIR / DB_NAME
    if not default_db_exists:
        return InitPlan(
            argv=argv,
            cwd=str(root),
            move_from=None if beads_db.same_path(str(written), ref.db) else str(written),
            discard=None,
        )
    staging = root / STAGING_DIR
    return InitPlan(
        argv=argv,
        cwd=str(staging),
        move_from=str(staging / BEADS_DIR / DB_NAME),
        discard=str(staging),
    )


def move_db(src: str, dst: str) -> None:
    """Move a database and its SQLite sidecars onto ``dst``."""
    shutil.move(src, dst)
    for suffix in DB_SIDECARS:
        beside = Path(src + suffix)
        if beside.is_file():
            shutil.move(str(beside), dst + suffix)


def _subprocess_runner(argv: List[str], cwd: str):
    """:func:`create_board`'s runner for the command line — the daemon hands
    in its own so the board is created through the same code path."""
    # br writes UTF-8; the locale codec (cp949 here) would kill the reader
    # thread on the first Korean byte and hand back partial output
    # (claunch-gds6-subprocess-decode-cp949-ja5ih).
    proc = subprocess.run(
        argv, cwd=cwd, check=False, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    return proc.returncode, proc.stdout, proc.stderr


def create_board(
    ref: beads_db.BoardRef, runner, *, prefix: Optional[str] = None
) -> None:
    """Create ``ref``'s database. ``runner(argv, cwd)`` -> ``(code, out, err)``.

    The filesystem half of :func:`init_plan`: make the directories ``br``
    and the board need, run the ``init``, move the file into place, and drop
    the staging directory. A non-zero exit raises :class:`BeadsError` with
    ``br``'s own words and nothing is moved.
    """
    Path(ref.root).mkdir(parents=True, exist_ok=True)
    Path(ref.db).parent.mkdir(parents=True, exist_ok=True)
    plan_ = init_plan(
        ref, default_db_exists=(Path(ref.root) / BEADS_DIR / DB_NAME).is_file(),
        prefix=prefix,
    )
    if plan_.discard:
        Path(plan_.cwd).mkdir(parents=True, exist_ok=True)
    try:
        code, out, err = runner(plan_.argv, plan_.cwd)
        if code != 0:
            raise BeadsError(
                f"creating the board {ref.name} at {ref.db} failed: "
                f"{(err or out or '').strip()}"
            )
        if plan_.move_from:
            move_db(plan_.move_from, ref.db)
    finally:
        if plan_.discard:
            shutil.rmtree(plan_.discard, ignore_errors=True)
    # A board this tool made answers its own workflows' status filters from
    # its first command: see CUSTOM_STATUSES.
    ensure_policy(Path(ref.root) / BEADS_DIR)


#: What :func:`policy_state` answers for a board's ``policy.yaml``.
POLICY_DECLARED = "declared"
POLICY_MISSING = "missing"
POLICY_UNREADABLE = "unreadable"


def policy_state(beads_dir: Path) -> str:
    """Whether ``beads_dir``'s policy declares :data:`CUSTOM_STATUSES`.

    :data:`POLICY_DECLARED` when it does; :data:`POLICY_MISSING` when
    :func:`ensure_policy` would write it (no file, or a file without them);
    :data:`POLICY_UNREADABLE` for a file this module leaves alone — one that
    cannot be read or that :func:`policy_text` will not extend. ``br`` refuses
    the last kind with its own words, so the page says so rather than offer a
    button that would do nothing.
    """
    target = beads_dir / POLICY_NAME
    try:
        current = target.read_text(encoding="utf-8") if target.is_file() else None
    except OSError:
        return POLICY_UNREADABLE
    if policy_text(current) is not None:
        return POLICY_MISSING
    # policy_text leaves both a complete file and one it cannot extend alone;
    # only the first declares anything.
    try:
        doc = yaml.safe_load(current or "")
    except yaml.YAMLError:
        return POLICY_UNREADABLE
    workflow = doc.get("workflow") if isinstance(doc, dict) else None
    statuses = workflow.get("statuses") if isinstance(workflow, dict) else None
    if isinstance(statuses, list) and all(s in statuses for s in CUSTOM_STATUSES):
        return POLICY_DECLARED
    return POLICY_UNREADABLE


def gitignore_complete(beads_dir: Path) -> bool:
    """Whether ``beads_dir``'s ``.gitignore`` has every :data:`GITIGNORE_LINES`."""
    target = beads_dir / GITIGNORE_NAME
    try:
        current = target.read_text(encoding="utf-8") if target.is_file() else None
    except OSError:
        return False
    return gitignore_text(current) is None


def setup_state(ref: beads_db.BoardRef) -> dict:
    """How much of :func:`init_board` ``ref``'s board already has.

    ``database`` is whether the file is there, ``policy`` a
    :func:`policy_state` value, ``gitignore`` whether the ``.gitignore``
    lines are all present. ``complete`` is true when there is nothing left
    for ``claunch beads init --workspace`` (or the Settings page's button) to
    do — an unreadable policy counts as nothing to do, since neither will
    touch it.
    """
    beads_dir = Path(ref.root) / BEADS_DIR
    state = {
        "database": ref.exists(),
        "policy": policy_state(beads_dir),
        "gitignore": gitignore_complete(beads_dir),
    }
    state["complete"] = bool(
        state["database"] and state["gitignore"]
        and state["policy"] != POLICY_MISSING
    )
    return state


def init_board(ref: beads_db.BoardRef, runner) -> dict:
    """Set ``ref``'s board up in full; what changed comes back.

    ``claunch beads init --workspace <name>`` and the Settings page's button
    both land here, so a board set up either way is the same board:

    1. the database, made with ``br init`` (:func:`create_board`) when the file
       is not there. A checkout that carries ``issues.jsonl`` without a
       database — a fresh clone — is rebuilt from it rather than started
       empty, under the prefix its ids already carry (:func:`issue_prefix`),
       the same rebuild :func:`plan` runs;
    2. the ``policy.yaml`` declaring :data:`CUSTOM_STATUSES`
       (:func:`ensure_policy`);
    3. the ``.gitignore`` lines for br 0.7's files (:func:`ensure_gitignore`).

    Each step is skipped when its part is already there, so running it on a
    set-up board changes nothing — this is not a reset, and an existing
    database is never touched. The answer has ``created`` (the database was
    made now), ``imported`` (and filled from the JSONL), ``prefix`` (the one
    ``br init`` was given, ``None`` when it did not run), ``policy`` and
    ``gitignore`` (that file was written now), and ``state``, the
    :func:`setup_state` after.
    """
    root = Path(ref.root)
    beads_dir = root / BEADS_DIR
    before = setup_state(ref)
    imported = False
    prefix = None
    if not before["database"]:
        if (beads_dir / JSONL_NAME).is_file():
            prefix = issue_prefix(beads_dir, root)
            create_board(ref, runner, prefix=prefix)
            code, out, err = runner(
                [BINARY, "--db", ref.db, "sync", "--import-only"], str(root)
            )
            if code != 0:
                raise BeadsError(
                    f"rebuilding the board {ref.name} from {JSONL_NAME} failed: "
                    f"{(err or out or '').strip()}"
                )
            imported = True
        else:
            prefix = beads_db.prefix_for(ref.name)
            create_board(ref, runner, prefix=prefix)
    ensure_policy(beads_dir)
    ensure_gitignore(beads_dir)
    after = setup_state(ref)
    return {
        "created": not before["database"] and after["database"],
        "imported": imported,
        "prefix": prefix,
        "policy": before["policy"] != after["policy"],
        "gitignore": before["gitignore"] != after["gitignore"],
        "state": after,
    }


def board_named(name: str, cwd: Optional[str] = None) -> Optional[beads_db.BoardRef]:
    """The board called ``name`` — a registered workspace's, or
    :data:`claude_launcher.beads_db.DEFAULT_BOARD` — or ``None``.

    The same boards, resolved the same way, as the Settings page's list
    (:func:`claude_launcher.beads_db.listing`), so the command line and the
    page can never set up two different files under one name. A workspace
    may also be named by the directory it points at, as
    :func:`claude_launcher.workspaces.find` accepts.
    """
    rows = beads_db.listing(repo_root(cwd))
    if not any(row["board"] == name for row in rows):
        ws = workspaces.find(name)
        if ws is not None:
            name = ws.name
    for row in rows:
        if row["board"] == name:
            return beads_db.BoardRef(
                name=row["board"], db=row["db"], root=row["root"],
                workspace=row["workspace"], configured=row["configured"],
            )
    return None


def autocreatable(ref: beads_db.BoardRef) -> bool:
    """Whether a missing database for ``ref`` may be created on the spot.

    Only a registered workspace qualifies. Registering a directory is the
    operator saying a board belongs there, so the first command that needs
    one may build it.

    Three kinds of root are left out. A plain repository root is wherever the
    caller happened to be standing, and a typo there must not grow a board
    of its own — that refusal is the one :func:`plan` has always given.
    :data:`claude_launcher.beads_db.DEFAULT_BOARD` is left out for the same
    reason: every directory in no registered workspace resolves to it, so
    creating it on the spot would mean any such directory mints issues into
    a board the operator has not asked for. When its database is genuinely
    missing, the Settings page's own Create button builds it.

    A REMOTE board is left out, and so is any row with no resolved root
    (claunch-6hhbz.2 review ①). ``listing()`` draws a remote declaration with
    ``root: ""`` and carries the board's NAME in ``workspace``, so the old
    ``bool(ref.workspace)`` answered True for it; ``create_board`` then ran
    with ``Path("")`` as its root, which is ``Path(".")`` — the board was
    built in whatever directory the caller stood in, and the following
    ``move_db(..., "")`` died with ``FileNotFoundError``. Measured on the
    reviewed tip: 14 entries under ``<caller>/.beads``. A remote board's
    files belong to its host, which is the guard
    :meth:`daemon.beads.Board.init_board` already applies on the HTTP path —
    the command line had no such guard.
    """
    if not ref.workspace or not ref.root or not ref.db:
        return False
    return beads_db.remote_host(ref.name) is None


def remote_board_error(ref: beads_db.BoardRef) -> Optional[str]:
    """Why ``ref`` cannot be set up on THIS machine, or ``None`` when it can.

    The command line's half of the guard
    :meth:`daemon.beads.Board.init_board` applies for the Settings button
    (claunch-6hhbz.2 review ①): setting a board up writes its database, its
    policy and its ``.gitignore`` on the host that owns it, and for a remote
    declaration that host is another machine.
    """
    machine = beads_db.remote_host(ref.name)
    if machine:
        return (
            f"board {ref.name!r} is hosted by {machine} — set it up on that "
            f"daemon, not here"
        )
    return None


def issue_prefix(beads_dir: Path, root: Path) -> str:
    """The prefix issue ids carry, from ``config.yaml`` or the root's name.

    ``br init`` writes the prefix into the database and leaves it as a
    *comment* in ``config.yaml``; this repository uncomments it so a rebuild
    from JSONL can hand the same prefix back to ``br init``. Without it the
    rebuilt board would mint ids under a different prefix than the ones
    already in the JSONL.
    """
    config = beads_dir / CONFIG_NAME
    if config.is_file():
        for line in config.read_text(encoding="utf-8").splitlines():
            m = re.match(r"^\s*issue_prefix\s*:\s*(\S+)\s*$", line)
            if m:
                return m.group(1).strip("'\"")
    slug = re.sub(r"[^a-z0-9]+", "-", root.name.lower()).strip("-")
    return slug or "issue"


def plan(
    args: List[str],
    root: Path,
    actor: Optional[str],
    db_exists: bool,
    jsonl_exists: bool,
    *,
    db: Optional[str] = None,
) -> List[List[str]]:
    """The ``br`` invocations to run, in order — pure, so a test can read it.

    Every command names the board with ``--db``. A write gets ``--actor``
    from the session unless the caller set one. ``init`` passes straight
    through (it is how a board is first made). Anything else against a
    missing database rebuilds it from the tracked JSONL when that exists,
    and refuses when nothing is there to rebuild from — a typo'd directory
    must not grow a board of its own. A ``--status`` value that is not a
    status is refused here too, before any ``br`` runs.

    ``db`` is the database file. Left out, it is the one
    :mod:`claude_launcher.beads_db` resolves for ``root`` — the default
    ``<root>/.beads/beads.db`` unless this board has been pointed elsewhere
    in the settings. Callers that already hold a
    :class:`claude_launcher.beads_db.BoardRef` pass its path rather than
    having it resolved a second time.

    Creating a board that does not exist yet is NOT here: ``br init``
    ignores ``--db`` and writes where it stands, so it is a step with a
    filesystem move in it rather than another argv (:func:`create_board`).
    The caller runs that first, for a board the operator vouched for, and
    what reaches this function is a database that exists.

    The caller's arguments also go through two rewrites that make free text
    beginning with ``-`` reach ``br`` as text: :func:`bind_text_values` for
    text given to an option, :func:`flag_text_positionals` for text given as
    a positional argument. Both are done here rather than at each caller
    because this is the one place every ``br`` invocation is composed, and
    the first removes a failure the callers cannot see: ``br`` refuses the
    command at parse time and the daemon logs a warning nobody reads.

    Order matters between them only in that the second reads the result of
    the first. ``create --title "-x"`` is bound to ``create --title=-x`` and
    then left alone, because its text already has a flag.
    """
    check_statuses(args)
    args = flag_text_positionals(bind_text_values(args))
    beads_dir = root / BEADS_DIR
    db = str(db) if db else str(beads_db.db_for_root(root))
    base = [BINARY, "--db", db]
    if actor and "--actor" not in args:
        base += ["--actor", actor]
    if args and args[0] == "init":
        return [base + args]
    if db_exists:
        return [base + args]
    if jsonl_exists:
        prefix = issue_prefix(beads_dir, root)
        return [
            [BINARY, "--db", db, "init", "--prefix", prefix],
            [BINARY, "--db", db, "sync", "--import-only"],
            base + args,
        ]
    raise BeadsError(
        f"no board at {beads_dir} — start one at the repository root with "
        f"'claunch beads init --prefix <name>'"
    )


def _require_br() -> None:
    if shutil.which(BINARY) is None:
        raise BeadsError(
            f"'{BINARY}' is not installed — the board needs the beads CLI "
            f"(cargo install beads-rust, or see https://github.com/steveyegge/beads)"
        )


#: ``claunch beads init --workspace <name>`` — the one ``init`` this tool
#: answers itself instead of passing to ``br``: ``br init`` has no such
#: option, and on its own it neither knows the board's path nor writes the
#: files br 0.7 needs next to it (:func:`init_board`).
WORKSPACE_OPTION = "--workspace"


def wants_workspace_init(args: List[str]) -> bool:
    """Whether ``args`` is ``init`` with :data:`WORKSPACE_OPTION`."""
    return bool(args) and args[0] == "init" and any(
        a == WORKSPACE_OPTION or a.startswith(WORKSPACE_OPTION + "=")
        for a in args[1:]
    )


def init_workspace(args: List[str], cwd: Optional[str] = None) -> int:
    """``claunch beads init --workspace <name> [--json]``: :func:`init_board`
    for the named board, and a report of what it found and did."""
    parser = argparse.ArgumentParser(
        prog="claunch beads init",
        description=(
            "Set a board up in full: its database (br init, or a rebuild "
            "from a tracked issues.jsonl), the policy.yaml declaring "
            f"{', '.join(CUSTOM_STATUSES)}, and the .gitignore lines for "
            "br 0.7's files. Parts already there are left alone. Without "
            "--workspace, 'init' is br's own."
        ),
    )
    parser.add_argument(
        WORKSPACE_OPTION, required=True, metavar="NAME",
        help=(
            "a registered workspace (its name or directory), or "
            f"{beads_db.DEFAULT_BOARD}"
        ),
    )
    parser.add_argument("--json", action="store_true", help="answer in JSON")
    ns, rest = parser.parse_known_args(args[1:])
    if rest:
        raise BeadsError(
            f"init --workspace takes no other options (got {' '.join(rest)}) — "
            "the issue prefix is the board's name; 'claunch beads init "
            "--prefix <p>' without --workspace is br's own init"
        )
    _require_br()
    ref = board_named(ns.workspace, cwd)
    if ref is None:
        names = [row["board"] for row in beads_db.listing(repo_root(cwd))]
        raise BeadsError(
            f"no board named {ns.workspace!r} — boards are the registered "
            f"workspaces plus {beads_db.DEFAULT_BOARD!r} "
            f"({', '.join(names) or 'none yet'}); register a directory with "
            "'claunch workspace add <dir>'"
        )
    refusal = remote_board_error(ref)
    if refusal:
        raise BeadsError(refusal)
    result = init_board(ref, _subprocess_runner)
    if ns.json:
        print(json.dumps({"board": ref.to_dict(), **result}, ensure_ascii=False))
        return 0
    state = result["state"]
    beads_dir = Path(ref.root) / BEADS_DIR
    if result["imported"]:
        database = f"rebuilt from {JSONL_NAME} (prefix {result['prefix']})"
    elif result["created"]:
        database = f"created (prefix {result['prefix']})"
    else:
        database = "already there"
    if state["policy"] == POLICY_UNREADABLE:
        policy = (
            "left alone — not a policy claunch can extend; br refuses it "
            "too, so fix it by hand"
        )
    else:
        policy = f"declares {', '.join(CUSTOM_STATUSES)}" + (
            " (written)" if result["policy"] else ""
        )
    gitignore = "br 0.7 lines " + ("added" if result["gitignore"] else "present")
    print(f"board {ref.name}: {ref.db}")
    print(f"  database     {database}")
    print(f"  policy.yaml  {policy}  [{beads_dir / POLICY_NAME}]")
    print(f"  .gitignore   {gitignore}  [{beads_dir / GITIGNORE_NAME}]")
    return 0


def run(args: List[str], cwd: Optional[str] = None, expected_db: Optional[str] = None) -> int:
    """Resolve the board for ``cwd`` and run ``br`` with ``args`` against it."""
    ref = None
    if expected_db is not None:
        try:
            ref = resolve(cwd)
        except (OSError, ValueError) as exc:
            raise BeadsError(f"cannot resolve the session's original board: {exc}") from exc
        current_db = os.path.normcase(os.path.abspath(ref.db)) if ref else ""
        if current_db != expected_db:
            raise BeadsError("the session's original board now resolves to a different database")
    if wants_workspace_init(args):
        return init_workspace(list(args), cwd)
    _require_br()
    check_call_policy(args)
    if expected_db is None:
        ref = resolve(cwd)
    if ref is None:
        raise BeadsError(
            "not inside a git repository or a registered workspace, and no "
            f"'{beads_db.DEFAULT_BOARD}' board is set — register the "
            "directory with 'claunch workspace add <dir>', or set a board "
            "for it on the Settings page"
        )
    root = ref.root_path
    beads_dir = root / BEADS_DIR
    # A board the operator vouched for is brought into being before anything
    # is planned against it, because creating one is not an argv: see
    # InitPlan. A checkout nobody registered still gets plan()'s refusal.
    if (
        not ref.exists()
        and not (beads_dir / JSONL_NAME).is_file()
        and autocreatable(ref)
        and (args[:1] != ["init"] if args else True)
    ):
        create_board(ref, _subprocess_runner)
    # Every call, not only a board's first: a board made before br 0.7, or
    # by 'br init' itself, has no policy, and the refusal it earns names a
    # file nobody told the caller about (CUSTOM_STATUSES).
    try:
        ensure_policy(beads_dir)
    except OSError as exc:
        print(
            f"warning: could not declare {', '.join(CUSTOM_STATUSES)} in "
            f"{beads_dir / POLICY_NAME}: {exc}",
            file=sys.stderr,
        )
    commands = plan(
        list(args), root, os.environ.get(SESSION_ENV) or None,
        db_exists=ref.exists(),
        jsonl_exists=(beads_dir / JSONL_NAME).is_file(),
        db=ref.db,
    )
    code = 0
    for i, cmd in enumerate(commands):
        # Bootstrap steps run quietly; only the caller's own command keeps
        # its output. A failed bootstrap step stops the chain — running the
        # caller's command against a half-built board is worse than no
        # answer.
        last = i == len(commands) - 1
        proc = subprocess.run(
            cmd, cwd=cwd or os.getcwd(), check=False,
            capture_output=not last, text=True,
            encoding="utf-8", errors="replace",
        )
        code = proc.returncode
        if code != 0:
            if not last:
                detail = (proc.stderr or proc.stdout or "").strip()
                # Two bootstraps share this loop and they fail for different
                # reasons, so they are named apart: a rebuild reads the
                # tracked JSONL, a first board reads nothing.
                what = (
                    f"rebuilding the board from {JSONL_NAME}"
                    if (beads_dir / JSONL_NAME).is_file()
                    else f"creating the board for {ref.name} at {ref.db}"
                )
                print(
                    f"error: {what} failed at {' '.join(cmd[3:])}: {detail}",
                    file=sys.stderr,
                )
            break
    return code


def _cmd(args: argparse.Namespace) -> int:
    try:
        board_cwd = getattr(args, "board_cwd", None)
        expected_db = None
        session = os.environ.get(SESSION_ENV, "")
        if session:
            from .daemon import work_location
            try:
                location = work_location.read(session)
            except work_location.WorkLocationError as exc:
                raise BeadsError(f"cannot read the session's original board: {exc}") from exc
            if location:
                board_cwd = board_cwd or location["board_cwd"]
                if os.path.normcase(os.path.realpath(board_cwd)) == os.path.normcase(
                        os.path.realpath(location["board_cwd"])):
                    expected_db = (os.path.normcase(os.path.abspath(location["board_db"]))
                                   if location["board_db"] else "")
        if board_cwd and not Path(board_cwd).is_dir():
            raise BeadsError(f"board directory does not exist: {board_cwd}")
        if expected_db is not None:
            return run(list(args.args), cwd=board_cwd, expected_db=expected_db)
        return run(list(args.args), cwd=board_cwd)
    except BeadsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def register(sub) -> None:
    p = sub.add_parser(
        "beads",
        help="the workspace's issue board (br), from any worktree",
        description=(
            "Run 'br' against this workspace's one board: the database at "
            "<workspace>/.beads/beads.db, or wherever the Settings page has "
            "pointed that board, so a worktree uses the same board as the "
            "main checkout. A directory in no registered workspace uses the "
            "checkout's own board if it has one, and the 'claunch-default' "
            "board otherwise. Writes are stamped --actor $CLAUNCH_SESSION. "
            "An optional leading --board-cwd PATH selects the directory "
            "whose board is used; the remaining arguments go to br as-is. "
            "'br --help' "
            "lists them. The one exception is 'init --workspace <name>', "
            "which sets that board up in full: br init, the policy.yaml "
            "declaring the statuses claunch uses, and .gitignore lines for "
            "br 0.7's files."
        ),
    )
    p.add_argument(
        "--board-cwd", default=None, metavar="PATH",
        help="resolve the issue board from PATH instead of the current directory",
    )
    p.add_argument(
        "args", nargs=argparse.REMAINDER,
        help="br subcommand and its arguments (e.g. 'ready --json')",
    )
    p.set_defaults(func=_cmd)
