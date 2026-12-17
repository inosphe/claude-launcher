"""The daemon's side of the board: sessions and their beads issues.

``claunch beads`` (:mod:`claude_launcher.cli_beads`) is how an *agent* reaches
the board. This module is how the *daemon* does, for the three moments where
the board and a session's life meet and no agent is in a position to act:

1. **Creation.** A session made with a task (``claunch new-session``, the web
   form, an agent's ``spawn``) gets an issue on its repository's board —
   created for it, assigned to it, and named in its opening message as
   ``issue: <id>`` so the agent reads the same record the workflows already
   teach (``claunch beads show <id> --json``). A request that already names an
   issue (``issue: <id>`` in the task or context, or an ``issue`` field) adopts
   that one instead of minting a duplicate.

   What a minted issue SAYS need not be the opening task any more: a request
   may carry ``issue_text``, the creation forms' own box, and then the board
   holds the specification while the terminal holds only the first
   instruction. The three answers are exclusive — text, an existing issue, or
   none — and a request that gives two is refused (:func:`check_request`)
   rather than having one of them quietly dropped.

   Adopting is not the same as *taking*. Two sessions assigned to one issue is
   an ownership conflict nobody notices until both have committed, so the
   daemon decides it here, mechanically, from the board and its own session
   list (:func:`adoption`): an issue with no assignee -- or one whose assignee
   is a session that has already exited -- is taken outright, and one a
   *running* session holds is only JOINED. A joiner is linked to the issue
   (its rail shows it, its opening message names it) but the board's
   ``assignee`` is left exactly where it was, and the two sessions are told
   about each other so they can settle it -- the holder over the mesh they
   share, the joiner in its opening block. Nothing is stolen and nothing is
   silently duplicated.

2. **Ending.** A kill does not go straight to SIGTERM any more. When the
   session is alive and holds active issues, the daemon first types a
   wind-down block into it — the list of its issues and what to do with each
   — and waits for the agent to finish that turn (or for a grace period),
   then terminates. Only then is the work the agent had not written down lost
   for a reason it was told about.

3. **Exit.** Whatever ended a session — the wind-down, a crash, ``/exit`` —
   the board is swept once the process is gone: an issue the session was
   working on (``in_progress``, assigned to it) goes back to ``open`` with a
   comment naming the exit, so the next round's board check finds it ready
   instead of orphaned; the placeholder the daemon itself made and nobody ever
   took up is closed. A daemon *restart* is not an exit and sweeps nothing —
   those sessions come back with the same names and the same work.

4. **Queues.** A session's queue is the board's own answer -- the active
   issues assigned to it, in the order the worker takes them -- and is never
   stored beside the session (:func:`queue_of`). The Queues tab of the Beads
   page draws every session's queue as a swimlane and lets the operator drag
   an issue between lanes; that drag is the one write the dashboard makes
   (:meth:`Board.assign`): ``br update --assignee`` plus a ``QUEUED`` /
   ``UNQUEUED`` comment, never a status change.

The matching rule between a session and issues is deliberately loose and
explained per issue (``via``): the recorded link (the session's ``issue``
field), ``assignee``, ``created_by`` (writes are stamped ``--actor
<session>``), and ``issue: <id>`` references in the session's task. A viewer
wants all of them; the sweep acts only on what the session was assigned.

Everything the board says is read with ``br ... --json``; ``br`` runs as a
subprocess through the same :func:`cli_beads.plan` the CLI uses, so the board
a session's daemon sees is the board its agent sees — one per repository,
reached from any worktree.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    Optional,
    Protocol,
    Sequence,
    Set,
    Tuple,
)

from .. import (
    beads_db, beads_meta, cli_beads, reports as reports_mod, store, workspaces,
)
from . import actors, beads_relay, list_profile
from .session import (
    CATEGORY_DELAYED, CATEGORY_FAILED, CATEGORY_HOLD, CATEGORY_PAUSED, CATEGORY_RUNNING,
    STATUS_BUSY, STATUS_IDLE, Session,
    delivery_wake, session_category,
)

log = logging.getLogger("claude_launcher.daemon.beads")

#: Issue statuses that mean "somebody still means to do this".
ACTIVE_STATUSES = ("open", "in_ready", "in_progress", "in_review", "blocked")

#: Every status a board issue can hold -- the active ones plus ``closed``, the
#: statuses ``bd`` learns only because claunch declares them
#: (:data:`cli_beads.BD_STATUS_CUSTOM`), and the rest of ``bd``'s own built-ins
#: that the protocol never writes.
#:
#: What a status filter coming in over the API is checked against, so a typo
#: answers 400 instead of silently listing nothing.
#:
#: DERIVED, not retyped. It used to be ``ACTIVE_STATUSES + ("closed",)``, which
#: is a second hand-written copy of a vocabulary that :mod:`cli_beads` already
#: owns -- and the two had drifted: ``tombstone`` is DECLARED to every board
#: (``BD_STATUS_CUSTOM``) and is what ``bd delete`` leaves behind, and claunch
#: keeps this board's 8 tombstones deliberately, yet ``?status=tombstone``
#: answered 400. ``draft`` was refused the same way. One concept written in two
#: places means one of them goes stale; the test below pins them together.
#:
#: Read WIDE on purpose. This set only decides whether a filter is *askable*;
#: whether a name is meaningful is the board's own answer. An unaskable real
#: status is the defect described above; an askable bogus one lists nothing.
KNOWN_STATUSES = tuple(dict.fromkeys(
    cli_beads.STATUSES
    + tuple(p for p in cli_beads.BD_STATUS_CUSTOM.split(",") if p)
    + cli_beads.BD_BUILTIN_STATUSES
))

#: The label every issue the daemon mints carries, so the sweep can tell its
#: own placeholder from an issue an agent or a human wrote.
SESSION_LABEL = "session"
#: Marks a follow-up a parent handed to a live child at wrapup (improv-worker
#: generated-issue settlement, claunch-zc5ga): the child is its assignee but
#: not its creator, so only this label lets the child's exit release it.
DELEGATED_LABEL = "delegated"

#: ``issue: <id>`` — how a task or a workflow context names the issue a
#: session is for (the improv workflows' own convention).
ISSUE_REF = re.compile(r"\bissue:\s*([A-Za-z][\w.-]*)")

#: What :func:`adoption` decided about an issue a creation request named, and
#: what :meth:`Board.ensure_issue` reports back as ``mode``. ``MINTED`` is the
#: fourth: nothing was named and an issue was created from the task.
TAKE = "assigned"
JOIN = "joined"
MINTED = "created"

#: The two "no issue" answers the creation forms offer. Both mean the same
#: thing to this module -- nothing is minted, nothing is adopted, nothing is
#: assigned -- and they differ only in what the session is TOLD about it,
#: which is the half a session cannot work out for itself. ``NONE_WAIT`` says
#: the goal is the opening task and there is nothing on the board to go
#: looking for; ``NONE_AUTO`` says the opposite, that picking its own work off
#: the board is what this session was created to do and needs no further
#: permission. One answer was ambiguous between the two and the ambiguity was
#: settled by the session guessing, which is how sessions created with "no
#: issue" ended up searching the board for one.
NONE_WAIT = "none-wait"
NONE_AUTO = "none-auto"
#: The third answer that leaves the board alone at creation (claunch-5p2j4):
#: the operator chose "an existing issue" and named none yet. Nothing is
#: minted or adopted, as with the two "no issue" answers, but the session is
#: told that its start issue is still to come -- it waits for the user or its
#: parent to name it, then writes it into the run's start input with
#: ``flow_input`` (claunch-7d4nt). Minting from the task here, which is what
#: an empty "existing" pick used to fall through to, filed a second issue for
#: work that already had one.
ISSUE_PENDING = "existing-pending"

#: What the wire accepts for :data:`NONE_WAIT`. ``False`` is the spelling
#: every caller that predates the split sends (``--no-issue``, the forms'
#: ``body.beads = false``) and ``"none"`` is the creation forms' own radio
#: value, so nothing that already works has to be retyped.
_NONE_ALIASES = {"none", "none-wait", "false", "no", "wait"}

#: The sender a daemon-originated ownership notice speaks as on the mesh --
#: not a member, so it is never mistaken for a peer asking for something.
BOARD_SENDER = "beads"

#: How long a board listing is trusted before it is read again. The web UI
#: polls every 2 s; without this each open rail would fork ``br`` at that rate.
CACHE_TTL = 2.0

#: How old a listing the Queues view may still answer with while a fresh one
#: is read behind it (:meth:`Board.issues_or_stale`). The rail asks for the
#: queues every 5 s, which is past :data:`CACHE_TTL`, so without this nearly
#: every Queues open waited on a ``br`` fork -- 0.3 s alone, 0.85 s in a busy
#: daemon (claunch-fa1xk). A write through this daemon drops the listing
#: (:meth:`Board.invalidate`), so a drag is never answered from before itself.
STALE_TTL = 30.0

#: How long a listing may be kept past :data:`CACHE_TTL` on the strength of
#: its board's stored data being unchanged (:func:`store_marker`) before it is
#: read again anyway. The stamp is what saves the ``bd list --all`` fork --
#: measured 20 forks and 14.6 s of CPU per 30 s over six boards on a live
#: daemon whose boards mostly had not changed (claunch-lrt95.7) -- and this cap
#: bounds how long a write the stamp did not see could stay invisible.
MARKER_MAX_AGE = 300.0

#: How long one read may wait on another reader's in-flight ``br`` fork
#: (:meth:`Board.issues`, ``_single``) before it stops treating that read as
#: alive and forks its own. A shared read exists so a burst of pollers costs
#: one fork; it must not cost them the answer.
#:
#: Bigger than :data:`BR_DEADLINE` on purpose: a live reader always resolves
#: the pending future within that deadline -- success or failure -- so an
#: entry older than it proves the owner is not coming back. The failure this
#: bounds is the opposite of slow: the prebuild builder's loop stopped at an
#: await nobody has identified, so the ``settle`` (``call_soon_threadsafe``)
#: on its ``br`` was never delivered AND the ``wait_for`` that would have
#: raised ``ran past 60s`` never ran either -- that budget lives on the same
#: stopped loop. The future stayed pending for hours, and every board read
#: in the daemon's own loop waited on it, across all boards, so the fleet
#: view, the queues view and the issue links all hung (claunch-8awuz).
#:
#: A request that takes the fallback waits up to this plus one fresh
#: fork's own ``BR_DEADLINE``, so the worst answer time is
#: ``SINGLE_MAX_AGE + BR_DEADLINE`` -- 180 s at these values, against the
#: 45-400 s of silence measured before (and unbounded before that).
SINGLE_MAX_AGE = 120.0

#: Above this many characters of ``br`` output the JSON is parsed on a worker
#: thread instead of the event loop (claunch-igq4t). One board listing is
#: ~10 MB and parsing it was 0.4-1.1 s of the loop behind every poll; a single
#: issue or a write's acknowledgement is far under this and keeps the inline
#: parse, where a thread hop would cost more than the parse.
PARSE_OFF_LOOP_BYTES = 1 << 20

#: ``_parse_first_json``'s "this text carries no JSON" answer, kept apart from
#: a parsed ``None`` (``br`` prints nothing on some writes; a JSON ``null`` is
#: still an answer).
_NO_JSON = object()

#: How long one ``br`` command may run before the daemon stops waiting on it.
#: :meth:`Board.br` holds the board's lock while ``br`` runs, so a ``br`` that
#: never ends held every later read of that board: a ``br show`` left in a
#: process that could not finish terminating stalled every session's meta and
#: beads read for hours, and the page's HTTP fallback timed out at the relay
#: (524) behind it (claunch-9urxl). A normal read is well under 5 s.
BR_DEADLINE = 60.0

#: How long ONE read against a board's ``bd serve`` may take before the
#: daemon stops waiting on it. Much shorter than :data:`BR_DEADLINE`, and for
#: the opposite reason: a serve exists to answer fast (65 ms vs 4.45–27 s for
#: a fresh ``bd`` process), so one that has not answered in this long is not
#: slow, it is wedged — and the reader pays the whole wait. Measured on the
#: claunch board 2026-11-21: a serve alive but stuck in a full stderr pipe
#: answered nothing for about 120 s while a healthy one answered in 9.9 ms
#: (claunch-v9bpb.3, claunch-k4trz).
SERVE_LONG_WAIT = 10.0

#: How long a serve that ran past :data:`SERVE_LONG_WAIT` is treated as stuck.
#: Within this window every read of that board goes to ``br`` at once instead
#: of waiting the limit again: a stuck serve cost every request the whole
#: limit (one issue's detail read twice, 10 s + 10 s, and answered an empty
#: family -- claunch-5709m). The mark is per serve address, so a restarted
#: serve (a new ephemeral port) is trusted again without waiting; the expiry
#: is the safety net for a serve that recovers on its own.
SERVE_WEDGE_TTL = 120.0

#: How long a board's dependency edges are trusted before they are read
#: again. Edges change far less often than listings and cost far more to
#: read -- one ``br dep list`` fork per issue that has any, even read
#: concurrently -- so they keep a longer TTL than the listing's. A write
#: through this daemon drops them (:meth:`Board.invalidate`), so the page
#: never answers a drag from before itself; only a write made outside the
#: daemon (a ``claunch beads …`` shell command) waits out the TTL for its
#: hierarchy edge to appear, while the issue rows themselves still refresh
#: at :data:`CACHE_TTL`. The 30 s value is the trade :data:`STALE_TTL`
#: already accepts for listings (claunch-fa1xk).
DEPS_TTL = 30.0

#: How long the fleet page may draw a hierarchy it already holds. Reading the
#: five boards' edges measured 51.2 s on a loaded daemon -- longer than
#: :data:`DEPS_TTL`, so that cache never survived to the next page load and
#: every load paid it again (claunch-igq4t, 2026-11-30). The page answers from
#: the last snapshot and the next one is read behind the answer.
EDGES_PAGE_TTL = 300.0

#: The unassigned pool the Queues page draws folded (its ``BEADS_Q_CELL_CAP``):
#: past this many cards a folded view answers the count and not the cards.
QUEUES_POOL_CAP = 24

#: The sort fields ``bd list --sort`` accepts, read off its own refusal on
#: 1.3.4: ``invalid sort field "updated_at" (valid: priority, created,
#: updated, closed, status, id, title, type, assignee)``.
#:
#: This is not br's set. claunch's page API speaks ``updated_at``/
#: ``created_at`` (the names the rows carry, and the names the dashboard's
#: page control sends), while bd spells those two ``updated``/``created`` --
#: so the two vocabularies meet in :data:`PAGE_SORT_ALIASES` rather than in
#: a caller. Measured: ``bd list --sort updated_at`` is rc=1 while
#: ``--sort updated`` is rc=0.
#:
#: It is a CLOSED set on purpose, and the consequence is worth stating: this
#: list is one bd version's refusal text, so a later bd that accepts a new
#: field would still have it REFUSED here (``ValueError``) until it is added.
#: That is the direction to want -- the value arrives from an HTTP query, and
#: passing an unknown one through would turn a bad parameter into bd's rc=1,
#: which the page renders as "the board could not be read". A refused value
#: is a 400 the caller can act on, and the fix is one line here rather than a
#: debugging session on the board screen.
BD_SORT_FIELDS = frozenset({
    "priority", "created", "updated", "closed", "status", "id", "title",
    "type", "assignee",
})

#: The page API's sort names -> what ``bd list --sort`` calls them.
#:
#: Only the two that differ are listed; every other name is passed through,
#: which is why ``priority``/``title`` need no entry. A name here is accepted
#: by :meth:`Board.issue_page` although bd does not know it.
PAGE_SORT_ALIASES = {
    "updated_at": "updated",
    "created_at": "created",
}

#: The board's call policy lives in :mod:`claude_launcher.cli_beads`, which
#: this module imports; see its ``BOARD_CALL_ALLOWED`` for the allow list and
#: why the default flipped. It is defined there rather than here because
#: BOTH entry points need it -- the daemon reaches a board through
#: :meth:`Board.br`, and ``claunch beads`` in a session shells out from
#: :func:`cli_beads.run` without ever building a ``Board`` -- and a table in
#: this module would have the lower layer importing the higher one.
BOARD_CALL_ALLOWED = cli_beads.BOARD_CALL_ALLOWED
BOARD_CALL_ALLOWED_OPERATIONS = cli_beads.BOARD_CALL_ALLOWED_OPERATIONS

#: Where a refused call was stopped, for the error text. Named here so every
#: refusal says the same thing and a reader (or a test) can match on it
#: without depending on how the caller phrased the request.
CALL_POLICY_SITE = cli_beads.CALL_POLICY_SITE

#: ``call_policy_reason`` and ``call_policy_refusal`` are the policy's own
#: words; re-exported so this module's callers (and its tests) say
#: ``beads.call_policy_refusal`` without knowing which layer owns the table.
call_policy_reason = cli_beads.call_policy_reason
call_policy_refusal = cli_beads.call_policy_refusal
call_policy_operation_reason = cli_beads.call_policy_operation_reason

#: What claunch will ADVERTISE as available on a board, regardless of what the
#: tracker claims. A backend's ``capabilities`` is the tracker's own account
#: of what it can do; exposing that verbatim would make "this board can do X"
#: mean "this daemon permits X", and the two are different claims. The
#: intersection is what the daemon is willing to stand behind.
#:
#: The refused side is named in the tracker's operation vocabulary because
#: that is what a capability list is about. A local ``br`` has no discovery
#: endpoint and answers the empty set (``LocalBackend.capabilities``), so this
#: filter is inert until a remote backend can speak -- but the exposure is
#: computed through it from the first day, not bolted on later.
def exposed_capabilities(advertised: Set[str]) -> Set[str]:
    """What claunch will say a board can do, given what the tracker claims.

    The INTERSECTION of the two: a name is advertised only when the call
    policy would also permit it. Anything the policy refuses is not a
    capability this daemon offers, so listing it would be a claim the next
    call breaks.

    That shape changed with the allow list, and the change is deliberate. A
    deny list passed unknown names through -- a tracker's new capability was
    advertised until someone named it as refused. An allow list drops them
    instead: a name nobody catalogued is one the relay would also refuse
    (:func:`cli_beads.call_policy_operation_reason` is the single answer
    both read), so advertising it would be the exact claim-breaks-on-use
    this function exists to prevent. The cost is that a genuine new
    ``bd serve`` operation stays hidden until it is added to
    :data:`cli_beads.BOARD_CALL_ALLOWED_OPERATIONS` -- which is the same
    edit that makes it work, so the two cannot disagree.
    """
    return {
        name for name in advertised
        if cli_beads.call_policy_operation_reason(name) is None
    }


#: The one backend attribute :class:`Board` will not default.
#:
#: A backend that does not say which side of the network it is on is REFUSED,
#: not read as local. The direction matters: what the value decides is
#: whether this process may write the board's configuration, so guessing
#: ``"local"`` means the first remote backend someone adds -- the one whose
#: author had not yet read ``BoardBackend.transport`` -- silently writes
#: another host's config. Failing at construction puts that omission where it
#: is noticed and fixed, which is the whole reason the attribute exists.
#:
#: ``LocalBackend`` declares ``"local"``, so the one backend this codebase
#: has needs no special case, and a test backend that forgets now fails
#: loudly instead of taking the permissive branch.
_TRANSPORTS = ("local", "remote")


def _transport_of(backend: Any) -> str:
    """``backend.transport``, or raise: a backend must say which side it is.

    Reads the attribute two ways because :class:`BoardBackend` declares it as
    a protocol member -- an instance attribute answers directly, a class
    attribute answers through the type -- and either is a declaration.

    An unrecognised value is refused too. A typo (``"Remote"``, ``"http"``)
    would otherwise be neither local nor refused by the ``remote`` entries,
    which is the same fail-open shape as omitting it.
    """
    said = getattr(backend, "transport", None)
    if said is None:
        raise cli_beads.BeadsError(
            f"{type(backend).__name__} does not declare a 'transport' -- the "
            f"board call policy needs to know whether this backend reaches "
            f"the board's own host ({'|'.join(_TRANSPORTS)}), because that is "
            f"what decides whether it may write the board's configuration"
        )
    said = str(said)
    if said not in _TRANSPORTS:
        raise cli_beads.BeadsError(
            f"{type(backend).__name__}.transport is {said!r}, not one of "
            f"{'|'.join(_TRANSPORTS)}"
        )
    return said


#: The most issues an edge read will ask ``br dep list`` about in one pass.
#: The listing already says which issues have outgoing edges at all
#: (``dependency_count``), so on an ordinary board this loop runs a handful of
#: times or not once -- but ``br`` has no bulk edge dump and each fork costs
#: the ``br`` startup even read concurrently, so a board that wired
#: everything to everything would spend the poll interval forking. Past the
#: cap the hierarchy is drawn from the edges that were read and the rest of
#: the board stays flat, which is the same shape a board with no edges
#: draws; the page is never held up for it.
DEPS_SCAN_LIMIT = 200

#: The most ``br dep list`` forks one edge read runs at once. Each fork is
#: independent (its own issue, its own subprocess), so the cap bounds the
#: process fan-out against a wide board without giving up the concurrency
#: that makes a 200-issue scan seconds instead of a minute.
DEPS_CONCURRENCY = 16

#: How many ``issue_id`` values one ``/v0/beads/dependencies`` request may
#: carry. bd's own limit, measured on bd 1.3.4: 101 ids is a 400 ``at most
#: 100 issue_id values per request, got 101`` -- refused, never truncated
#: (claunch-nw6b1 comment, 2026-11-17 09:02Z).
DEPS_BATCH = 100

#: The most ``/v0/beads/dependencies`` requests one bulk edge read makes
#: (claunch-nw6b1). Each carries ``DEPS_BATCH`` ids, so this is
#: a 4,000-issue board -- the measured board is 3,319 (34 requests, 0.64 s).
#: The requests run one after another so a scan never takes more than one of
#: ``bd serve``'s ``max_inflight`` 16 slots. Reaching the cap is NOT a quiet
#: truncation: the rows past it would lose their edges exactly the way the
#: ``dependency_count`` filter lost them, so a capped scan is reported as
#: incomplete -- logged at warning and never cached.
DEPS_REQUEST_LIMIT = 40

#: How far one issue's family is walked when the detail pane asks for it:
#: up the parent chain and down the subtree. The caps exist so a malformed or
#: very deep family costs a bounded number of ``br`` forks on a click rather
#: than following the graph wherever it goes. An ordinary issue is one or two
#: levels either way.
HIERARCHY_DEPTH = 8

#: The most descendants one family read will place. Past it the pane draws the
#: subtree it has, which is the same shape a shorter one draws.
HIERARCHY_NODES = 120

#: The most issues one session's beads tree places (claunch-e8nos). Wider than
#: :data:`HIERARCHY_NODES` because this tree spans a whole subtree of
#: sessions rather than one issue's family: a lead a dozen rounds deep has
#: the union of its children's work in one pane. Past it the pane draws the
#: forest it has and says it was cut -- the same trade the family read makes.
SESSION_TREE_NODES = 300

#: How much of an issue's description a LISTING carries.
#:
#: The dashboard draws an excerpt of a listed issue and nothing more -- six
#: lines or 400 characters in the rail's hover card (``beadPopExcerpt`` in
#: ``web/static/app.js``), nothing at all in a board row -- and the detail
#: pane reads the full text from ``/api/beads/<id>``. So a listing that
#: serialized every description in full was sending text no reader rendered:
#: measured on this machine's own board (1051 issues), ``/api/beads`` was
#: 3.1 MB and ``/api/beads/queues`` 2.3 MB, both of them mostly description.
#: The cut is on the response only; :meth:`Board.issues` still caches the
#: text whole, because the daemon's own lifecycle reads need it.
PREVIEW_CHARS = 700

#: A wind-down: how long the agent has to react to the block at all before it
#: is treated as not listening, and the ceiling on the whole turn after that.
REACT_WINDOW = 20.0
DEFAULT_GRACE = 120.0
DEFAULT_TITLE_LIMIT = 100

#: The actor a dashboard write is stamped with. Not a session: the Queues
#: page moves an assignment on the operator's behalf, and a comment signed by
#: the session it was moved TO would read as that session claiming the work.
DASHBOARD_ACTOR = "dashboard"

#: Edge kinds ``dep add <type>:<target>`` may carry in its type half. ``br``
#: itself validates the value it is given; this list only decides whether a
#: ``:`` in the single-field form is a type prefix or part of an id.
_DEPENDENCY_TYPES = ("blocks", "parent-child", "related", "discovered-from")


def _label_values(values: Optional[Sequence[str]]) -> List[str]:
    """The non-empty labels in ``values``, in order.

    A list or comma-separated string is accepted so the route can take
    either spelling; empty entries are dropped rather than sent to ``br`` as
    an empty label.
    """
    if values is None:
        return []
    if isinstance(values, str):
        values = values.split(",")
    out = []
    for value in values:
        text = str(value or "").strip()
        if text:
            out.append(text)
    return out

#: The actor an issue filed from a session's detail panel is stamped with --
#: its ``created_by`` (claunch-4g76d). The person at the panel wrote it, so the
#: board must say so: stamped with the session instead, the issue reads as the
#: session's own follow-up (:func:`created_of`), and :func:`sweep_plan` treats
#: it as one when that session exits -- releasing or closing work a person
#: queued. The source label is the workflows' own for a person's direct order.
USER_ACTOR = "user"
USER_DIRECT_LABEL = "user-direct"

#: The issue types the workflows use, and what a create coming in over the
#: API is checked against. ``br`` itself takes any word; the check is here so
#: a typed type does not quietly become a category nothing filters on.
KNOWN_TYPES = ("task", "bug", "epic", "doc", "chore", "feature")

#: The priorities a board issue can hold -- ``br``'s own 0..4.
MIN_PRIORITY, MAX_PRIORITY = 0, 4

#: The label a dashboard-filed issue carries, so the board says where it came
#: from the way the workflows' source labels do (user | leader | found | ...).
OPERATOR_LABEL = "user"

Runner = Callable[[List[str], str], Awaitable[Tuple[int, str, str]]]


def _shared_server_board(ref: beads_db.BoardRef) -> bool:
    """Whether ``ref``'s reads take the machine's shared gate lock.

    Every ``bd`` call against a shared-server board takes a brief SHARED
    flock on ``dolt.gate.lock`` (claunch-7wrri, measured); an embedded
    board's calls do not touch it. Read through the same two-file judgement
    the rest of claunch uses (:func:`beads_service.board_board_mode`), so
    the dodger cannot disagree with the migration about which boards are
    shared-server ones.

    **A judgement that cannot be made answers False**, which keeps the read
    out of the drain but never refuses it: an unreadable board should not
    park the dashboard behind a gate it may not even use.
    """
    from .. import beads_service

    try:
        return beads_service.board_board_mode(
            Path(ref.root) / cli_beads.BEADS_DIR) == beads_service.BOARD_SERVER
    except Exception:                               # noqa: BLE001
        return False


def store_marker(ref: beads_db.BoardRef) -> Optional[tuple]:
    """A stamp of ``ref``'s stored data that changes on every write, or
    ``None`` when this board has none this daemon can read.

    The stamp is ``(name, size, mtime_ns)`` of every file in the board's
    Dolt ``noms`` directory on the machine's shared server
    (``<shared dir>/dolt/<dolt_database>/.dolt/noms``). Measured on the live
    claunch board (claunch-lrt95.7): ``update --notes``, ``update
    --add-label``/``--remove-label`` and ``comments add`` each moved the
    journal file's mtime, while ``show`` and ``list --all`` -- the daemon
    listing the boards every few seconds for 40 s -- moved nothing.

    Only a SHARED-SERVER board gets one. An embedded board's own reads
    rewrite its ``noms`` files (measured: ``list`` and ``show`` moved
    ``manifest``, ``journal.idx`` and the journal on bd 1.3.4), so a stamp
    there would change under the daemon's own listing and save nothing.
    """
    from .. import beads_service

    beads_dir = Path(ref.root) / cli_beads.BEADS_DIR
    try:
        if beads_service.board_board_mode(beads_dir) != beads_service.BOARD_SERVER:
            return None
        meta = json.loads((beads_dir / "metadata.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    name = meta.get("dolt_database") if isinstance(meta, dict) else None
    if not isinstance(name, str) or not name or name != Path(name).name:
        return None
    noms = beads_service.shared_dir() / "dolt" / name / ".dolt" / "noms"
    try:
        with os.scandir(noms) as entries:
            stamp = []
            for entry in entries:
                st = entry.stat(follow_symlinks=False)
                stamp.append((entry.name, st.st_size, st.st_mtime_ns))
    except OSError:
        return None
    return tuple(sorted(stamp)) or None


def _reads_only(args: Sequence[str]) -> bool:
    """Whether this ``br`` argv only reads the board.

    A write invalidates the cached listing; a read must not, or the dashboard's
    own polling would throw away what it just paid for. ``dep`` is the verb that
    is both -- ``dep list`` is how the hierarchy is read and ``dep add`` is how
    it is written -- so it is settled on the subcommand rather than the verb.

    ``export`` writes a file of the caller's choosing and nothing on the
    board: on a bd 1.3.4 board its ``vc status`` commit and ``vc log`` count
    are the same before and after (claunch-lrt95.11). The search corpus runs
    it to read a whole board at once; as a write it held the board lock for
    the 12-18 s export, dropped the board's listing cache and ran the write
    hooks for a write that never happened.
    """
    verb = args[0]
    if verb in ("list", "show", "search", "export"):
        return True
    sub = args[1] if len(args) > 1 else ""
    if verb == "comments":
        return sub != "add"
    if verb == "dep":
        return sub in ("list", "tree", "cycles")
    return False


async def _acquire_blocking(lock: threading.Lock) -> None:
    """Take a blocking ``lock`` without abandoning it when the caller is cancelled.

    ``threading.Lock`` is what lets one board lock serve both the daemon loop
    and the shared-reads builder's loop (claunch-iwx08) -- but a plain
    ``await asyncio.to_thread(lock.acquire)`` leaks it. An executor thread
    already blocked in ``acquire()`` cannot be cancelled, so a cancelled
    caller leaves an orphan that takes the lock the moment it is released and
    returns it to nobody. Every later caller of that board then waits for
    ever (measured: the regression this helper exists to prevent, reported by
    s7458 against the first cut of the fix).

    ``shield`` is the whole of the difference: the executor's future keeps
    running when the calling task is cancelled. This helper waits for that
    acquire to finish -- a second ``shield``, repeated if the task is
    cancelled again -- and then hands the lock back itself, so the cancelled
    caller never keeps it and never has to.

    Nothing is awaited after the acquire has succeeded. A cancellation that
    was queued during the wait is therefore delivered at the caller's next
    ``await``, which is inside the caller's own ``try``/``finally`` -- the
    same ``finally`` that releases the lock on the normal path.
    """
    future = asyncio.get_running_loop().run_in_executor(None, lock.acquire)
    try:
        await asyncio.shield(future)
    except asyncio.CancelledError:
        # The acquire is still running (an executor thread cannot be
        # cancelled). Let it finish, then give it back before re-raising.
        while not future.done():
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                continue
            except BaseException:  # noqa: BLE001 -- the future carries it
                break
        if not future.cancelled() and future.exception() is None:
            lock.release()
        raise


def _wake_policy_waiter(future: "asyncio.Future") -> None:
    """Complete a policy-turn waiter, unless it was cancelled meanwhile.

    Scheduled onto the waiter's OWN loop (:meth:`Board._finish_policy_turn`),
    so the ``done`` check and the ``set_result`` happen on the thread that owns
    the future. A waiter cancelled between the schedule and this call is
    already done, and ``set_result`` on it would raise into the loop.
    """
    if not future.done():
        future.set_result(None)


class BeadsUnavailable(cli_beads.BeadsError):
    """The board cannot be reached for this session — no ``br``, no board."""


#: The words each board surface answers an unknown issue id with. Each one is
#: a whole phrase that surface prints, so another failure that merely says
#: "not found" (``no beads database found``, a missing route) stays a failure.
#:
#: * ``br show``: ``{"error": {"code": "ISSUE_NOT_FOUND", ...}}`` on stdout,
#:   exit 3.
#: * :meth:`Board.show` itself: ``no issue <id>`` for an answer holding no row.
#: * ``bd show <id> --json`` (measured, bd 1.3.4): exit 1, stdout
#:   ``{"error": "no issues found matching the provided IDs", ...}``, stderr
#:   ``Issue <id> not found`` and a hint. :meth:`Board._run_planned` puts the
#:   stderr in the message when there is one, the stdout when there is not.
#: * ``bd serve`` ``GET /v0/beads/issues/<id>`` (measured, bd 1.3.4): 404
#:   ``{"code": "not_found", "detail": "no issue or wisp with that id"}``. An
#:   unknown ROUTE is also 404 ``not_found`` (detail ``no such route on this
#:   server``), so the detail is what tells the two apart, and the relay
#:   carries it home as ``bd serve answered 404: <detail>``.
_NOT_FOUND_PHRASES = (
    "ISSUE_NOT_FOUND",
    "no issue ",
    "no issues found matching the provided IDs",
    "no issue or wisp with that id",
)
_BD_NOT_FOUND = re.compile(r"\bIssue \S+ not found\b")


def _not_found(exc: Exception) -> bool:
    """Whether a failed read says the board has no such issue -- on any of the
    surfaces :data:`_NOT_FOUND_PHRASES` lists.

    Only br's phrases were known here until claunch-gkq4y. bd answers an
    unknown id in its own words, so after the switch to bd every miss read as
    some other failure: :meth:`Board.show_on_any` raised the first board's
    error instead of looking on the next board, and the issue page answered
    ``br show <id> --json failed (1): Issue <id> not found`` for an issue that
    sat one board over.
    """
    text = str(exc)
    return (any(p in text for p in _NOT_FOUND_PHRASES)
            or _BD_NOT_FOUND.search(text) is not None)


def not_found(exc: Exception) -> bool:
    """Public name of :func:`_not_found`, for the API's 404-or-500 choice."""
    return _not_found(exc)


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# pure pieces — matching, composition, the sweep's decisions
# --------------------------------------------------------------------------- #
def _scan_issue_refs(text: str) -> List[str]:
    """The distinct ``issue: <id>`` refs in one text, first mention first.

    The regex is the expensive part of :func:`issue_refs`, and the daemon's
    sessions carry millions of characters of task/context text in which the
    overwhelming majority name no issue at all. :func:`issue_refs` runs the
    cheap ``issue:`` substring check first and only calls this helper for
    text that can match; that pre-check is correct because ``ISSUE_REF``'s
    pattern starts with the literal ``issue:`` -- a text without that
    substring cannot produce a match, so skipping the scan returns the same
    (empty) ref list.
    """
    out: List[str] = []
    for m in ISSUE_REF.finditer(text):
        ref = m.group(1).rstrip(".,;:")
        if ref and ref not in out:
            out.append(ref)
    return out


def issue_refs(*texts: Optional[str]) -> List[str]:
    """Every ``issue: <id>`` named in ``texts``, first mention first.

    The ``issue:`` pre-check before :func:`_scan_issue_refs` keeps the regex
    off task/context text that cannot name an issue (claunch-n9405: the issue
    detail path ran it over every session's task, ~8.1M chars per request).
    """
    seen: List[str] = []
    for text in texts:
        text = text or ""
        if "issue:" not in text:
            continue
        for ref in _scan_issue_refs(text):
            if ref not in seen:
                seen.append(ref)
    return seen


def match(
    issues: Sequence[dict],
    name: str,
    *,
    issue: Optional[str] = None,
    task: Optional[str] = None,
) -> List[dict]:
    """The issues that belong to session ``name``, each saying *why*.

    Returns copies with a ``via`` list — ``link`` (the session record names
    it), ``assignee``, ``created_by``, ``task`` (referenced from the task) —
    ordered: the linked issue first, then active ones, then by recency.
    """
    refs = set(issue_refs(task))
    out: List[dict] = []
    for raw in issues:
        via: List[str] = []
        if issue and raw.get("id") == issue:
            via.append("link")
        if raw.get("assignee") == name:
            via.append("assignee")
        if raw.get("created_by") == name:
            via.append("created_by")
        if raw.get("id") in refs:
            via.append("task")
        if via:
            out.append({**raw, "via": via})

    out.sort(
        key=lambda i: (
            0 if "link" in i["via"] else 1,
            0 if i.get("status") in ACTIVE_STATUSES else 1,
            _status_rank(i.get("status")),
            -_ts(i.get("updated_at")),  # newest first within a bucket
        )
    )
    return out


class MatchIndex:
    """One board's issues, indexed by the keys :func:`match` compares.

    :func:`match` walks every issue for every session, which is O(sessions ×
    issues) -- 7,400 sessions over 949 issues is 7 million row visits on the
    event loop's thread, and the fleet view is a polled page (claunch-0ephi.9).
    This is the same question asked from the other side: build the three maps
    once, then each session reads only the rows that name it.

    The ``via`` lists are :func:`match`'s, in its order (``link``,
    ``assignee``, ``created_by``, ``task``), and a row that answers to two of
    a session's keys is listed once. Unlike :func:`match` the rows come back
    in first-seen order rather than the ranked one: the callers this serves
    index them by id. Build one per board listing and reuse it for every
    session on that board.
    """

    def __init__(self, issues: Sequence[dict]) -> None:
        self.by_id: Dict[str, dict] = {}
        self.by_assignee: Dict[str, List[dict]] = {}
        self.by_created: Dict[str, List[dict]] = {}
        for raw in issues:
            rid = raw.get("id")
            if rid is not None:
                self.by_id.setdefault(rid, raw)
            # Keyed by the value as the board spells it, exactly as `match`
            # compares it -- no normalisation one side has and the other not.
            assignee = raw.get("assignee")
            if assignee:
                self.by_assignee.setdefault(assignee, []).append(raw)
            created = raw.get("created_by")
            if created:
                self.by_created.setdefault(created, []).append(raw)

    def owned(
        self, name: str, *, issue: Optional[str] = None, task: Optional[str] = None,
    ) -> List[tuple]:
        """``(id, via)`` for the rows session ``name`` owns, ``via`` as
        :func:`match` spells it."""
        via_by_id: Dict[str, List[str]] = {}
        order: List[str] = []

        def add(raw: dict, why: str) -> None:
            rid = raw.get("id")
            via = via_by_id.get(rid)
            if via is None:
                via = via_by_id[rid] = []
                order.append(rid)
            if why not in via:
                via.append(why)

        if issue:
            raw = self.by_id.get(issue)
            if raw is not None:
                add(raw, "link")
        for raw in self.by_assignee.get(name, ()):
            add(raw, "assignee")
        for raw in self.by_created.get(name, ()):
            add(raw, "created_by")
        for ref in issue_refs(task):
            raw = self.by_id.get(ref)
            if raw is not None:
                add(raw, "task")
        return [(rid, via_by_id[rid]) for rid in order]


