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
board it already holds, and anything else has no board until it is
registered (the retired ``claunch-default`` fallback, claunch-58gv7).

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
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import List, NamedTuple, Optional, Sequence, Tuple

import yaml

from . import atomic, beads_db, beads_service, workspaces
from claude_launcher import request_context

#: The board's directory and file names. ``bd`` keeps its Dolt database in
#: ``<beads dir>/embeddeddolt`` (:data:`claude_launcher.beads_db.DOLT_DIR_NAME`)
#: and writes no ``beads.db`` file at all; the file name survives for the
#: br-era layout this module can still read. Both come from
#: :mod:`claude_launcher.beads_db`, which composes the default database path
#: from them; they are re-exported here because every caller of this module
#: already spells them with this prefix.
BEADS_DIR = beads_db.BEADS_DIR
DB_NAME = beads_db.DB_NAME
JSONL_NAME = "issues.jsonl"
CONFIG_NAME = "config.yaml"

#: The session name every claunch-managed session carries; it becomes the
#: ``--actor`` on every ``br`` write so the audit trail names the agent.
SESSION_ENV = "CLAUNCH_SESSION"

#: The binary the local backend runs. This is ``bd`` (Dolt) now; ``br``
#: (beads_rust) was the older implementation and is being retired
#: (claunch-nw6b1). A process never mixes the two: the
#: :class:`claude_launcher.daemon.beads.BoardBackend` a board is given picks
#: one implementation and only that one answers for it. This module's own
#: command line is the local half of that split and only ever spells ``bd``
#: here; a backend that reaches another host is the other half, and it
#: speaks to whatever that host runs (claunch-6hhbz).
#:
#: The switch is one line, and it is on purpose that it sits in the SAME
#: commit as the allow list above. With the old deny list in place, ``bd``
#: answers to none of the words it refused (``sweep`` does not exist,
#: ``memories forget`` is ``forget``, ``sync --import-only`` is ``import``)
#: -- so a commit that flipped only this constant would have left every
#: refusal matching nothing, and every ``bd`` command it did not name
#: allowed. That window is what the allow list closes, and it must not exist
#: in any commit's history.
BINARY = "bd"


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

#: The commands ``claunch beads`` WILL send to a board — an allow list.
#:
#: This table used to be the opposite: a list of the commands claunch would
#: NOT send. That shape cannot survive the switch from ``br`` to ``bd``,
#: because it was written in ``br``'s vocabulary and ``bd`` answers to
#: different words for the same acts. Measured against ``bd --help`` on
#: 1.3.4 (117 top-level commands): the old deny list's ``sweep`` does not
#: exist at all (``bd`` spells it ``prune``/``purge``/``gc``/``compact``/
#: ``flatten``), ``memories forget`` is the top-level ``forget``,
#: ``history prune``/``history restore`` are the top-level ``prune``/
#: ``restore``, and ``sync --import-only`` is the top-level ``import``.
#: Every one of those entries would have gone on "biting" while matching
#: nothing, and every command ``bd`` gained would have been allowed by
#: default. So the default flipped: an unlisted command is refused, and
#: what claunch actually calls is listed here.
#:
#: The list is not a judgement about what is useful. It is the set of verbs
#: with a call site in this repository, and each row names it. The rule is
#: mechanical -- **a verb is allowed because something here calls it, and it
#: leaves the list when the last caller goes** -- so neither a grep that
#: misses a helper nor a reviewer's memory decides it. See the
#: ``call_sites`` column: ``code`` means a helper in this repository builds
#: the argv, ``docs`` means the improv workflows and prompt packs teach a
#: person to run it.
#:
#: Four helpers spawn a board command and they do NOT share a function, so a
#: search that reads only one of them under-counts the verbs. The four are
#: :meth:`claude_launcher.daemon.beads.Board.br`, ``MilestoneBoard.run``
#: (:mod:`claude_launcher.milestone`), ``DaemonBackend._beads``
#: (:mod:`claude_launcher.workspec_import`) and ``_beads``
#: (:mod:`claude_launcher.reposync_flow`). The first crosses the policy at
#: the daemon's door, the other three by shelling out to ``claunch beads``
#: (and so crossing it at :func:`run`'s door) -- both doors are checked by
#: this one table.
BOARD_CALL_ALLOWED: Tuple[dict, ...] = (
    {
        "verb": "list",
        "call_sites": "code",
        "where": "daemon/beads.py:2812,:2903; milestone.py:154; "
                 "workspec_import.py:170; reposync_flow.py:712",
        "why": "reading the board is the whole point of the tool",
    },
    {
        "verb": "show",
        "call_sites": "code",
        "where": "daemon/beads.py:3387; milestone.py:157; "
                 "workspec_import.py:206,213,220; cflow2/coordinator.py:52",
        "why": "one issue in full, with its comments",
    },
    {
        "verb": "search",
        "call_sites": "code",
        "where": "daemon/beads.py:3377",
        "why": "the duplicate check every session runs before creating",
    },
    {
        "verb": "create",
        "call_sites": "code",
        "where": "daemon/beads.py:4404,:4531,:4608; "
                 "workspec_import.py:277 (create --graph <plan.json>)",
        "why": "how an issue comes to exist. A spec import makes all of its "
               "issues and their blocks edges with one ``create --graph`` "
               "(one transaction, claunch-g980s)",
    },
    {
        "verb": "update",
        "call_sites": "code",
        "where": "daemon/beads.py:4200,:4375,:4251; milestone.py:168; "
                 "workspec_import.py:227",
        "why": "status, assignee, and the queue moves the workflows drive",
    },
    {
        "verb": "close",
        "call_sites": "code",
        "where": "daemon/beads.py:4857 (via sweep_plan); milestone.py:174",
        "why": "the end of an issue's life. Reached through sweep_plan() "
               "rather than a literal argv, so a verb hunt that reads only "
               "literal first words misses it",
    },
    {
        "verb": "comments",
        "call_sites": "code",
        "where": "daemon/beads.py:3392,4203,4383,4549; milestone.py:171; "
                 "workspec_import.py:194,202; cli_data_apply.py:86",
        "why": "the evidence trail: every marker the workflows look for is "
               "a comment. Read as ``comments <id>`` and written as "
               "``comments add <id> <text>``",
    },
    {
        "verb": "dep",
        "call_sites": "code",
        "where": "daemon/beads.py:2997,:3225; workspec_import.py:191,197; "
                 "milestone.py CliBoard.dep_add/dep_remove",
        "why": "parent-child and blocks edges -- read as ``dep list``, "
               "written as ``dep add`` and, for a scope that left its "
               "milestone (claunch-6m94o), ``dep remove``",
    },
    {
        "verb": "batch",
        "call_sites": "code",
        "where": "workspec_import.py:294 (DaemonBackend.add_deps -> "
                 "['batch', '-f', <ops file>])",
        "why": "a spec rerun adds the blocks edges of issues already on the "
               "board in one transaction and one dolt commit instead of a "
               "`dep add` per edge (claunch-g980s: ~1,100 calls and 22 "
               "minutes for a 229-issue spec). Only the file form whose "
               "lines are all `dep add <id> <id> [blocks]` is allowed -- see "
               "BOARD_CALL_ALLOWED_FLAGS and batch_file_reason",
    },
    {
        "verb": "ready",
        "call_sites": "docs",
        "where": "prompt_packs/beads.md:17,:69; milestone.py:165 "
                 "(ready_args -> ['ready','--parent',...])",
        "why": "the pack teaches it as the way to pick work off the board, "
               "and the milestone scheduler queries with it",
    },
    {
        "verb": "count",
        "call_sites": "code",
        "where": "daemon/beads.py:_page_total (the page control's total)",
        "why": "a bd listing carries no total and --offset is proxied-only "
               "on bd, so the page control's count comes from `bd count "
               "--json` with the same filters. Without this the Beads "
               "screen cannot say how many pages there are",
    },
    {
        "verb": "defer",
        "call_sites": "code",
        "where": "milestone.py:177 (self.run(['defer', issue])), from "
                 "board.defer(scope) at :561",
        "why": "a scope that hits its failure limit is deferred so a person "
               "picks it up; refusing this leaves the milestone stuck",
    },
    {
        "verb": "where",
        "call_sites": "docs",
        "where": "prompt_packs/beads.md:18,:80; "
                 "workflows/v2/improv-worker-v2.yaml:1630",
        "why": "the pack teaches it as how a session finds which board it "
               "is on, and the workspace-move step of improv-worker-v2 "
               "runs it to decide board_cwd. A refusal here sends that "
               "step to the wrong board",
    },
    {
        "verb": "export",
        "call_sites": "code",
        "where": "daemon/search_anything.py:Corpus._export_rows "
                 "(['export', '-o', <file under the rag dir>])",
        "why": "the search corpus's first pass reads a whole board with "
               "comments: one export instead of ~117 `show <40 ids> "
               "--include-comments` forks on the claunch board "
               "(claunch-lrt95.11). Only the shape that writes a file is "
               "allowed -- see BOARD_CALL_ALLOWED_FLAGS",
    },
    {
        "verb": "delete",
        "call_sites": "code",
        "where": "spec_delete.py:preview (['delete', <ids>, '--dry-run']) "
                 "and :execute (['delete', <ids>, '--force']), run through "
                 "the daemon's Board.br by daemon/fleet_api.py "
                 "(epic_delete_preview, epic_delete) -- the Fleet epic "
                 "manager's 「에픽 삭제」 and `claunch spec delete`, which "
                 "calls those routes",
        # Only the daemon's door: ``claunch beads delete`` from a shell would
        # skip what makes a deletion safe -- the typed confirmation, the
        # record written first, the refusals (in_progress, live assignee,
        # outside dependents, live scheduler) and the Fleet cleanup -- all of
        # which live in spec_delete/fleet_api, not in the argv. No daemon
        # route passes a caller's argv to Board.br, so at that door the only
        # argv is the one spec_delete builds.
        "doors": ("daemon",),
        "why": "a workspec's issues (external_ref spec:<name>:*) are removed "
               "so the same spec name can be imported again: a closed issue "
               "still matches workspec_import's lookup (list --all), so "
               "closing does not free the name (claunch-0h6d4). Only the "
               "shape with an explicit id list and --dry-run or --force is "
               "allowed -- see BOARD_CALL_ALLOWED_FLAGS and "
               "BOARD_CALL_REQUIRED_FLAGS",
    },
    {
        "verb": "init",
        "call_sites": "migration",
        "where": "cli_beads.py:init_plan, plan()'s rebuild; the "
                 "``--workspace`` path is handled in Python by "
                 "wants_workspace_init() and never reaches the binary",
        "why": "making a board that is not there yet. Its DESTRUCTIVE "
               "flags are refused below -- the bare command alone would "
               "also let ``init --force`` through",
    },
)

#: What a board command may do over a ``bd serve`` HTTP transport.
#:
#: TWO vocabularies are checked against this one list, and both are needed:
#:
#: - **the relay's operation names** -- what ``daemon/beads_relay.py``'s
#:   ``OPERATIONS`` table actually sends (``ready``, ``context``, ``list``,
#:   ``get``, ``stats``, ``query``) plus the writes a later step maps. Read
#:   off that table rather than guessed: a name the relay sends but this
#:   list omits is a real read the daemon refuses.
#: - **the tracker's capability names** -- what ``bd serve``'s context
#:   endpoint ADVERTISES (``issues.list``, ``issues.sweep``). Those are what
#:   :func:`claude_launcher.daemon.beads.exposed_capabilities` filters, and
#:   they are not the same strings as the relay's. Both spellings of every
#:   operation claunch permits are listed for that reason, with
#:   ``issues.show`` kept beside ``get`` because that is the word the
#:   tracker uses.
#:
#: Anything not named here is refused, including the operations the old deny
#: list used to name (``issues.sweep``, ``memories.forget``,
#: ``history.prune``) -- they are simply absent now, which is the allow
#: list's version of refusing them.
BOARD_CALL_ALLOWED_OPERATIONS: Tuple[str, ...] = (
    # the relay's own operation names
    "list",
    "get",
    "stats",
    "ready",
    "context",
    "query",
    "count",
    "create",
    "update",
    "close",
    "comment.add",
    "comments.add",
    "comments.list",
    "dep.add",
    "dep.list",
    # answered by the board host's own bd (beads_relay.CLI_OPERATIONS,
    # claunch-9t9bt): the milestone commands' calls bd serve has no route for
    "show.many",
    "ready.parent",
    "dep.remove",
    # the whole board as one export file, its bytes carried in the answer
    # (beads_relay.CLI_OPERATIONS, claunch-xd5bn): a read
    "export.rows",
    # the vocabulary bd serve advertises in its context endpoint. Only the
    # two this repository has evidence for are listed -- ``issues.list`` and
    # ``issues.sweep`` are what the relay's test server advertises, and
    # ``issues.show`` is what the old policy's control case expected to pass.
    # The write half of that vocabulary is claunch-6hhbz-45's to add, with a
    # measurement; naming likely spellings here without one would be a policy
    # that looks like it covers writes and does not.
    "issues.list",
    "issues.show",
)