def _parse_first_json(text: str):
    """``text`` parsed as JSON, or the first JSON value inside it, or
    :data:`_NO_JSON`.

    The second try is for ``br``'s writes, which print a human line before the
    JSON. Pure and thread-safe, so :meth:`Board._br_admitted` can run it off
    the loop for a listing-sized answer.
    """
    try:
        return json.loads(text)
    except ValueError:
        start = min(
            (p for p in (text.find("{"), text.find("[")) if p >= 0),
            default=-1,
        )
        if start < 0:
            return _NO_JSON
        try:
            return json.loads(text[start:])
        except ValueError:
            return _NO_JSON


#: Fields the fleet listing does not carry (claunch-1a0ok). A board card and
#: a board row draw the id, title, status, priority, labels, assignee and the
#: sessions; nothing in them renders the prose. The two surfaces that do draw
#: it read another answer: the detail pane takes ``/api/beads/<id>`` and the
#: rail's hover card takes ``/api/beads/queues``. On this fleet's board those
#: three fields were 3.4 MB of a 10.2 MB ``/api/beads`` answer, serialized on
#: every poll for a page that never looked at them.
_FLEET_DROPS = ("description", "description_full", "close_reason")


# How the board's edges are read, in the order :meth:`Board.edges` tries
# them (claunch-pnu1o):
#
# 1. **the listing's own rows** -- ``bd list --json`` puts each issue's
#    edges on the row, so a poll that already paid for the listing pays
#    nothing more. No process, no request.
# 2. **the bulk read** -- one request per :data:`DEPS_BATCH` ids through
#    the board's local backend (``bd serve``), 100 ids at a time.
# 3. **the per-issue fan-out** -- one ``dep list`` per issue, bounded by
#    :data:`DEPS_CONCURRENCY`. This is the path that measured ~20 concurrent
#    children of the daemon per poll and starved the board's gate.
#
# Each step is used only when the one before it cannot answer completely.


def _edges_from_rows(rows: Sequence[dict]) -> Optional[List[dict]]:
    """The edges the listing already carries, or ``None`` when it cannot.

    ``bd list --json`` answers each row with its own edges in ``dep list``'s
    stored shape (``issue_id``/``depends_on_id``/``type``) -- measured on this
    fleet's board: 2,589 edges over 2,220 of 5,566 rows, and every row whose
    ``dependency_count`` is non-zero carries its list. The direction matches
    :meth:`Board.edges`: the edge is stored on the depending side, so
    ``from`` is the child.

    ``None`` means "ask the older paths", and is returned for the two shapes
    a listing cannot be trusted in:

    * **no row carries ``dependencies`` at all.** A board with no edges and a
      backend that does not report them look identical from here, and the
      bulk read can tell them apart for one request.
    * **a row's list is shorter than its ``dependency_count``** -- what a cut
      or windowed listing looks like. Equality is not the test: ``bd``'s
      ``dependency_count`` counts ``blocks`` alone (claunch-nw6b1), so a row
      with one ``parent-child`` edge reports 0 and a non-empty list.
    * **a row reports a non-zero ``dependency_count`` and carries no
      ``dependencies`` key at all** -- the same untrustworthy listing seen
      from the other side. Skipping that row because another one carried
      its list would drop its edges with nothing said (claunch-pnu1o.1).
    """
    seen = False
    for row in rows:
        deps = row.get("dependencies")
        if deps is None:
            if (row.get("dependency_count") or 0) > 0:
                log.info(
                    "beads: the listing has no edges for %s though it counts "
                    "%s; asking the board for them instead", row.get("id"),
                    row.get("dependency_count"),
                )
                return None
            continue
        seen = True
        if len(deps) < (row.get("dependency_count") or 0):
            log.info(
                "beads: the listing carries %d of %s's %d edges; asking the "
                "board for them instead", len(deps), row.get("id"),
                row.get("dependency_count"),
            )
            return None
    if not seen:
        return None
    out: List[dict] = []
    for row in rows:
        for dep in row.get("dependencies") or []:
            if not isinstance(dep, dict):
                continue
            src, dst = dep.get("issue_id"), dep.get("depends_on_id")
            if not src or not dst:
                continue
            out.append({
                "from": src,
                "to": dst,
                "type": dep.get("type") or dep.get("dependency_type") or "",
            })
    return out


def _page_rows_with_sessions(rows: Sequence[dict], specs: Sequence[tuple],
                            index: MatchIndex) -> List[dict]:
    """One board's rows, projected for the page and tagged with their sessions.

    Runs on a worker thread (:meth:`Board.fleet_view`): the projection copies
    a listing of thousands of rows and :func:`_owned_of` walks the match index
    per session, and both used to hold the event loop while the fleet page
    waited (claunch-igq4t). Pure -- ``specs`` and ``rows`` are plain values.

    The prose is left out (:data:`_FLEET_DROPS`): the listing handed in is the
    cached one the daemon's own lifecycle reads, so the rows are copied rather
    than trimmed, and a consumer that needs the text asks the detail route.
    """
    owners = _owned_of(specs, index)
    out: List[dict] = []
    for raw in rows:
        row = {k: v for k, v in raw.items() if k not in _FLEET_DROPS}
        row["sessions"] = owners.get(raw.get("id"), [])
        out.append(row)
    return out


def _owned_of(specs: Sequence[tuple], index: MatchIndex) -> Dict[str, List[dict]]:
    """``{issue id: [{"name", "via", "status"}, ...]}`` for one board.

    Pure and thread-safe: the fleet view runs this off the event loop
    (``asyncio.to_thread``) once its session fields and statuses have been
    read on the loop -- ``specs`` is ``(name, issue, task, status)`` tuples.
    Each issue's list keeps the fleet's session order, as the per-session
    loop it replaces did.
    """
    owners: Dict[str, List[dict]] = {}
    for name, issue, task, status in specs:
        for rid, via in index.owned(name, issue=issue, task=task):
            owners.setdefault(rid, []).append(
                {"name": name, "via": via, "status": status}
            )
    return owners


def _links_of(specs: Sequence[tuple], rows: Sequence[dict]) -> Dict[str, set]:
    """``{issue id: {session name, ...}}`` for the work a session does.

    The timeline's ``issue_links`` collector asks this question alone
    (claunch-0ephi.12): the same match the fleet view draws, with
    ``created_by`` on its own left out -- a leader files dozens of issues and
    works on few of them. Pure and thread-safe, like :func:`_owned_of`, and
    it runs on a worker thread from :meth:`Board.issue_links`.
    """
    index = MatchIndex(rows)
    links: Dict[str, set] = {}
    for name, issue, task in specs:
        for rid, via in index.owned(name, issue=issue, task=task):
            if set(via) - {"created_by"}:
                links.setdefault(rid, set()).add(name)
    return links


#: The fields a batch issue read answers with (claunch-0ephi.12). The
#: timeline's board collector keeps exactly these in its ledger; the prose,
#: labels and comments belong to the detail route (``/api/beads/<id>``).
_SUMMARY_FIELDS = ("id", "title", "status", "parent", "priority", "updated_at")


def _issue_summary(raw: dict, workspace: str) -> dict:
    """One listing row, cut to what a caller that follows ``parent`` needs."""
    summary = {key: raw.get(key) for key in _SUMMARY_FIELDS}
    summary["workspace"] = workspace
    return summary


def _summaries_of(
    ids: Sequence[str], index: set, rows: Sequence[dict], workspace: str,
) -> Dict[str, dict]:
    """The requested ids found in ``rows``, projected for a batch answer.

    Pure and thread-safe: the route runs it off the event loop, and the scan
    is over the board's whole listing, not the requested ids.
    """
    found: Dict[str, dict] = {}
    for raw in rows:
        rid = raw.get("id")
        if rid in index and rid not in found:
            found[rid] = _issue_summary(raw, workspace)
    return found


def _status_rank(status: Optional[str]) -> int:
    order = {
        "in_progress": 0,
        "in_review": 1,
        "blocked": 2,
        "in_ready": 3,
        "open": 4,
    }
    return order.get(status or "", 9)


def _ts(iso: Optional[str]) -> float:
    if not iso:
        return 0.0
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def issue_title(task: str, limit: int = DEFAULT_TITLE_LIMIT) -> str:
    """The first line of a task, trimmed to fit an issue title."""
    for line in (task or "").splitlines():
        line = line.strip().lstrip("#-*> ").strip()
        if line:
            return line if len(line) <= limit else line[: limit - 1] + "…"
    return ""


def queue_of(issues: Sequence[dict], name: str) -> List[dict]:
    """Session ``name``'s queue: the active issues the board assigns to it,
    in the order the worker takes them -- priority ascending, then oldest
    first.

    The queue is not stored anywhere: it IS this reading of the board
    (``assignee == name`` over :data:`ACTIVE_STATUSES`), which is what the
    improv workflows' shared queue rule tells a worker to run as ``claunch
    beads list --assignee <session> ...``. Keeping it a function of the
    listing is what keeps the dashboard and the worker reading one queue.
    Pure; ``blocked`` rides along so a row on the Queues page can show it in
    its own column, but the worker's own read leaves it out.
    """
    mine = [
        i for i in issues
        if i.get("assignee") == name and i.get("status") in ACTIVE_STATUSES
    ]
    mine.sort(key=_queue_rank)
    return [dict(i) for i in mine]


def created_of(issues: Sequence[dict], name: str) -> List[dict]:
    """Session ``name``'s own follow-up work: active issues it created but
    does not hold as assignee.

    ``queue_of`` cannot show these -- they carry someone else's assignee, or
    none at all -- and unassigned is exactly the shape a handoff issue takes
    (see the workflows' wrapup rule for follow-up issues created without an
    assignee). Left off the rail, a session's own follow-ups go untracked the
    moment the session that filed them moves on or exits: the case this
    reads (``created_by == name``, not already counted in the assigned
    queue). Same order as ``queue_of``, for the same reason.
    """
    mine = [
        i for i in issues
        if i.get("created_by") == name
        and i.get("assignee") != name
        and i.get("status") in ACTIVE_STATUSES
    ]
    mine.sort(key=_queue_rank)
    return [dict(i) for i in mine]


def _queue_rank(issue: dict) -> Tuple[int, float, str]:
    try:
        pri = int(issue.get("priority") if issue.get("priority") is not None else 9)
    except (TypeError, ValueError):
        pri = 9
    return (pri, _ts(issue.get("created_at")), str(issue.get("id") or ""))


def queue_summary(queue: Sequence[dict]) -> dict:
    """The row head's numbers for one queue: what is waiting to be taken
    (``open``/``in_ready``), being worked, awaiting a landing (``in_review``)
    and blocked -- plus ``next``, the id the worker's ``queue-next`` step
    would pick."""
    waiting = [i for i in queue if i.get("status") in ("open", "in_ready")]
    return {
        "total": len(queue),
        "waiting": len(waiting),
        "working": sum(1 for i in queue if i.get("status") == "in_progress"),
        "review": sum(1 for i in queue if i.get("status") == "in_review"),
        "blocked": sum(1 for i in queue if i.get("status") == "blocked"),
        "next": waiting[0].get("id") if waiting else None,
    }


def done_count(issues: Sequence[dict], name: str) -> int:
    """How many issues the board assigns to session ``name`` are closed.

    The other half of the rail card's work count: ``queue_summary`` says what
    is left, this says what the session has already finished, so "1 left · 3
    done" reads as progress rather than as a bare backlog. Pure -- the
    listing it reads already carries the closed rows (:meth:`Board.issues`).
    """
    return sum(
        1 for i in issues
        if i.get("assignee") == name and i.get("status") == "closed"
    )


def lane_names(
    members: Sequence, active: Sequence[dict],
) -> Tuple[List[str], List[str]]:
    """The lane order of one board: ``(session names, other assignees)``.

    ``members`` are the board's sessions in the daemon's order; a name is
    kept once, where it first appears, because two records for one session
    must draw one lane. ``active`` is the board's active rows: an assignee
    the daemon knows no session for still gets a lane, so a card can be
    dragged back from it, and those come after the sessions, sorted.

    Both answers are set lookups, not list scans: this fleet's claunch board
    carries 6,602 sessions, and the list membership scan this replaced was
    the queues build's single hottest frame -- 36 of 42 in-build stack
    samples on the live daemon (claunch-udhfx). Order matters all the same,
    so the names are built as a list beside the set.
    """
    names: List[str] = []
    seen: set = set()
    for s in members:
        name = s.sdef.name
        if name not in seen:
            seen.add(name)
            names.append(name)
    others = sorted({
        str(r.get("assignee")) for r in active
        if r.get("assignee") and str(r.get("assignee")) not in seen
    })
    return names, others


def _cflow_summaries(
    cflow_for: Callable[[str, str], Optional[dict]],
    wanted: Sequence[Tuple[str, str]],
) -> List[Optional[dict]]:
    """``cflow_for(name, cwd)`` for each pair, in order -- run in a worker
    thread by :meth:`Board.queues_view`. A lane whose run state cannot be
    read costs that lane its summary (``None``), not the page."""
    out: List[Optional[dict]] = []
    for name, cwd in wanted:
        try:
            out.append(cflow_for(name, cwd))
        except Exception as exc:  # a run state that cannot be read
            log.debug("beads: no cflow summary for %r: %s", name, exc)
            out.append(None)
    return out


def _lane_activities(
    activity_for: Callable[[Any], dict],
    sessions: Sequence[Any],
) -> List[Optional[dict]]:
    """``activity_for(session)`` for each drawn lane, in order -- run in a
    worker thread by :meth:`Board.queues_view`. The readings read each
    session's transcript (up to ``ctxsize.MAX_TAIL`` bytes, every line
    decoded); on the loop they were 46% of a 3.5 s stall's samples
    (claunch-0ephi.22). A lane whose reader fails loses its dot (``None``),
    not the page."""
    out: List[Optional[dict]] = []
    for session in sessions:
        try:
            out.append(activity_for(session))
        except Exception as exc:  # a dot is not worth the page
            name = getattr(getattr(session, "sdef", None), "name", None)
            log.debug("beads: no activity for %r: %s", name, exc)
            out.append(None)
    return out


class LaneIndex:
    """:func:`queue_of`, :func:`created_of` and :func:`done_count` for every
    session of one board, from a single pass over its listing.

    :meth:`Board.queues_view` draws a lane per session and asked the three
    functions once per lane, each walking the whole listing again -- sessions
    x issues x 3 comparisons per response, on the event loop (claunch-ziti5:
    about a fifth of the loop stalls the StallSampler logged were that
    handler). This walks ``rows`` once and buckets it by ``assignee`` and
    ``created_by``; each lookup then reads one bucket.

    The answers are the three functions' answers, row for row: a bucket keeps
    the listing's order and is sorted with the same stable :func:`_queue_rank`
    sort, so ties fall the same way. Only string values are bucketed -- the
    lane names are strings, and the functions' ``==`` never matches anything
    else against one.
    """

    def __init__(self, rows: Sequence[dict]) -> None:
        self._assigned: Dict[str, List[dict]] = {}
        self._created: Dict[str, List[dict]] = {}
        self._done: Dict[str, int] = {}
        for i in rows:
            status = i.get("status")
            assignee = i.get("assignee")
            if status == "closed":
                if isinstance(assignee, str):
                    self._done[assignee] = self._done.get(assignee, 0) + 1
                continue
            if status not in ACTIVE_STATUSES:
                continue
            if isinstance(assignee, str):
                self._assigned.setdefault(assignee, []).append(i)
            creator = i.get("created_by")
            if isinstance(creator, str):
                self._created.setdefault(creator, []).append(i)

    def queue(self, name: str) -> List[dict]:
        """:func:`queue_of` over the indexed rows."""
        mine = sorted(self._assigned.get(name, ()), key=_queue_rank)
        return [dict(i) for i in mine]

    def created(self, name: str) -> List[dict]:
        """:func:`created_of` over the indexed rows."""
        mine = [i for i in self._created.get(name, ()) if i.get("assignee") != name]
        mine.sort(key=_queue_rank)
        return [dict(i) for i in mine]

    def done(self, name: str) -> int:
        """:func:`done_count` over the indexed rows."""
        return self._done.get(name, 0)


def preview_row(row: dict) -> dict:
    """``row`` with its description cut to :data:`PREVIEW_CHARS`.

    Always a copy. The row it is given belongs to the cached listing that
    :meth:`Board.issues` hands to the daemon's own lifecycle work, which
    reads the description whole -- trimming in place would take the text away
    from a reader that needs it and leave no trace of having done so.

    ``description_full`` is ``False`` when something was actually cut, so a
    client can tell a description that ends there from one that continues in
    ``/api/beads/<id>``. A row whose description fits carries no such key and
    is unchanged apart from being a copy.
    """
    text = row.get("description")
    if not isinstance(text, str) or len(text) <= PREVIEW_CHARS:
        return dict(row)
    return {**row, "description": text[:PREVIEW_CHARS], "description_full": False}


def preview_rows(rows: Sequence[dict]) -> List[dict]:
    """:func:`preview_row` over a listing."""
    return [preview_row(r) for r in rows]


def assign_note(issue_id: str, target: str, was: str) -> str:
    """The comment a dashboard assignment leaves on the issue, so the board
    says who moved it and from where -- the same ``QUEUED``/``UNQUEUED``
    markers the workflows' queue rule names, which is what a reader greps
    for."""
    if target:
        tail = f" (was {was})" if was else ""
        return f"QUEUED by {DASHBOARD_ACTOR}: assigned to {target}{tail}"
    return f"UNQUEUED by {DASHBOARD_ACTOR}: taken off {was or 'nobody'}"


class AssignRefused(cli_beads.BeadsError):
    """A dashboard assignment that would move work off a session mid-round."""


def workspace_for(cwd: Optional[str]) -> str:
    """The registered workspace a directory belongs to, or ``""``.

    A worktree deep inside a repository answers with the workspace at its
    root, which is the point: the issue records where a session should be
    created, and creation takes a workspace name, not the checkout a previous
    session happened to stand in.
    """
    if not cwd:
        return ""
    try:
        found = workspaces.owning(str(cwd))
    except Exception:            # an unreadable config is not a reason to fail a mint
        return ""
    return found.name if found else ""


def _workspace_db(name: str, doc: Optional[dict] = None) -> Optional[str]:
    """The database a registered workspace's board lives at, or ``None``.

    The board registry's default rule, asked by name
    (:func:`beads_db.workspace_ref`). Needed where a board must be placed but
    only ``beads.remote`` names it: a remote board is declared by name alone,
    and a workspace that never set ``beads.boards.<name>`` still has a board.
    """
    try:
        for ws in workspaces.list_all(doc):
            if ws.name == name:
                return beads_db.workspace_ref(ws, doc).db
    except Exception:            # an unreadable config is not a reason to crash
        return None
    return None


#: The headings a board issue's description is written under, in order.
#: The workflows' intake reads these exact strings and ``br lint`` expects
#: them, so they are a contract with something outside this file rather than
#: a formatting choice. One tuple, because two functions write a description
#: here and a third heading set typed into either of them would produce
#: issues that look right and that the intake step cannot read.
SPEC_HEADINGS = ("## 목표", "## 범위(포함·제외)", "## 완료 증거 기준", "## 출처")

#: What the 완료 증거 기준 section says when nobody has filled it in. The
#: same sentence either way it was filed: the assignee is the one who knows.
SPEC_EVIDENCE = "(the assignee fills this in at intake: test counts, commit hash)"


def render_spec(
    goal: str, *, scope: str, source: str, workspace: str = "",
    evidence: str = SPEC_EVIDENCE,
) -> str:
    """A description in the four sections the workflows read.

    The one place :data:`SPEC_HEADINGS` is turned into text. Its callers
    differ only in the goal, who filed it and what the scope placeholder
    says; writing the headings out at each of them is how two issues filed
    by the same daemon come to carry different spellings of the same
    section, which nothing reports because each write looks correct on its
    own.

    ``workspace`` is recorded as YAML front matter above the sections
    (:mod:`claude_launcher.beads_meta`). An empty one writes no block at
    all, so a description composed where no workspace is known looks exactly
    as it did before that existed.
    """
    goal_h, scope_h, evidence_h, source_h = SPEC_HEADINGS
    body = (
        f"{goal_h}\n{goal.strip()}\n\n"
        f"{scope_h}\n{scope}\n\n"
        f"{evidence_h}\n{evidence}\n\n"
        f"{source_h}\n{source}"
    )
    return beads_meta.render(
        {beads_meta.WORKSPACE: workspace} if workspace else {}, body
    )


def compose_description(
    task: str, *, name: str, parent: Optional[str], text: bool = False,
    workspace: str = "",
) -> str:
    """The description of a daemon-minted issue, in the shape the workflows
    require (목표 / 범위 / 완료 증거 기준 / 출처) so ``br lint`` and the next
    reader find the sections they expect. The goal is that text verbatim; the
    rest is left for the agent's intake to fill.

    ``text`` says the goal came from the creation form's own issue box
    rather than being read off the opening task. Only the 출처 line differs,
    and it has to: the two are no longer the same words, so a later reader
    who wants the wording the operator actually filed must be told which of
    the two they are looking at.

    ``workspace`` is the registered workspace the session is being created in,
    recorded as YAML front matter above the sections (:mod:`claude_launcher.beads_meta`).
    An empty one writes no block at all, so an issue minted where no workspace
    is registered looks exactly as it did before this existed.
    """
    origin = (
        f"session {parent} (spawn)" if parent else "operator (new session)"
    )
    source = (
        f"issue text written when session {name} was created"
        if text
        else f"opening task of session {name}"
    )
    # The workspace is recorded at the mint because this is the one moment it
    # is known for certain: the session is being created in a directory right
    # now. Asked for later, it is a guess about where the work belongs.
    return render_spec(
        task,
        scope=(
            "(registered at session creation by the claunch daemon — the "
            "assignee fills this in at intake)"
        ),
        source=f"{origin}, {_utcnow()}, {source}",
        workspace=workspace,
    )


def compose_board_description(title: str, *, workspace: str = "") -> str:
    """The description a dashboard-filed issue starts with.

    The same four sections :func:`compose_description` writes, through the
    same :func:`render_spec`, but filed by a person at the board rather than
    minted for a session -- so the 출처 line says that and no session is
    named.

    An operator who typed a description of their own never reaches this: it
    is the template for the one who typed only a title, and every section
    below the goal says who fills it in.
    """
    return render_spec(
        title,
        scope=(
            "(filed from the dashboard with a title only -- the assignee "
            "fills this in at intake)"
        ),
        source=f"operator (dashboard board form), {_utcnow()}",
        workspace=workspace,
    )


def compose_user_description(
    title: str, *, name: str, details: str = "", workspace: str = "",
) -> str:
    """The description of an issue a person filed from a session's detail
    panel, assigned to that session on the spot (claunch-4g76d).

    The goal is the title, then whatever the person typed under it -- the
    words the worker's intake reads as the round's goal. The 출처 line names
    the person and the session, because the two are different facts here:
    who asked (``created_by``) and who was told to do it (``assignee``).
    """
    goal = title.strip()
    if details.strip():
        goal = f"{goal}\n\n{details.strip()}"
    return render_spec(
        goal,
        scope=(
            "(filed from the session's detail panel -- the assignee fills "
            "this in at intake)"
        ),
        source=(
            f"user (dashboard detail panel), {_utcnow()}, "
            f"filed for and assigned to session {name}"
        ),
        workspace=workspace,
    )


def compose_filed_notice(
    name: str, issue_id: str, title: str, *, priority: int, primary: bool,
) -> str:
    """The block typed into a session a person just filed an issue for.

    The issue is on the board either way; this is what makes it "right away"
    for a session that would otherwise meet it only at its next board read.
    ``primary`` is whether it became the session's own issue (the session had
    none): then it carries the same ``issue: <id>`` line an opening task does,
    so an intake waiting for a goal reads it exactly as one. Otherwise it is
    one more item on the queue, and a round in progress is not interrupted --
    ``queue-next``/``queue-recheck`` read the same listing named here.
    """
    lines = [
        "---",
        "# claunch: the user filed an issue for you -- machine-generated",
        f"issue: {issue_id} -- {title}".rstrip(),
        f"filed by: {USER_ACTOR} (dashboard detail panel); assignee: {name}; "
        f"status: open; priority: P{priority}",
        f"read: claunch beads show {issue_id} --json -- its description is the goal",
    ]
    if primary:
        lines.append(
            "role: this is now this session's issue. If your cflow run is "
            "waiting for a goal, take it as this round's goal now (intake: "
            "move it to in_progress with the run id)."
        )
    else:
        lines.append(
            "role: it is queued behind your current work. Do not drop the "
            "item you are on: your queue step (`claunch beads list --assignee "
            f"{name} --status open --status in_ready --limit 0 --json`) picks "
            "it up. If your run is idle waiting for a goal, take it now."
        )
    lines += [
        "reply: none -- the board is the record.",
        "---",
    ]
    return "\n".join(lines)


def check_new_issue(body: dict) -> dict:
    """Read a board create request, or refuse it.

    Answers the normalised fields; raises :class:`BoardRequestError` with the
    reason otherwise. Pure, so the rules are testable without a board, and
    the one place they are written -- the route validates nothing of its own.

    What it refuses and why:

    * no title -- an issue with no title is unfindable on a board of a
      thousand, and every listing this dashboard draws is titles.
    * a priority outside 0..4, or one that is not a number. ``br`` takes
      ``P2`` as well as ``2``; both are read here and stored as the number.
    * a type the workflows do not use. ``br`` would take the typo and the
      board would gain a category nothing filters on.
    * a workspace that is not registered. An issue naming a directory nobody
      registered sends its session nowhere, and nothing downstream reports
      it -- the same rule :meth:`Board.set_workspace` enforces.
    """
    title = str(body.get("title") or "").strip()
    if not title:
        raise BoardRequestError("an issue needs a title")

    raw_priority = body.get("priority", 2)
    if isinstance(raw_priority, str):
        raw_priority = raw_priority.strip().lstrip("pP") or "2"
    try:
        priority = int(raw_priority)
    except (TypeError, ValueError):
        raise BoardRequestError(f"priority must be a number, not {body.get('priority')!r}")
    if not MIN_PRIORITY <= priority <= MAX_PRIORITY:
        raise BoardRequestError(
            f"priority must be {MIN_PRIORITY}..{MAX_PRIORITY}, not {priority}"
        )

    issue_type = str(body.get("type") or body.get("issue_type") or "task").strip()
    if issue_type not in KNOWN_TYPES:
        raise BoardRequestError(
            f"unknown type {issue_type!r} (known: {', '.join(KNOWN_TYPES)})"
        )

    raw_labels = body.get("labels") or []
    if isinstance(raw_labels, str):
        raw_labels = raw_labels.split(",")
    labels = [str(l).strip() for l in raw_labels if str(l).strip()]
    if OPERATOR_LABEL not in labels:
        labels.insert(0, OPERATOR_LABEL)
    if any("," in l for l in labels):
        raise BoardRequestError("a label cannot contain a comma")

    workspace = str(body.get("workspace") or "").strip()
    if workspace and workspaces.get(workspace) is None:
        raise BoardRequestError(
            f"no workspace named {workspace!r} -- register it with "
            "'claunch workspace add <dir>' first"
        )

    status = str(body.get("status") or "open").strip()
    if status not in ("open", "in_ready"):
        raise BoardRequestError(
            "a new issue starts open, or in_ready when its spec has been "
            f"reviewed -- not {status!r}"
        )

    return {
        "title": title,
        "description": str(body.get("description") or "").strip(),
        "priority": priority,
        "type": issue_type,
        "labels": labels,
        "assignee": str(body.get("assignee") or "").strip(),
        "workspace": workspace,
        "status": status,
        "parent": str(body.get("parent") or "").strip(),
    }


def none_mode(body: dict) -> Optional[str]:
    """Which "no issue" answer a creation request carries, or ``None``.

    Pure and body-only, and the single place the wire spelling is read: every
    other caller asks this rather than comparing ``body["beads"]`` itself, so
    a request that says "no issue" can never mean one thing to the code that
    skips minting and another to the code that writes the opening block --
    which is the shape the session-guesses-its-own-goal failure had.

    ``False`` and ``"none"`` are :data:`NONE_WAIT`, unchanged from before the
    answer was split in two. Anything else, including ``True`` and a missing
    key, is not a "no issue" answer at all.
    """
    value = body.get("beads")
    if value is False:
        return NONE_WAIT
    if isinstance(value, str):
        key = value.strip().lower()
        if key in _NONE_ALIASES:
            return NONE_WAIT
        if key == NONE_AUTO:
            return NONE_AUTO
        if key == ISSUE_PENDING:
            return ISSUE_PENDING
    return None


# Workflows whose sessions have no terminal for the board. An application
# (gds6's plane) starts one per analysis job as ``job-<id>``: the opening task
# is the whole specification, the result goes to that application's submission
# tool, and the work-scope of the job forbids terminal and git commands. The
# board otherwise costs such a session two turns it cannot spend on anything
# the board is for -- "keep its status current" on the way in and the
# wind-down block on the way out. In one measured corpus those turns were
# 70.5% of the job sessions' tokens (claunch-nwnt5).
TERMINALLESS_WORKFLOWS = frozenset({"gds-job-v2"})


def default_board_answer(body: dict) -> Optional[str]:
    """Fill in the "no issue" answer that a terminal-less workflow implies.

    A request that names a workflow in :data:`TERMINALLESS_WORKFLOWS` and says
    nothing about the board of its own accord gets :data:`NONE_WAIT` written
    into ``body["beads"]`` -- the same answer a caller sends when it wants no
    issue, so every reader downstream already agrees on what it means: no
    issue is minted, and the opening says so
    (:func:`compose_none_note`).

    This lives beside :func:`none_mode` because it is the same question with
    one more way to answer it, and it is answered in the request rather than
    in :meth:`Board.ensure_issue` so that the caller, the report and the
    opening all read one answer. Without it the answer depends on every
    caller remembering to send it: the caller that stopped doing so (gds6
    before 0748d3ca) silently got the board back.

    An answer the request gave itself always wins, on either side: "no issue"
    is already this answer, and ``beads: true``, ``issue`` or ``issue_text``
    name a record on purpose -- a caller that wants one on purpose still gets
    one.

    Only the body's own board fields answer for the request: ``beads``,
    ``issue`` and ``issue_text``. An ``issue: <id>`` line in the task or
    context prose does not, unlike :func:`adopt_input_issue`, which reads
    exactly those refs. Adopting the prose here would restore the cost this
    function removes: the adopted issue puts "keep its status current" back
    into the opening (:func:`compose_link_note`) and the wind-down block back
    on the way out -- together 70.5% of a job session's tokens in the measured
    corpus (claunch-nwnt5). A caller that wants the record on purpose sends
    ``issue`` or ``issue_text``; a task that names an id only to say what the
    job is about leaves the session with no issue, which is this workflow's
    answer anyway.

    Returns the mode it filled in, or ``None`` when it changed nothing.
    """
    if str(body.get("workflow") or "").strip() not in TERMINALLESS_WORKFLOWS:
        return None
    if body.get("beads") is not None:          # the request answered already
        return None
    if str(body.get("issue") or "").strip():
        return None
    if str(body.get("issue_text") or "").strip():
        return None
    body["beads"] = False
    return NONE_WAIT


def compose_none_note(mode: str, *, session: str = "") -> str:
    """The block appended to the opening task when the answer was "no issue".

    Nothing used to be appended here, because there was no issue to name --
    and that silence was itself the bug. A session that is told nothing about
    the board cannot tell "the operator declined an issue" from "the mint
    failed" or from "the briefing lost it", so a workflow that asks it to
    check which of those happened (improv-worker's ``issue-check``) has no
    record to check and falls through to the branch that searches the board.
    An answer the operator gave has to reach the session that it is about.

    The two modes say opposite things about the same absence, so each spells
    out the action it forbids as well as the one it allows -- a session told
    only "no issue was created" would still be free to conclude that finding
    one is helpful.
    """
    who = session or "$CLAUNCH_SESSION"
    if mode == ISSUE_PENDING:
        # Its own first word, not "no issue:": the session does have an
        # issue, it has not been told which yet -- a session that read this
        # as either "no issue" answer would wait forever or go shopping.
        return (
            "start issue pending: this session was created with the board "
            "answer \"an existing issue\" and no issue was picked yet. Nothing "
            "was minted for you and nothing is assigned to you, and the run's "
            "start input 'issue' is empty. Do NOT search the board for work "
            "to adopt and do not mint an issue. Wait for the user or your "
            "parent to name the issue. When they do, write it into the run "
            "with the flow_input tool (name 'issue', value the id; without "
            "MCP: `claunch cflow2 input issue <id>`) if your run declares that "
            "input, then read it (`claunch beads show <id> --json`) and take "
            "it as an assigned issue (`claunch beads update <id> --assignee "
            + who + " --status in_progress`)."
        )
    if mode == NONE_AUTO:
        return (
            "no issue: this session was created with the board answer "
            "\"no issue -- assign yourself\". Nothing was minted for you and "
            "nothing is assigned to you, and that is deliberate: picking your "
            "own work off the board is what you are here for. Read the board "
            "(`claunch beads list --status open --json`), take the issue that "
            "fits (`claunch beads update <id> --assignee " + who + " "
            "--status in_progress`), and say in your first report which one "
            "you took and why. You do NOT need anyone to confirm that choice. "
            "If nothing on the board fits, say so rather than minting an "
            "issue for work nobody asked for."
        )
    return (
        "no issue: this session was created with the board answer "
        "\"no issue -- wait for instructions\". Nothing was minted for you and "
        "nothing is assigned to you, and that is deliberate. Do NOT search the "
        "board for work to adopt and do not mint an issue for yourself. Your "
        "goal is the opening task above; if there is none, stay where you are "
        "and wait for the user to type one."
    )


class BoardRequestError(ValueError):
    """A creation request whose board answer contradicts itself."""


class IssueNotOnBoard(BoardRequestError):
    """A creation request's ``issue`` field names an issue the board says
    does not exist (a reference in the task's prose never raises this).

    Raised by :meth:`Board.ensure_issue` only when the board was read and the
    id is not on it -- a typo, or an issue of another board. A request that
    names its issue and starts a session with none is the silent half of the
    failure the rest of this module refuses (claunch-z7b0n, W1): the operator
    sees a session start and never learns it is not on the issue they gave.
    A board that cannot be read at all is not this error -- that session
    still starts, with the reason reported beside it.
    """

    def __init__(self, issue: str, board: str):
        self.issue = issue
        self.board = board
        super().__init__(
            f"issue {issue!r} is not on the board at {board} — check the id, "
            "or create the session in the directory whose board holds it"
        )


def check_request(body: dict) -> None:
    """Refuse a creation request that asks for two board answers at once.

    The board question has exactly one answer per session, and each of the
    three ways of giving it is a different key: ``issue_text`` writes a new
    one, ``issue`` (or an ``issue: <id>`` inside the task or context) adopts
    one that exists, a "no issue" answer (:func:`none_mode` -- ``beads:
    false`` or ``beads: "none-auto"``) asks for none. Sent together they are
    not a preference to resolve — :meth:`Board.ensure_issue` would take the
    adopt branch and the written text would vanish without a word, which is
    the failure shape this whole area was built to remove. So the request is
    refused with both halves named instead.

    Pure and body-only: every field it reads is one the caller sent, and the
    session definition's own ``task``/``issue`` are built from these same
    keys, so there is no conflict here that the body does not already show.
    Raises :class:`BoardRequestError` (a ``ValueError``); the HTTP layer turns
    that into a 400 before anything is created.

    :data:`ISSUE_PENDING` ("an existing issue, not picked yet") is refused
    beside any issue the request does name -- the ``issue`` field or an
    ``issue: <id>`` in the task or context: an issue cannot be both named and
    still to come (claunch-5p2j4).
    """
    if none_mode(body) == ISSUE_PENDING:
        named = str(body.get("issue") or "").strip()
        if named:
            raise BoardRequestError(
                f"'beads: {ISSUE_PENDING}' says the issue is not picked yet and "
                f"'issue' names {named!r} — a request cannot mean both. Send "
                "one: drop 'beads' to work the issue you named"
            )
        refs = issue_refs(body.get("task"), body.get("context"))
        if refs:
            raise BoardRequestError(
                f"'beads: {ISSUE_PENDING}' says the issue is not picked yet, but "
                f"the task or context names issue {refs[0]!r} ('issue: "
                f"{refs[0]}') — a request cannot mean both. Send one"
            )
    text = str(body.get("issue_text") or "").strip()
    if not text:
        return
    named = str(body.get("issue") or "").strip()
    if named:
        raise BoardRequestError(
            f"'issue_text' writes a new issue and 'issue' adopts {named!r} — "
            "a request cannot mean both. Send one: drop 'issue_text' to work "
            "the issue you named, or drop 'issue' to have one written from "
            "that text"
        )
    none = none_mode(body)
    if none:
        raise BoardRequestError(
            f"'issue_text' writes a new issue and the board answer "
            f"'beads: {none}' asks for none — a request cannot mean both. "
            "Send one"
        )
    refs = issue_refs(body.get("task"), body.get("context"))
    if refs:
        raise BoardRequestError(
            f"'issue_text' writes a new issue, but the task or context names "
            f"issue {refs[0]!r} ('issue: {refs[0]}'), which would be adopted "
            "instead — a request cannot mean both. Drop 'issue_text', or take "
            "that reference out of the text"
        )