#: The narrow refusals that survive alongside the allow list. These are not
#: "commands claunch will not send"; they are *flags and subcommands of
#: allowed verbs* that change what the call does. Kept separate because the
#: allow list answers "which verb" and this answers "in what shape", and
#: folding them into one column is what makes a reader think one of the two
#: has been missed.
#:
#: ``init`` is the reason this table exists, and it is also the entry that
#: taught the lesson twice. It began as a DENY list -- ``--force`` and its
#: siblings destroy a board that is already there, and ``bd`` ships a whole
#: command (``init-safety``) to explain those flags. But the stated reason
#: was broader than the list: ``--server`` is refused because it changes the
#: board's STORAGE MODE, and a board initialised that way cannot be read by
#: the embedded engine this repository runs. The same reason covers
#: ``--proxied-server`` (and its six tunables), ``--external``,
#: ``--server-host``/``--server-port``/``--server-socket``/
#: ``--server-user``/``--server-tls``, ``--team-server``, ``--backend``
#: (which can name a removed backend) and ``--debug`` (it starts ITS OWN
#: managed server). ``--remote <url>`` clones a different database before
#: this board exists, and ``--from-jsonl`` imports rows -- which is the
#: ``import`` verb, refused by the allow list, reached through ``init``.
#:
#: A deny list cannot carry that reason, because the reason is about what
#: the flags DO and ``bd init --help`` grows new spellings of it. So ``init``
#: is judged by SHAPE: only the flags :func:`init_plan` itself writes are
#: allowed, and everything else is refused without having to be named. This
#: is the same inversion the verb table already made, applied one level down.
#:
#: Measured on bd 1.3.4: ``bd init --help`` carries 45 flags, of which
#: claunch passes 3 (``--prefix``, and the value-carrying ``--db`` global).
#: Named refusals therefore would have had to anticipate 42 spellings, and
#: the next ``bd`` release adds more.
BOARD_CALL_ALLOWED_FLAGS: dict = {
    # ``init``: the shape ``init_plan`` writes is
    # ``[BINARY, "--db", <path>, "init", "--prefix", <p>]`` -- the global
    # ``--db`` is dropped by the normalizer before this is read, leaving
    # ``("init", "--prefix", <p>)``. ``--non-interactive`` is listed because
    # a session's init must never block on a prompt and a future caller may
    # add it; ``-p`` is ``--prefix``'s short. ``-q``/``--quiet``/``--json``
    # are output shaping and change nothing about the board.
    #
    # ``--shared-server`` IS allowed, and for the reason the rest of this
    # comment used to argue the opposite: on this machine the shared Dolt
    # server is the storage mode every board is meant to use, so a board
    # made embedded is the one that needs migrating later. Excluding it made
    # the same argv answer differently by path -- ``create_board`` calls the
    # runner directly and never reaches this table, while ``plan()``'s
    # rebuild path does. ``claunch-w7s0y`` flipped it; ``init_workspace``
    # now refuses to create a board without it.
    "init": ("--prefix", "-p", "--non-interactive", "-q", "--quiet",
             "--json", "--shared-server"),
    # ``export``: the corpus writes ``export -o <file>`` and nothing else.
    # ``--all``/``--include-memories``/``--include-infra`` would add the
    # memories ``bd remember`` keeps (bd's own help: they "may contain
    # sensitive agent context") and infrastructure records to a file the
    # caller chose, so they are left out of the shape.
    "export": ("-o", "--output", "--json"),
    # ``delete``: spec_delete writes ``delete <id>... --dry-run`` (the
    # preview) and ``delete <id>... --force`` (the deletion), both with
    # ``--json``. ``--cascade`` deletes whatever depends on the named ids,
    # recursively -- issues nobody listed -- and ``--from-file`` takes the
    # id list out of the argv a reader (and this check) can see, so both are
    # outside the shape.
    "delete": ("--dry-run", "--force", "-f", "--json"),
    # ``batch``: the spec import writes ``batch -f <file>`` and nothing else.
    # ``-m`` names the dolt commit message and ``--dry-run`` parses without
    # writing. The file's lines are checked too (:func:`batch_file_reason`):
    # only ``dep add <id> <id> [blocks]``, so ``close``/``update ...
    # force=true``/``create`` cannot ride through it past the shapes their
    # own verbs are judged by.
    "batch": ("-f", "--file", "--json", "-m", "--message", "--dry-run"),
}

#: Options at least one of which a verb's call must carry, by verb. Read
#: after :data:`BOARD_CALL_ALLOWED_FLAGS`: that table says which options may
#: appear, this one which must. ``delete`` without either flag is bd's
#: undecided form (it previews, or fails on an outside dependent, depending
#: on the board) and no caller here writes it, so it stays refused.
BOARD_CALL_REQUIRED_FLAGS: dict = {
    "delete": ("--dry-run", "--force", "-f"),
    # ``batch`` from stdin carries lines the check cannot read, so the file
    # is required and its lines are read (:func:`batch_file_reason`).
    "batch": ("-f", "--file"),
}

#: The reason text for a refused flag of an allowed verb, by verb. Separate
#: from the tuples above so the two refusals (a flag that is not in the
#: shape, and a flag named as destructive) do not read as one.
BOARD_CALL_FLAG_REFUSAL: dict = {
    "delete": (
        "'delete' is allowed only as `delete <id>... --dry-run` or "
        "`delete <id>... --force`, the shapes spec_delete writes (the Fleet "
        "epic manager's 에픽 삭제 and `claunch spec delete`). --cascade would "
        "delete issues nobody named and --from-file hides the id list"
    ),
    "batch": (
        "batch is allowed only as `batch -f <file>` whose lines are all "
        "`dep add <id> <id> [blocks]`, the shape the spec import writes "
        "(workspec_import.DaemonBackend.add_deps)"
    ),
    "export": (
        "export is allowed only as `export -o <file>`, the shape the search "
        "corpus writes (daemon/search_anything.py). --all, "
        "--include-memories and --include-infra add records (memories may "
        "hold sensitive agent context) that no caller here reads"
    ),
    "init": (
        "init is allowed only in the shape claunch itself writes "
        "(init_plan's [BINARY, --db <path>, init, --prefix <p>], plus "
        "--shared-server, which this machine's boards are meant to use). "
        "Every "
        "other init flag changes what the board IS -- its storage mode "
        "(--server, --proxied-server, --external, "
        "--server-host/port/socket/user/tls, --team-server, --backend, "
        "--debug), which database it clones (--remote), whether rows are "
        "imported (--from-jsonl, which is the refused 'import' verb "
        "reached another way), or whether an existing board is destroyed "
        "(--force, --reinit-local, --destroy-token, --discard-remote). "
        "bd 1.3.4 has 45 init flags and adds more; naming the bad ones is "
        "what let six of them through"
    ),
}


#: Global options refused at the VERY FRONT of the check, before
#: :func:`normalized_for_policy` runs.
#:
#: They have to be here rather than in a rule because the normalizer drops
#: every global option (that is what stops ``bd --sandbox delete`` walking
#: past the policy under a spelling it does not know). Dropping is right for
#: judging WHICH COMMAND this is, and wrong for one that changes WHICH BOARD
#: the command lands on:
#:
#: ``--global`` swaps the project database for the shared ``beads_global``
#: one. Measured on bd 1.3.4: ``bd --global list --json`` exits 1 with
#: ``--global requires shared-server mode`` here, and where it is available
#: it names a different database entirely.
#:
#: ``--sandbox`` turns Dolt's auto-push off -- and that is ALL it turns off.
#: Measured on 1.3.4 against a fresh board, in an isolated home:
#:
#: .. code-block:: text
#:
#:     bd --sandbox create --title "sandbox row"   -> rc=0, "Created issue: sb-dhb"
#:     bd list --json                              -> 1 row
#:     bd --sandbox list --json                    -> 1 row   (the same board)
#:
#: So a sandboxed write lands in the real board and never reaches its remote.
#: The earlier reading of this -- "``bd --sandbox list`` returns the same
#: rows, so ``--sandbox`` is harmless" -- generalised from a read to a write
#: it had never exercised, and the observation could not have excluded what
#: it was used to exclude.
#:
#: ``--readonly`` is deliberately NOT here: bd refuses the writes itself,
#: ahead of this policy, in words that name the operation (``bd --readonly
#: create`` exits 1 with ``operation 'create' is not allowed in read-only
#: mode``). Refusing it here as well would take the read commands down for no
#: gain and hide bd's own message behind ours.
#:
#: Measured across the eight modules that build board argv: nothing in this
#: repository passes either one to a board command (the only hits are this
#: module's own flag tables; ``cli.py``/``cli_cflow.py`` spell ``--global``
#: for ``install``/``cflow add`` and ``codex_mode.py`` for codex). So
#: refusing them blocks no normal path.
BOARD_CALL_REFUSED_GLOBALS: Tuple[str, ...] = (
    "--global",
    "--sandbox",
)


#: Where a refused call was stopped, for the error text. Named in one place
#: so every refusal says the same thing and a reader (or a test) can match on
#: it without depending on how the caller phrased the request.
CALL_POLICY_SITE = "cli_beads.BOARD_CALL_ALLOWED, at the board call entry point"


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

#: bd's own shorthands for an ALLOWED command, rewritten in the argv that is
#: RUN, not only in the words the policy reads (claunch-nngk1.2).
#:
#: ``bd comment <id> <text>`` is documented as "Shorthand for 'bd comments
#: add <id> "text"'" (``bd comment --help``, bd 1.3.4) and sessions type it:
#: s6451-ed did on 2026-12-04 and met "'comment' has no call site". It is not
#: a :data:`BR_ALIASES` row because that table only feeds the DECISION and
#: the caller's argv is what runs -- ``comment`` would pass the policy and
#: then skip :func:`flag_text_positionals`, whose ``comments add`` branch is
#: what keeps a ``--``-leading body from being stored (claunch-dwstn). So the
#: shorthand is rewritten to the long form before anything reads it, and
#: from there it is a ``comments add`` like any other.
BD_SHORTHANDS = {
    "comment": ("comments", "add"),
}

#: Options a shorthand has that its long form does not. A call carrying one
#: is left as typed: rewriting it would hand ``comments add`` a flag bd
#: refuses (``bd comments add --help`` lists ``-a/--author`` and
#: ``-f/--file`` only), so it goes to the policy as ``comment`` and is
#: refused with the hint :func:`call_policy_reason` gives a shorthand.
BD_SHORTHAND_ONLY_OPTIONS = {
    "comment": ("--stdin",),
}


def expand_shorthand(args: Sequence[str]) -> List[str]:
    """``args`` with a bd shorthand subcommand rewritten to its long form.

    The subcommand is found where br starts reading (:func:`call_subcommand`),
    so ``--json comment x t`` becomes ``--json comments add x t`` with the
    leading options kept where they were. Anything that is not a shorthand,
    or a shorthand carrying an option only it has
    (:data:`BD_SHORTHAND_ONLY_OPTIONS`), comes back unchanged.
    """
    words = list(args or ())
    sub = call_subcommand(words)
    if not sub or sub[0] not in BD_SHORTHANDS:
        return words
    verb = sub[0]
    only = set(BD_SHORTHAND_ONLY_OPTIONS.get(verb, ()))
    for word in sub[1:]:
        if word == "--":
            break
        if word.split("=", 1)[0] in only:
            return words
    at = len(words) - len(sub)
    return words[:at] + list(BD_SHORTHANDS[verb]) + list(sub[1:])


def _shorthand_hint(verb: str) -> str:
    """The sentence a refusal of a bd shorthand ends with, or ``""``."""
    long_form = BD_SHORTHANDS.get(verb)
    if long_form is None:
        return ""
    spelled = " ".join(long_form)
    only = BD_SHORTHAND_ONLY_OPTIONS.get(verb, ())
    hint = (f"; {verb!r} is bd's shorthand for {spelled!r}: use "
            f"'claunch beads {spelled} <id> <text>'")
    if only:
        hint += (f" ({', '.join(only)} has no {spelled!r} form: write the "
                 f"text to a file and pass --file <path>)")
    return hint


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


#: The doors a board command enters by: ``shell`` is :func:`run` (``claunch
#: beads <args>``, anyone's shell), ``daemon`` is
#: :meth:`claude_launcher.daemon.beads.Board.br`, whose argv the daemon's own
#: code builds. A :data:`BOARD_CALL_ALLOWED` row with a ``doors`` entry is
#: allowed at those doors only; a row without one is allowed at both.
DOORS = ("shell", "daemon")


def call_policy_reason(args: Sequence[str],
                       transport: str = "local",
                       door: str = "shell") -> Optional[str]:
    """Why this argv is refused, or ``None`` when it is allowed.

    The default is REFUSED: a verb that is not in
    :data:`BOARD_CALL_ALLOWED` does not run. That is the whole change this
    table went through -- see its own note -- and it is what makes a ``bd``
    subcommand nobody here has ever called fail closed instead of open.

    ``args`` is the argv after ``br --db <path> [--actor <who>]`` — the list
    :func:`plan` composes the invocations from.

    Three checks, in this order, and the order matters:

    1. **Refused globals**, on the RAW argv. ``--global``/``--sandbox``/
       ``--readonly`` change which board the command reaches, and
       :func:`normalized_for_policy` drops every global option (which is
       exactly how ``bd --sandbox delete`` used to walk past the table).
       Dropping is right for reading WHICH command this is and wrong for
       these three, so they are read before the normalizer runs.
    2. **The verb.** :func:`normalized_for_policy` strips global options from
       every position and rewrites ``br``'s aliases; the first word of the
       result is the verb. It must be one of :data:`BOARD_CALL_ALLOWED`.
    3. **The shape** of a verb whose flags change what the call does
       (:data:`BOARD_CALL_ALLOWED_FLAGS`). ``init`` is judged this way: only
       the flags :func:`init_plan` writes are allowed, so ``init --force``
       (destruction) and ``init --proxied-server`` (a board the embedded
       engine cannot read) are refused without either being named. Naming
       the bad flags is what let six of them through.

    The normalized words are used for the DECISION and never for execution.
    :func:`run` and :func:`plan` keep the caller's original argv, so the
    ``--db``/``-C`` the normalizer took out are still there when the binary
    is forked. Using the normalized list to run would silently move the call
    to whatever board the working directory resolves to.

    ``transport`` is kept in the signature for the daemon's door, which
    reports the side it is calling from. The allow list does not vary by
    side: a verb claunch calls is one it calls from either side.
    """
    raw = tuple(args or ())
    for word in raw:
        name = word.split("=", 1)[0]
        if name in BOARD_CALL_REFUSED_GLOBALS:
            return (
                f"{name} changes which board the command reaches, so it is "
                f"refused before the command is read"
            )

    words = normalized_for_policy(raw)
    if not words:
        return None  # nothing to run; plan() answers this, not the policy
    verb, rest = words[0], words[1:]

    allowed = {row["verb"]: row for row in BOARD_CALL_ALLOWED}
    if verb not in allowed:
        return (
            f"{verb!r} has no call site in this repository, so it is not on "
            f"the board call allow list (bd has 117 top-level commands; "
            f"claunch uses {len(allowed)})" + _shorthand_hint(verb)
        )

    doors = allowed[verb].get("doors")
    if doors is not None and door not in doors:
        return (
            f"{verb!r} is allowed only at the {'/'.join(doors)} door, not "
            f"from {door} ({allowed[verb]['where']}). A deletion of a spec's "
            f"issues is the Fleet epic manager's 에픽 삭제 or `claunch spec "
            f"delete <name> --workspace <ws>`"
            if verb == "delete" else
            f"{verb!r} is allowed only at the {'/'.join(doors)} door, not "
            f"from {door}"
        )

    allowed_flags = BOARD_CALL_ALLOWED_FLAGS.get(verb)
    if allowed_flags is not None:
        # An ALLOW list of flags, for the verbs whose danger is a shape
        # rather than a word. ``init`` is the only one today: a deny list
        # could not carry bd's reason (the flags change what the board IS),
        # and six spellings of that reason got through before this
        # inversion. Options that take a value are dropped WITH their
        # value so a value that looks like a flag is not read as one.
        stray = _flags_outside_shape(rest, allowed_flags)
        if stray:
            return f"{stray} is not the shape claunch runs. " + (
                str(BOARD_CALL_FLAG_REFUSAL[verb])
            )
    required = BOARD_CALL_REQUIRED_FLAGS.get(verb)
    if required is not None:
        given = {w.split("=", 1)[0] for w in rest if w.startswith("-")}
        if not given & set(required):
            return (f"{verb!r} carries none of {', '.join(required)}. "
                    + str(BOARD_CALL_FLAG_REFUSAL[verb]))
        if verb == "delete" and not [w for w in rest if not w.startswith("-")]:
            return f"{verb!r} names no issue id. " + str(BOARD_CALL_FLAG_REFUSAL[verb])
    if verb == "batch":
        return batch_file_reason(rest)
    return None


#: The one line a ``batch`` file may hold: a blocks edge between two ids.
#: ``bd batch`` also takes ``close``, ``update <id> ... force=true`` and
#: ``create``, and each of those is a write the one-at-a-time verbs judge
#: by their own shape (``close --force`` is refused at the shell). A batch
#: file is argv the check cannot see unless it reads it, so it reads it
#: and allows only what the spec import writes (claunch-g980s review).
BATCH_LINE = re.compile(
    r"^dep add [A-Za-z0-9][A-Za-z0-9._-]* [A-Za-z0-9][A-Za-z0-9._-]*"
    r"(?: blocks)?$")