def adopt_input_issue(body: dict, inputs: Optional[dict]) -> None:
    """Fold a v2 run's ``inputs.issue`` into the board answer of ``body``.

    TEMPORARY (claunch-z7b0n), for the v1 -> v2 migration: a v2 workflow
    still declares an ``issue`` start input, while the board link is the
    daemon's (``Board.ensure_issue`` reads ``body["issue"]`` only). Two
    places then name the session's issue, and the run's copy is overwritten
    with the board's after the link is made (``_onboard_and_launch``). Remove
    this function, its call and that overwrite once no v2 workflow declares
    an ``issue`` input -- the board link is then the one answer.

    An input that arrives with no board answer (no ``issue``, no "no issue"
    answer, no ``issue_text``, no ``issue: <id>`` in the task or context)
    becomes the board answer: it is moved into ``body["issue"]`` so the
    adoption rules take or join it, instead of a new issue being minted for
    the same work. An input that contradicts the board answer is refused, as
    :func:`check_request` refuses two board answers -- neither half is
    dropped without a word. Raises :class:`BoardRequestError`.
    """
    wanted = str((inputs or {}).get("issue") or "").strip()
    if not wanted:
        return
    named = str(body.get("issue") or "").strip()
    if named and named != wanted:
        raise BoardRequestError(
            f"the workflow input 'issue' is {wanted!r} and the board answer "
            f"adopts {named!r} — a request cannot mean both. Send one: clear "
            "the input, or pick the same issue on the board"
        )
    none = none_mode(body)
    if none == ISSUE_PENDING:
        raise BoardRequestError(
            f"the workflow input 'issue' is {wanted!r} and the board answer "
            f"'beads: {none}' says the issue is not picked yet — a request "
            "cannot mean both. Send one: pick that issue on the board, or "
            "clear the input"
        )
    if none:
        raise BoardRequestError(
            f"the workflow input 'issue' is {wanted!r} and the board answer "
            f"'beads: {none}' asks for none — a request cannot mean both. "
            "Send one"
        )
    if str(body.get("issue_text") or "").strip():
        raise BoardRequestError(
            f"the workflow input 'issue' is {wanted!r} and 'issue_text' writes "
            "a new issue — a request cannot mean both. Send one"
        )
    refs = issue_refs(body.get("task"), body.get("context"))
    if not named and refs and refs[0] != wanted:
        raise BoardRequestError(
            f"the workflow input 'issue' is {wanted!r}, but the task or "
            f"context names issue {refs[0]!r} ('issue: {refs[0]}') — a request "
            "cannot mean both. Send one"
        )
    if not named:
        body["issue"] = wanted


def adoption(
    issue: dict, *, session: str, running: Callable[[str], Optional[bool]]
) -> dict:
    """Whether ``session`` may take ``issue`` as its own, or only joins it.

    Pure, and the whole ownership rule in one place: a creation request that
    names an existing issue must never quietly move it off somebody who is
    still working it, and must never leave a free issue unassigned either.

    ``running(name)`` answers what the daemon knows about a name that appears
    as an assignee: ``True`` a session of that name is running here, ``False``
    it is a session of ours that has exited, ``None`` it is nobody the daemon
    knows (a human, a session on another machine).

    The answer is ``{"mode": TAKE|JOIN, "held_by": str|None, "why": str}``:

    - no assignee at all -> TAKE. This is the "빈 beads" case: assign it.
    - assignee is this session already -> TAKE, and the caller writes nothing.
    - assignee is a session that has EXITED -> TAKE. Its exit sweep already
      returned the issue to ``open``; leaving the dead name on it would make
      every future request join a session that cannot answer.
    - assignee is a RUNNING session -> JOIN. Two assignees is the conflict;
      the daemon refuses to create one and hands the two sessions each
      other's names instead.
    - assignee is a name the daemon does not know -> JOIN, for the same
      reason a human's name is not the daemon's to overwrite.
    """
    holder = str(issue.get("assignee") or "").strip()
    if not holder:
        return {"mode": TAKE, "held_by": None, "why": "unassigned"}
    if holder == session:
        return {"mode": TAKE, "held_by": None, "why": "already yours"}
    state = running(holder)
    if state is False:
        return {"mode": TAKE, "held_by": holder, "why": f"{holder} has exited"}
    if state is None:
        return {
            "mode": JOIN, "held_by": holder,
            "why": f"{holder} is not a session on this daemon",
        }
    return {"mode": JOIN, "held_by": holder, "why": f"{holder} is running"}


def compose_link_note(
    issue: str,
    *,
    mode: str,
    held_by: Optional[str] = None,
    mesh: str = "",
    text: bool = False,
) -> str:
    """The ``issue: <id>`` line appended to a new session's opening task.

    One sentence per thing the agent has to know and cannot find out on its
    own: which record is its own, whether it is the assignee, and — when it
    is not — who to settle that with and how. The read command is spelled out
    because the workflows teach that exact call.

    ``text`` is the fourth such thing, and the newest: the issue was minted
    from text the operator wrote into the creation form, so it says something
    the opening task does not. An agent told "registered from this task" would
    reasonably skip reading a record it believes it has already read — which
    is exactly the half of its instructions it would then be missing.
    """
    read = f"read it with `claunch beads show {issue} --json`"
    if mode == JOIN:
        holder = held_by or "another session"
        settle = (
            f"talk to {holder} on mesh {mesh} "
            f'(`claunch mesh send {mesh} {holder} "..."`)'
            if mesh
            else f"raise it with {holder} through whoever created you"
        )
        return (
            f"issue: {issue} -- the board record you were pointed at. "
            f"{holder} is assigned to it and still running, so you are JOINED "
            f"to it, NOT its assignee: {read}, and do not run `claunch beads "
            f"update {issue} --assignee ...` on it. Settle ownership first -- "
            f"{settle} -- and leave a comment saying what you agreed "
            f"(`claunch beads comments add {issue} \"...\"`)."
        )
    if mode == TAKE:
        return (
            f"issue: {issue} -- your board record, assigned to you; {read} "
            "and keep its status current (claunch beads update/comments)."
        )
    if text:
        return (
            f"issue: {issue} -- your board record. It was written separately "
            f"from this opening task and says MORE than it does: {read} "
            "before you start, and treat that text as the specification. Keep "
            "its status current (claunch beads update/comments)."
        )
    return (
        f"issue: {issue} -- your board record, registered from this task; "
        f"{read} and keep its status current (claunch beads update/comments)."
    )


def compose_join_notice(joiner: str, issue: dict, *, holder: str) -> str:
    """What the daemon tells the session that already holds an issue.

    It reports rather than asks — the holder keeps the assignment either way,
    so there is nothing here that stops if it is ignored — and it says the two
    things the holder cannot see from its own terminal: that a second session
    now exists on its issue, and which of them is going to do the work.
    """
    return (
        f"beads: session {joiner} was just created on {issue.get('id')} "
        f"({issue.get('title') or 'no title'}), which is assigned to you. "
        f"The daemon did NOT move the assignment -- {holder} is still its "
        "assignee. Settle which of you owns it: either hand it over "
        f"(`claunch beads update {issue.get('id')} --assignee {joiner}`) or "
        f"tell {joiner} what slice to take, and record the answer as a "
        f"comment on the issue."
    )


def compose_winddown(name: str, issues: Sequence[dict], grace: float) -> str:
    """The block typed into a session that is about to be ended.

    English, like every other block the daemon types. It says what is about
    to happen, lists the issues the session holds, and asks for the smallest
    set of board writes that keep the work findable: finished work to
    ``in_review`` with its evidence, unfinished work with a ``HANDOFF``
    comment. Closing is not asked for — that stays the leader's — and the
    return to ``open`` is the daemon's own job once the process is gone.
    """
    lines = [
        "---",
        "# claunch: this session is being ended -- machine-generated",
        "An operator or your parent asked to end this session. Before it is "
        "stopped, settle your work on the board so nothing is lost with the "
        "context. Your issues:",
    ]
    for i in issues:
        lines.append(
            f"- {i.get('id')} [{i.get('status')}] {i.get('title') or ''}".rstrip()
        )
    lines += [
        "Do now, in this order, with `claunch beads ...`:",
        "1. Commit (or stash) anything worth keeping; note the branch and "
        "hash in a comment: `claunch beads comments add <id> \"<branch> @ "
        "<hash>, tests N/M\"`.",
        "2. Finished work: `claunch beads update <id> --status in_review`.",
        "3. Unfinished work: `claunch beads comments add <id> \"HANDOFF: what "
        "is done, what is left, where it is\"` and leave the status alone — "
        "the daemon returns it to open when you exit.",
        f"4. Then stop: answer `done` and do nothing else. This session is "
        f"terminated once you go idle, or after {int(grace)}s regardless.",
        "---",
    ]
    return "\n".join(lines)


def sweep_plan(
    issues: Sequence[dict], name: str, *, exit_code: Optional[int]
) -> List[List[str]]:
    """The ``br`` writes an exit calls for — pure, so a test can read them.

    What the session was *assigned* is touched as before: ``in_progress``
    goes back to ``open`` with a comment naming the exit (the leader's own
    orphan rule, done at the moment it becomes true instead of at the next
    board check); the daemon's own placeholder, still ``open`` and never
    taken up, is closed. ``in_ready`` keeps its completed triage, while
    ``in_review`` and ``blocked`` are somebody else's turn; all three are
    left as they are.

    Two more shapes are the session's own *follow-up* issues rather than its
    assignment — things it filed for later and that later never came,
    because it exited first. Both are ``created_by == name`` and still
    ``open``/``in_ready``: one nobody ever picked up (no assignee) gets a
    comment marking it an orphaned follow-up, so the leader's own 3-day
    sweep can find it; one it queued to itself (``assignee == name``, and
    not the daemon's own placeholder — that one already closed above and is
    told apart by the ``session`` label) is released back to the pool, its
    assignee cleared, with a comment of the same kind.

    The last shape is a follow-up a *parent* filed and handed to this session
    at its wrapup (``delegated`` label, claunch-zc5ga): still ``open`` or
    ``in_ready`` means the exiting child never took it up, and nothing else
    would release it -- it was not created here and never went in_progress.
    It is released the same way, and the label comes off with the assignee.
    """
    plan: List[List[str]] = []
    code = "unknown" if exit_code is None else str(exit_code)
    for i in issues:
        iid = str(i.get("id") or "")
        if not iid:
            continue
        status = i.get("status")
        assignee = i.get("assignee")
        created_by = i.get("created_by")
        labels = i.get("labels") or []
        if assignee == name:
            if status == "in_progress":
                plan.append(
                    ["comments", "add", iid,
                     f"SESSION ENDED: {name} exited (code {code}); returned to open "
                     f"by the claunch daemon — reassign or resume"]
                )
                plan.append(["update", iid, "--status", "open"])
            elif (
                status == "open"
                and SESSION_LABEL in labels
                and created_by == name
            ):
                plan.append(
                    ["close", iid, "--reason",
                     f"session {name} ended (code {code}) before taking this up"]
                )
            elif (
                status in ("open", "in_ready")
                and created_by == name
                and SESSION_LABEL not in labels
            ):
                plan.append(
                    ["comments", "add", iid,
                     f"SESSION ENDED: creator {name} exited (code {code}); "
                     f"self-queued follow-up released to the pool "
                     f"(SELF-QUEUE RELEASED)"]
                )
                plan.append(["update", iid, "--assignee", ""])
            elif (
                status in ("open", "in_ready")
                and created_by != name
                and DELEGATED_LABEL in labels
            ):
                plan.append(
                    ["comments", "add", iid,
                     f"SESSION ENDED: delegate {name} exited (code {code}) before "
                     f"taking this up; delegated follow-up released to the pool "
                     f"(DELEGATION RELEASED)"]
                )
                plan.append(
                    ["update", iid, "--assignee", "", "--remove-label", DELEGATED_LABEL]
                )
        elif (
            not assignee
            and created_by == name
            and status in ("open", "in_ready")
        ):
            plan.append(
                ["comments", "add", iid,
                 f"SESSION ENDED: creator {name} exited (code {code}); "
                 f"follow-up left unassigned (ORPHANED FOLLOW-UP)"]
            )
    return plan


# --------------------------------------------------------------------------- #
# the board
# --------------------------------------------------------------------------- #
def _board_root(cwd: str) -> Optional[Path]:
    """The root of the board a directory files on — :func:`cli_beads.resolve`
    reduced to the key this class groups by.

    The daemon keys every cache, lock and view by the root rather than by the
    database, because a root resolves to exactly one database
    (:func:`beads_db.ref_for_root`) while the reverse is not true: two boards
    may be pointed at one file by a ``beads.boards`` override (the retired
    ``claunch-default`` pin was one, claunch-58gv7).
    """
    ref = cli_beads.resolve(cwd)
    return ref.root_path if ref is not None else None