def batch_file_reason(rest: Sequence[str]) -> Optional[str]:
    """Why the file a ``batch -f <file>`` call names is refused, or None.

    Every line must be ``dep add <id> <id> [blocks]``; blank lines and
    ``#`` comments are what ``bd batch`` itself skips. A file that cannot be
    read is refused: the check would otherwise pass what it never saw. A
    relative path is read from the caller's directory, which is where
    ``bd`` reads it too.

    This reads the file before ``bd`` does, so a writer racing the call
    could change it in between. The policy is not a security boundary (a
    shell that can write the file can run ``bd`` itself); what it stops is
    a caller reaching
    ``close``/``update``/``create`` writes through ``batch`` that the
    one-at-a-time verbs would refuse."""
    words = list(rest)
    path = None
    for i, word in enumerate(words):
        name, sep, value = word.partition("=")
        if name in ("-f", "--file"):
            path = value if sep else (words[i + 1] if i + 1 < len(words)
                                      else None)
    refusal = str(BOARD_CALL_FLAG_REFUSAL["batch"])
    if not path:
        return "batch names no file. " + refusal
    file = Path(path)
    if not file.is_absolute():
        file = Path(request_context.cwd()) / file
    try:
        text = file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return f"batch file {path} cannot be read ({exc}). " + refusal
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if not BATCH_LINE.match(line):
            return (f"batch file {path} line {n} is not "
                    f"`dep add <id> <id> [blocks]`: {line[:80]!r}. " + refusal)
    return None


def _flags_outside_shape(rest: Sequence[str],
                         allowed: Sequence[str]) -> Optional[str]:
    """The first option in ``rest`` that is not in ``allowed``, or ``None``.

    Values are skipped: ``["--prefix", "--x"]`` names the prefix ``--x``, not
    the option ``--x``. Only the options claunch writes take a value here,
    so the value of any OTHER option is not skipped -- that is deliberate,
    because the shape is refusing the option itself and the walk must see
    the next word too.
    """
    allowed_set = set(allowed)
    i = 0
    words = list(rest)
    while i < len(words):
        word = words[i]
        if not word.startswith("-"):
            i += 1
            continue
        name = word.split("=", 1)[0]
        if name not in allowed_set:
            return name
        if "=" not in word and name in ("--prefix", "-p"):
            i += 2          # its value is the next word, whatever it looks like
            continue
        i += 1
    return None


def call_policy_operation_reason(operation: str) -> Optional[str]:
    """Why this tracker operation is refused, or ``None``.

    The remote door's half: a ``bd serve`` caller names what it is about to
    do (``issues.sweep``), not an argv.
    :func:`claude_launcher.daemon.beads.exposed_capabilities` reads this to
    decide what this daemon will advertise, and the relay reads it to refuse
    the call itself -- one answer for both, so "this board can do X" and
    "this daemon permits X" cannot drift apart.

    Also an allow list: :data:`BOARD_CALL_ALLOWED_OPERATIONS` names what may
    cross that door, and anything absent is refused. Naming the refused
    operations instead is what made the old table's remote column miss
    every word ``bd serve`` actually uses.
    """
    if operation in BOARD_CALL_ALLOWED_OPERATIONS:
        return None
    return (
        f"{operation!r} is not one of the board operations claunch calls "
        f"({len(BOARD_CALL_ALLOWED_OPERATIONS)} allowed)"
    )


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
    """Refuse ``args`` in place unless :data:`BOARD_CALL_ALLOWED` names its
    verb.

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


#: The verbs on which ``--status`` is a FILTER rather than a stored value.
#:
#: Only these get :func:`join_status_values`'s rewrite: a repeated ``--status``
#: on a filter means "either status", while on ``create``/``update`` it would
#: mean "store this literal", and joining there would write a status no board
#: has. Measured on bd 1.3.4: the repeated form on ``list`` keeps only the
#: last value; the comma form filters by both.
STATUS_FILTER_VERBS = frozenset({"list", "ready", "search"})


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

    Raises :class:`BeadsError`, which the command surfaces as exit 2.

    A comma-joined value is accepted when EVERY part is a status, because
    that is the only spelling ``bd`` implements for a multi-status filter:
    ``bd list --help`` says "Comma-separated for multiple: --status
    open,in_progress. Note: repeating -s/--status silently overwrites the
    previous value". Measured on 1.3.4 against a board holding one open and
    one closed issue:

        bd list --status open --status closed --all   -> only the closed one
        bd list --status open,closed --all            -> both

    So the repeated form the workflows used to be taught is not a filter
    here, it is the last flag winning -- a silent narrowing rather than a
    refusal, which is the failure this check exists to prevent. The hint
    below therefore names the COMMA form, and :func:`join_status_values`
    rewrites repeated flags into it so callers keep working either way.
    """
    for value in status_values(args):
        parts = [p.strip() for p in value.split(",")]
        if parts and all(p in STATUSES for p in parts):
            continue
        hint = ""
        if "," in value or " " in value:
            unknown = [p for p in parts if p not in STATUSES]
            hint = (
                f" — every comma-separated part must be a status "
                f"(unknown: {', '.join(unknown)}). bd joins several "
                f"statuses with a COMMA: '--status open,in_progress'"
            )
        raise BeadsError(
            f"unknown status {value!r}{hint}; "
            f"valid: {', '.join(STATUSES)}"
        )


def _strip_status_values(args: List[str], spans: List[tuple]) -> List[str]:
    """``args`` with each ``--status`` value stripped in place.

    ``spans`` are ``(index, words consumed, value)`` as
    :func:`join_status_values` collects them. The flag spelling is kept
    verbatim (``--status``, ``-s``, ``--status=``, ``-s=``) -- only the value
    changes -- so an argv a person wrote keeps its shape.

    Returns ``args`` unchanged when every value is already stripped, which is
    the common case.
    """
    changed = False
    out = list(args)
    for idx, width, value in spans:
        stripped = value.strip()
        if stripped == value:
            continue
        changed = True
        if width == 2:
            out[idx + 1] = stripped
        else:
            token = out[idx]
            if token.startswith("--status="):
                out[idx] = "--status=" + stripped
            else:
                # ``-sV`` or ``-s=V``: keep the prefix the caller used.
                prefix = token[:2] + ("=" if token[2:3] == "=" else "")
                out[idx] = prefix + stripped
    return out if changed else list(args)


def join_status_values(args: List[str]) -> List[str]:
    """``args`` with repeated ``--status``/``-s`` collapsed into one comma value.

    ``bd`` silently keeps only the LAST ``--status`` (its own help says so,
    and it was measured: one open and one closed issue, ``--status open
    --status closed --all`` answered only the closed one). Every workflow in
    this repository is written with the repeated form -- it is what ``br``
    required -- so the rewrite happens here, once, rather than in twenty
    chart passages.

    Placement: the joined flag goes where the FIRST one was, so an argument
    order a person wrote stays in that order. Values are de-duplicated in
    the order given, and a value that is already a comma list is merged into
    the same list. Every other word is untouched.

    Only for the verbs where ``--status`` is a FILTER -- ``list``, ``ready``,
    ``search``. On ``create``/``update`` the flag SETS a status, so a repeat
    is a mistake rather than a filter and joining it would ask bd to store
    the literal ``open,closed``. Those keep their argv as written and
    :func:`check_statuses` has already refused any value that is not one
    status.

    Nothing is rewritten when there is at most one ``--status`` token whose
    value is already canonical, so the common call is byte-identical to what
    the caller wrote.

    A single value that is NOT canonical (``" open"``, ``"open, closed"``) is
    rewritten on EVERY verb, not only the filter ones. :func:`check_statuses`
    judges the STRIPPED parts and the caller passed the original, so a value
    that passed the check reached bd in a spelling bd does not accept.
    Measured on 1.3.4 against a scratch board (every rc read without a pipe):

    ==========================================  ==================================
    command                                     what bd did
    ==========================================  ==================================
    ``count --status "open, closed"``           rc=0 ``{"count": 0}``
    ``count --status " open"``                  rc=0 ``{"count": 0}``
    ``count --status "open"`` (truth: 1 open)   rc=0 ``{"count": 1}``
    ``list --status "open, closed"``            rc=0, both rows -- the space is
                                                tolerated here
    ``list --status " open"``                   rc=0, the open row
    ``create --title a --status " open"``       rc=1 ``Error: invalid status
                                                " open"`` (stderr without
                                                ``--json``, stdout as
                                                ``{"error": ...}`` with it)
    ==========================================  ==================================

    So ``count`` is the one that lies: it answers a NUMBER for a value it did
    not understand, and 0 is indistinguishable from an empty result. The write
    verbs and ``list`` refuse or tolerate loudly. The page's total is built
    from ``count``, which is why the normalisation matters most there -- a
    page would show rows beside a total of 0 with nothing raised.
    """
    verb = call_subcommand(args)[:1]
    is_filter = bool(verb) and verb[0] in STATUS_FILTER_VERBS
    spans: List[tuple] = []          # (index in ``args``, words consumed, value)
    i = 0
    while i < len(args):
        token = args[i]
        if token == "--":
            break
        if token in ("--status", "-s") and i + 1 < len(args):
            spans.append((i, 2, args[i + 1]))
            i += 2
            continue
        if token.startswith("--status="):
            spans.append((i, 1, token[len("--status="):]))
        elif token.startswith("-s") and not token.startswith("--") and len(token) > 2:
            spans.append((i, 1, token[2:].lstrip("=")))
        i += 1
    if not spans:
        return list(args)

    if not is_filter:
        # Write verbs: strip each value in place, keep one flag per value.
        return _strip_status_values(args, spans)

    merged: List[str] = []
    for _idx, _width, value in spans:
        for part in value.split(","):
            part = part.strip()
            if part and part not in merged:
                merged.append(part)
    if (
        len(spans) == 1
        and spans[0][2] == ",".join(merged)
    ):
        # Already canonical: leave the argv byte-identical.
        return list(args)
    joined = "--status=" + ",".join(merged)

    # Walk the original list, emitting ``joined`` where the first status
    # stood and dropping every status word after it, so an argument order a
    # person wrote stays in that order.
    dropped: set = set()
    for idx, width, _value in spans[1:]:
        dropped.update(range(idx, idx + width))
    first_index, first_width = spans[0][0], spans[0][1]
    dropped.update(range(first_index, first_index + first_width))
    out: List[str] = []
    for idx, word in enumerate(args):
        if idx == first_index:
            out.append(joined)
            continue
        if idx in dropped:
            continue
        out.append(word)
    return out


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
#:
#: ``--message``/``-m`` are NOT here although br 0.7.1 had them for ``comments
#: add``. Measured on bd 1.3.4: ``bd comments add <id> --message=x`` and
#: ``-m"- x"`` both exit 1 (``unknown flag: --message`` / ``unknown shorthand
#: flag: 'm'``), so binding a value onto them only produces a call bd refuses
#: in a different place. ``flag_text_positionals`` moves a dash-leading
#: comment body to ``-- <text>`` instead, which is the spelling that works.
TEXT_OPTIONS = (
    "--description", "-d", "--body",
    "--title",
    "--design",
    "--acceptance-criteria", "--acceptance",
    "--notes",
    "--reason", "-r",
    "--bypass-reason",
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
#: options from ``--description-file`` on are br 0.7.1's), plus **bd create**'s
#: own set read off ``bd create --help`` (1.3.4).
#:
#: The bd half is here because ``BINARY`` is ``bd``: the tables decide which
#: tokens a scan treats as option VALUES, and an option bd has that the tables
#: lack leaves its value looking like a positional. Kept WIDE over both
#: generations on purpose -- a name the running binary dropped matches no
#: token, so the cost of an extra name is nothing, while the cost of a missing
#: one is a mis-scanned call. ``test_the_option_tables_match_the_installed_br``
#: reads the live binary's help back and fails when it has an option neither
#: list names.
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
    # bd create (1.3.4) -- value-taking options it has and br did not
    "--acceptance", "--append-notes", "--body-file", "--context",
    "--design", "--design-file",
    "--event-actor", "--event-category", "--event-payload", "--event-target",
    "--graph", "--id", "--metadata", "--mol-type", "--notes", "--repo",
    "--skills", "--spec-id", "--storage-class",
    "--waits-for", "--waits-for-gate", "--wisp-type",
)
CREATE_FLAGS = GLOBAL_FLAGS + (
    "--ephemeral", "--dry-run", "--silent",
    # bd create (1.3.4) -- boolean options it has and br did not
    "--allow-empty-description", "--force", "--no-history",
    "--no-inherit-labels", "--stdin", "--validate",
)

#: And for ``br comments add`` (``br comments add --help``, br 0.2.14;
#: ``-m`` is br 0.7.1's short form of ``--message``). A missing ``-m`` was
#: not a refusal but a corruption: ``comments add <id> -m hello`` read
#: ``-m`` as the first word of a positional body and was rewritten to
#: ``--message=-m hello``.
#:
#: **``--message``/``-m`` stay listed here although bd 1.3.4 has neither.**
#: Measured: ``bd comments add <id> --message=x`` exits 1 ``unknown flag:
#: --message`` and ``-m"- x"`` exits 1 ``unknown shorthand flag: 'm'``.
#:
#: They are kept as VALUE options so the scanner still reads them as flags
#: rather than as the first words of the body. The alternative is worse:
#: dropping them makes ``comments add <id> -m "- body"`` scan as three
#: positionals and silently join ``-m`` INTO the comment text.
#:
#: They are NOT bound (``TEXT_OPTIONS`` omits them), so the call reaches bd
#: unchanged and bd refuses it loudly. That is the intended end state: a flag
#: this binary does not have fails visibly instead of being translated into
#: something else -- and ``--`` is what the caller should use, which
#: :func:`flag_text_positionals` does for a dash-leading body.
#:
#: **Every option ``bd create`` accepts and ``bd comments add`` does not is
#: carried into these tables, in the class it has on ``create``**
#: (claunch-dwstn). The first one found this way was ``--body-file``: measured
#: on bd 1.3.4, ``bd comments add <id> --body-file x`` exits 1 ``unknown flag:
#: --body-file``. Missing from this table, the flag and its path were two
#: positionals, ``comments add <id> --body-file x`` had the shape
#: :func:`flag_text_positionals` rewrites, and the call went to bd as
#: ``comments add <id> -- --body-file x`` -- which bd stored as the comment
#: TEXT. Exit 0, the file never read; 37 comments landed that way before
#: anyone noticed.
#:
#: The set is COMPUTED from the create tables, not copied by hand: a bd option
#: added there arrives here in the same class with nobody remembering this
#: file, and the class decides how many tokens the scan spends -- a boolean
#: listed as a value option eats the next word, which is usually the issue id.
#: ``test_the_comments_add_tables_carry_every_create_only_option`` pins the
#: invariant and ``...keeps_the_class_bd_gives_it`` re-derives the classes
#: from ``bd create --help``.
COMMENTS_ADD_OWN_VALUE_OPTIONS = (
    "--file", "-f",
    # ``-a`` is bd 1.3.4's short form (``bd comments add --help``); br had
    # only the long name, so it is separate here rather than an alias.
    "--author", "-a",
    "--message", "-m",
)