async def _run_with_deadline(
    argv: List[str], cwd: str, deadline: float
) -> Tuple[int, str, str]:
    """Fork ``argv`` off the event loop thread and wait at most ``deadline``.

    Off the loop thread because on Windows the Proactor loop's transport calls
    Popen -- pipe setup and CreateProcess -- on the loop thread itself. py-spy
    put 106 of 1167 loop samples there (40s, live daemon, claunch-y9ax9),
    every one a stall of every HTTP request and terminal socket.

    Not ``subprocess.run(timeout=)``: after it kills the child it calls
    ``communicate()`` again with no limit, and the ``br`` this guards against
    had been killed and still never finished terminating (claunch-9urxl).
    On the deadline the child is killed and left behind, and so is the
    thread waiting on it -- a daemon thread, so it does not hold the
    process's exit either.
    """
    loop = asyncio.get_running_loop()
    done = loop.create_future()
    started: Dict[str, subprocess.Popen] = {}

    def settle(result, exc) -> None:
        if done.done():
            return
        if exc is not None:
            done.set_exception(exc)
        else:
            done.set_result(result)

    def work() -> None:
        result, error = None, None
        try:
            proc = subprocess.Popen(
                argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
            started["proc"] = proc
            out, err = proc.communicate()
            result = (proc.returncode, out, err)
        except BaseException as exc:  # noqa: BLE001 -- handed to the awaiting caller
            error = exc
        try:
            loop.call_soon_threadsafe(settle, result, error)
        except RuntimeError:  # the loop closed while br ran
            pass

    threading.Thread(target=work, name="br", daemon=True).start()
    try:
        code, out, err = await asyncio.wait_for(asyncio.shield(done), deadline)
    except asyncio.TimeoutError:
        proc = started.get("proc")
        if proc is not None:
            log.warning(
                "beads: br pid %s ran past %.0fs, killed and no longer waited on: %s",
                proc.pid, deadline, " ".join(argv[3:])[:120],
            )
            try:
                proc.kill()
            except OSError:
                pass
        raise
    return (
        code or 0,
        out.decode("utf-8", "replace"),
        err.decode("utf-8", "replace"),
    )


class BoardBackend(Protocol):
    """How a :class:`Board` reaches one tracker implementation.

    Phase 1 has exactly one implementation, :class:`LocalBackend`, which
    forks ``br`` in the board's own directory. The interface exists so a
    second one -- a ``bd serve`` over HTTP on another host, in a later step
    of claunch-6hhbz -- can be put in its place without :class:`Board`'s
    callers learning about it.

    A backend never mixes implementations: whichever one is injected answers
    every call for that board, so a process reads one tracker's encoding
    throughout (see the note above ``cli_beads.BINARY``).

    ``board_id`` is what the board is identified by. In phase 1 it is the
    board's :class:`beads_db.BoardRef` / its local directory, because every
    board is local; a backend that reaches another host has to be told
    which board there, and that is the later step's question, not this
    interface's.

    ``transport`` is the one thing a caller asks a backend about itself
    rather than about the board: whether its commands reach the board's
    own host, or cross a network to another. The call policy needs it
    because one command -- declaring the custom statuses -- is legitimate
    on the host that owns the board and pointless from anywhere else
    (:meth:`Board._ensure_policy`). Keying that on the ``transport`` keeps
    the test where the fact lives. Keying it on "is the caller claunch's own
    code" would not work: a worker daemon runs the same code, so that test
    would open the exception to exactly the remote caller it is meant to
    refuse.
    """

    #: ``"local"`` or ``"remote"``. REQUIRED: :class:`Board` refuses a
    #: backend that does not declare one (:func:`_transport_of`), because the
    #: value decides whether this process may write the board's
    #: configuration and a missing declaration must not read as permission.
    #: ``LocalBackend`` declares ``"local"``.
    transport: str

    async def run(
        self, argv: List[str], cwd: str
    ) -> Tuple[int, str, str]:
        """Run one composed command and answer ``(code, stdout, stderr)``."""
        ...

    async def exists(self, ref: beads_db.BoardRef) -> bool:
        """Whether the board's database is there yet."""
        ...

    async def ensure(self, beads_dir: Path) -> bool:
        """Declare the board's custom statuses; whether anything was written."""
        ...

    def available(self) -> bool:
        """Whether this backend can read the board at all."""
        ...

    async def capabilities(self) -> Set[str]:
        """What this backend advertises beyond the base command contract."""
        ...


class LocalBackend:
    """The ``br`` binary on this machine, run as a subprocess.

    ``runner`` runs a ``br`` argv in a directory and answers ``(code,
    stdout, stderr)``; the default forks the real binary, tests hand in a
    fake. ``clock`` is injected so a test can step over the PATH-recheck
    window instead of reaching into the cache.
    """

    #: How long a "``br`` is not on PATH" answer is reused before PATH is
    #: walked again, so installing it mid-run is noticed without a restart.
    WHICH_MISS_TTL = 30.0

    #: This backend forks the binary on the machine the board lives on.
    transport = "local"

    def __init__(
        self,
        runner: Optional[Runner] = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        deadline: float = BR_DEADLINE,
    ) -> None:
        self._runner = runner
        self._clock = clock
        self._deadline = deadline
        #: ``br`` was found on PATH (sticky), and when PATH was last walked.
        self._which_found = False
        self._which_checked = 0.0
        #: ``serve base URL -> monotonic time its stuck mark expires``.
        self._wedged: Dict[str, float] = {}
        #: ``(root, url) -> None``, called once when a serve is first marked
        #: stuck. :class:`Board` sets it so the daemon can restart that serve.
        #: Called from the reading thread, so it must return at once.
        self.on_serve_wedged: Optional[Callable[[Path, str], None]] = None
        #: ``(url) -> None``, called before a serve read goes out, so the
        #: daemon's idle clock knows this board's serve is in use
        #: (claunch-k0cs6.1). :class:`Board` sets it. Called from the reading
        #: thread, so it must return at once.
        self.on_serve_used: Optional[Callable[[str], None]] = None

    async def run(self, argv: List[str], cwd: str) -> Tuple[int, str, str]:
        """Run ``argv`` and answer ``(code, stdout, stderr)``, or raise
        :class:`cli_beads.BeadsError` once it has run past the deadline --
        so the caller's board lock is released (claunch-9urxl)."""
        try:
            if self._runner is not None:
                return await asyncio.wait_for(self._runner(argv, cwd), self._deadline)
            return await _run_with_deadline(argv, cwd, self._deadline)
        except asyncio.TimeoutError:
            raise cli_beads.BeadsError(
                f"br {' '.join(argv[3:])[:80]} did not finish in "
                f"{self._deadline:.0f}s"
            ) from None

    async def exists(self, ref: beads_db.BoardRef) -> bool:
        # Several stats and a read of the board's mode files: off the loop.
        return await asyncio.to_thread(ref.exists)

    async def ensure(self, beads_dir: Path) -> bool:
        return await asyncio.to_thread(cli_beads.ensure_policy, beads_dir)

    def available(self) -> bool:
        """Whether ``br`` can be run at all (a fake runner counts).

        Cached, because this is asked on every board view, every session view
        and every session list, and the detail panel polls one of those every
        five seconds per open card. ``shutil.which`` stats each PATH entry
        once per ``PATHEXT`` suffix on Windows, so one answer is dozens of
        filesystem calls on the event loop. A hit is kept for the life of the
        daemon; a miss for :data:`WHICH_MISS_TTL` seconds.

        The two halves are deliberately not symmetric. A hit is permanent
        because the failure mode of caching it is nothing: the binary is
        there, and if it later starts failing that surfaces as a
        ``BeadsError`` from the call itself rather than as a board that
        silently looks absent. A miss is re-walked because a daemon that
        started before ``br`` was installed has to notice it without a
        restart.
        """
        if self._runner is not None:
            return True
        if self._which_found:
            return True
        now = self._clock()
        if now - self._which_checked < self.WHICH_MISS_TTL:
            return False
        self._which_checked = now
        self._which_found = shutil.which(cli_beads.BINARY) is not None
        return self._which_found

    async def capabilities(self) -> Set[str]:
        """Nothing advertised beyond the base command contract.

        Local ``br`` has no discovery endpoint, so there is nothing to read.
        The vocabulary this set will hold is the whitelist step's to define
        (claunch-6hhbz step 2); until then an empty set means "no extra
        claims", not "nothing works" -- :meth:`available` answers that.
        """
        return set()

    # ------------------------------------------------------------------ #
    # bulk reads through a loopback ``bd serve`` (claunch-nw6b1, A')
    # ------------------------------------------------------------------ #
    #: ``root -> the bd serve URL for that board, or None``. :class:`Board`
    #: sets it (one LocalBackend answers for every local board, so the
    #: address is per board, per call -- :func:`beads_db.bd_serve_url`).
    serve_url_for: Optional[Callable[[Path], Optional[str]]] = None

    def serves(self, root: Path) -> bool:
        """Whether ``root``'s board has a ``bd serve`` configured AND that
        serve is not marked stuck, so a stuck serve sends its readers to
        ``br`` instead of keeping them waiting (claunch-5709m)."""
        url = self.serve_url_for(root) if self.serve_url_for else None
        return bool(url) and not self._is_wedged(url)

    def _is_wedged(self, url: str) -> bool:
        key = _wedge_key(url)
        until = self._wedged.get(key)
        if until is None:
            return False
        if self._clock() < until:
            return True
        self._wedged.pop(key, None)
        return False

    def _mark_wedged(self, root: Path, url: str) -> None:
        first = not self._is_wedged(url)
        self._wedged[_wedge_key(url)] = self._clock() + SERVE_WEDGE_TTL
        hook = self.on_serve_wedged
        if first and hook is not None:
            try:
                hook(root, url)
            except Exception:  # noqa: BLE001 -- a reader must not fail on it
                log.exception("beads: the stuck-serve hook failed for %s", url)

    async def dependencies(self, root: Path, ids: Sequence[str]) -> dict:
        """``GET /v0/beads/dependencies`` for ``ids`` (at most
        :data:`DEPS_BATCH`): ``{"items": [...], "missing": [...]}``."""
        doc = await self._serve_get(
            root, "/v0/beads/dependencies", [("issue_id", str(i)) for i in ids])
        missing = doc.get("missing") if isinstance(doc, dict) else None
        return {"items": _envelope_rows(doc), "missing": list(missing or [])}

    async def family_row(self, root: Path, issue_id: str) -> dict:
        """``GET /v0/beads/issues/<id>?include_dependents=true``: the issue
        with ``dependencies[]`` (what it depends on) and ``dependents[]``
        (what depends on it)."""
        doc = await self._serve_get(
            root, f"/v0/beads/issues/{urllib.parse.quote(str(issue_id), safe='')}",
            [("include_dependents", "true")])
        if isinstance(doc, dict):
            for key in ("issue", "item"):
                if isinstance(doc.get(key), dict):
                    return doc[key]
            return doc
        return {}

    async def _serve_get(self, root: Path, path: str, query) -> object:
        """One GET against ``root``'s ``bd serve``; raises
        :class:`cli_beads.BeadsError` on anything but a 2xx JSON answer.

        No token is sent: whether a loopback serve keeps a token file is
        open decision 7. A 401 is therefore a failed read (the caller logs
        it and does not cache) and never an empty answer.
        """
        url = self.serve_url_for(root) if self.serve_url_for else None
        if not url:
            raise cli_beads.BeadsError(f"no bd serve configured for {root}")
        base = _loopback_base(url)
        if self._is_wedged(url):
            raise cli_beads.BeadsError(
                f"board API slow: bd serve {path} skipped, the serve at {base} "
                f"did not answer within {SERVE_LONG_WAIT:g}s and is marked stuck")
        full = f"{base}{path}?{urllib.parse.urlencode(query, doseq=True)}"
        # A serve read gets its OWN, short limit. ``self._deadline`` is the
        # ``br`` deadline (60 s) and waiting that out on a wedged serve is
        # exactly what made a gate sit for ~120 s and then report a live
        # daemon as unreachable (claunch-v9bpb.3). A serve answers in
        # milliseconds; one that has not answered by now is hung.
        deadline = min(self._deadline, SERVE_LONG_WAIT)

        def fetch():
            used = self.on_serve_used
            if used is not None:
                try:
                    used(url)
                except Exception:  # noqa: BLE001 -- a reader must not fail on it
                    log.exception("beads: the serve-use hook failed for %s", url)
            req = urllib.request.Request(full, headers={"Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=deadline) as resp:
                    return json.loads(resp.read() or b"null")
            except urllib.error.HTTPError as exc:
                body = (exc.read() or b"")[:200].decode("utf-8", "replace")
                hint = (" (the serve wants a token; whether to send one is "
                        "open decision 7)") if exc.code == 401 else ""
                raise cli_beads.BeadsError(
                    f"bd serve {path} answered {exc.code}{hint}: {body}") from None
            except (urllib.error.URLError, OSError, ValueError) as exc:
                cause = getattr(exc, "reason", exc)
                if isinstance(cause, (TimeoutError, socket.timeout)):
                    self._mark_wedged(root, url)
                    # A HUNG SERVE IS GIVEN UP ON, SAID AS WHAT IT IS. The
                    # worth of a serve is that it answers fast; one that has
                    # not answered in ``SERVE_LONG_WAIT`` will not answer
                    # this request either, and waiting the full ``br``
                    # deadline (60 s) is what made a gate sit for ~120 s and
                    # then report "cannot reach daemon" for a daemon that was
                    # up (claunch-v9bpb.3, claunch-k4trz item 5).
                    raise cli_beads.BeadsError(
                        f"board API slow: bd serve {path} did not answer inside "
                        f"{deadline:g}s — the serve is up but not answering; "
                        f"restart that board's serve (Settings ▸ Beads bd serve)"
                    ) from None
                raise cli_beads.BeadsError(f"bd serve {path} unreachable: {exc}") from None

        return await asyncio.to_thread(fetch)


_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _wedge_key(url: str) -> str:
    """The key a serve's stuck mark is kept under: its URL without a trailing
    slash, so the same serve spelled two ways is one mark."""
    return url.strip().rstrip("/")


def _loopback_base(url: str) -> str:
    """``url`` without a trailing slash, or :class:`cli_beads.BeadsError` when
    it is not plain http to a loopback address. The daemon reads a local
    board's own server; anything else would be a remote read, which goes
    through the relay (steps 4-5), never straight to a ``bd serve``."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
        host = (parts.hostname or "").lower()
        loopback = host in _LOOPBACK_HOSTS or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback or parts.scheme != "http" or parts.username or parts.password:
        raise cli_beads.BeadsError(f"bd serve URL is not loopback http: {url!r}")
    return f"http://{parts.netloc}{parts.path.rstrip('/')}"


def _envelope_rows(doc) -> List[dict]:
    """The rows of a bd list answer in any of its three envelopes: a bare
    array, ``{"items": [...]}`` or ``{"issues": [...]}``."""
    if isinstance(doc, list):
        rows = doc
    elif isinstance(doc, dict):
        rows = next((doc[k] for k in ("items", "issues")
                     if isinstance(doc.get(k), list)), [])
    else:
        rows = []
    return [r for r in rows if isinstance(r, dict)]


class RemoteUnavailable(cli_beads.BeadsError):
    """The board could not be reached at all, naming the layer that failed."""


class RemoteIssueNotFound(cli_beads.BeadsError):
    """The board host answered, and it holds no issue with that id.

    Not a :class:`RemoteUnavailable`: the link, the route and ``bd serve``
    all worked, so the board must not be marked unreachable for it
    (claunch-gjox8). The message keeps bd's own words
    (:data:`beads_relay.ISSUE_NOT_FOUND_DETAIL`), which is what
    :func:`_not_found` reads to look on the next board and what the API
    turns into a 404 -- the same answer a local board gives for an unknown id.
    """


class RemoteUnsupported(cli_beads.BeadsError):
    """A ``br`` argv this backend cannot map onto the peer's HTTP surface.

    Raised rather than answered with an empty result: an empty board and a
    call that failed must not look the same, because :meth:`Board.issues`
    caches whatever it gets and every view then paints a board with nothing
    on it. What is still unmapped after claunch-6hhbz.1 is ``search`` and
    ``comments <id>`` (no bd serve route) and any flag outside a verb's set.
    """


class RemoteBackend:
    """A board another daemon hosts, reached through ``/peer/beads/<board>``.

    ``machine`` is the relay backend name of the hosting daemon
    (``beads.remote.<board>`` in the settings); ``board`` is that board's own
    name in the host's ``beads.boards`` registry.

    Two boundaries are load-bearing, and both refuse instead of guessing:

    **What a call may be.** Only argv shapes this class can map onto a
    ``bd serve`` operation are carried. ``bd serve``'s HTTP surface is not
    ``br``'s argv surface -- measured on bd 1.3.4: there is no
    ``issues:list``, ``sort`` accepts ``created``/``priority`` and refuses
    ``updated_at``, and a write is a ``PATCH`` carrying a ``patch`` object
    rather than the flags ``br`` spells. :meth:`_operation` and :meth:`run`
    reconcile the shapes claunch calls (claunch-6hhbz.1); ``comments <id>``
    is answered by the board host's own CLI (``comments.list``,
    claunch-6hhbz.3); what is still unmapped -- ``search``, a flag outside a
    verb's set -- raises :class:`RemoteUnsupported`.

    **What a failure means.** :meth:`available` keeps the ``bool`` signature
    twelve call sites depend on, and :meth:`unavailable_reason` carries the
    layer that failed (see :mod:`daemon.beads_relay` for the five reasons).
    """

    #: This backend crosses a network to another host. REQUIRED: :class:`Board`
    #: reads it at construction and REFUSES a backend that does not declare
    #: one, because the value decides whether this process may write the
    #: board's configuration. Declaring ``"remote"`` is what makes
    #: ``config set``/``delete``/``edit`` and ``ensure`` refused.
    transport = "remote"

    def __init__(
        self,
        machine: str,
        board: str,
        *,
        transport: Optional[Callable] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.machine = machine
        self.board = board
        #: ``(machine, path, body) -> dict``, set by the daemon
        #: (:meth:`MeshManager.peer_http_json`). A test hands in a fake.
        self._transport = transport
        self._clock = clock
        #: Why the last failed call failed, as the view prints it.
        self._reason: Optional[str] = None

    def bind(self, transport: Callable) -> None:
        """Give this backend its way across the link.

        Separate from ``__init__`` because :class:`Board` is built before the
        mesh manager is (``api.build_app``), and the mesh manager is what
        holds the link.
        """
        self._transport = transport

    # ---- the BoardBackend protocol -------------------------------------- #
    async def run(self, argv: List[str], cwd: str) -> Tuple[int, str, str]:
        """Run one composed command and answer ``(code, stdout, stderr)``.

        The answer is JSON text, exactly as ``br`` would have printed it, so
        :meth:`Board.br`'s parsing is the same for both backends.

        Four argv shapes need more than one request, or a reshaped answer,
        and are handled here rather than in :meth:`_operation` (which maps
        exactly one argv onto exactly one operation). Each of them used to
        NARROW SILENTLY -- an answer that looks complete and is not:

        * ``show a b c`` -- ``br`` shows every id; one ``get`` carries one,
          so the rest were dropped with rc=0 (``search_anything`` asks for 40
          at a time). Now one ``get`` per id, answered as a list.
        * ``count`` -- bd answers ``{"total": N}`` where ``bd count --json``
          answers ``{"count": N}``, and a comma status list counts ZERO
          (measured, bd 1.3.4). Normalised to ``count``, one request per
          status, summed; and not asked at all when the host does not
          advertise ``issues.count``.
        * ``list --sort <name bd serve does not know>`` -- the key used to be
          dropped while ``limit`` stayed, so the host cut N rows in ITS order
          and the page re-sorted only those. Now the whole board is read
          (``limit=0``), ordered here, and cut to the asked limit.
        * ``dep list`` -- answered from ``get`` (``dependencies[]`` down,
          ``dependents[]`` up), which has no ``dependencies`` envelope the
          readers look for, so the rows are handed back as the list
          ``br dep list`` printed.
        """
        words = self._words(argv)
        head, rest = (words[0], words[1:]) if words else ("", [])
        if head == "show" and any(w.startswith("-") for w in rest):
            doc = await self._show_bundle(rest)
        elif head == "ready" and rest:
            doc = await self._ready_parent(rest)
        elif head == "show" and len([w for w in rest if not w.startswith("-")]) > 1:
            doc = await self._show_many(rest)
        elif head == "count":
            doc = await self._count(rest)
        elif head == "list" and any(w == "--label" or w.startswith("--label=")
                                    for w in rest):
            doc = await self._list_labelled(rest)
        elif head == "list" and _list_needs_local_order(rest):
            doc = await self._list_local_order(rest)
        elif head == "dep" and rest[:1] == ["list"]:
            doc = await self._dep_list(rest[1:])
        elif head == "export":
            doc = await self._export(rest)
        elif head == "comments" and rest[:1] != ["add"]:
            # ``bd comments <id> --json`` prints a bare list; the relay
            # answers ``{"items": [...]}``. Handed back as the list, so the
            # readers parse a remote board's comments the way they parse a
            # local one's.
            op, payload = self._operation(argv)
            doc = _envelope_rows(await self._call(op, payload))
        else:
            op, payload = self._operation(argv)
            doc = await (self._new_op(op, payload) if op in self.NEW_OPERATIONS
                         else self._call(op, payload))
        return 0, json.dumps(doc, ensure_ascii=False), ""

    async def exists(self, ref: beads_db.BoardRef) -> bool:
        """Whether the board is there: a readiness probe.

        ``ref.exists()`` is an ``is_file`` on THIS machine's disk, which is
        the wrong disk for a board on another host and would answer ``False``
        for every remote board.
        """
        return self.available()

    async def ensure(self, beads_dir: Path) -> bool:
        """Never writes a remote board's configuration (claunch-6hhbz step 2).

        Declaring the custom statuses is a ``config.set``, and a board's
        configuration belongs to the host that owns it. That host has already
        declared them, so ``False`` -- "nothing was written" -- is both the
        truthful answer and the one :meth:`Board._ensure_policy` expects.
        """
        return False

    def available(self) -> bool:
        """Whether this backend is WIRED to reach its board.

        Deliberately not a network probe. Twelve call sites ask this
        synchronously -- on the daemon's event loop, once per board view and
        once per session list -- and a round trip there would hold the loop
        for the timeout of a dead link. What they are asking is "is there a
        backend that can answer for this board", and for a remote board the
        answer is "yes, the link" as soon as the daemon wired one.

        Reachability is reported where it is actually learned: the call
        itself raises :class:`RemoteUnavailable` naming the layer
        (:meth:`_classify`), and :meth:`Board.unavailable_reason` carries
        that into the view. A bool that also meant "reachable" would have to
        be wrong somewhere -- it cannot be both cheap and current -- and
        being wrong in the "the board is not there" direction is the failure
        this epic exists to remove.
        """
        return self._transport is not None

    def unavailable_reason(self) -> Optional[str]:
        """The layer the last failed call named, or ``None``.

        Set when a call fails and cleared when one succeeds; this is what
        fills the Beads page's ``error`` field, so the five failure layers
        stay distinguishable instead of collapsing into one ``False``.
        """
        return self._reason

    async def capabilities(self) -> Set[str]:
        """What the board host's tracker says it can do.

        Read through the relay, so the set is the host's own account.
        :meth:`Board.capabilities` filters it through the call policy after
        this returns -- this answers "what can the tracker do", not "what
        will this daemon allow".
        """
        try:
            doc = await self._call("context", {})
        except cli_beads.BeadsError:
            return set()
        caps = doc.get("capabilities") if isinstance(doc, dict) else None
        return {str(c) for c in (caps or []) if isinstance(c, str)}

    # ---- internals ------------------------------------------------------ #
    async def _call(self, op: str, payload: dict) -> dict:
        if self._transport is None:
            self._reason = beads_relay.reason_text("no_link",
                                                   machine=self.machine)
            raise RemoteUnavailable(self._reason)
        try:
            doc = await self._transport(
                self.machine, f"/peer/beads/{self.board}",
                {"op": op, "payload": payload},
            )
        except Exception as exc:  # noqa: BLE001 -- PeerError, MeshError, a 4xx
            error = _remote_error(exc, self.machine, self.board)
            # A missing issue is an answer from a reachable board, not a
            # failed layer: it leaves the board's reason clear.
            self._reason = (None if isinstance(error, RemoteIssueNotFound)
                            else str(error))
            raise error from None
        self._reason = None
        return doc if isinstance(doc, dict) else {}

    @staticmethod
    def _words(argv: List[str]) -> List[str]:
        """``argv`` without the binary, the global options and ``--json``.

        ``Board._run_planned`` hands over the full invocation
        (``["bd", "--db", <path>, "--actor", <who>, ...]``), so the global
        options come first and their values are skipped as pairs before the
        subcommand is read.
        """
        words = list(argv)
        if words and words[0] in (cli_beads.BINARY, "br", "bd"):
            words = words[1:]
        cleaned: List[str] = []
        skip = False
        for word in words:
            if skip:
                skip = False
                continue
            if word in ("--db", "--actor"):
                skip = True
                continue
            if word == "--json":
                continue
            cleaned.append(word)
        return cleaned

    def _refuse(self, words: List[str], why: str) -> "RemoteUnsupported":
        return RemoteUnsupported(
            f"board {self.board!r}: `bd {_shown(words)}` has no remote "
            f"form — {why}. Refused rather than answered empty, because a "
            f"board that looks empty and a call that failed must not be the "
            f"same answer (claunch-6hhbz)"
        )

    def _operation(self, argv: List[str]) -> Tuple[str, dict]:
        """Map one argv onto ``(operation, payload)``, or refuse.

        One argv, one operation. The shapes that take several requests or a
        reshaped answer are :meth:`run`'s; this method answers their single
        request where one exists (``count`` with one status, ``dep list`` as
        its ``get``) so a test can see the mapping without a transport.

        A flag this method does not know is REFUSED, never dropped: a flag
        quietly left behind is a narrower write than the caller asked for,
        which is the failure the remote path exists to avoid.
        """
        cleaned = self._words(argv)
        if not cleaned:
            raise RemoteUnsupported(
                f"board {self.board!r}: an empty bd command has no remote form"
            )
        head, rest = cleaned[0], cleaned[1:]
        if head == "list":
            if _list_needs_local_order(rest):
                raise self._refuse(cleaned, "bd serve sorts by created and "
                                   "priority only; another sort goes through "
                                   "run(), which orders the rows here")
            return "list", _list_payload(rest)
        if head == "show":
            ids = [w for w in rest if not w.startswith("-")]
            if len(ids) != 1 or len(ids) != len(rest):
                raise self._refuse(cleaned, "one `get` carries exactly one id "
                                   "and no flags; several ids go through run()")
            return "get", {"id": ids[0]}
        if head in ("stats", "status"):
            return "stats", {}
        if head == "count":
            flags, pos = _flags(rest, _COUNT_FLAGS, self, cleaned)
            status = flags.get("--status")
            if pos or (status and "," in status):
                raise self._refuse(cleaned, "a comma status counts zero on bd "
                                   "serve; several statuses go through run()")
            return "count", _count_payload(flags)
        if head == "create":
            return "create", self._create_payload(rest, cleaned)
        if head == "update":
            return "update", self._update_payload(rest, cleaned)
        if head == "close":
            flags, pos = _flags(rest, _CLOSE_FLAGS, self, cleaned)
            if len(pos) != 1:
                raise self._refuse(cleaned, "close takes exactly one id")
            payload = {"id": pos[0]}
            if flags.get("--reason") is not None:
                payload["reason"] = flags["--reason"]
            if "--force" in flags:
                payload["force"] = True
            return "close", payload
        if head == "comments" and rest[:1] == ["add"]:
            flags, pos = _flags(rest[1:], (), self, cleaned)
            if len(pos) != 2:
                raise self._refuse(cleaned, "comments add takes an id and a text")
            # ``author`` is the relay's to stamp (beads_relay.ACTOR_FIELD); a
            # name sent from here would be overwritten with the machine the
            # host admitted the call from, so none is sent.
            return "comment.add", {"id": pos[0], "text": pos[1]}
        if head == "dep" and rest[:1] == ["list"]:
            issue, direction, _kind = _dep_list_args(rest[1:], self, cleaned)
            payload = {"id": issue}
            if direction == "up":
                payload["include_dependents"] = True
            return "get", payload
        if head == "search":
            raise self._refuse(cleaned, "bd serve's issues:query takes an "
                               "equality expression, not a substring")
        if head == "comments":
            # bd serve has no comment read route (GET issues/<id> answers
            # comments_omitted); the board host answers this one from its own
            # CLI instead (beads_relay.CLI_OPERATIONS, claunch-6hhbz.3).
            if len(rest) != 1 or rest[0].startswith("-"):
                raise self._refuse(cleaned, "comments reads exactly one id "
                                   "and no flags")
            return "comments.list", {"id": rest[0]}
        if head == "dep" and rest[:1] == ["remove"]:
            pos = rest[1:]
            if len(pos) != 2 or any(w.startswith("-") for w in pos):
                raise self._refuse(cleaned, "dep remove takes an issue and the "
                                   "issue it depends on")
            # bd serve has no dependency-remove route: the host's own bd
            # answers it (beads_relay.CLI_OPERATIONS, a write).
            return "dep.remove", {"issue": pos[0], "depends_on": pos[1]}
        if head == "defer":
            if len(rest) != 1 or rest[0].startswith("-"):
                raise self._refuse(cleaned, "defer takes exactly one id and no "
                                   "flags")
            # ``bd defer <id>`` with no --until is the status change alone.
            return "update", {"id": rest[0], "patch": {"status": "deferred"}}
        if head == "dep" and rest[:1] == ["add"]:
            # ``-t`` is bd's short spelling of ``--type`` (milestone.CliBoard
            # sends it).
            spelled = ["--type" if w == "-t" else w for w in rest[1:]]
            flags, pos = _flags(spelled, _DEP_ADD_FLAGS, self, cleaned)
            if len(pos) != 2:
                raise self._refuse(cleaned, "dep add takes an issue and the "
                                   "issue it depends on")
            # bd serve takes an EDGES ARRAY of {issue_id, depends_on_id,
            # type}; the flat {issue, depends_on} pair is a 400
            # (beads_relay.WRITE_OPERATIONS). ``blocks`` is bd's own default.
            return "dep.add", {"edges": [{
                "issue_id": pos[0], "depends_on_id": pos[1],
                "type": flags.get("--type") or "blocks",
            }]}
        raise self._refuse(cleaned, "no bd serve operation is mapped for it")

    def _create_payload(self, rest: List[str], words: List[str]) -> dict:
        flags, pos = _flags(rest, _CREATE_FLAGS, self, words, _CREATE_SHORTS)
        # The title is a positional or ``--title=`` -- the flag form is what
        # carries a title that starts with a dash, which ``_flags`` would
        # otherwise read as a flag. Exactly one of the two.
        titles = pos + ([flags["--title"]] if flags.get("--title") is not None
                        else [])
        if len(titles) != 1:
            raise self._refuse(words, "create takes exactly one title")
        payload: dict = {"title": titles[0]}
        # bd serve refuses a create without a type ("invalid issue type: ",
        # measured); the bd CLI's own default is ``task``.
        payload["issue_type"] = flags.get("--type") or "task"
        if flags.get("--priority") is not None:
            payload["priority"] = _int_or_refuse(flags["--priority"], self, words)
        if flags.get("--labels"):
            payload["labels"] = [x for x in flags["--labels"].split(",") if x]
        # ``--id`` keeps the issue's own id (claunch-6hhbz.3's dump creates
        # the server copy of a client issue under the same id). bd serve
        # refuses an id outside the board's prefix (400 "send
        # force_id_prefix", measured on 1.3.4), and that flag is not carried.
        for flag, field in (("--description", "description"),
                            ("--status", "status"), ("--parent", "parent_id"),
                            ("--assignee", "assignee"), ("--id", "id"),
                            ("--notes", "notes")):
            if flags.get(flag) is not None:
                payload[field] = flags[flag]
        return payload

    def _update_payload(self, rest: List[str], words: List[str]) -> dict:
        flags, pos = _flags(rest, _UPDATE_FLAGS, self, words)
        if len(pos) != 1:
            raise self._refuse(words, "update takes exactly one id")
        patch: dict = {}
        # ``--type`` is ``patch.issue_type`` (bd serve's UpdateIssueRequest
        # names it so; ``type`` is an unknown member, both measured on 1.3.4).
        for flag, field in (("--assignee", "assignee"), ("--status", "status"),
                            ("--description", "description"),
                            ("--title", "title"), ("--notes", "notes"),
                            ("--type", "issue_type")):
            if flags.get(flag) is not None:
                patch[field] = flags[flag]
        if flags.get("--priority") is not None:
            patch["priority"] = _int_or_refuse(flags["--priority"], self, words)
        for flag, field in (("--add-label", "add_labels"),
                            ("--remove-label", "remove_labels")):
            if flags.get(flag) is not None:
                patch[field] = [x for x in flags[flag].split(",") if x]
        if not patch:
            raise self._refuse(words, "an update with nothing to change")
        payload: dict = {"id": pos[0], "patch": patch}
        # ``--force`` is CARRIED, as the two refusals ``bd update --force``
        # overrides (its --help: an assignee overwriting another actor's live
        # in_progress claim, and a status move into closed despite open
        # children or a blocker). bd serve spells them as two top-level body
        # members. Measured on a throwaway bd serve 1.3.4: a PATCH moving a
        # live claim to another assignee answers 400 ``already_claimed``
        # without ``force_assignee_transfer`` and 200 with it.
        #
        # The call site that sends it today (Board.set_workspace) means br's
        # OTHER guard -- shortening a description below half its length. bd
        # has no such guard on either surface (measured: the CLI and serve
        # both accept a 400-char description cut to 5 with no flag), so that
        # caller's write is the same with or without it.
        #
        # ``force_assignee_transfer`` goes only beside ``patch.assignee``:
        # bd serve refuses it otherwise (400 "bypasses the fence on an
        # assignee TRANSFER; send ``patch.assignee`` with it", measured), and
        # without an assignee in the patch there is no transfer to force.
        # ``force_close_policy`` is accepted on any patch.
        if "--force" in flags:
            if "assignee" in patch:
                payload["force_assignee_transfer"] = True
            payload["force_close_policy"] = True
        return payload

    async def _caps(self) -> Set[str]:
        """:meth:`capabilities`, kept for :data:`CAPS_TTL` seconds.

        ``count`` asks this before every count, and the board page counts
        once per status; one ``context`` round trip per page is the price,
        not one per status.
        """
        now = self._clock()
        cached = getattr(self, "_caps_hit", None)
        if cached is not None and now - cached[0] < CAPS_TTL:
            return cached[1]
        caps = await self.capabilities()
        self._caps_hit = (now, caps)
        return caps

    async def _show_bundle(self, rest: List[str]) -> list:
        """``show <ids> --include-dependents --brief-deps --include-comments``.

        The argv ``milestone.CliBoard`` reads every scope with. One
        ``show.many`` per :data:`beads_relay.SHOW_MANY_MAX` ids, answered by
        the host's own ``bd show`` with comments (claunch-9t9bt): the round
        trips grow with the chunks, not with the issues. Any other flag set
        is refused -- the host runs exactly these three.
        """
        flags = [w for w in rest if w.startswith("-")]
        ids = [w for w in rest if not w.startswith("-")]
        if sorted(flags) != sorted(beads_relay.SHOW_MANY_FLAGS) or not ids:
            raise self._refuse(["show", *rest], "show's flags must be exactly "
                               + " ".join(beads_relay.SHOW_MANY_FLAGS))
        out: list = []
        step = beads_relay.SHOW_MANY_MAX
        for at in range(0, len(ids), step):
            doc = await self._new_op("show.many", {"ids": ids[at:at + step]})
            out.extend(_envelope_rows(doc))
        return out

    async def _ready_parent(self, rest: List[str]):
        """``milestone.ready_args``'s fixed query, and only that one.

        The query asks for every row (``--limit 0``, claunch-thulc): bd's
        default limit of 100 cut sz-m1's ready set, and the scopes past the
        hundredth read as blocked. A host on older code builds its argv
        without the limit and refuses the ``limit`` key by name; it is asked
        again without the key. Its answer of exactly
        :data:`milestone.READY_DEFAULT_LIMIT` rows may be cut, so it comes back
        marked ``truncated`` with the warning :func:`milestone.state` carries;
        fewer rows are the whole set."""
        from .. import milestone
        parent = rest[1] if len(rest) > 1 else ""
        if parent.startswith("-") or not parent or rest != milestone.ready_args(parent)[1:]:
            raise self._refuse(["ready", *rest], "the only remote ready is "
                               f"`{' '.join(milestone.ready_args('<epic>'))}`")
        try:
            return _envelope_rows(await self._new_op("ready.parent",
                                                     {"parent": parent, "limit": 0}))
        except cli_beads.BeadsError as exc:
            if "carries no key limit" not in str(exc):
                raise
        rows = _envelope_rows(await self._new_op("ready.parent", {"parent": parent}))
        if len(rows) < milestone.READY_DEFAULT_LIMIT:
            return rows
        return {"items": rows, "truncated": True,
                "warning": f"{milestone.READY_CUT_WARNING}: 보드 호스트 {self.machine}"}

    async def _list_labelled(self, rest: List[str]) -> dict:
        """``list ... --label X``: the whole board, filtered here.

        ``bd serve``'s list query has no label key this module can name with
        evidence, and dropping ``--label`` answered the whole board as if it
        were the labelled rows (claunch-9t9bt, found by the milestone
        end-to-end test). The board is read in full (``limit=0``) and cut to
        the rows that carry every asked label, then to the asked limit.

        bd leaves the ``labels`` key out of an issue that has no labels
        (measured: 1 of 232 rows on shelter-zero-2, 186 of 694 on the
        claunch board, none with ``labels: []``), so a row without the key
        is an unlabelled issue as long as some row of the same answer
        carries it (claunch-ggjkq). Only a non-empty answer in which NO row
        carries the key is an error: filtering that would answer "no such
        rows" for a host that does not report labels at all.
        """
        labels: List[str] = []
        others: List[str] = []
        it = iter(rest)
        for word in it:
            if word == "--label":
                labels.append(next(it, ""))
            elif word.startswith("--label="):
                labels.append(word.split("=", 1)[1])
            else:
                others.append(word)
        payload = _list_payload(others)
        limit = payload.get("limit") or 0
        payload["limit"] = 0
        rows = _envelope_rows(await self._call("list", payload))
        if rows and not any("labels" in r for r in rows):
            raise RemoteUnavailable(
                f"board {self.board!r}: the host's list answered rows without "
                f"labels, so `--label {' '.join(labels)}` cannot be applied")
        kept = [r for r in rows if all(x in (r.get("labels") or []) for x in labels)]
        return {"items": kept[:limit] if limit else kept}

    #: The operations claunch-9t9bt added on the board host. A host that runs
    #: older code refuses them by name; that refusal is turned into "upgrade
    #: the host" here rather than answered with a per-issue fallback.
    NEW_OPERATIONS = ("show.many", "ready.parent", "dep.remove", "export.rows")

    async def _export(self, rest: List[str]) -> dict:
        """``export -o <file>``: the whole board, as ``export.rows`` answers
        it (claunch-xd5bn) -- the file's bytes, packed by
        :func:`file_carry.pack`.

        The ``-o`` path is the CALLER's, on the caller's disk: it is checked
        for shape and never sent, so nothing the caller names reaches the
        host's bd. The caller (``cli_beads``) writes the bytes there."""
        words = ["export", *rest]
        if cli_beads.export_target(rest) is None:
            raise self._refuse(words, "export takes `-o <file>` only")
        return await self._new_op("export.rows", {})

    async def _new_op(self, op: str, payload: dict) -> dict:
        try:
            return await self._call(op, payload)
        except cli_beads.BeadsError as exc:
            raise self._old_host(op, exc) or exc

    def _old_host(self, op: str, exc: BaseException) -> Optional[cli_beads.BeadsError]:
        """The "upgrade the host" error, when ``exc`` is an old host's refusal
        of ``op``; ``None`` otherwise."""
        text = str(exc)
        if f"{op!r}" not in text or not (
                "is not one of the board operations" in text
                or "does not carry the" in text):
            return None
        self._reason = (
            f"board host {self.machine} does not know the {op} operation: the "
            f"host must be upgraded to new claunch code (claunch-9t9bt) before "
            f"board {self.board!r} can be read or written this way — {text}")
        return RemoteUnavailable(self._reason)

    async def _show_many(self, rest: List[str]) -> list:
        ids = [w for w in rest if not w.startswith("-")]
        if len(ids) != len(rest):
            raise self._refuse(["show", *rest], "show takes ids only")
        out = []
        for issue in ids:
            out.append(await self._call("get", {"id": issue}))
        return out

    async def _count(self, rest: List[str]) -> dict:
        words = ["count", *rest]
        flags, pos = _flags(rest, _COUNT_FLAGS, self, words)
        if pos:
            raise self._refuse(words, "count takes flags only")
        if "issues.count" not in await self._caps():
            # No request is built: a host that does not advertise the
            # operation would answer 404 at best and, at worst, a route of
            # another meaning.
            raise self._refuse(words, "the board host does not advertise "
                               "issues.count")
        statuses = [s for s in (flags.get("--status") or "").split(",") if s]
        total = 0
        for status in statuses or [None]:
            one = dict(flags)
            if status is None:
                one.pop("--status", None)
            else:
                one["--status"] = status
            doc = await self._call("count", _count_payload(one))
            value = doc.get("total", doc.get("count"))
            if not isinstance(value, int):
                raise RemoteUnavailable(
                    f"board {self.board!r}: count answered no number: "
                    f"{json.dumps(doc)[:80]}"
                )
            total += value
        return {"count": total}

    async def _list_local_order(self, rest: List[str]) -> dict:
        payload = _list_payload(rest)
        sort, reverse, limit = _list_order(rest)
        payload.pop("limit", None)
        payload.pop("direction", None)
        payload["limit"] = 0          # the whole board: see run()'s docstring
        doc = await self._call("list", payload)
        rows = [r for r in _envelope_rows(doc) if isinstance(r, dict)]
        # br's default for a date sort is newest first and ascending for the
        # rest; ``--reverse`` flips it (issue_page composes it on that rule).
        # Python's sort is stable, so equal keys keep the host's order.
        def key(row):
            value = row.get(sort)
            return (0, value, "") if isinstance(value, (int, float)) else (
                1, 0, str(value or ""))
        rows.sort(key=key, reverse=(sort in _NEWEST_FIRST) != reverse)
        if limit:
            return {"items": rows[:limit], "has_more": len(rows) > limit}
        return {"items": rows, "has_more": False}

    async def _dep_list(self, rest: List[str]) -> list:
        words = ["dep", "list", *rest]
        issue, direction, kind = _dep_list_args(rest, self, words)
        payload = {"id": issue}
        if direction == "up":
            payload["include_dependents"] = True
        doc = await self._call("get", payload)
        side = "dependents" if direction == "up" else "dependencies"
        rows = doc.get(side) if isinstance(doc, dict) else None
        out = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            # A resolved row (``id`` + ``dependency_type``) as ``bd dep list``
            # prints it; a stored edge (``issue_id``/``depends_on_id``/``type``)
            # is what an unresolved one looks like, and the readers take both.
            other = row.get("id")
            if other is None:
                other = (row.get("issue_id") if direction == "up"
                         else row.get("depends_on_id"))
            row_kind = row.get("dependency_type") or row.get("type") or ""
            if kind and row_kind != kind:
                continue
            out.append({**row, "id": other, "dependency_type": row_kind})
        return out


#: How long :meth:`RemoteBackend._caps` keeps the host's capability set.
CAPS_TTL = 60.0

#: The flags each mapped verb carries, by the name claunch's call sites spell
#: them. A flag outside its verb's set is refused by :func:`_flags` -- the
#: remote form is a narrower write when a flag is left behind, and nothing in
#: the answer would say so.
_COUNT_FLAGS = ("--status", "--priority", "--assignee")
_CREATE_FLAGS = ("--type", "--priority", "--labels", "--description",
                 "--status", "--parent", "--assignee", "--id", "--title",
                 "--notes")
#: ``bd create``'s short spellings (``cli_beads.CREATE_VALUE_OPTIONS``).
_CREATE_SHORTS = {"-t": "--type", "-p": "--priority", "-l": "--labels",
                  "-d": "--description", "-a": "--assignee", "-s": "--status"}
_UPDATE_FLAGS = ("--assignee", "--status", "--description", "--title",
                 "--notes", "--priority", "--add-label", "--remove-label",
                 "--force", "--type")
_CLOSE_FLAGS = ("--reason", "--force")
_DEP_LIST_FLAGS = ("--direction", "--type")
_DEP_ADD_FLAGS = ("--type",)
#: The flags that take no value.
_BARE_FLAGS = frozenset({"--force"})


def _shown(words: List[str], limit: int = 400) -> str:
    """The refused command line as the reader should see it: whole, or marked
    as cut. A 60-character cut hid a ``--description`` and made a ``-p 2``
    refusal read as a lost description (claunch-1p62i)."""
    line = " ".join(words)
    return line if len(line) <= limit else line[:limit] + "… (cut)"


def _flags(rest: List[str], known: Sequence[str], backend: "RemoteBackend",
           words: List[str], shorts: Optional[Dict[str, str]] = None,
           ) -> Tuple[Dict[str, Optional[str]], List[str]]:
    """``(flags, positionals)`` of one verb's arguments, or a refusal.

    ``--flag value`` and ``--flag=value`` both read. A flag outside ``known``
    raises :class:`RemoteUnsupported`; so does a flag given twice, since bd
    keeps only the last of a repeated value and the remote form would be
    narrower than the argv (``--status open --status closed`` -- measured
    for ``bd list``).

    ``shorts`` maps a verb's short spellings (``-p``) to the long flag. A
    dash word that is neither is refused: read as a positional it was counted
    as one more title (``create T -p 2`` -- claunch-1p62i).
    """
    flags: Dict[str, Optional[str]] = {}
    pos: List[str] = []
    i = 0
    while i < len(rest):
        word = (shorts or {}).get(rest[i], rest[i])
        if word.startswith("-") and not word.startswith("--") and len(word) > 1:
            raise backend._refuse(words, f"{word} is not a flag the remote "
                                  f"form of {words[0]!r} carries")
        if word.startswith("--"):
            name, eq, value = word.partition("=")
            if name not in known:
                raise backend._refuse(words, f"{name} is not a flag the remote "
                                      f"form of {words[0]!r} carries")
            if name in flags:
                raise backend._refuse(words, f"{name} is given twice")
            if name in _BARE_FLAGS:
                flags[name] = None
            elif eq:
                flags[name] = value
            else:
                i += 1
                if i >= len(rest):
                    raise backend._refuse(words, f"{name} has no value")
                flags[name] = rest[i]
        else:
            pos.append(word)
        i += 1
    return flags, pos


def _int_or_refuse(value: str, backend: "RemoteBackend", words: List[str]) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise backend._refuse(words, f"{value!r} is not a priority") from None


def _count_payload(flags: Dict[str, Optional[str]]) -> dict:
    payload: dict = {}
    if flags.get("--status"):
        payload["status"] = flags["--status"]
    if flags.get("--assignee"):
        payload["assignee"] = flags["--assignee"]
    if flags.get("--priority") is not None:
        value = str(flags["--priority"])
        payload["priority"] = int(value) if value.lstrip("-").isdigit() else value
    return payload


def _dep_list_args(rest: List[str], backend: "RemoteBackend",
                   words: List[str]) -> Tuple[str, str, str]:
    """``(issue, direction, type)`` of ``dep list``; ``down`` by default.

    ``down`` is what the issue depends on, ``up`` what depends on it -- bd's
    own two values, and the only two :meth:`Board._family_edges` passes.
    """
    flags, pos = _flags(rest, _DEP_LIST_FLAGS, backend, words)
    if len(pos) != 1:
        raise backend._refuse(words, "dep list takes exactly one id")
    direction = flags.get("--direction") or "down"
    if direction not in ("down", "up"):
        raise backend._refuse(words, f"direction {direction!r} is not down/up")
    return pos[0], direction, flags.get("--type") or ""


def _list_order(args: List[str]) -> Tuple[str, bool, int]:
    """``(row field to sort on, --reverse given, --limit)`` of a list argv."""
    sort, reverse, limit = "", False, 0
    words = list(args)
    i = 0
    while i < len(words):
        word, value = words[i], None
        if word.startswith("--") and "=" in word:
            word, value = word.split("=", 1)
        if word == "--reverse":
            reverse = True
        elif word in ("--sort", "--limit"):
            if value is None:
                i += 1
                value = words[i] if i < len(words) else ""
            if word == "--sort":
                sort = value
            else:
                limit = int(value) if value.isdigit() else 0
        i += 1
    return LOCAL_SORT_FIELDS.get(sort, sort), reverse, limit


#: A sort name to the row field it orders by, for the sorts done here.
LOCAL_SORT_FIELDS = {"updated": "updated_at", "created": "created_at"}

#: The fields whose natural order is newest first (``br``'s default for a
#: date sort; :meth:`Board.issue_page` composes ``--reverse`` on that rule).
_NEWEST_FIRST = frozenset({"updated_at", "created_at", "closed_at"})


def _list_needs_local_order(args: List[str]) -> bool:
    """Whether a list argv names a sort ``bd serve`` cannot carry."""
    words = list(args)
    for i, word in enumerate(words):
        if word.startswith("--sort="):
            value = word.split("=", 1)[1]
        elif word == "--sort":
            value = words[i + 1] if i + 1 < len(words) else ""
        else:
            continue
        return _sort_name(value) is None
    return False


def _list_payload(args: List[str]) -> dict:
    """The query ``br list``'s flags become, in ``bd serve``'s vocabulary.

    Only the flags both surfaces agree on are carried. ``--offset`` is
    deliberately absent: it does not exist on bd's server mode (the epic's
    measurement table), and ``sort`` is renamed to the value bd accepts
    (``created``, not ``created_at``).
    """
    payload: dict = {}
    words = list(args)
    i = 0
    while i < len(words):
        word = words[i]
        value = None
        if word.startswith("--") and "=" in word:
            word, value = word.split("=", 1)
        if word == "--all":
            payload["all"] = True
        elif word in ("--limit", "--status", "--assignee", "--priority",
                      "--sort", "--reverse"):
            if value is None:
                i += 1
                value = words[i] if i < len(words) else ""
            if word == "--limit":
                payload["limit"] = int(value) if value.isdigit() else 0
            elif word == "--sort":
                mapped = _sort_name(value)
                if mapped is not None:
                    payload["sort"] = mapped
            elif word == "--reverse":
                payload["direction"] = "asc"
            elif word == "--priority":
                payload["priority"] = int(value) if value.lstrip("-").isdigit() else value
            else:
                payload[word[2:]] = value
        i += 1
    return payload


#: ``br``'s sort names to ``bd serve``'s. The two surfaces disagree on
#: ``created_at``/``created``; ``updated_at`` has no bd equivalent at all
#: (measured: ``"updated_at" is not one of created, priority``).
#:
#: An unmappable name is never substituted (``priority`` for ``updated_at``
#: would assert an ordering nobody asked for) and no longer dropped either:
#: :meth:`RemoteBackend.run` reads the whole board for it and orders the rows
#: on this side (:func:`_list_needs_local_order`), so the page is the page the
#: local board would have answered. :meth:`RemoteBackend._operation` refuses
#: such an argv outright -- a single ``list`` request cannot carry it.
SORT_NAMES = {
    "created": "created",
    "created_at": "created",
    "priority": "priority",
}


def _sort_name(value: str) -> Optional[str]:
    return SORT_NAMES.get(str(value or "").strip())


def _remote_error(exc: BaseException, machine: str, board: str) -> cli_beads.BeadsError:
    """Turn a link failure into a message naming the layer that failed.

    The layer is READ, not guessed: the board host puts
    :func:`beads_relay.wire_reason`'s token in its refusal and the token
    survives both text-only hops. Prose matching stays as the fallback for a
    refusal that predates the token, but it is a fallback -- measured before
    it: 401, 503 and 404 all arrived as "no board route" when the layer had
    to be re-guessed from the message.
    """
    text = str(exc)
    lowered = text.lower()
    reason = beads_relay.reason_of(text)
    if reason is None:
        reason = "no_route"
        if "bad mesh peer token" in text or "unauthorized" in lowered:
            reason = "unauthorized"
        elif "no mesh named" in text or "not connected" in lowered:
            reason = "no_link"
        # ``_meshes_linking`` and ``peer_http_json`` refuse LOCALLY on the
        # caller's daemon, before any relay is crossed, so their messages can
        # never carry a token. They are read here by their own words -- the
        # review measured this: "no relay link to <machine>" used to fall
        # through to the no_route default and report a board route the caller
        # never asked for.
        elif "no relay link to" in lowered:
            reason = "no_link"
        elif "relays (" in lowered and "registered on" in lowered:
            reason = "duplicate"
        elif "unreachable" in lowered or "timeout" in lowered:
            reason = "no_link"
        elif "no board named" in text or "unknown_board" in text:
            reason = "unknown_board"
        elif "not ready" in lowered:
            reason = "not_ready"
    if reason == "no_route" and beads_relay.ISSUE_NOT_FOUND_DETAIL in text:
        # A board host from before claunch-gjox8 labels every bd 404
        # ``no_route``, an unknown issue included; bd's detail still rides
        # in the message and says which one it was.
        reason = "not_found"
    line = beads_relay.reason_text(reason, machine=machine, board=board)
    message = f"{line} — {beads_relay.strip_wire(text)}"
    if reason == "not_found":
        return RemoteIssueNotFound(message)
    return RemoteUnavailable(message)


class Board:
    """One daemon's access to every repository board its sessions live in.

    ``runner`` runs a ``br`` argv in a directory and answers ``(code, stdout,
    stderr)``; the default forks the real binary, tests hand in a fake.
    ``root_for`` resolves a session directory to the repository that owns the
    board (git's common dir, so worktrees share one) and is likewise
    injectable. ``backend`` replaces the composed :class:`LocalBackend`
    outright.

    The board itself owns the caches, the locks, the listing and everything
    that reads one; the backend owns only how a command is run and whether
    the tracker is reachable at all.
    """

    def __init__(
        self,
        runner: Optional[Runner] = None,
        *,
        root_for: Optional[Callable[[str], Optional[Path]]] = None,
        clock: Callable[[], float] = time.monotonic,
        deadline: float = BR_DEADLINE,
        backend: Optional[BoardBackend] = None,
        remote_for: Optional[Callable[[str], Optional[str]]] = None,
        remote_transport: Optional[Callable] = None,
        bd_serve_for: Optional[Callable[[str], Optional[str]]] = None,
        drain: Optional["object"] = None,
        pauser: Optional["object"] = None,
    ) -> None:
        self._backend: BoardBackend = backend or LocalBackend(
            runner, clock=clock, deadline=deadline
        )
        #: ``board name -> the loopback bd serve URL for it``, or ``None``
        #: (claunch-nw6b1, A'). Read per call, like :attr:`_remote_for`;
        #: no entry keeps the board on the ``br`` path.
        self._bd_serve_for = bd_serve_for or beads_db.bd_serve_url
        #: The gate door for this daemon's own bd calls (claunch-7wrri): a
        #: ``beads_gate.BoardDrain`` when the daemon wired one. ``None``
        #: means every read runs straight through, which is what a test
        #: that only cares about the read gets.
        self._drain = drain
        #: An injected pauser for this daemon's init paths; ``None`` keeps
        #: the ordinary "no manager, nothing to pause" answer.
        self._pauser = pauser
        #: ``(loop) -> Pauser`` for the real daemon, set by ``api.build_app``
        #: once the serve manager exists. Kept as a factory so the manager is
        #: built on the first init rather than at boot.
        self._pauser_factory: Optional[Callable[..., object]] = None
        #: ``board database path -> (board name, why it is unusable)`` (claunch-nw6b1, decision 2:
        #: "start, but mark the board unusable"). A marked board refuses
        #: every read and write with that reason instead of answering from
        #: a half-migrated database; every other board is untouched.
        #: MECHANISM ONLY in this round -- the migration runner that sets it
        #: on failure is phase P3, and setting it there is P3's done test.
        self._unusable: Dict[str, Tuple[str, str]] = {}
        #: ``(BoardRef, serve url) -> None``, set by ``api.build_app`` to the
        #: daemon's restart of a stuck serve (:meth:`ServeManager.recover_wedged`).
        #: Without it a stuck serve is only read around, never restarted.
        self._serve_recover: Optional[Callable[[beads_db.BoardRef, str], None]] = None
        #: ``(url) -> None``, set by ``api.build_app`` to the serve manager's
        #: ``touch_url``: a local read through a serve is a use of it
        #: (claunch-k0cs6.1).
        self._serve_used: Optional[Callable[[str], None]] = None
        #: ``(BoardRef) -> object``, set by ``api.build_app`` to the serve
        #: manager's on-demand ``ensure``: a local read of a board whose serve
        #: the idle clock stopped starts it again.
        self._serve_ensure: Optional[Callable[[beads_db.BoardRef], object]] = None
        if isinstance(self._backend, LocalBackend):
            self._backend.serve_url_for = self._serve_url_of
            self._backend.on_serve_wedged = self._on_serve_wedged
            self._backend.on_serve_used = self._serve_url_used
        #: ``board name -> the relay machine hosting it``, or ``None`` when
        #: this daemon hosts every board it knows. A board with no entry is
        #: LOCAL: that is what every board was before remote access existed,
        #: so absence must keep meaning "this daemon runs br itself".
        self._remote_for = remote_for or beads_db.remote_host
        #: Boards :meth:`warn_remote_shadow` has warned about (claunch-h4w6m).
        self._shadow_warned: Set[str] = set()
        #: Boards :meth:`backend_for` has asked that check for.
        self._shadow_checked: Set[str] = set()
        #: Whether a reader was injected. The registry reader itself takes
        #: the settings document a caller already loaded (``doc=``); an
        #: injected one keeps its one-argument call. Decided by the
        #: constructor argument, not by inspecting the callable: a lambda,
        #: a partial or a wrapper would make a signature test answer by
        #: accident (claunch-pxir7.1 SCOPE ADD 2).
        self._remote_for_injected = remote_for is not None
        #: ``(machine, path, body) -> dict`` for remote boards, set by the
        #: daemon once the mesh manager exists (:meth:`bind_remote`).
        self._remote_transport = remote_transport
        #: Backends for remote boards, by board name. Built on first use and
        #: kept, because each holds its own availability cache.
        self._remotes: Dict[str, RemoteBackend] = {}
        #: Which side of the network the DEFAULT backend reaches a board
        #: from. Read once, at construction, through :func:`_transport_of`
        #: -- which REFUSES a backend that does not say. See that function
        #: for why an omitted declaration must not be read as ``local``.
        #:
        #: Per-board transport is :meth:`transport_for`. This value stays the
        #: default backend's own declaration so the twelve existing call
        #: sites keep their meaning; a caller asking about a specific board
        #: asks :meth:`transport_for` instead.
        self.transport = _transport_of(self._backend)
        self._root_for = root_for or _board_root
        self._clock = clock
        self._roots: Dict[str, Optional[Path]] = {}
        #: Board roots resolved to the database under them. Short-lived
        #: because the mapping is a setting the operator edits while the
        #: daemon runs; the settings route also drops it outright
        #: (:meth:`forget_paths`) so a change is visible on the next poll
        #: rather than after the TTL.
        self._refs: Dict[str, Tuple[float, beads_db.BoardRef]] = {}
        #: Per board root, one call at a time on the path that can create or
        #: rebuild the board (a write, ``init``, a read of a missing
        #: database). A ``threading.Lock``, not an ``asyncio.Lock``, for the
        #: reason :attr:`_policy_locks` gives above: this one is reached from
        #: the daemon loop and from the shared-reads builder's own loop, and
        #: an asyncio lock binds to the first loop that QUEUES on it
        #: ("[unlocked, waiters:1] is bound to a different event loop" --
        #: every ``/api/beads`` route answered 500 from it, claunch-iwx08).
        self._locks: Dict[str, threading.Lock] = {}
        self._cache: Dict[str, Tuple[float, List[dict]]] = {}
        #: Per board, ``(when it was read, store stamp before the read)`` of
        #: the listing in :attr:`_cache` -- the stamp :meth:`issues` compares
        #: to keep that listing past :data:`CACHE_TTL` without a fork
        #: (:func:`store_marker`). Absent for a board without a stamp.
        self._marks: Dict[str, Tuple[float, tuple]] = {}
        #: Per board, how many times :meth:`invalidate` dropped its readings.
        #: A listing read across one is not given a stamp: the write that
        #: invalidated it may have landed after the fork read the board.
        self._generation: Dict[str, int] = {}
        #: Short-lived pages for the board's incremental reader.  This is
        #: separate from ``_cache`` because a full listing is useful to the
        #: daemon's lifecycle work, while the dashboard must not ask a large
        #: board to serialize every issue just to paint its first viewport.
        self._page_cache: Dict[tuple, Tuple[float, List[dict], bool, Optional[int]]] = {}
        #: The dependency edges of a board, cached beside its listing and
        #: dropped with it -- an edge read is derived from the listing it was
        #: taken against, so keeping one past the other would draw a hierarchy
        #: out of issues that are no longer there.
        self._deps: Dict[str, Tuple[float, List[dict]]] = {}
        #: Dependency edges for one streamed page.  They must not share the
        #: full-list cache above: the first 48 issues are not the dependency
        #: graph for every later page.
        self._page_deps: Dict[tuple, Tuple[float, List[dict]]] = {}
        #: The edge set the fleet page was last served, kept for much longer
        #: than DEPS_TTL because reading one costs more than that TTL: five
        #: boards measured 51.2 s of edge reads on a loaded daemon
        #: (claunch-igq4t, 2026-11-30), so a 30 s expiry would mean every
        #: page load re-read them all. Dropped with everything else when the
        #: board is invalidated, so a write shows at once.
        self._edge_snapshot: Dict[str, Tuple[float, List[dict]]] = {}
        #: Boards whose edge set one background refresh is reading right now.
        self._edges_reading: set = set()
        #: One issue's family (its ancestors and its subtree), keyed by
        #: ``<root>\n<id>``. Read from that issue's own edges rather than
        #: from a listing, so it does not belong with the edge caches above --
        #: but it is dropped with them, because the edges it was read from
        #: are the same ones a write can change.
        self._families: Dict[str, Tuple[float, dict]] = {}
        self._text_searches: Dict[tuple, Tuple[float, List[dict]]] = {}
        #: Sessions mid wind-down, by name: what was typed and when.
        self.winddowns: Dict[str, dict] = {}
        self._tasks: set = set()
        #: Boards with a background re-read in flight (:meth:`issues_or_stale`).
        self._refreshing: set = set()
        #: Reads in flight for :meth:`issues`, by board root. Without this the
        #: dashboard's 2s poll lands exactly when the 2s cache expires, and
        #: every caller that arrives in that window forks its own
        #: ``bd list --all`` over the whole Dolt store. Measured on a live
        #: board: 20 identical ``list --all --limit 0`` processes at once, all
        #: children of this daemon, and a single ``beads show`` answering in
        #: 78s. ``_refreshing`` above only dedupes the BACKGROUND refresh.
        #: Each entry is ``(started_at, future)``: the start is what lets a
        #: waiter tell a slow read from a dead one (:data:`SINGLE_MAX_AGE`).
        self._single: Dict[str, Tuple[float, "concurrent.futures.Future"]] = {}
        #: Called with the root after every ``br`` write that succeeded —
        #: create, update, close, comments add, dep add, all of them go
        #: through :meth:`br`. The search index's producer hangs here
        #: (:meth:`daemon.rag.RagService.on_board_write`).
        self.write_hooks: List[Callable[[Path], None]] = []
        #: Called, with nothing, after a sweep stamped ``swept_at`` on at
        #: least one session. The daemon hangs the manager's ``persist`` here,
        #: so the stamp reaches the registry now rather than at whatever
        #: persist happens to come next -- a restart before that one would
        #: sweep the same ending again (claunch-fh8u1.2).
        self.swept_hooks: List[Callable[[], None]] = []
        #: Per board directory, how its ``policy.yaml`` looked when the custom
        #: statuses were last made sure of (:meth:`_ensure_policy`).
        self._policy_seen: Dict[str, tuple] = {}
        #: Per board directory, the turn-taking lock for :meth:`_ensure_policy`.
        #: It guards :attr:`_policy_writing` and :attr:`_policy_waiters` and
        #: nothing else: the stamp and the write run outside it, because every
        #: one of those asks the executor for a slot and a slot requested while
        #: other callers queue on this lock is what deadlocked the pool
        #: (claunch-6x2iu). A ``threading.Lock``, not an ``asyncio.Lock``: this
        #: runs on the daemon loop and on the shared-reads builder's own loop,
        #: and an asyncio lock made on one refuses to be taken on the other
        #: ("waiters:12 is bound to a different event loop", claunch-zsw76).
        self._policy_locks: Dict[str, threading.Lock] = {}
        #: Board directories whose policy one caller is declaring RIGHT NOW.
        #: Guarded by :attr:`_policy_locks`, and it is the only thing that lock
        #: still guards: the write itself runs after the lock is released, so a
        #: holder never asks the executor for a slot (claunch-6x2iu).
        self._policy_writing: Set[str] = set()
        #: Per board directory, the futures of the callers that arrived while a
        #: declaration was in flight. The writer completes them when it is done
        #: so those callers wait for the declaration without holding anything --
        #: an executor slot least of all.
        self._policy_waiters: Dict[str, List[asyncio.Future]] = {}
        #: roots whose board was already asked for (and given) claunch's
        #: custom status/type declarations. See :meth:`_ensure_declared`.
        self._declared: Dict[str, bool] = {}

    # ---- availability -------------------------------------------------- #
    def backend_for(self, root: Optional[Path]) -> BoardBackend:
        """The backend that answers for ``root``'s board.

        LOCAL unless ``beads.remote.<board>`` names a machine
        (:func:`beads_db.remote_host`). The lookup is per CALL rather than
        per daemon because the registry is a setting the operator edits while
        the daemon runs, and a cached answer would keep sending a board's
        calls to the host it was moved off.
        """
        ref = self.ref_for(root) if root is not None else None
        if ref is None:
            return self._backend
        machine = self._remote_for(ref.name)
        if not machine:
            return self._backend
        if ref.name not in self._shadow_checked:
            # Once per board: a stat of ``.beads``, and at most one warning.
            self._shadow_checked.add(ref.name)
            self.warn_remote_shadow(root)
        backend = self._remotes.get(ref.name)
        if backend is None or backend.machine != machine:
            backend = RemoteBackend(
                machine, ref.name, transport=self._remote_transport,
                clock=self._clock,
            )
            self._remotes[ref.name] = backend
        elif self._remote_transport is not None and backend._transport is None:
            backend.bind(self._remote_transport)
        return backend

    def transport_for(self, root: Optional[Path]) -> str:
        """Which side of the network ``root``'s board is reached from.

        The call policy reads this: an entry that names ``"remote"`` is
        refused only there, and the difference between a local board and a
        remote one is exactly what decides whether this daemon may write a
        board's configuration.
        """
        return self.backend_for(root).transport

    def bind_remote(self, transport: Optional[Callable]) -> None:
        """Give every remote backend (and any made later) its link.

        Called by the daemon once the mesh manager exists, which is after
        this object is built (``api.build_app``).

        ``None`` is a real answer: a mesh that cannot cross to a peer (a
        daemon with no relay, or a test's message-sink double) leaves every
        remote board unwired, and each then reports "no relay link to
        <machine>" instead of raising on a missing attribute.
        """
        self._remote_transport = transport
        for backend in self._remotes.values():
            backend.bind(transport)

    def available(self) -> bool:
        """Whether this board's backend can be run at all (a fake runner
        counts).

        The caching and the PATH walk are the backend's business now
        (:meth:`LocalBackend.available`); this answers for the call sites
        that ask before they have a board in hand, and keeps its
        no-argument signature because several of them do not have one --
        ``session_view`` starts from ``"root": None`` and ``winddown`` asks
        before it has resolved a board.

        :meth:`available_for` is the per-board question; this one is the
        default backend's answer.
        """
        return self._backend.available()

    def available_for(self, root: Optional[Path]) -> bool:
        """Whether ``root``'s board can be reached, whichever side it is on."""
        return self.backend_for(root).available()

    def unavailable_reason(self, root: Optional[Path] = None) -> Optional[str]:
        """Why the backend for ``root`` says it cannot reach the board.

        ``None`` when it can (or when the backend has no opinion -- a local
        ``br`` that is missing is named by the caller, not here). This is
        what fills the Beads page's ``error`` field, so the five failure
        layers stay distinguishable instead of collapsing into one False.
        """
        marked = self.unusable_reason(root)
        if marked:
            return marked
        backend = self.backend_for(root)
        reason = getattr(backend, "unavailable_reason", None)
        if reason is None:
            return None
        return reason()

    def unavailable_reason_for(self, name: str) -> Optional[str]:
        """The layer the last failed call for board ``name`` named, by NAME.

        The same answer :meth:`unavailable_reason` gives for a root, asked by
        board name — which is what a settings row has. It reads the cached
        :class:`RemoteBackend` for that board rather than resolving a
        directory, so a row can show its chip without a filesystem probe.
        ``None`` when the board is local or no such backend has been made
        (nothing has called it yet, so nothing has failed yet).
        """
        backend = self._remotes.get(str(name or "").strip())
        if backend is None:
            return None
        reason = getattr(backend, "unavailable_reason", None)
        return reason() if reason is not None else None

    def _local_missing_reason(self) -> str:
        """The ``br`` absent from this machine, in the relay's own words.

        Spelled through :func:`beads_relay.reason_text` rather than inline so
        the local case and the four remote ones read as one family; an
        operator matching on ``local: `` finds both.
        """
        return beads_relay.reason_text("local_missing")

    async def capabilities_for(self, root: Optional[Path]) -> Set[str]:
        """What this daemon will stand behind for ``root``'s board."""
        return exposed_capabilities(await self.backend_for(root).capabilities())

    async def capabilities(self) -> Set[str]:
        """What this daemon will stand behind on this board, not what the
        tracker claims.

        The backend answers with the tracker's own account of itself
        (:meth:`BoardBackend.capabilities`). Publishing that verbatim would
        make "this board can do X" mean "this daemon permits X", and those
        are different claims: a tracker that advertises a bulk delete still
        has that delete refused here (:data:`BOARD_CALL_ALLOWED`). So the
        answer is filtered through :func:`exposed_capabilities` — the
        tracker's set minus everything the call policy would reject.

        A local ``br`` advertises nothing (no discovery endpoint), so this is
        the empty set today. It is here now because step 3 of claunch-6hhbz
        puts a remote backend behind it, and the filter must be in place
        before there is anything to filter — a filter added afterwards is one
        the first version already shipped without.
        """
        return exposed_capabilities(await self._backend.capabilities())

    async def root_for(self, cwd: str) -> Optional[Path]:
        """The repository root owning ``cwd``'s board, or ``None``."""
        if not cwd:
            return None
        if cwd not in self._roots:
            self._roots[cwd] = await asyncio.to_thread(self._root_for, cwd)
        return self._roots[cwd]

    async def _resolve_roots(self, cwds: Sequence[str]) -> None:
        """Warm :meth:`root_for` for every directory in ``cwds`` concurrently.

        Deduplicated first: two sessions in one tree must not each spawn their
        own ``git rev-parse`` for the answer they share.
        """
        wanted = [c for c in dict.fromkeys(cwds) if c and c not in self._roots]
        if not wanted:
            return
        await asyncio.gather(
            *(self.root_for(c) for c in wanted), return_exceptions=True
        )

    def ref_for(self, root: Optional[Path],
                doc: Optional[dict] = None) -> Optional[beads_db.BoardRef]:
        """Which database ``root``'s board is, and what that board is called.

        Cached for :data:`CACHE_TTL` because every listing, every view and
        every ``br`` call asks it, and answering reads the config file.
        ``doc`` is the settings document when the caller already loaded it
        (a fleet-wide view asks for many roots in one pass).
        """
        if root is None:
            return None
        key = str(root)
        now = self._clock()
        hit = self._refs.get(key)
        if hit is not None and now - hit[0] < CACHE_TTL:
            return hit[1]
        ref = beads_db.ref_for_root(root, doc) or beads_db.plain_ref(root)
        self._refs[key] = (now, ref)
        return ref

    def _read_settings_and_ref(self, root: Path) -> None:
        store.load()
        self.ref_for(root)

    def _resolve_board(
        self, root: Path, ref: Optional[beads_db.BoardRef],
    ) -> Tuple[beads_db.BoardRef, BoardBackend, Optional[str]]:
        """``(ref, backend, unusable reason)`` for ``root``, resolved in one
        go. Runs in a worker thread: each lookup can read the settings file,
        and :meth:`br` passes the result down instead of letting the callees
        look again on the loop thread after the settings cache has expired."""
        backend = self.backend_for(root)
        marked = self.unusable_reason(root, ref)
        resolved = ref or self.ref_for(root)
        assert resolved is not None
        return resolved, backend, marked

    async def warm_ref(self, root: Optional[Path]) -> None:
        """Read the settings file and resolve ``root``'s board in a worker
        thread, so the lookups that follow are served from memory.

        :meth:`ref_for`, :meth:`backend_for` (the remote and ``bd serve``
        registries) and ``cli_beads.plan`` all read the settings file
        (``store.load``), which keeps its parse for ``_DISK_TTL`` and re-reads
        the file after that. A re-read on the loop thread stalled every request
        for the read (claunch-0ephi.4); the read happens here, and the
        synchronous lookups that follow in the same call land inside that
        window.
        """
        if root is None:
            return
        await asyncio.to_thread(self._read_settings_and_ref, root)

    async def has_board_async(self, root: Optional[Path],
                              doc: Optional[dict] = None) -> bool:
        """:meth:`has_board` in a worker thread: it loads the settings file and
        stats the board's files."""
        if root is None:
            return False
        return await asyncio.to_thread(self.has_board, root, doc)

    def forget_paths(self) -> None:
        """Drop every resolved directory, board and listing.

        What a change to the board settings needs done for it: the directory
        a session sits in may now resolve to a different database, so an
        answer taken against the old one is not stale, it is the wrong
        board's.
        """
        self._roots.clear()
        self._refs.clear()
        self._cache.clear()
        self._marks.clear()
        self._page_cache.clear()
        self._deps.clear()
        self._page_deps.clear()

    def _remote_of(self, name: str, doc: Optional[dict] = None) -> Optional[str]:
        """:attr:`_remote_for` with the caller's settings document when the
        reader can take one."""
        if not self._remote_for_injected and doc is not None:
            return beads_db.remote_host(name, doc)
        return self._remote_for(name)

    def has_board(self, root: Optional[Path],
                  doc: Optional[dict] = None) -> bool:
        """Whether ``root`` has a board, counting one that does not exist yet.

        A registered workspace with no ``.beads/`` at all still answers yes:
        its board is created on first use (:func:`cli_beads.autocreatable`),
        and saying no here is what used to leave every such workspace's
        sessions reporting "no board" while their issues went to the daemon's
        own directory instead.

        ``doc`` is the settings document (``store.load()``) when the caller
        already holds one; without it each of the three readers below loads
        and copies it again (claunch-pxir7.1).
        """
        if root is None:
            return False
        if doc is None:
            doc = store.load()
        ref = self.ref_for(root, doc)
        if ref is None:
            return False
        if self._remote_of(ref.name, doc):
            # A remote board is declared, not found: its database is on
            # another machine's disk, so every local existence test here
            # would answer about the wrong disk and say no.
            return True
        if ref.exists():
            return True
        if (Path(ref.root) / cli_beads.BEADS_DIR / cli_beads.JSONL_NAME).is_file():
            return True
        return cli_beads.autocreatable(ref, doc)

    # ---- running br ----------------------------------------------------- #
    async def _run(self, argv: List[str], cwd: str,
                   root: Optional[Path] = None,
                   backend: Optional[BoardBackend] = None,
                   ) -> Tuple[int, str, str]:
        """Run ``argv`` through the backend for ``root`` and answer ``(code,
        stdout, stderr)``, or raise :class:`cli_beads.BeadsError` once it has
        run past the deadline -- so the caller's board lock is released
        (claunch-9urxl).

        ``root`` names the board, which is what decides whether the command
        runs locally or travels to the host that owns it. A caller without a
        board in hand (``create_board``/``init_board``'s thread-side runner)
        gets the default backend, which is the local one.
        """
        if backend is not None:
            return await backend.run(argv, cwd)
        if root is None:
            return await self._backend.run(argv, cwd)
        backend = await asyncio.to_thread(self.backend_for, root)
        return await backend.run(argv, cwd)

    async def create_board(self, ref: beads_db.BoardRef) -> None:
        """Bring ``ref``'s database into being — the daemon's side of
        :func:`cli_beads.create_board`.

        The plan is the CLI's, so a board made here and a board made by
        ``claunch beads`` in a session are laid out identically; only the
        running of it differs, because this one must not block the event
        loop. Called with the board's lock already held.
        """
        if self._remote_for(ref.name):
            # Creating a board is the host's own act -- `br init` writes where
            # it stands, and a remote board's database lives on another
            # machine's disk. Nothing here could create it.
            raise BeadsUnavailable(
                f"board {ref.name!r} is hosted by {self._remote_for(ref.name)} "
                f"— create it on that daemon, not here"
            )
        if not self.available():
            raise BeadsUnavailable(
                f"'{cli_beads.BINARY}' is not installed on the daemon machine"
            )

        def runner(argv: List[str], cwd: str):
            # The subprocess itself is async; this closure only has to look
            # synchronous to cli_beads.create_board, which is run in a
            # thread. asyncio.run_coroutine_threadsafe hands the call back
            # to the loop that owns the runner.
            future = asyncio.run_coroutine_threadsafe(self._run(argv, cwd), loop)
            return future.result()

        loop = asyncio.get_running_loop()
        await asyncio.to_thread(cli_beads.create_board, ref, runner,
                                pauser=self.gate_pauser(loop))
        self._refs.pop(str(ref.root), None)

    def gate_pauser(self, loop=None):
        """The pauser this daemon's init paths use, built on first ask.

        ``self._pauser`` is an injection point for a test. The shipped wiring
        is ``self._pauser_factory``, which ``api.build_app`` sets to a
        :class:`~claude_launcher.daemon.bd_serve.ServePauser` over the serve
        manager — built lazily, because the manager is too, and sharing the
        same :class:`beads_gate.BoardDrain` the reads go through (the drain
        is only useful if both sides hold the same object).

        ``None`` when neither is set: a Board used on its own (a unit test, a
        tool that never builds an app) has no serves to pause, so the init
        runs ungated and the retry is what covers the gate.
        """
        if self._pauser is not None:
            return self._pauser
        factory = self._pauser_factory
        if factory is not None:
            built = factory(loop)
            self._pauser = built
            return built
        return None

    async def init_board(self, ref: beads_db.BoardRef) -> dict:
        """Set ``ref``'s board up in full -- the Settings page's button, and
        the daemon's side of :func:`cli_beads.init_board` (what ``claunch
        beads init --workspace`` runs), whose answer this returns.

        Taken under the board's lock, so it cannot race the first ``br``
        call that would create the same database on its own.
        """
        if self._remote_for(ref.name):
            # Same reasoning as create_board: setting a board up writes its
            # database, its policy and its .gitignore on the host that owns
            # it, and that is not this machine.
            raise BeadsUnavailable(
                f"board {ref.name!r} is hosted by {self._remote_for(ref.name)} "
                f"— set it up on that daemon, not here"
            )
        if not self.available():
            raise BeadsUnavailable(
                f"'{cli_beads.BINARY}' is not installed on the daemon machine"
            )
        loop = asyncio.get_running_loop()

        def runner(argv: List[str], cwd: str):
            # As in create_board: the async runner, called from the thread.
            future = asyncio.run_coroutine_threadsafe(self._run(argv, cwd), loop)
            return future.result()

        root = Path(ref.root)
        lock = self._locks.setdefault(str(root), threading.Lock())
        await _acquire_blocking(lock)
        try:
            result = await asyncio.to_thread(cli_beads.init_board, ref, runner)
        finally:
            lock.release()
        self._refs.pop(str(ref.root), None)
        self._policy_seen.pop(str(root / cli_beads.BEADS_DIR), None)
        self._declared.pop(str(ref.root), None)
        self.invalidate(root)
        return result

    async def _ensure_policy(self, beads_dir: Path,
                             root: Optional[Path] = None,
                             backend: Optional[BoardBackend] = None) -> None:
        """Make sure ``beads_dir``'s ``policy.yaml`` declares the custom statuses.

        **This is the br-era declaration and ``bd`` does not read the file.**
        It is kept because a br-era checkout and the Settings page's state
        report both read ``policy.yaml``, and because :func:`cli_beads.
        policy_state` is what the setup report answers from. The declaration
        that makes a status usable on a ``bd`` board is
        :meth:`_ensure_declared` beside this one -- separate rather than
        folded in, because one is a file write in this process and the other
        is a board invocation, and their costs and failure modes differ.

        :meth:`BoardBackend.ensure`, looked at again only when the file or
        the directory changed since the last look -- every ``br`` call comes
        through here and the dashboard makes one every two seconds. A write
        that fails is logged, not raised: the call it sits in front of still
        runs, and a status filter it breaks answers with ``br``'s own words.

        The "look before writing" stamp stays here rather than moving with
        the backend: what it costs is a ``stat`` in this process, and moving
        it behind the backend would make every ``br`` pay a round trip just
        to learn the file is unchanged. What moves is the write itself, so a
        backend that declares statuses some other way (``bd config set
        status.custom``) answers the same call.

        Declaring statuses is the one ``config.set`` the call policy allows,
        and it is allowed because of WHERE it runs, not because of who calls
        it: the board's own host owns the board's configuration, so writing
        it there is the host doing its own housekeeping. A remote transport
        has no such claim -- the host already has a policy, and a process
        across a network writing it is exactly the case
        :data:`BOARD_CALL_ALLOWED` refuses -- so a remote backend's ``ensure``
        is never called at all. That is what "the call itself is refused"
        means: no request to write the board's configuration is composed.

        It must SKIP rather than raise, even though the policy refuses
        ``config.set``. This method runs in front of EVERY :meth:`br` call,
        both the read path and the write path, and its contract -- stated
        above and kept -- is that a failure here is logged and the call it
        sits in front of still runs. Raising would turn a preparation step
        into a gate over every call, so one refused command would take every
        ``list``, ``show`` and ``comments add`` down with it on a remote
        board. A test measures the difference: the fake remote backend's
        ``ensure`` is called zero times while its ``run`` is called once.
        """
        target = beads_dir / cli_beads.POLICY_NAME

        def stamp() -> tuple:
            try:
                return (beads_dir.is_dir(), target.stat().st_mtime_ns)
            except OSError:
                return (beads_dir.is_dir(), None)

        key = str(beads_dir)
        while True:
            # The common case is "already checked this exact file": two stats
            # (off the loop) answer it and no turn is taken (claunch-zsw76).
            now = await asyncio.to_thread(stamp)
            if self._policy_seen.get(key) == now:
                return
            # The backend lookup reads the config file (``store.load``), so it
            # cannot be inlined either -- it runs here, before the turn.
            if backend is None:
                backend = (await asyncio.to_thread(self.backend_for, root)
                           if root is not None else self._backend)
            owner, waiting = self._claim_policy_turn(key)
            if not owner:
                # Someone else is declaring it right now. Wait for them with
                # NOTHING held -- no lock, and no executor slot, which is the
                # whole point (claunch-6x2iu) -- then look again. The loop is
                # bounded in practice: every iteration past this point is one
                # completed declaration by another caller, and a declaration
                # records the stamp it left, so the next look short-circuits.
                # A caller can only loop again if yet another caller took the
                # turn in between, and there are finitely many of those.
                try:
                    await waiting
                finally:
                    self._drop_policy_waiter(key, waiting)
                continue
            try:
                await self._declare_policy(
                    beads_dir, key, target, stamp, backend)
            finally:
                self._finish_policy_turn(key)
            return

    def _claim_policy_turn(self, key: str):
        """Enter ``key``'s declaration turn, or join the one in flight.

        Answers ``(True, None)`` for the one caller that may declare, and
        ``(False, future)`` for the others, whose future the declarer
        completes when it is done.

        **Nothing may be awaited between the acquire and the release here.**
        The turn is a flag two threads set (the daemon loop and the
        shared-reads builder's own loop, claunch-zsw76), so the window must be
        in-memory only and short enough to block a thread on: a caller must
        never spend an executor slot waiting for it (claunch-6x2iu).
        """
        lock = self._policy_locks.setdefault(key, threading.Lock())
        with lock:
            if key not in self._policy_writing:
                self._policy_writing.add(key)
                return True, None
            waiting = asyncio.get_running_loop().create_future()
            self._policy_waiters.setdefault(key, []).append(waiting)
            return False, waiting

    def _drop_policy_waiter(self, key: str, future) -> None:
        """Forget a waiter that stopped waiting (cancelled, or already woken).

        Synchronous for the same reason :meth:`_claim_policy_turn` is: the
        daemon loop thread must not block on anything here, and a cancelled
        caller must be able to drop out of the list without an ``await`` that
        a second cancellation could interrupt.
        """
        lock = self._policy_locks.setdefault(key, threading.Lock())
        with lock:
            waiting = self._policy_waiters.get(key)
            if not waiting:
                return
            if future in waiting:
                waiting.remove(future)
            if not waiting:
                self._policy_waiters.pop(key, None)

    def _finish_policy_turn(self, key: str) -> None:
        """Give ``key``'s turn up and wake everyone who joined it.

        Synchronous, and reached from a ``finally``: a declarer cancelled or
        failed mid-write must still open the gate, or every caller that
        joined this turn waits for ever.
        """
        lock = self._policy_locks.setdefault(key, threading.Lock())
        with lock:
            self._policy_writing.discard(key)
            waiting = self._policy_waiters.pop(key, [])
        for future in waiting:
            if future.done():
                continue          # the waiter was cancelled meanwhile
            try:
                future.get_loop().call_soon_threadsafe(_wake_policy_waiter, future)
            except RuntimeError:  # its loop is closed; nobody is waiting
                pass

    async def _declare_policy(self, beads_dir: Path, key: str, target: Path,
                              stamp,
                              backend: Optional[BoardBackend] = None) -> None:
        """Write the declaration. Runs with the TURN, not with the lock held.

        :meth:`_ensure_policy` lets one declarer per board in at a time
        (:meth:`_claim_policy_turn`), and that is what keeps eight concurrent
        callers to one write. The ``threading.Lock`` no longer covers this:
        everything here asks the executor for slots, which is exactly what
        must not happen while other callers queue on a lock (claunch-6x2iu).
        """
        now = await asyncio.to_thread(stamp)  # two stats: off the loop (claunch-0ephi.4)
        if self._policy_seen.get(key) == now:
            return
        if backend.transport != "local":
            # Stamped as looked at: this asks the same question every time
            # otherwise, and the answer cannot change while the backend is
            # the one it is.
            log.debug(
                "beads: not declaring statuses in %s -- %s reaches the board "
                "over a transport that may not write its configuration "
                "(%s)",
                target, type(backend).__name__,
                call_policy_operation_reason("config.set") or "",
            )
            self._policy_seen[key] = now
            return
        try:
            await backend.ensure(beads_dir)
        except OSError as exc:
            log.warning("beads: could not declare statuses in %s: %s", target, exc)
        self._policy_seen[key] = await asyncio.to_thread(stamp)

    async def _ensure_declared(self, ref: beads_db.BoardRef,
                               root: Optional[Path],
                               backend: Optional[BoardBackend] = None) -> None:
        """Declare claunch's custom statuses/types the way ``bd`` reads them.

        :meth:`_ensure_policy` writes ``policy.yaml``, which ``bd`` does not
        read at all (measured -- see :func:`cli_beads.declaration_commands`).
        This is the declaration that works: ``bd config set
        status.custom``/``types.custom``, stored in the board's database.

        Asked of the board and written only when it lacks something, because
        each question is a ``bd`` invocation (~0.7s measured) and this runs
        in front of every board call on the event loop's critical path. The
        answer is remembered per root for the daemon's life: it is a fact
        about the board's database that nothing inside this process changes.

        A remote backend is skipped for the same reason ``ensure`` is: the
        board's configuration belongs to the host it lives on.

        Never raises. Like ``_ensure_policy`` this is preparation, and a
        failure here must not take the call it sits in front of down with it
        -- the call then answers with ``bd``'s own ``invalid status`` words,
        which name the value.
        """
        if backend is None:
            backend = (await asyncio.to_thread(self.backend_for, root)
                       if root is not None else self._backend)
        if backend.transport != "local":
            return
        key = str(ref.root)
        if key in self._declared:
            return
        try:
            commands = await asyncio.to_thread(
                cli_beads.declaration_commands, ref, self._sync_runner(backend),
            )
            for cmd in commands:
                code, out, err = await backend.run(cmd, str(ref.root))
                if code != 0:
                    log.warning(
                        "beads: could not declare %s on %s: %s",
                        cli_beads.BD_STATUS_CUSTOM, ref.name,
                        (err or out).strip()[:200],
                    )
                    return
        except (OSError, cli_beads.BeadsError) as exc:
            log.warning("beads: declaring statuses for %s failed: %s", ref.name, exc)
            return
        self._declared[key] = True

    def _sync_runner(self, backend) -> Callable[[List[str], str], tuple]:
        """``backend.run`` as a blocking callable, for the thread.

        :func:`cli_beads.declaration_commands` is written against the
        synchronous ``runner(argv, cwd)`` shape every other board helper in
        that module uses, so the daemon adapts rather than growing a second
        copy of the read-then-write logic.
        """
        loop = asyncio.get_running_loop()

        def run(argv: List[str], cwd: str):
            future = asyncio.run_coroutine_threadsafe(backend.run(argv, cwd), loop)
            return future.result()

        return run

    async def br(
        self, root: Path, args: List[str], *, actor: Optional[str] = None,
        ref: Optional[beads_db.BoardRef] = None,
    ):
        """Run one ``br`` command against ``root``'s board; parsed JSON back.

        Writes invalidate the listing cache for that board. A non-zero exit
        is a :class:`cli_beads.BeadsError` carrying ``br``'s own words.
        ``ref`` names the board outright instead of resolving it from
        ``root`` -- for a caller holding a row that already says which
        database it means (the Settings page's boards card).

        A read against a board whose database already exists runs without
        the board's lock. The lock exists so two callers that each read
        "missing" both run :meth:`create_board`; a read that creates
        nothing has no race to lose, and concurrent ``br`` processes are
        not a new load shape -- shells on this machine already run
        ``claunch beads …`` against live boards without this lock. What
        the lock still guards is every call that can create or rebuild
        the database: a write, a read of a board whose database is gone
        (``br`` rebuilds it from the tracked JSONL), and ``init``.
        """
        ref, backend, marked = await asyncio.to_thread(
            self._resolve_board, root, ref)
        if marked:
            raise BeadsUnavailable(marked)
        if not backend.available():
            reason = self.unavailable_reason(root)
            raise BeadsUnavailable(
                reason or f"'{cli_beads.BINARY}' is not installed on the "
                           f"daemon machine"
            )
        # The one place a command is refused. It is here rather than at a
        # route because there are several ways in (this daemon's own sweep,
        # the dashboard's routes, a session's shell) and a check at any one
        # of them leaves the others open. See BOARD_CALL_ALLOWED.
        #
        # The backend's transport goes in because some entries are refused on
        # one side only -- a remote caller does not write a board's
        # configuration, a local one may (see the table). It is the transport
        # of THIS board's backend, read per call: a fleet can reach one board
        # locally and another across a network, and the policy's question is
        # about the board the command is for.
        refused = call_policy_reason(args, backend.transport, door="daemon")
        if refused is not None:
            raise call_policy_refusal(refused)
        # The shared-server init gate (claunch-7wrri): a board read against a
        # SHARED-SERVER board holds ``dolt.gate.lock`` for its lifetime, and
        # enough of them overlapping keep a ``bd init --shared-server`` out
        # forever. This admits the call or parks it until the init's window
        # closes. An embedded board does not touch that lock, so only a
        # shared-server board is put through the door -- the poll of every
        # other board pays nothing for it.
        drain = self._drain
        admitted = None
        if drain is not None and _shared_server_board(ref):
            await drain.enter()
            admitted = drain
        try:
            if admitted is not None:
                # the door may have parked this call: resolve again
                ref, backend, marked = await asyncio.to_thread(
                    self._resolve_board, root, ref)
                if marked:
                    raise BeadsUnavailable(marked)
            return await self._br_admitted(
                root, args, actor, ref, backend)
        finally:
            if admitted is not None:
                await admitted.leave()

    async def _br_admitted(
        self, root: Path, args: List[str], actor: Optional[str],
        ref: beads_db.BoardRef, backend,
    ):
        """The body of :meth:`br`, once the gate has admitted the call."""
        beads_dir = Path(ref.root) / cli_beads.BEADS_DIR
        key = str(root)
        # The declaration `bd` actually reads, only for the argvs it can be
        # refused over. Asking costs two board invocations, and this method
        # is in front of every dashboard poll.
        needs_declaration = cli_beads.needs_declaration(args)
        if args and _reads_only(args) and await backend.exists(ref):
            await self._ensure_policy(beads_dir, root, backend)
            if needs_declaration:
                await self._ensure_declared(ref, root, backend)
            out = await self._run_planned(ref, root, args, actor, backend)
        else:
            lock = self._locks.setdefault(key, threading.Lock())
            await _acquire_blocking(lock)
            try:
                # Both of these are read under the lock, not before it:
                # creating the board is a step of its own, and two callers
                # that each read "missing" outside the lock would both run it.
                if (
                    not await backend.exists(ref)
                    and not await asyncio.to_thread(
                        (beads_dir / cli_beads.JSONL_NAME).is_file)
                    and await asyncio.to_thread(cli_beads.autocreatable, ref)
                    and args[:1] != ["init"]
                ):
                    await self.create_board(ref)
                await self._ensure_policy(beads_dir, root, backend)
                if needs_declaration:
                    await self._ensure_declared(ref, root, backend)
                out = await self._run_planned(ref, root, args, actor, backend)
            finally:
                lock.release()
        if args and not _reads_only(args):
            self.invalidate(root)
            for hook in list(self.write_hooks):
                try:
                    hook(root)
                except Exception:  # a producer must not fail the write
                    log.exception("beads: write hook %r failed for %s", hook, root)
        text = out.strip()
        if not text:
            return None
        # A board listing is ~10 MB of JSON and parsing it is pure CPU on the
        # thread that pumps every terminal (claunch-igq4t: measured 0.4-1.1 s
        # a poll over five boards). Small answers -- a single issue, a write's
        # acknowledgement -- stay on the loop: a thread hop costs more than
        # their parse.
        if len(text) >= PARSE_OFF_LOOP_BYTES:
            parsed = await asyncio.to_thread(_parse_first_json, text)
            if parsed is not _NO_JSON:
                return parsed
            return None
        try:
            return json.loads(text)
        except ValueError:
            # br prints a human line before the JSON on some writes
            start = min(
                (p for p in (text.find("{"), text.find("[")) if p >= 0),
                default=-1,
            )
            if start < 0:
                return None
            try:
                return json.loads(text[start:])
            except ValueError:
                return None

    async def br_local(self, root: Path, args: List[str]):
        """READ the copy of ``root``'s board that lives on THIS machine.

        :meth:`br` sends every call for a board declared remote
        (``beads.remote.<board>``) to the host that owns it, and that is
        right for everything except the one reader that wants the other copy:
        the client→server dump (claunch-6hhbz.3) reads what this machine
        managed locally BEFORE the board was declared remote, and that is the
        local database :func:`beads_db.workspace_ref` still names.

        Reads only. The dump leaves the local board as it is (user decision,
        claunch-6hhbz.3 m-8cc1856c), and a write through this door would be a
        second way to change a board the settings say lives elsewhere. The
        call policy is checked here as in :meth:`br` -- one table for both
        doors.
        """
        if not args or not _reads_only(args):
            raise call_policy_refusal(
                f"{' '.join(args[:2])!r}: the local copy of a board is read "
                f"here, never written")
        refused = call_policy_reason(args, self._backend.transport, door="daemon")
        if refused is not None:
            raise call_policy_refusal(refused)
        if not self._backend.available():
            raise BeadsUnavailable(
                f"'{cli_beads.BINARY}' is not installed on the daemon machine")
        ref = self.ref_for(root)
        if ref is None or not await self._backend.exists(ref):
            raise BeadsUnavailable(
                f"no local copy of {root.name!r}'s board on this machine")
        commands = cli_beads.plan(
            list(args) + (["--json"] if "--json" not in args else []),
            Path(ref.root), None, db_exists=True, jsonl_exists=False,
            db=ref.db,
        )
        out = ""
        for cmd in commands:
            code, out, err = await self._backend.run(cmd, str(root))
            if code != 0:
                raise cli_beads.BeadsError(
                    f"{Path(cmd[0]).name} {' '.join(cmd[3:])[:80]} failed "
                    f"({code}): {(err or out).strip()}")
        text = out.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except ValueError:
            start = min((p for p in (text.find("{"), text.find("["))
                         if p >= 0), default=-1)
            return json.loads(text[start:]) if start >= 0 else None

    async def _run_planned(
        self, ref: beads_db.BoardRef, root: Path, args: List[str],
        actor: Optional[str], backend: Optional[BoardBackend] = None,
    ) -> str:
        """The ``br`` invocations :func:`cli_beads.plan` composes for ``args``,
        run in order; the last command's stdout. Shared by :meth:`br`'s locked
        and lock-free paths.

        A REMOTE board skips :func:`cli_beads.plan` entirely. That function
        answers three local-disk questions -- is the database a file here, is
        there a JSONL to rebuild from, is it autocreatable -- all of which are
        about the wrong disk for a board on another host, and its refusal
        ("no board at …") would arrive before the backend was ever reached.
        The remote backend composes the command it can carry itself, and
        refuses what it cannot.
        """
        if backend is None:
            backend = await asyncio.to_thread(self.backend_for, root)
        if backend.transport == "remote":
            one = list(args) + (["--json"] if "--json" not in args else [])
            code, out, err = await backend.run(one, str(root))
            if code != 0:
                detail = (err or out).strip()
                # Named for what answered: the board's ``bd serve`` on the
                # host, reached over the relay -- no ``br`` ran anywhere.
                raise cli_beads.BeadsError(
                    f"bd serve {' '.join(one)[:80]} failed ({code}): {detail}"
                )
            return out
        beads_dir = Path(ref.root) / cli_beads.BEADS_DIR
        def compose() -> List[List[str]]:
            # The existence checks stat and read the board's files, and
            # ``plan`` may too: off the loop (claunch-0ephi.4).
            return cli_beads.plan(
                list(args) + (["--json"] if "--json" not in args else []),
                Path(ref.root),
                actor,
                db_exists=ref.exists(),
                jsonl_exists=(beads_dir / cli_beads.JSONL_NAME).is_file(),
                db=ref.db,
            )

        commands = await asyncio.to_thread(compose)
        if any(cli_beads.creates_shared_board(cmd) for cmd in commands):
            # Off the loop: starting a supervisor waits for its pid.
            await asyncio.to_thread(cli_beads.require_supervisor, ref.root)
        out = ""
        for cmd in commands:
            code, out, err = await self._run(cmd, str(root), root, backend)
            if code != 0:
                detail = (err or out).strip()
                # Named for the binary that ran (``cli_beads.BINARY``, bd
                # since the switch), so the message does not send a reader
                # to a tool that was never invoked.
                raise cli_beads.BeadsError(
                    f"{Path(cmd[0]).name} {' '.join(cmd[3:])[:80]} "
                    f"failed ({code}): {detail}"
                )
        return out

    def invalidate(self, root: Path) -> None:
        """Drop every cached reading of ``root``'s board: the listing, its
        pages and the dependency edges taken against them. What :meth:`br`
        does after a write, and what a write the daemon did not make
        (``claunch beads …`` runs ``br`` itself) needs done for it."""
        key = str(root)
        self._cache.pop(key, None)
        self._marks.pop(key, None)
        self._generation[key] = self._generation.get(key, 0) + 1
        self._page_cache = {
            page: cached for page, cached in self._page_cache.items()
            if page[0] != key
        }
        self._page_deps = {
            page: cached for page, cached in self._page_deps.items()
            if page[0] != key
        }
        self._deps.pop(key, None)
        self._edge_snapshot.pop(key, None)
        self._families = {
            read: cached for read, cached in self._families.items()
            if not read.startswith(key + "\n")
        }

    async def issues(self, root: Path) -> List[dict]:
        """Every issue on ``root``'s board, closed ones included — cached
        briefly, because the dashboard asks every two seconds.

        Concurrent callers that arrive after the cache expires share ONE
        ``br`` fork. The dashboard polls on a 2s clock and :data:`CACHE_TTL`
        is also 2s, so the poll lands just past every expiry; without the
        share, each open tab (and each route that lists a board) forks its
        own ``bd list --all`` over a multi-hundred-megabyte store and they
        all contend. See ``_single``.
        """
        key = str(root)
        hit = self._cache.get(key)
        now = self._clock()
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]
        if hit and await self._unchanged_since(root, key, now):
            # The board's stored data is as it was when this listing was
            # read: keep the listing for another CACHE_TTL instead of forking
            # ``bd list --all`` for the same rows (claunch-lrt95.7). Re-read
            # the entry -- an invalidate during the stat dropped it.
            if self._cache.get(key) is hit:
                self._cache[key] = (self._clock(), hit[1])
                return hit[1]
        pending = self._single.get(key)
        if pending is not None:
            # Someone is already reading this board. Wait for THEIR answer
            # instead of starting an identical process: the second fork buys
            # nothing and costs every other reader of every board. ``None``
            # means the reader they waited on failed -- then read it here.
            # ``pending`` is a concurrent Future, not a loop-bound one: the
            # prebuild builder runs its handler on a loop of its own, and an
            # asyncio Future made on the daemon loop may not be awaited
            # there ("attached to a different loop", claunch-ntenp). Each
            # waiter wraps it on its own loop; the shield keeps a cancelled
            # waiter from cancelling the shared read.
            #
            # The wait is bounded (:data:`SINGLE_MAX_AGE`). A shared read is
            # only worth waiting for while its owner can still answer: one
            # whose owner's loop stopped at an await nobody has identified
            # never resolves this future, and waiting on it forever hung
            # every board read in the daemon's loop (claunch-8awuz).
            started, old = pending
            age = now - started
            budget = SINGLE_MAX_AGE - age
            if budget > 0:
                # ``shield`` INSIDE ``wait_for``: the timeout must cancel
                # only this wait, never the shared future everyone else is
                # parked on.
                try:
                    shared = await asyncio.wait_for(
                        asyncio.shield(asyncio.wrap_future(old)), budget)
                except asyncio.TimeoutError:
                    shared = None
                if shared is not None:
                    return shared
                if old.done() and not old.cancelled() and old.exception() is None:
                    # The owner failed inside the budget and answered
                    # ``None``: that is the ordinary retry, not a dead
                    # reader, so read it here and let the next caller share
                    # the result as before.
                    return await self._shared_listing(root, key)
            # Past the cap the owner is not coming back, so this board stops
            # sharing at all: the entry is dropped and this request reads the
            # board itself, WITHOUT standing up a fresh entry. Standing one
            # up would hand the next caller a zero-second entry to join, and
            # a wedged builder's board would then cost every poller another
            # full cap -- 120 s apiece, which is exactly the repeated stall
            # this issue is about (s7458, plan rev 5). N simultaneous
            # requests now fork N ``br``s, which is the cost ``_single``
            # exists to avoid -- but only on a board that has already proved
            # its reader is gone.
            if not old.done():
                log.warning(
                    "beads: the listing read of %s has waited %.0fs, past "
                    "%.0fs -- reading it here instead (its reader's loop "
                    "stopped; claunch-8awuz)", key, age, SINGLE_MAX_AGE)
                # Wake whoever is parked on the dead future so they retry
                # here too, instead of hanging on the very same object this
                # cap was added to stop hanging on.
                try:
                    old.set_result(None)
                except concurrent.futures.InvalidStateError:
                    pass   # the owner resolved it between the check and now
            # Drop the dead entry too: leaving it would keep a future nobody
            # resolves in the table, and every caller would have to re-derive
            # that it is dead.
            if self._single.get(key) == (started, old):
                self._single.pop(key, None)
            return await self._fork_listing(root, key)
        return await self._shared_listing(root, key)

    async def _show_on(self, root: Path, iid: str,
                       backend=None) -> Tuple[str, object]:
        """One ``show`` of ``iid``: through the board's own path
        (:meth:`br`) when ``backend`` is None, else through ``backend``.
        ``("found", row)``, ``("absent", None)`` when that board says it has
        no such issue, or ``("unreadable", error)``."""
        try:
            if backend is None:
                data = await self.br(root, ["show", iid])
            else:
                ref = await asyncio.to_thread(self.ref_for, root)
                data = json.loads(await self._run_planned(
                    ref, root, ["show", iid], None, backend) or "null")
        except Exception as exc:  # noqa: BLE001 -- sorted here
            return ("absent", None) if _not_found(exc) else ("unreadable", exc)
        row = data[0] if isinstance(data, list) and data else data
        if isinstance(row, dict) and str(row.get("id") or "") == iid:
            return "found", row
        if isinstance(row, dict) and _not_found(Exception(str(row.get("error") or ""))):
            return "absent", None
        return "unreadable", f"show answered no row ({str(data)[:200]})"

    async def _show_missing(
        self, root: Path, iid: str, rows: List[dict], *, session: str = "",
    ) -> Tuple[Optional[dict], str]:
        """``(row, "")`` when ``iid``, absent from the cached listing ``rows``,
        is on ``root``'s board after all; ``(None, "")`` when the board says
        it has no such issue (the caller refuses); ``(None, why)`` when that
        cannot be settled -- the caller reports the issue as unsettled
        instead of refusing (claunch-h4w6m).

        A board read through the relay (``beads.remote``) is a separate
        database on that machine. An id it does not hold is looked up on the
        local board too when this machine has one: found there, the request
        is not refused, and it is not adopted on the remote copy either --
        the two boards disagree, which is the operator's to settle. A local
        board that cannot be opened leaves the id unsettled.

        A listing that lacked an issue its board holds is logged with what
        the next look at the cause needs: the board's transport, the
        listing's size, its age, and whether it was kept on the store stamp."""
        key = str(root)
        cached = self._cache.get(key)
        age = (self._clock() - cached[0]) if cached else None
        mark = self._marks.get(key)
        # Off the loop: it reads the settings file (as _run_planned does).
        backend = await asyncio.to_thread(self.backend_for, root)
        machine = getattr(backend, "machine", None)
        via = str(getattr(backend, "transport", "") or "?") + (f" via {machine}" if machine else "")
        state, got = await self._show_on(root, iid)
        if state == "found":
            log.warning(
                "beads: the cached listing of %s lacked issue %r that its show "
                "answers (session %r; board read %s; listing %d rows, %s old, %s) "
                "-- claunch-h4w6m",
                key, iid, session, via, len(rows),
                "age unknown" if age is None else f"{age:.1f}s",
                f"kept on the store stamp taken {self._clock() - mark[0]:.1f}s ago"
                if mark else "no store stamp")
            return got, ""  # type: ignore[return-value]
        if state == "unreadable":
            log.warning("beads: session %r names issue %r: the listing of %s "
                        "lacks it and its show (%s) failed: %s", session, iid, key, via, got)
            return None, f"issue {iid!r} could not be read from the board at {root} ({via}): {got}"
        if getattr(backend, "transport", "") != "remote":
            return None, ""
        ref = await asyncio.to_thread(self.ref_for, root)
        local = ref is not None and await asyncio.to_thread(ref.exists)
        if not local:
            return None, (f"issue {iid!r} is not on the copy of board {ref.name if ref else root!s} "
                          f"that {machine} serves (beads.remote), and this machine has no "
                          f"local board at {root} to check it on")
        state, got = await self._show_on(root, iid, self._backend)
        if state == "absent":
            return None, ""
        if state == "found":
            log.warning(
                "beads: issue %r is on the local board at %s but not on the copy "
                "%s serves (beads.remote: %s -> %s); session %r is not assigned "
                "to it -- claunch-h4w6m", iid, root, machine, ref.name, machine, session)
            return None, (f"issue {iid!r} is on the local board at {root} but not on "
                          f"the copy of board {ref.name} the daemon reads from {machine} "
                          f"(beads.remote); not assigned -- the two boards disagree")
        return None, (f"issue {iid!r} is not on the copy {machine} serves, and the local "
                      f"board at {root} could not be read: {got}")

    def warn_remote_shadow(self, root: Path) -> bool:
        """Warn, once per board, when ``root`` holds a board of its own
        (``.beads``) while ``beads.remote`` sends that board's reads and
        writes to another machine (:func:`beads_db.remote_shadow`, the check
        the command line makes too). Answers whether this is such a board.
        Never changes the setting -- that is the operator's call. Called off
        the loop: it stats files."""
        try:
            ref = self.ref_for(root)
            setting = self._remote_for(ref.name) if ref is not None else None
            machine = (beads_db.remote_shadow(ref.name, root, machine=setting)
                       if setting else None)
        except Exception:  # noqa: BLE001 -- a warning must not fail a read
            log.debug("beads: remote-shadow check failed for %s", root, exc_info=True)
            return False
        if not machine:
            return False
        if ref.name not in self._shadow_warned:
            self._shadow_warned.add(ref.name)
            log.warning("beads: %s", beads_db.remote_shadow_text(ref.name, root, machine))
        return True

    async def _fork_listing(self, root: Path, key: str) -> List[dict]:
        """One unshared ``br list`` for ``root``, cached for the next poll.

        The path :meth:`issues` takes after the age cap (:data:`SINGLE_MAX_AGE`)
        has declared the board's reader dead. It installs no ``_single``
        entry, so it neither waits on nor replaces anybody: a caller that
        arrives meanwhile forks its own, which is the trade the cap makes.
        """
        # The stamp is taken BEFORE the fork: a write landing during the read
        # then moves the stamp past this one, and the next caller reads again.
        generation = self._generation.get(key, 0)
        mark = await asyncio.to_thread(self._store_marker, root)
        data = await self.br(root, ["list", "--all", "--limit", "0"])
        # All three envelopes: a bare array (local bd/br), ``{"issues": ...}``
        # or bd serve's ``{"items": ...}``. Reading only ``issues`` here
        # answered an empty board over HTTP, which is the shape ③ fixes.
        rows = _envelope_rows(data)
        now = self._clock()
        self._cache[key] = (now, rows)
        if mark is not None and self._generation.get(key, 0) == generation:
            self._marks[key] = (now, mark)
        else:
            self._marks.pop(key, None)
        return rows

    def _store_marker(self, root: Path) -> Optional[tuple]:
        """:func:`store_marker` for ``root``'s board; ``None`` for a board on
        another host (its data is not on this disk) or one that has no
        stamp. Called on a worker thread: it stats and reads files."""
        ref = self.ref_for(root)
        if ref is None or self._remote_for(ref.name):
            return None
        try:
            return store_marker(ref)
        except Exception:                           # noqa: BLE001
            # A stamp that cannot be read only costs the fork it would save.
            log.debug("beads: no store stamp for %s", root, exc_info=True)
            return None

    async def _unchanged_since(self, root: Path, key: str, now: float) -> bool:
        """Whether ``root``'s board has a stamp, taken within
        :data:`MARKER_MAX_AGE`, that its stored data still matches."""
        held = self._marks.get(key)
        if held is None or now - held[0] >= MARKER_MAX_AGE:
            return False
        mark = await asyncio.to_thread(self._store_marker, root)
        return mark is not None and mark == held[1] and self._marks.get(key) is held

    async def _shared_listing(self, root: Path, key: str) -> List[dict]:
        """The read whose answer every caller arriving meanwhile waits on.

        Its ``_single`` entry is removed only while it is still this read's
        own: a later read may have taken the entry over, and popping that
        would hang every caller behind a future nothing resolves
        (claunch-8awuz).
        """
        future: "concurrent.futures.Future" = concurrent.futures.Future()
        self._single[key] = (self._clock(), future)
        try:
            rows = await self._fork_listing(root, key)
        except BaseException:
            # Resolve the waiters rather than leaving them on a future that
            # will never settle, and let them retry on their own account: one
            # failed fork must not become every caller's failure.
            if not future.done():
                future.set_result(None)
            raise
        else:
            if not future.done():
                future.set_result(rows)
            return rows
        finally:
            current = self._single.get(key)
            if current is not None and current[1] is future:
                self._single.pop(key, None)

    async def issues_or_stale(self, root: Path) -> List[dict]:
        """:meth:`issues`, except that a listing past :data:`CACHE_TTL` but
        within :data:`STALE_TTL` is answered at once while a fresh one is read
        in the background for the next caller. For views polled on a clock
        (the Queues tab, the rail's pills), where one poll of lag costs
        nothing and a ``br`` fork on every open is the wait the page showed
        as "loading…"."""
        key = str(root)
        hit = self._cache.get(key)
        if hit is None or self._clock() - hit[0] >= STALE_TTL:
            return await self.issues(root)
        self.warm_issues(root)
        return hit[1]

    def peek_issues(self, root: Path) -> Optional[List[dict]]:
        """The listing this daemon already holds, or ``None``.

        A caller that must not wait for a ``br`` fork -- a page read on a
        clock, where the fork is seconds and the value is a detail
        (``merge-status``'s fix issues, claunch-xle5f) -- asks this instead of
        :meth:`issues_or_stale`. A hit within :data:`STALE_TTL` is the same
        rows that method would serve; ``None`` is that method's cue to read
        the board, which :meth:`warm_issues` starts behind the answer."""
        hit = self._cache.get(str(root))
        if hit is None or self._clock() - hit[0] >= STALE_TTL:
            return None
        return hit[1]

    def warm_issues(self, root: Path) -> None:
        """Read ``root``'s board in the background when the cache is missing
        or past :data:`CACHE_TTL`; returns at once.

        One refresh per board at a time (``_refreshing``), so a page that
        reads on a clock cannot start a second fork for the same listing.
        The next :meth:`peek_issues` or :meth:`issues_or_stale` finds it."""
        key = str(root)
        hit = self._cache.get(key)
        if hit is not None and self._clock() - hit[0] < CACHE_TTL:
            return
        if key in self._refreshing:
            return
        self._refreshing.add(key)

        async def refresh() -> None:
            try:
                await self.issues(root)
            except Exception as exc:  # the next caller reads it itself
                log.debug("beads: background listing of %s failed: %s", root, exc)
            finally:
                self._refreshing.discard(key)

        task = asyncio.ensure_future(refresh())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def edges_or_stale(self, root: Path,
                             rows: Sequence[dict]) -> List[dict]:
        """Edges the fleet page can draw now, with the next set read behind.

        :meth:`edges` costs seconds per board (51.2 s for the fleet's five on
        a loaded daemon) and its own cache expires after :data:`DEPS_TTL`,
        which is shorter than that read -- so every page load paid it again.
        Here the last snapshot, up to :data:`EDGES_PAGE_TTL` old, answers at
        once while a fresh one is read in the background for the next load.
        A board with no snapshot yet waits, once.
        """
        key = str(root)
        hit = self._edge_snapshot.get(key)
        age = self._clock() - hit[0] if hit is not None else None
        if hit is not None and age is not None and age < EDGES_PAGE_TTL:
            # Past DEPS_TTL the set is due for a refresh; before that a page
            # that polls must not start one on every load.
            if age >= DEPS_TTL:
                self.warm_edges(root, rows)
            return hit[1]
        out = await self.edges(root, rows)
        self._edge_snapshot[key] = (self._clock(), out)
        return out

    def warm_edges(self, root: Path, rows: Sequence[dict]) -> None:
        """Read ``root``'s edges in the background for the next page load.

        One refresh per board at a time, as :meth:`warm_issues`; the result
        is the snapshot :meth:`edges_or_stale` answers from. The rows are the
        ones this page drew, which is what ``edges`` reads its issue ids off.
        """
        key = str(root)
        if key in self._edges_reading:
            return
        self._edges_reading.add(key)

        async def refresh() -> None:
            try:
                out = await self.edges(root, rows)
                self._edge_snapshot[key] = (self._clock(), out)
            except Exception as exc:  # the next load reads it itself
                log.debug("beads: background edge read of %s failed: %s",
                          root, exc)
            finally:
                self._edges_reading.discard(key)

        task = asyncio.ensure_future(refresh())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def issue_page(
        self, root: Path, *, offset: int = 0, limit: int = 50,
        priority: Optional[int] = None,
        sort: str = "updated_at", direction: str = "desc",
        statuses: Optional[Sequence[str]] = None,
        assignee: str = "",
    ) -> Tuple[List[dict], bool, Optional[int]]:
        """One bounded page of a board in the requested order.

        ``br list`` performs the offset, priority and status filtering in the
        board's database.  Asking for one extra row makes the continuation
        marker independent of a separate count query.  The small local slice
        keeps the contract correct for older ``br`` versions (and test
        runners) that ignore pagination flags.

        ``statuses`` is the filter the page is NUMBERED under, which is why
        it belongs here rather than in the client: a reader looking at open
        work wants page 2 of the open issues, and a page filtered after it
        was cut holds however many of its fifty rows happened to be open --
        a different count on every page, and pages that are entirely empty
        while the board still has hundreds of matching issues. ``None`` is
        every status, closed ones included.

        Answers ``(page, has_more, total)``.  ``total`` is how many issues
        match the filter on the whole board, which is what a page control
        needs to say how many pages there are; it is ``None`` when ``br``
        does not report one.

        ``assignee`` is an exact assignment filter applied before pagination;
        a creator or historical session link does not count as assignment.
        """
        offset = max(0, offset)
        limit = max(1, limit)
        if sort not in BD_SORT_FIELDS and sort not in PAGE_SORT_ALIASES:
            raise ValueError("unsupported sort field")
        if direction not in {"asc", "desc"}:
            raise ValueError("unsupported sort direction")
        wanted = tuple(dict.fromkeys(
            s.strip() for s in (statuses or ()) if s and s.strip()
        ))
        key = (str(root), offset, limit, priority, sort, direction, wanted, assignee)
        now = self._clock()
        hit = self._page_cache.get(key)
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1], hit[2], hit[3]
        args = ["list", "--all", "--limit", str(limit + 1 + offset),
                "--sort", PAGE_SORT_ALIASES.get(sort, sort)]
        # ``--offset`` only under bd's proxied server: measured on 1.3.4,
        # ``bd list --all --offset 0 --json`` is rc=0 but ``--offset 1`` is
        # rc=1 "only supported under --proxied-server". So the page window
        # is taken HERE, from a full read, rather than asked of the board --
        # the alternative is a board screen that answers an error for every
        # page after the first.
        # br's default order differs by field (dates newest first, priority
        # and title ascending), and bd's ``--reverse`` is the same flag.
        if (direction == "asc") == (sort in {"updated_at", "created_at"}):
            args.append("--reverse")
        if priority is not None:
            args.extend(["--priority", str(priority)])
        if assignee:
            args.extend(["--assignee", assignee])
        # The filter is composed HERE, in the one form bd filters with, and
        # not as one flag per status.
        #
        # A repeated ``--status`` keeps only its LAST value on bd (measured:
        # open 3 + closed 1, ``--status open --status closed`` answers 1 row
        # while ``--status open,closed`` answers 4). ``cli_beads.plan``
        # already joins the repeated form, so the LOCAL path was right by
        # luck of that rewrite -- but a REMOTE board skips ``plan`` entirely
        # (see :meth:`_run_planned`) and would have sent the repeated form
        # verbatim: a page of 1 row beside a total of 4, the one shape where
        # the count and the rows disagree and neither looks broken.
        #
        # Composing it here means BOTH transports get the joined form, and
        # ``plan``'s join becomes the shell path's own defence rather than
        # this caller's requirement.
        if wanted:
            args.append("--status=" + ",".join(wanted))
        _ = offset  # applied locally below; see the --offset note above
        data = await self.br(root, args)
        # ``total`` lives OUTSIDE the envelope in bd serve's page
        # (``{"items": [...], "has_more": …}`` has no total at all, but a
        # paginated bd answer carries it beside the rows). Read it before
        # unwrapping, or it is lost.
        total = data.get("total") if isinstance(data, dict) else None
        if not isinstance(total, int):
            total = None
        rows = _envelope_rows(data)
        if priority is not None:
            rows = [r for r in rows if r.get("priority") == priority]
        if wanted:
            rows = [r for r in rows if r.get("status") in wanted]
        if assignee:
            rows = [r for r in rows if r.get("assignee") == assignee]
        # The page window is taken locally now: ``--offset`` is proxied-only
        # on bd, so the read asks for ``limit + 1`` rows from the start and
        # this slice is what makes page N page N. ``limit + 1`` is asked so
        # ``has_more`` stays a one-row answer rather than a second query.
        if offset:
            rows = rows[offset:offset + limit + 1]
        # A compatible but pre-pagination board can return the full list. Its
        # response is larger than the requested extra row, which is an
        # unambiguous signal to apply the requested window locally -- and
        # then the rows in hand ARE the whole match, so they are the count.
        if len(rows) > limit + 1:
            total = len(rows)
            rows = rows[offset:offset + limit + 1]
        has_more = len(rows) > limit
        page = rows[:limit]
        if total is None:
            # bd's ``list --json`` carries no total (a bare array), and
            # ``--offset`` cannot count for us -- so ask ``bd count`` with
            # the same filters. One extra invocation, and only when the
            # board did not answer the question itself.
            total = await self._page_total(root, priority, wanted, assignee)
        self._page_cache[key] = (now, page, has_more, total)
        return page, has_more, total

    async def _page_total(self, root: Path, priority: Optional[int],
                          wanted: Sequence[str], assignee: str) -> Optional[int]:
        """How many issues match the page's filters, or ``None``.

        **One ``bd count`` per status, summed** -- and the measurement that
        forces that shape is the important part of this docstring, because
        the obvious implementation is wrong in a way that looks right.

        Measured on bd 1.3.4 against a board of 3 open + 1 closed + 1
        in_ready issue. ``list`` and ``count`` do NOT agree about the comma:

        ================================= ========= =========
        argv                              ``list``  ``count``
        ================================= ========= =========
        ``--status open --status closed``     1         1
        ``--status open,closed``              4         **0**
        ``--status open``                     3         3
        ================================= ========= =========

        So: a comma list is an OR for ``list`` and matches NOTHING for
        ``count``; a repeated flag keeps only its LAST value for both (the
        same issue the list side has, before :func:`cli_beads.plan` joins
        it). Neither multi-status form gives the union to ``count``.

        Since ``list`` here is called with the JOINED comma form
        (``cli_beads.join_status_values``), passing that same string to
        ``count`` would answer 0 while the page holds rows -- a total of 0
        and a page control that disables its own next-page button on a board
        with pages. One invocation per status is the only form that is
        correct on both, and the status count is bounded by
        ``cli_beads.STATUSES`` (ten), which is what makes summing affordable.

        ``--all`` is NOT passed: ``bd count`` rejects it (rc=1 ``unknown
        flag: --all``) and its default range is the whole board, while
        ``list``'s default is open-only. That asymmetry is why the page's
        ``list`` carries ``--all`` and this does not.

        ``None`` when any count cannot be read -- a page control that says
        "unknown" is better than one that says zero.
        """
        base = ["count", "--json"]
        if priority is not None:
            base.extend(["--priority", str(priority)])
        if assignee:
            base.extend(["--assignee", assignee])
        # No status filter means every status, so one unfiltered count is
        # the answer -- and it is the same call in both cases: bd's default
        # range for ``count`` is the whole board.
        wanted = tuple(wanted) or (None,)
        total = 0
        for status in wanted:
            args = list(base)
            if status is not None:
                args.extend(["--status", status])
            try:
                data = await self.br(root, args)
            except cli_beads.BeadsError as exc:
                log.debug("beads: no count for %s: %s", root, exc)
                return None
            if not (isinstance(data, dict) and isinstance(data.get("count"), int)):
                return None
            total += data["count"]
        return total

    async def edges(
        self, root: Path, rows: Sequence[dict], *, cache_key: Optional[tuple] = None,
    ) -> List[dict]:
        """``root``'s dependency edges, as ``{from, to, type}`` — child first.

        ``br`` has no bulk edge dump: ``list`` reports only how many an issue
        has, and the graph command it does have covers open work alone, which
        would drop a closed child out from under an open parent exactly where
        the page wants to show it. So the edges are read one issue at a time --
        but only for the issues the listing already says have any. Each edge is
        stored on the depending side, so asking every issue with a non-zero
        ``dependency_count`` sees every edge exactly once and asking the other
        side would only see them twice.

        Direction is ``br``'s own: ``br dep add <child> <parent> --type
        parent-child`` makes the CHILD the depending issue, so ``from`` is the
        child and ``to`` is the parent (measured against ``br epic status``,
        which counts the depended-on issue as the one with children).

        An issue whose edges cannot be read is skipped rather than failing the
        board: a hierarchy is a nicety over a listing that is already useful,
        and a page that showed nothing because one edge read broke would be
        trading the whole board for the ornament.

        Three paths answer, in the order the comment above
        :func:`_edges_from_rows` lists them: the listing rows the caller
        already holds, the board's bulk read, then the per-issue fan-out.
        Each is used only when the one before it cannot answer completely.
        """
        key = str(root) if cache_key is None else cache_key
        now = self._clock()
        cache = self._deps if cache_key is None else self._page_deps
        hit = cache.get(key)
        if hit and now - hit[0] < DEPS_TTL:
            return hit[1]
        from_rows = _edges_from_rows(rows)
        if from_rows is not None:
            cache[key] = (now, from_rows)
            return from_rows
        await self._ensure_serve(root)
        bulk = self._local_bulk_read(root, "dependencies")
        if bulk is not None:
            out, complete = await self._bulk_edges(key, root, rows, bulk)
            if complete:
                cache[key] = (now, out)
                return out
            # The bulk read failed. When that left the serve marked stuck,
            # ``_local_bulk_read`` now answers None and ``br`` reads the
            # edges below, instead of an incomplete set (claunch-5709m).
            if self._local_bulk_read(root, "dependencies") is not None:
                return out
        # Read through br, never out of the database file: br 0.7's engine
        # (frankensqlite) keeps its own WAL index, and a SQLite reader that
        # opened the file made br's next call set that index aside as
        # poisoned and leave a .br-wal-index-*/ directory behind -- one per
        # read, and this read ran on every Beads page load. One fork per
        # issue with edges stays; what changed is that the forks now run
        # concurrently (a bounded fan-out, each its own subprocess) and
        # that a board's reads no longer queue behind its write lock, so
        # the scan costs seconds instead of a poll interval.
        wanted = [
            r.get("id") for r in rows
            if r.get("id") and (r.get("dependency_count") or 0)
        ]
        if len(wanted) > DEPS_SCAN_LIMIT:
            log.info(
                "beads: %s has %d issues with dependencies, reading the first "
                "%d", key, len(wanted), DEPS_SCAN_LIMIT,
            )
            wanted = wanted[:DEPS_SCAN_LIMIT]
        sem = asyncio.Semaphore(DEPS_CONCURRENCY)
        # "This issue has no edges" and "this issue's edges could not be
        # read" used to be one empty list: the second was logged at debug
        # and cached for DEPS_TTL, so a graph missing edges looked exactly
        # like a graph without them -- the shape claunch-nw6b1 fixes on the
        # bulk path. A failed read is now counted, logged once per scan at
        # warning, and keeps the scan out of the cache. RemoteUnsupported is
        # the one expected failure (a remote board refuses ``dep list`` by
        # design until steps 4-5 give it an edge read) and stays at debug,
        # so a remote board does not warn on every page load.
        failed: List[str] = []

        async def read_one(issue_id: str) -> List[dict]:
            async with sem:
                try:
                    data = await self.br(root, ["dep", "list", issue_id])
                except RemoteUnsupported as exc:
                    log.debug("beads: no edges for %r: %s", issue_id, exc)
                    return []
                except cli_beads.BeadsError as exc:
                    log.debug("beads: no edges for %r: %s", issue_id, exc)
                    failed.append(issue_id)
                    return []
            rows_out: List[dict] = []
            if isinstance(data, dict):
                data = data.get("dependencies") or data.get("edges") or []
            for row in data or []:
                if not isinstance(row, dict):
                    continue
                # `dep list` answers in two shapes across br versions: the
                # stored edge (issue_id/depends_on_id) and the resolved target
                # (the depended-on issue itself, under `id`). Both name the
                # same edge; the asked-for issue is the depending side either
                # way, which is what makes the second shape readable at all.
                target = row.get("depends_on_id") or row.get("id")
                if not target:
                    continue
                rows_out.append({
                    "from": row.get("issue_id") or issue_id,
                    "to": target,
                    "type": row.get("type") or row.get("dependency_type") or "",
                })
            return rows_out

        parts = await asyncio.gather(*(read_one(i) for i in wanted))
        out = [edge for part in parts for edge in part]
        if failed:
            log.warning(
                "beads: %s: the edges of %d of %d issues could not be read "
                "(first: %s); this edge set is incomplete and not cached",
                key, len(failed), len(wanted), failed[:5],
            )
            return out
        cache[key] = (now, out)
        return out

    def _board_ref(self, root: Optional[Path]) -> Optional[beads_db.BoardRef]:
        return self.ref_for(root) if root is not None else None

    def mark_unusable(self, root: Path, reason: str) -> None:
        """Refuse every call to ``root``'s board, naming ``reason``.

        Drops what is cached for the board too: a listing read before the
        mark would otherwise keep answering from the database the mark says
        not to trust.
        """
        # Keyed by the database FILE, because that is the unit a migration
        # converts. Not by the board name: every unregistered repository
        # resolves to the default board's name (beads_db.ref_for_root's
        # default branch), so a name key marked every such board at once
        # (measured, claunch-nw6b1). Not by directory name either -- this
        # changes no rule of what a board is called or where it is filed
        # (plain_ref's rule stands); it only stops the mark from spreading.
        ref = self._board_ref(root)
        if ref is not None:
            self._unusable[ref.db] = (
                ref.name, str(reason or "migration failed").strip())
            self.invalidate(root)

    def clear_unusable(self, root: Path) -> None:
        ref = self._board_ref(root)
        if ref is not None and self._unusable.pop(ref.db, None) is not None:
            self.invalidate(root)

    def unusable_reason(
        self, root: Optional[Path], ref: Optional[beads_db.BoardRef] = None,
    ) -> Optional[str]:
        """The reason ``root``'s board (or ``ref``'s) is marked unusable."""
        ref = ref if ref is not None else self._board_ref(root)
        hit = self._unusable.get(ref.db) if ref is not None else None
        if hit is None:
            return None
        name, why = hit
        return f"board {name!r} is unusable: {why}"

    def _serve_url_of(self, root: Path) -> Optional[str]:
        """The ``bd serve`` URL configured for ``root``'s board, or ``None``."""
        ref = self.ref_for(root)
        return self._bd_serve_for(ref.name) if ref is not None else None

    def _on_serve_wedged(self, root: Path, url: str) -> None:
        """A board's serve ran past its limit: hand it to the daemon's recovery."""
        recover = self._serve_recover
        ref = self.ref_for(root)
        if recover is not None and ref is not None:
            recover(ref, url)

    def _serve_url_used(self, url: str) -> None:
        """A local read is going out through ``url``: mark it in use."""
        used = self._serve_used
        if used is not None:
            used(url)

    async def _ensure_serve(self, root: Path) -> None:
        """Start ``root``'s serve again when the idle clock stopped it.

        Called before the first bulk read of a request. A board that never
        had a serve is left on the ``br`` path (``ServeManager.ensure``
        answers a stopped state without starting anything unless the idle
        clock is the one that stopped it); a board whose serve is running
        already has its URL and costs no call here.
        """
        ensure = self._serve_ensure
        if ensure is None:
            return
        ref = self.ref_for(root)
        if ref is None or self._remote_for(ref.name):
            return
        if self._bd_serve_for(ref.name):
            return
        try:
            await asyncio.to_thread(ensure, ref)
        except Exception as exc:  # noqa: BLE001 -- the reader falls back to br
            log.warning("beads: starting the idle-stopped serve for %s "
                        "failed, reading through br: %s", ref.name, exc)

    def _local_bulk_read(self, root: Path, name: str) -> Optional[Callable]:
        """The backend's bulk read ``name`` for ``root``, or ``None``.

        Only a LOCAL backend's (claunch-nw6b1, decision A'): the bulk reads
        are the local daemon talking to its own ``bd serve``. A remote
        board's edges go through the peer relay, which is steps 4-5
        (claunch-6hhbz.1); until those steps widen this check on purpose, a
        remote backend that happens to grow a method of the same name does
        not route the scan through it.
        """
        if self.unusable_reason(root):
            return None
        backend = self.backend_for(root)
        if getattr(backend, "transport", None) != "local":
            return None
        fn = getattr(backend, name, None)
        if not callable(fn):
            return None
        # LocalBackend always has the methods; whether this board has a
        # bd serve to answer them is the setting (beads.bd_serve.<board>).
        serves = getattr(backend, "serves", None)
        if callable(serves) and not serves(root):
            return None
        return fn

    @staticmethod
    async def _bulk_edges(
        key, root: Path, rows: Sequence[dict], bulk: Callable,
    ) -> Tuple[List[dict], bool]:
        """Every row's stored edges through a bulk read; ``(edges, complete)``.

        The path for a board on ``bd`` (claunch-nw6b1, decision A'). It asks
        about EVERY row, with no ``dependency_count`` filter: on ``bd`` that
        count is ``blocks`` alone (measured: 68 rows, sum 81 = the ``blocks``
        rows, on a board with 1,012 edges), so filtering by it kept 133 of
        1,012 edges. And it asks about every row rather than the open ones,
        because an edge is stored on the depending side: dropping a closed
        child's id would drop the edge that draws it under its open parent.

        ``complete`` is ``False`` when a request failed or the row count
        passed :data:`DEPS_REQUEST_LIMIT` requests. The caller must not
        cache such a result -- a partial edge set held for :data:`DEPS_TTL`
        draws a wrong graph with nothing to say so, which is the defect this
        path replaces. ``missing`` ids are not a failure: a row listed and
        then deleted before its edges were read is an ordinary race.
        """
        batch = DEPS_BATCH
        ids = [str(r.get("id")) for r in rows if r.get("id")]
        chunks = [ids[i:i + batch] for i in range(0, len(ids), batch)]
        complete = True
        if len(chunks) > DEPS_REQUEST_LIMIT:
            log.warning(
                "beads: %s has %d issues, more than %d edge requests of %d "
                "cover; the edges past them are not read and this edge set "
                "is not cached", key, len(ids), DEPS_REQUEST_LIMIT, batch,
            )
            chunks = chunks[:DEPS_REQUEST_LIMIT]
            complete = False
        out: List[dict] = []
        for chunk in chunks:
            try:
                doc = await bulk(root, chunk)
            except cli_beads.BeadsError as exc:
                log.warning(
                    "beads: an edge read of %d issues on %s failed; this edge "
                    "set is incomplete and not cached: %s", len(chunk), key, exc,
                )
                complete = False
                continue
            doc = doc if isinstance(doc, dict) else {}
            for row in doc.get("items") or []:
                if not isinstance(row, dict):
                    continue
                src, dst = row.get("issue_id"), row.get("depends_on_id")
                if not src or not dst:
                    continue
                out.append({
                    "from": src,
                    "to": dst,
                    "type": row.get("type") or row.get("dependency_type") or "",
                })
            missing = doc.get("missing") or []
            if missing:
                log.debug("beads: %s: %d issues gone before their edges were "
                          "read: %s", key, len(missing), missing[:5])
        return out, complete

    #: One issue's family, keyed by ``<root>\n<id>`` and dropped with the
    #: listing it was read beside (:meth:`invalidate`).
    _families: Dict[str, Tuple[float, dict]]

    @staticmethod
    def _family_row(issue_id: str, row: dict) -> dict:
        """One node of a family, in the shape the detail pane draws."""
        return {
            "id": issue_id,
            "title": row.get("title") or "",
            "status": row.get("status") or "",
            "priority": row.get("priority"),
        }

    async def _family_edges(self, root: Path, issue_id: str, direction: str) -> List[tuple]:
        """``parent-child`` edges of one issue in one direction, as
        ``(the other end's id, the row that names it)``.

        ``br dep list`` answers with the other end and the other end's own
        title/status/priority when it resolved the target, so one fork gives
        both the edge and the row the pane prints. A failed read answers no
        edges: the pane loses its family box, and the issue itself is already
        on its way back from :meth:`show`.

        A backend with ``family_row`` (a board on ``bd``) has no ``dep list
        --direction``; one ``get ?include_dependents=true`` answers both ends
        (claunch-nw6b1). The directions map as ``br``'s did here: ``down``
        is what the issue depends on -- its parent -- and that is
        ``dependencies[]``; ``up`` is what depends on it -- its children --
        and that is ``dependents[]``. Both lists carry every type, so the
        ``parent-child`` filter below is what keeps a ``related`` or
        ``blocks`` neighbour out of the family.
        """
        await self._ensure_serve(root)
        family_row = self._local_bulk_read(root, "family_row")
        if family_row is not None:
            try:
                doc = await family_row(root, issue_id)
            except cli_beads.BeadsError as exc:
                # A serve that cannot answer is not "this issue has no
                # family": ``br`` reads it, so the pane draws the real one
                # (it drew an empty family, and held it for DEPS_TTL, while
                # the serve was stuck -- claunch-5709m).
                log.warning("beads: bd serve could not read the %s family "
                            "of %r, reading it through br: %s",
                            direction, issue_id, exc)
                family_row = None
            if family_row is not None:
                doc = doc if isinstance(doc, dict) else {}
                side = "dependencies" if direction == "down" else "dependents"
                out: List[tuple] = []
                for row in doc.get(side) or []:
                    if not isinstance(row, dict):
                        continue
                    other = row.get("id")
                    if not other or other == issue_id:
                        continue
                    kind = row.get("dependency_type") or row.get("type") or ""
                    if kind != "parent-child":
                        continue
                    out.append((other, row))
                return out
        try:
            data = await self.br(
                root, ["dep", "list", issue_id, "--direction", direction,
                       "--type", "parent-child"],
            )
        except cli_beads.BeadsError as exc:
            log.debug("beads: no %s family edges for %r: %s", direction, issue_id, exc)
            return []
        if isinstance(data, dict):
            data = data.get("dependencies") or data.get("edges") or []
        out: List[tuple] = []
        for row in data or []:
            if not isinstance(row, dict):
                continue
            # The row is the stored edge, so which end is "the other one"
            # depends on the direction asked for: down answers the issue's
            # dependencies (the other end is ``depends_on_id``), up answers
            # its dependents (the other end is ``issue_id``). Some br versions
            # resolve the target and put it under ``id`` instead, so take
            # whichever end is not the issue asked about.
            other = next(
                (end for end in (row.get("issue_id"), row.get("depends_on_id"),
                                 row.get("id"))
                 if end and end != issue_id),
                None,
            )
            if not other:
                continue
            kind = row.get("type") or row.get("dependency_type") or ""
            if kind and kind != "parent-child":
                continue
            out.append((other, row))
        return out

    async def family(
        self, root: Path, issue_id: str, *,
        depth: int = HIERARCHY_DEPTH, limit: int = HIERARCHY_NODES,
    ) -> dict:
        """One issue's family — ``{"ancestors": [...], "children": [...]}``.

        ``ancestors`` runs from the top of the chain down to the issue's own
        parent; ``children`` is the issue's subtree, each node carrying its
        own ``children``. Both come from ``parent-child`` edges alone, read
        from the issue outward rather than from a board listing: a listing is
        paged (:data:`BEADS_PAGE_SIZE` in the page), so the rows the detail
        pane would need to draw a family are usually not the ones loaded
        (claunch-3hubh).

        A cycle cannot be drawn and is not drawn: the ``seen`` set drops an
        edge back into a node already placed, which is also what keeps a
        malformed two-parent row from appearing twice. ``depth`` and ``limit``
        bound the walk so a pathological family cannot hold the click open.

        Every read is cached for :data:`DEPS_TTL`, because the detail pane is
        refreshed on the board's poll and the family changes far more slowly
        than the issue's own text.
        """
        key = f"{root}\n{issue_id}"
        now = self._clock()
        hit = self._families.get(key)
        if hit and now - hit[0] < DEPS_TTL:
            return hit[1]

        seen = {issue_id}
        ancestors: List[dict] = []
        at = issue_id
        for _ in range(max(0, depth)):
            parents = [e for e in await self._family_edges(root, at, "down")
                       if e[0] not in seen]
            if not parents:
                break
            other, row = parents[0]
            seen.add(other)
            ancestors.append(self._family_row(other, row))
            at = other
        ancestors.reverse()

        budget = max(0, limit)

        async def kids_of(parent_id: str, level: int) -> List[dict]:
            nonlocal budget
            if level > depth or budget <= 0:
                return []
            fresh = []
            for other, row in await self._family_edges(root, parent_id, "up"):
                if other in seen:
                    continue
                seen.add(other)
                fresh.append((other, row))
            fresh = fresh[:budget]
            budget -= len(fresh)
            if not fresh:
                return []
            if level >= depth:
                leaves = []
                for other, row in fresh:
                    node = self._family_row(other, row)
                    node["children"] = []
                    leaves.append(node)
                return leaves
            nested = await asyncio.gather(
                *(kids_of(other, level + 1) for other, _ in fresh))
            out: List[dict] = []
            for (other, row), kids in zip(fresh, nested):
                node = self._family_row(other, row)
                node["children"] = kids
                out.append(node)
            return out

        family = {"ancestors": ancestors, "children": await kids_of(issue_id, 1)}
        self._families[key] = (now, family)
        return family

    #: Short-lived substring-search answers, keyed by (root, query, limit).
    #: The dashboard's search-as-you-type sends one request per keystroke
    #: burst; without this cache each one forked ``br search`` afresh. The
    #: TTL matches the listing caches: fast enough that an edit shows up
    #: quickly, long enough that one burst pays one fork.
    _text_searches: Dict[tuple, Tuple[float, List[dict]]]

    async def text_search(
        self, root: Path, query: str, *, limit: int = 30,
    ) -> List[dict]:
        """Substring search over one board — the no-RAG search path.

        ``br search`` matches id/title/description and needs no index, which
        is what makes it the fallback for a daemon whose rag block is absent
        or whose embeddings are unreachable: the board page's search box must
        answer something in that state, not just refuse (claunch-w3wrk).
        Answers are the full issue rows, so the page renders them with the
        same row it draws the RAG results on.

        Two flags are passed for contracts ``br``'s defaults break
        (claunch-w3wrk.1):

        * ``--all`` — ``br search`` hides closed issues unless told
          otherwise, while the engine this stands in for does not: the rag
          index is built from :meth:`issues` (``list --all``), and the page
          draws both result sets with the same row, so a search that
          dropped closed issues would disagree with the listing above it.
        * ``--limit`` — the route accepts up to 100 but ``br``'s own default
          window is 50, so without this the last 50 answers were silently
          unreachable.
        """
        query = (query or "").strip()
        if not query:
            return []
        limit = max(1, min(limit, 100))
        key = (str(root), query.lower(), limit)
        now = self._clock()
        hit = self._text_searches.get(key)
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]
        data = await self.br(
            root, ["search", query, "--all", "--limit", str(limit)],
        )
        # Unreachable today (a remote board answers ``search`` with
        # ``RemoteUnsupported`` before a reader sees it), fixed anyway: the
        # same envelope defect is latent on this path.
        rows = _envelope_rows(data)
        self._text_searches[key] = (now, rows)
        return rows

    async def show(self, root: Path, issue_id: str) -> dict:
        """One issue in full, with its comments.

        The two reads run at the same time. Each is one board process
        (0.5-0.9 s measured on the live claunch board, claunch-jx5y6), and
        the comments read does not depend on the issue read, so waiting for
        one before starting the other doubled the detail pane's wait. A
        failed issue read still wins: its error is raised whatever the
        comments read answered.
        """
        shown, comments = await asyncio.gather(
            self.br(root, ["show", issue_id]),
            # ``bd comments <id>`` -- bd has no ``comments list`` (see below).
            self.br(root, ["comments", issue_id]),
            return_exceptions=True,
        )
        if isinstance(shown, BaseException):
            raise shown
        data = shown
        issue = data[0] if isinstance(data, list) and data else data
        if not isinstance(issue, dict) or "error" in issue:
            # ``bd --json`` puts a FAILURE on stdout as ``{"error": ...}``
            # (measured on 1.3.4: empty stderr, rc=1). Both transports raise
            # on a non-zero exit, so this is the belt to that braces -- but
            # without it the error dict is indistinguishable from a row by
            # ``isinstance(..., dict)`` alone and gets handed back as an
            # issue with no ``id``. A caller then reads ``issue["id"]`` and
            # gets a KeyError far from the real cause.
            raise cli_beads.BeadsError(
                f"no issue {issue_id!r}"
                + (f": {issue['error']}" if isinstance(issue, dict) else "")
            )
        # ``bd comments <id>`` -- bd has no ``comments list``.
        #
        # Measured on bd 1.3.4, rc read without a pipe or assignment
        # (``bd ... >out 2>err; echo rc=$?``):
        #
        #   bd comments list <id> --json  -> rc=1
        #   bd comments list <id>         -> rc=1
        #   bd comments <id> --json       -> rc=0, the comment array
        #
        # So the wrong verb failed LOUDLY at the binary, and what made it
        # silent was an ``except`` that caught ``br()``'s ``BeadsError`` and
        # turned a real failure into an empty comment list. The defect was
        # the wrong verb name AND a catch that hid it -- not an rc=0 answer.
        if isinstance(comments, cli_beads.BeadsError):
            # An issue with no comments and an issue whose comments could not
            # be READ look the same to every caller -- ``.get("comments") or
            # []`` is what they all write. That matters here because some of
            # them DECIDE on the result: the review marker gate asks whether a
            # ``REVIEWED`` comment exists and answers "no" for an empty list,
            # so a swallowed read failure becomes a false negative rather than
            # a visible one.
            #
            # The list stays empty (the issue itself is still worth returning),
            # but the failure is NAMED in the payload and logged, so a caller
            # that cares can tell the two apart.
            log.warning("beads: comments for %r could not be read: %s",
                        issue_id, comments)
            return {**issue, "comments": [], "comments_error": str(comments)}
        if isinstance(comments, BaseException):
            raise comments
        if isinstance(comments, dict):
            comments = comments.get("comments") or []
        return {**issue, "comments": comments if isinstance(comments, list) else []}

    async def show_on_any(
        self, root: Path, issue_id: str, sessions: Sequence,
        extra_roots: Sequence[str] = (),
    ) -> Tuple[Path, dict]:
        """:meth:`show` on ``root``'s board first, then on the fleet's other
        boards when that one does not have the id; ``(the board's root, the
        issue)`` back.

        An id is unique on its own board and nowhere else, and most links to
        one carry no board: the rail's issue pills, a report's "issue ↗", a
        parent or a search row, an address typed by hand. The page asked with
        the board it was showing, so an issue of another board answered
        ``ISSUE_NOT_FOUND`` from ``br`` while the issue was one board over
        (claunch-ob8sz, gds6-8pq). The other boards are the ones the Beads
        page lists (:meth:`_group_by_root`), and one whose database does not
        exist yet is skipped: reading it would create it (:meth:`br`), and a
        board with no database has no issue to find.

        Only a not-found answer moves on; any other failure of ``root``'s
        board is raised as it is. Found nowhere, the first board's own error
        is raised, so an unknown id reads as it always did.
        """
        try:
            return root, await self.show(root, issue_id)
        except BeadsUnavailable:
            raise
        except cli_beads.BeadsError as exc:
            if not _not_found(exc):
                raise
            missing = exc
        first = self.ref_for(root)
        _, order = await self._group_by_root(sessions, extra_roots)
        for other in order:
            ref = self.ref_for(other)
            if ref is None or (first is not None and ref.db == first.db):
                continue
            if not ref.exists() and not (
                Path(ref.root) / cli_beads.BEADS_DIR / cli_beads.JSONL_NAME
            ).is_file():
                continue
            try:
                return other, await self.show(other, issue_id)
            except BeadsUnavailable:
                raise
            except cli_beads.BeadsError as exc:
                if not _not_found(exc):
                    log.debug("beads: %s not read on %s: %s", issue_id, other, exc)
        raise missing

    # ---- per-session views ---------------------------------------------- #
    async def session_view(self, session, *, stale_ok: bool = False) -> dict:
        """What the board says about one session — for the rail.

        ``stale_ok`` lets the listing come from :meth:`issues_or_stale`: for
        the detail panel's ``/meta``, polled every 5 s, which is past
        :data:`CACHE_TTL`, so without it nearly every poll waited on a ``br``
        fork of the whole board before it answered (claunch-74t39). A wind-down
        or a read right after a write keeps the default and reads fresh.
        """
        sdef = session.sdef
        view = {
            "available": self.available(),
            "root": None,
            # Which board this session's directory files on, so the rail can
            # say it by name. Filled beside "root" below; null until then.
            "board": None,
            "db": None,
            "workspace": None,
            "issue": sdef.issue,
            "issues": [],
            # The round reports this session has left on disk, newest first.
            # A file index in the board view looks like a category error until
            # you ask what a reader of this panel wants: the issue says what
            # the round was FOR, and the report says what came of it. Reading
            # the directory is the whole index (the filenames carry the time
            # and the issue), so this costs one listdir and needs no registry
            # to keep in sync with the files. It is filled before any of the
            # early returns below, because a report outlives the board -- a
            # machine with no 'br' installed still has its reports, and a
            # panel that hid them because the board was unavailable would be
            # hiding the one thing it could still show.
            "reports": reports_mod.listing(sdef.name),
            "error": None,
        }
        if not view["available"]:
            view["error"] = f"'{cli_beads.BINARY}' is not installed on the daemon machine"
            return view
        try:
            root = await self.root_for(sdef.cwd)
        except Exception as exc:  # git missing, odd path
            view["error"] = str(exc)
            return view
        if not self.has_board(root):
            view["error"] = (
                "no board: this directory is in no registered workspace "
                "and in no checkout that already holds one — register it "
                "with 'claunch workspace add <dir>', or in Settings ▸ "
                "Workspaces"
            )
            return view
        view["root"] = str(root)
        head = self.board_head(root)
        view["board"] = head["board"]
        view["db"] = head["db"]
        view["workspace"] = head["workspace"]
        try:
            rows = await (self.issues_or_stale(root) if stale_ok else self.issues(root))
        except cli_beads.BeadsError as exc:
            view["error"] = str(exc)
            return view
        view["issues"] = preview_rows(
            match(rows, sdef.name, issue=sdef.issue, task=sdef.task)
        )
        wd = self.winddowns.get(sdef.name)
        if wd:
            view["winddown"] = wd
        return view

    async def session_tree(
        self, session, manager, *, stale_ok: bool = True,
        depth: int = HIERARCHY_DEPTH, limit: int = SESSION_TREE_NODES,
    ) -> dict:
        """One session's related issues as a forest, for the session's beads
        tree pane (claunch-e8nos).

        "Related" is three axes, and the pane draws all three together
        because the question a reader of it asks is "what came out of this
        session" rather than "what does this session hold":

        * the issues :func:`match` gives this session (``via``: link,
          assignee, created_by, task reference);
        * the issues its descendant sessions hold, by the same rule, each
          seeded with the session that holds it (``owner``);
        * the ``parent-child`` neighbours of both, so a child issue sits
          under the parent that explains it and an epic shows what it
          contains (``family``/``edges``, already cached).

        The walk is bounded twice, like a single issue's family: ``depth``
        levels from the seeds and ``limit`` nodes in all. An issue whose
        parents fall outside the set is a root here -- the pane says
        "truncated" rather than pretending the board ends there.

        ``owner`` is the session among {this one} + its descendants whose
        link/assignee/created_by names the issue, or ``None`` for an issue
        unrelated to any of them (a parent pulled in by axis 3). The pane
        draws an ``owner`` other than this session as a distinguished row,
        which is what makes a lead's view say which child is on what.
        """
        sdef = session.sdef
        view = {
            "available": self.available(),
            "root": None, "board": None, "db": None, "workspace": None,
            "session": sdef.name,
            "issue": sdef.issue,
            "nodes": [], "edges": [], "sessions": [],
            "truncated": False,
            "error": None,
        }
        if not view["available"]:
            view["error"] = f"'{cli_beads.BINARY}' is not installed on the daemon machine"
            return view
        try:
            root = await self.root_for(sdef.cwd)
        except Exception as exc:  # git missing, odd path
            view["error"] = str(exc)
            return view
        if not self.has_board(root):
            view["error"] = (
                "no board: this directory is in no registered workspace "
                "and in no checkout that already holds one"
            )
            return view
        view["root"] = str(root)
        head = self.board_head(root)
        view["board"] = head["board"]
        view["db"] = head["db"]
        view["workspace"] = head["workspace"]
        try:
            rows = await (self.issues_or_stale(root) if stale_ok else self.issues(root))
        except cli_beads.BeadsError as exc:
            view["error"] = str(exc)
            return view

        by_id = {r["id"]: r for r in rows if r.get("id")}
        # The sessions whose work this tree answers for: this one, then its
        # descendants (grandchildren included -- :meth:`descendants` is the
        # whole subtree, and a lead's pane is exactly the place that needs it).
        names = [sdef.name]
        if manager is not None:
            try:
                names.extend(manager.descendants(sdef.name))
            except Exception as exc:   # an odd manager is not a failed board read
                log.debug("beads: no descendants for %r: %s", sdef.name, exc)
        sdefs: Dict[str, object] = {sdef.name: sdef}
        for name in names[1:]:
            try:
                other = manager.get(name)
            except Exception:
                continue
            sdefs[name] = other.sdef
            view["sessions"].append({
                "name": name,
                "parent": other.sdef.parent,
                "status": other.status(),
            })
        view["sessions"].insert(0, {
            "name": sdef.name, "parent": sdef.parent, "status": session.status(),
        })

        # Who holds what. Order matters: a session's own link beats an
        # assignee (the link is what the session was created FOR), and both
        # beat created_by (a lead that filed a child's issue does not hold
        # it). Ties keep the first session in tree order, which puts the
        # parent before its children.
        owner: Dict[str, str] = {}

        def claim(issue_id: str, name: str) -> None:
            owner.setdefault(issue_id, name)

        for name, sd in sdefs.items():
            if getattr(sd, "issue", None):
                claim(sd.issue, name)
        for name, sd in sdefs.items():
            for raw in match(rows, name, issue=sd.issue, task=sd.task):
                claim(raw["id"], name)

        seeds = list(owner)
        # Axis 3: the parent-child neighbours, read off the board's edge cache
        # (one bulk read, already TTL'd) rather than one family walk per seed.
        try:
            raw_edges = await self.edges(root, rows)
        except Exception as exc:
            log.debug("beads: edges unread for the session tree: %s", exc)
            raw_edges = []
        parents: Dict[str, List[str]] = {}
        children: Dict[str, List[str]] = {}
        for edge in raw_edges:
            kind = edge.get("type") or ""
            if kind and kind != "parent-child":
                continue
            child, parent = edge.get("from"), edge.get("to")
            if not child or not parent or child == parent:
                continue
            parents.setdefault(child, []).append(parent)
            children.setdefault(parent, []).append(child)

        kept: List[str] = []
        seen: set = set()
        frontier = [(i, 0) for i in seeds if i in by_id]
        while frontier and len(kept) < limit:
            issue_id, level = frontier.pop(0)
            if issue_id in seen:
                continue
            seen.add(issue_id)
            kept.append(issue_id)
            if level >= max(0, depth):
                # Still mark what it would have reached so the pane can say
                # the tree was cut rather than that the family ends here.
                if any(o not in seen for o in
                       parents.get(issue_id, []) + children.get(issue_id, [])):
                    view["truncated"] = True
                continue
            for other in parents.get(issue_id, []) + children.get(issue_id, []):
                if other in by_id and other not in seen:
                    frontier.append((other, level + 1))
        if frontier:
            view["truncated"] = True

        kept_set = set(kept)
        view["edges"] = [
            {"from": c, "to": p}
            for c in kept for p in parents.get(c, [])
            if p in kept_set
        ]

        parents_in = {c: [p for p in parents.get(c, []) if p in kept_set] for c in kept}
        kids_in: Dict[str, List[str]] = {}
        for c in kept:
            for p in parents_in[c]:
                kids_in.setdefault(p, []).append(c)

        def order(issue_id: str) -> tuple:
            row = by_id.get(issue_id) or {}
            return (
                0 if row.get("status") in ACTIVE_STATUSES else 1,
                _status_rank(row.get("status")),
                -_ts(row.get("updated_at")),
                issue_id,
            )

        placed: set = set()

        def place(issue_id: str, level: int) -> None:
            # A cycle among the kept nodes (a hand-edited board) cannot be
            # drawn and is not: the node already placed is not entered twice,
            # and the walk is iterative so a long chain cannot exhaust the
            # stack.
            stack = [(issue_id, level)]
            while stack:
                current, at = stack.pop()
                if current in placed:
                    continue
                placed.add(current)
                row = by_id.get(current) or {}
                view["nodes"].append({
                    "id": current,
                    "title": row.get("title") or "",
                    "status": row.get("status") or "",
                    "priority": row.get("priority"),
                    "assignee": row.get("assignee"),
                    "owner": owner.get(current),
                    "mine": owner.get(current) in (None, sdef.name),
                    "depth": at,
                })
                kids = [k for k in sorted(kids_in.get(current, []), key=order)
                        if k not in placed]
                for kid in reversed(kids):
                    stack.append((kid, at + 1))

        for issue_id in sorted(kept, key=order):
            if issue_id in placed or parents_in[issue_id]:
                continue
            place(issue_id, 0)
        # A cycle among the kept nodes leaves no root to start from; draw the
        # remainder as flat roots rather than dropping it.
        for issue_id in sorted(kept, key=order):
            if issue_id not in placed:
                place(issue_id, 0)
        return view

    def board_head(self, root: Path) -> dict:
        """The fields every board entry opens with: which board this is.

        ``root`` alone used to be the whole identity, and the page printed it
        as the board's title -- a directory path, the same one for every
        workspace once the fleet had settled on the daemon's own board. The
        name is what the operator set the board up as (a workspace name, or
        ``inbox``), ``db`` is the file it actually reads, and
        ``configured`` says whether that file was chosen or derived. The page
        shows the name and keeps the path for the tooltip.

        ``issue_prefix`` is what ids minted on this board carry (``claunch``
        for ``claunch-xxxx``): the web UI's markdown renderer collects the
        prefixes from every board payload and links mentions of issue ids —
        a digit-less suffix (claunch-jpqat) only links when its prefix is a
        known board's, so boards that do not exist yet do not claim one.
        """
        ref = self.ref_for(root)
        if ref is None:
            return {"root": str(root), "board": Path(root).name, "db": "",
                    "workspace": "", "configured": False, "board_exists": False}
        head = {
            "root": str(root),
            "board": ref.name,
            "db": ref.db,
            "workspace": ref.workspace,
            "configured": ref.configured,
            "board_exists": ref.exists(),
        }
        if head["board_exists"]:
            head["issue_prefix"] = cli_beads.issue_prefix(
                Path(root) / beads_db.BEADS_DIR, Path(root))
        return head

    async def _group_by_root(
        self, sessions: Sequence, extra_roots: Sequence[str] = ()
    ) -> Tuple[Dict[str, List], List[Path]]:
        """The fleet by board: ``{root: [sessions]}`` and the roots in first-seen
        order (``extra_roots`` last, sessionless). Shared by the two fleet-wide
        views so they cannot disagree about which board a session is on.

        Boards registered under ``beads.remote`` are added even when no
        session sits in their directory: a remote board exists on the fleet
        because the operator declared it, and it is exactly the board a worker
        host has no checkout for. Their root comes from the database path in
        ``beads.boards``, the same rule :func:`beads_db.root_of_db` applies.
        """
        await self._resolve_roots(
            [s.sdef.cwd for s in sessions] + list(extra_roots)
        )
        by_root: Dict[str, List] = {}
        order: List[Path] = []
        # One board judgement per ROOT, not per session (claunch-pxir7.1):
        # thousands of session records sit on a handful of roots, and each
        # judgement reads the settings and the board's two mode files. The
        # settings are loaded once for the whole pass for the same reason.
        # Every session is still placed -- exited and paused sessions draw
        # lanes in queues_view, so none is skipped here.
        doc = store.load()
        verdicts: Dict[str, bool] = {}

        def board_at(root: Optional[Path]) -> bool:
            if root is None:
                return False
            key = str(root)
            if key not in verdicts:
                verdicts[key] = self.has_board(root, doc)
            return verdicts[key]

        for s in sessions:
            try:
                root = await self.root_for(s.sdef.cwd)
            except Exception:
                root = None
            if not board_at(root):
                continue
            key = str(root)
            if key not in by_root:
                by_root[key] = []
                order.append(root)
            by_root[key].append(s)
        for cwd in extra_roots:
            try:
                root = await self.root_for(cwd)
            except Exception:
                root = None
            if board_at(root) and str(root) not in by_root:
                by_root[str(root)] = []
                order.append(root)
        for name, db in sorted(beads_db.all_remote(doc).items()):
            # The root comes from whichever answer the settings have: an
            # override names the database outright, and a board without one
            # is a registered workspace whose thread lives at its default
            # path. Reading ``configured()`` alone skipped the second case
            # with a debug line, so declaring a default-path workspace remote
            # sent the CALLS to that machine while the FLEET page showed
            # nothing (claunch-6hhbz.2 defect 1).
            declared = beads_db.configured(name, doc) or _workspace_db(name, doc)
            if not declared:
                # Neither an override nor a registered workspace: this daemon
                # has no way to say which directory the board would draw
                # under. Refused in the settings rather than guessed at here.
                log.debug("beads: remote board %s is neither an override nor "
                          "a workspace; skipped", name)
                continue
            root = beads_db.root_of_db(Path(declared))
            if str(root) not in by_root:
                by_root[str(root)] = []
                order.append(root)
        return by_root, order

    async def fleet_view(self, sessions: Sequence, extra_roots: Sequence[str] = ()) -> dict:
        """Every board the fleet touches, each issue tagged with the sessions
        it belongs to — for the Beads page."""
        prof = list_profile.profiler()
        result = {"available": self.available(), "boards": []}
        # A remote board is reachable even when this daemon has no ``br`` at
        # all: that is the entire point of remote access, and returning here
        # on `local br is missing` would mean a worker host with no tracker
        # installed can never show the board it is here to read
        # (claunch-6hhbz's completion evidence asks for exactly this daemon).
        if not result["available"] and not beads_db.all_remote():
            result["error"] = self._local_missing_reason()
            return result
        # Resolve every directory's board first, all at once. root_for shells
        # out to `git rev-parse` for a cwd it has not seen, and the fleet is
        # spread over one worktree per session -- awaited one at a time that
        # was seventeen sequential process spawns before the page could draw
        # anything, which is most of the ~9s this endpoint cost on a daemon
        # that had not been asked yet. They are independent questions, so they
        # are asked together; the answers are memoised, so this is a one-time
        # cost per directory either way and every later poll skips it.
        started = prof.start()
        by_root, order = await self._group_by_root(sessions, extra_roots)
        prof.add("roots", prof.stop(started))

        async def one(root: Path) -> dict:
            entry: dict = {
                **self.board_head(root),
                "issues": [], "deps": [], "sessions": [], "error": None,
            }
            members = by_root[str(root)]
            entry["sessions"] = [
                {"name": s.sdef.name, "status": s.status(), "issue": s.sdef.issue}
                for s in members
            ]
            started = prof.start()
            try:
                # The listing a poll waits on, or the one this daemon already
                # holds when it is younger than ``STALE_TTL``
                # (claunch-igq4t). A board listing is seconds -- 3-6 s on
                # this fleet's 4,231-issue board, and 97-111 s for the five
                # boards together while the machine is loaded -- and the
                # page read every board again on every poll because
                # ``issues`` expires after two seconds. The queue builder
                # refreshes these listings every cycle anyway, so the stale
                # copy is normally a few seconds old: the page answers from
                # it at once and the next poll finds the refreshed one.
                # Only a board this daemon has never listed waits.
                rows = await self.issues_or_stale(root)
            except cli_beads.BeadsError as exc:
                entry["error"] = str(exc)
                # The five layers, said apart. `str(exc)` alone leaves the
                # page unable to tell a missing local binary from a link that
                # is down from a board route that was never added, and that
                # distinction is the one thing an operator needs here.
                reason = self.unavailable_reason(root)
                if reason:
                    entry["reason"] = reason
                return entry
            finally:
                prof.add("issues", prof.stop(started))
            # The session↔issue match, indexed once for this board and run
            # off the loop together with the per-issue projection. The session
            # statuses are read here, on the loop, so the worker sees plain
            # values: it never touches a session.
            specs = [
                (s.sdef.name, s.sdef.issue, s.sdef.task, s.status())
                for s in members
            ]
            started = prof.start()
            entry["issues"] = await asyncio.to_thread(
                _page_rows_with_sessions, rows, specs, MatchIndex(rows))
            prof.add("rows", prof.stop(started))
            prof.count("issues", len(rows))
            # The edges the page nests the board by. Read after the issues and
            # from them, so a board that could not be listed never reaches here
            # -- there is nothing to hang a hierarchy on.
            started = prof.start()
            try:
                # The hierarchy is an ornament over a listing that is already
                # useful: the page draws the last edge set it holds and the
                # next one is read behind the answer (claunch-igq4t).
                entry["deps"] = await self.edges_or_stale(root, rows)
            except cli_beads.BeadsError as exc:
                log.debug("beads: no edge read for %s: %s", root, exc)
                entry["deps"] = []
            prof.add("edges", prof.stop(started))
            return entry

        # The boards are independent of each other and each one costs a
        # listing -- seconds. Awaited one at a time the page paid
        # their SUM: five boards on this fleet measured 37.9 s cold
        # (2026-11-30, claunch-igq4t), which is what the Beads tab showed as a
        # blank screen. Asked together the page costs the slowest board, and
        # the order here is ``order``'s, so the answer's shape does not move.
        result["boards"] = list(await asyncio.gather(*(one(r) for r in order)))
        line = list_profile.log_line("beads-fleet", prof, f"boards={len(order)}")
        if line:
            log.info(line)
        return result

    async def issue_links(self, sessions: Sequence, extra_roots: Sequence[str] = ()) -> dict:
        """``{issue id: [session name, ...]}`` across the fleet's boards.

        The timeline's ``issue_links`` collector asks only this: which issues
        each session works on. :meth:`fleet_view` answers it inside the full
        board listing -- every issue, its sessions and why, plus the edges --
        which measured 9.8 MB and 24-32 s on this fleet, against a caller
        that needs a few kilobytes (claunch-0ephi.12). The match is the
        fleet view's: ``link``/``assignee``/``task`` count and
        ``created_by`` alone does not (a leader files dozens of issues).
        ``fleet_view`` stays as the compatibility answer.

        One board's listing that cannot be read is skipped and logged; the
        others still answer, as they do in the fleet view.
        """
        result: dict = {"available": self.available(), "links": {}}
        if not result["available"] and not beads_db.all_remote():
            result["error"] = self._local_missing_reason()
            return result
        by_root, order = await self._group_by_root(sessions, extra_roots)
        links: Dict[str, set] = {}
        for root in order:
            members = by_root[str(root)]
            if not members:
                continue
            try:
                rows = await self.issues_or_stale(root)
            except cli_beads.BeadsError as exc:
                log.debug("beads: issue links skipped %s: %s", root, exc)
                continue
            specs = [(s.sdef.name, s.sdef.issue, s.sdef.task) for s in members]
            found = await asyncio.to_thread(_links_of, specs, rows)
            for rid, names in found.items():
                links.setdefault(rid, set()).update(names)
        result["links"] = {rid: sorted(names) for rid, names in links.items()}
        return result

    async def work_boards(self, sessions: Sequence,
                          extra_roots: Sequence[str] = ()) -> dict:
        """Each board's current issues and dependency edges, for the work
        board (daemon/workboard.py, claunch-7oy1d).

        Unlike :meth:`fleet_view` this drops the per-issue session match and
        the prose: the work board builds its own rows from the issue graph
        and the sessions it already read. The listing is served stale while a
        fresh one is read behind it (:meth:`issues_or_stale`), and the edges
        come from the listing itself when it carries them
        (:func:`_edges_from_rows`), so a poll does not fork ``br`` per issue.
        One board's read failure is recorded on that board's entry and the
        other boards still answer.
        """
        result: dict = {"available": self.available(), "boards": []}
        if not result["available"] and not beads_db.all_remote():
            result["error"] = self._local_missing_reason()
            return result
        by_root, order = await self._group_by_root(sessions, extra_roots)
        for root in order:
            entry: dict = {**self.board_head(root), "issues": [], "edges": [],
                           "error": None}
            try:
                rows = await self.issues_or_stale(root)
            except cli_beads.BeadsError as exc:
                entry["error"] = str(exc)
                result["boards"].append(entry)
                continue
            entry["issues"] = rows
            try:
                if rows:
                    entry["edges"] = await self.edges_or_stale(root, rows)
            except cli_beads.BeadsError as exc:
                log.debug("beads: no work-board edges for %s: %s", root, exc)
            result["boards"].append(entry)
        return result

    async def issue_summaries(
        self, sessions: Sequence, extra_roots: Sequence[str] = (),
        ids: Sequence[str] = (),
    ) -> dict:
        """Summaries for specific issues, one listing per board (claunch-0ephi.12).

        The timeline's board collector follows a session's issue up its
        ``parent`` chain, and used to read one ``GET /api/beads/<id>`` per
        issue (up to 80 a pass). Each of those reads the issue's comments,
        family and reports, none of which the caller keeps. This projects
        the requested ids out of the cached listing instead.

        ``missing`` is "no board has this id" -- the caller records it so it
        is not asked again for ten minutes. ``unread`` is "a board could not
        be listed, so this cannot be called missing"; the caller retries
        those on the next pass instead of recording them.
        """
        wanted = list(dict.fromkeys(str(i) for i in ids if i))
        result: dict = {
            "available": self.available(), "issues": [], "missing": [], "unread": [],
        }
        if not result["available"] and not beads_db.all_remote():
            result["error"] = self._local_missing_reason()
            result["unread"] = wanted
            return result
        by_root, order = await self._group_by_root(sessions, extra_roots)
        index = set(wanted)
        heads = await asyncio.to_thread(lambda: [self.board_head(r) for r in order])
        found: Dict[str, dict] = {}
        failed = False

        async def read(root: Path, head: dict) -> Dict[str, dict]:
            nonlocal failed
            try:
                rows = await self.issues_or_stale(root)
            except cli_beads.BeadsError as exc:
                log.debug("beads: issue summaries skipped %s: %s", root, exc)
                failed = True
                return {}
            return await asyncio.to_thread(
                _summaries_of, wanted, index, rows, head.get("workspace") or "")

        # A board whose listing is past STALE_TTL is a ``br list --all`` of
        # seconds. Read one after another, a batch paid the cold boards that
        # happen to sit before the ids' own board -- gds5 then gds6 then
        # claunch, 1.5 + 2.0 + 3.9 s (claunch-lrt95.1). So the boards whose
        # prefix the ids carry go first, the rest only for what is still
        # unfound, and each wave reads its boards at once.
        prefixes = {h.get("issue_prefix") for h in heads} - {None, ""}
        asked = {p for p in prefixes if any(i.startswith(p + "-") for i in wanted)}
        first = [(r, h) for r, h in zip(order, heads) if h.get("issue_prefix") in asked]
        rest = [(r, h) for r, h in zip(order, heads) if h.get("issue_prefix") not in asked]
        for wave in (first, rest):
            if not wave or len(found) == len(index):
                continue
            for part in await asyncio.gather(*(read(r, h) for r, h in wave)):
                for rid, summary in part.items():
                    found.setdefault(rid, summary)
        result["issues"] = [found[i] for i in wanted if i in found]
        absent = [i for i in wanted if i not in found]
        if failed:
            result["unread"] = absent
        else:
            result["missing"] = absent
        return result

    async def boards_view(
        self, sessions: Sequence, extra_roots: Sequence[str] = (),
    ) -> dict:
        """Which boards exist and who is on them -- no issues.

        What a form needs before it can be drawn: where an issue may be
        filed, and which session names an assignee picker may offer. It is
        deliberately the cheapest reading on this class -- it resolves
        directories to boards and stops -- because a create form that had to
        wait for a board listing would be paying the cost a paged board was
        built to avoid.
        """
        by_root, order = await self._group_by_root(sessions, extra_roots)
        return {
            "available": self.available(),
            "boards": [
                {
                    **self.board_head(root),
                    "sessions": [
                        {"name": s.sdef.name, "status": s.status()}
                        for s in by_root[str(root)]
                    ],
                }
                for root in order
            ],
        }

    async def stream_view(
        self, sessions: Sequence, extra_roots: Sequence[str] = (), *,
        offset: int = 0, limit: int = 50, priority: Optional[int] = None,
        sort: str = "updated_at", direction: str = "desc",
        statuses: Optional[Sequence[str]] = None,
        assignee: str = "",
        board_root: Optional[str] = None,
    ) -> dict:
        """One bounded page of each board on the Beads screen.

        The cursor is an offset shared by the boards in this response.  A
        fleet normally has one board; with several boards, the client asks
        for the same window of each.  Existing :meth:`fleet_view` remains the
        complete compatibility response used by callers that need every issue
        at once.

        ``statuses`` narrows the page in the board's database rather than
        after it was cut, so the page the reader is on is a page OF what is
        being shown.  Each board entry carries ``total`` -- how many issues
        match on that board -- so a page control can say how many pages there
        are instead of only whether one more exists.

        Descriptions are cut to :data:`PREVIEW_CHARS` (see
        :func:`preview_row`): a listing draws an excerpt, and the full text
        is one request away at ``/api/beads/<id>``.

        ``board_root`` selects which board's issues to read while keeping all
        board headers for workspace navigation. ``None`` preserves the legacy
        all-board response; an empty or unknown root selects the first board.
        """
        result = {
            "available": self.available(), "boards": [], "offset": offset,
            "limit": limit, "priority": priority, "has_more": False,
            "next_offset": None,
            "statuses": list(statuses or ()),
            "total": None,
        }
        if not result["available"]:
            result["error"] = f"'{cli_beads.BINARY}' is not installed on the daemon machine"
            return result
        by_root, order = await self._group_by_root(sessions, extra_roots)
        # New clients select a workspace before paging. Retain every header
        # for workspace tabs, but only read issues from the selected board.
        # An empty or removed selection falls back to the first known board.
        selected = None
        if board_root is not None and order:
            selected = next((root for root in order if str(root) == board_root), order[0])
        for root in order:
            entry: dict = {
                **self.board_head(root),
                "issues": [], "deps": [], "sessions": [], "error": None,
                "has_more": False, "total": None,
            }
            members = by_root[str(root)]
            entry["sessions"] = [
                {"name": s.sdef.name, "status": s.status(), "issue": s.sdef.issue}
                for s in members
            ]
            if selected is not None and root != selected:
                result["boards"].append(entry)
                continue
            try:
                rows, entry["has_more"], entry["total"] = await self.issue_page(
                    root, offset=offset, limit=limit, priority=priority,
                    sort=sort, direction=direction, statuses=statuses, assignee=assignee,
                )
            except cli_beads.BeadsError as exc:
                entry["error"] = str(exc)
                result["boards"].append(entry)
                continue
            # The same indexed match the fleet view uses (claunch-0ephi.9.1):
            # a page of 50 rows against thousands of sessions is the scan
            # this route used to run on the event loop. Built and walked on
            # a worker thread, with the statuses read here as plain values.
            specs = [
                (s.sdef.name, s.sdef.issue, s.sdef.task, s.status())
                for s in members
            ]
            owners = await asyncio.to_thread(_owned_of, specs, MatchIndex(rows))
            entry["issues"] = [
                {**preview_row(raw), "sessions": owners.get(raw.get("id"), [])}
                for raw in rows
            ]
            try:
                entry["deps"] = await self.edges(
                    root, rows,
                    cache_key=(
                        str(root), offset, limit, priority, sort, direction,
                        tuple(statuses or ()), assignee,
                    ),
                )
            except cli_beads.BeadsError as exc:
                log.debug("beads: no edge read for %s: %s", root, exc)
            result["has_more"] = result["has_more"] or entry["has_more"]
            if entry["total"] is not None:
                result["total"] = (result["total"] or 0) + entry["total"]
            result["boards"].append(entry)
        if result["has_more"]:
            result["next_offset"] = offset + limit
        return result

    async def queues_view(
        self,
        sessions: Sequence,
        extra_roots: Sequence[str] = (),
        *,
        cflow_for: Optional[Callable[[str, str], Optional[dict]]] = None,
        activity_for: Optional[Callable[[Session], dict]] = None,
        fold: bool = False,
        open_folds: Sequence[str] = (),
    ) -> dict:
        """Every board's queues -- the Queues tab (and the session rail's
        pills): one lane per session (and per assignee the daemon does not
        know), each carrying the issues the board assigns to it in the order
        the worker takes them (``issues``), the active issues it created but
        does not hold as assignee (``created`` -- its own follow-ups, most at
        risk of going untracked once it moves on or exits), plus the
        unassigned pool the operator drags from.

        Each lane also carries the session's ``category`` -- running, paused,
        killed or archived (:func:`session.session_category`, the partition
        the session list filters on; ``None`` for an assignee the daemon does
        not know). The page draws the running and paused lanes and folds the
        rest: ``status`` cannot tell them apart, since a paused session has
        exited and answers ``exited`` like a killed one.

        The lanes are sessions first, in the daemon's order, then any other
        assignee an active issue names (a human, a session on another
        machine) -- a card that could not be dragged back to a lane the page
        does not draw would be stuck. An exited session with nothing assigned
        and no follow-up of its own draws no lane -- unless it is paused,
        since a paused session is one the operator means to resume and so a
        row to drag work onto; one that still holds either does, so what it
        left behind can be seen and moved.
        ``cflow_for(name, cwd)`` is the run summary a lane head shows beside
        the session's status (``None`` for none). It reads run state off the
        disk -- a listing of the lane's directory and its run files -- so
        every lane's call is collected and made in one worker thread
        (:func:`_cflow_summaries`), off the event loop: on the live daemon
        those calls held the loop for 1.7 s of one answer (claunch-pxir7.6).
        The calls run one after another in that thread, so a ``cflow_for``
        that keeps state across calls (``cflow_clock.run_summarizer``) needs
        no lock.

        ``activity_for(session)`` is what the lane head's status dot is graded
        by -- the readings the rail's own dot reads (``moved_rows``,
        ``tool_calls``, ``last_activity_at``, ``paused_at``), merged into the
        lane. The page prefers the rail's fresher record of the same session
        and falls back to these for one the rail's filter left out
        (claunch-t76lb).

        ``fold`` answers the parts the page draws folded as counts: a lane
        the page folds (not running or paused) carries ``folded: true`` and
        ``count`` with empty ``issues``/``created``, and a pool of more than
        :data:`QUEUES_POOL_CAP` carries ``unassigned_count`` with an empty
        ``unassigned``. On this machine's board those cards were 1.1 MB of a
        1.35 MB answer, for rows nobody had opened (claunch-fa1xk).
        ``open_folds`` names the folds the reader has opened -- ``"spent"``,
        ``"pool"`` -- which come in full. Without ``fold`` (the rail's pills,
        which draw killed sessions' issues too) everything comes in full.
        The listing may be up to :data:`STALE_TTL` old
        (:meth:`issues_or_stale`).
        """
        opened = set(open_folds)
        result = {
            "available": self.available(),
            "statuses": list(ACTIVE_STATUSES),
            "boards": [],
        }
        if not result["available"]:
            result["error"] = f"'{cli_beads.BINARY}' is not installed on the daemon machine"
            return result
        by_root, order = await self._group_by_root(sessions, extra_roots)
        # (lane, session, cwd) for every lane whose head shows a run summary,
        # filled in below in one worker thread after every board is drawn.
        wanted: List[Tuple[dict, str, str]] = []
        # (lane, session) for every drawn lane whose dot is graded: the
        # readings read the transcript, so they are taken in one worker
        # thread as well (claunch-0ephi.22 -- on the loop they were 46% of a
        # 3.5 s stall's samples).
        activity_wanted: List[Tuple[dict, Any]] = []
        for root in order:
            entry: dict = {
                **self.board_head(root),
                "lanes": [], "unassigned": [], "error": None,
            }
            members = by_root[str(root)]
            try:
                rows = await self.issues_or_stale(root)
            except cli_beads.BeadsError as exc:
                entry["error"] = str(exc)
                result["boards"].append(entry)
                continue
            active = [r for r in rows if r.get("status") in ACTIVE_STATUSES]
            names, others = lane_names(members, active)
            by_name = {s.sdef.name: s for s in members}
            # One pass over the listing for every lane (claunch-ziti5).
            index = LaneIndex(rows)
            for name in names + others:
                s = by_name.get(name)
                queue = index.queue(name)
                created = index.created(name)
                category = session_category(s) if s is not None else None
                if (s is not None and s.status() == "exited"
                        and category not in (CATEGORY_PAUSED, CATEGORY_HOLD,
                                             CATEGORY_DELAYED, CATEGORY_FAILED)
                        and not queue and not created):
                    continue
                lane: dict = {
                    "session": name,
                    "known": s is not None,
                    "status": s.status() if s is not None else None,
                    "category": category,
                    "issue": s.sdef.issue if s is not None else None,
                    "cflow": None,
                    # The cards carry an excerpt, not the text: every lane on
                    # this page repeats its issues' descriptions, which made
                    # the response 2.3 MB on this machine's own board.
                    "issues": preview_rows(queue),
                    "created": preview_rows(created),
                    "summary": {**queue_summary(queue),
                                "done": index.done(name)},
                }
                if s is not None and cflow_for is not None:
                    wanted.append((lane, name, s.sdef.cwd or ""))
                # The page's own fold rule (app.js beadsLaneSpent).
                if (fold and "spent" not in opened
                        and category not in (CATEGORY_RUNNING, CATEGORY_PAUSED,
                                             CATEGORY_HOLD, CATEGORY_DELAYED,
                                             CATEGORY_FAILED)):
                    lane.update(folded=True, count=len(queue), issues=[], created=[])
                elif s is not None and activity_for is not None:
                    # Only for a head that is drawn: a folded lane has none.
                    # Read after every board is drawn, in a worker thread.
                    activity_wanted.append((lane, s))
                entry["lanes"].append(lane)
            pool = [r for r in active if not r.get("assignee")]
            pool.sort(key=_queue_rank)
            if fold and "pool" not in opened and len(pool) > QUEUES_POOL_CAP:
                entry["unassigned"] = []
                entry["unassigned_count"] = len(pool)
            else:
                entry["unassigned"] = preview_rows(pool)
            result["boards"].append(entry)
        if activity_wanted and activity_for is not None:
            readings = await asyncio.to_thread(
                _lane_activities, activity_for, [s for _, s in activity_wanted],
            )
            for (lane, _session), reading in zip(activity_wanted, readings):
                if reading is not None:
                    lane.update(reading)
        if wanted and cflow_for is not None:
            found = await asyncio.to_thread(
                _cflow_summaries, cflow_for, [(n, c) for _, n, c in wanted],
            )
            for (lane, _name, _cwd), summary in zip(wanted, found):
                lane["cflow"] = summary
        return result

    async def assign(
        self,
        root: Path,
        issue_id: str,
        session: Optional[str],
        *,
        manager=None,
        force: bool = False,
    ) -> dict:
        """The Queues page's one write: move ``issue_id`` onto ``session``'s
        queue (or off every queue, with ``None``/``""``).

        Exactly ``br update <id> --assignee <session>`` plus a ``QUEUED``/
        ``UNQUEUED`` comment -- what the leader types by hand today. The status
        is never touched: taking an issue up (``in_progress``), asking for a
        landing (``in_review``) and closing stay the assignee's, as the
        workflows' shared block says.

        One refusal, the same rule :func:`adoption` applies at creation: an
        issue that is ``in_progress`` under a session that is RUNNING is not
        moved. That session has a branch with the work on it, and an
        assignment that walked away from it would leave the commit with no
        issue to close against. ``force`` overrides it for the operator who
        knows better; the refusal names the holder so they can decide.
        """
        target = str(session or "").strip()
        self._cache.pop(str(root), None)
        rows = await self.issues(root)
        current = next((r for r in rows if r.get("id") == issue_id), None)
        if current is None:
            raise cli_beads.BeadsError(f"no issue {issue_id!r} on {root}")
        was = str(current.get("assignee") or "").strip()
        if was == target:
            return {"issue": issue_id, "assignee": target, "was": was, "changed": False}
        if (
            was
            and current.get("status") == "in_progress"
            and self._running(manager)(was) is True
            and not force
        ):
            raise AssignRefused(
                f"{issue_id} is in_progress under {was}, which is still running "
                f"-- its branch carries that work. Let {was} finish or hand it "
                "over on the board, or send force to move it anyway"
            )
        await self.br(
            root, ["update", issue_id, "--assignee", target], actor=DASHBOARD_ACTOR
        )
        await self.br(
            root, ["comments", "add", issue_id, assign_note(issue_id, target, was)],
            actor=DASHBOARD_ACTOR,
        )
        return {"issue": issue_id, "assignee": target, "was": was, "changed": True}

    # ---- metadata ------------------------------------------------------- #
    async def set_workspace(
        self, root: Path, issue_id: str, name: Optional[str]
    ) -> dict:
        """Record (or clear) the workspace an issue's session should be created
        in, as YAML front matter on its description.

        The dashboard's second write, and it is a write to the DESCRIPTION
        rather than to a field of its own, because the board has no field of
        its own to give: ``br`` stores what it stores, and a fact this tool
        needs back exactly has to live in the text. :mod:`claude_launcher.beads_meta`
        keeps it separable from the prose, so an issue whose workspace is
        recorded still reads as the spec it was.

        ``name`` must be a REGISTERED workspace (:func:`workspaces.get`) or
        empty to clear it. An unregistered name is refused rather than stored:
        an issue naming a directory nobody registered would send its session
        nowhere, and the failure would surface as a session created in the
        wrong tree — which nothing downstream reports.
        """
        target = str(name or "").strip()
        if target and workspaces.get(target) is None:
            raise cli_beads.BeadsError(
                f"no workspace named {target!r} -- register it with "
                "'claunch workspace add <dir>' first"
            )
        issue = await self.show(root, issue_id)
        was = beads_meta.workspace_of(issue)
        if was == target:
            return {
                "issue": issue_id, "workspace": target, "was": was, "changed": False,
            }
        before = issue.get("description") or ""
        updated = beads_meta.set_key(before, beads_meta.WORKSPACE, target)
        args = ["update", issue_id, "--description", updated]
        # br 0.7 refuses to shorten a description below half its length
        # without --force (a guard against an agent wiping a spec). Clearing
        # the front matter off a short spec trips it, and what goes is only
        # the key this method owns -- beads_meta keeps the prose.
        if len(updated) < len(before):
            args.append("--force")
        self._cache.pop(str(root), None)
        await self.br(root, args, actor=DASHBOARD_ACTOR)
        return {"issue": issue_id, "workspace": target, "was": was, "changed": True}

    # ---- writes another service makes over HTTP (claunch-ol67h) --------- #
    #
    # The four methods below back ``POST /api/beads/{id}/comments|status|
    # labels|deps``. Each one composes the argv ``claunch beads`` composes for
    # the same request and hands it to :meth:`br`, so the board call policy
    # (checked once in :meth:`br`, never in a route) and the ``--actor``
    # audit column are the CLI's own. Nothing here writes the database
    # directly, and a refused verb is refused through this door exactly as it
    # is through the shell.
    #
    # The callers are services such as gds6, which used to fork
    # ``claunch beads`` per write; the route's ``actor`` is therefore the
    # caller's name (``gds6``) when the body names one. Unlike ``create_issue``
    # -- which stamps DASHBOARD_ACTOR on purpose so ``created_by`` does not
    # lift the issue onto a session's rail as its own follow-up -- these are
    # not creations, so the caller's actor is the right audit value.

    async def add_comment(
        self, root: Path, issue_id: str, text: Any, *,
        actor: Optional[str],
    ) -> dict:
        """``comments add <id> <text>`` — append one comment."""
        body = str(text or "").strip()
        if not body:
            raise cli_beads.BeadsError("a comment needs text")
        data = await self.br(
            root, ["comments", "add", issue_id, body], actor=actor)
        return {
            "issue": issue_id, "root": str(root), "text": body,
            "board": data if isinstance(data, (dict, list)) else None,
        }

    async def change_status(
        self, root: Path, issue_id: str, status: Any, *,
        reason: Optional[str] = None, force: bool = False,
        actor: Optional[str],
    ) -> dict:
        """Move ``issue_id`` to ``status`` the way the CLI would.

        ``closed`` is not a ``--status`` value here: ``br update`` refuses
        terminal states and points at ``br close`` (beads_rust#301), so a
        close is composed as ``close <id> [--reason] [--force]`` -- the same
        command a person types. Every other value is ``update <id>
        --status``; :func:`cli_beads.check_statuses` refuses one that is not
        a status before ``br`` runs.
        """
        wanted = str(status or "").strip()
        if not wanted:
            raise cli_beads.BeadsError("a status is required")
        if wanted == "tombstone":
            raise cli_beads.BeadsError(
                "tombstone is what 'br delete' leaves behind, not a status "
                "this route sets")
        if wanted == "closed":
            args = ["close", issue_id]
            if reason:
                args.extend(["--reason", str(reason)])
            if force:
                args.append("--force")
        else:
            args = ["update", issue_id, "--status", wanted]
        data = await self.br(root, args, actor=actor)
        return {
            "issue": issue_id, "root": str(root), "status": wanted,
            "reason": str(reason) if reason else None,
            "board": data if isinstance(data, (dict, list)) else None,
        }

    async def change_labels(
        self, root: Path, issue_id: str, *,
        add: Optional[Sequence[str]] = None,
        remove: Optional[Sequence[str]] = None,
        actor: Optional[str],
    ) -> dict:
        """``update <id> --add-label/--remove-label`` — the two label lists.

        Each list is ONE flag with its values comma-joined. ``bd update``
        declares both as ``strings`` flags, so a comma value and a repeated
        flag mean the same thing to it -- but the remote form of the same
        verb (``RemoteBackend._update`` via ``_flags``) refuses a flag given
        twice while it splits a comma value into the same list. Repeating
        the flag therefore works locally and fails on a remote board with
        "``--add-label`` is given twice"; the comma form is the one both
        doors read alike (claunch-ol67h peer review).
        """
        adds = _label_values(add)
        removes = _label_values(remove)
        if not adds and not removes:
            raise cli_beads.BeadsError(
                "give at least one label to add or remove")
        args = ["update", issue_id]
        if adds:
            args.extend(["--add-label", ",".join(adds)])
        if removes:
            args.extend(["--remove-label", ",".join(removes)])
        data = await self.br(root, args, actor=actor)
        return {
            "issue": issue_id, "root": str(root),
            "added": adds, "removed": removes,
            "board": data if isinstance(data, (dict, list)) else None,
        }

    async def add_dependency(
        self, root: Path, issue_id: str, dep: Any, *,
        dep_type: Optional[str] = None, actor: Optional[str],
    ) -> dict:
        """``dep add <id> <target> --type <kind>`` — ``id`` depends on ``target``.

        ``dep`` may name the edge as ``<type>:<target>`` (the form the route
        documents) or as a bare id with ``dep_type`` beside it; the default
        kind is ``blocks``, ``br dep add``'s own default.
        """
        target = str(dep or "").strip()
        kind = str(dep_type or "").strip()
        head, sep, tail = target.partition(":")
        if sep and not kind and head in _DEPENDENCY_TYPES and tail:
            kind, target = head, tail.strip()
        kind = kind or "blocks"
        if not target:
            raise cli_beads.BeadsError("a dependency needs the target issue id")
        data = await self.br(
            root, ["dep", "add", issue_id, target, "--type", kind],
            actor=actor)
        return {
            "issue": issue_id, "root": str(root), "dep": target,
            "type": kind,
            "board": data if isinstance(data, (dict, list)) else None,
        }

    # ---- creation ------------------------------------------------------- #
    @staticmethod
    def _running(manager) -> Callable[[str], Optional[bool]]:
        """``adoption``'s view of a name: running here / exited here / unknown.

        A manager is optional so the board stays usable without one (tests,
        and any caller that has no session list); with none, every assignee
        reads as unknown, which is the conservative answer -- JOIN rather than
        take something that may still be somebody's.
        """
        def running(name: str) -> Optional[bool]:
            if manager is None:
                return None
            try:
                other = manager.get(name)
            except Exception:
                return None
            return not other.exited

        return running

    async def ensure_issue(
        self, session, *, body: dict, parent: Optional[str], manager=None,
        unsettled: Optional[dict] = None,
    ) -> Optional[dict]:
        """Give a new session its issue: adopt the one the request names, or
        mint one from its task. ``None`` when there is nothing to do -- no task
        and no reference, no board, ``br`` missing, or the feature is off
        (``beads_auto_issue``, or a "no issue" answer on the request --
        :func:`none_mode` -- which is what the creation forms send for both
        shapes of "no issue at all").

        Adopting goes through :func:`adoption`, so which of the two things it
        means is decided from the board rather than assumed: an unheld issue
        is *taken* (``--assignee`` written), one a running session holds is
        only *joined* and the board's assignment is not touched. ``manager`` is
        what makes that distinction possible -- the daemon's session list, used
        to tell a live holder from a dead name.

        A minted issue is written from ``issue_text`` when the request carries
        one -- the creation forms' own box for what the work IS, as opposed to
        the opening task, which is what the session is TOLD. They started as
        the same words and no longer have to be: an operator who wants the
        board to hold the specification and the terminal to hold the first
        instruction writes both. With the box empty it falls back to the task,
        which is what every caller that predates the field still gets.

        A board that cannot be read or written must not cost a session its
        launch: that is ``None``, and when the ``issue`` field named an issue,
        ``unsettled`` (if given) is filled with ``{"issue": id, "why": ...}``
        so the caller can say so. The one refusal is an issue named in the
        ``issue`` field that the board was read and does not hold:
        :class:`IssueNotOnBoard` (claunch-z7b0n, W1 -- a typo must not start
        a session silently without its issue). A reference read out of the
        task or context that is not on the board is logged and is ``None``.
        Returns ``{"issue": id, "created": bool, "mode": ...,
        "held_by": name|None, "from_issue_text": bool, "why": str}`` on
        success, where ``mode`` is one of :data:`MINTED`, :data:`TAKE`,
        :data:`JOIN` (``from_issue_text`` only on a mint).
        """
        cfg = store.daemon_config()
        if none_mode(body):
            return None
        sdef = session.sdef
        task = str(body.get("task") or sdef.task or "")
        context = str(body.get("context") or "")
        written = str(body.get("issue_text") or "").strip()
        explicit = str(body.get("issue") or sdef.issue or "").strip() or None
        refs = ([explicit] if explicit else []) + [
            r for r in issue_refs(task, context) if r != explicit
        ]

        def not_settled(why: str) -> None:
            # An issue named in the ``issue`` field that the board could not
            # be asked about: the session still starts (a board that cannot be
            # written is never a reason to refuse one), and the caller is told
            # which id and why. A reference read out of the task or context
            # prose is not reported -- "Known issue: flaky" would otherwise
            # reach the opening as a named issue (claunch-z7b0n.1).
            if explicit and unsettled is not None:
                unsettled.update({"issue": explicit, "why": why})
            return None

        if not cfg.get("beads_auto_issue", True):
            return not_settled("the daemon's beads_auto_issue is off")
        # Written text is a reason to mint on its own: "no task" no longer
        # means "nothing to write down" now that the two are separate boxes,
        # and a session created with only an issue text must still get its
        # issue.
        if not refs and not task.strip() and not written:
            return None
        if not self.available():
            return not_settled("br is not available to the daemon")
        try:
            root = await self.root_for(sdef.cwd)
        except Exception as exc:  # noqa: BLE001 - reported, never raised
            return not_settled(f"no board could be found for {sdef.cwd}: {exc}")
        if not self.has_board(root):
            return not_settled(f"there is no board at {root}")
        name = sdef.name
        try:
            if refs:
                iid = refs[0]
                rows = await self.issues(root)
                current = next((r for r in rows if r.get("id") == iid), None)
                if current is None and iid == explicit:
                    # The listing is a cache (CACHE_TTL, kept up to
                    # MARKER_MAX_AGE on an unchanged store stamp). It once
                    # lacked an issue made eighteen hours earlier and the
                    # session was refused (claunch-h4w6m, cause unknown), so
                    # a refusal is decided on the issue's own read.
                    found, why = await self._show_missing(root, iid, rows, session=name)
                    if why:
                        return not_settled(why)
                    current = found
                if current is None:
                    log.info("session %r names issue %r that is not on the board", name, iid)
                    # Refused only when the id came in a field that names an
                    # issue and nothing else (body/sdef `issue`: the Board
                    # pick, --issue, spawn's issue, a folded v2 input). A
                    # reference read out of the task or context prose is a
                    # guess -- "Known issue: flaky tests" reads as one -- and
                    # keeps the old answer: logged, and no issue (s88 P1).
                    if iid == explicit:
                        raise IssueNotOnBoard(iid, str(root))
                    return None
                verdict = adoption(
                    current, session=name, running=self._running(manager)
                )
                if verdict["mode"] == TAKE:
                    if current.get("assignee") != name:
                        await self.br(
                            root, ["update", iid, "--assignee", name], actor=name
                        )
                else:
                    # A joiner writes no assignment, but the issue must still
                    # say a second session is on it -- the holder may never
                    # read its terminal, and this comment is what a later
                    # reader of the board sees instead of two silent owners.
                    await self.br(
                        root,
                        ["comments", "add", iid,
                         f"JOINED: session {name} was created on this issue "
                         f"while {verdict['held_by']} holds it; assignee left "
                         "unchanged by the claunch daemon -- settle ownership "
                         "and record it here"],
                        actor=name,
                    )
                return {
                    "issue": iid, "created": False, "mode": verdict["mode"],
                    "held_by": verdict["held_by"], "why": verdict["why"],
                    "issue_row": current,
                }
            # The written text wins over the task when both are there: it is
            # the more deliberate of the two, and the only reason to fill the
            # box at all is that the task's wording is not what belongs on the
            # board.
            goal = written or task
            title = issue_title(goal) or f"session {name}"
            label = "leader" if parent else "user"
            data = await self.br(
                root,
                [
                    "create", title,
                    "--type", "task",
                    "--priority", "2",
                    "--labels", f"{SESSION_LABEL},{label}",
                    "--assignee", name,
                    "--description",
                    compose_description(
                        goal, name=name, parent=parent, text=bool(written),
                        workspace=workspace_for(getattr(session.sdef, "cwd", "")),
                    ),
                ],
                actor=name,
            )
            iid = None
            if isinstance(data, dict):
                iid = data.get("id") or (data.get("issue") or {}).get("id")
            elif isinstance(data, list) and data and isinstance(data[0], dict):
                iid = data[0].get("id")
            if not iid:
                return None
            return {
                "issue": str(iid), "created": True, "mode": MINTED,
                "held_by": None, "from_issue_text": bool(written),
                "why": "minted from the issue text" if written
                       else "minted from the opening task",
            }
        except cli_beads.BeadsError as exc:
            log.warning("beads: could not register an issue for %r: %s", name, exc)
            return not_settled(f"the board could not be read or written: {exc}")

    async def candidates(self, cwd: str, manager=None) -> dict:
        """The issues a creation form may offer for ``cwd``'s board.

        Every issue somebody still means to do, most-urgent first, each
        carrying the answer :func:`adoption` would give if it were picked --
        ``mode`` (would a new session take it, or only join it) and ``held_by``
        -- so the form can *say* "s129 holds this" beside the row instead of
        the user finding out after the session exists. The verdict is computed
        for a session that does not exist yet, so it is asked under a name no
        session has; the only branch that would differ for the real one is the
        "already yours" shortcut, which a new session never hits.
        """
        view = {"available": self.available(), "root": None, "board": None,
                "db": None, "issues": [], "error": None}
        if not view["available"]:
            view["error"] = (
                f"'{cli_beads.BINARY}' is not installed on the daemon machine"
            )
            return view
        try:
            root = await self.root_for(cwd)
        except Exception as exc:  # git missing, odd path
            view["error"] = str(exc)
            return view
        if not self.has_board(root):
            view["error"] = (
                "no board: this directory is in no registered workspace "
                "and in no checkout that already holds one — register it "
                "with 'claunch workspace add <dir>', or in Settings ▸ "
                "Workspaces"
            )
            return view
        view["root"] = str(root)
        head = self.board_head(root)
        view["board"] = head["board"]
        view["db"] = head["db"]
        try:
            rows = await self.issues(root)
        except cli_beads.BeadsError as exc:
            view["error"] = str(exc)
            return view
        running = self._running(manager)
        active_rows = [r for r in rows if r.get("status") in ACTIVE_STATUSES]
        active_rows.sort(
            key=lambda r: (
                _status_rank(r.get("status")),
                int(r.get("priority") or 9),
                -_ts(r.get("updated_at")),
            )
        )
        for raw in active_rows:
            verdict = adoption(raw, session="", running=running)
            view["issues"].append({
                "id": raw.get("id"),
                "title": raw.get("title") or "",
                "status": raw.get("status"),
                "priority": raw.get("priority"),
                "issue_type": raw.get("issue_type"),
                "assignee": raw.get("assignee") or "",
                "mode": verdict["mode"],
                "held_by": verdict["held_by"],
                "why": verdict["why"],
            })
        return view

    async def create_for(
        self, session, *, title: str, description: str = "", priority: int = 2,
    ) -> dict:
        """The detail panel's inline create: an issue a person files for a
        session and assigns to it in the same write (claunch-4g76d).

        Stamped :data:`USER_ACTOR`, never the session: the person filed it,
        and ``created_by == <session>`` would make it the session's own
        follow-up -- drawn as such on the rail, and released or closed by
        :func:`sweep_plan` when the session exits. For the same reason it
        carries no :data:`SESSION_LABEL`, which marks the daemon's own
        placeholder. Status stays ``open`` with the session as assignee: that
        is exactly the listing the worker's queue steps read, and taking it
        up (``in_progress``) remains the assignee's own transition.

        ``description`` is what the person typed under the title; it becomes
        part of the goal section rather than replacing the four-section spec
        the intake reads.
        """
        root = await self.root_for(session.sdef.cwd)
        if not self.has_board(root):
            raise BeadsUnavailable("no board for this session's directory")
        name = session.sdef.name
        desc = compose_user_description(
            title, name=name, details=description,
            workspace=workspace_for(session.sdef.cwd),
        )
        # The assignee last, as every create here writes it: a board that
        # failed halfway should not leave work assigned with no goal in it.
        data = await self.br(
            root,
            [
                "create", title, "--type", "task", "--priority", str(priority),
                "--labels", USER_DIRECT_LABEL, "--description", desc,
                "--assignee", name,
            ],
            actor=USER_ACTOR,
        )
        iid = data.get("id") if isinstance(data, dict) else None
        if not iid and isinstance(data, list) and data:
            iid = data[0].get("id")
        if not iid:
            raise cli_beads.BeadsError("br create answered without an id")
        iid = str(iid)
        # The same marker the Queues tab's drag leaves, so a reader grepping
        # the board for how work reached a queue finds this path too.
        try:
            await self.br(
                root,
                ["comments", "add", iid,
                 f"QUEUED by {USER_ACTOR}: filed from the detail panel and "
                 f"assigned to {name}"],
                actor=USER_ACTOR,
            )
        except cli_beads.BeadsError as exc:
            log.warning("beads: QUEUED comment on %s failed: %s", iid, exc)
        return {"issue": iid, "created": True, "assignee": name,
                "priority": priority, "root": str(root)}

    async def create_issue(self, root: Path, spec: dict) -> dict:
        """File an issue on ``root``'s board from the dashboard's form.

        ``spec`` is what :func:`check_new_issue` answered -- this method does
        no validating of its own, so there is one place the rules live.

        The write is stamped :data:`DASHBOARD_ACTOR` rather than a session:
        an operator filed it, and a ``created_by`` naming a session would put
        the issue on that session's rail as its own follow-up work (see
        :func:`created_of`), which is a different fact.

        The workspace is recorded the way :meth:`set_workspace` records it --
        front matter on the description -- so an issue filed here is
        immediately one the "Start a session" block can open in the right
        directory. It is written in the SAME create as the description
        rather than as a second update, so an issue never exists with its
        directory missing.
        """
        if not self.has_board(root):
            raise BeadsUnavailable(f"no board at {root}")
        description = spec["description"] or compose_board_description(
            spec["title"], workspace=spec["workspace"],
        )
        if spec["workspace"]:
            # An operator-written description gets the block put on it; the
            # template above already carries one, and set_key replacing an
            # identical value writes the same bytes back.
            description = beads_meta.set_key(
                description, beads_meta.WORKSPACE, spec["workspace"],
            )
        args = [
            "create", spec["title"],
            "--type", spec["type"],
            "--priority", str(spec["priority"]),
            "--labels", ",".join(spec["labels"]),
            "--description", description,
        ]
        if spec["status"] != "open":
            args.extend(["--status", spec["status"]])
        if spec["parent"]:
            args.extend(["--parent", spec["parent"]])
        # Last, and on its own: the workflows' create spec puts the assignee
        # after the description for the same reason -- a board that failed
        # halfway should not leave an issue assigned to somebody with no
        # goal written in it.
        if spec["assignee"]:
            args.extend(["--assignee", spec["assignee"]])
        data = await self.br(root, args, actor=DASHBOARD_ACTOR)
        iid = data.get("id") if isinstance(data, dict) else None
        if not iid and isinstance(data, list) and data:
            iid = data[0].get("id")
        if not iid:
            raise cli_beads.BeadsError("br create answered without an id")
        return {
            "issue": str(iid),
            "root": str(root),
            "workspace": spec["workspace"],
            "created": True,
        }

    # ---- ending --------------------------------------------------------- #
    async def active_issues(self, session) -> List[dict]:
        """The issues a wind-down should mention: matched, and still open."""
        view = await self.session_view(session)
        return [i for i in view["issues"] if i.get("status") in ACTIVE_STATUSES]

    async def begin_winddown(self, session: Session, manager,
                             by: Optional[dict] = None) -> bool:
        """Start ending ``session`` the considerate way, if there is a reason.

        True when a wind-down is now running (or already was): the caller
        must not terminate the session itself. False when there is nothing
        to wind down — the feature is off, the board is out of reach, or the
        session holds no active issue — and the caller kills as before.
        """
        cfg = store.daemon_config()
        if not cfg.get("beads_winddown", True):
            return False
        name = session.sdef.name
        if name in self.winddowns:
            return True
        if session.exited or not self.available():
            return False
        try:
            issues = await self.active_issues(session)
        except Exception as exc:
            log.debug("beads: no wind-down for %r: %s", name, exc)
            return False
        if not issues:
            return False
        grace = float(cfg.get("beads_winddown_grace", DEFAULT_GRACE) or 0)
        if grace <= 0:
            return False
        text = compose_winddown(name, issues, grace)
        self.winddowns[name] = {
            "since": _utcnow(),
            "grace": grace,
            "issues": [i["id"] for i in issues],
            "delivered": None,
        }
        # The ending is the asker's from this moment: the kill that closes
        # the wind-down is this request's, however long the turn takes.
        actors.note(session, by)
        task = asyncio.ensure_future(self._winddown(session, manager, text, grace))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    async def _winddown(self, session: Session, manager, text: str, grace: float) -> None:
        name = session.sdef.name
        state = self.winddowns.get(name) or {}
        started = self._clock()
        try:
            try:
                with delivery_wake("notice"):
                    delivered = await asyncio.wait_for(session.deliver(text), grace)
            except (asyncio.TimeoutError, Exception) as exc:
                log.info("beads: wind-down block not delivered to %r: %s", name, exc)
                delivered = False
            state["delivered"] = delivered
            if delivered:
                seen_busy = False
                while not session.exited and self._clock() - started < grace:
                    status = session.status()
                    if status == STATUS_BUSY:
                        seen_busy = True
                    elif status == STATUS_IDLE:
                        if seen_busy:
                            break
                        if self._clock() - started > REACT_WINDOW:
                            break  # it never picked the block up
                    await asyncio.sleep(0.5)
        finally:
            self.winddowns.pop(name, None)
            if not session.exited:
                try:
                    session.kill(force=False)
                    manager.persist()
                except Exception as exc:
                    log.warning("beads: wind-down kill of %r failed: %s", name, exc)

    async def cancel_all(self) -> None:
        """Daemon shutdown: pending wind-downs are dropped, not finished —
        the sessions come back on restart with the same names and work."""
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self.winddowns.clear()

    # ---- exit ----------------------------------------------------------- #
    def session_exited(self, session) -> None:
        """The manager's exit hook: sweep the board for a session that is
        gone. Scheduled, never awaited — the funnel it is called from is
        synchronous and must not wait on a subprocess.

        A *failed* session (claunch-0j6gb.1) is not swept here: its issue
        stays in_progress for the respawn, and the sweep comes through
        ``SessionManager.settle_hooks`` once a person settles the record.
        Neither is a *paused* one (claunch-ijot0): a pause is a stop the
        operator (or the daemon, on a usage limit) means to undo with a
        resume, as a hold is, and the issue stays in_progress for it. Its
        sweep comes the same way, when the pause is filed as a kill or the
        record is archived or removed (:meth:`session_settled`)."""
        if getattr(session, "failed_at", None) or getattr(session, "paused_at", None):
            return
        _schedule_sweep(self, session)

    def session_settled(self, session) -> None:
        """The manager's settle hook: the sweep a failed or paused record
        put off, owed now that a person ended it for good. Unlike
        :meth:`session_exited` it does not read the markers -- an archived
        pause keeps ``paused_at``, and it is still an ending."""
        _schedule_sweep(self, session)

    def sessions_exited(self, sessions) -> None:
        """:meth:`session_exited` for many sessions at once -- the records a
        restart retired. One task reads each board once for all of them
        (:meth:`sweep_many`)."""
        sessions = list(sessions)
        if not sessions:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self.sweep_many(sessions))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def sweep(self, session) -> List[List[str]]:
        """Apply :func:`sweep_plan` to the board; the writes made, for the log."""
        return (await self.sweep_many([session])).get(session.sdef.name, [])

    async def sweep_many(self, sessions) -> Dict[str, List[List[str]]]:
        """:meth:`sweep` for several sessions, reading each board once.

        A restart retires every record it does not relaunch, and each used to
        get a sweep of its own: a fresh ``br list --all`` of the whole board
        (1284 issues, 3.4 MB here) decoded on the event loop, once per record
        -- 6.2 s of loop in the first two minutes after a restart, measured
        by py-spy (claunch-fh8u1).

        Plans made from one listing can depend on each other: a delegate's
        release clears an assignee, and the issue it releases is then an
        unassigned follow-up of its creator -- who, retired in the same
        restart, planned from the listing where the delegate still held it
        and wrote nothing (claunch-aakcb). So each write is mirrored into the
        listing, and the rows it changed are planned again for the *other*
        sessions of the group until a pass changes nothing. The writer is
        left out: its own plan already saw the row, and planning it again
        from the state it wrote would release its own in_progress issue on
        top of returning it to open.

        A session whose sweep ran to the end is stamped ``swept_at``, and
        :attr:`swept_hooks` (the manager's persist) write it down at once; a
        later restart does not sweep the same ending again (claunch-fh8u1.2).
        """
        done_by: Dict[str, List[List[str]]] = {}
        if not self.available():
            return done_by
        stamped = False
        by_root: Dict[str, Tuple[Path, list]] = {}
        for session in sessions:
            try:
                root = await self.root_for(session.sdef.cwd)
            except Exception as exc:
                log.debug("beads: no sweep for %r: %s", session.sdef.name, exc)
                continue
            if root is None or not self.has_board(root):
                _mark_swept(session)  # no board, nothing this ending owes
                stamped = True
                continue
            by_root.setdefault(str(root), (root, []))[1].append(session)
        for root, group in by_root.values():
            try:
                self._cache.pop(str(root), None)
                listed = await self.issues(root)
            except Exception as exc:
                log.debug("beads: no sweep of %s: %s", root, exc)
                continue
            # Copies: the writes are mirrored into these, not into the cache.
            rows = [dict(r) for r in listed]
            by_id = {str(r.get("id") or ""): r for r in rows}
            failed: set = set()
            # Every session of a pass plans from the same rows; the pass's
            # writes are mirrored only once it is over, so nobody reads a row
            # half-way through a pass and is then asked about it again.
            last: Optional[Dict[str, set]] = None  # issue id -> who wrote it
            for _ in range(len(group) + 1):
                writes: List[Tuple[str, List[List[str]]]] = []
                for session in group:
                    name = session.sdef.name
                    if last is None:
                        subset = rows
                    else:
                        subset = [by_id[i] for i, who in last.items() if name not in who]
                        if not subset:
                            continue
                    done, ok = await self._sweep_rows(root, subset, session)
                    done_by.setdefault(name, []).extend(done)
                    if not ok:
                        failed.add(name)
                    writes.append((name, done))
                last = {}
                for name, done in writes:
                    for iid in _mirror(by_id, done):
                        last.setdefault(iid, set()).add(name)
                if not last:
                    break
            for session in group:
                if session.sdef.name not in failed:
                    _mark_swept(session)
                    stamped = True
        if stamped:
            for hook in list(self.swept_hooks):
                try:
                    hook()
                except Exception:  # the sweep itself is done; log and go on
                    log.exception("beads: swept hook %r failed", hook)
        return done_by

    async def _sweep_rows(
        self, root: Path, rows: List[dict], session
    ) -> Tuple[List[List[str]], bool]:
        """Plan and apply one session's sweep over ``rows``: the writes made,
        and whether every planned write went through."""
        name = session.sdef.name
        mine = match(rows, name, issue=session.sdef.issue, task=session.sdef.task)
        plan = sweep_plan(mine, name, exit_code=session.exit_code)
        done: List[List[str]] = []
        for args in plan:
            try:
                await self.br(root, args, actor=name)
                done.append(args)
            except cli_beads.BeadsError as exc:
                log.warning("beads: sweep of %r: %s", name, exc)
        if done:
            log.info("beads: swept %d issue write(s) for exited %r", len(done), name)
        return done, len(done) == len(plan)