#: Create-only names deliberately left out, name -> reason. Empty today:
#: ``comments add`` has none of them, so every one is safe to scan as an
#: option and none is safe to leave as text. A name goes here with a reason,
#: and the invariant test makes this the one place a gap can be declared.
COMMENTS_ADD_EXCEPTIONS: dict[str, str] = {}

CREATE_ONLY_VALUE_OPTIONS = tuple(
    name for name in CREATE_VALUE_OPTIONS
    if name not in COMMENTS_ADD_OWN_VALUE_OPTIONS
    and name not in GLOBAL_VALUE_OPTIONS
    and name not in COMMENTS_ADD_EXCEPTIONS
)
CREATE_ONLY_FLAGS = tuple(
    name for name in CREATE_FLAGS
    if name not in GLOBAL_FLAGS
    and name not in COMMENTS_ADD_OWN_VALUE_OPTIONS
    and name not in CREATE_VALUE_OPTIONS
    and name not in COMMENTS_ADD_EXCEPTIONS
)

COMMENTS_ADD_VALUE_OPTIONS = (
    GLOBAL_VALUE_OPTIONS + COMMENTS_ADD_OWN_VALUE_OPTIONS + CREATE_ONLY_VALUE_OPTIONS
)
COMMENTS_ADD_FLAGS = GLOBAL_FLAGS + CREATE_ONLY_FLAGS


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


#: The refusal for a ``comments add`` positional that begins with ``--``. It
#: has to carry the way out: the callers who hit this believed the call
#: succeeded (the text was stored as a flag and its value), so the first
#: refusal they see is the first explanation they get. Both spellings that
#: work are named -- the text after a ``--`` separator, or ``-f <file>``.
_LONG_OPTION_REFUSAL = (
    "comments add: {name} is not an option bd has, and reading it as text "
    "would store the flag and its value AS the comment. If it is the text you "
    "meant, put it after '--' (claunch beads comments add <id> -- \"{name} "
    "...\") or pass it with -f <file>."
)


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

    **A ``comments add`` text slot that begins with ``--`` is refused, not
    moved** (:data:`_LONG_OPTION_REFUSAL`). Moving it is what stores it: the
    destination for this subcommand is ``-- <text>``, so the moved call looks
    exactly like a comment whose body is a flag and its value, and bd stores
    it (claunch-dwstn). The tables above cannot prevent this -- a misspelled
    name is in no table by definition -- and no body on the board this was
    measured against begins with ``--`` (71 do, and every one is a flag name;
    the ordinary dash-leading body is ``- branch: x``, one dash). ``create``
    is untouched: its destination is ``--title=``, where a ``--``-leading
    title is a plain value.

    Text in several positionals is joined with one space, which is what
    ``br`` itself does with them (``comments add <id> "alpha" "beta"``
    stores ``"alpha beta"``).
    """
    if args[:1] == ["create"]:
        head, flag = 1, "--title"
        value_options, flags = CREATE_VALUE_OPTIONS, CREATE_FLAGS
        id_first = False
    elif args[:2] == ["comments", "add"]:
        head, flag = 2, None      # bd has no --message; ``--`` carries it
        value_options, flags = COMMENTS_ADD_VALUE_OPTIONS, COMMENTS_ADD_FLAGS
        id_first = True
    else:
        return args

    rest = args[head:]
    # The text is already somewhere else: on its own flag, or in a file.
    # ``flag`` is None for ``comments add``, where bd offers no text flag --
    # only ``--file``/``-f`` can carry it, and a call already using one is
    # left alone.
    for token in rest:
        if (flag is not None and token.split("=", 1)[0] == flag) or (
            token.split("=", 1)[0] in ("--file", "-f")
        ):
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
    if id_first:
        # ``comments add`` only: a text slot beginning with ``--`` is the
        # shape of an option this module does not know, and moving it would
        # STORE it -- bd reads ``comments add <id> -- --body-file x`` as one
        # comment whose text is ``--body-file x`` (measured). The board this
        # was written against carries 71 comments with that shape and every
        # one of them is a flag name -- 42 ``--body``, 14 ``--body-file``, 14
        # ``--text``, 1 ``--text-file`` -- with no legitimate body among them;
        # refusing costs no real body here and turns a silent loss into a
        # refusal that names the two spellings that work (claunch-dwstn).
        #
        # ``create`` is left alone: its destination is ``--title=``, where a
        # ``--``-leading title is a plain value and bd stores it.
        long_options = [rest[i] for i in text_slots if rest[i].startswith("--")]
        if long_options:
            raise BeadsError(_LONG_OPTION_REFUSAL.format(
                name=long_options[0].split("=", 1)[0]))

    joined = " ".join(rest[i] for i in text_slots)
    before = rest[: text_slots[0]]
    after = rest[text_slots[-1] + 1 :]
    if flag:
        # ``flag=value``: the spelling ``create`` needs.
        #
        # Measured on bd 1.3.4, ``bd create`` REFUSES a dash-leading
        # positional even behind ``--``:
        #
        #   bd create -- "<title>"      -> rc=1 ``title looks like a flag``
        #   bd create --type bug -- "x" -> rc=1 ``accepts at most 1 arg(s)``
        #
        # so the text has to arrive on the flag, where ``=`` makes it a value
        # whatever it starts with.
        return args[:head] + before + [f"{flag}={joined}"] + after
    # ``--`` then the text: the spelling ``comments add`` needs, because bd
    # has no ``--message`` there (measured: ``unknown flag: --message``; its
    # help offers ``-a/--author`` and ``-f/--file`` only). ``--`` works:
    #
    #   bd comments add <id> -- "- branch: x"   -> rc=0, stored verbatim
    #
    # The text goes at the END so nothing follows the ``--``: everything
    # after it becomes a positional, options included.
    return args[:head] + before + after + ["--", joined]


def repo_root(cwd: Optional[str] = None) -> Optional[Path]:
    """The directory that owns the board for ``cwd``, or ``None``.

    Git first: ``--git-common-dir`` is the one answer that is the same from
    the main checkout and from every worktree cut from it, which is exactly
    the property a single board needs. The registered workspaces are the
    fallback for a directory git does not claim — ``workspaces.owning`` was
    written for the same containment question.
    """
    here = cwd or request_context.cwd()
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

    Two rules, in this order:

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
    A directory neither rule claims has no board. There used to be a third
    rule: ``claunch-default``, the board the daemon had been filing into,
    for a directory inside that board's root. It is retired (claunch-58gv7):
    the root it was pinned to is a registered workspace on every machine
    that had one, so rule 1 already answered for every directory it covered.
    A directory outside every workspace and checkout -- a scratch directory,
    a test's temporary tree, an unrelated project -- still files nowhere,
    which keeps its issues out of a board that has nothing to do with it.
    The repository-external ``inbox`` board is reached by name, not by
    where the caller stands.

    ``None`` means no rule matched: the caller is standing somewhere no
    board can be derived from. Registering the directory as a workspace is
    what gives it one.
    """
    here = cwd or request_context.cwd()
    owner = workspaces.owning(here)
    if owner is not None:
        return beads_db.workspace_ref(owner)
    root = repo_root(here)
    if root is not None:
        beads_dir = root / BEADS_DIR
        # ``plain_ref(root).exists()`` and not a bare DB_NAME file check: a
        # board migrated to a Dolt server has ``beads.db`` as a DIRECTORY and
        # no ``embeddeddolt`` (measured 2026-11-20), so the file test said
        # "no board" about a board ``bd`` reads fine.
        if (beads_db.plain_ref(root).exists()
                or (beads_dir / JSONL_NAME).is_file()):
            return beads_db.plain_ref(root)
    return None


#: What ``bd init`` will and will not do, measured on **bd 1.3.4**, and the
#: reason creating a board is a step of its own rather than another argv in
#: :func:`plan`:
#:
#: * ``init`` **honours** ``--db``, and writes Dolt's ``embeddeddolt``
#:   directory into ``Path(--db).parent`` — not into ``<cwd>/.beads/``.
#:   Measured: ``bd --db <root>/.beads/beads.db init`` and
#:   ``bd --db <elsewhere>/inner.db init`` from the same cwd each leave
#:   ``embeddeddolt`` beside the path they were given. So naming the board's
#:   own path is enough on every layout, and nothing has to be moved after.
#:   (``br`` 0.2.14 ignored ``--db`` entirely; that is what the staging
#:   directory and the move in this module used to be for.)
#: * ``init`` **refuses** when a board is already there — ``Found existing
#:   Dolt database`` for a Dolt one, ``Found existing database`` for a br-era
#:   ``beads.db`` file. It never overwrites. Measured: one row stayed, and
#:   the second ``init`` exited 1.
#: * ``init`` discovers a board by walking UP from its cwd, so running it in
#:   a subdirectory of a root that already holds one finds that board and
#:   refuses. Measured: ``cd <root>/.claunch-board-init && bd init`` exited 1
#:   naming ``<root>/.beads/embeddeddolt``. A staging directory inside the
#:   root therefore cannot do the one job it was added for.
#:
#: The consequences are that a board is always initialised where it lives,
#: ``--db`` always names it, and :func:`create_board` refuses rather than
#: stages when one is already there.
class InitPlan(NamedTuple):
    """How to bring one board's database into being — pure, so a test can
    read it without a filesystem."""

    #: The ``bd init`` to run, and the directory to run it in.
    argv: List[str]
    cwd: str
    #: Whether this init asks for the shared server. :func:`init_plan` always
    #: answers True (claunch-f9sd1); the field stays because
    #: ``create_board`` writes both mode files from it after the fork
    #: (:func:`beads_service.write_board_mode`) and the gate window in
    #: :func:`_init_with_gate` is keyed on it.
    shared_server: bool = False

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


#: Why claunch refuses to make an embedded board, in the words every refusal
#: carries. The invariant is the user's (2026-11-20, th-820326): no board on
#: this machine runs embedded. Existing boards were moved by the migration
#: (claunch-d4z32); this sentence is what keeps NEW boards from undoing it
#: (claunch-f9sd1). The machine-wide switch that used to decide it
#: (claunch-hz61m) is gone -- a switch that can be off is a switch that made
#: ue-setup's board embedded on 2026-11-24.
EMBEDDED_REFUSAL = (
    "claunch does not create embedded beads boards -- every board on this "
    "machine reads through the one shared Dolt server (user decision "
    "2026-11-20, th-820326; claunch-f9sd1)"
)


def init_plan(
    ref: beads_db.BoardRef, *, prefix: Optional[str] = None,
    shared_server: Optional[bool] = None,
) -> InitPlan:
    """The steps that create ``ref``'s database. See the note above.

    ``bd init`` writes Dolt's ``embeddeddolt`` beside whatever ``--db``
    names, so naming the board's own path is the whole answer on every
    layout: the default one, a board pointed elsewhere in the settings, and
    a board whose root already holds a different one. Nothing is moved
    afterwards and the staging directory this module used to keep is gone.

    ``prefix`` is the issue prefix to mint under; left out, it is the
    board's own name.

    **Always ``--shared-server``** (claunch-f9sd1). Every creation path --
    ``claunch beads init --workspace``, the first ``claunch beads`` against a
    registered workspace, the rebuild from ``issues.jsonl``, the daemon's
    workspace registration and Settings button -- composes its ``bd init``
    here, so this is the one place the invariant "no embedded board" has to
    hold. Nothing is read to decide it: the machine-wide switch this used to
    consult (claunch-hz61m) answered False on a machine where nobody had
    turned it on, and that is how ue-setup's board came out embedded.

    ``shared_server`` stays for the callers that state it: ``None`` and
    ``True`` both mean the shared server, and ``False`` -- a request for an
    embedded board -- raises :class:`BeadsError` with
    :data:`EMBEDDED_REFUSAL` before anything runs.

    The flag must be allowed by :data:`BOARD_CALL_ALLOWED_FLAGS` for the
    same argv to pass the board-call policy on ``plan()``'s rebuild path.

    Two properties of that come with it, both measured:

    * **The board's side files land in ``Path(db).parent``**, not in a
      ``.beads`` directory bd makes for itself. On the default layout that
      parent IS ``.beads``, so nothing is exposed; a board pointed at
      ``<elsewhere>/inner.db`` scatters ``config.yaml``, ``metadata.json``,
      ``README.md``, ``hooks/`` and a ``.gitignore`` in ``<elsewhere>``.
      Anything that expects those under a ``.beads`` mask has to name the
      parent instead.
    * **bd discovers a board by walking UP from its cwd**, so a board inside
      the current user's home is shadowed by ``~/.beads`` when one exists
      there. Measured on this machine: a probe run under
      ``$CLAUNCH_SCRATCH`` (which is under ``~``) found
      ``~/.beads/beads.db`` -- a br-era SQLite file -- and refused. Probes
      of this axis have to run outside the home directory.
    """
    if shared_server is False:
        raise BeadsError(
            f"refusing to create board {ref.name} embedded: "
            f"{EMBEDDED_REFUSAL}"
        )
    return InitPlan(
        argv=[
            BINARY, "--db", str(ref.db),
            "init", "--prefix", prefix or beads_db.prefix_for(ref.name),
            "--shared-server",
        ],
        cwd=str(Path(ref.root)),
        shared_server=True,
    )


def move_db(src: str, dst: str) -> None:
    """Move a database and its SQLite sidecars onto ``dst``.

    No longer part of board creation: ``bd init`` writes the board where the
    path it is given names it (see :class:`InitPlan`). Kept because the
    br-era layout still has to be movable by hand, and ``br`` boards that
    are still around carry sidecars ``shutil.move`` alone would leave.
    """
    shutil.move(src, dst)
    for suffix in DB_SIDECARS:
        beside = Path(src + suffix)
        if beside.is_file():
            shutil.move(str(beside), dst + suffix)


#: The issue types claunch writes that ``bd`` does not know by itself.
#:
#: Measured on bd 1.3.4: ``bd create --type doc`` and ``--type question``
#: both exit 1 with ``invalid issue type``. ``task``, ``bug``, ``epic``,
#: ``feature``, ``chore``, ``spike`` and ``decision`` are built in. This
#: board carries all of them -- 16 ``doc`` and 1 ``question`` in 3,371 rows
#: when this was measured -- so an import that does not declare these two
#: aborts on the first such row.
BD_TYPES_CUSTOM = "doc,question"

#: The statuses claunch writes that ``bd`` does not know by itself.
#:
#: Read off ``bd list --status <s>`` on 1.3.4, which names its own set when
#: it refuses: ``open, in_progress, blocked, deferred, closed, pinned,
#: hooked``. Of :data:`STATUSES`, ``in_ready``, ``in_review``, ``draft`` and
#: ``tombstone`` are absent, so a ``--status`` filter naming one of them
#: exits 1 until the board declares it:
#:
#:     $ bd list --status in_review --json
#:     Error: invalid status "in_review" (valid: open, in_progress, ...)
#:
#: ``tombstone`` is declared although ``bd import`` skips rows that carry
#: it (see :func:`import_plan`): the status still has to be usable by
#: ``bd update --status tombstone`` and readable by the ``--status`` filter
#: the workflows use, and both of those need the declaration.
BD_STATUS_CUSTOM = "in_ready,in_review,draft,tombstone"