def _schedule_sweep(board, session) -> None:
    """Start ``board.sweep(session)`` on the running loop, tracked in
    ``board._tasks``; nothing without a loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(board.sweep(session))
    board._tasks.add(task)
    task.add_done_callback(board._tasks.discard)


def _mirror(by_id: Dict[str, dict], writes: Sequence[List[str]]) -> List[str]:
    """Apply :func:`sweep_plan`'s state writes to listed rows in place; the ids
    whose status or assignee they changed. Comments change neither."""
    changed: List[str] = []
    for args in writes:
        if len(args) < 2 or args[0] not in ("update", "close"):
            continue
        row = by_id.get(args[1])
        if row is None:
            continue
        if args[0] == "close":
            row["status"] = "closed"
        else:
            opts = args[2:]
            for flag, value in zip(opts[::2], opts[1::2]):
                if flag == "--status":
                    row["status"] = value
                elif flag == "--assignee":
                    row["assignee"] = value or None
                elif flag == "--remove-label":
                    row["labels"] = [x for x in (row.get("labels") or []) if x != value]
        changed.append(args[1])
    return changed


def _mark_swept(session) -> None:
    """Stamp the ending's sweep as made (see :meth:`Board.sweep_many`)."""
    session.swept_at = datetime.now(timezone.utc).isoformat(timespec="seconds")


def link_issue(session, issue: str) -> None:
    """Record ``issue`` on the session's definition (persisted with it)."""
    session.sdef = replace(session.sdef, issue=issue)