#: The statuses ``bd`` knows without being told, measured on 1.3.4 with
#: ``bd statuses`` on a board with no ``status.custom`` configured:
#:
#: ============  ==============================================
#: open          [active]  Available to work (default)
#: in_progress   [wip   ]  Actively being worked on
#: blocked       [wip   ]  Blocked by a dependency
#: deferred      [frozen]  Deliberately put on ice for later
#: closed        [done  ]  Completed
#: pinned        [frozen]  Persistent, stays open indefinitely
#: hooked        [wip   ]  Attached to an agent's hook
#: ============  ==============================================
#:
#: ``hooked`` is here although neither :data:`PROTOCOL_STATUSES` nor
#: :data:`UNUSED_BR_STATUSES` names it -- it is the one value ``bd`` can hold
#: that this list has to carry from elsewhere, so that the daemon's API filter
#: does not refuse to ask about a status the board can actually be in.
BD_BUILTIN_STATUSES = (
    "open", "in_progress", "blocked", "deferred",
    "closed", "pinned", "hooked",
)


def config_plan(ref: beads_db.BoardRef) -> List[List[str]]:
    """The ``bd config set`` calls that declare what claunch writes.

    Split out of :func:`import_plan` because it is needed in two places and
    for the same reason both times: a ``bd`` board that does not declare
    these refuses the very values claunch stores. A fresh board needs it
    (:func:`create_board`) and a rebuilt one needs it (:func:`import_plan`),
    and the rebuild needs it BEFORE the import because the importer validates
    each row against the declaration.

    See :data:`BD_TYPES_CUSTOM` and :data:`BD_STATUS_CUSTOM` for the
    measurements behind each value.
    """
    db = str(ref.db)
    return [
        [BINARY, "--db", db, "config", "set", "types.custom", BD_TYPES_CUSTOM],
        [BINARY, "--db", db, "config", "set", "status.custom", BD_STATUS_CUSTOM],
    ]


def declared_statuses(ref: beads_db.BoardRef, runner) -> Optional[List[str]]:
    """The custom statuses ``ref``'s board already declares, or ``None``.

    ``None`` means the question could not be asked -- no board there, or a
    ``bd`` old enough not to know the key. Callers treat it as "nothing
    declared", which costs one idempotent ``config set`` and cannot silently
    skip a declaration that was needed.

    bd stores this in the DATABASE (``bd config set`` writes no
    ``config.yaml`` line; measured), so it cannot be read as a file the way
    :func:`policy_state` reads ``policy.yaml``. It is a ``bd`` invocation,
    which is why callers that can afford it cache the answer.

    The value bd accepts is comma-separated: ``in_ready,in_review``. It also
    accepts a ``name:state`` pair per entry, which the import path uses; both
    are read here as "is this name declared".
    """
    code, out, err = runner(
        [BINARY, "--db", str(ref.db), "config", "get", "status.custom"],
        str(Path(ref.root)),
    )
    text = (out or "").strip()
    if code != 0 or not text or "not set" in text.lower():
        return None
    names = [part.split(":", 1)[0].strip() for part in text.split(",")]
    return [name for name in names if name]


def declaration_commands(ref: beads_db.BoardRef, runner) -> List[List[str]]:
    """The ``config set`` calls ``ref``'s board still needs, in order.

    Asked of the board rather than assumed: ``bd config get`` answers
    ``<value>`` when set and ``<key> (not set)`` with exit 0 when not, so a
    board claunch set up earlier is not declared to twice, and a board that
    never was is. Measured on 1.3.4 -- ``get`` exits 0 in BOTH cases, which
    is why the value text is what the decision reads.

    Why this is not :func:`ensure_policy` any more: ``bd`` does not read
    ``policy.yaml`` at all. Measured: a board with a ``workflow.statuses``
    document in ``.beads/policy.yaml`` still answers ``Error: invalid status
    "in_review" (valid: open, in_progress, blocked, deferred, closed, pinned,
    hooked)``, while the same board after ``bd config set status.custom``
    answers ``[]`` with exit 0. So on this backend the file is inert, and a
    ``--status in_review`` filter would fail on every board claunch did not
    itself rebuild.
    """
    missing: List[List[str]] = []
    db = str(ref.db)
    declared = declared_statuses(ref, runner)
    have_statuses = set(declared or ())
    wanted_statuses = [s for s in BD_STATUS_CUSTOM.split(",") if s]
    if not all(s in have_statuses for s in wanted_statuses):
        # **The UNION, never the bare default.** ``bd config set`` REPLACES
        # the key, so writing ``BD_STATUS_CUSTOM`` on a board that declared
        # statuses of its own would delete them -- silently, and with the
        # board's ``--status`` filters failing afterwards. Measured
        # 2026-11-20 on a board declaring ``triage``: the old value was gone
        # after a plain set.
        #
        # ``declared is None`` (could not be read) falls back to the default
        # alone rather than to an empty union: the caller is about to compare
        # a migrated board against the backup, and a merged list invented
        # from a failed read would declare statuses nobody wrote.
        merged = list(dict.fromkeys(
            list(declared or ()) + wanted_statuses))
        missing.append([BINARY, "--db", db, "config", "set",
                        "status.custom", ",".join(merged)])
    code, out, _ = runner(
        [BINARY, "--db", db, "config", "get", "types.custom"],
        str(Path(ref.root)),
    )
    text = (out or "").strip()
    have_types = set() if code != 0 or "not set" in text.lower() else {
        t.split(":", 1)[0].strip() for t in text.split(",") if t.strip()
    }
    if not all(t in have_types for t in BD_TYPES_CUSTOM.split(",") if t):
        missing.append([BINARY, "--db", db, "config", "set",
                        "types.custom", BD_TYPES_CUSTOM])
    return missing


def import_plan(ref: beads_db.BoardRef) -> List[List[str]]:
    """The ``bd`` invocations that fill an EMPTY board from its JSONL.

    The single place this sequence is written. It is three steps on top of
    :func:`config_plan`, and each one is here because the sequence fails
    without it:

    1. **the declarations** (:func:`config_plan`) -- without them the import
       aborts at the first ``doc``/``question`` row or the first
       ``in_review`` one.
    2. ``import --allow-stale -i <jsonl>`` -- ``--allow-stale`` is required
       to restore a snapshot older than what the board already holds, which
       is what a rebuild is. The file is named explicitly rather than left
       to ``import.path``: measured on 1.3.4, a bare ``bd import`` reads the
       default JSONL only when stdin is not a terminal and otherwise exits 1
       with ``stdin is redirected, but without "-" ...``, so the bare form
       behaves differently under the daemon and under a person's shell.
    3. ``dolt commit`` -- the flush point when ``dolt.auto-commit`` is
       ``off``. It answers ``Nothing to commit.`` under the default ``on``,
       which is a no-op rather than an error (measured).

    **Measured limit, and it is the migration's problem, not this
    function's:** ``bd import`` SKIPS rows whose status is ``tombstone``
    (its own help says so, and measured: a 3-row file with two tombstones
    imported 1). So a board rebuilt through here loses its tombstones --
    8 of them on the ``claunch`` board when this was measured. Restoring
    them needs a second pass that imports those rows as ``closed`` and then
    moves them with ``bd update <id> --status tombstone``, which is
    measured to work once ``status.custom`` names ``tombstone``. That pass
    rewrites the input, so it does not belong in a pure composer; it is
    named here because a rebuild that silently drops them is the failure
    this note exists to prevent.

    ``--db`` points at ``<root>/.beads/beads.db``, a path ``bd`` accepts
    although no such file exists: measured on 1.3.4, ``--db`` selects the
    board by walking UP from the given path for a ``.beads`` directory, so
    the default layout works and a board relocated outside ``.beads`` does
    not (``bd --db <elsewhere>/inner.db`` answered ``[]``, falling back to
    an unrelated workspace). A relocated board therefore cannot be filled
    through this path at all -- :func:`init_plan`'s staging move is the
    br-era answer, and the bd-era one is still open.

    ``init`` is deliberately NOT here: it is :func:`init_plan`'s, so a
    caller that already has a board (``init_board`` calls
    :func:`create_board` first) does not run it twice, and a caller that
    does not (``plan``'s rebuild) puts the two lists side by side. Both
    call this one function for this half.

    **Do not judge a migration by ``bd import``'s ``created``.** That number
    has two definitions inside ``bd``: ``assembleImportResult``
    (``cmd/bd/import_shared.go:267``) counts every row left in ``filtered``,
    tie rows included, while the dry-run classifier
    (``import_shared.go:1121``) uses ``plan.NewCount``, which excludes them.
    Measured on 1.3.4 with one tie row: ``--dry-run`` answered
    ``created: 0`` and the real run ``created: 1`` for the same file. The
    difference is accounting, not loss. The values a mode-switch migration
    may judge on are ``stale_skipped_ids`` and ``tie_kept_local_ids``;
    tombstones appear in neither, so they are counted from the dump side
    (see the tombstone note above). Nothing in this module reads ``created``
    out of ``bd``'s answer today — this note is here so the migration does
    not start.
    """
    db = str(ref.db)
    jsonl = Path(ref.db).parent / JSONL_NAME
    return config_plan(ref) + [
        [BINARY, "--db", db, "import", "--allow-stale", "-i", str(jsonl)],
        [BINARY, "--db", db, "dolt", "commit"],
    ]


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


def _warn_if_board_is_not_on_the_server(ref: beads_db.BoardRef) -> None:
    """One ``warn:`` line when an existing board is not on the shared server
    -- and silence in every other case.

    **Reads the board, not the switch, for what the board IS.** The answer
    comes from ``metadata.json`` (``beads_service.board_uses_shared_server``),
    because that is what ``bd init`` actually established; ``config.yaml``
    only carries the request.

    **Two silences, each deliberate:**

    * the board IS on the server -- nothing to report;
    * the board cannot say what it is (no ``metadata.json``, unreadable
      JSON) -- ``board_uses_shared_server`` answers False for that, but a
      board that cannot describe itself is not evidence of a mismatch, and a
      warning printed on every command of a half-written board would be
      noise that trains operators to ignore the line.
    """
    beads_dir = Path(ref.root) / BEADS_DIR
    if not (beads_dir / "metadata.json").is_file():
        return
    mode = beads_service.board_board_mode(beads_dir)
    if mode == beads_service.BOARD_SERVER:
        return
    if mode == beads_service.BOARD_MODE_MISMATCH:
        # The two files disagree, so which one is wrong is what an operator
        # has to be told; "embedded" would send them looking at the wrong
        # half, and silence would leave bd and claunch believing different
        # things about one board (claunch-d4z32).
        print(
            f"warn: board {ref.name} is in a mixed state -- its "
            f"metadata.json and config.yaml disagree about whether it reads "
            f"through the shared server, so bd and claunch will act on "
            f"different beliefs. It was left alone. Settle it before "
            f"migrating: the migration's comparison step reports both "
            f"files (see claunch-e0sop)",
            file=sys.stderr,
        )
        return
    print(
        f"warn: board {ref.name} already exists and is embedded, so it was "
        f"left alone; claunch creates every new board on the shared server, "
        f"but moving an existing one is a migration, not this command "
        f"('claunch beads migrate', see claunch-e0sop)",
        file=sys.stderr,
    )


def create_board(
    ref: beads_db.BoardRef, runner, *, prefix: Optional[str] = None,
    declare: bool = True, shared_server: Optional[bool] = None,
    pauser=None,
) -> None:
    """Create ``ref``'s database. ``runner(argv, cwd)`` -> ``(code, out, err)``.

    The filesystem half of :func:`init_plan`: make the directory the board
    needs and run the ``init`` there. A non-zero exit raises
    :class:`BeadsError` with ``bd``'s own words.

    A board that is already there is not created again: ``bd init`` refuses
    that outright (``Found existing Dolt database``, measured — it never
    overwrites), and every caller here asks only because it believes the
    board is missing. :func:`beads_db.BoardRef.exists` is the judgement used,
    so a Dolt board counts as present even though it has no ``beads.db``
    file.

    ``declare=False`` skips the status/type declaration at the end, for a
    caller that is about to run :func:`import_plan` — that composes the same
    two ``bd config set`` calls, and running both would declare them twice.

    **Every board it makes is on the shared server** (:func:`init_plan`,
    claunch-f9sd1). Both automatic-creation paths -- the CLI's ``run()`` and
    the daemon's ``beads.py`` -- reach a new board through here; a caller
    passing ``shared_server=False`` is refused before the directory is made.

    **A board that is already embedded gets one warning and nothing else**
    (user decision th-820326 m-7bdc60e8, claunch-hz61m: option (ii)).
    ``bd init`` refuses an existing board, and migrating one is a separate,
    approved step (``claunch-e0sop``). So the charge here is to make the gap
    VISIBLE. It is stderr and not a refusal: an operator who cannot use the
    board at all is worse off than one who is told.
    """
    if ref.exists():
        _warn_if_board_is_not_on_the_server(ref)
        return
    # Refused before the directory is made: a request for an embedded board
    # leaves nothing behind (claunch-f9sd1).
    plan_ = init_plan(ref, prefix=prefix, shared_server=shared_server)
    # Before the directory is made, for the same reason as the refusal above
    # (claunch-r59y7): a board nothing keeps reachable is not made at all.
    if plan_.shared_server:
        require_supervisor(ref.root)
    Path(ref.root).mkdir(parents=True, exist_ok=True)
    Path(ref.db).parent.mkdir(parents=True, exist_ok=True)
    made_on_server = plan_.shared_server
    code, out, err = _init_with_gate(plan_, runner, pauser=pauser)
    if code != 0:
        raise BeadsError(
            f"creating the board {ref.name} at {ref.db} failed: "
            f"{(err or out or '').strip()}"
        )
    # BOTH mode files, from the one writer. `bd init --shared-server` does
    # write both itself (measured), but the embedded case leaves metadata
    # saying "embedded" and no yaml key -- and the invariant this issue is
    # about is that the two files never disagree, whichever mode the board
    # came out in. Writing it here, rather than in each caller, is what
    # makes "one writer" true for the CLI path, the daemon path and the
    # rebuild path alike.
    beads_service.write_board_mode(Path(ref.root) / BEADS_DIR,
                                   shared_server=made_on_server)
    if not declare:
        return
    # A board this tool made answers its own workflows' status filters from
    # its first command. The declaration is ``bd config set`` now, not the
    # ``policy.yaml`` this used to write -- see :func:`declaration_commands`
    # for the measurement that made the file inert. Unconditional rather
    # than read-then-write: the board was made one line ago, so it declares
    # nothing yet.
    for cmd in config_plan(ref):
        code, out, err = runner(cmd, str(Path(ref.root)))
        if code != 0:
            raise BeadsError(
                f"declaring {BD_STATUS_CUSTOM} on the new board {ref.name} "
                f"failed at {' '.join(cmd[3:])}: {(err or out or '').strip()}"
            )
    # Kept for the file's own readers (a br-era checkout, and the Settings
    # page's state report); bd ignores it, which is why the lines above are
    # what actually makes the statuses usable.
    ensure_policy(Path(ref.root) / BEADS_DIR)


def require_supervisor(root) -> None:
    """Refuse a shared-server ``bd init`` when no ``claunch beads service``
    supervisor is running and one cannot be started (claunch-r59y7).

    :func:`beads_service.ensure_supervisor` starts one when nobody holds the
    lock; this turns its refusal into :class:`BeadsError`, so the CLI prints
    it and the Settings page's Init button answers 409. Called before
    anything is written, so a refused board leaves nothing behind.
    """
    why = beads_service.ensure_supervisor(Path(root))
    if why is not None:
        raise BeadsError(f"not creating a shared-server board: {why}")


def creates_shared_board(cmd) -> bool:
    """Whether one composed command is a shared-server ``bd init`` -- the
    passthrough ``claunch beads init`` and :func:`plan`'s rebuild both put
    one in their command list, and their executors ask this before running
    it."""
    words = list(cmd)[1:]
    # The global flags plan() puts before the verb, each with its value.
    while len(words) >= 2 and words[0] in ("--db", "--actor"):
        words = words[2:]
    return (words[:1] == ["init"]
            and any(w == "--shared-server" or w.startswith("--shared-server=")
                    for w in words))


def _init_with_gate(plan_, runner, *, pauser=None):
    """Run one ``bd init`` through the shared-server gate window.

    **Only a shared-server init gets a window.** An embedded init does not
    take ``dolt.gate.lock`` at all, so pausing serves for it would stop
    working boards to protect a lock nobody is waiting on. ``pauser`` is
    also honoured only when the caller supplies one: a caller with no daemon
    to ask passes nothing and gets a plain ``runner`` call, which is what
    every existing test and the ``--foreground`` shape do.

    The refusal is bd's own sentence, matched by
    :func:`beads_gate.is_refusal`; anything else is a real failure and is
    returned on the first try rather than waited out.
    """
    from . import beads_gate

    if not plan_.shared_server:
        return runner(plan_.argv, plan_.cwd)
    pauser = pauser or beads_gate.pauser_for_cli()
    try:
        return beads_gate.run_init(
            lambda: runner(plan_.argv, plan_.cwd), pauser=pauser)
    except beads_gate.GateRefused as exc:
        return 1, "", str(exc)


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


def _migrate():
    """``beads_board_migrate``, imported where it is needed.

    A module-level import would be circular: that module imports this one for
    ``BINARY`` and the declaration helpers. Everything the rebuild path needs
    from it is a pure function over rows, so the late import costs nothing.
    """
    from . import beads_board_migrate

    return beads_board_migrate


def _read_jsonl_rows(path: Path) -> List[dict]:
    """The rows of an export file, skipping blank lines.

    Unparseable lines are skipped rather than raised: ``bd import`` is the
    authority on what a file contains and it reports its own refusal with the
    line number, so a rebuild that dies here would replace bd's message with
    a worse one. A file this cannot read is a file bd will refuse too.
    """
    rows: List[dict] = []
    try:
        fh = Path(path).open(encoding="utf-8")
    except OSError:
        return rows
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def _compare_rebuild(ref: beads_db.BoardRef, runner, beads_dir: Path,
                     rows: List[dict], expected: dict) -> dict:
    """Hold the rebuilt board to ``expected`` on the three rebuild axes.

    **The after side is read from the export, not from ``dep list``.** Three
    measurements make that the right instrument (2026-11-21):

    * a bd board's ``bd export --all`` carried every edge ``bd dep list`` did
      on a fixture with all four dependency types, compared element by
      element — the export is not the br-era export whose ``dependencies``
      array under-reports;
    * ``dep list`` costs one board invocation per 40 ids (~2.5s each on this
      repository's board), and ``init_board`` is also the daemon's auto-init
      handler, where minutes inside one HTTP request is a different bug;
    * the export is the same read the BEFORE side came from, so the two
      numbers describe the same population.

    Raises :class:`BeadsError` on any axis that is short. Returns what it
    measured, including the two counts that are REPORTED rather than failed —
    tombstoned rows and the edges that touched them (user decision
    th-820326 m-e7f2f85a: tombstones need not be preserved).
    """
    migrate = _migrate()
    after_rows = migrate.export_rows(beads_dir, runner)
    after = migrate.rebuild_axes(after_rows)
    diff = migrate.compare_rebuild_axes(expected, after)
    dropped = migrate.count_tombstones(rows)
    dropped_edges = migrate.edges_lost_with_tombstones(rows)
    report = {
        "before": dict(expected),
        "after": dict(after),
        "dropped": dropped,
        "dropped_edges": dropped_edges,
    }
    if any(diff.values()):
        raise BeadsError(
            f"the board {ref.name} rebuilt from {JSONL_NAME} does not match "
            f"what the file holds: {diff} (before {expected}, after {after}). "
            f"The board was left in place so the difference can be read; "
            f"import the file again with "
            f"'bd --db {ref.db} import --allow-stale -i "
            f"{(beads_dir / JSONL_NAME)}' once the cause is known."
        )
    return report


def init_board(ref: beads_db.BoardRef, runner, *,
               shared_server: Optional[bool] = None) -> dict:
    """Set ``ref``'s board up in full; what changed comes back.

    ``claunch beads init --workspace <name>`` and the Settings page's button
    both land here, so a board set up either way is the same board:

    1. the database, made with ``bd init`` (:func:`create_board`) when the
       board is not there. A checkout that carries ``issues.jsonl`` without a
       database — a fresh clone — is rebuilt from it rather than started
       empty, under the prefix its ids already carry (:func:`issue_prefix`),
       the same rebuild :func:`plan` runs and the same steps
       (:func:`import_plan`);
    2. the ``policy.yaml`` declaring :data:`CUSTOM_STATUSES`
       (:func:`ensure_policy`);
    3. the ``.gitignore`` lines for br 0.7's files (:func:`ensure_gitignore`).

    Step 1 is skipped when the board is already there, which ``bd init``
    would refuse anyway. A board THIS call made is declared by
    :func:`create_board`; a board that was already there is declared here,
    by asking it first (:func:`declaration_commands`) so a set-up board is
    not written to again. On the rebuild path ``create_board`` is called
    with ``declare=False`` because :func:`import_plan` opens with the same
    two ``config set`` calls.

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
    compare = None
    if not before["database"]:
        if (beads_dir / JSONL_NAME).is_file():
            prefix = issue_prefix(beads_dir, root)
            # What the file holds, read BEFORE bd touches anything: the
            # compare below is against this. A replay that reports "the same
            # as itself" would pass on any board, so the read has to be of
            # the input rather than of the board the rebuild just made.
            rows = _read_jsonl_rows(beads_dir / JSONL_NAME)
            expected = _migrate().rebuild_axes(rows)
            # ``declare=False``: ``import_plan`` below starts with the same
            # ``config_plan(ref)``, so declaring here too would write both
            # keys twice. Measured argv order without it: init, config,
            # config, config, config, import, dolt commit.
            create_board(ref, runner, prefix=prefix, declare=False,
                         shared_server=shared_server)
            # The empty ``beads.db`` DIRECTORY a shared-server init leaves at
            # the ``--db`` pin, removed at the one moment it is known to be a
            # shell: right after the init that made it. ``rmdir`` refuses a
            # populated directory, so a real board cannot be lost to it.
            _migrate().discard_empty_db_dir(Path(ref.db))
            for cmd in import_plan(ref):
                code, out, err = runner(cmd, str(root))
                if code != 0:
                    raise BeadsError(
                        f"rebuilding the board {ref.name} from {JSONL_NAME} "
                        f"failed at {' '.join(cmd[3:])}: "
                        f"{(err or out or '').strip()}"
                    )
            compare = _compare_rebuild(ref, runner, beads_dir, rows, expected)
            imported = True
        else:
            prefix = beads_db.prefix_for(ref.name)
            create_board(ref, runner, prefix=prefix,
                         shared_server=shared_server)
    ensure_policy(beads_dir)
    ensure_gitignore(beads_dir)
    # The declaration bd actually reads. Only for a board that was ALREADY
    # there: a board this call just made got its declaration from
    # :func:`create_board`, and asking anyway would write the same two keys
    # twice on the common first-run path. Asking is two board invocations.
    if before["database"]:
        for cmd in declaration_commands(ref, runner):
            code, out, err = runner(cmd, str(root))
            if code != 0:
                raise BeadsError(
                    f"declaring {BD_STATUS_CUSTOM} on board {ref.name} "
                    f"failed at {' '.join(cmd[3:])}: "
                    f"{(err or out or '').strip()}"
                )
    after = setup_state(ref)
    answer = {
        "created": not before["database"] and after["database"],
        "imported": imported,
        "prefix": prefix,
        "policy": before["policy"] != after["policy"],
        "gitignore": before["gitignore"] != after["gitignore"],
        "state": after,
    }
    if compare is not None:
        answer["compare"] = compare
    return answer


def board_named(name: str, cwd: Optional[str] = None) -> Optional[beads_db.BoardRef]:
    """The board called ``name`` — a registered workspace's, or a listed
    repository-external board such as ``inbox`` — or ``None``.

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


def autocreatable(ref: beads_db.BoardRef, doc: Optional[dict] = None) -> bool:
    """Whether a missing database for ``ref`` may be created on the spot.

    Only a registered workspace qualifies. Registering a directory is the
    operator saying a board belongs there, so the first command that needs
    one may build it.

    Three kinds of root are left out. A plain repository root is wherever the
    caller happened to be standing, and a typo there must not grow a board
    of its own — that refusal is the one :func:`plan` has always given.
    A repository-external board (``inbox``) has no workspace and is left out
    too: it is created by whoever pins it, not by the first command that
    happens to name it.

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
    return beads_db.remote_host(ref.name, doc) is None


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

    Creating a board that does not exist yet is NOT here: ``bd init``
    decides where its board goes by the ``--db`` path's own ``.beads``
    ancestry, and a relocated board answers an unrelated workspace (see
    :func:`import_plan`), so the create is a step with a filesystem move in
    it rather than another argv (:func:`create_board`). The caller runs that
    first, for a board the operator vouched for, and what reaches this
    function is a database that exists. The rebuild case below is the one
    exception, and it is why :func:`import_plan` exists: both it and
    :func:`init_board` compose the same four steps from that one function.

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
    args = join_status_values(args)
    args = flag_text_positionals(bind_text_values(args))
    beads_dir = root / BEADS_DIR
    db = str(db) if db else str(beads_db.db_for_root(root))
    base = [BINARY, "--db", db]
    if actor and "--actor" not in args:
        base += ["--actor", actor]
    if args and args[0] == "init":
        refuse_embedded_init(args)
        return [base + args]
    if db_exists:
        return [base + args]
    if jsonl_exists:
        prefix = issue_prefix(beads_dir, root)
        ref = beads_db.BoardRef(name=root.name, db=db, root=str(root))
        # ``[init_plan(...).argv]`` -- the plan is a list of COMMANDS, and
        # ``argv`` is one command (a flat list of words). Splicing it without
        # the brackets concatenates the words into the command list, so
        # ``cmds[0]`` became ``"bd"`` and every caller indexing a command got
        # a character.
        #
        # Shared server, as every board claunch makes (claunch-f9sd1) -- the
        # same argv ``create_board`` would run for the same board.
        return (
            [init_plan(ref, prefix=prefix).argv]
            + import_plan(ref)
            + [base + args]
        )
    raise BeadsError(
        f"no board at {beads_dir} — start one at the repository root with "
        f"'claunch beads init --prefix <name>'"
    )


def refuse_embedded_init(args: List[str]) -> None:
    """Refuse a hand-typed ``init`` that would make an embedded board.

    ``claunch beads init --prefix X`` is passed to ``bd init`` as typed, and
    ``bd init`` without ``--shared-server`` makes an embedded board -- which
    is how ue-setup's board came out embedded on 2026-11-24 (claunch-f9sd1).
    The flag is REQUIRED rather than added: the operator types the mode, the
    same decision ``init --workspace`` carries (claunch-w7s0y). Other
    storage flags (``--server``, ``--proxied-server``) are the board-call
    policy's to refuse (:data:`BOARD_CALL_ALLOWED_FLAGS`).
    """
    words = args[1:]
    if any(w == "--shared-server" or w.startswith("--shared-server=")
           and w.split("=", 1)[1].lower() in ("true", "1")
           for w in words):
        return
    typed = " ".join(["claunch beads"] + list(args))
    raise BeadsError(
        f"{typed} needs --shared-server -- {EMBEDDED_REFUSAL}, and 'bd init' "
        f"without it makes an embedded board. Re-run: {typed} --shared-server"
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
            "a registered workspace (its name or directory), or a listed "
            f"board such as {beads_db.INBOX_BOARD}"
        ),
    )
    parser.add_argument("--json", action="store_true", help="answer in JSON")
    # This machine's boards read through one shared Dolt server, so a board
    # created embedded is the wrong storage mode from its first row and has
    # to be migrated afterwards. The flag is REQUIRED rather than defaulted:
    # the operator types the mode they are choosing (user decision
    # 2026-11-20T20:07 KST, claunch-w7s0y).
    parser.add_argument(
        "--shared-server", action="store_true",
        help=(
            "create the board on the machine-wide shared Dolt server. "
            "Required: a board made without it is embedded, which is a "
            "storage mode this machine does not use"
        ),
    )
    ns, rest = parser.parse_known_args(args[1:])
    if rest:
        raise BeadsError(
            f"init --workspace takes no other options (got {' '.join(rest)}) — "
            "the issue prefix is the board's name; 'claunch beads init "
            "--prefix <p>' without --workspace is br's own init"
        )
    if not ns.shared_server:
        # Refused BEFORE anything runs, and before _require_br: the point is
        # that no board gets made in the wrong mode, so nothing should be
        # attempted first. The message carries the exact command to re-run.
        raise BeadsError(
            f"init --workspace {ns.workspace} needs --shared-server — this "
            "machine's boards read through one shared Dolt server, and a "
            "board created without it is embedded (a storage mode that then "
            "has to be migrated). Re-run: claunch beads init --workspace "
            f"{ns.workspace} --shared-server"
        )
    ref = board_named(ns.workspace, cwd)
    if ref is None:
        names = [row["board"] for row in beads_db.listing(repo_root(cwd))]
        raise BeadsError(
            f"no board named {ns.workspace!r} — boards are the registered "
            "workspaces and the listed repository-external boards "
            f"({', '.join(names) or 'none yet'}); register a directory with "
            "'claunch workspace add <dir>'"
        )
    refusal = remote_board_error(ref)
    if refusal:
        raise BeadsError(refusal)
    # After the remote refusal, as in the daemon's Board.init_board: a board
    # hosted by another machine cannot be set up here whether or not bd is
    # installed, so that is the answer to give (claunch-0p37f).
    _require_br()
    result = init_board(ref, _subprocess_runner,
                        shared_server=ns.shared_server)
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


SHARED_SERVER_DESCRIPTION = (
    "How claunch MAKES boards: always on the shared Dolt server "
    "(claunch-f9sd1). This used to be a machine-wide switch; it is fixed on "
    "now, so 'status' and 'enable' answer on and 'disable' is refused. "
    "Boards that already exist are never changed by it -- moving one is "
    "'claunch beads migrate', a separate step."
)


MIGRATE_DESCRIPTION = (
    "Move an existing embedded board onto a Dolt server. Two steps: "
    "'--dry-run' prints what the board holds on each axis that gets lost "
    "(rows, comments, edges, tombstones), where the backup goes and what a "
    "rollback would run; '--execute' does it, board by board. A board that "
    "is already on a server, or whose two mode files disagree, is refused. "
    "The production target is this machine's shared server; --server-port "
    "exists so the procedure can be exercised against a throwaway server."
)


def migrate_command(args: List[str]) -> int:
    """``claunch beads migrate <board> (--dry-run | --execute)``.

    One board per invocation, deliberately. The migration's rule is "stop at
    the first board whose comparison disagrees", and a command that took a
    list would have to decide what "stop" means for the boards after it.
    """
    from . import beads_board_migrate, beads_service

    parser = argparse.ArgumentParser(
        prog="claunch beads migrate", description=MIGRATE_DESCRIPTION)
    parser.add_argument("board", metavar="BOARD",
                        help="a registered workspace's name or directory")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true",
                      help="report what would move; writes nothing")
    mode.add_argument("--execute", action="store_true",
                      help="perform the migration for this one board")
    parser.add_argument("--backup-dir", default=None, metavar="DIR",
                        help="where to put the moved board and its export "
                             "(default: <board>/.beads.migrate-<UTC>)")
    # NO --server-host/--server-port, deliberately (user decision, 21:52).
    # claunch's creation and migration paths have ONE target: this machine's
    # shared server. An address flag would be a second way to say where a
    # board goes, and the invariant ("every board is on the shared server")
    # could not be checked across two spellings. Address mode exists in
    # beads_board_migrate for the isolated exercise, which reaches it as a
    # function call inside a test, and never through this parser.
    parser.add_argument("--json", action="store_true", help="answer in JSON")
    try:
        ns = parser.parse_args(args)
    except SystemExit as exc:
        return int(exc.code or 0)

    ref = board_named(ns.board)
    if ref is None:
        raise BeadsError(f"no board named {ns.board!r}")
    _require_br()
    beads_dir = Path(ref.root) / BEADS_DIR
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_root = Path(ns.backup_dir) if ns.backup_dir else (
        Path(ref.root) / f".beads.migrate-{stamp}")

    rows = beads_board_migrate.export_rows(beads_dir)
    plan = beads_board_migrate.plan_migration(
        ref, target_host=beads_service.SHARED_HOST,
        target_port=beads_service.SHARED_PORT,
        backup_root=backup_root, export_rows=rows)

    if ns.dry_run:
        if ns.json:
            print(json.dumps(plan.as_dict(), ensure_ascii=False, indent=2))
            return 0
        print(f"board {plan.board}  [{plan.mode}]  {plan.beads_dir}")
        print(f"  target       {plan.target_host}:{plan.target_port}")
        print(f"  backup       {plan.backup_dir}")
        print(f"  export       {plan.export_path}")
        print(f"  issues       {plan.counts.issues}")
        print(f"  comments     {plan.counts.comments}")
        print(f"  edges        {plan.counts.edges}")
        print(f"  tombstones   {plan.counts.tombstones}")
        if plan.expected_losses:
            print("  expected losses:")
            for loss in plan.expected_losses:
                print(f"    - {loss}")
        else:
            print("  expected losses: none measured on this board")
        print("  rollback:")
        for step in plan.rollback:
            print(f"    - {step}")
        return 0

    # --execute. The order is the safety property: nothing is written until
    # a backup exists, the board's own non-database files are carried into
    # the rebuilt `.beads`, and the comparison runs BEFORE the mode is
    # verified -- so a failed comparison leaves the fresh board at worst
    # empty, never half-switched.
    #
    # **Any failure after the backup REVERTS the board.** The instruction is
    # "stop at the first board whose comparison disagrees, revert, report",
    # and a board left pointing at a half-built server after a failed
    # comparison is exactly what the revert is for: the operator gets one
    # board back, embedded and readable, rather than a workspace that has to
    # be diagnosed before it can be used.
    #
    # The backup moves the WHOLE `.beads`, not `embeddeddolt`: a `bd init`
    # on a directory that still describes itself refuses ("already
    # initialized", measured 2026-11-20), and the rebuild needs an empty one.
    #
    # The supervisor first (claunch-r59y7): before the backup, so a refusal
    # leaves the embedded board exactly as it was.
    require_supervisor(ref.root)
    backup_root.mkdir(parents=True, exist_ok=True)
    mover = lambda src, dst: __import__("shutil").move(src, dst)  # noqa: E731
    entries = beads_board_migrate.backup_board(
        beads_dir, Path(plan.backup_dir), mover)

    def _revert_and_report(failure: str) -> "BeadsError":
        """Put the board back and answer the error to raise.

        A revert that ITSELF fails must not hide the original failure: the
        message names both, and says where the backup still is. That is the
        one state an operator has to be told about explicitly -- a board
        neither migrated nor restored.
        """
        try:
            beads_board_migrate.revert_to_embedded(
                beads_dir, Path(plan.backup_dir), mover=mover)
        except Exception as exc:  # noqa: BLE001 - reported, not swallowed
            return BeadsError(
                f"board {plan.board}: {failure}. The revert ALSO failed "
                f"({exc}) -- the board is in neither state. The backup is "
                f"still at {plan.backup_dir}; restore it over {beads_dir} "
                f"with mv before using this board.")
        return BeadsError(
            f"board {plan.board}: {failure}. Reverted: the board is embedded "
            f"again from {plan.backup_dir}.")

    try:
        beads_board_migrate.export_rows_to_file(rows, Path(plan.export_path))
        beads_dir.mkdir(parents=True, exist_ok=True)
        # A tombstone row cannot be imported as itself -- bd SKIPS it (measured
        # 2026-11-20: "Imported 0 issues" for a file whose only row was one).
        # So those rows go in as `closed` and are moved back afterwards, and
        # the comparison stays strict: an "expected loss" allowance would hide
        # a board that quietly kept losing them (claunch-a75yp).
        tombstones = beads_board_migrate.tombstone_ids(Path(plan.export_path))
        import_path = Path(plan.export_path)
        if tombstones:
            import_path = Path(str(plan.export_path) + ".closed.jsonl")
            beads_board_migrate.rewrite_tombstones_as_closed(
                Path(plan.export_path), import_path)
        beads_board_migrate.import_into_server(
            beads_dir, import_path,
            target_host=beads_service.SHARED_HOST,
            target_port=beads_service.SHARED_PORT)
        if tombstones:
            beads_board_migrate.restore_tombstones(beads_dir, tombstones)
        carried = beads_board_migrate.carry_over(Path(plan.backup_dir),
                                                 beads_dir, mover=mover)
        after_rows = beads_board_migrate.export_rows(beads_dir)
        after = beads_board_migrate.count_board(beads_dir, after_rows)
        diff = beads_board_migrate.compare(plan.counts, after)
        if any(diff.values()):
            raise _revert_and_report(
                f"did not match after the move: {diff} (backed up entries: "
                f"{entries})")
        # bd wrote both mode files as part of the init; this only confirms
        # it (see the function's docstring for the hierarchy). A board whose
        # two files disagree is the one state a migration must not leave
        # behind, so it is a failure like any other.
        beads_board_migrate.switch_to_server(
            beads_dir, target_host=beads_service.SHARED_HOST,
            target_port=beads_service.SHARED_PORT)
    except BeadsError:
        # The compare branch's own `_revert_and_report` error: the board has
        # ALREADY been reverted, and reverting it a second time would move
        # `.beads` onto `.beads.rejected` again.
        raise
    except beads_board_migrate.MigrationError as exc:
        raise _revert_and_report(str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - any failure must revert
        # **Everything, not just the migration's own errors.** A
        # ``shutil.move`` that raises ``OSError``, a ``subprocess``
        # ``TimeoutExpired``, an ``AttributeError`` in a helper -- each
        # leaves the board exactly where this commit exists to keep it out
        # of: a new `.beads` on a half-built server with the rows in the
        # backup. The comment above claimed "any failure reverts" while the
        # code caught one type; this is the catch that makes it true.
        raise _revert_and_report(f"{type(exc).__name__}: {exc}") from exc
    if ns.json:
        print(json.dumps({"board": plan.board, "before": plan.counts.as_dict(),
                          "after": after.as_dict(), "diff": diff,
                          "carried": carried},
                         ensure_ascii=False))
        return 0
    print(f"board {plan.board}: moved to {plan.target_host}:{plan.target_port}; "
          f"counts match ({plan.counts.as_dict()}); carried {carried}")
    return 0


def shared_server_command(args: List[str]) -> int:
    """``claunch beads shared-server [enable|disable|status]``.

    Kept so the command an operator learned still answers, but there is no
    switch behind it any more (claunch-f9sd1): every board claunch makes is
    on the shared server. ``status`` and ``enable`` report that; ``disable``
    -- a request for embedded boards -- is refused with exit 1. Nothing
    reads or writes the settings file: a ``beads.shared_server`` key left
    there by the old switch is ignored.
    """
    parser = argparse.ArgumentParser(
        prog="claunch beads shared-server",
        description=SHARED_SERVER_DESCRIPTION)
    parser.add_argument(
        "action", nargs="?", default="status",
        choices=("enable", "disable", "status"),
        help="default: status")
    parser.add_argument("--json", action="store_true", help="answer in JSON")
    try:
        ns = parser.parse_args(args)
    except SystemExit as exc:
        return int(exc.code or 0)
    if ns.action == "disable":
        print(f"error: shared-server boards cannot be turned off -- "
              f"{EMBEDDED_REFUSAL}", file=sys.stderr)
        return 1
    if ns.json:
        print(json.dumps({"shared_server": True}, ensure_ascii=False))
        return 0
    print("shared-server boards: on (fixed) — every board claunch creates is "
          "made on the shared Dolt server (existing boards are unchanged)")
    return 0


def declare_for_board(ref: beads_db.BoardRef,
                      runner=None) -> List[List[str]]:
    """Run whatever :func:`declaration_commands` still needs; answer them.

    The synchronous convenience for the two doors that fork ``bd`` directly
    (this module's ``run`` and ``cflow.landing._board_rows``). Best effort
    and non-raising on a per-command failure: both callers sit in front of a
    read, and a board that cannot be written to should answer the read with
    its own words rather than with a declaration error.

    Does not ask unless a board is there: :func:`declaration_commands` costs
    two invocations, and a root with no database has nothing to declare yet.
    """
    runner = runner or _subprocess_runner
    if not ref.exists():
        return []
    commands = declaration_commands(ref, runner)
    for cmd in commands:
        try:
            runner(cmd, str(Path(ref.root)))
        except OSError:
            break
    return commands


def needs_declaration(args: Sequence[str]) -> bool:
    """Whether this argv can be refused over a status claunch could declare.

    Both refusals ``bd`` makes for an undeclared status are about a VALUE
    the command carries, so the check is the argv's own words:

    - a ``--status <value>`` (or ``-s``, or ``--status=value``) naming one
      of :data:`BD_STATUS_CUSTOM` -- ``bd list --status in_review`` exits 1
      with ``invalid status`` until the board declares it;
    - a ``create``/``update`` setting ``--type`` to one of
      :data:`BD_TYPES_CUSTOM` -- ``invalid issue type``, same shape.

    Every other command answers the same whether or not the declaration is
    there, so they cost nothing. That matters because this gates a
    subprocess: :func:`declaration_commands` runs ``bd config get`` twice
    (~1.4s measured) and the dashboard's board view is on a two-second poll.

    A command whose argv cannot be read exactly (a status given as a
    positional, a ``--type`` in a bundled short) answers True: the cost of
    asking when we did not need to is one idempotent ``config set``, and the
    cost of not asking is a refusal the caller has no way to explain.
    """
    words = list(args or ())
    if not words:
        return False
    verb = call_subcommand(words)[:1]
    custom = set(BD_STATUS_CUSTOM.split(","))
    types = set(BD_TYPES_CUSTOM.split(","))
    for value in status_values(words):
        if value in custom:
            return True
    if verb and verb[0] in ("create", "update"):
        for i, word in enumerate(words):
            name, sep, inline = word.partition("=")
            if name not in ("--type", "-t"):
                continue
            value = inline if sep else (words[i + 1] if i + 1 < len(words) else "")
            if value in types:
                return True
    return False


#: ``claunch beads --local <verb> ...``: run against this machine's own
#: database even though ``beads.remote`` sends the board elsewhere
#: (claunch-o6vb1). Reads only -- a write here would grow the very split the
#: setting exists to end; ``export`` is the reason it exists (moving a local
#: board to the host that the setting names starts from its export).
LOCAL_FLAG = "--local"
#: Verbs on the board call allow list (BOARD_CALL_ALLOWED) that work on the
#: database FILE rather than through the tracker: they have no relay form, so
#: on a remote board they are refused with what to do instead. ``import``,
#: ``doctor`` and the other file verbs are not on the allow list at all and
#: are refused before this (local and remote alike); ``init`` is answered by
#: :func:`remote_board_error`. ``export`` left this list with claunch-xd5bn:
#: the host runs it into its own temporary file and answers with the bytes
#: (``export.rows``), and :func:`run_remote_export` writes them to the ``-o``
#: path here.
LOCAL_DB_VERBS: Tuple[str, ...] = ()
#: The read verbs ``--local`` may run (``export`` included: see LOCAL_FLAG).
LOCAL_READ_VERBS = ("list", "show", "search", "export", "count", "stats", "ready",
                    "where", "comments", "dep")


def take_local_flag(args: Sequence[str]) -> Tuple[bool, List[str]]:
    """Whether ``args`` asks for ``--local``, and ``args`` without it.

    The flag is read only where br's global options are read: before the
    subcommand (:func:`call_subcommand`). From the subcommand on every word
    is the subcommand's -- a comment body or a title that is exactly
    ``--local`` reaches bd unchanged, on every host, whether or not
    ``beads.remote`` is set."""
    words = list(args or ())
    local = False
    i = 0
    while i < len(words):
        if words[i] == LOCAL_FLAG:
            del words[i]
            local = True
            continue
        rest = call_subcommand(words[i:])
        used = len(words) - i - len(rest)
        if used <= 0:
            break
        ended = "--" in words[i:i + used]
        i += used
        if ended:
            break
    return local, words


def _local_read(args: Sequence[str]) -> bool:
    """Whether ``args`` only reads (what ``--local`` may run)."""
    verb = args[0] if args else ""
    sub = args[1] if len(args) > 1 else ""
    if verb not in LOCAL_READ_VERBS:
        return False
    if verb == "comments":
        return sub != "add"
    if verb == "dep":
        return sub in ("list", "tree", "cycles")
    return True


def _caller_actor(args: Sequence[str]) -> Optional[str]:
    """The actor a call is made as: its ``--actor`` (``--actor X`` or
    ``--actor=X``), else the session (``CLAUNCH_SESSION``)."""
    words = list(args)
    for i, word in enumerate(words):
        if word == "--actor" and i + 1 < len(words):
            return words[i + 1] or None
        if word.startswith("--actor="):
            return word.split("=", 1)[1] or None
    return request_context.getenv(SESSION_ENV) or None


def _without_actor(args: Sequence[str]) -> List[str]:
    out: List[str] = []
    skip = False
    for word in args:
        if skip:
            skip = False
            continue
        if word == "--actor":
            skip = True
            continue
        if word.startswith("--actor="):
            continue
        out.append(word)
    return out


def remote_where_text(ref: beads_db.BoardRef, machine: str) -> str:
    """``claunch beads where`` for a board ``beads.remote`` hosts elsewhere."""
    local = (ref.root_path / BEADS_DIR).is_dir()
    lines = [f"{ref.root_path / BEADS_DIR if local else ref.root_path}",
             f"  board: {ref.name}",
             f"  remote: {machine} (beads.remote) -- every claunch beads call goes there "
             f"through the daemon's relay"]
    if local:
        lines.append(f"  local database: {ref.db} -- not used "
                     f"(read it with 'claunch beads {LOCAL_FLAG} <read>')")
    return "\n".join(lines)


def _remote_next_step(ref: beads_db.BoardRef, machine: str) -> str:
    """What to do when a remote board call could not be made (claunch-oyrb6.1):
    the same sentence for an unreachable daemon and a refused relay, because
    the reader's choices are the same -- bring the route back and retry, or
    ask whoever owns the setting. Retrying is safe only because nothing fell
    back to the local copy."""
    return (f"Next: check that this machine's daemon is running and linked to {machine} "
            f"('claunch beads where' shows the route), then retry the same command; "
            f"if {machine} no longer hosts board {ref.name!r}, the beads.remote entry "
            f"is the operator's to change.")


def export_target(rest: Sequence[str]) -> Optional[str]:
    """The ``-o`` path of an ``export`` argv (the words after ``export``,
    ``--json`` ignored), or ``None`` when it is not exactly the one shape the
    board call policy allows: ``-o <file>``, ``--output <file>`` or
    ``--output=<file>``."""
    words = [w for w in rest if w != "--json"]
    if len(words) == 1 and words[0].startswith("--output="):
        path = words[0][len("--output="):]
    elif len(words) == 2 and words[0] in ("-o", "--output"):
        path = words[1]
    else:
        return None
    return path if path and not path.startswith("-") else None


#: Pauses between connect attempts while the daemon is UNRESPONSIVE (alive,
#: announced, silent for one 3s observation). The last one repeats until
#: :data:`REMOTE_RECONNECT_BUDGET` is spent.
REMOTE_RECONNECT_BACKOFF = (0.5, 1.0, 2.0, 4.0)

#: How long a remote board call waits out an UNRESPONSIVE daemon before it
#: fails (claunch-apdqo): the patience ``daemon_client.ensure_running`` grants
#: the same state. One 3s observation failed two milestone integrates
#: outright while the daemon logged event-loop stalls of 1.36s and 1.48s.
REMOTE_RECONNECT_BUDGET = 15.0


def _remote_connect():
    """A client for this machine's daemon and the report of the last look.

    Only UNRESPONSIVE is looked at again: nothing has been sent yet, so a
    retry cannot write twice, and a live daemon that missed one short look is
    usually busy for a second or two. A daemon that is absent (or any other
    state) is answered at once, as before."""
    from . import daemon_client
    started = time.monotonic()
    attempts = 0
    while True:
        client, why = daemon_client.connect_with_diagnosis()
        attempts += 1
        if client is not None or why.get("state") != daemon_client.UNRESPONSIVE:
            return client, why, attempts, time.monotonic() - started
        pause = REMOTE_RECONNECT_BACKOFF[min(attempts, len(REMOTE_RECONNECT_BACKOFF)) - 1]
        remaining = REMOTE_RECONNECT_BUDGET - (time.monotonic() - started)
        if remaining <= 0:
            return None, why, attempts, time.monotonic() - started
        time.sleep(min(pause, remaining))


def _remote_post(ref: beads_db.BoardRef, machine: str, args: List[str], *, client=None):
    """POST one call to this machine's daemon for a remote board and answer
    the ``data`` it returned (bd's JSON). Raises :class:`BeadsError` when the
    daemon, the relay or the host cannot answer."""
    from . import daemon_client
    words = [w for w in _without_actor(args) if w != "--json"]
    actor = _caller_actor(args)
    if client is None:
        client, why, attempts, waited = _remote_connect()
        if client is None:
            looked = (f" (connect tried {attempts} times over {waited:.1f}s)"
                      if attempts > 1 else "")
            raise BeadsError(
                f"board {ref.name!r} is hosted by {machine} (beads.remote) and is reached "
                f"through this machine's daemon, which cannot be reached: "
                f"{daemon_client.unreachable_reason(why)}{looked}. The local board is not used "
                f"in its place and nothing was written. {_remote_next_step(ref, machine)}")
    try:
        got = client.post("/api/beads/remote/run",
                          {"root": str(ref.root_path), "args": words, "actor": actor},
                          timeout=120.0)
    except daemon_client.DaemonClientError as exc:
        raise BeadsError(
            f"board {ref.name!r} is hosted by {machine} (beads.remote) and the call did not "
            f"complete there: {exc}. The local board is not used in its place. "
            f"{_remote_next_step(ref, machine)}") from None
    return got.get("data") if isinstance(got, dict) else None


def run_remote_export(ref: beads_db.BoardRef, machine: str, args: List[str],
                      *, client=None) -> int:
    """``export -o <file>`` on a board ``beads.remote`` hosts on ``machine``
    (claunch-xd5bn): the host exports into a temporary file of its own and
    answers with the bytes (``export.rows``); they are checked against the
    size and digest they came with and written to ``<file>`` HERE, whole or
    not at all. The path never leaves this machine.

    ``args`` has passed :func:`check_call_policy` already, the same check a
    local export passes, so the shape is the allowed one; it is read again
    here only to find the path."""
    from . import file_carry
    path = export_target(args[1:])
    if path is None:
        raise BeadsError("export is allowed only as `export -o <file>`")
    data = _remote_post(ref, machine, args, client=client)
    try:
        payload = file_carry.unpack(data)
    except file_carry.CarryError as exc:
        raise BeadsError(
            f"board {ref.name!r} is hosted by {machine} (beads.remote) and its export "
            f"answer could not be used: {exc}. Nothing was written to {path}.") from None
    try:
        file_carry.write_to(path, payload)
    except OSError as exc:
        raise BeadsError(f"export: cannot write {path}: {exc}") from None
    print(f"exported board {ref.name!r} from {machine}: {len(payload)} bytes to {path}",
          file=sys.stderr)
    return 0


def run_remote(ref: beads_db.BoardRef, machine: str, args: List[str],
               *, client=None, out=None) -> int:
    """One ``claunch beads`` call on a board ``beads.remote`` hosts on
    ``machine``: sent to this machine's daemon (``POST
    /api/beads/remote/run``), which carries it over the relay as it does its
    own calls. The local ``.beads`` is never opened, and a daemon or relay
    that cannot be reached is an error -- falling back to the local database
    is the split this exists to end (claunch-o6vb1).

    The answer is bd's JSON; it is printed as JSON whether or not the call
    asked for ``--json``, because the relay answers nothing else."""
    data = _remote_post(ref, machine, args, client=client)
    print(json.dumps(data, ensure_ascii=False, indent=2), file=out or sys.stdout)
    # No backup write stamp (beads_backup.note_write): the write landed on
    # the host's database, whose own backup clock is that host's.
    return 0


def _remote_route(ref: beads_db.BoardRef, args: List[str], local: bool) -> Optional[int]:
    """The answer for a board ``beads.remote`` hosts on another machine, or
    ``None`` to run here (a local board, or ``--local`` with a read)."""
    machine = beads_db.remote_host(ref.name)
    if not machine:
        return None
    shadow = beads_db.remote_shadow(ref.name, ref.root_path, machine=machine)
    if shadow and not local:
        print(f"warning: {beads_db.remote_shadow_text(ref.name, ref.root_path, machine)}",
              file=sys.stderr)
    verb = args[0] if args else ""
    if local:
        if not shadow:
            raise BeadsError(f"{LOCAL_FLAG}: there is no local board at {ref.root_path}")
        if not _local_read(args):
            raise BeadsError(
                f"{LOCAL_FLAG} runs reads only ({', '.join(LOCAL_READ_VERBS)}); board "
                f"{ref.name!r} is hosted by {machine} (beads.remote), and a write to the "
                f"local copy would not reach it")
        return None
    if verb == "where":
        print(remote_where_text(ref, machine))
        return 0
    if verb in LOCAL_DB_VERBS:
        raise BeadsError(
            f"'{verb}' works on a database file and board {ref.name!r} is hosted by "
            f"{machine} (beads.remote): run it on that host")
    if verb == "export":
        return run_remote_export(ref, machine, args)
    return run_remote(ref, machine, args)


def run(args: List[str], cwd: Optional[str] = None, expected_db: Optional[str] = None) -> int:
    """Resolve the board for ``cwd`` and run ``br`` with ``args`` against it."""
    # Before the policy and before plan(): the long form is what both read
    # and what runs (BD_SHORTHANDS).
    args = expand_shorthand(args)
    local, args = take_local_flag(args)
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
    check_call_policy(args)
    if expected_db is None:
        ref = resolve(cwd)
    if ref is None and args[:1] == ["init"]:
        # A hand-typed ``init`` in a git checkout that holds no board yet
        # makes that checkout's board, which rule 2 of :func:`resolve` then
        # answers for. The retired ``claunch-default`` rule used to supply a
        # ref here by accident (unpinned, it was rooted at the caller's own
        # checkout), and without one the command stopped before
        # :func:`refuse_embedded_init` could say what it needs (claunch-58gv7).
        here_root = repo_root(cwd or request_context.cwd())
        if here_root is not None:
            ref = beads_db.plain_ref(here_root)
    if ref is None:
        raise BeadsError(
            "not inside a registered workspace or a git repository that "
            "holds a board — register the directory with 'claunch workspace "
            "add <dir>'"
        )
    # beads.remote names another machine: the call goes there through the
    # daemon's relay and this machine's database is not opened
    # (claunch-o6vb1), unless --local asks to read it.
    if args[:1] != ["init"]:
        answered = _remote_route(ref, list(args), local)
        if answered is not None:
            return answered
    _require_br()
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
    # The declaration bd actually reads. Gated on the argv because asking
    # costs a `bd config get` (~0.7s, measured) and this runs on every
    # `claunch beads` a session or the dashboard makes.
    if ref.exists() and needs_declaration(args):
        for cmd in declaration_commands(ref, _subprocess_runner):
            proc = subprocess.run(
                cmd, cwd=cwd or request_context.cwd(), check=False,
                capture_output=True, text=True,
                encoding="utf-8", errors="replace",
            )
            if proc.returncode != 0:
                print(
                    f"warning: could not declare {BD_STATUS_CUSTOM} on board "
                    f"{ref.name}: "
                    f"{(proc.stderr or proc.stdout or '').strip()}",
                    file=sys.stderr,
                )
                break
    commands = plan(
        list(args), root, request_context.getenv(SESSION_ENV) or None,
        db_exists=ref.exists(),
        jsonl_exists=(beads_dir / JSONL_NAME).is_file(),
        db=ref.db,
    )
    # This call is a REBUILD when there was no board and a tracked export to
    # fill one from -- the branch ``plan`` answered with a bootstrap. The
    # rebuild gets the same two guarantees ``init_board`` gives it (see
    # :func:`_compare_rebuild`): the empty ``beads.db`` shell removed, and a
    # compare against what the file holds. They cannot ride in ``plan``'s
    # answer, which is a list of argv words and nothing else.
    rebuilding = not ref.exists() and (beads_dir / JSONL_NAME).is_file()
    if any(creates_shared_board(cmd) for cmd in commands):
        require_supervisor(root)
    code = 0
    for i, cmd in enumerate(commands):
        # Bootstrap steps run quietly; only the caller's own command keeps
        # its output. A failed bootstrap step stops the chain — running the
        # caller's command against a half-built board is worse than no
        # answer.
        last = i == len(commands) - 1
        proc = subprocess.run(
            cmd, cwd=cwd or request_context.cwd(), check=False,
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
    if code == 0 and rebuilding:
        # After the whole chain, so the caller's own command has run against
        # a finished board. ``rmdir`` first: the shell has to go whatever the
        # compare says, and it is only a shell because ``rmdir`` refuses a
        # populated directory. Then the compare, which is the one thing here
        # that can turn a green chain red.
        _migrate().discard_empty_db_dir(Path(ref.db))
        rows = _read_jsonl_rows(beads_dir / JSONL_NAME)
        try:
            _compare_rebuild(ref, _subprocess_runner, beads_dir, rows,
                             _migrate().rebuild_axes(rows))
        except BeadsError as exc:
            print(f"error: {exc}", file=sys.stderr)
            code = 2
    # The backup's write clock (claunch-v9bpb). Every write a session makes
    # goes through HERE, and the daemon's own writes through
    # ``Board.write_hooks``; without both, the debounce has no input and no
    # board is ever due. Stamped only on a code 0 so a refused write does not
    # start a quiet window over a board that did not change. ``note_write``
    # never raises -- a stamp must not fail the write that produced it --
    # except ``config.RealHomeInTest`` in a test that lost its isolation.
    if code == 0 and ref is not None:
        from . import beads_backup
        if beads_backup.marks_a_write(args):
            beads_backup.note_write(ref.name)
    return code


def _cmd(args: argparse.Namespace) -> int:
    # ``claunch beads service`` is the one verb under ``beads`` that is NOT
    # forwarded to br: this command hands every other word to ``bd`` as-is
    # (``args`` is a REMAINDER), so a subparser cannot sit beside it without
    # swallowing br's own verbs. Dispatch on the first word instead -- and
    # only for the exact word, so a board whose br grew a ``service`` verb
    # later is reached with ``--`` like any other collision.
    words = list(args.args)
    if words[:1] == ["service"]:
        from . import beads_service
        parser = argparse.ArgumentParser(
            prog="claunch beads service",
            description=beads_service.SERVICE_DESCRIPTION)
        beads_service.add_arguments(parser)
        try:
            parsed = parser.parse_args(words[1:])
        except SystemExit as exc:
            return int(exc.code or 0)
        return beads_service.run(parsed)
    if words[:1] == ["shared-server"]:
        return shared_server_command(words[1:])
    if words[:1] == ["migrate"]:
        return migrate_command(words[1:])
    if words[:1] == ["dolt-orphans"]:
        # Not ``orphans``: ``bd orphans`` is bd's own verb (orphaned issues).
        from . import dolt_orphans
        return dolt_orphans.command(words[1:])
    try:
        board_cwd = getattr(args, "board_cwd", None)
        expected_db = None
        session = request_context.getenv(SESSION_ENV, "")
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
            "checkout's own board if it has one, and has no board otherwise. "
            "Writes are stamped --actor $CLAUNCH_SESSION. "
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
