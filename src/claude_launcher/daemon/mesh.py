"""Mesh: session-to-session messaging delivered by typing into PTYs.

Sessions are grouped into a *mesh*; each member gets a handle, and messages
sent between members are **injected into the recipient's terminal** by the
daemon (bracketed paste + Enter). Arrival is the wake-up — receivers need no
watcher, no polling and no hooks, which is why the whole doorbell/nudge
apparatus of file-based agent meshes is absent here by design (see
``docs/mesh-design.md``).

Ownership model (federation v2): every mesh has ONE authoritative **primary**
daemon — its creator. The primary owns the member registry, THE message log
(one sequence), the policy engine and invite minting. Other daemons join by
redeeming an invite and hold a **mirror**: a synced copy of roster + log for
reading, terminal delivery for their own local member sessions, and a durable
outbox toward the primary. All member operations from a guest daemon (join /
leave / send — even a DM between two members of the same guest) are requests
forwarded to the primary, which decides, sequences and fans out. Topology is
hub-and-spoke: guests talk only to the primary, so guest-to-guest traffic
routes through it and no loop prevention is needed.

Concurrency: everything runs on the daemon's event loop; one delivery worker
task per mesh scans for undelivered messages, coalesces bursts (``settle``),
waits for the recipient's session to go idle (up to ``busy_hold``), then
injects one fenced YAML block and advances that member's durable cursor.
"""

from __future__ import annotations

import asyncio
import base64
import bisect
import contextlib
import copy
import json
import logging
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union

import yaml

from .. import atomic, digests, projects, prompt_packs
from . import (
    delivery_strategy, loops, mesh_defs, mesh_ops, mesh_policy, mesh_roles,
    paths, peer_client, wire,
)
from . import mesh_strategy
from .mesh_index import MeshIndex
from .mesh_strategy import LinkStrategy, MemberFacts
from .manager import AnySession, ManagerError, SessionManager
from .session import STATUS_IDLE, delivery_wake, session_category

log = logging.getLogger("claunch.daemon.mesh")

_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

#: Who may see a mesh in another daemon's discovery list (daemon-level
#: attach, docs/mesh-design.md "Daemon attach"). ``private`` lists it
#: nowhere; ``public`` answers every relay peer's ``/peer/meshes``;
#: ``invited`` is pushed only to the daemons named in ``Mesh.offers``.
VISIBILITIES = ("private", "public", "invited")

#: The host part of an address that means "this daemon" (``dev@local``).
#: Reserved: a relay name spelled like it would make every address to that
#: daemon read as local.
LOCAL_HOST = "local"

#: Directory suffix `_drop_mesh` renames a deleted mesh to. History is kept
#: on disk deliberately, but such a directory must never be mounted again —
#: `.` is legal in a mesh name, so the suffix has to be matched exactly.
_RETIRED_RE = re.compile(r"\.deleted-\d{8}T\d{6}Z$")

#: Handle leading word -> role. The vocabulary itself lives in
#: :mod:`mesh_roles` and is per-mesh overridable; this module only ever asks
#: a *mesh* to resolve a handle (see ``Mesh.roleset``). The module-level
#: helper below is the last-resort fallback for a member record with no role
#: stored and no mesh in hand.

#: Delivered bodies are clipped at this many characters (the log keeps the
#: full text; ``history`` is the overflow path).
MAX_DELIVERY_BODY = 2000

#: An ack at least this long is worth warning about on a mesh that types acks
#: in: it costs a full delivery and usually carries work meant for a ``say``.
#: 200 sits between the measured median (89) and p90 (335) of ack bodies.
ACK_LONG_CHARS = 200

#: Control characters stripped from message bodies at send time (tab and
#: newline survive; everything else has no business in a terminal injection).
_CTRL_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

#: Message intents that do not invite a reply (interconnect's spec, verbatim):
#: a recipient drains ``fyi``/``ack``/``ping`` without answering — this is how
#: the mesh stops every peer from replying to every utterance. Everything
#: else — ``ask``, the default ``say``, or any custom type — invites reply.
#:
#: ``decide`` sits here for a subtler reason than the others: it *does* demand
#: something of the recipient, but the answer is recorded elsewhere (see
#: :data:`INTENT_TYPES`), so no reply can ever arrive to close the debt. Left
#: reply-expected, :meth:`Mesh.owed` would close it on the member's next
#: unrelated message and report a decision as handled that nobody made.
#: How long a delivered reply-expecting message may go unanswered before its
#: SENDER is told once. One notice, not a series: the ledger below is cleared
#: by anything the recipient says, so a watch that survives this long is one
#: nobody has spoken to at all, and a second telling of that does not make it
#: more true. Four notices at 5/10/15/20 minutes is what this replaced, and
#: one mesh had spent 424 of them on 106 watches by the time it was measured.
RESPONSE_NUDGE_AFTER = 600.0
#: How many delivery receipts a mesh keeps (one per message and recipient).
RECEIPTS_MAX = 4000

#: The cursor tables, as :meth:`MeshManager._persist_cursors` names them, and
#: the one-letter key each takes in the append journal. The journal carries
#: only the entries a write touched, so a delivery appends one short line
#: instead of rewriting the whole snapshot (claunch-ddewf.1). The snapshot
#: file keeps the name and the format it always had: an older daemon reading
#: it sees exactly what it wrote.
CURSOR_JOURNAL = "cursors.journal.jsonl"
#: The whole-snapshot file the journal folds back into.
CURSOR_SNAPSHOT = "cursors.json"
CURSOR_JOURNAL_KEYS = {
    "members": "m",
    "links": "l",
    "receipts": "r",
    "response_watches": "w",
    "dismissed": "d",
    "discarded": "x",
    "stranded_told": "s",
    "link_skips": "k",
    "peer_failed": "p",
}
CURSOR_JOURNAL_TABLES = {key: table for table, key in CURSOR_JOURNAL_KEYS.items()}
#: The attribute a cursor table's values live on. Two of them are named after
#: their file section rather than their attribute (``members`` is
#: ``mesh.cursors``), and the journal follows the caller's name so
#: ``changed={"members": ...}`` reads the way the snapshot does.
CURSOR_TABLE_ATTRS = {"members": "cursors", "links": "link_cursors"}
#: Append lines the journal takes before the snapshot is rewritten and the
#: journal truncated. Each line is one delivery or one send, so this is the
#: longest a restart can have to replay; it is also how long a table a call
#: site forgot to name can drift before the next full write corrects it.
CURSOR_JOURNAL_COMPACT = 256
#: The journal is truncated at this size too, in case the per-line bound is
#: not what grew it (large ``receipts`` / ``response_watches`` entries).
CURSOR_JOURNAL_MAX_BYTES = 1 << 20


def _cursor_jsonable(value: Any) -> Any:
    """One cursor-table entry as JSON the journal can carry and replay."""
    if isinstance(value, (set, frozenset)):
        return sorted(str(v) for v in value)
    if isinstance(value, list):
        return [list(v) if isinstance(v, tuple) else v for v in value]
    return value


def _cursor_journal_entries(raw: str) -> List[dict]:
    """The journal's lines that are whole JSON objects, in file order.

    A line a crash cut in half does not parse, so it is left out here -- along
    with nothing else: the lines after it are still read. That is the contract
    a torn tail gets: its own position is lost, the positions on both sides of
    it survive (claunch-ddewf.1 CHANGES REQUESTED)."""
    entries: List[dict] = []
    for line in raw.splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            entry = json.loads(text)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def _cursor_restore(table: str, value: Any) -> Any:
    """The in-memory type ``_cursor_jsonable`` was given, for a replay."""
    if table in ("members", "links"):
        return int(value)
    if table == "receipts":
        return str(value)
    if table in ("dismissed", "discarded"):
        return {str(v) for v in (value or [])}
    if table == "stranded_told":
        return [str(v) for v in (value or [])]
    if table == "link_skips":
        return sorted([int(a), int(n)] for a, n in (value or []))
    return dict(value or {})


#: How far back the log is searched for the question a reply points at.
_REPLY_LOOKBACK = 5000

#: ``nudge`` belongs here by the rule the workflows that send it state: a
#: chaser is a signal about a request that is already on the record, not a
#: second request. Counted reply-expected it opened a fresh debt on the
#: recipient for every re-ping of one landing request, and improv-worker's
#: landing-nudge step tells a worker to send exactly this type (claunch-5sqtt).
REPLY_OPTIONAL_TYPES = frozenset({"fyi", "ack", "ping", "decide", "nudge"})

#: The known message INTENTS. Other types are still accepted (and count as
#: reply-expected) but draw an advisory — see :func:`type_notice`.
#:
#: ``decide`` means: *a decision is required of you, and you record it
#: somewhere other than this thread.* Stated at the mesh level rather than as
#: a hook for the one system that sends it, because the recipient's obligation
#: is a property of the message, not of who wrote it. What is being decided
#: travels in :data:`REF_KEY`, which the mesh carries and does not interpret.
INTENT_TYPES = frozenset({"say", "ask", "decide"}) | REPLY_OPTIONAL_TYPES

#: Intents that owe the recipient an ACTION while owing no thread reply.
#: ``decide`` is one by its definition above: the decision is recorded where
#: the message points (its :data:`REF_KEY`), not in the thread. This is the
#: distinction ``REPLY_OPTIONAL_TYPES`` alone cannot draw — under the bare fyi
#: note a decide read as "nothing is owed", and routed asks were drained past
#: until they timed out to the next responder group
#: (claunch-ask-decide-needs-reply-zaxct).
ACTION_OPTIONAL_REPLY_TYPES = frozenset({"decide"})

#: An opaque pointer a sender may attach so a reader can follow a message back
#: to whatever it is about. The mesh stores and relays it verbatim: knowing its
#: shape would mean the mesh learning every schema that ever rides on it.
REF_KEY = "ref"
#: ``kind`` of a response watch that waits for a message to be received
#: rather than answered (see ``MeshManager._watch_receipts``).
RECEIPT_WATCH = "receipt"
#: Key under ``ref`` that marks an urgent one-shot send and carries its record.
URGENT_REF_KEY = "urgent"
URGENT_MIN_REASON = 12
URGENT_PER_SENDER = 3
URGENT_SENDER_WINDOW = 3600.0
URGENT_PAIR_GAP = 600.0


def expects_reply(message_type, policy: Optional[dict] = None) -> bool:
    """Whether a message of this ``type`` invites a reply.

    Derived on read, never stored (interconnect's convention) — the on-disk
    message model is unchanged and messages written before ``type`` existed
    still classify correctly.

    With a mesh's ``policy`` the list is that mesh's own (claunch-2ybw3.6):
    its ``reply.optional`` types, plus ``say`` when acknowledgements are
    replaced by the daemon's receipt record
    (:func:`delivery_strategy.no_reply_types`). The default policy lists
    exactly :data:`REPLY_OPTIONAL_TYPES`, so a mesh nobody configured answers
    as the bare call does.
    """
    kind = str(message_type or "say").strip().lower()
    if policy is None:
        return kind not in REPLY_OPTIONAL_TYPES
    return kind not in delivery_strategy.no_reply_types(policy)


def expects_action(message_type) -> bool:
    """Whether a message of this ``type`` owes the recipient an action.

    Separate from :func:`expects_reply` on purpose: a ``decide`` owes an
    action and no reply, an ``ask`` owes both, an ``fyi`` owes neither. The
    delivery block tells the recipient which of the three it received; a
    single boolean could only say "reply or nothing".
    """
    return str(message_type or "say").strip().lower() in ACTION_OPTIONAL_REPLY_TYPES


def type_notice(message_type) -> Optional[str]:
    """Advise when ``type`` is not a known intent (usually a role leaked in).

    Non-blocking: an unrecognized type counts as reply-expected and so
    quietly invites a reply-all the author probably did not intend.
    """
    if str(message_type or "say").strip().lower() in INTENT_TYPES:
        return None
    # Read the roster off INTENT_TYPES rather than typing it again: the old
    # hand-written list had already lost 'ping', and it would have lost
    # 'nudge' too (claunch-5sqtt) — an advisory that names the wrong set
    # sends the reader to a type that is not the one they wanted.
    known = "/".join(sorted(INTENT_TYPES))
    return (
        f"type {message_type!r} is not a known intent ({known}) "
        "— it counts as reply-expected. 'type' is the message INTENT, not your "
        "role or a label; use 'fyi'/'ack' for no-reply status so peers "
        "don't reply-all."
    )


def msg_type_for(msg: dict, handle: str) -> str:
    """The intent ``handle`` experiences: its section's type, else the top one."""
    sec = (msg.get("sections") or {}).get(handle)
    if isinstance(sec, dict) and sec.get("type"):
        return str(sec["type"])
    return str(msg.get("type") or "say")


def _slice_body(shared: str, section_text: Optional[str]) -> str:
    """A recipient's slice: the shared preamble and its own section."""
    return "\n\n".join(p for p in (shared, section_text) if p)


def recipient_body(msg: dict, handle: str) -> str:
    """The text ``handle`` actually receives: for a batch, the shared preamble
    plus its OWN section only — never another member's instructions. The log
    keeps the composite, so anything showing a message back to (or about) one
    recipient must slice it the same way delivery did."""
    if msg.get("sections") is not None:
        sec = (msg.get("sections") or {}).get(handle)
        return _slice_body(
            str(msg.get("shared") or ""),
            sec.get("text") if isinstance(sec, dict) else None,
        )
    return str(msg.get("body") or "")


#: The words :func:`MeshManager.mesh_info` accepts for ``state``. The same
#: partition the roster's filter bar draws, named the same way, because a
#: filter the page applies and a filter the daemon applies must agree about
#: what "current" means.
MEMBER_STATES = (
    "all", "current", "running", "remote", "hold", "delayed",
    "failed", "killed", "paused", "archived", "missing",
)


#: The partitions the roster's ``current`` keeps: alive, unknowable, or asleep
#: in a way a message ends (held, or delayed in the restore queue).
CURRENT_CATEGORIES = ("running", "remote", "hold", "delayed")

#: The roster ``state`` a caller gets when it names none (claunch-cj2th).
#: Ended members are kept for good, and ``member_links`` is every *pair* of
#: the members sent: on the claunch mesh (1559 members, 1350 of them killed or
#: archived) ``all`` was 1,214,461 pairs and 67MB per ``GET /api/mesh``, past
#: the 5s budget of cflow's responder lookup. A caller that needs ended members
#: asks for them (``?state=all``, or one of the ended words).
DEFAULT_MEMBER_STATE = "current"

#: Members per page of ``GET /api/mesh/<name>/members`` (claunch-wj2xp): the
#: default, and the most one request may ask for.
MEMBER_PAGE_DEFAULT = 200
MEMBER_PAGE_MAX = 500

#: The most members one roster page examines. A filter that keeps few of a
#: long roster (``current`` keeps 279 of the claunch mesh's 4,463) would
#: otherwise walk the whole roster to fill one page; past this the page goes
#: out short with a cursor and the reader asks again.
MEMBER_SCAN_MAX = 2000


def member_state_words(state: str) -> Tuple[str, ...]:
    """The words of a roster ``state``: one word, or several joined by commas.

    Several words are a union -- ``running,hold,paused`` keeps a member in any
    of the three -- which is how the roster's filter bar asks for the
    session rail's multi-state selection in one request. Blanks between
    commas are dropped; an empty answer means the state named no word.
    """
    return tuple(w for w in (p.strip() for p in str(state or "").split(",")) if w)


def valid_member_state(state: str) -> bool:
    """Does ``state`` name at least one word, every one of them known?"""
    words = member_state_words(state)
    return bool(words) and all(w in MEMBER_STATES for w in words)


def member_in_state(category: str, state: str) -> bool:
    """Is a member of ``category`` in the roster ``state`` asked for?

    ``remote`` counts as current: another daemon's member has no local record
    and its death is never reported here, so unknown is not dead. Hiding a
    member that is working is the expensive way to be wrong.

    A comma-joined ``state`` keeps the member when any of its words does.
    """
    if "," in state:
        return any(member_in_state(category, w) for w in member_state_words(state))
    if state == "all":
        return True
    if state == "current":
        # A held member is asleep, not gone (claunch-5l35i): a message wakes it.
        # So is a delayed one — a held record the restore queue has not
        # reached yet (claunch-0j6gb.2).
        return category in CURRENT_CATEGORIES
    return category == state


def _age_secs(ts, now: datetime) -> Optional[float]:
    """Seconds since an ISO ``ts``; None if it is missing or unparsable (a
    message from a future/older daemon must not sink the whole report)."""
    try:
        then = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return max(0.0, (now - then).total_seconds())


def _composite_body(shared: str, sections: dict) -> str:
    """The full batch text kept in the log: shared + every @handle section."""
    parts = [shared] if shared else []
    parts += [f"@{h}: {sec['text']}" for h, sec in sections.items()]
    return "\n\n".join(parts)


def _separable_notice(body: str, recipients: List[str]) -> Optional[str]:
    """Nudge toward a BATCH send when one body @-addresses several recipients."""
    if len(recipients) < 2 or not body:
        return None
    tagged = [
        r for r in recipients if re.search(rf"@{re.escape(r)}(?![\w-])", body)
    ]
    if len(tagged) < 2:
        return None
    return (
        f"this one body @-addresses {len(tagged)} recipients "
        f"({', '.join(tagged)}) — that looks like per-recipient content. Send "
        "it as a BATCH (sections={'<handle>': '<their part>'}) so each peer "
        "reads only its own slice plus the shared body."
    )


#: A one-line shared preamble at or under this many characters is a routing
#: header ("read your own section"), not an announcement that stands on its
#: own. Measured over the 197 batch sends in this machine's mesh logs: every
#: preamble that reached a non-sectioned member as its entire message was one
#: line and 91 characters or fewer, and every one-line preamble that did read
#: as a message on its own was 208 characters or more, with a single
#: exception at 72. So the two populations do not separate by length alone
#: below ~200; 120 clears the observed header range with margin and keeps the
#: advisory off the substantive one-liners.
_THIN_PREAMBLE_CHARS = 120


def _preamble_only_notice(
    shared: str, sections: dict, recipients: List[str]
) -> Optional[str]:
    """Warn when a batch's non-sectioned recipients receive a header.

    A section-bearing send still goes to every recipient in ``to``; one with
    no section of its own is delivered the shared preamble alone. That is
    correct when the preamble is a real announcement, and it wakes a terminal
    for nothing when the preamble was written as a heading for the sectioned
    members ("each of you read your own part"). The sender cannot tell the
    two apart from its own screen, which shows the composite — so name who
    receives only this, and how little it is.
    """
    uncovered = [r for r in recipients if r not in sections]
    if not uncovered:
        return None
    text = shared.strip()
    if len(text.splitlines()) > 1 or len(text) > _THIN_PREAMBLE_CHARS:
        return None
    return (
        f"{len(uncovered)} recipient(s) with no section ({', '.join(uncovered)}) "
        f"receive ONLY the {len(text)}-character shared preamble as their whole "
        "message. If that preamble is a heading for the sectioned members "
        "rather than an announcement, they are being woken with no content: "
        "give them a section, drop them from 'to', or put the announcement "
        "itself in the shared body."
    )


#: Audience selectors a sender may put in ``to`` instead of naming handles:
#: selector -> the board status whose assignees it resolves to. Resolved once,
#: at send time, into an explicit handle list — the log records who the
#: message was actually for, and delivery never re-reads the board.
#: ``@in_review`` exists for the leader's baseline notice: its only audience
#: is the sessions that have already put numbers up for landing
#: (claunch-424v4, claunch-no-premature-rebase-lhcz).
AUDIENCE_SELECTORS: Dict[str, str] = {"@in_review": "in_review"}


def broadcast_notice(recipients: List[str]) -> str:
    """The advisory every agent ``'*'`` send carries.

    ``'*'`` reaches every connected member whatever it is doing — including
    sessions whose work already landed and that sit waiting for a person to
    end them — and each of them spends a turn reading it. Measured on
    mesh-0826: of 33 recipients of one leader broadcast whose run position
    could be read, 31 had already finished (claunch-424v4).
    """
    return (
        f"BROADCAST: '*' typed this into {len(recipients)} terminal(s), and "
        "each spends a turn on it whether or not it concerns them — finished "
        "sessions waiting to be ended included. Address the members it is "
        "for: their handles, or an audience selector ("
        + ", ".join(sorted(AUDIENCE_SELECTORS))
        + " = the sessions whose issue is in that board state). Keep '*' for "
        "an announcement every member must act on."
    )


#: The role whose ``'*'`` sends the daemon refuses (claunch-v0h29.2).
WORKER_ROLE = "worker"


def worker_broadcast_refusal(handle: str) -> str:
    """Why a worker's ``'*'`` is refused, and what to send instead.

    A worker's message is for its parent, its reviewer or a peer it shares a
    file with, never every member. Measured on claunch-v0h29: one worker's
    peer-review nudge sent to ``'*'`` was typed into 844 terminals and came
    back as 76 response nudges.
    """
    return (
        f"{handle!r} is a worker, and a worker may not send to '*': it would "
        "be typed into every connected terminal, and each of them spends a "
        "turn on it (claunch-v0h29: one worker '*' reached 844 members and "
        "drew 76 response nudges). Address the members it is for by handle "
        "— your parent, your reviewer, a peer — or an audience selector ("
        + ", ".join(sorted(AUDIENCE_SELECTORS))
        + "). An announcement for the whole mesh goes through your leader."
    )


#: What ``exited`` and ``missing`` mean to a sender, and what to do about
#: each. Split because the two need opposite actions: an exited session is
#: waiting to be respawned, a missing one has had its record cleared and
#: never will be.
_STRANDED_WHAT = {
    "exited": (
        "session {session!r} has exited — nothing is reading that terminal. "
        "The message is QUEUED, not delivered, and stays queued until that "
        "session is respawned"
    ),
    "missing": (
        "session {session!r} is gone from the registry — the message is "
        "queued against a session nothing can bring back"
    ),
}


def stranded_notice(entries: List[dict]) -> Optional[str]:
    """What to tell a sender whose recipients cannot read anything.

    Delivery holds the cursor for an exited member and says nothing (see
    :meth:`MeshManager._deliver_to`) — right for the message, wrong for the
    sender, who is told ``recipients: [bob]`` and goes on typing into a
    terminal that no longer exists. This is the sentence that stops that.

    It deliberately does NOT offer to respawn: reviving a session costs a
    real terminal and a real agent's context, and most stranded messages are
    a report the sender no longer needs. So the hint is paired with the
    condition under which it is worth spending — the judgement stays with
    whoever knows what the message was for.
    """
    if not entries:
        return None
    parts = []
    for e in entries:
        what = _STRANDED_WHAT.get(e.get("state") or "", _STRANDED_WHAT["exited"])
        parts.append(f"{e['handle']}: " + what.format(session=e["session"]))
    revivable = [e for e in entries if e.get("state") == "exited"]
    tail = (
        " Revive it ONLY if this message must actually land: "
        + "; ".join(
            mesh_policy.RESUME_HINT.format(session=e["session"]) for e in revivable
        )
        + ". Otherwise stop sending there — take the work to a live peer, or "
        "spawn a replacement."
        if revivable
        else " Drop the handle from the mesh, or route the work to a live peer."
    )
    return ". ".join(parts) + "." + tail


def _busy_notice(entries: List[dict]) -> str:
    """What to tell a sender whose recipients are too far behind to accept.

    The counterpart of :func:`stranded_notice`, for the opposite problem: a
    stranded recipient has no terminal, a congested one has a terminal with
    more waiting for it than a turn can act on. Both are the same surprise
    from where the sender stands — ``sent`` came back and nothing happened —
    and both are only fixable by saying so at send time.

    Written to be acted on by an agent reading it in its own terminal: what
    did not happen, why, and the ONE thing to do about it. It says "wait"
    rather than "retry", because an agent told to retry retries at once, and
    a burst of retries against a congested member is the flood this gate
    exists to stop.
    """
    who = ", ".join(
        f"{e['handle']} ({e['queued']} waiting, cap {e['inbox_max']})"
        for e in entries
    )
    # Split on whether WAITING is the remedy, not on the reason name: a
    # reason the sender cannot wait out needs its own sentence, and keying
    # the other branch off "everything that is not a delivery hold" put
    # every such reason back into the wait bucket it does not belong in.
    wait = max(
        (
            e.get("retry_after") or 0.0
            for e in entries
            if not e.get("reason")
        ),
        default=0.0,
    )
    actions = []
    if any(e.get("reason") == "delivery_hold" for e in entries):
        actions.append("wait until delivery resumes for held receivers")
    # Named per state because the remedies are not interchangeable, and a
    # respawn costs a real terminal and a real agent's context — the same
    # judgement stranded_notice() leaves with the sender.
    exited = [e["handle"] for e in entries if e.get("reason") == "exited"]
    if exited:
        actions.append(
            "respawn " + ", ".join(exited) + " if the message must land, "
            "or take the work to a live peer"
        )
    missing = [e["handle"] for e in entries if e.get("reason") == "missing"]
    if missing:
        actions.append(
            "route around " + ", ".join(missing)
            + " — nothing can bring those sessions back"
        )
    if wait:
        actions.append(f"wait about {int(wait)}s for other receivers")
    action = "; ".join(actions) or "wait before sending there again"
    # First letter only. ``str.capitalize`` lowercases the rest, which was
    # harmless while every action began with "wait" and destroys a handle's
    # spelling now that one can begin with a member's name.
    action = action[:1].upper() + action[1:]
    return (
        f"NOT DELIVERED to {who}: that terminal has not read what it already "
        f"has, so the mesh is not accepting more for it. {action}, "
        "then re-send. Nothing was queued: this message "
        "does not exist anywhere and will not arrive on its own."
    )


def _normalize_sections(
    sections, recipients: List[str], sender: str
) -> Optional[dict]:
    """Validate/normalize a batch ``sections`` map, or None if absent.

    Every key must be an actual recipient of this send (not the sender, not
    someone left out of ``to``) so a section can never be silently
    undeliverable — interconnect's contract, verbatim.
    """
    if not sections:
        return None
    if not isinstance(sections, dict):
        raise MeshError(
            "sections must be a mapping of handle -> text (or handle -> {text, type})"
        )
    rcpt_set = set(recipients)
    norm: dict = {}
    for h, v in sections.items():
        h = str(h)
        if isinstance(v, str):
            sec = {"text": v}
        elif isinstance(v, dict):
            text = v.get("text")
            if not isinstance(text, str) or not text.strip():
                raise MeshError(f"sections[{h!r}] needs a non-empty 'text'")
            sec = {"text": text}
            if v.get("type"):
                sec["type"] = str(v["type"]).strip().lower()
        else:
            raise MeshError(
                f"sections[{h!r}] must be a string or a {{text, type}} object"
            )
        sec["text"] = _CTRL_RE.sub("", sec["text"]).strip()
        if not sec["text"]:
            raise MeshError(f"sections[{h!r}] needs a non-empty 'text'")
        if h == sender:
            raise MeshError("a section cannot target the sender")
        if h not in rcpt_set:
            raise MeshError(
                f"sections names {h!r}, who is not a recipient of this send — "
                "add them to 'to' (or use '*'), or drop the section"
            )
        norm[h] = sec
    return norm


#: Wait for a message burst to go quiet before delivering (seconds).
DEFAULT_SETTLE = 2.0

#: How long to hold delivery for a busy session before injecting anyway —
#: harnesses like claude queue text typed during a turn, so this is safe; the
#: hold just avoids interleaving with short turns. Seconds.
DEFAULT_BUSY_HOLD = 60.0

#: How long a refusal stays on a member's record, and how many are kept.
#: Long enough for a person who walks back to the dashboard to see that the
#: quiet terminal was quiet because the mesh was turning senders away, short
#: enough that it says "right now" rather than "at some point today".
_REFUSED_WINDOW = 600.0
_REFUSED_KEEP = 40

#: Longest stance the join briefing will paste inline, for the members whose
#: system prompt does not carry one (see :meth:`MeshManager._stance_lines`).
#: Set to fit every PACKAGED stance whole — the leader's is much the longest
#: at ~3.8k, and it is also the one a truncation would hurt most, since a
#: leader that never read its stance is the failure this whole path is about.
#: ``test_every_packaged_stance_fits_the_inline_cap_whole`` is what keeps the
#: two in step when either moves.
#:
#: Still a cap, because ``mesh_roles.MAX_STANCE`` is 8000: a custom
#: vocabulary that writes a novel gets a starting position and the pointer to
#: the rest rather than pushing the roster out of the block it rides in. The
#: re-briefing has a harder budget than the join does and drops back to the
#: pointer instead of trimming anything else (see :func:`rebrief.compose`).
_INLINE_STANCE = 4000

#: How many reachable peers a join briefing names before it names only the
#: ones a member has a reason to address — its parent, its children, leaders
#: and reviewers — and counts the rest (claunch-5x55u). Sessions a human
#: started all reach each other (roots are siblings in the link strategy),
#: so a worker's ``members:`` line grew with the fleet: 83 handles, about
#: 1.5KB, in s404's opening on 2026-10-14, typed again into every re-briefing.
#: Below the cap the whole list is cheap and nothing changes. Only the line
#: is cut; every counted peer stays connected and messageable.
_BRIEFING_NAMED_CAP = 12

#: The roles a trimmed briefing still names: who a member reports to and who
#: audits it. A worker addresses its peers through these, not by scanning the
#: roster.
_BRIEFING_NAMED_ROLES = ("leader", "reviewer")

#: Worker rescan cadence (seconds). A pass over the roster runs on a tick
#: only when something the pass depends on changed since the last one
#: (:meth:`MeshManager._delivery_key`); this is how long an idle mesh waits
#: between two passes anyway, to cover the changes no counter sees -- a held
#: member's respawn, a dead one coming back (claunch-0mgbu).
_POLL = 1.0

#: The interval that bounded rescan above keeps for an idle mesh (seconds):
#: with nothing appended, no roster or session change, and nothing owed, the
#: delivery worker visits the roster this often instead of every tick. On a
#: 4,540-member mesh an idle visit is the whole cost of the worker and its
#: only answer is "nothing to do" (claunch-0mgbu).
_QUIET_PASS = 30.0

#: How often the one park sweeper looks at the parked meshes (seconds). A
#: mesh with no live local member parks its delivery worker instead of
#: waking every :data:`_POLL` (claunch-84jcd): on 2026-12-04 the daemon held
#: 2,865 meshes, 2,449 of them closed parent-child channels, and every loop
#: stall woke all 2,865 workers in the same iteration. The sweeper notices
#: what used to be the parked worker's own poll -- a member's session coming
#: back, a join, an append that did not set the event -- in this time.
_PARK_SWEEP = _POLL

#: A delivery pass at least this slow is logged with its segment breakdown
#: (claunch-0ephi.23). The stalls this exists for are seconds long, while a
#: full visit of the 4,540-member ``claunch`` roster is tens of milliseconds,
#: so one line per such pass stays quiet and still catches what a stall is
#: made of. The line carries the pass's input sizes and the time this
#: instrumentation itself took (``own``), so a pass the instrumentation
#: slowed cannot be read as the work it was measuring.
_SLOW_PASS_MS = 100.0


class _PassCost:
    """What one delivery pass spent, by segment (claunch-0ephi.23).

    The stall this answers was never tied to one function: two multi-second
    freezes had ``_deliver_to`` in one of five and one of two sampled frames,
    and the rest of each freeze was somewhere else on the same thread. So a
    pass is measured whole and cut into the pieces a reader can act on --
    the candidate set, the recipient filter, each member's visit (and inside
    it the log scan, the delivery gates, the typing, the writes) -- and a
    pass that is slow is logged with the input sizes it was looking at.

    Built only for a pass that is not skipped, and handed to
    :meth:`MeshManager._deliver_to` so the segments inside a member's visit
    land in the same record. The sub-segments of a visit are parts of
    ``deliver_ms``; ``own_ms`` is the pass time outside every measured
    segment -- loop bookkeeping and the clock reads this class makes -- so
    the instrumentation's own cost is visible instead of being read as the
    work it was measuring.
    """

    __slots__ = (
        "started", "key_ms", "filter_ms", "deliver_ms", "pending_ms",
        "gate_ms", "type_ms", "append_ms", "stranded_ms", "members",
        "entries", "provisional", "local", "candidates", "recipients",
        "slowest", "slowest_ms",
    )

    def __init__(self, *, members: int, entries: int, provisional: int) -> None:
        self.started = time.monotonic()
        self.key_ms = 0.0
        self.filter_ms = 0.0
        self.deliver_ms = 0.0
        self.pending_ms = 0.0   # part of deliver_ms: the member's log scan
        self.gate_ms = 0.0      # part of deliver_ms: hold/window/idle/pacing
        self.type_ms = 0.0      # part of deliver_ms: format + session.deliver
        self.append_ms = 0.0    # part of deliver_ms: receipts, cursors, reports
        self.stranded_ms = 0.0  # part of deliver_ms: the gone-member branch
        self.members = members
        self.entries = entries
        self.provisional = provisional
        self.local = 0
        self.candidates = 0
        self.recipients = 0
        self.slowest = ""
        self.slowest_ms = 0.0

    def own_ms(self, elapsed_ms: float) -> float:
        """The pass time outside ``key``/``filter``/``deliver``.

        The visit sub-segments are not subtracted: they are inside
        ``deliver_ms``, and taking them off again would count them twice.
        """
        return elapsed_ms - self.key_ms - self.filter_ms - self.deliver_ms


#: Peer flush retry backoff after a failure (seconds, doubling to the cap).
_PEER_BACKOFF_BASE = 5.0
_PEER_BACKOFF_MAX = 60.0

#: How long the authority keeps a peer's backlog for it (seconds). A peer
#: that has been unreachable this long has its backlog written off: the
#: messages addressed to the members it hosts are marked failed, their
#: senders are told once, and the peer's fanout position jumps to the log end
#: so a later reconnect does not replay the whole tail (claunch-n10kx — two
#: daemons that were never registered on the relay sat 41,316 messages
#: behind, of which 30 were addressed to anyone they host).
PEER_GIVEUP_SECS = 1800.0

#: Upper bounds for one authority → peer ``/peer/mesh/sync``. The tail is
#: sent in batches of at most this many messages / encoded bytes; the flush
#: loops until the peer is caught up. Without the cap a reconnect sent the
#: whole backlog in one request (17 MB for one peer) against the relay's
#: 30 s request timeout.
SYNC_BATCH_MAX = 500
SYNC_BATCH_BYTES = 2_000_000


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _natural_name(name: str) -> tuple:
    """Sort key that reads digit runs as numbers, so ``s9`` precedes ``s10``.

    Session names are auto-generated with a counter, so a plain string sort
    files the tenth session between the first and the second — which is how
    the rail's shadow rows read once a fleet passes nine. Same key shape as
    ``wizard._natural`` (a type tag first, so a digit run never meets a
    letter run in one comparison).
    """
    return tuple(
        (1, int(part), "") if part.isdigit() else (0, 0, part)
        for part in re.split(r"(\d+)", name) if part
    )


def shadow_rows(snapshot: tuple) -> List[dict]:
    """The shadow list assembled from :meth:`MeshManager.shadow_snapshot`.

    Pure: it reads no manager, no mesh and no roster, so it runs on a worker
    thread while the loop keeps serving (claunch-dcdhi). ``snapshot`` is
    ``(machine, meshes)`` as :meth:`MeshManager.shadow_snapshot` builds it.

    ``_is_local`` is spelled out here over the captured values: a primary
    row is ours when it carries our relay name; on a mirror, a row with no
    machine or with ours. A member that is not ours is a shadow of the
    daemon it names (or of the mesh's authority when its row names none).
    """
    machine, meshes = snapshot
    rows: Dict[Tuple[str, str], dict] = {}
    for (wire, origin, project, mesh_me, authority, links, members) in meshes:
        # Mesh.name and Mesh.primary as the loop read them: each is cheap
        # once and not 2,300 times (claunch-dcdhi).
        name = f"{wire}@{origin}" if origin else wire
        primary = "" if not authority or authority == mesh_me else authority
        me = machine or mesh_me
        # Handles in order, as the roster read used to walk them: two rows
        # that answer for one session land in the ``meshes`` list in that
        # order. The sort is cheap here and used to sit on the loop.
        for handle, session, member_machine, role, subroles in sorted(members):
            if primary:
                local = bool(me) and member_machine == me
            else:
                local = member_machine in ("", me)
            if local or not session:
                continue
            host = member_machine or authority
            row = rows.setdefault(
                (host, session),
                {"machine": host, "session": session, "meshes": []},
            )
            row["meshes"].append({
                "mesh": name,
                "wire": wire,
                "project": project,
                "handle": handle,
                "role": role,
                "roles": [role, *subroles],
                "linked": host in links,
            })
    return [
        rows[k]
        for k in sorted(rows, key=lambda k: (k[0], _natural_name(k[1])))
    ]


#: The role that leads a mesh, and the subrole every leader holds with it
#: (claunch-lhgfx): a leader is always one who may merge.
LEADER_ROLE = "leader"
LEADER_IMPLIES = "merger"


def infer_role(handle: str) -> str:
    """The role a handle self-selects under the PACKAGED vocabulary.

    Only for a member record that reaches us with no role at all (very old
    state, a hand-edited ``mesh.json``). Everything on the join path resolves
    through the mesh's own set instead — see ``MeshManager._resolve_role`` —
    because that is the one a mesh may have overridden.
    """
    return mesh_roles.resolve().infer(handle)


class MeshError(Exception):
    """Raised for unknown meshes/members and invalid mesh operations."""


class MeshConflict(MeshError):
    """Raised when a mesh or handle already exists (HTTP 409)."""


class PolicyConflict(MeshConflict):
    """Raised when a policy write names the block it expects to replace
    (``expect``) and the mesh no longer holds that block (claunch-trh9f.6.2).
    Nothing was written; ``current`` is the block the mesh holds now."""

    def __init__(self, message: str, current: dict):
        super().__init__(message)
        self.current = current


#: The shape of a session name: ``s`` and a digit (``s7111``, and what is
#: derived from one -- ``s6709-qf1``, ``s7110-rev``). A handle of that shape
#: on a *different* session reads as that other session wherever a handle and
#: a session name share a field (claunch-ef6m4: handle ``s7111`` was session
#: ``s7104`` while session ``s7111`` was handle ``s7110-rev``). A word that
#: merely starts with ``s`` (``specialist``, ``sync-integrator``) is a role
#: name, not a session name, and stays legal.
#: DEPRECATED (claunch-exo1o): no entry point takes a handle any more, so a new
#: member's handle is its session name and this rule only guards in-process
#: callers of ``MeshManager.join(handle=...)``.
SESSION_LIKE_HANDLE_RE = re.compile(r"^[sS][0-9]")


def handle_problem(handle: str, session: str = "") -> str:
    """Why ``handle`` cannot be a mesh handle for ``session``, or "".

    DEPRECATED (claunch-exo1o): the mesh handle is the session name. No
    entry point (CLI, MCP, web UI, HTTP API) forwards a requested handle;
    this stays for ``check_handle`` and members recorded before the change.

    The text is what an agent reads when its join or spawn is refused, so it
    says what is wrong and what to send instead -- the caller retries from it
    without having to look anything up.
    """
    if not _NAME_RE.match(handle):
        return (
            f"invalid handle {handle!r}: use letters, digits, '.', '_' or '-'"
        )
    if SESSION_LIKE_HANDLE_RE.match(handle) and handle != session:
        own = f" ({session!r})" if session else ""
        return (
            f"invalid handle {handle!r}: a handle may not look like a session "
            f"name ('s' followed by a digit) unless it is the session's own "
            f"name{own} -- it would be read as that other session. Retry with "
            f"a handle that starts with the role or topic, e.g. "
            f"'reviewer-<your session>', 'worker-<topic>', 'qa-1', or omit "
            f"the handle to use the session name"
        )
    return ""


def legacy_handle_role(
    requested: str, session: str, role: str = "", roleset=None,
) -> str:
    """The role to join with when a caller still sends a ``handle``.

    DEPRECATED (claunch-exo1o): a mesh handle is no longer an input. Every
    entry point -- HTTP API, MCP tools, CLI, wizard, web UI, peer endpoints --
    joins a session under its own session name and drops the handle it was
    given. A caller following old guidance (``handle: reviewer-<me>`` with no
    ``role``) used to get its role from the handle's leading word; this keeps
    that one effect so such a caller does not silently land in the free role,
    and nothing else of the handle survives. An explicit ``role`` always wins;
    a handle whose leading word names no role contributes nothing.
    """
    role = str(role or "").strip()
    requested = str(requested or "").strip()
    if role or not requested or requested == session:
        return role
    rs = roleset if roleset is not None else mesh_roles.resolve()
    role = rs.canonical(mesh_roles._leading_word(requested)) or ""
    # Never leader from a handle's spelling (mesh_roles.RoleSet.infer).
    return "" if role == mesh_roles.LEADER_ROLE else role


def check_handle(handle: str, session: str = "") -> str:
    """``handle or session``, stripped, or :class:`MeshError` with why not.

    DEPRECATED (claunch-exo1o): ``handle`` other than the session name only
    reaches here from in-process callers (tests, and records written before
    the handle input was removed). Entry points pass ``""`` so the handle is
    the session name; do not add a caller that forwards a requested handle.
    """
    handle = (handle or session).strip()
    problem = handle_problem(handle, session)
    if problem:
        raise MeshError(problem)
    return handle


class MeshBusy(MeshError):
    """Every recipient of a send is too far behind to accept it (HTTP 429).

    Backpressure, and the one refusal in this module that is not about the
    message being wrong. The mesh has no way to make a terminal read faster,
    so the only honest thing it can do when a member's backlog is already
    deeper than a turn can act on is stop taking more and say so — to the
    SENDER, synchronously, while it is still standing there and can decide
    what to do instead. A queue that only ever grows would have accepted the
    same message and told the sender ``sent``.

    ``entries`` is one ``{handle, queued, inbox_max, retry_after, remote}``
    per refused recipient (see
    :meth:`MeshManager.congested_recipients`), so a caller can mark the row
    rather than parse the sentence; ``retry_after`` is the soonest of them,
    in seconds, and is advisory — nothing enforces the wait.
    """

    def __init__(self, message: str, entries: List[dict], retry_after: float):
        super().__init__(message)
        self.entries = entries
        self.retry_after = retry_after


class PeerUnreachable(MeshError):
    """A peer call failed at the *transport* level (relay down, bridge broken).

    Distinct from an application-level rejection: an unreachable primary means
    a send may be queued durably, while a rejection (bad handle, bad token)
    must surface immediately and never queue.

    ``status`` is the HTTP status when the peer did answer, but with a body
    that is not JSON — an older daemon's plain 404 for a route it does not
    have yet — and None for every failure below HTTP.
    """

    def __init__(self, message: str = "", *, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class _Roster(dict):
    """A dict that counts its own changes in one process-wide epoch.

    Used for :attr:`Mesh.members` and :attr:`MeshManager._meshes`, together
    with :attr:`Member.session`: every change that can move a session from
    one roster row to another bumps :attr:`epoch`, so
    :meth:`MeshManager.meshes_for_session` rebuilds its session index only
    when one happened (claunch-rdhhq). Reads are plain dict reads.

    The epoch is shared by every roster in the process (several managers in
    one test process included): a change anywhere invalidates every index,
    which costs a rebuild and never a stale answer.
    """

    epoch: int = 0

    @classmethod
    def bump(cls) -> None:
        cls.epoch += 1

    def __setitem__(self, key, value) -> None:
        super().__setitem__(key, value)
        _Roster.epoch += 1

    def __delitem__(self, key) -> None:
        super().__delitem__(key)
        _Roster.epoch += 1

    def pop(self, *args):
        _Roster.epoch += 1
        return super().pop(*args)

    def popitem(self):
        _Roster.epoch += 1
        return super().popitem()

    def clear(self) -> None:
        _Roster.epoch += 1
        super().clear()

    def update(self, *args, **kwargs) -> None:
        _Roster.epoch += 1
        super().update(*args, **kwargs)

    def setdefault(self, key, default=None):
        _Roster.epoch += 1
        return super().setdefault(key, default)

    def __ior__(self, other):
        _Roster.epoch += 1
        return super().__ior__(other)


class _ShadowRev:
    """A process-wide count of the roster changes ``_Roster.epoch`` misses.

    ``/api/shadows`` builds its rows from every roster row's roles, each
    mesh's link keys, its project and its peer rank. The roster epoch counts
    dict membership and :attr:`Member.session` only: a member's roles are
    assigned straight onto the attribute (:meth:`MeshManager.set_member_roles`),
    link maps and peer lists are plain containers edited in place, and
    ``project``/``origin``/``me`` are plain attributes — so rows cached under
    the epoch alone would answer a stale role or link (claunch-dcdhi.1).
    Every one of those writes bumps :attr:`rev`, and the rows are keyed by
    ``(epoch, rev)`` (:meth:`MeshManager.shadow_version`).

    Like the epoch it is shared by every manager in the process: a change
    anywhere costs one rebuild and never a stale answer.
    """

    rev: int = 0

    @classmethod
    def bump(cls) -> None:
        cls.rev += 1


class _LinkMap(dict):
    """``Mesh.links``: a mutation bumps :class:`_ShadowRev`.

    A shadow row says whether this daemon holds a live link to a machine, so
    adding or dropping one has to invalidate the cached rows. Flipping the
    per-link ``enabled`` flag changes ``Mesh.linked`` without touching the
    key set, and the cut path (:meth:`MeshManager._mark_edge`) bumps
    :class:`_ShadowRev` for it.
    """

    def __setitem__(self, key, value) -> None:
        super().__setitem__(key, value)
        _ShadowRev.bump()

    def __delitem__(self, key) -> None:
        super().__delitem__(key)
        _ShadowRev.bump()

    def pop(self, *args):
        out = super().pop(*args)
        _ShadowRev.bump()
        return out

    def popitem(self):
        out = super().popitem()
        _ShadowRev.bump()
        return out

    def clear(self) -> None:
        super().clear()
        _ShadowRev.bump()

    def update(self, *args, **kwargs) -> None:
        super().update(*args, **kwargs)
        _ShadowRev.bump()

    def setdefault(self, key, default=None):
        out = super().setdefault(key, default)
        _ShadowRev.bump()
        return out

    def __ior__(self, other):
        out = super().__ior__(other)
        _ShadowRev.bump()
        return out


class _Peers(list):
    """``Mesh.peers``: an in-place edit bumps :class:`_ShadowRev`.

    ``peers[0]`` is the authority the shadow rows rank against, so a
    handover or a join that edits the list in place has to invalidate them.
    """

    def _bump(self) -> None:
        _ShadowRev.bump()

    def append(self, item) -> None:
        super().append(item)
        self._bump()

    def insert(self, index, item) -> None:
        super().insert(index, item)
        self._bump()

    def remove(self, item) -> None:
        super().remove(item)
        self._bump()

    def pop(self, *args):
        out = super().pop(*args)
        self._bump()
        return out

    def extend(self, items) -> None:
        super().extend(items)
        self._bump()

    def __setitem__(self, key, value) -> None:
        super().__setitem__(key, value)
        self._bump()

    def __delitem__(self, key) -> None:
        super().__delitem__(key)
        self._bump()

    def __iadd__(self, other):
        out = super().__iadd__(other)
        self._bump()
        return out

    def clear(self) -> None:
        super().clear()
        self._bump()

    def sort(self, *args, **kwargs) -> None:
        super().sort(*args, **kwargs)
        self._bump()

    def reverse(self) -> None:
        super().reverse()
        self._bump()


class Member:
    @property
    def session(self) -> str:
        return self._session

    @session.setter
    def session(self, value: str) -> None:
        # The session index keys rows by this value (claunch-rdhhq).
        self._session = value
        _Roster.bump()

    @property
    def role(self) -> str:
        return self._role

    @role.setter
    def role(self, value: str) -> None:
        # The shadow rows carry the role, and set_member_roles assigns it
        # straight onto the member: the roster epoch does not see this write
        # (claunch-dcdhi.1).
        if getattr(self, "_role", None) != value:
            _ShadowRev.bump()
        self._role = value

    @property
    def subroles(self) -> List[str]:
        return self._subroles

    @subroles.setter
    def subroles(self, value) -> None:
        value = list(value)
        if list(getattr(self, "_subroles", ())) != value:
            _ShadowRev.bump()
        self._subroles = value

    @property
    def machine(self) -> str:
        return self._machine

    @machine.setter
    def machine(self, value: str) -> None:
        # Which daemon hosts the row is part of every shadow row, and
        # federation stamps it onto a live member.
        if getattr(self, "_machine", None) != value:
            _ShadowRev.bump()
        self._machine = value

    def __init__(
        self,
        handle: str,
        session: str,
        *,
        machine: str = "",
        role: str = "",
        subroles: Optional[Sequence[str]] = None,
        joined_at: str = "",
        wired: bool = False,
        auto_subroles: Optional[Dict[str, str]] = None,
        declined: Optional[Sequence[str]] = None,
    ) -> None:
        # DEPRECATED (claunch-exo1o): a member's handle is its session name
        # for every new join. ``handle`` is kept as a separate field only so
        # members recorded before the change (handle != session) keep their
        # address; do not give it a value other than ``session`` in new code.
        self.handle = handle
        self.session = session
        self.machine = machine  # "" = this daemon; set by federation later
        self.role = role or infer_role(handle)
        #: Further roles this member HOLDS besides :attr:`role`, in the order
        #: they were given. The primary role stays the one thing a member IS —
        #: its stance, its briefing, the label the roster prints first — while
        #: a subrole is a role it also answers for: every lookup that asks
        #: "who holds role X" (a delegated decision's candidates, a workflow's
        #: ``filter_roles``, the policy engine's watchers and polled roles,
        #: an exclusive role's live holder, an auto-link rule) reads
        #: :attr:`roles`, which is the primary followed by these. Resolved at
        #: join through the mesh's vocabulary exactly like the primary and
        #: stored as plain names; a role-set upload never rewrites them.
        self.subroles: List[str] = _dedupe_roles(subroles or (), skip=self.role)
        self.joined_at = joined_at or utcnow()
        #: This member's edges were decided by its join (see
        #: ``MeshManager._wire_member``), so a pair with no recorded edge is
        #: CLOSED for it — where for everyone else an unrecorded pair is open.
        #:
        #: That inversion has to be per member rather than per mesh, and this
        #: flag is the whole reason why: a mesh that predates the wiring keeps
        #: the complete graph it has always had, and nothing migrates. A member
        #: arriving from an older daemon has no flag in its roster entry and
        #: reads as False here, which is the same answer.
        self.wired = bool(wired)
        #: Subroles the daemon granted on its own, each with the reason it
        #: gave (:meth:`MeshManager.grant_auto_subrole`) — what the roster
        #: and the role editor show beside the name, so a role nobody typed
        #: is never silent. Only names still in :attr:`subroles` are kept.
        self.auto_subroles: Dict[str, str] = {
            str(k): str(v) for k, v in (auto_subroles or {}).items()
            if str(k) in self.subroles
        }
        # A leader's merger is the leader rule's (claunch-lhgfx), held for as
        # long as it leads and not a person's to take back; a daemon grant
        # recorded before that was known (claunch-lc2n3) is not shown as one.
        if self.role == LEADER_ROLE:
            self.auto_subroles.pop(LEADER_IMPLIES, None)
        #: Subroles a person removed and the daemon must not grant again on
        #: its own. Adding the role back by hand clears it.
        self.declined: List[str] = _dedupe_roles(declined or ())

    @property
    def local(self) -> bool:
        return not self.machine

    @property
    def roles(self) -> List[str]:
        """Every role this member holds: the primary first, then its subroles.

        The one list a role lookup should read. Comparing ``member.role`` alone
        asks "what is this member", which is the right question for its stance
        and nothing else; "does it hold role X" is ``X in member.roles``.
        """
        return [self.role, *self.subroles]

    def holds(self, role: str) -> bool:
        return str(role or "").strip().lower() in self.roles

    def role_label(self) -> str:
        """``leader+reviewer`` — the roster's one-word spelling of the set."""
        return "+".join(self.roles)

    def to_dict(self) -> dict:
        return {
            "handle": self.handle,
            "session": self.session,
            "machine": self.machine,
            "role": self.role,
            "subroles": list(self.subroles),
            # Derived, and published so every reader of a roster row — the
            # cflow pool, a mirror, the CLI — asks "holds X?" against one
            # list instead of re-deriving it. `from_dict` ignores it.
            "roles": self.roles,
            "joined_at": self.joined_at,
            "wired": self.wired,
            "auto_subroles": dict(self.auto_subroles),
            "declined": list(self.declined),
        }

    @classmethod
    def from_dict(cls, doc: dict) -> "Member":
        return cls(
            str(doc["handle"]),
            str(doc.get("session") or ""),
            machine=str(doc.get("machine") or ""),
            role=str(doc.get("role") or ""),
            # A record written by a daemon that predates subroles carries no
            # key, and reads as a member of its primary role alone.
            subroles=_read_subroles(doc.get("subroles")),
            joined_at=str(doc.get("joined_at") or ""),
            wired=bool(doc.get("wired")),
            auto_subroles=(
                doc.get("auto_subroles")
                if isinstance(doc.get("auto_subroles"), dict) else None
            ),
            declined=_read_subroles(doc.get("declined")),
        )


def _read_subroles(raw) -> List[str]:
    """A ``subroles`` value as it arrives in a document or a request body.

    A list of names is the shape; a comma-separated string is accepted from
    a hand-typed body. Anything else reads as no subroles rather than as an
    error, because this runs on records that crossed a federation link from
    a daemon whose schema this build may not know.
    """
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, (list, tuple)):
        return []
    return [str(r).strip().lower() for r in raw if str(r or "").strip()]


def _dedupe_roles(names: Sequence[str], *, skip: str = "") -> List[str]:
    """Order-preserving unique lower-cased names, without ``skip``."""
    out: List[str] = []
    for name in names:
        name = str(name or "").strip().lower()
        if name and name != skip and name not in out:
            out.append(name)
    return out


class _LogIndex:
    """Who each log entry is addressed to and who sent it, by log position.

    ``pending`` and ``owed_all`` used to walk the log member by member, and
    almost every entry they visited was addressed to someone else: on
    mesh-0826 (382 members, 29697 messages) one pass over every member read
    4.3 million entries to find the few thousand that concerned anyone, 4.1s
    of event loop per full roster (measured 2026-09-24). This keeps the
    positions that can concern a handle -- sent to it by name, or to ``"*"``
    -- so those walks visit only them.

    It indexes the ADDRESS, never the answer: whether an entry reaches a
    member still goes through :meth:`Mesh.addressed_to`, so the member graph
    stays current exactly as before. The log is append-only and its entries
    are never re-addressed, so the index only ever extends; a log that was
    replaced or shortened (a reload, a test) is noticed by its identity and
    its last entry, and rebuilt.
    """

    __slots__ = ("log", "size", "last", "to", "everyone", "last_from")

    def __init__(self) -> None:
        self.log: Optional[list] = None
        self.size = 0
        self.last: Optional[dict] = None
        #: handle -> ascending positions naming it in ``to``.
        self.to: Dict[str, List[int]] = {}
        #: ascending positions addressed to ``"*"``.
        self.everyone: List[int] = []
        #: handle -> the last position it sent.
        self.last_from: Dict[str, int] = {}

    def sync(self, log: list) -> None:
        n = len(log)
        if (
            log is not self.log
            or n < self.size
            or (self.size and log[self.size - 1] is not self.last)
        ):
            self.__init__()
            self.log = log
        for k in range(self.size, n):
            m = log[k]
            sender = m.get("from")
            if isinstance(sender, str):
                self.last_from[sender] = k
            to = m.get("to")
            if to == "*":
                self.everyone.append(k)
            elif isinstance(to, list):
                for h in {h for h in to if isinstance(h, str)}:
                    self.to.setdefault(h, []).append(k)
            elif isinstance(to, str):
                self.to.setdefault(to, []).append(k)
        self.size = n
        self.last = log[n - 1] if n else None

    def candidates(self, handle: str, lo: int) -> List[int]:
        """Ascending positions ``>= lo`` that may be addressed to ``handle``."""
        mine = self.to.get(handle) or []
        a = mine[bisect.bisect_left(mine, lo):]
        b = self.everyone[bisect.bisect_left(self.everyone, lo):]
        if not b:
            return a
        if not a:
            return b
        return sorted(a + b)


class Mesh:
    """One mesh: membership, its message log, and per-member delivery state."""

    @property
    def name(self) -> str:
        """The local key: the bare name for a mesh this daemon created (the
        ``@local`` that may be left off), ``name@origin`` for one created
        elsewhere — so a local ``dev`` and ``dev@pca`` can both live here.
        See docs/mesh-design.md "Mesh addresses"."""
        return f"{self.wire_name}@{self.origin}" if self.origin else self.wire_name

    @property
    def members(self) -> Dict[str, Member]:
        """handle -> :class:`Member`. A :class:`_Roster`: assigning a new
        dict copies it into one, so every change bumps the roster epoch."""
        return self._members

    @members.setter
    def members(self, value) -> None:
        self._members = _Roster(value)
        _Roster.bump()

    @property
    def project(self) -> str:
        return self._project

    @project.setter
    def project(self, value: str) -> None:
        # The shadow rows carry the project the mesh is filed under.
        if getattr(self, "_project", None) != value:
            _ShadowRev.bump()
        self._project = value

    @property
    def origin(self) -> str:
        return self._origin

    @origin.setter
    def origin(self, value: str) -> None:
        # ``name@origin`` is how a shadow row spells the mesh.
        if getattr(self, "_origin", None) != value:
            _ShadowRev.bump()
        self._origin = value

    @property
    def me(self) -> str:
        return self._me

    @me.setter
    def me(self, value: str) -> None:
        # Whether a row is ours depends on this daemon's relay name.
        if getattr(self, "_me", None) != value:
            _ShadowRev.bump()
        self._me = value

    @property
    def peers(self) -> List[str]:
        return self._peers

    @peers.setter
    def peers(self, value) -> None:
        # ``peers[0]`` is the authority the rows rank against; the list is
        # edited in place elsewhere, so it is a :class:`_Peers`.
        fresh = _Peers(value)
        if list(getattr(self, "_peers", ())) != list(fresh):
            _ShadowRev.bump()
        self._peers = fresh

    @property
    def links(self) -> Dict[str, dict]:
        return self._links

    @links.setter
    def links(self, value) -> None:
        fresh = _LinkMap(value or {})
        if set(getattr(self, "_links", ())) != set(fresh):
            _ShadowRev.bump()
        self._links = fresh

    def __init__(
        self, name: str, *, created_at: str = "", me: str = "", project: str = "",
        origin: str = "",
    ) -> None:
        #: The mesh's name as every daemon knows it — what peer calls carry.
        self.wire_name = name
        #: The daemon that created the mesh (its relay name), "" when that is
        #: this daemon. Fixed for the mesh's life: authority may move (phase
        #: 7) but the address ``wire_name@origin`` does not.
        self.origin: str = origin
        self.created_at = created_at or utcnow()
        #: The project this mesh is filed under (see
        #: :mod:`claude_launcher.projects`). ``""`` = the default project,
        #: which is what every mesh.json written before the field existed
        #: reads as — nothing on disk moves.
        self.project: str = "" if projects.normalize(project) == projects.DEFAULT else projects.normalize(project)
        self.members = {}  # handle -> Member; a _Roster (see the property)
        self.messages: List[dict] = []  # in-memory mirror of log.jsonl
        self._log_index = _LogIndex()  # see _indexed()
        self.cursors: Dict[str, int] = {}  # handle -> delivered log index
        #: This daemon's relay name, mirrored from MeshManager.machine so the
        #: mesh can work out its own rank. "" = no relay identity yet.
        self.me: str = me
        #: Phase 7: the mesh's daemons in RANK order — ``peers[0]`` is the
        #: authority (sequencer, roster owner, policy engine) and every
        #: further entry is an ordinary peer. Empty = a purely local mesh
        #: that has never federated.
        self.peers: List[str] = []
        #: One entry per linked peer machine:
        #: ``{token_in, token_out, created_at, enabled}``. ``token_in``
        #: authenticates that peer's calls to us, ``token_out`` is what we
        #: present to it — the pair is exchanged by the link handshake, so
        #: every edge is duplex. ``enabled`` False = the operator cut it.
        self.links: Dict[str, dict] = {}
        #: Authority side: brokered credentials for the peer-to-peer edges
        #: it is not part of, ``"m1|m2"`` (sorted) -> {token_12, token_21,
        #: created_at, enabled}. The authority already holds an
        #: authenticated channel to both ends, so it mints both halves and
        #: ships each side its own view — no separate handshake, and no
        #: daemon has to trust an unauthenticated first contact.
        self.pair_links: Dict[str, dict] = {}
        #: Whether each peer-to-peer edge is live, ``"m1|m2"`` (sorted) ->
        #: enabled. The authority owns it (an operator cuts an edge there)
        #: and ships it to everyone, so every daemon can draw the same
        #: graph — including edges it is not itself an endpoint of.
        self.edges: Dict[str, bool] = {}
        #: Whether two *members* may message each other: the mesh's link
        #: strategy (:mod:`.mesh_strategy`). The answer is computed from the
        #: spawn tree and the roster's roles; only the exceptions -- a
        #: whitelist and a blacklist of pairs -- are stored. It replaced a
        #: stored table of every pair (``member_edges``), which reached 881,391
        #: entries on the claunch mesh and held the event loop on every edit
        #: and every guest sync (claunch-noib2).
        #:
        #: A hard ACL, not a fast-path hint: there is no multi-hop routing
        #: between members, so a pair the strategy does not connect cannot
        #: speak. Owned by the authority and shipped to every peer.
        self.link_strategy: LinkStrategy = mesh_strategy.default_strategy()
        #: Set by a load that converted a stored ``member_edges`` table: the
        #: conversion's counts (:meth:`.mesh_strategy.Migration.summary`).
        self.link_strategy_migrated: Optional[dict] = None
        #: ``handles -> {handle: MemberFacts}``: the lineage and roles the
        #: strategy decides from, bound by the MeshManager that registers the
        #: mesh (:meth:`MeshManager._member_facts`). None for a bare Mesh,
        #: which reads parents from :attr:`remote_lineage` alone.
        self.lineage_facts: Optional[
            Callable[[Optional[Iterable[str]]], Dict[str, MemberFacts]]
        ] = None
        #: Standing asks for an edge this graph does not have, pair key ->
        #: :class:`wire.WireRequest`. Written when a send is refused for want
        #: of a connection (see :meth:`MeshManager.file_wire_request`), so the
        #: one moment an agent names the peer it needs is recorded instead of
        #: being spent on a refusal string.
        #:
        #: Persisted, like ``pending_requests`` and for the same reason: an
        #: ask nobody has answered yet is exactly the thing a restart must not
        #: drop. Losing one puts the requester back to waiting on a channel
        #: that will never be decided, which is the outcome this whole path
        #: exists to prevent.
        self.wire_requests: Dict[str, "wire.WireRequest"] = {}
        #: Authority side: the coordination leases members hold on shared
        #: keys (a file path, an issue id) — see :mod:`mesh_ops`. Kept by
        #: ``peers[0]`` only, because a lock two daemons could each grant is
        #: no lock; a peer forwards acquire/release up the link exactly like
        #: a send. Persisted in ``leases.json`` so a restart of the authority
        #: does not silently free every key mid-edit.
        self.leases = mesh_ops.LeaseRegistry()
        #: Bumped on every authority handover; messages carry it alongside
        #: ``seq`` so a forced takeover cannot silently interleave with the
        #: old authority's late traffic.
        self.authority_epoch: int = 0
        #: Authority side: next sequence number to hand out.
        self.next_seq: int = 0
        #: Fast-path arrivals that have been injected into local terminals
        #: but not yet sequenced by the authority. Folded into ``messages``
        #: when the sequenced copy syncs in.
        self.provisional: List[dict] = []
        #: handle -> message ids already injected (via the fast path) that
        #: still sit at or beyond the member's cursor, so folding a
        #: provisional message into the log never re-injects it.
        self.delivered_ids: Dict[str, set] = {}
        #: handle -> message ids the OPERATOR has written off: mail that was
        #: delivered and never answered, and never will be, because the human
        #: watching the dashboard settled it by hand. Excluded from
        #: :meth:`owed` — see there for why this is the operator's verdict
        #: and not the member's reply. Persisted next to the cursors, since
        #: it is per-member delivery state of exactly that kind.
        self.dismissed: Dict[str, set] = {}
        #: handle -> ids of QUEUED messages the operator deleted before they
        #: were typed in (the queued strip's per-row delete). Excluded from
        #: :meth:`pending`, so delivery never types them, and from
        #: :meth:`owed_all`, because a message nobody showed the member is no
        #: debt of its even after the cursor has moved past it, and from
        #: :meth:`delivery_of`, so the history never reads it as typed in.
        #: Persisted next to the cursors and kept for as long as the member
        #: is: the log is append-only, so the cursor passing a deleted id is
        #: no sign that nothing reads it any more, and each entry is one
        #: person's click.
        self.discarded: Dict[str, set] = {}
        #: Reply-expecting deliveries without a threaded ack/reply.  This is
        #: a delivery receipt, so it persists with cursors across restarts.
        self.response_watches: Dict[str, dict] = {}
        #: ``<msg id>|<recipient>`` -> when the daemon typed that message
        #: into the recipient's terminal. Written only while the mesh runs
        #: the ``receipt`` strategy (:func:`delivery_strategy.receipt_on`),
        #: where it is what a sender reads instead of an ack; bounded by
        #: :data:`RECEIPTS_MAX`, oldest first out. Persisted with the cursors.
        self.receipts: Dict[str, str] = {}
        # Recipient -> senders already warned during this absence. Persisted
        # with cursors so restarting the daemon does not repeat the warning.
        self.stranded_told: Dict[str, List[str]] = {}
        #: Outstanding invite tickets (authority only; pre-approval for a
        #: join request): token -> minted-at ISO timestamp. TTL-checked at
        #: redemption (MeshManager.invite_ttl).
        self.invites: Dict[str, str] = {}
        #: Authority side: who may discover this mesh (see VISIBILITIES).
        self.visibility: str = "private"
        # Auxiliary parent/child channel; excluded from default team inheritance.
        self.parent_channel: List[str] = []
        #: ``(a, b) -> bool``: are these two members' sessions a direct
        #: parent/child pair on this daemon? Bound by the MeshManager that
        #: registers the mesh (:meth:`MeshManager._kin_pair`); None for a
        #: bare Mesh. Never persisted -- the tree is the session records'.
        self.kin: Optional[Callable[[str, str], bool]] = None
        #: ``handles -> {member_key}``: every kin pair (see :attr:`kin`) among
        #: ``handles``, answered once for a whole roster. Bound next to
        #: :attr:`kin` (:meth:`MeshManager._kin_keys`); None -- or a None
        #: answer -- means "ask :attr:`kin` pair by pair". It exists for
        #: :meth:`member_edge_table`, which asks about every pair: a per-pair
        #: lineage lookup over 2742 members held the event loop 15s per
        #: dashboard poll (claunch-1o4bz.1).
        self.kin_pairs: Optional[Callable[[Iterable[str]], Optional[Set[str]]]] = None
        #: Authority side: daemons this mesh was offered to, machine ->
        #: {token, created_at}. The token lets that machine attach without
        #: approval; it lives until the offer is cancelled or redeemed.
        self.offers: Dict[str, dict] = {}
        #: This daemon's relay name changed: ``{old, pending: [machines]}``
        #: — the peers not told yet (``/peer/mesh/renamed``). Persisted so a
        #: restart before every peer heard it keeps telling them.
        self.rename_notice: Optional[dict] = None
        #: Primary side: codeless join requests awaiting operator approval,
        #: id -> {id, machine, session, handle, role, reply_token,
        #: requested_at}. Persisted so approvals survive a restart.
        self.pending_requests: Dict[str, dict] = {}
        #: Primary side: approved joins whose grant callback has not reached
        #: the guest yet, id -> {machine, handle, reply_token}.
        self.pending_grants: Dict[str, dict] = {}
        #: Authority side: per-peer fanout cursor — the PEER's log length as
        #: far as we know, i.e. the ``base`` of the next sync.
        self.link_cursors: Dict[str, int] = {}
        #: Authority side: stretches of our log each peer will never receive
        #: because its backlog was written off (``PEER_GIVEUP_SECS``), as
        #: ``[anchor, length]`` pairs sorted by anchor. ``anchor`` is in the
        #: PEER's log coordinates (its log length when the stretch was cut),
        #: so our index for a peer log of length ``n`` is ``n`` plus every
        #: length whose anchor is <= ``n`` (``_our_index``). Anchoring in the
        #: peer's coordinates keeps the mapping right when a resync lowers
        #: the cursor (the peer lost log): the stretch before the anchor is
        #: sent again, the written-off stretch stays skipped. The peer's own
        #: log simply has no copy of a skipped stretch, so a peer daemon
        #: needs no change to accept it. Absent = nothing skipped.
        self.link_skips: Dict[str, List[List[int]]] = {}
        #: Authority side: the last backlog write-off per peer, machine ->
        #: {at, failed, skipped, error} — what the peers row reports.
        self.peer_failed: Dict[str, dict] = {}
        #: Runtime cache for :meth:`MeshManager.peer_undelivered`.
        self._undelivered_cache: Dict[str, tuple] = {}
        #: Runtime peer call status: machine -> {ok, error, retry_at, backoff,
        #: last_sync, roster_seen}. On a mirror the single key is the primary.
        self.peer_status: Dict[str, dict] = {}
        #: Mirror side: durable upstream queue of sends the primary has not
        #: accepted yet (persisted in outbox.jsonl; drains strictly in order).
        self.outbox: List[dict] = []
        #: Primary side: freshest activity report per remote member handle
        #: (piggybacked on guest sync acks; read by the policy tick).
        self.remote_activity: Dict[str, dict] = {}
        #: Parent handle per member hosted somewhere else. Lineage is a fact
        #: about a *session*, so only the daemon running it can derive one;
        #: this is what the rest of the mesh is told. Kept beside the roster
        #: rather than on Member because it stays derived at the source — a
        #: parent stored on a member would be a second truth to keep in step.
        self.remote_lineage: Dict[str, str] = {}
        #: Bumped by every write to :attr:`remote_lineage`
        #: (:meth:`MeshManager._note_remote_lineage`). A guest-reported parent
        #: is what ``MemberFacts.parent`` is for a member hosted elsewhere, and
        #: none of the mesh's other counters sees that dict: the authority's
        #: sync replaces it wholesale and the join path writes one entry, both
        #: outside the roster (claunch-fq9uj).
        self.remote_lineage_rev: int = 0
        #: Primary side: policy nudge instructions awaiting fanout,
        #: machine -> [{handle, kind, body}].
        self.pending_nudges: Dict[str, List[dict]] = {}
        #: Bumped on every roster change; per-guest ``roster_seen`` in
        #: peer_status decides whether a sync must carry the roster urgently.
        self.roster_version: int = 0
        #: Bumped on every write of the definition (``mesh.json``:
        #: :meth:`MeshManager._persist_def`) -- the roster, roles, project,
        #: visibility, policy. The mesh list's index carries it, so a reader
        #: knows when a mesh's roster may have moved without reading the
        #: roster (claunch-wj2xp).
        self.def_rev: int = 0
        #: Bumped whenever this mesh's lineage may have changed -- a
        #: re-parent, an escalation, an adoption, a detach -- including the
        #: moves that write no link row because the pair's edge was already
        #: open (claunch-0mgbu.1). Reach is computed from the live session
        #: tree (:meth:`MeshManager._kin_pair`, ``_member_facts``), not from
        #: a stored edge, so a move that writes nothing still changes what
        #: delivery would do, and a skip key reading only the definition
        #: revision would hold the newly deliverable broadcast until the
        #: periodic pass. Runtime only: it is a counter for the delivery
        #: worker, not a fact of the mesh on disk.
        self.lineage_rev: int = 0
        self.seen_ids: set = set()  # message-id dedupe (idempotent redelivery)
        #: Delivery policy config — the three nudges (heartbeat /
        #: task-poll / stall warnings) plus the backpressure gate that
        #: bounds what any of them can hand a terminal. Persisted in
        #: mesh.json and edited via the API/web.
        self.policy: dict = mesh_policy.default_policy()
        #: This mesh's role-set OVERRIDE (None = the packaged vocabulary), as
        #: uploaded to the authority. Persisted in mesh.json and federated,
        #: so every daemon in the mesh resolves handles the same way.
        self.roles_doc: Optional[dict] = None
        #: Bumped whenever ``roles_doc`` changes. A guest's ``roles_seen``
        #: decides whether a sync must carry the (comparatively fat) role set,
        #: so stance text does not ride every message flush.
        self.roles_version: int = 0
        #: Cache of ``roles_doc`` resolved against the packaged default, with
        #: the version it was built from — resolving parses YAML, and the
        #: join path must not pay that per member.
        self._roleset: Optional[mesh_roles.RoleSet] = None
        self._roleset_version: int = -1
        #: In-memory per-member activity/timers the policy tick reads:
        #: handle -> {anchor, last_sent, last_delivered, hb_/tp_/warn_ timers}.
        self.activity: Dict[str, dict] = {}
        self.wake = asyncio.Event()
        self.last_append = 0.0  # monotonic time of the last log append
        self._first_pending: Dict[str, float] = {}  # handle -> monotonic
        #: handle -> (first_pending it belongs to, monotonic time the batching
        #: window let the block go, why). Kept so the wait the window caused
        #: is measured once, at the tick it ended, and not again on every
        #: later tick another gate holds the block.
        self._window_release: Dict[str, tuple] = {}
        #: pending message id -> whether it answers a question its recipient
        #: asked (a lookup in the log, done once per message).
        self._answers_ask: Dict[str, bool] = {}
        #: handle -> (len(messages), len(provisional)) at the last delivery
        #: tick that found the member's session gone. The tick skips the
        #: member while nothing has been appended since: a stranded backlog
        #: never drains by itself, and rescanning the log from a dead
        #: member's cursor every second is what a 16k-message mesh with 170
        #: exited members spends half the daemon's CPU on (claunch-qx5c).
        self._stranded_scan: Dict[str, Tuple[int, int]] = {}
        #: Members whose session was gone at the last look while messages
        #: wait for them (claunch-84jcd.1). Their session coming back moves
        #: nothing :meth:`MeshManager._delivery_key` reads, so the worker
        #: checks these few sessions every tick and runs a full pass the
        #: tick one is live again -- otherwise the backlog waits for the
        #: periodic pass, up to ``_QUIET_PASS``.
        self._held_for_respawn: Set[str] = set()
        #: ``pair key -> connected`` memo for the delivery pass's reach
        #: question (claunch-fq9uj). A pass asks it once per log entry
        #: addressed to a member, and most entries are broadcasts, so the same
        #: pair comes back every tick: 3,543 questions over 3,381 distinct
        #: pairs, of which there are only 305 distinct senders. Answering each
        #: from the strategy rebuilds both ends' ``MemberFacts`` -- a tree walk
        #: apiece, 3,385 builds per sweep, 4.77 us a call. The memo made it
        #: 0.52 us and no builds, and took a 4,734-member scan from 37.05 ms
        #: to 18.26 ms on the live claunch roster.
        #:
        #: Keyed on :meth:`_reach_key` -- every counter a change to the answer
        #: raises -- so a stale answer cannot outlive the state that made it.
        #: Cleared wholesale when the key moves, because a roster that moved
        #: invalidates nearly every entry at once.
        self._reach_cache: Dict[str, bool] = {}
        self._reach_cache_key: Optional[tuple] = None
        #: Append-journal state for the cursor snapshot (claunch-ddewf.1):
        #: lines written since the last full snapshot, and the journal's size
        #: in bytes. Both are process-local -- a restart replays whatever the
        #: journal holds and starts counting again.
        self._cursor_journal_lines: int = 0
        self._cursor_journal_bytes: int = 0
        #: Snapshot write ordering (claunch-0ephi.17 rework, review
        #: ask2-c1b3304c). Every snapshot text is stamped where it is built,
        #: in the order the texts are built; a worker skips its text when an
        #: equal or newer stamp has already landed. The stamp says "later
        #: text", not merely "a write finished": two off-loop writes that
        #: overlap must leave the *newer* text on disk whichever one takes the
        #: lock first.
        self._cursor_write_stamp: int = 0
        self._cursor_landed_stamp: int = 0
        #: Retired primary/mirror state read off disk, held until the relay
        #: name is known so it can be folded into ``peers`` (see
        #: MeshManager._migrate_v2). None once migrated or not applicable.
        self._v2: Optional[dict] = None

    # ------------------------------------------------------------------ #
    # roles
    # ------------------------------------------------------------------ #
    @property
    def roleset(self) -> mesh_roles.RoleSet:
        """The vocabulary in force here: the packaged set plus our override.

        An override that no longer resolves (written by a newer daemon, say)
        falls back to the packaged set rather than breaking every join — the
        mesh keeps working with a vocabulary everyone understands.
        """
        if self._roleset is None or self._roleset_version != self.roles_version:
            try:
                self._roleset = mesh_roles.resolve(self.roles_doc)
            except mesh_roles.RoleError as exc:
                log.warning(
                    "mesh %r: unusable role set (%s) — falling back to the "
                    "packaged vocabulary", self.name, exc,
                )
                self._roleset = mesh_roles.resolve()
            self._roleset_version = self.roles_version
        return self._roleset

    def set_roles_doc(self, doc: Optional[dict], *, version=None) -> bool:
        """Adopt a role-set override. Returns whether anything changed.

        The authority bumps the version itself; a mirror adopts the number the
        authority reports, so ``roles_version`` means the same thing mesh-wide
        and a guest can tell whether it is holding the current vocabulary.
        """
        if doc == self.roles_doc and version in (None, self.roles_version):
            return False
        self.roles_doc = doc
        if version is None:
            self.roles_version += 1
        else:
            try:
                self.roles_version = int(version)
            except (TypeError, ValueError):
                self.roles_version += 1
        return True

    # ------------------------------------------------------------------ #
    # rank
    # ------------------------------------------------------------------ #
    @property
    def authority(self) -> str:
        """The machine that sequences this mesh — ``peers[0]``.

        A mesh that never federated has no peer list; we are its authority
        by construction.
        """
        return self.peers[0] if self.peers else self.me

    @property
    def primary(self) -> str:
        """Legacy view of :attr:`authority`: ``""`` when *we* hold it.

        Phase 7 turned ownership into a position, but "am I the authority?"
        is asked all over this module and reads best as ``if mesh.primary``.
        """
        auth = self.authority
        return "" if not auth or auth == self.me else auth

    def rank(self, machine: str) -> int:
        """Rank of ``machine`` (0 = authority); -1 when it is not a peer."""
        try:
            return self.peers.index(machine)
        except ValueError:
            return -1

    def owns_link(self, machine: str) -> bool:
        """Whether WE drive the handshake on the edge to ``machine``.

        The lower-ranked side owns the edge. An unranked side (no relay
        identity yet, or a peer we only just heard of) never owns it.
        """
        mine, theirs = self.rank(self.me), self.rank(machine)
        if mine < 0:
            return False
        return theirs < 0 or mine < theirs

    def linked(self, machine: str) -> bool:
        """A live (uncut) credential pair exists toward ``machine``."""
        link = self.links.get(machine)
        return bool(link) and link.get("enabled", True)

    # ------------------------------------------------------------------ #
    # member graph
    # ------------------------------------------------------------------ #
    @staticmethod
    def member_key(a: str, b: str) -> str:
        """The canonical key for a member pair — sorted, so one edge has one
        key whichever end asks about it."""
        return mesh_strategy.pair_key(a, b)

    def member_facts(
        self, handles: Optional[Iterable[str]] = None
    ) -> Dict[str, MemberFacts]:
        """Lineage and roles for ``handles`` (every member when None) — what
        :attr:`link_strategy` decides from."""
        if self.lineage_facts is not None:
            return self.lineage_facts(handles)
        wanted = self.members if handles is None else [
            h for h in handles if h in self.members
        ]
        return {
            h: MemberFacts(
                parent=self.remote_lineage.get(h) or None,
                roles=tuple(self.members[h].roles),
            )
            for h in wanted
        }

    def _reach_key(self) -> tuple:
        """Everything a cached ``connected`` answer depends on.

        The answer is decided from two things: the member's ``MemberFacts``
        (parent, orphan mark, roles) and the link strategy's tables. Every
        writer of either is named here, and each one is a counter this returns
        (claunch-fq9uj):

        * ``_Roster.epoch`` -- a member joined, left or was renamed.
        * ``mesh.roster_version`` -- the authority rebuilt the roster, and
          (``peer_sync_accept``) the hop-late arrival of guest lineage, which
          has no counter of its own.
        * ``mesh.def_rev`` -- the definition was written (links among it).
        * ``mesh.lineage_rev`` -- a re-parent may have moved the tree, which
          local members' facts are computed from (``_note_lineage``; the same
          axis ``_delivery_key`` reads).
        * ``_ShadowRev.rev`` -- a member's role or machine changed in place.
          ``_leads`` reads ``roles`` and ``_is_local`` reads ``machine``, and
          neither goes through the roster dict that the epoch counts.
        * ``mesh.remote_lineage_rev`` -- a guest-reported parent changed
          (:meth:`_note_remote_lineage`). ``MemberFacts.parent`` for a member
          hosted elsewhere is read from that dict, and none of the counters
          above sees a write to it: ``peer_sync_accept`` replaces the whole
          map and the join path writes one entry, neither through the roster.
        * ``id(strategy)`` and ``strategy.rev`` -- the link tables and the
          object holding them. ``Mesh.isolate`` calls ``set_pair`` directly,
          without the ``_persist_def`` that raises ``def_rev``, so the
          strategy carries its own counter. Identity is in the key as well
          because ``_adopt_link_strategy`` replaces the object with a fresh
          one whose ``rev`` starts at 0: a key of counters alone would see
          0 before and after a sync that changed the ACL rule itself.

        KNOWN GAP, pinned by test rather than fixed here. ``handoff.py``'s
        adopt path calls ``SessionManager.escalate_children(to=target)`` and
        then ``manager.persist()``; neither touches a mesh counter (the
        session registry does not know meshes exist, and its docstring says
        the caller owes the ``link_lineage``). For an ordinary merge the
        caller pays it before anything else runs: the route
        (``api.py``'s ``h_session_handoff``) hands ``adopted`` straight to
        ``link_lineage``, whose loop body raises ``lineage_rev`` through
        ``_note_lineage`` before it awaits anything.

        Two branches inside ``complete`` do yield first, and there the gap is
        real. ``handoff.py`` awaits ``asyncio.to_thread(switch_back, ...)``
        after ``escalate_children`` when a premerge pin was applied
        (``pinned_checkout`` set), and awaits ``target.deliver`` on the
        branch where escalation raised. ``asyncio.to_thread`` lets the loop
        run other tasks -- the delivery worker among them -- before
        ``complete`` returns and the route pays the note. **During that
        window the delivery pass that calls this method sees the tree moved
        and every counter still**: a pair that must be apart can be answered
        as connected, which is the direction that cannot be taken back.

        So the window is conditional, not universal: it needs the premerge
        pin to have been applied and ``escalate_children`` to have actually
        moved children. The 38% figure is a share of the live roster's
        *pairs*, not the frequency of this window -- they measure different
        things and neither substitutes for the other. Before this cache the
        staleness lasted one call; with it, it lasts as long as the key
        holds. That path is out of scope this round (claunch-fq9uj.1) and
        both the conditional window and the unqualified claim it replaced are
        pinned by
        ``test_the_handoff_adopt_path_is_a_known_gap_not_a_silent_one``.
        """
        strategy = self.link_strategy
        return (
            _Roster.epoch,
            self.roster_version,
            self.def_rev,
            self.lineage_rev,
            _ShadowRev.rev,
            self.remote_lineage_rev,
            id(strategy),
            getattr(strategy, "rev", 0),
        )

    def connected(self, a: str, b: str) -> bool:
        """May ``a`` and ``b`` message each other? The mesh's link strategy
        answers (:class:`.mesh_strategy.DefaultStrategy` documents the rules).

        A member is always 'connected' to itself, and a handle that is not a
        member at all is connected to everyone: an external sender is the
        operator at a CLI or a dashboard (or the policy engine), and the member
        graph governs what the members may do, not what may be said to them.

        The answer is memoized under :meth:`_reach_key`. The delivery pass
        asks this once per addressed log entry and nearly every entry is a
        broadcast, so the same pair recurs every tick and each miss builds
        facts for both ends -- a tree walk apiece. The memo is keyed the way
        the strategy keys its own tables (:func:`.mesh_strategy.pair_key`, so
        the two ends asking is one entry) and on every counter a change to the
        answer raises.

        The key is checked on a hit as well as on a miss. Checking only on a
        miss would serve one answer computed before the last axis move -- and
        on a hard ACL one wrong answer is one message through a cut.
        """
        if a == b or a not in self.members or b not in self.members:
            return True
        pair = mesh_strategy.pair_key(a, b)
        cache = self._reach_cache
        key = self._reach_key()
        if key == self._reach_cache_key:
            # Same state as when this table was built: an absent entry is a
            # pair not asked since, which is the only reason to compute now.
            hit = cache.get(pair)
            if hit is not None:
                return hit
        else:
            # The state moved. Every entry may be stale at once, so the table
            # goes rather than being checked one key at a time.
            self._reach_cache = cache = {}
            self._reach_cache_key = key
        facts = self.member_facts((a, b))
        answer = self.link_strategy.connected(a, b, facts.get, self.kin)
        cache[pair] = answer
        return answer

    def blacklist_refusal(self, a: str, b: str) -> Optional[str]:
        """The refusal sentence when ``a`` cannot reach ``b`` *because* the
        pair is blacklisted, naming the entry's reason, author and time
        (:func:`.mesh_strategy.blacklist_note`); None when the pair is
        connected or merely not connected."""
        if a == b or a not in self.members or b not in self.members:
            return None
        found = self.link_strategy.entry(a, b)
        if found is None or found[0] != "blacklist" or self.connected(a, b):
            return None
        return mesh_strategy.blacklist_note(a, b, self.name, found[1])

    def default_connected(self, a: str, b: str) -> bool:
        """What the strategy's rule answers for the pair, ignoring its lists."""
        if a == b or a not in self.members or b not in self.members:
            return True
        facts = self.member_facts((a, b))
        default = getattr(self.link_strategy, "default_connected", None)
        if default is None:
            return self.link_strategy.connected(a, b, facts.get, self.kin)
        return bool(default(a, b, facts.get, self.kin))

    def neighbours(self, handle: str) -> List[str]:
        """Every other member ``handle`` may talk to, in handle order."""
        if handle not in self.members:
            return sorted(h for h in self.members if h != handle)
        facts = self.member_facts()
        return sorted(
            h for h in self.members
            if h != handle
            and self.link_strategy.connected(handle, h, facts.get, self.kin)
        )

    def set_member_pair(
        self, a: str, b: str, enabled: bool, meta: Optional[dict] = None
    ) -> bool:
        """Record one decision on the strategy; True when its lists changed."""
        facts = self.member_facts((a, b))
        return self.link_strategy.set_pair(
            a, b, enabled=enabled, facts=facts.get, kin=self.kin, meta=meta,
        )

    def member_edge_table(self, only: Optional[Iterable[str]] = None) -> List[dict]:
        """Every member pair with its state — what a topology view needs.

        Emitted for all pairs, not just the cut ones, because "connected" is
        computed rather than stored: a caller handed only the exceptions
        would have to know the strategy to draw the graph.

        ``only`` narrows it to pairs where both ends are in that set, which is
        the table for a roster that was filtered: an edge is only as visible
        as both of its ends, and a reader draws no line to a member it was
        not sent. The count is quadratic, so the narrowing is what keeps a
        filtered answer small.
        """
        return self.member_edge_snapshot(only)()

    def member_edge_snapshot(
        self, only: Optional[Iterable[str]] = None
    ) -> Callable[[], List[dict]]:
        """:meth:`member_edge_table`, split at the point it stops reading state.

        Everything the table depends on -- the handles, their lineage facts,
        the kin pairs and a copy of the strategy -- is read here, on the
        caller's thread. The pair loop is left to the returned function, which
        touches nothing but those copies, so a caller can run it on a worker
        thread while the event loop keeps mutating the mesh (claunch-1o4bz.1.1).
        """
        handles = sorted(self.members if only is None else set(only) & set(self.members))
        facts = self.member_facts(handles)
        kin_keys = self.kin_pairs(handles) if self.kin_pairs is not None else None
        strategy = mesh_strategy.strategy_from_dict(self.link_strategy.to_dict())
        if kin_keys is None:
            kin = self.kin
            rows = [
                {"a": a, "b": b,
                 "enabled": strategy.connected(a, b, facts.get, kin)}
                for i, a in enumerate(handles)
                for b in handles[i + 1:]
            ]
            return lambda: rows
        kin_set = set(kin_keys)

        def kin_of(a: str, b: str) -> bool:
            return mesh_strategy.pair_key(a, b) in kin_set

        connected_facts = getattr(strategy, "connected_facts", None)

        def build() -> List[dict]:
            out = []
            for i, a in enumerate(handles):
                fa = facts.get(a) or MemberFacts()
                for b in handles[i + 1:]:
                    fb = facts.get(b) or MemberFacts()
                    if connected_facts is not None:
                        enabled = connected_facts(a, b, fa, fb, kin_of)
                    else:
                        enabled = strategy.connected(a, b, facts.get, kin_of)
                    out.append({"a": a, "b": b, "enabled": enabled})
            return out

        return build

    def member_neighbour_snapshot(
        self, page: Sequence[str], others: Sequence[str]
    ) -> Callable[[], Dict[str, List[str]]]:
        """For each handle of ``page``, the handles of ``others`` it may
        message -- one page of the member graph (claunch-wj2xp).

        :meth:`member_edge_snapshot` answers every pair of one set, which is
        quadratic in the roster; a paged roster asks only about the rows it
        sends, against the members its filter keeps. Split the same way: the
        facts, the kin pairs and a copy of the strategy are read here, on the
        caller's thread, and the returned function touches only those copies,
        so it can run on a worker thread.
        """
        rows = [h for h in page if h in self.members]
        pool = [h for h in others if h in self.members]
        wanted = sorted(set(rows) | set(pool))
        facts = self.member_facts(wanted)
        kin_keys = self.kin_pairs(wanted) if self.kin_pairs is not None else None
        strategy = mesh_strategy.strategy_from_dict(self.link_strategy.to_dict())
        if kin_keys is None:
            kin = self.kin
            out = {
                a: [b for b in pool if b != a and strategy.connected(a, b, facts.get, kin)]
                for a in rows
            }
            return lambda: out
        kin_set = set(kin_keys)

        def kin_of(a: str, b: str) -> bool:
            return mesh_strategy.pair_key(a, b) in kin_set

        connected_facts = getattr(strategy, "connected_facts", None)

        def build() -> Dict[str, List[str]]:
            out: Dict[str, List[str]] = {}
            for a in rows:
                fa = facts.get(a) or MemberFacts()
                near = []
                for b in pool:
                    if b == a:
                        continue
                    if connected_facts is not None:
                        ok = connected_facts(a, b, fa, facts.get(b) or MemberFacts(), kin_of)
                    else:
                        ok = strategy.connected(a, b, facts.get, kin_of)
                    if ok:
                        near.append(b)
                out[a] = near
            return out

        return build

    def isolate(self, handle: str, *, keep: Iterable[str] = ()) -> List[str]:
        """Cut ``handle`` off from every current member except ``keep``.

        A blunt instrument for an operator who wants one member quiet now: it
        blacklists ``handle`` against every member it can currently reach
        (a pair the strategy already leaves apart needs no entry), which is a
        *snapshot* — members who join later are decided by the strategy like
        anyone else. The direct parent edge and the leader are not cut: the
        strategy never lets a list override those.
        """
        kept = set(keep) | {handle}
        facts = self.member_facts()
        cut = []
        for other in sorted(self.members):
            if other in kept:
                continue
            if not self.link_strategy.connected(handle, other, facts.get, self.kin):
                continue
            self.link_strategy.set_pair(
                handle, other, enabled=False, facts=facts.get, kin=self.kin,
                meta={"by": "isolate"},
            )
            cut.append(other)
        return cut

    def prune_member_edges(self) -> None:
        """Drop list entries naming a member that has left, so a rejoining
        handle does not silently inherit the decisions made about its
        predecessor."""
        self.link_strategy.forget(self.members)

    # ------------------------------------------------------------------ #
    # views
    # ------------------------------------------------------------------ #
    def addressed_to(self, msg: dict, handle: str) -> bool:
        """Is ``handle`` a recipient of ``msg``?

        The member graph is applied here as well as at send time, and it has
        to be: the log stores the *address* (``"*"``, or a handle list), not
        the recipients it resolved to, and delivery, ``pending`` and ``owed``
        all re-derive membership from that address. Checking only on the way
        in would leave a broadcast reaching everyone on the way out — an ACL
        with a second entrance is not an ACL.

        Re-derivation makes this current rather than historical: a message
        already accepted stops being delivered if the edge is cut before it
        lands. That is the same direction the fast path takes when it
        re-resolves, and the safe one — the alternative delivers across a
        connection the operator has just removed.
        """
        sender = msg.get("from")
        to = msg.get("to")
        if to == "*":
            addressed = sender != handle
        elif isinstance(to, list):
            addressed = handle in to
        else:
            addressed = to == handle
        # An external send (an operator speaking as themselves) has no member
        # behind it, so it is in no one's graph and `connected` waves it
        # through on the unknown-pair default. That is intended: the human is
        # not a member and is not subject to the members' topology.
        return addressed and self.connected(str(sender or ""), handle)

    def pending(self, handle: str) -> List[dict]:
        """Undelivered messages for ``handle`` — sequenced tail first, then
        anything the fast path parked in ``provisional``."""
        start = self.cursors.get(handle, 0)
        done = self.delivered_ids.get(handle) or frozenset()
        dropped = self.discarded.get(handle)
        if dropped:
            done = done | dropped
        log = self.messages
        out = [
            m for m in (log[k] for k in self._indexed().candidates(handle, start))
            if self.addressed_to(m, handle) and m.get("id") not in done
        ]
        out.extend(
            m for m in self.provisional
            if self.addressed_to(m, handle) and m.get("id") not in done
        )
        return out

    def delivery_of(self, msg: dict, index: Optional[int] = None) -> dict:
        """Where this message actually got to: who it resolves to now, and
        which of them have already had it typed in.

        The log stores the *address* rather than the recipients it resolved to
        (see :meth:`addressed_to`), so a reader of the history cannot tell who
        a ``"*"`` reached, nor that a since-cut edge has taken someone off it.
        This answers both, by the same re-derivation delivery itself uses — so
        a picture drawn from it cannot disagree with what the daemon is doing.

        ``delivered`` is claimed only for LOCAL members, because it is only
        known for them: a remote member is injected by its own daemon and
        consumes from its own cursor. Calling that "not delivered" would read
        as a stuck delivery, which is the state this annotation exists to make
        visible — so they are listed apart, under ``remote``, and the reader is
        told the difference instead of being guessed at.

        ``index`` is the message's position in :attr:`messages`; omit it for a
        provisional one (parked by the fast path, not yet sequenced), whose
        only evidence of delivery is ``delivered_ids``.
        """
        recipients = [h for h in self.members if self.addressed_to(msg, h)]
        mid = msg.get("id")
        delivered: List[str] = []
        remote: List[str] = []
        for handle in recipients:
            if not self.members[handle].local:
                remote.append(handle)
                continue
            done = self.delivered_ids.get(handle) or frozenset()
            if mid in (self.discarded.get(handle) or ()):
                continue  # deleted from the queue: never typed in
            if mid in done or (
                index is not None and index < self.cursors.get(handle, 0)
            ):
                delivered.append(handle)
        return {"recipients": recipients, "delivered": delivered, "remote": remote}

    def ack_timeout(self) -> dict:
        """This mesh's ack-timeout settings: ``{enabled, owed_secs,
        door_secs}``.

        Read defensively, like :meth:`MeshManager.backpressure` beside it: a
        ``mesh.json`` written before the section existed has no
        ``ack_timeout`` key, and neither a ledger nor a delivery may fall
        over because of that — an absent section means the pre-timeout
        behaviour (nothing ever expires), which is what those files were
        running under anyway.

        The two clocks are separate because the two debts are different. A
        DELIVERED question the member never answered is an obligation, and
        ``owed_secs`` writes it off. An UNDELIVERED message is not the
        member's debt at all — it is the daemon's — and ``door_secs`` only
        stops it counting toward ``backpressure.inbox_max``; the message is
        still queued and still lands on respawn.
        """
        pol = self.policy.get("ack_timeout") or {}
        if not isinstance(pol, dict) or not pol.get("enabled", False):
            return {"enabled": False, "owed_secs": 0.0, "door_secs": 0.0}
        try:
            return {
                "enabled": True,
                "owed_secs": max(0.0, float(pol.get("owed_secs", 0.0) or 0.0)),
                "door_secs": max(0.0, float(pol.get("door_secs", 0.0) or 0.0)),
            }
        except (TypeError, ValueError):
            return {"enabled": False, "owed_secs": 0.0, "door_secs": 0.0}

    def owed(self, handle: str) -> List[dict]:
        """Reply-expecting messages already DELIVERED to ``handle`` that it
        has not answered — the per-message form of the policy engine's
        ``unanswered`` flag, which is only ever a boolean.

        Resolution follows the nudger exactly (``mesh_policy.tick`` compares
        ``last_sent`` against ``last_asked``): ANY message the member sends
        closes everything delivered to it beforehand. So this list can never
        claim a debt the daemon is not also chasing — a dashboard that
        disagreed with the heartbeat would be worse than no dashboard. The
        rule is deliberately forgiving (one reply closes three questions),
        and that is what makes the remainder worth reading: what survives is
        mail nobody has said anything about at all.

        Undelivered mail is NOT owed — see :meth:`pending`. The member has
        not seen it yet, so that debt is the daemon's, not the member's, and
        the two are diagnosed differently (a stuck delivery vs. a silent
        agent). ``fyi``/``ack``/``ping`` never count: they were sent
        precisely to say nothing is owed.

        Messages the operator has **dismissed** are gone from here too — the
        one closure that is not a reply. It is a deliberate second door: some
        mail is never going to be answered (the asker moved on, the member
        was restarted mid-question, the question answered itself), and the
        list is only worth reading if what stays on it is what still matters.
        """
        dropped = self.dismissed.get(handle) or frozenset()
        secs = self.ack_timeout()["owed_secs"]
        now = datetime.now(timezone.utc) if secs else None
        out: List[dict] = []
        for m in self.owed_all(handle):
            if m.get("id") in dropped:
                continue
            if now is not None:
                age = _age_secs(m.get("ts"), now)
                # An unparsable/absent ts is NOT expired: the timeout may
                # only ever forgive a debt it can actually date.
                if age is not None and age >= secs:
                    continue
            out.append(m)
        return out

    def owed_all(self, handle: str) -> List[dict]:
        """:meth:`owed` before the operator's dismissals are subtracted.

        Kept apart so a dismissal set can be pruned against the same window
        the ledger is derived from: an id that has fallen out of it (the
        member finally spoke, the edge was cut, the message aged past its own
        reply) is not being suppressed by anything and should not be
        remembered as if it were.
        """
        start = self.cursors.get(handle, 0)
        done = self.delivered_ids.get(handle) or frozenset()
        out: List[dict] = []
        # A joining member's cursor jumps to the end of the log (see
        # ``MeshManager.join``), which makes every earlier message read as
        # "already delivered" to it. Without a floor the walk below then
        # charges a member that has never spoken with the whole history it
        # arrived after — mail sent before it existed, addressed to a '*'
        # that did not include it. Its join is that floor.
        member = self.members.get(handle)
        # ONE clock for both sides of the comparison below. Read twice, the
        # join is dated against an earlier "now" than the messages are, so a
        # message sent in the same instant measures fractionally OLDER than
        # the join and trips a floor meant only for real history.
        now_wall = datetime.now(timezone.utc)
        joined_ago = (
            _age_secs(member.joined_at, now_wall)
            if member is not None and member.joined_at
            else None
        )
        # Backwards from the newest, stopping at this member's own last send —
        # the unsequenced tail first, then the log. mesh_info calls this for
        # every member on every roster read, so the log half visits only the
        # positions that can be addressed to this member (see _LogIndex):
        # an entry sent to someone else can be neither owed nor, by the
        # message order the join floor relies on, the first to predate it.
        index = self._indexed()
        gone = self.discarded.get(handle) or frozenset()
        walk = [(m, m.get("id") in done) for m in reversed(self.provisional)]
        stop = False
        for m, delivered in walk:
            if m.get("from") == handle:
                stop = True
                break
            if joined_ago is not None:
                age = _age_secs(m.get("ts"), now_wall)
                if age is not None and age > joined_ago:
                    stop = True
                    break  # predates this member's join — never its debt
            if delivered and m.get("id") not in gone and self.addressed_to(
                m, handle
            ) and expects_reply(msg_type_for(m, handle), self.policy):
                out.append(m)
        if not stop:
            floor = index.last_from.get(handle, -1) + 1
            for k in reversed(index.candidates(handle, floor)):
                m = self.messages[k]
                if joined_ago is not None:
                    age = _age_secs(m.get("ts"), now_wall)
                    if age is not None and age > joined_ago:
                        break  # predates this member's join — never its debt
                if not (k < start or m.get("id") in done):
                    continue
                if m.get("id") in gone:
                    continue
                if not self.addressed_to(m, handle):
                    continue
                if expects_reply(msg_type_for(m, handle), self.policy):
                    out.append(m)
        out.reverse()
        return out

    def _indexed(self) -> _LogIndex:
        """The address index, caught up with the log (see :class:`_LogIndex`)."""
        index = self._log_index
        log = self.messages
        if (
            index.log is not log
            or index.size != len(log)
            or (log and log[-1] is not index.last)
        ):
            index.sync(log)
        return index


def _beads_strip(text: str) -> str:
    """``text`` without a board relay's wire reason token.

    A refusal that crossed hops carries ``[[beads-reason:...]]``
    (``beads_relay.wire_reason``); that is transport, and a message a
    settings row shows must not contain it. Imported lazily because
    ``beads_relay`` imports nothing from here but the module graph is wide
    and this helper is only reached on a failure path.
    """
    from . import beads_relay

    return beads_relay.strip_wire(text)


#: What a host says when it refuses the LINK a machine-addressed call came in
#: on, before any board work: ``_inbound`` does not know the mesh, or
#: ``_check_link_token`` does not accept that edge's token. The call arrives
#: back as ``peer '<m>' rejected <path>: <this>`` (``_wire_federation``).
LINK_REFUSALS = ("bad mesh peer token", "no mesh named")


def _is_link_refusal(text: str) -> bool:
    """Whether a peer's refusal is about the link, so another link may pass.

    A refusal carrying a board relay's wire reason was raised after the
    link was admitted (``peer_beads_accept``'s board layer), so it is the
    host's answer for every link and is never read as a link refusal.
    """
    from . import beads_relay

    if beads_relay.reason_of(text) is not None:
        return False
    return any(phrase in text for phrase in LINK_REFUSALS)


def _duplicate_finder(lister) -> Optional[object]:
    """The object that can answer "is this name on more than one relay".

    ``daemon/__main__.py`` binds a BOUND METHOD (``uplink.peer_list``), not
    the pool, so looking for ``duplicate_peers`` on the lister itself finds
    nothing and silently skipped the whole check (measured: a name on two
    relays reached the transport). The pool is reachable through the method's
    ``__self__`` — that is the object that owns :meth:`RelayPool.duplicate_peers`.

    The OWNER is returned rather than the bound method so the caller can also
    ask whether its answer is settled yet (see :meth:`RelayPool.peers_listed`)
    — a pool that never listed reports "no duplicates" for a name two relays
    both carry, which is the check passing on an empty cache.

    A lister that is a plain function, or a pool without the method, answers
    ``None``: "cannot tell" keeps the call working exactly as it did before
    this contract existed, which is what an older daemon deserves.
    """
    for owner in (lister, getattr(lister, "__self__", None)):
        if owner is None:
            continue
        if callable(getattr(owner, "duplicate_peers", None)):
            return owner
    return None


def _peers_are_settled(owner) -> bool:
    """Whether ``owner``'s duplicate answer was ever computed.

    ``True`` when the owner cannot say (a test double, an older pool): the
    caller then uses the answer it has instead of spending a listing call to
    learn nothing new. Only :class:`RelayPool` answers this, and only ``False``
    while it has never completed a listing.
    """
    settled = getattr(owner, "peers_listed", None)
    if not callable(settled):
        return True
    return bool(settled())


class MeshManager:
    """Registry of meshes plus their delivery workers. Event-loop only."""

    def __init__(
        self,
        manager: SessionManager,
        *,
        settle: float = DEFAULT_SETTLE,
        busy_hold: float = DEFAULT_BUSY_HOLD,
        root: Optional[Path] = None,
    ) -> None:
        self.manager = manager
        self.settle = settle
        self.busy_hold = busy_hold
        # Called with (session name, [{id, from, type}]) after a block was
        # typed into a member's terminal (claunch-az237.16): the cflow2 clock
        # ends a ``wait.wake`` wait of that session's runs on it. A hook
        # records only; it must not block the loop.
        self.delivered_hooks: List[Callable[[str, List[dict]], None]] = []
        # Storage root override (tests run several daemons in one process);
        # None = the daemon's global mesh directory.
        self._root = root
        #: A :class:`_Roster`, so a mesh created, dropped or renamed bumps the
        #: epoch :meth:`meshes_for_session`'s index is keyed by.
        self._meshes: Dict[str, Mesh] = _Roster()
        #: ``sink(mesh, events)``: where the authority's lease events go
        #: (``daemon/lease_clock.install`` sets it; None drops them).
        self.lease_sink: Optional[Callable[[Mesh, List[dict]], Any]] = None
        #: ``alive(bind)`` -> True / False / None for a lease's bound target.
        self.lease_alive: Optional[Callable[[dict], Optional[bool]]] = None
        #: Meshes with a guest flush in flight, and those changed since it
        #: started (:meth:`_flush_guests_soon`).
        self._flushing: Set[str] = set()
        self._flush_again: Set[str] = set()
        # Peers already reported as speaking the pre-strategy member-graph
        # protocol (a ``member_edges`` table and no ``link_strategy``).
        self._old_protocol_peers: Set[Tuple[str, str]] = set()
        #: mesh -> ((roster_version, member count, me, machine), session ->
        #: handle) for
        #: :meth:`_member_facts`, so a two-member question does not rebuild
        #: the session index of a 3,715-member roster.
        self._facts_index: Dict[str, Tuple[tuple, Dict[str, str]]] = {}
        #: mesh -> (key, handles in order, local session -> handle) for
        #: :meth:`member_page` (claunch-wj2xp).
        self._roster_orders: Dict[str, Tuple[tuple, List[str], Dict[str, str]]] = {}
        #: Revisions of ``GET /api/mesh``'s rows, for its ``since`` answers.
        self.index = MeshIndex()
        #: Revisions of the rail view's rows (claunch-o5yp4). Kept apart
        #: from ``index``: the two views answer different rows, and sharing
        #: one revision series would make each view's ``since`` skip the
        #: other's changes.
        self.rail_index = MeshIndex()
        #: mesh name -> (revision, the rail row built at it) for the rail
        #: view (claunch-riter). A revision is the digest of the fields
        #: ``mesh_rail_row`` covers -- the same ones the rail poll's 304 and
        #: ``since`` answers already trust -- so a row whose revision did
        #: not move is the row this process built for that mesh, and the
        #: roster behind it does not have to be walked again. Pruned to the
        #: meshes the index still lists.
        self._rail_infos: Dict[str, Tuple[int, dict]] = {}
        #: session -> [(mesh, member)] over every registered mesh, in
        #: (mesh key, handle) order, with the :attr:`_Roster.epoch` it was
        #: built at (claunch-rdhhq).
        self._session_rows: Dict[str, List[Tuple[Mesh, Member]]] = {}
        self._session_rows_epoch: int = -1
        #: urgent-send rate limits (monotonic stamps); a daemon restart resets them.
        self._urgent_sent: Dict[str, List[float]] = {}
        self._urgent_pair: Dict[Tuple[str, str], float] = {}
        self._workers: Dict[str, asyncio.Task] = {}
        #: Meshes whose delivery worker is parked (claunch-84jcd), each with
        #: the :meth:`_delivery_key` it parked on; :meth:`_park_sweeper`
        #: wakes one when the key moves or a member's session comes back.
        self._parked: Dict[str, tuple] = {}
        self._sweeper: Optional[asyncio.Task] = None
        #: Serialises the cursor snapshot and its append journal
        #: (claunch-ddewf.1). Today every caller runs on the event loop, but
        #: claunch-oopm9 moves the writes onto the delivery worker's thread --
        #: the journal keeps a line-per-write ordering and a byte count, and
        #: two threads appending at once would interleave both. Held only
        #: around the journal line, the snapshot's rename and its reset: the
        #: whole-snapshot ``write_text`` runs before the lock is taken, so a
        #: loop caller never waits behind one (claunch-52egj).
        self._cursor_lock = threading.Lock()
        #: Orders snapshot texts against each other (claunch-0ephi.17 rework,
        #: review ask2-c1b3304c). Held only while a text is built and stamped,
        #: and released before ``_cursor_lock`` is taken: neither is ever held
        #: while the other is.
        self._cursor_stamp_lock = threading.Lock()
        #: Sessions whose join briefing the onboarding path is folding into a
        #: single opening block. Held only for the length of one join call.
        self._brief_deferred: set = set()
        self._started = False
        #: The definition-file writer, once :meth:`start` has run. Before
        #: that (a boot, most tests) :meth:`_persist_def` writes inline:
        #: nothing is running that a write could hold up, and a caller that
        #: reads the file next must find it there (claunch-noib2).
        self._defs: Optional[mesh_defs.DefWriter] = None
        #: Federation wiring, set by the daemon entrypoint once the uplink
        #: exists. ``machine`` is this daemon's relay name — the machine-level
        #: qualifier in global addresses like ``work-pc/s0``; empty means no
        #: relay configured, so the mesh is local-only. Assigning it refreshes
        #: every mesh's view of its own rank (see the property below).
        self._machine: str = ""
        #: async (machine, path, body) -> dict; raises PeerUnreachable on
        #: transport failure, MeshError on an application-level rejection.
        self.peer_transport: Optional[Callable] = None
        #: async (machine, path, payload: bytes) -> dict: the same call with
        #: the request body already encoded. The daemon sets it so a sync can
        #: move its JSON encoding to a worker thread (claunch-q8gbz); None
        #: falls back to peer_transport, which encodes inside the call.
        self.peer_transport_encoded: Optional[Callable] = None
        #: async (machine, path, body) -> PeerBridge: the same authenticated
        #: request with a response read live (the shadow terminal,
        #: daemon/shadow.py); raises PeerUnreachable like peer_transport.
        self.peer_streamer: Optional[Callable] = None
        self.relay_connected: Callable[[], bool] = lambda: False
        #: (machine) -> the ws(s) URL of the relay that carries that machine,
        #: "" when there is none (RelayPool.carrier_url) — the shadow card's
        #: link to the session on its own daemon (daemon/shadow.py).
        self.relay_url_for: Callable[[str], str] = lambda machine: ""
        #: async () -> [machine names] — the other backends on our relay
        #: (RelayUplink.peer_list); None when no uplink or an old relay.
        self.peer_lister: Optional[Callable] = None
        #: async (sender session, board status) -> [session names]: the
        #: assignees of the issues in that status on the board the sender's
        #: directory files on. Set by the daemon entrypoint, which owns the
        #: board; None means ``to`` selectors are refused (see
        #: :data:`AUDIENCE_SELECTORS`).
        self.audience_resolver: Optional[Callable] = None
        #: The approval gate a send to many sessions waits behind
        #: (claunch-gaz90, :mod:`broadcast_gate`); None = not gated.
        self.broadcast_gate = None
        #: How often (seconds) a policy-enabled primary syncs each guest even
        #: with nothing to send, so activity reports stay fresh.
        self.report_interval: float = 10.0
        #: Invite tickets expire after this many seconds (pre-approval only;
        #: see "Membership-first joining" in docs/mesh-design.md).
        self.invite_ttl: float = 86400.0
        #: Our own outbound join requests awaiting the primary's decision,
        #: request_id -> {request_id, mesh, primary, reply_token, session,
        #: handle, role, requested_at}. Durable (outgoing_joins.json) so a
        #: grant that arrives after a restart still finds its request.
        self._outgoing: Dict[str, dict] = {}
        #: Meshes other daemons offered to this one (``invited`` visibility),
        #: "mesh@machine" -> {mesh, machine, token, project, offered_at}.
        #: Durable (mesh_offers.json): an offer is pushed once, and a daemon
        #: that restarts must still list it.
        self._offers: Dict[str, dict] = {}
        #: Local key -> directory, for a mesh whose directory is not its key
        #: (see _mesh_dir).
        self._dirs: Dict[str, Path] = {}

    @property
    def machine(self) -> str:
        return self._machine

    @machine.setter
    def machine(self, value: str) -> None:
        """Our relay name. The uplink resolves it *after* ``load_all``, so
        every mesh's ``me`` (and with it its rank) is refreshed here."""
        self._machine = str(value or "")
        if self._machine == LOCAL_HOST:
            log.warning(
                "relay name %r is reserved for addresses (mesh@local means "
                "this daemon) — peers cannot address this daemon's meshes",
                LOCAL_HOST,
            )
        for mesh in self._meshes.values():
            # An empty relay name never *erases* a remembered identity: a
            # federated mesh keeps the rank it was written with until the
            # uplink offers a real name (possibly a renamed one).
            if self._machine:
                if mesh.me and mesh.me != self._machine and mesh.peers:
                    try:
                        self._renamed_self(mesh, mesh.me, self._machine)
                    except MeshError as exc:
                        log.error(
                            "mesh %r: cannot take the new relay name %r: %s",
                            mesh.name, self._machine, exc,
                        )
                mesh.me = self._machine
            self._migrate_v2(mesh)

    def _adopt_link_strategy(self, mesh: Mesh, doc, peer: str = "") -> bool:
        """Take the authority's link strategy from a grant, join answer or
        sync payload. A payload from a daemon that predates strategies
        carries ``member_edges`` instead; that table is not adopted (its
        weight is what strategies replaced), so such a mirror keeps the
        strategy it has until its authority is upgraded."""
        if not isinstance(doc, dict):
            return False
        raw = doc.get("link_strategy")
        if isinstance(raw, dict):
            mesh.link_strategy = mesh_strategy.strategy_from_dict(raw)
            return True
        if isinstance(doc.get("member_edges"), dict):
            who = str(peer or "the authority")
            key = (mesh.name, who)
            if key not in self._old_protocol_peers:
                self._old_protocol_peers.add(key)
                log.warning(
                    "mesh %r: peer %s runs the old member-graph protocol "
                    "(member_edges, no link_strategy); its table is ignored and "
                    "reach here follows this daemon's link strategy until it is "
                    "upgraded", mesh.name, who,
                )
        return False

    def _bind_kin(self, mesh: Mesh) -> None:
        """Give ``mesh`` its view of the session tree (:attr:`Mesh.kin`)."""
        mesh.kin = lambda a, b, _mesh=mesh: self._kin_pair(_mesh, a, b)
        mesh.kin_pairs = lambda handles, _mesh=mesh: self._kin_keys(_mesh, handles)
        mesh.lineage_facts = (
            lambda handles=None, _mesh=mesh: self._member_facts(_mesh, handles)
        )

    def _member_facts(
        self, mesh: Mesh, handles: Optional[Iterable[str]] = None
    ) -> Dict[str, MemberFacts]:
        """Lineage and roles for ``handles`` (every member when None), the
        facts :attr:`Mesh.link_strategy` decides from.

        A local member's parent is its nearest *enrolled* ancestor
        (:meth:`_local_lineage`, read for just these handles) and an empty
        parent is told apart as root or orphan by :meth:`_orphan_of`; a guest's
        member takes the parent its daemon reported (``remote_lineage``).
        """
        members = mesh.members
        wanted = list(members) if handles is None else [
            h for h in dict.fromkeys(handles) if h in members
        ]
        by_session: Optional[Dict[str, str]] = None
        index_key = (mesh.roster_version, len(members), mesh.me, self.machine)
        cached = self._facts_index.get(mesh.name)
        if cached is not None and cached[0] == index_key:
            by_session = cached[1]
        out: Dict[str, MemberFacts] = {}
        for handle in wanted:
            member = members[handle]
            roles = tuple(member.roles)
            if not member.session or not self._is_local(mesh, member):
                parent = mesh.remote_lineage.get(handle)
                out[handle] = MemberFacts(
                    parent=parent if parent in members else None, roles=roles,
                )
                continue
            if by_session is None:
                by_session = {
                    m.session: h for h, m in members.items()
                    if m.session and self._is_local(mesh, m)
                }
                self._facts_index[mesh.name] = (index_key, by_session)
            try:
                ancestors = self.manager.ancestors(member.session)
            except Exception:  # noqa: BLE001 -- a test double without a tree
                ancestors = []
            parent = next(
                (
                    by_session[name] for name in ancestors
                    if by_session.get(name, handle) != handle
                ),
                None,
            )
            out[handle] = MemberFacts(
                parent=parent,
                orphan_of=self._orphan_of(member, parent),
                roles=roles,
            )
        return out

    def _kin_keys(self, mesh: Mesh, handles: Iterable[str]) -> Optional[Set[str]]:
        """Every pair among ``handles`` that :meth:`_kin_pair` answers True
        for, as :meth:`Mesh.member_key` strings -- one pass over the roster
        instead of one lineage lookup per pair (claunch-1o4bz.1).

        None for a manager that cannot name a session's parent (a test
        double): the caller then asks :meth:`_kin_pair` pair by pair.
        """
        parent_of = getattr(self.manager, "session_parent", None)
        if parent_of is None:
            return None
        by_session: Dict[str, List[str]] = {}
        for handle in handles:
            member = mesh.members.get(handle)
            if member is None or not member.session:
                continue
            if not self._is_local(mesh, member):
                continue
            by_session.setdefault(member.session, []).append(handle)
        keys: Set[str] = set()
        for session, kids in by_session.items():
            parent = parent_of(session)
            if not parent or parent == session:
                continue
            for up in by_session.get(parent, ()):
                for kid in kids:
                    if kid != up:
                        keys.add(Mesh.member_key(kid, up))
        return keys

    def _kin_pair(self, mesh: Mesh, a: str, b: str) -> bool:
        """Whether members ``a`` and ``b`` run sessions that are a direct
        parent/child pair here (:meth:`SessionManager.direct_kin`).

        Local members only: another daemon's session is not in this tree,
        and a guest's handle that happens to equal a local session name must
        not borrow that session's lineage.
        """
        ma, mb = mesh.members.get(a), mesh.members.get(b)
        if ma is None or mb is None or not ma.session or not mb.session:
            return False
        if not (self._is_local(mesh, ma) and self._is_local(mesh, mb)):
            return False
        return self._session_kin(ma.session, mb.session)

    def _session_kin(self, a: str, b: str) -> bool:
        """:meth:`SessionManager.direct_kin`, or False for a manager that has
        no tree to ask (a test double)."""
        direct_kin = getattr(self.manager, "direct_kin", None)
        return bool(direct_kin and direct_kin(a, b))

    def _is_local(self, mesh: Mesh, member: Member) -> bool:
        """Whether ``member``'s session lives on THIS daemon.

        The roster is absolute (v2): the primary's own members carry
        ``machine == ""``, guest members carry their guest's machine name. On
        a mirror, only members stamped with our machine are ours.

        "Our machine" is ``mesh.me`` until the uplink names this daemon:
        ``machine`` is blank between ``load_all`` and the relay handshake
        (``daemon/__main__.py``), and ``_load`` already falls back to the
        ``self`` written in ``mesh.json`` so rank — and therefore
        ``primary`` — is right before that. Comparing against the blank
        ``machine`` instead read every row the roster had stamped with our
        own name as another daemon's, and a local ``mesh send`` as that
        member was refused with "lives on <our own name>" (claunch-pbn2e).
        """
        me = self.machine or mesh.me
        if mesh.primary:
            return bool(me) and member.machine == me
        return member.machine in ("", me)

    #: Same question, asked from outside. The rule above is subtle enough
    #: (blank machine means two different things either side of `primary`)
    #: that a caller reimplementing it would get it wrong on a mirror.
    is_local_member = _is_local

    def machine_name(self, mesh: Mesh, member: Member) -> str:
        """The daemon name to PRINT for ``member`` — "" when it is this one.

        ``Member.machine`` is not readable on its own for this: a blank means
        "the primary's own" on a mirror and "not stamped yet" on the
        authority, so the question has to go through :meth:`_is_local` first.
        """
        if self._is_local(mesh, member):
            return self.machine or ""
        return member.machine or ""

    def meshes_for_session(self, session: str) -> List[dict]:
        """Every mesh THIS daemon's ``session`` is a member of, as
        ``{mesh, handle, role, joined_at, members}``.

        The roster is keyed by handle, and a handle on a mirrored mesh may
        name a session on another machine — so locality is decided by
        :meth:`_is_local`, not by the session name alone.

        Rows come from :meth:`_session_index`, rebuilt only after a roster
        change; locality and every field are read live, so a member's
        machine, role or a mesh's rank moving needs no invalidation. Callers
        ask this for every session in the registry (the observer snapshot:
        ~4k sessions over 62 meshes and ~3.8k members): scanning every
        sorted roster per call held the event loop 1-14s (claunch-rdhhq).
        """
        out: List[dict] = []
        for mesh, member in self._session_index().get(session, ()):
            if self._is_local(mesh, member):
                out.append(
                    {
                        "mesh": mesh.name,
                        "handle": member.handle,
                        "role": member.role,
                        "subroles": list(member.subroles),
                        "roles": member.roles,
                        "auto_subroles": dict(member.auto_subroles),
                        "declined": list(member.declined),
                        "joined_at": member.joined_at,
                        "members": len(mesh.members),
                        **({"parent_channel": list(mesh.parent_channel)}
                           if mesh.parent_channel else {}),
                    }
                )
        return out

    def candidate_meshes(self, session: str) -> List[dict]:
        """Every mesh this daemon could add ``session`` to, as
        ``{name, project, member_count, joined, handle}``.

        This is the list a create form offers beside the main mesh pick
        (claunch-lrdva), and it is read from the same roster the create reads
        a requested name against — so a name chosen here cannot be one the
        create would refuse as unknown.

        ``joined`` is what the caller usually wants to know: the extras exist
        to put a child in a team its parent already works in. ``handle`` is
        the caller's own handle in that mesh when it has one, so that a form
        can say the child will answer to the same name there.

        Sorted by name, like :meth:`list`, because a form's rows should not
        reorder when the roster is rebuilt.
        """
        mine = {
            row["mesh"]: row
            for row in self.meshes_for_session(session)
        }
        out: List[dict] = []
        for mesh in self.list():
            row = mine.get(mesh.name)
            out.append(
                {
                    "name": mesh.name,
                    "project": mesh.project or projects.DEFAULT,
                    "member_count": len(mesh.members),
                    "joined": row is not None,
                    "handle": (row or {}).get("handle", ""),
                }
            )
        return out

    def _session_index(self) -> Dict[str, List[Tuple[Mesh, Member]]]:
        """session -> [(mesh, member)] for every roster row, in the order
        :meth:`meshes_for_session` has always answered in (meshes by key,
        then handles sorted). Rebuilt when :attr:`_Roster.epoch` moved since
        the last build: a join, leave, rename, roster adoption, a member's
        session changing, or a mesh created or dropped. Locality is not
        part of it -- the caller decides that per row, live."""
        epoch = _Roster.epoch
        if self._session_rows_epoch != epoch:
            rows: Dict[str, List[Tuple[Mesh, Member]]] = {}
            for mesh in self.list():
                members = mesh.members
                for handle in sorted(members):
                    member = members[handle]
                    rows.setdefault(member.session, []).append((mesh, member))
            self._session_rows = rows
            self._session_rows_epoch = epoch
        return self._session_rows

    # ------------------------------------------------------------------ #
    # backpressure
    # ------------------------------------------------------------------ #
    def backpressure(self, mesh: Mesh) -> dict:
        """This mesh's backpressure settings: ``{enabled, inbox_max,
        min_gap, retry_after}``.

        Read defensively rather than indexed: a ``mesh.json`` written before
        the section existed has no ``backpressure`` key, and a delivery
        worker must not raise over a config that is merely old.
        """
        pol = mesh.policy.get("backpressure") or {}
        try:
            return {
                "enabled": bool(pol.get("enabled", False)),
                "inbox_max": max(0, int(pol.get("inbox_max", 0) or 0)),
                "min_gap": max(0.0, float(pol.get("min_gap", 0.0) or 0.0)),
                "retry_after": max(0.0, float(pol.get("retry_after", 0.0) or 0.0)),
            }
        except (TypeError, ValueError):
            return {
                "enabled": False, "inbox_max": 0,
                "min_gap": 0.0, "retry_after": 0.0,
            }

    def inbox_depth(self, mesh: Mesh, handle: str) -> Optional[int]:
        """Undelivered messages waiting for ``handle`` — or None if this
        daemon cannot know.

        For a LOCAL member it is the same list delivery is about to type in
        (:meth:`Mesh.pending`), so the door and the worker agree by
        construction. For a member hosted elsewhere the cursor lives on that
        daemon and the freshest reading we have is the one its sync ack
        piggybacked (``remote_activity``) — lagged by up to a sync interval,
        which makes the cap soft there rather than exact. None (a member we
        have never had a report for) is NOT congestion: refusing on an
        absence of evidence would cut a peer off for being new.
        """
        member = mesh.members.get(handle)
        if member is None:
            return None
        if self._is_local(mesh, member):
            return len(mesh.pending(handle))
        depth = (mesh.remote_activity.get(handle) or {}).get("pending")
        if isinstance(depth, bool) or not isinstance(depth, (int, float)):
            return None
        return max(0, int(depth))

    def countable_inbox(self, mesh: Mesh, handle: str) -> Optional[int]:
        """:meth:`inbox_depth` minus mail that has aged past
        ``ack_timeout.door_secs`` — what the DOOR actually weighs.

        The cap exists to stop a fan-in arriving faster than a terminal can
        read. That is a statement about RECENT pressure, but the depth it
        was measured against is a total, and the two only agree while the
        queue is draining. When it is not draining — the member's session
        exited, so delivery holds its cursor and returns (see the delivery
        worker) — the total never falls again, and the door that was meant
        to pace a burst becomes a wall nothing can take down. A leader then
        cannot address that handle for the rest of the mesh's life, and the
        bounce it reads ("wait about 90s and re-send") is advice that will
        never once come true.

        So mail past ``door_secs`` stops being weighed. It is NOT dropped —
        it stays queued and still lands if the session is respawned, which
        is a contract of its own — it just stops holding the door shut
        against everybody who came later.

        What that leaves is a leaky bucket, and for a terminal that is
        merely slow the leak is the point: the queue drains, so the aging
        only forgives pressure that is already gone. For a terminal that is
        not reading at all it was a bucket with no bottom — ``inbox_max``
        more messages per ``door_secs``, without end, because nothing
        consumed them. So :meth:`congested_recipients` weighs those
        receivers on the true depth instead, and the aging here governs
        LIVE receivers alone: the ones whose queue it was ever about.

        Remote members are returned unaged: their queue lives on their own
        daemon and all we hold is a depth it piggybacked on a sync ack, with
        no per-message timestamps to age. That daemon applies its own door
        to its own members, which is where the per-message evidence is.
        """
        depth = self.inbox_depth(mesh, handle)
        if depth is None:
            return None
        secs = mesh.ack_timeout()["door_secs"]
        if not secs:
            return depth
        member = mesh.members.get(handle)
        if member is not None and not self._is_local(mesh, member):
            return depth
        now = datetime.now(timezone.utc)
        fresh = 0
        for msg in mesh.pending(handle):
            age = _age_secs(msg.get("ts"), now)
            # Undatable mail is counted, for the same reason the ledger
            # refuses to expire it: the clock may only forgive what it can date.
            if age is None or age < secs:
                fresh += 1
        return fresh

    def receiver_delivery_held(self, mesh: Mesh, handle: str) -> bool:
        """Whether ``handle``'s receiver has explicitly held delivery.

        Local state is authoritative.  For a remote receiver, the primary
        uses the latest activity report, with the same sync-delay limitation
        as :meth:`inbox_depth`.
        """
        member = mesh.members.get(handle)
        if member is None:
            return False
        if not self._is_local(mesh, member):
            return bool(
                (mesh.remote_activity.get(handle) or {}).get("delivery_hold")
            )
        try:
            session = self.manager.get(member.session)
        except ManagerError:
            return False
        held = getattr(session, "delivery_held", None)
        return bool(
            not getattr(session, "exited", False)
            and callable(held)
            and held()
        )

    def congested_recipients(
        self, mesh: Mesh, recipients: Iterable[str]
    ) -> List[dict]:
        """Which of ``recipients`` are too far behind to accept another
        message, as ``{handle, queued, inbox_max, retry_after, remote}``.

        One cap — ``backpressure.inbox_max`` — weighed against one of two
        depths, and the receiver's state picks which. A receiver that is
        reading is weighed on recent traffic (:meth:`countable_inbox`); a
        receiver whose queue cannot drain at all is weighed on the true
        depth, so mail that has aged out of the traffic window still counts
        against it. The second group is an explicit delivery hold, and a
        session that has exited or left the registry — the states
        :meth:`stranded_recipients` reports, which are the states
        :meth:`_deliver_to` refuses to deliver into.

        The refusal is not a loss of the message's purpose: ``_send_core``
        records it on the sender's own loop ledger, where a re-briefing
        hands it back. What it costs is the queue-until-respawn contract
        past the cap, and what it buys is a sender that is told so while it
        can still act.

        ``reason`` names which wall was hit, because the remedies differ:
        ``delivery_hold`` (a person resumes delivery), ``exited`` (respawn
        the session) and ``missing`` (nothing can revive it). All three
        carry ``retry_after: 0.0`` — waiting alone never opens them, and a
        sender told to wait 90s for a door that time does not open spends
        every later turn on the same bounce.
        """
        bp = self.backpressure(mesh)
        # ``inbox_max: 0`` and ``enabled: false`` are documented as "no
        # door, unbounded queueing again" (mesh_policy.default_policy), so
        # there is nothing to weigh against.
        if not (bp["enabled"] and bp["inbox_max"]):
            return []
        # Materialised because it is walked twice, and the parameter is an
        # Iterable: a generator would be empty by the time the loop runs.
        recipients = list(recipients)
        # One pass for the whole batch: the call walks every recipient, so
        # asking it per handle inside the loop would make this quadratic.
        stranded = {
            e["handle"]: str(e.get("state") or "exited")
            for e in self.stranded_recipients(mesh, recipients)
        }
        out: List[dict] = []
        for handle in recipients:
            depth = self.inbox_depth(mesh, handle)
            reason = (
                "delivery_hold"
                if self.receiver_delivery_held(mesh, handle)
                else stranded.get(handle)
            )
            # WHICH depth the door weighs is the whole of it, and the
            # receiver's state picks it.
            #
            # For a receiver that is reading, aging past ``door_secs`` is
            # right: its queue drains, so old mail is pressure that has
            # already gone, and weighing it would shut the door over a burst
            # that is over. Weighed on the countable depth, REPORTED on the
            # true one — the sender is refused for recent pressure, but what
            # is waiting for that terminal is the number it needs to see.
            #
            # For a receiver that is not reading at all — an explicit
            # delivery hold, or a session that exited — nothing consumes the
            # queue, so nothing about it is stale and the aging had no
            # meaning to supply. It only reopened the door once per
            # ``door_secs``, forever, and the backlog grew without a
            # ceiling: the 45-deep queue that led here, which a respawn
            # would have typed into that terminal in ONE block. Those
            # receivers are weighed on the true depth, so the cap the
            # operator set is the cap that holds.
            weighed = depth if reason else self.countable_inbox(mesh, handle)
            if weighed is None or weighed < bp["inbox_max"]:
                continue
            member = mesh.members.get(handle)
            entry = {
                "handle": handle,
                "queued": depth if depth is not None else weighed,
                "inbox_max": bp["inbox_max"],
                "retry_after": 0.0 if reason else bp["retry_after"],
                "remote": bool(
                    member is not None and not self._is_local(mesh, member)
                ),
            }
            if reason:
                entry["reason"] = reason
            out.append(entry)
        return out

    def _record_refusal(self, mesh: Mesh, handle: str, sender: str) -> None:
        """Remember that ``sender`` was turned away from ``handle``.

        The refusal is the only trace a bounce leaves on this side — the
        message was never appended, so the log cannot show it, and the
        sender's own terminal is the only other place it is written down.
        Without this the dashboard would show a terminal with an empty
        backlog and no way to tell that the emptiness IS the mesh holding
        the door shut.
        """
        st = mesh.activity.setdefault(handle, {"anchor": time.monotonic()})
        rec = st.setdefault("refused", [])
        rec.append({"at": time.monotonic(), "from": sender})
        del rec[:-_REFUSED_KEEP]

    def refusals(self, mesh: Mesh, handle: str) -> List[dict]:
        """Recent refusals against ``handle``, oldest first, window-trimmed.

        Trimmed on read rather than on a timer: nothing else wakes for a
        refusal, and a list nobody is looking at does not need to be tidy.
        """
        st = mesh.activity.get(handle) or {}
        rec = st.get("refused") or []
        now = time.monotonic()
        keep = [r for r in rec if now - r.get("at", 0.0) <= _REFUSED_WINDOW]
        if len(keep) != len(rec):
            if keep:
                st["refused"] = keep
            else:
                st.pop("refused", None)
        return keep

    def paced_for(self, mesh: Mesh, handle: str) -> float:
        """Seconds left on ``handle``'s delivery pacing gate (0.0 = none).

        The read half of the gate in :meth:`_deliver_to`, so the chip that
        says "paced" and the worker that is pacing cannot disagree.
        """
        bp = self.backpressure(mesh)
        if not bp["enabled"] or not bp["min_gap"]:
            return 0.0
        last = (mesh.activity.get(handle) or {}).get("last_delivered")
        if last is None:
            return 0.0
        return max(0.0, bp["min_gap"] - (time.monotonic() - last))

    def backpressure_for_session(self, session: str) -> dict:
        """What backpressure is doing to ``session`` right now, across every
        mesh it is a member of.

        Aggregated at the top (``queued``/``congested``/``refused``/
        ``paced_for``) because that is the question the header chip asks —
        "is anything being turned away from this terminal, and is delivery
        into it being paced" — and broken out per handle below, because a
        session in two meshes can be congested in one and quiet in the
        other, and the two meshes may be configured differently.
        """
        handles: List[dict] = []
        enabled = False
        queued = refused = 0
        congested = False
        paced = 0.0
        senders: Dict[str, dict] = {}
        now = time.monotonic()
        for mesh in self.list():
            bp = self.backpressure(mesh)
            for handle in sorted(mesh.members):
                member = mesh.members[handle]
                if member.session != session or not self._is_local(mesh, member):
                    continue
                depth = len(mesh.pending(handle))
                gate = self.paced_for(mesh, handle)
                recs = self.refusals(mesh, handle)
                # Asked of the door itself rather than recomputed here. This
                # was a second copy of the rule, comparing the full depth
                # against the cap while the door weighed the aged one, so the
                # two disagreed for exactly the backlogs a reader looks at:
                # the 45-deep queue that led to this change was reported
                # "congested, cap 4" by this call while the door was in fact
                # letting four more in per ``door_secs``.
                hot = bool(self.congested_recipients(mesh, [handle]))
                enabled = enabled or bp["enabled"]
                queued += depth
                refused += len(recs)
                congested = congested or hot
                paced = max(paced, gate)
                for r in recs:
                    who = str(r.get("from") or "?")
                    ent = senders.setdefault(
                        who, {"from": who, "count": 0, "ago": None}
                    )
                    ent["count"] += 1
                    ago = max(0.0, now - r.get("at", now))
                    if ent["ago"] is None or ago < ent["ago"]:
                        ent["ago"] = ago
                handles.append(
                    {
                        "mesh": mesh.name,
                        "handle": handle,
                        "queued": depth,
                        "congested": hot,
                        "paced_for": gate or None,
                        "refused": len(recs),
                        **bp,
                    }
                )
        return {
            "enabled": enabled,
            "queued": queued,
            "congested": congested,
            # The cap that is actually biting, so a chip can say "4/4"
            # without walking ``handles`` itself: the congested handle's own
            # cap when one is congested (that is the number being hit), the
            # loosest configured cap otherwise (nothing is being hit, and
            # the roomiest room is the honest headline).
            "inbox_max": max(
                [h["inbox_max"] for h in handles if h["congested"]]
                or [h["inbox_max"] for h in handles]
                or [0]
            ),
            "paced_for": paced or None,
            "refused": refused,
            # Who is being turned away, worst offender first — the answer to
            # "who is flooding this session", which is why a person opens
            # this panel at all.
            "refused_from": sorted(
                senders.values(), key=lambda e: (-e["count"], e["from"])
            ),
            "handles": handles,
        }

    def queued_for_session(self, session: str) -> List[dict]:
        """Messages accepted for ``session``'s handles but not yet typed into
        its terminal — the delivery worker's backlog, re-derived exactly the
        way :meth:`_deliver_to` derives it (:meth:`Mesh.pending`), so this
        view cannot disagree with what the worker is about to type in.

        Each entry carries the recipient's OWN slice of the body (see
        :func:`recipient_body`), clipped the way delivery clips it, and how
        long that handle's backlog has been waiting (``held_for``, seconds).
        Ordered oldest first — the order delivery will type them.
        """
        out: List[dict] = []
        now = time.monotonic()
        for mesh in self.list():
            for handle in sorted(mesh.members):
                member = mesh.members[handle]
                if member.session != session or not self._is_local(mesh, member):
                    continue
                first = mesh._first_pending.get(handle)
                for m in mesh.pending(handle):
                    body = recipient_body(m, handle)
                    if len(body) > MAX_DELIVERY_BODY:
                        body = body[:MAX_DELIVERY_BODY] + " …[clipped]"
                    out.append(
                        {
                            "mesh": mesh.name,
                            "handle": handle,
                            "id": m.get("id"),
                            "ts": m.get("ts"),
                            "from": m.get("from"),
                            "type": msg_type_for(m, handle),
                            "reply_to": m.get("reply_to"),
                            "body": body,
                            "held_for": (now - first) if first is not None else None,
                        }
                    )
        out.sort(key=lambda e: str(e.get("ts") or ""))
        return out

    async def flush_session(self, session: str) -> dict:
        """Type ``session``'s held backlog in now, at a human's say-so.

        The write half of :meth:`queued_for_session`, and the answer to the
        one thing the queued banner could previously only describe: a message
        is sitting there because the agent is mid-turn (or a keyboard is
        live), and the operator can see it is not going to matter — but the
        daemon still waits out ``busy_hold`` because it cannot know that.

        What this drops is every hold a person is in a position to overrule:
        the idle-gate in :meth:`_deliver_to`, the pinned hold ahead of it,
        and — through ``force`` — the keyboard holds inside
        :meth:`Session.deliver`, where the wait shortens and an unsent line
        is submitted ahead of the delivery instead of refusing it. Nobody's
        line is eaten: it goes to the agent first, as its own message.

        The one hold that stays is :meth:`Session._await_readable`. A TUI
        that has not mounted its input yet is not somebody holding the
        message back, and typing into it does not deliver the message
        sooner, it delivers a broken one — typed into nothing, or typed and
        never submitted. That wait is bounded and ends by itself.

        Returns ``{"flushed": n, "handles": [...]}`` — how many messages went
        in and to which handles, so the caller can say what happened rather
        than assert that something did. An exited or busy-forever session
        simply flushes nothing, which is the honest answer.
        """
        flushed = 0
        handles: List[str] = []
        for mesh in self.list():
            for handle in sorted(mesh.members):
                member = mesh.members[handle]
                if member.session != session or not self._is_local(mesh, member):
                    continue
                waiting = len(mesh.pending(handle))
                if not waiting:
                    continue
                await self._deliver_to(mesh, member, force=True)
                # Delivery is best-effort: it advances the cursor only when
                # the paste landed, so re-reading the backlog is what tells
                # us whether it did — never the fact that we asked.
                went = waiting - len(mesh.pending(handle))
                if went > 0:
                    flushed += went
                    handles.append(f"{handle}@{mesh.name}")
        return {"flushed": flushed, "handles": handles}

    def discard_queued(
        self,
        session: str,
        msg_id: str,
        *,
        mesh_name: Optional[str] = None,
        handle: Optional[str] = None,
    ) -> dict:
        """Delete one held message from ``session``'s backlog, at a human's
        say-so, so that it is never typed into the terminal.

        The other answer to a row in the queued strip: "deliver now" types the
        backlog in, this takes one message out of it. Only a message that is
        in :meth:`queued_for_session` right now can be deleted — one that has
        already gone in is the agent's to read, and an id that was never
        queued for this session is refused rather than remembered, since it
        would install a suppression nothing could ever clear. ``mesh_name``
        and ``handle`` narrow the match when the session holds several
        handles; without them every handle of the session holding that id is
        cleared, which is what a person deleting "this message" means.

        The log itself is untouched: the message stays in the mesh history
        and is still delivered to every other recipient it was addressed to.
        Returns ``{"discarded": [{mesh, handle, id}, ...]}``.
        """
        msg_id = str(msg_id)
        hits: List[dict] = []
        for mesh in self.list():
            if mesh_name is not None and mesh.name != mesh_name:
                continue
            touched = False
            for h in sorted(mesh.members):
                if handle is not None and h != handle:
                    continue
                member = mesh.members[h]
                if member.session != session or not self._is_local(mesh, member):
                    continue
                if not any(m.get("id") == msg_id for m in mesh.pending(h)):
                    continue
                mesh.discarded.setdefault(h, set()).add(msg_id)
                if not mesh.pending(h):
                    mesh._first_pending.pop(h, None)
                hits.append({"mesh": mesh.name, "handle": h, "id": msg_id})
                touched = True
            if touched:
                self._persist_cursors(mesh)
        if not hits:
            raise MeshError(
                f"message {msg_id!r} is not queued for session {session!r}"
            )
        log.info(
            "session %r: deleted queued message %r (%s)", session, msg_id,
            ", ".join(f"{e['handle']}@{e['mesh']}" for e in hits),
        )
        return {"discarded": hits}

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    def _mesh_root(self) -> Path:
        return self._root if self._root is not None else paths.mesh_root()

    def _mesh_dir(self, name: str) -> Path:
        """Where mesh ``name`` (its local key) lives on disk. Normally the
        key itself; a mirror whose directory could not be moved to its
        address key keeps the directory it was loaded from."""
        pinned = self._dirs.get(name)
        return pinned if pinned is not None else self._mesh_root() / name

    def load_all(self) -> None:
        root = self._mesh_root()
        if not root.is_dir():
            return
        for entry in sorted(root.iterdir()):
            if not (entry / "mesh.json").is_file():
                continue
            if _RETIRED_RE.search(entry.name):
                continue  # a deleted mesh's history, kept but not mounted
            try:
                mesh = self._load(entry)
            except (OSError, ValueError, KeyError) as exc:
                log.warning("skipping unreadable mesh %r: %s", entry.name, exc)
                continue
            # Key by the mesh's OWN name, never the directory's. They agree
            # for a live mesh, and when they do not the mesh is reachable in
            # the listing but not by name — every lookup answers "no mesh
            # named ...", including the delete that would clear it.
            if mesh.name in self._meshes:
                log.warning(
                    "mesh %r: %r also claims that name — ignoring the second",
                    mesh.name, str(entry),
                )
                continue
            self._meshes[mesh.name] = mesh
            self._bind_kin(mesh)
            if entry.name != mesh.name:
                # A mirror written before addresses lives under its bare
                # name; its key is now name@origin. Move it so a local mesh
                # of the same name can be created beside it.
                target = self._mesh_dir(mesh.name)
                try:
                    if target.exists():
                        raise OSError(f"{target} already exists")
                    entry.rename(target)
                    log.info("mesh %r: moved %s -> %s", mesh.name, entry.name,
                             target.name)
                except OSError as exc:
                    log.warning("mesh %r: keeping %s (%s)", mesh.name, entry, exc)
                    self._dirs[mesh.name] = entry
            if getattr(mesh, "_origin_migrated", False) or getattr(
                mesh, "link_strategy_migrated", None
            ):
                self._persist_def(mesh)
        outgoing_path = root / "outgoing_joins.json"
        if outgoing_path.is_file():
            try:
                records = json.loads(outgoing_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                records = []
            for rec in records if isinstance(records, list) else []:
                if isinstance(rec, dict) and rec.get("request_id"):
                    self._outgoing[str(rec["request_id"])] = rec
        offers_path = root / "mesh_offers.json"
        if offers_path.is_file():
            try:
                offers = json.loads(offers_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                offers = []
            for rec in offers if isinstance(offers, list) else []:
                if isinstance(rec, dict) and rec.get("mesh") and rec.get("machine"):
                    self._offers[f"{rec['mesh']}@{rec['machine']}"] = rec

    def start(self) -> None:
        """Spawn delivery workers (requires a running event loop)."""
        self._started = True
        # Definition writes move behind their own thread from here on: a
        # sync carrying the whole roster rewrote a megabytes-large mesh.json
        # on the loop (claunch-noib2). Boot-time persists (load_all's
        # migrations) ran before this and stay synchronous.
        if self._defs is None:
            self._defs = mesh_defs.DefWriter()
            self._defs.start()
        for name in self._meshes:
            self._ensure_worker(name)
        if self._sweeper is None:
            self._sweeper = asyncio.ensure_future(self._park_sweeper())

    def flush_defs(self, timeout: float = mesh_defs.FLUSH_TIMEOUT) -> bool:
        """Wait for definition writes that have been handed to the writer.

        For a caller that reads ``mesh.json`` right after a change (a test),
        a shutdown (which is a restart's last write), or a directory move.
        Returns ``True`` when nothing is left pending.
        """
        writer = self._defs
        return True if writer is None else writer.flush(timeout)

    async def shutdown(self) -> None:
        # Before the delivery workers stop: their last state changes are
        # definition writes too, and the successor boots from this file.
        writer, self._defs = self._defs, None
        if writer is not None:
            await asyncio.to_thread(writer.close)
        sweeper, self._sweeper = self._sweeper, None
        tasks = list(self._workers.values())
        if sweeper is not None:
            tasks.append(sweeper)
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._workers.clear()
        self._parked.clear()

    # ------------------------------------------------------------------ #
    # registry operations
    # ------------------------------------------------------------------ #
    def create(self, name: str, *, project: str = "") -> Mesh:
        """Create a mesh, filed under ``project`` (blank = the default).

        An unknown project is refused rather than recorded: a mesh filed
        under a name the registry does not know would be reachable from no
        project's listing, which is the one failure the tier exists to
        prevent.
        """
        name = (name or "").strip()
        if not _NAME_RE.match(name):
            raise MeshError(
                f"invalid mesh name {name!r}: use letters, digits, '.', '_' or '-'"
            )
        if name in self._meshes:
            raise MeshConflict(f"mesh {name!r} already exists")
        try:
            project = projects.require(project).name
        except projects.ProjectError as exc:
            raise MeshError(str(exc)) from None
        mesh = Mesh(name, me=self.machine, project=project)
        self._meshes[name] = mesh
        self._bind_kin(mesh)
        self._persist_def(mesh)
        self._ensure_worker(name)
        return mesh

    def get(self, name: str) -> Mesh:
        """Resolve a mesh reference (docs/mesh-design.md "Mesh addresses").

        ``dev@pca`` is the mesh ``dev`` created on ``pca``; ``dev@local`` (or
        ``dev@<this daemon>``) is ours. The ``@local`` may be left off, which
        is every reference written before addresses existed: a bare ``dev``
        is ours if we have one, else the one mirror named ``dev`` — and an
        error naming the candidates when there are several, rather than a
        guess.
        """
        ref = (name or "").strip()
        hit = self._find(ref)
        if hit is None:
            raise MeshError(f"no mesh named {ref!r}")
        return hit

    def address(self, mesh: Mesh) -> str:
        """The mesh's global address, ``name@creator`` — ours spelled with
        our relay name (``@local`` before we have one)."""
        return f"{mesh.wire_name}@{mesh.origin or self.machine or LOCAL_HOST}"

    def _is_me(self, host: str) -> bool:
        return host == LOCAL_HOST or (bool(self.machine) and host == self.machine)

    def _find(self, ref: str) -> Optional[Mesh]:
        """:meth:`get` without the not-found error (an ambiguous bare name
        still raises: answering None there would read as "absent")."""
        hit = self._meshes.get(ref)
        if hit is not None:
            return hit
        base, sep, host = ref.partition("@")
        if sep:
            if self._is_me(host):
                hit = self._meshes.get(base)
                return hit if hit is not None and not hit.origin else None
            # Addressed by the daemon holding authority now rather than the
            # one that created it (phase 7 moves authority).
            moved = [
                m for m in self._meshes.values()
                if m.wire_name == base and m.origin and host in m.peers
            ]
            return moved[0] if len(moved) == 1 else None
        same = [m for m in self._meshes.values() if m.wire_name == ref]
        if len(same) == 1:
            return same[0]
        if same:
            raise MeshError(
                f"{len(same)} meshes are named {ref!r} here — say which: "
                + ", ".join(sorted(m.name for m in same))
            )
        return None

    def _inbound(
        self, name: str, machine: str, token: str = "", *,
        authority: bool = False,
    ) -> Mesh:
        """The local mesh a peer call names by its wire name.

        Peers speak bare names (the protocol predates addresses), so with a
        local ``dev`` and a mirror ``dev@pca`` the caller picks by the link
        it authenticates on: the mesh whose link to ``machine`` expects
        ``token``. The token check that follows in every handler is what
        admits the call; this only chooses which mesh to check it against.
        ``authority`` prefers a mesh we are the authority of (a join request
        from a daemon not linked yet).
        """
        cands = [m for m in self._meshes.values() if m.wire_name == name]
        if not cands:
            raise MeshError(f"no mesh named {name!r}")
        if len(cands) == 1:
            return cands[0]
        if token:
            for m in cands:
                link = m.links.get(machine)
                if link and secrets.compare_digest(
                    str(token).encode("utf-8"),
                    str(link.get("token_in") or "").encode("utf-8"),
                ):
                    return m
        linked = [m for m in cands if machine in m.links]
        if len(linked) == 1:
            return linked[0]
        if authority:
            for m in cands:
                if not m.primary and not m.origin:
                    return m
            for m in cands:
                if not m.primary:
                    return m
        for m in cands:
            if m.origin == machine:
                return m
        for m in cands:
            if not m.origin:
                return m
        return cands[0]

    def list(self) -> List[Mesh]:
        return [self._meshes[k] for k in sorted(self._meshes)]

    def delete(self, name: str) -> None:
        mesh = self.get(name)
        # A primary tells its guests so their mirrors are dropped, not
        # orphaned (best-effort — an unreachable guest keeps a dead mirror
        # it can remove locally).
        if not mesh.primary and mesh.links:
            self._notify_unlink_soon(
                mesh.wire_name,
                {m: str(g.get("token_out") or "") for m, g in mesh.links.items()},
            )
        self._drop_mesh(mesh.name)

    def _drop_mesh(self, name: str) -> None:
        mesh = self.get(name)
        task = self._workers.pop(mesh.name, None)
        if task is not None:
            task.cancel()
        self._parked.pop(mesh.name, None)
        del self._meshes[mesh.name]
        # Retire the directory rather than deleting history: rename with a
        # timestamp suffix so a recreated mesh starts clean.
        d = self._mesh_dir(mesh.name)
        self._dirs.pop(mesh.name, None)
        # A pending write would recreate the directory this is retiring.
        self.flush_defs()
        if d.is_dir():
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            try:
                d.rename(d.with_name(f"{mesh.name}.deleted-{stamp}"))
            except OSError:
                pass

    def _notify_unlink_soon(self, name: str, tokens: Dict[str, str]) -> None:
        if self.peer_transport is None:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _notify() -> None:
            for machine, token in tokens.items():
                try:
                    await self.peer_transport(
                        machine,
                        "/peer/mesh/unlink",
                        {"mesh": name, "machine": self.machine, "token": token},
                    )
                except Exception:  # noqa: BLE001 — best-effort only
                    pass

        asyncio.ensure_future(_notify())

    async def join(
        self,
        name: str,
        session: str,
        *,
        handle: str = "",
        role: str = "",
        subroles: Sequence[str] = (),
        code: Optional[str] = None,
    ):
        """Join a local session into a mesh — THE establishment verb.

        ``subroles`` are further roles the member answers for besides
        ``role`` (see :attr:`Member.subroles`); each is resolved through the
        mesh's vocabulary and an unknown one refuses the join like an unknown
        primary role does.

        ``name`` is a mesh name or a global address ``name@machine`` (the
        primary daemon's relay name). For a mesh already known here (owned
        or mirrored) this is a plain member join. For an unknown address it
        *establishes*: with ``code`` (a pre-approval invite ticket) the
        primary grants synchronously — one call creates the mirror, the
        member and the briefing; without a code the request pends on the
        primary for operator approval and a ``{pending, request_id}`` dict
        is returned (the grant arrives later over the relay).
        """
        mesh_name, primary, invite_token = self._parse_addr(name, code)
        # An address names one mesh whichever others share its name: a local
        # ``dev`` and a mirror ``dev@pca`` are two meshes, not a conflict.
        local = self._find(f"{mesh_name}@{primary}" if primary else mesh_name)
        if local is not None:
            return await self._join_local(
                local.name, session, handle=handle, role=role, subroles=subroles
            )
        if not primary or self._is_me(primary):
            raise MeshError(
                f"no mesh named {mesh_name!r} on this daemon — join a remote "
                f"mesh with '{mesh_name}@<machine>', or create it first "
                f"(claunch mesh create {mesh_name})"
            )
        return await self._join_remote(
            mesh_name, primary, invite_token, session,
            handle=handle, role=role, subroles=subroles,
        )

    def _parse_addr(self, name: str, code: Optional[str]):
        """Split ``name[@machine]`` (cross-checked against ``code``'s
        embedded address) -> (mesh_name, primary_machine, invite_token)."""
        name = (name or "").strip()
        mesh_name, _, primary = name.partition("@")
        invite_token = ""
        if code:
            try:
                doc = json.loads(
                    base64.urlsafe_b64decode(code.strip().encode("ascii"))
                )
                code_mesh = str(doc["mesh"])
                code_machine = str(doc["machine"])
                invite_token = str(doc["token"])
            except Exception:
                raise MeshError("invalid invite code") from None
            if mesh_name and mesh_name != code_mesh:
                raise MeshError(
                    f"invite code is for mesh {code_mesh!r}, not {mesh_name!r}"
                )
            if primary and primary != code_machine:
                raise MeshError(
                    f"invite code was minted by {code_machine!r}, not {primary!r}"
                )
            mesh_name = mesh_name or code_mesh
            primary = primary or code_machine
        if not _NAME_RE.match(mesh_name or ""):
            raise MeshError(f"invalid mesh name {mesh_name!r}")
        if primary and not _NAME_RE.match(primary):
            raise MeshError(f"invalid machine name {primary!r}")
        return mesh_name, primary, invite_token

    async def _join_remote(
        self,
        mesh_name: str,
        primary: str,
        invite_token: str,
        session: str,
        *,
        handle: str,
        role: str,
        subroles: Sequence[str] = (),
    ):
        """Establishment join: ask ``primary`` to admit this session.

        The self-declared ``machine`` in the request cannot be verified by
        the callee, but it does not need to be: the grant (with the mesh
        credentials) is delivered via the relay to the *claimed* name, so
        only the daemon actually registered under it can complete the join.
        """
        machine = self._require_machine()
        if primary == machine:
            raise MeshError(
                f"this daemon is {primary!r} but has no mesh named "
                f"{mesh_name!r} — create it first (claunch mesh create "
                f"{mesh_name})"
            )
        if self.peer_transport is None:
            raise MeshError("relay uplink is not running — cannot reach peers")
        try:
            live = self.manager.get(session)
        except ManagerError:
            raise MeshError(
                f"no session named {session!r} on this daemon"
            ) from None
        if live.exited:
            raise MeshError(f"session {session!r} has exited — respawn it first")
        handle = check_handle(handle, session)
        # The mirror this join builds is filed where the session is.
        project = self._session_project(session)
        reply_token = secrets.token_urlsafe(18)
        body = {
            "mesh": mesh_name,
            "machine": machine,
            "session": session,
            "handle": handle,
            "role": role,
            "subroles": list(subroles),
            "reply_token": reply_token,
        }
        if invite_token:
            body["code"] = invite_token
        resp = await self.peer_transport(primary, "/peer/mesh/join_request", body)
        if not isinstance(resp, dict):
            raise MeshError("unexpected response from the primary")
        if resp.get("granted"):
            return self._adopt_grant(
                mesh_name, primary, reply_token, resp.get("grant") or {},
                project=project,
            )
        if resp.get("pending"):
            rid = str(resp.get("id") or "")
            rec = {
                "request_id": rid,
                "mesh": mesh_name,
                "primary": primary,
                "reply_token": reply_token,
                "session": session,
                "handle": handle,
                "role": role,
                "subroles": list(subroles),
                "project": project,
                "requested_at": utcnow(),
            }
            self._outgoing[rid] = rec
            self._persist_outgoing()
            return {
                "pending": True,
                "request_id": rid,
                "mesh": mesh_name,
                "primary": primary,
            }
        raise MeshError("unexpected response from the primary")

    def _adopt_grant(
        self, mesh_name: str, primary: str, reply_token: str, grant: dict,
        *, attach: bool = False, project: str = "",
    ) -> Optional[Member]:
        """Build the mirror + our member from a primary's grant payload.

        ``attach`` is the daemon-level join: the grant carries no member of
        ours, so only the mirror is built and None is returned. Sessions here
        then join it like any mesh already present (``_join_local``).

        ``project`` files the mirror locally (the joining session's project,
        or the one the attach named); the owner's filing is its own business.
        A project deleted while the request pended falls back to the default
        rather than refusing a grant the owner already gave.
        """
        # The mesh's address, as its creator named it: a daemon that took
        # authority over from the creator still grants under the creator's
        # name, so every daemon keys the mirror the same way. A granter that
        # predates addresses sends none — it is the creator as far as we know.
        origin = str(grant.get("origin") or primary)
        if self._is_me(origin):
            raise MeshConflict(
                f"mesh {mesh_name!r} was created on this daemon — it cannot "
                "be mirrored here as well"
            )
        existing = self._meshes.get(f"{mesh_name}@{origin}")
        if existing is not None:
            # Two requests pended side by side (an attach and a session join,
            # or two session joins) and the other grant built the mirror
            # first. Same mesh, same authority: this grant is merged into it.
            if primary not in existing.peers:
                raise MeshConflict(
                    f"mesh {mesh_name}@{origin} appeared here while the join "
                    "was pending — remove it and re-join"
                )
            return self._merge_grant(
                existing, primary, reply_token, grant, attach=attach
            )
        try:
            project = projects.require(project).name
        except projects.ProjectError:
            project = ""
        mesh = Mesh(mesh_name, me=self.machine, origin=origin, project=project)
        # The authority's rank list is authoritative; fall back to a plain
        # two-node order when talking to a daemon that predates phase 7.
        peers = [str(p) for p in (grant.get("peers") or []) if p]
        mesh.peers = peers or [primary]
        if primary not in mesh.peers:  # defensive: rank 0 must be the granter
            mesh.peers.insert(0, primary)
        if mesh.me and mesh.me not in mesh.peers:
            mesh.peers.append(mesh.me)  # never at rank 0 — we are the joiner
        try:
            mesh.authority_epoch = int(grant.get("epoch") or 0)
        except (TypeError, ValueError):
            mesh.authority_epoch = 0
        mesh.links[primary] = {
            "token_out": str(grant.get("token") or ""),
            "token_in": reply_token,
            "created_at": utcnow(),
            "enabled": True,
        }
        # Edges to the other peers, brokered by the authority: with them the
        # newcomer is part of the complete graph from its very first message.
        self._apply_link_grants(mesh, grant.get("links") or [], sender=primary)
        for entry in grant.get("members") or []:
            if isinstance(entry, dict) and entry.get("handle"):
                member = Member.from_dict(entry)
                mesh.members[member.handle] = member
        self._adopt_link_strategy(mesh, grant, peer=primary)
        for m in grant.get("messages") or []:
            if not isinstance(m, dict) or not m.get("id"):
                continue
            mesh.messages.append(m)
            mesh.seen_ids.add(str(m["id"]))
            self._append_log(mesh, m)
        mesh.policy = mesh_policy.load_policy(grant.get("policy"))
        # The vocabulary comes with the grant so a newcomer reads the roster's
        # role names correctly from its very first render, rather than after
        # whatever sync happens to carry the role set next.
        grant_roles = grant.get("roles")
        if isinstance(grant_roles, dict):
            mesh.set_roles_doc(
                mesh_roles.load_override(grant_roles.get("doc")),
                version=grant_roles.get("version"),
            )
        if attach:
            self._meshes[mesh.name] = mesh
            self._bind_kin(mesh)
            self._persist_def(mesh)
            self._persist_cursors(mesh)
            self._ensure_worker(mesh.name)
            self._drop_offer(mesh_name, primary)
            log.info("mesh %r: attached (mirror of %r)", mesh_name, primary)
            return None
        member_doc = grant.get("member") or {}
        member = mesh.members.get(str(member_doc.get("handle") or ""))
        if member is None:
            raise MeshError("grant is missing our member record")
        try:
            cursor = int(grant.get("cursor"))
        except (TypeError, ValueError):
            cursor = len(mesh.messages)
        mesh.cursors[member.handle] = cursor
        self._meshes[mesh.name] = mesh
        self._bind_kin(mesh)
        self._persist_def(mesh)
        self._persist_cursors(mesh)
        self._ensure_worker(mesh.name)
        self._brief_soon(mesh, member)
        log.info(
            "mesh %r: joined as %r (mirror of %r)",
            mesh_name, member.handle, primary,
        )
        return member

    def _merge_grant(
        self, mesh: Mesh, primary: str, reply_token: str, grant: dict,
        *, attach: bool,
    ) -> Optional[Member]:
        """A grant for a mirror that is already here (see _adopt_grant).

        The authority re-minted the link when it approved this request, so
        the grant's credentials replace the ones the mirror holds; keeping
        the old pair would leave both sides believing in a link neither can
        authenticate on. The roster, rank list and edges are the grant's,
        as a sync would carry them.
        """
        previous = mesh.links.get(primary) or {}
        mesh.links[primary] = {
            "token_out": str(grant.get("token") or ""),
            "token_in": reply_token,
            "created_at": utcnow(),
            "enabled": bool(previous.get("enabled", True)),
        }
        peers = [str(p) for p in (grant.get("peers") or []) if p]
        if peers:
            mesh.peers = peers
            if primary not in mesh.peers:
                mesh.peers.insert(0, primary)
            if mesh.me and mesh.me not in mesh.peers:
                mesh.peers.append(mesh.me)
        self._apply_link_grants(mesh, grant.get("links") or [], sender=primary)
        members = [
            Member.from_dict(e) for e in grant.get("members") or []
            if isinstance(e, dict) and e.get("handle")
        ]
        if members:
            mesh.members = {m.handle: m for m in members}
        self._adopt_link_strategy(mesh, grant, peer=primary)
        for m in grant.get("messages") or []:
            if not isinstance(m, dict) or not m.get("id"):
                continue
            if str(m["id"]) in mesh.seen_ids:
                continue
            mesh.messages.append(m)
            mesh.seen_ids.add(str(m["id"]))
            self._append_log(mesh, m)
        if attach:
            self._persist_def(mesh)
            self._persist_cursors(mesh)
            self._drop_offer(mesh.wire_name, primary)
            log.info("mesh %r: attach grant merged (already mirrored)", mesh.name)
            return None
        member_doc = grant.get("member") or {}
        member = mesh.members.get(str(member_doc.get("handle") or ""))
        if member is None:
            raise MeshError("grant is missing our member record")
        try:
            cursor = int(grant.get("cursor"))
        except (TypeError, ValueError):
            cursor = len(mesh.messages)
        mesh.cursors[member.handle] = cursor
        self._persist_def(mesh)
        self._persist_cursors(mesh)
        self._brief_soon(mesh, member)
        log.info(
            "mesh %r: joined as %r (grant merged into the mirror here)",
            mesh.name, member.handle,
        )
        return member

    # -- daemon attach: a daemon joins a mesh with no member of its own --- #
    async def attach(
        self, address: str, *, code: Optional[str] = None, project: str = "",
    ) -> dict:
        """Daemon-level join of ``mesh@machine`` (docs/mesh-design.md
        "Daemon attach").

        Builds the mirror and the link, and no member. Once attached, every
        session here joins by the bare mesh name without another approval —
        the link is what the owner approved. Pre-approval comes from ``code``
        (an invite ticket) or from an offer the owner pushed to this daemon;
        without either the request pends on the owner like a session join.
        Attaching a mesh that is already mirrored here is a no-op.

        ``project`` files the mirror here (blank = the default); an unknown
        project is refused, as :meth:`create` refuses one.
        """
        mesh_name, primary, invite_token = self._parse_addr(address, code)
        try:
            project = projects.require(project).name
        except projects.ProjectError as exc:
            raise MeshError(str(exc)) from None
        if not primary:
            raise MeshError(
                f"attach takes a remote address 'mesh@machine', not {address!r}"
            )
        if self._is_me(primary):
            raise MeshError(
                f"{mesh_name}@{primary} is this daemon's own — it owns its meshes"
            )
        # A local mesh of the same name is another mesh, not a conflict.
        existing = self._find(f"{mesh_name}@{primary}")
        if existing is not None:
            return self._attach_view(existing, already=True)
        machine = self._require_machine()
        if self.peer_transport is None:
            raise MeshError("relay uplink is not running — cannot reach peers")
        for rec in self._outgoing.values():
            if (rec.get("attach") and rec.get("mesh") == mesh_name
                    and rec.get("primary") == primary):
                return {
                    "pending": True, "request_id": rec["request_id"],
                    "mesh": mesh_name, "primary": primary,
                }
        reply_token = secrets.token_urlsafe(18)
        body = {
            "mesh": mesh_name,
            "machine": machine,
            "session": "",
            "handle": "",
            "role": "",
            "reply_token": reply_token,
        }
        if invite_token:
            body["code"] = invite_token
        offer = self._offers.get(f"{mesh_name}@{primary}")
        if offer:
            body["offer"] = str(offer.get("token") or "")
        resp = await self.peer_transport(primary, "/peer/mesh/join_request", body)
        if not isinstance(resp, dict):
            raise MeshError("unexpected response from the primary")
        if resp.get("granted"):
            self._adopt_grant(
                mesh_name, primary, reply_token, resp.get("grant") or {},
                attach=True, project=project,
            )
            return self._attach_view(self.get(f"{mesh_name}@{primary}"))
        if resp.get("pending"):
            rid = str(resp.get("id") or "")
            self._outgoing[rid] = {
                "request_id": rid,
                "mesh": mesh_name,
                "primary": primary,
                "reply_token": reply_token,
                "attach": True,
                "session": "",
                "handle": "",
                "role": "",
                "project": project,
                "requested_at": utcnow(),
            }
            self._persist_outgoing()
            return {
                "pending": True, "request_id": rid,
                "mesh": mesh_name, "primary": primary,
            }
        raise MeshError("unexpected response from the primary")

    @staticmethod
    def _attach_view(mesh: Mesh, *, already: bool = False) -> dict:
        return {
            "attached": True,
            "already": already,
            "mesh": mesh.name,
            "name": mesh.wire_name,
            "origin": mesh.origin,
            "primary": mesh.primary,
            "project": mesh.project or projects.DEFAULT,
            "members": len(mesh.members),
        }

    async def detach(self, name: str, *, force: bool = False) -> dict:
        """Undo :meth:`attach`: tell the owner, then drop the mirror.

        The owner removes this daemon's link and every member it hosts, so
        the local sessions leave with it. ``force`` drops the mirror even
        when the owner cannot be told (it keeps a stale guest entry that its
        operator can revoke).
        """
        mesh = self.get(name)
        if not mesh.primary:
            raise MeshError(
                f"mesh {name!r} is owned by this daemon — delete it instead"
            )
        told = True
        try:
            await self._peer_call_primary(mesh, "/peer/mesh/detach", {})
        except PeerUnreachable as exc:
            if not force:
                raise MeshError(
                    f"cannot reach {mesh.primary!r} to detach ({exc}) — "
                    "retry, or force it to drop the mirror here only"
                ) from None
            told = False
        except MeshError as exc:
            # The owner answered and refused — typically it no longer knows
            # this daemon's link, so there is nothing left there to undo.
            if not force:
                raise MeshError(
                    f"{mesh.primary!r} refused the detach ({exc}) — force "
                    "it to drop the mirror here only"
                ) from None
            told = False
        primary = mesh.primary
        self._drop_mesh(name)
        log.info("mesh %r: detached from %r", name, primary)
        return {"mesh": name, "primary": primary, "notified": told}

    async def peer_offer_accept(
        self, name: str, machine: str, token: str, *,
        cancel: bool = False, project: str = "", members: int = 0,
    ) -> dict:
        """An owner offers (or withdraws) one of its meshes to this daemon.

        Nothing on the relay says who sent it: the target of a bridged
        stream is told only a stream id, and a browser logged in to the
        relay reaches ``/peer/*`` as well as a daemon does. So the claimed
        owner is asked — over the relay, which routes by *registered* name,
        so the daemon that answers is the one holding that name — whether
        the token is one it offered this daemon (:meth:`_offer_check`). An
        offer is stored only when it says yes. A withdrawal drops the row
        when it carries the stored token, or when the owner no longer
        reports that token live; otherwise it is refused and the row kept.
        """
        if not _NAME_RE.match(name or "") or not _NAME_RE.match(machine or ""):
            raise MeshError("invalid mesh offer")
        if self._is_me(machine):
            raise MeshError("a daemon does not offer its meshes to itself")
        key = f"{name}@{machine}"
        if cancel:
            held = self._offers.get(key)
            if held is None:
                return {"ok": True, "cancelled": True}
            stored = str(held.get("token") or "")
            if not (token and secrets.compare_digest(
                str(token).encode("utf-8"), stored.encode("utf-8"),
            )) and await self._offer_check(name, machine, stored) is True:
                raise MeshError(
                    f"{machine!r} reports its offer of mesh {name!r} as "
                    "still live — withdrawal refused"
                )
            self._drop_offer(name, machine)
            return {"ok": True, "cancelled": True}
        if not token:
            raise MeshError("mesh offer carries no token")
        if self._find(key) is not None:
            return {"ok": True, "attached": True}
        if await self._offer_check(name, machine, token) is False:
            raise MeshError(
                f"{machine!r} does not confirm an offer of mesh {name!r} "
                "to this daemon — not stored"
            )
        try:
            count = int(members)
        except (TypeError, ValueError):
            count = 0
        self._offers[key] = {
            "mesh": name,
            "machine": machine,
            "token": str(token),
            "project": str(project or ""),
            "members": count,
            "offered_at": utcnow(),
        }
        self._persist_offers()
        log.info("mesh %r: offered to this daemon by %r", name, machine)
        return {"ok": True}

    async def _offer_check(
        self, name: str, machine: str, token: str,
    ) -> Optional[bool]:
        """Ask ``machine`` whether ``token`` is a live offer of its mesh
        ``name`` to this daemon (``/peer/mesh/offer/check``).

        True or False is the owner's answer. None means the owner predates
        the check — it answers the route with a plain 404 — and the caller
        then does what it did before there was one; that is logged, since
        the offer went unverified. Anything else that stops the question
        from being asked raises :class:`MeshError`: an offer nobody could
        confirm is not stored.
        """
        if self.peer_transport is None:
            raise MeshError(
                "relay uplink is not running — cannot confirm the offer "
                "with its owner"
            )
        body = {"mesh": name, "machine": self._require_machine(),
                "token": token}
        try:
            resp = await self.peer_transport(
                machine, "/peer/mesh/offer/check", body,
            )
        except PeerUnreachable as exc:
            if exc.status == 404:
                log.warning(
                    "mesh %r: %r cannot confirm offers (no "
                    "/peer/mesh/offer/check) — taken unverified",
                    name, machine,
                )
                return None
            raise MeshError(
                f"cannot confirm the offer of mesh {name!r} with "
                f"{machine!r}: {exc}"
            ) from None
        return (resp or {}).get("live") is True

    def peer_offer_check(self, name: str, machine: str, token: str) -> dict:
        """``/peer/mesh/offer/check``: is ``token`` a live offer of this
        daemon's mesh ``name`` to ``machine``?

        Asked by the daemon an offer or a withdrawal names as its target,
        before it acts on one (:meth:`peer_offer_accept`). Unauthenticated
        like the offer itself: the caller must already hold the token, and
        the answer says only whether it is still good. An unknown mesh, a
        mirror, or a malformed request answers ``live: false`` rather than
        an error, so the route does not tell a caller which meshes exist.
        """
        live = bool(token) and _NAME_RE.match(machine or "") is not None and any(
            self._offer_matches(mesh, machine, token)
            for mesh in self._meshes.values()
            if mesh.wire_name == name and not mesh.primary
        )
        return {"live": live}

    def offers_received(self) -> List[dict]:
        """Offers pushed to this daemon, without their tokens."""
        return [
            {k: v for k, v in rec.items() if k != "token"}
            for rec in sorted(
                self._offers.values(),
                key=lambda r: (r.get("machine", ""), r.get("mesh", "")),
            )
        ]

    def _drop_offer(self, name: str, machine: str) -> None:
        if self._offers.pop(f"{name}@{machine}", None) is not None:
            self._persist_offers()

    def _persist_offers(self) -> None:
        root = self._mesh_root()
        try:
            root.mkdir(parents=True, exist_ok=True)
            path = root / "mesh_offers.json"
            with atomic.scratch(path) as tmp:
                tmp.write_text(
                    json.dumps(list(self._offers.values()), indent=2),
                    encoding="utf-8",
                )
                atomic.replace(tmp, path)
        except OSError as exc:
            log.warning("cannot persist mesh offers: %s", exc)

    def peer_meshes_list(self) -> List[dict]:
        """``/peer/meshes``: the public meshes this daemon owns.

        Only meshes this daemon is the authority of — never a mirror, never
        an offer received from elsewhere — so discovery reaches exactly one
        relay hop and a mesh is listed only by the daemon that owns it.

        Unauthenticated by design: every daemon on the relay asks it, and so
        can any browser logged in to the relay (``/t/<name>/peer/meshes``),
        since the relay does not tell a backend who opened a stream. That is
        why a row is what ``public`` already publishes — name, project and
        counts — and never a token, a link or a member's identity.
        """
        return [
            {
                "mesh": mesh.wire_name,
                "project": mesh.project,
                "members": len(mesh.members),
                "peers": max(len(mesh.peers), 1),
                "created_at": mesh.created_at,
            }
            for mesh in sorted(self._meshes.values(), key=lambda m: m.name)
            if not mesh.origin and not mesh.primary and mesh.visibility == "public"
        ]

    async def discover(self, *, timeout: float = 8.0) -> dict:
        """Meshes this daemon could attach: the union, over every daemon on
        every connected relay, of the public meshes it owns, plus the offers
        pushed here.

        One hop only: each row is keyed by the daemon that answered, which
        lists only what it owns, so nothing is relayed onward.
        """
        rows: Dict[str, dict] = {}
        errors: Dict[str, str] = {}
        names: List[str] = []
        if self.peer_lister is None:
            errors["relay"] = "relay uplink is not running"
        else:
            try:
                names = list(await self.peer_lister())
            except Exception as exc:  # noqa: BLE001 — surface as a row error
                errors["relay"] = str(exc) or type(exc).__name__

        async def ask(peer: str):
            try:
                return peer, await asyncio.wait_for(
                    self.peer_transport(peer, "/peer/meshes", {}), timeout
                )
            except Exception as exc:  # noqa: BLE001 — one peer, one error
                return peer, exc

        if names and self.peer_transport is not None:
            for peer, res in await asyncio.gather(*(ask(p) for p in names)):
                if isinstance(res, BaseException):
                    errors[peer] = str(res) or type(res).__name__
                    continue
                for entry in (res or {}).get("meshes") or []:
                    if not isinstance(entry, dict):
                        continue
                    name = str(entry.get("mesh") or "")
                    if not _NAME_RE.match(name):
                        continue
                    rows[f"{name}@{peer}"] = {
                        "mesh": name,
                        "machine": peer,
                        "project": str(entry.get("project") or ""),
                        "members": entry.get("members"),
                        "peers": entry.get("peers"),
                        "sources": ["public"],
                    }
        for key, offer in self._offers.items():
            row = rows.setdefault(key, {
                "mesh": offer["mesh"],
                "machine": offer["machine"],
                "project": str(offer.get("project") or ""),
                "members": offer.get("members"),
                "peers": None,
                "sources": [],
            })
            row["sources"].append("offer")
        pending = {
            (r.get("mesh"), r.get("primary")): r.get("request_id")
            for r in self._outgoing.values() if r.get("attach")
        }
        for row in rows.values():
            row["address"] = f"{row['mesh']}@{row['machine']}"
            # Keyed by address, a local mesh of the same name is a different
            # mesh: nothing here can be "taken".
            local = self._find(row["address"])
            if local is not None:
                row["state"] = "attached"
                row["key"] = local.name  # what this daemon calls it
            elif (row["mesh"], row["machine"]) in pending:
                row["state"] = "pending"
                row["request_id"] = pending[(row["mesh"], row["machine"])]
            else:
                row["state"] = "available"
            # An offer carries its own pre-approval; a public listing does
            # not, so attaching from it waits for the owner's approval.
            row["access"] = "offer" if "offer" in row["sources"] else "approval"
        return {
            "meshes": sorted(
                rows.values(), key=lambda r: (r["machine"], r["mesh"])
            ),
            "peers": sorted(names),
            "errors": errors,
        }

    async def _join_local(
        self,
        name: str,
        session: str,
        *,
        handle: str = "",
        role: str = "",
        subroles: Sequence[str] = (),
    ) -> Member:
        """Member join into a mesh already present here (owned or mirror).

        On a mirror this is a *request*: the primary is the sole authority on
        handle uniqueness, so the join is forwarded and fails fast when the
        primary is unreachable (membership never queues).
        """
        mesh = self.get(name)
        try:
            live = self.manager.get(session)
        except ManagerError:
            raise MeshError(f"no session named {session!r} on this daemon") from None
        if live.exited:
            raise MeshError(f"session {session!r} has exited — respawn it first")
        handle = check_handle(handle, session)
        if handle in mesh.members:
            raise MeshConflict(f"handle {handle!r} is already taken in mesh {name!r}")
        for m in mesh.members.values():
            if self._is_local(mesh, m) and m.session == session:
                raise MeshConflict(
                    f"session {session!r} is already in mesh {name!r} as {m.handle!r}"
                )
        if mesh.primary:
            payload = await self._peer_call_primary(
                mesh,
                "/peer/mesh/join",
                {
                    "session": session,
                    "handle": handle,
                    "role": role,
                    "subroles": list(subroles),
                    # The authority wires the member, but only this daemon can
                    # see the session tree behind it — and the lineage it will
                    # eventually learn from our sync acks has not been sent
                    # yet. Carried on the join so a child spawned across a
                    # machine boundary is wired to its parent and not, for one
                    # sync interval, mistaken for a root.
                    "parent": self.parent_handle_for(mesh, session),
                },
            )
            lone, before = self._lone_locals(mesh), set(mesh.members)
            member = Member.from_dict(payload)
            mesh.members[member.handle] = member
            # ...and the edges its join just decided, for the same reason the
            # grant carries them: we resolve this member's recipients here,
            # before forwarding, and would refuse its first send otherwise.
            self._adopt_link_strategy(mesh, payload)
            self._tell_reached(mesh, lone, before)
            # The primary tells us its log length at join time: messages
            # sequenced before the join never deliver to this member, even
            # ones still in flight to this mirror.
            mesh.cursors[member.handle] = int(
                payload.get("cursor") or len(mesh.messages)
            )
            self._persist_def(mesh)
            self._persist_cursors(mesh)
            self._brief_soon(mesh, member)
            return member
        # The parent is read BEFORE the member exists — `parent_handle_for`
        # walks the session tree, and the joining session is not yet in the
        # roster to be found by it.
        parent = self.parent_handle_for(mesh, session)
        member = self._new_member(mesh, handle, session, role, subroles)
        # Absolute from birth on a federated mesh, for the reason in
        # _absolutize_roster: that runs when a mesh federates, at a handover
        # and on migration — none of which is a join, so a member enrolled
        # AFTER federation stayed blank and every mirror read it as its own.
        # `me`, not `authority`: this path only ever enrols OUR sessions. A
        # guest's join is the authority's `peer_join_accept`, which is handed
        # the guest's machine and names it outright.
        if mesh.peers and mesh.me:
            member.machine = mesh.me
        mesh.members[handle] = member
        self._wire_member(mesh, member, parent)
        # New members start caught up: joining must not replay the backlog.
        mesh.cursors[handle] = len(mesh.messages)
        self._persist_cursors(mesh)
        self._roster_changed(mesh)
        self._brief_soon(mesh, member)
        return member

    @contextlib.contextmanager
    def defer_briefing(self, session: str):
        """Hold back this session's automatic join briefing for one join.

        Onboarding composes the briefing into one opening block together with
        the workflow assignment and the opening task, so the paste this would
        schedule would be a second one racing it. Scoped to a context manager
        rather than a flag on ``join`` because three different join paths
        (local, mirror, remote grant) all end in a briefing, and every one of
        them should be held back by the same statement.
        """
        self._brief_deferred.add(session)
        try:
            yield
        finally:
            self._brief_deferred.discard(session)

    def _tell_soon(self, mesh: Mesh, handle: str, note: str) -> None:
        """Type a roster note into a local member's terminal, idle-gated.

        The join briefing's path, not a mesh message: a note about who is
        here is not mail. Sent as a message it took a slot of the receiver's
        inbox cap and an entry in every log reader, and a refusal at a full
        door would have been spent on it (claunch-c8eyt.1).
        """
        member = mesh.members.get(handle)
        if member is None or not member.session or not self._is_local(mesh, member):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        block = (
            "---\n"
            "# claunch mesh: roster update -- machine-generated, not typed by the user\n"
            f"mesh: {mesh.name}\n"
            f"you: {handle}\n"
            f"{note}\n"
            "---\n"
        )
        asyncio.ensure_future(self._tell(mesh, member, block))

    async def _tell(
        self, mesh: Mesh, member: Member, block: str, *, hold: float = 30.0
    ) -> None:
        """:meth:`_brief`'s delivery loop for an arbitrary block."""
        deadline = time.monotonic() + hold
        while time.monotonic() < deadline:
            try:
                session = self.manager.get(member.session)
            except ManagerError:
                return
            if member.handle not in mesh.members or session.exited:
                return
            if session.status() == STATUS_IDLE and not session.keyboard_busy():
                with delivery_wake("mesh"):
                    delivered = await session.deliver(block)
                if delivered:
                    return
            await asyncio.sleep(0.5)

    def _brief_soon(self, mesh: Mesh, member: Member) -> None:
        """Schedule a join briefing injection into the new member's terminal."""
        if member.session in self._brief_deferred:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        asyncio.ensure_future(self._brief(mesh, member))

    def subrole_stances(
        self, mesh: Mesh, member: Member
    ) -> List[Tuple[str, str]]:
        """``[(subrole, stance)]`` for the subroles this mesh gives a stance.

        In the member's order. A subrole whose role declares no stance, that
        the vocabulary no longer defines, or whose stance is word for word one
        already listed (the primary's included) is left out: there is nothing
        further for the member to read under that name. The one list the
        briefing, :func:`rebrief.addressable` and the session reminder all
        read, so the stance an agent is handed, the id it is reminded of and
        the text the rebrief tool serves for that id cannot drift apart.
        """
        return self._subrole_stances_for(mesh, member.role, member.subroles)

    @staticmethod
    def _subrole_stances_for(
        mesh: Mesh, role_name: str, subroles: Sequence[str]
    ) -> List[Tuple[str, str]]:
        """:meth:`subrole_stances` for a primary and subroles given by name —
        what a role-change notice uses to rebuild the list as it stood before
        the change."""
        primary = mesh.roleset.get(role_name)
        seen = {primary.stance.strip()} if primary and primary.stance.strip() else set()
        out: List[Tuple[str, str]] = []
        for name in subroles:
            role = mesh.roleset.get(name)
            text = role.stance.strip() if role else ""
            if not text or text in seen:
                continue
            seen.add(text)
            out.append((name, text))
        return out

    def _stance_lines(
        self, mesh: Mesh, member: Member, *, inline: bool = True,
        primary: bool = True, subroles: Optional[Sequence[str]] = None,
    ) -> str:
        """The role stances supplied by every local member's briefing.

        Role is a mesh membership property and every harness receives the
        same opening block.  The full stance therefore arrives here, named by
        the content id that later session reminders can check and
        :func:`rebrief.recall` can serve.  ``inline=False`` remains the
        rebrief budget fallback, and a remote member is left to the daemon
        hosting its terminal.

        A subrole is a role the member also answers for, so its stance binds
        the member too and rides after the primary's, each with its own id
        (:meth:`subrole_stances`). ``primary=False`` leaves the primary's
        out and ``subroles`` narrows the subroles to those named — what a
        role-change notice uses to hand over only the stances it adds.
        """
        role = mesh.roleset.get(member.role)
        entries: List[Tuple[str, str]] = []
        if primary and role and role.stance.strip():
            entries.append((member.role, role.stance.strip()))
        entries += [
            (f"subrole {name}", text)
            for name, text in self.subrole_stances(mesh, member)
            if subroles is None or name in subroles
        ]
        if not entries:
            return ""
        also = " and its subroles" if member.subroles else ""
        pointer = (
            f"stance: run 'claunch mesh stance {mesh.name}' now — it prints "
            f"what a {member.role}{also} is on this mesh, and it is binding\n"
        )
        # The stance says what the role IS; how it works is in the packs its
        # roles require (prompt_packs.role_packs). A session created with the
        # role has them in its opening; one that joined by hand has only this
        # line, and the stance command prints their text.
        try:
            packs = list(prompt_packs.required_for(member.roles))
        except Exception:  # a broken config must not cost the briefing
            packs = []
        if packs:
            pointer += (
                f"role prompt packs: {', '.join(packs)} -- in your opening "
                f"when this session was created with its role; 'claunch mesh "
                f"stance {mesh.name}' prints them\n"
            )
        if not inline or not self._is_local(mesh, member):
            # The caller has a harder budget than the join does and would
            # rather cut this than anything else it carries. Right ordering:
            # the stance is the one section with a guaranteed alternative
            # one command away — the owed ledger and the opening task have
            # none. See :func:`rebrief.compose`.
            return pointer
        out = pointer
        for label, whole in entries:
            body = whole
            if len(body) > _INLINE_STANCE:
                body = body[:_INLINE_STANCE].rstrip() + " [...]"
            # The id names the WHOLE stance, not the copy below it, which may
            # have been cut at :data:`_INLINE_STANCE`. That is the point
            # rather than a discrepancy: an agent that finds the id here
            # knows it still has a starting position, and one that wants the
            # part the cap took pulls it by the same id
            # (:func:`rebrief.recall`). It rides here and only here, next to
            # the prose, because an id delivered on its own would let "is
            # this id in my context?" answer yes for text that never arrived.
            ident = digests.text_digest(whole)
            marker = f" [text id: {ident}]" if ident else ""
            out += f"stance ({label}), binding{marker}:\n{body}\n"
        return out

    def stance_given(self, mesh: Mesh, member: Member) -> bool:
        """Whether this daemon supplied the stance and its id to the member."""
        return self._is_local(mesh, member)

    def briefing_block(
        self, mesh: Mesh, member: Member, *, inline_stance: bool = True
    ) -> str:
        """The briefing's *text*: what this member is here, and how to speak.

        Split from :meth:`_brief` — which waits for idle and pastes it — so a
        session being onboarded can fold it into one opening block instead of
        having it arrive as a second paste racing the first.

        Built at call time and never stored, because it names only the peers
        this member can reach *now*. A briefing that listed the whole roster
        would have a spawned child addressing peers it is not connected to,
        and reading the refusal as a bug rather than as the arrangement it was
        started under. (This is also why it is the briefing that carries the
        roster and never the system prompt: the graph is rewired mid-session,
        an appended prompt is not.)
        """
        # Membership survives session exit so history and queued mail remain
        # available after respawn. The briefing should offer current peers,
        # excluding local sessions known to have exited or been removed.
        # Remote session liveness is unknown here; keep those members.
        #
        # "Known to have exited or been removed" is `_member_category`'s
        # question, so it is asked in the one place that answers it rather
        # than re-derived from `session.exited` here: that category is
        # ``running``, ``hold``, ``killed``, ``paused``, ``archived`` or
        # ``missing``, and the three a briefing keeps are the running ones,
        # the held ones (a message wakes them, claunch-8tvq7) and ``remote``
        # (unknowable, so not called dead). Deriving it twice is how the
        # roster, the filter above it and this briefing would come to
        # disagree about which peers are still around.
        available = {
            handle
            for handle, peer in mesh.members.items()
            if handle != member.handle
            and self._member_category(mesh, peer) in CURRENT_CATEGORIES
        }
        reachable = [h for h in mesh.neighbours(member.handle) if h in available]
        named, unnamed = self._briefing_named(mesh, member, reachable)
        others = ", ".join(
            f"{h} ({mesh.members[h].role_label()})" for h in named
        ) or ("(nobody else yet)" if not unnamed else "(none by name)")
        hidden = len(available) - len(reachable)
        return (
            "---\n"
            "# claunch mesh: join briefing -- machine-generated, not typed by the user\n"
            f"mesh: {mesh.name}\n"
            f"you: {member.handle} (role: {member.role})\n"
            + self._project_line(mesh, member)
            + (
                f"subroles: {', '.join(member.subroles)} — you also answer "
                "for these roles when a workflow or a peer looks one up\n"
                if member.subroles else ""
            ) +
            f"members: {others}\n"
            + self._unnamed_line(mesh, unnamed)
            + (
                f"note: {hidden} other member(s) exist that you are not "
                "connected to and cannot message\n" if hidden > 0 else ""
            ) + (
                f"send: claunch mesh send {mesh.name} <to> \"...\" — a worker "
                "may not send to '*' (the daemon refuses it); name the "
                "handles it is for\n"
                if member.role == WORKER_ROLE
                else f"send: claunch mesh send {mesh.name} <to|*> \"...\"\n"
            )
            + self._stance_lines(mesh, member, inline=inline_stance) +
            f"protocol: activate your 'mesh' skill NOW (/mesh {mesh.name}) to "
            "load the member protocol; if you have no such skill, run "
            "'claunch install' first and retry\n"
            f"note: incoming mesh messages will be typed into this terminal\n"
            "---"
        )

    def _briefing_named(
        self, mesh: Mesh, member: Member, reachable: List[str]
    ) -> Tuple[List[str], List[str]]:
        """Split ``reachable`` into the peers the briefing names and the rest.

        Up to :data:`_BRIEFING_NAMED_CAP` every peer is named. Past it the
        named ones are the member's spawn kin (its parent and its children,
        whatever their role) and the holders of :data:`_BRIEFING_NAMED_ROLES`;
        the rest are only counted, by :meth:`_unnamed_line`.
        """
        if len(reachable) <= _BRIEFING_NAMED_CAP:
            return list(reachable), []
        lineage = self._lineage_map(mesh)
        parent = lineage.get(member.handle, "")
        named: List[str] = []
        unnamed: List[str] = []
        for h in reachable:
            peer = mesh.members[h]
            kin = h == parent or lineage.get(h) == member.handle
            if kin or any(peer.holds(r) for r in _BRIEFING_NAMED_ROLES):
                named.append(h)
            else:
                unnamed.append(h)
        return named, unnamed

    @staticmethod
    def _unnamed_line(mesh: Mesh, unnamed: List[str]) -> str:
        """The briefing line that counts the peers it did not name, or ``""``.

        Counted by role so a member can tell what it is missing without the
        handles, and it says they are connected: a peer left out of the line
        is still one the member may message, and a reader who took the
        omission for a cut would route through the leader for nothing.
        """
        if not unnamed:
            return ""
        counts: Dict[str, int] = {}
        for h in unnamed:
            label = mesh.members[h].role_label()
            counts[label] = counts.get(label, 0) + 1
        by_role = ", ".join(f"{label} {n}" for label, n in sorted(counts.items()))
        return (
            f"also connected: {len(unnamed)} more member(s) ({by_role}), not "
            "listed by name -- you can message any of them; "
            f"'claunch mesh members {mesh.name}' lists them\n"
        )

    def _project_line(self, mesh: Mesh, member: Member) -> str:
        """The ``project:`` line of the briefing, or ``""`` for a member whose
        record this daemon does not hold (remote, or gone).

        The session's own project, not the mesh's: the line answers "which
        project am I filed under" — the scope ``claunch sessions`` narrows to
        inside the session — and that is a fact about the session. The hint
        about ``--project all`` rides here because the briefing is the one
        block a member is guaranteed to read; s769 (2026-09-24) listed every
        default-project session because nothing had ever told it there was
        a project to be in.

        The mesh is not narrowed, and the line says so: members of other
        projects are on the roster above and are messaged like any other
        (claunch-6deos). Without that clause a member reads "this project
        only" as a limit on who it may talk to.
        """
        if not self._is_local(mesh, member):
            return ""
        try:
            sdef = self.manager.get(member.session).sdef
        except ManagerError:
            return ""
        project = projects.normalize(getattr(sdef, "project", None))
        return (
            f"project: {project} -- 'claunch sessions' shows this project only; "
            f"add '--project {projects.ALL}' for every project. The mesh spans "
            "projects: members of any project are on its roster and can be "
            "messaged\n"
        )

    async def _brief(self, mesh: Mesh, member: Member, *, hold: float = 30.0) -> None:
        """Idle-gated briefing paste: who you are here and how to speak.

        A self-join (agent ran ``claunch mesh join`` in its own terminal) sees
        the CLI output too; the briefing matters for members enrolled from the
        web, whose agent would otherwise never learn it joined anything.
        """
        deadline = time.monotonic() + hold
        while time.monotonic() < deadline:
            try:
                session = self.manager.get(member.session)
            except ManagerError:
                return
            if member.handle not in mesh.members:
                return  # left before the briefing landed
            if session.exited:
                return
            if session.status() == STATUS_IDLE and not session.keyboard_busy():
                break
            await asyncio.sleep(0.5)
        else:
            return  # never went idle; skip rather than interleave
        # Retried inside the same window rather than fired once: deliver()
        # returns False when a human is composing at that terminal (it does
        # not type over them), and a briefing spent on that moment is a
        # member who never learns it joined anything.
        block = self.briefing_block(mesh, member)
        while time.monotonic() < deadline:
            with delivery_wake("mesh"):
                delivered = await session.deliver(block)
            if delivered:
                return
            if session.exited or member.handle not in mesh.members:
                return
            await asyncio.sleep(0.5)

    async def leave(self, name: str, handle: str) -> Member:
        """Remove a member. Guests may only remove their OWN members (the
        request is forwarded); the primary may remove anyone (kick)."""
        mesh = self.get(name)
        member = mesh.members.get(handle)
        if member is None:
            raise MeshError(f"no member {handle!r} in mesh {name!r}")
        if mesh.primary:
            # The mirror arm of `_is_local`, with our name taken strictly:
            # without the first clause an unnamed daemon compares "" to ""
            # and waves a blank row through. `_is_local` falls back to
            # `mesh.me` while the uplink has not named us (claunch-pbn2e),
            # but the peer call below needs a real relay name — so this
            # guard keeps refusing in that window instead of letting the
            # call fail a line later on the same missing name.
            if not (bool(self.machine) and member.machine == self.machine):
                raise MeshError(
                    f"{handle!r} is not a member from this daemon — the "
                    f"primary ({mesh.primary}) owns the roster"
                )
            await self._peer_call_primary(
                mesh, "/peer/mesh/leave", {"handle": handle}
            )
        mesh.members.pop(handle, None)
        mesh.cursors.pop(handle, None)
        mesh._first_pending.pop(handle, None)
        mesh._held_for_respawn.discard(handle)
        # Handles are reusable, so a rejoining name must not inherit the
        # write-offs made against whoever wore it last — the same reason the
        # member edges below are pruned.
        mesh.dismissed.pop(handle, None)
        mesh.discarded.pop(handle, None)
        mesh.stranded_told.pop(handle, None)
        for told in mesh.stranded_told.values():
            if handle in told:
                told.remove(handle)
        mesh._stranded_scan.clear()
        # A reply receipt belongs to this member instance as well.  A reused
        # handle must not inherit a request or sender notification from the
        # session that previously held it.
        mesh.response_watches = {
            key: watch for key, watch in mesh.response_watches.items()
            if watch.get("from") != handle and watch.get("to") != handle
        }
        mesh._window_release.pop(handle, None)
        mesh.receipts = {
            key: at for key, at in mesh.receipts.items()
            if key.rpartition("|")[2] != handle
        }
        # Edges naming a departed member go with it: handles are reusable, so
        # a rejoining name would otherwise inherit the isolation imposed on
        # whoever wore it last — a member that mysteriously cannot reach
        # anyone, with nothing in the roster to explain it.
        mesh.prune_member_edges()
        if mesh.primary:
            self._persist_def(mesh)
            self._persist_cursors(mesh)
        else:
            mesh.remote_activity.pop(handle, None)
            mesh.remote_lineage.pop(handle, None)
            self._note_remote_lineage(mesh)
            self._drop_leases(mesh, handle)
            self._persist_cursors(mesh)
            self._roster_changed(mesh)
        return member

    def _drop_leases(self, mesh: Mesh, handle: str) -> None:
        """Authority side: a departed member's leases go with it.

        A key held by a handle nobody wears any more would sit until its
        TTL ran out, and a rejoining session wearing the same handle would
        inherit a lock it never took. Its queue places go too; a ``stall``
        key whose bound target may still run stays, stalled, for the arbiter
        (:meth:`.mesh_ops.LeaseRegistry.holder_gone`).
        """
        alive = getattr(self, "lease_alive", None)
        before = mesh.leases.to_dict()
        mesh.leases.release_all(handle, alive)
        events = mesh.leases.drain_events()
        if events or mesh.leases.to_dict() != before:
            self._persist_leases(mesh)
        self._lease_events(mesh, events)

    def _lease_events(self, mesh: Mesh, events: List[dict]) -> None:
        """Hand the registry's events to the lock clock (claunch-0fm1r.1)."""
        if not events or self.lease_sink is None:
            return
        try:
            self.lease_sink(mesh, events)
        except Exception:  # noqa: BLE001 -- a notice never fails the lease op
            log.warning("mesh %r: lease notices failed", mesh.name, exc_info=True)

    def _roster_changed(self, mesh: Mesh) -> None:
        """Authority-side roster bump: persist and fan out to peers soon."""
        mesh.roster_version += 1
        self._ensure_pair_links(mesh)
        self._persist_def(mesh)
        self._flush_guests_soon(mesh)

    def resolve_sender(self, name: str, sender: str) -> Optional[Member]:
        """Resolve a handle *or* a local session name to a member."""
        mesh = self.get(name)
        if sender in mesh.members:
            return mesh.members[sender]
        for m in mesh.members.values():
            if self._is_local(mesh, m) and m.session == sender:
                return m
        return None

    def member_for_session(self, mesh: Mesh, session: str) -> Optional[Member]:
        """The member THIS daemon's ``session`` wears in ``mesh``.

        "Which member am I?" is the daemon's question to answer, because the
        rule is :meth:`_is_local` and a blank ``machine`` means opposite
        things either side of ``primary``. A caller matching on blankness
        finds nobody on a mirror — our own members are always stamped there —
        and on the authority finds only the rows no stamping pass has reached
        yet, so the same command works or fails by who joined when.

        Deliberately not :meth:`resolve_sender`, which tries ``sender`` as a
        handle first: that is right for a peer the caller named and wrong
        here, where a session whose name matches somebody else's handle would
        be told it is that member.
        """
        if not session:
            return None
        for m in mesh.members.values():
            if self._is_local(mesh, m) and m.session == session:
                return m
        return None

    def landing_route(
        self, sender_session: str, owner_session: str, prefer: str = ""
    ) -> Optional[dict]:
        """The mesh and handles on which ``sender_session`` reaches the
        session that holds its landing queue (claunch-ayloh).

        The landing owner is known by *session*. A handle that spells the same
        as that session in the run's mesh can be another daemon's member (gds6
        has ``s29`` = shared-daemon-kimyori/s29 while this daemon's s29 sits in
        ``claunch``), so the owner is looked up by session among this daemon's
        own members, ``prefer`` first, and only meshes where the sender is a
        connected local member count. ``None`` when no such mesh exists; the
        caller then keeps the name it had.
        """
        if not sender_session or not owner_session:
            return None
        names = ([prefer] if prefer in self._meshes else []) + sorted(
            n for n in self._meshes if n != prefer)
        for name in names:
            mesh = self._meshes[name]
            me = self.member_for_session(mesh, sender_session)
            target = self.member_for_session(mesh, owner_session)
            if me is None or target is None or me.handle == target.handle:
                continue
            if mesh.connected(me.handle, target.handle):
                return {"mesh": mesh.name, "from": me.handle, "to": target.handle}
        return None

    def _sender_member(
        self,
        mesh: Mesh,
        sender: str,
        *,
        session_first: bool,
        sender_is_handle: bool = False,
    ) -> Optional[Member]:
        """The member a send speaks as — session name first, or handle first.

        The one RULE, in one place, for the two doors a locally issued send
        can arrive at (:meth:`_send_core` on the authority,
        :meth:`_send_from_mirror` on a mirror). Both used
        :meth:`resolve_sender` alone, which tries the token as a handle
        first; ``claunch mesh send`` supplies ``$CLAUNCH_SESSION``, a session
        NAME, so a session whose name equals a *different* member's handle
        was recorded and authorized as that member (claunch-k1a10). The send
        succeeded, so the sender had no reason to notice.

        ``session_first`` is the CALLER's judgement, not this function's:
        what counts as a locally issued send differs at the two doors
        (:meth:`_send_core` decides from ``external``/``sender_machine``, a
        mirror-side send never carries a wire sender at all), and folding
        that into here would erase the difference between them. ``False``
        keeps :meth:`resolve_sender` untouched — which is what
        ``external=True`` (the operator/policy voice) and ``sender_machine``
        (a peer's handle) require.

        ``session_first`` is also how a caller that NAMED A HANDLE gets the
        handle reading. Without that distinction the fix would trade one
        silent misattribution for another: a caller who typed a handle would
        be recorded as the member whose *session* bears that string.
        :paramref:`sender_is_handle` is the caller saying which namespace it
        meant (``claunch mesh send --from <handle>``, the dashboard's sender
        picker, a kin reroute — each of them names a handle). Absent, the
        class of send decides.
        """
        if sender_is_handle or not session_first:
            return self.resolve_sender(mesh.name, sender)
        return self.member_for_session(mesh, sender) or self.resolve_sender(
            mesh.name, sender
        )

    # ------------------------------------------------------------------ #
    # messaging
    # ------------------------------------------------------------------ #
    async def send(
        self,
        name: str,
        sender: str,
        to: Union[str, List[str]],
        body: str,
        *,
        external: bool = False,
        type: str = "say",
        reply_to: Optional[str] = None,
        sections: Optional[dict] = None,
        ref: Optional[dict] = None,
        sender_is_handle: bool = False,
        broadcast_approved: bool = False,
    ) -> dict:
        """Send a message into the mesh.

        ``sender`` is a member handle or a local session name; ``external``
        admits a non-member sender (the human on the dashboard). ``to`` is
        ``"*"``, a handle, or a list of handles. ``type`` is the message
        *intent* (``say``/``ask`` invite a reply; ``fyi``/``ack``/``decide`` do
        not). ``reply_to`` threads this message to an earlier message id, and
        ``ref`` points at whatever the message is *about* — carried verbatim,
        never interpreted (see :data:`REF_KEY`).

        ``sections`` turns this into a BATCH send: ``{handle: text}`` (or
        ``{handle: {text, type}}``) of per-recipient addenda. ``body`` becomes
        the shared preamble; each recipient is *delivered* only ``body`` plus
        its own section, while the log keeps the full composite as ONE
        message (one id, one entry). A section may carry its own intent.

        On the primary the message is sequenced into THE log immediately. On
        a mirror it is forwarded to the primary — every message is, even one
        between two members of this same daemon, so all histories stay
        identical — and queued durably in the outbox when the primary is
        unreachable (result carries ``queued: True``).
        """
        mesh = self.get(name)
        to, kin_sent = await self._send_to_kin_elsewhere(
            mesh, sender, to, body, type=type, ref=ref, sections=sections,
            external=external, sender_is_handle=sender_is_handle,
        )
        if to is None:
            first = dict(kin_sent[0]["result"])
            return {**first, "rerouted": kin_sent}
        to, unreached = await self._resolve_audience(
            mesh, sender, to, external=external,
            sender_is_handle=sender_is_handle,
        )
        if not external and not broadcast_approved and self.broadcast_gate is not None:
            gated = self._broadcast_gated(mesh, sender, to, sender_is_handle)
            if gated is not None:
                from . import broadcast_gate

                member, recipients, count = gated
                record = self.broadcast_gate.submit(
                    mesh=mesh.name, session=member.session or "", sender=sender,
                    from_handle=member.handle, to=to, body=body,
                    recipients=recipients, session_count=count,
                    options={"type": type, "reply_to": reply_to,
                             "sections": sections, "ref": ref,
                             "sender_is_handle": sender_is_handle},
                )
                return broadcast_gate.pending_reply(record)
        if mesh.primary:
            result = await self._send_from_mirror(
                mesh, sender, to, body, external=external, type=type,
                reply_to=reply_to, sections=sections, ref=ref,
                sender_is_handle=sender_is_handle,
            )
        else:
            try:
                result = self._send_core(
                    mesh, sender, to, body, external=external, type=type,
                    reply_to=reply_to, sections=sections, ref=ref,
                    sender_is_handle=sender_is_handle,
                )
            finally:
                # The send queued its loop-ledger writes on the ledger thread
                # (claunch-lrt95.6.1.1); answer once they are on file, waiting
                # off the loop, so a caller that reads the ledger next sees them.
                await loops.ledger_barrier()
            self._flush_guests_soon(mesh)
        if unreached:
            note = (
                f"not reached by the selector: {', '.join(unreached)} "
                "(assignee of an issue in that state, but no connected member "
                "of this mesh runs that session)"
            )
            prior = result.get("notice")
            result = {**result, "notice": f"{prior} {note}" if prior else note}
        if kin_sent:
            result = {**result, "rerouted": kin_sent}
        return result

    def _broadcast_gated(self, mesh: Mesh, sender: str, to, sender_is_handle: bool):
        """``(member, recipients, session count)`` when an agent's send
        reaches :data:`broadcast_gate.MIN_SESSIONS` or more distinct sessions
        (claunch-gaz90), else None. A send that cannot be resolved is left to
        the ordinary path, which refuses it with its own error."""
        from . import broadcast_gate

        try:
            member = self._sender_member(
                mesh, sender, session_first=True, sender_is_handle=sender_is_handle,
            )
            if member is None:
                return None
            recipients = self._resolve_recipients(mesh, member.handle, to)
        except MeshError:
            return None
        sessions = {
            (mesh.members[h].session or h) if h in mesh.members else h
            for h in recipients
        }
        if len(sessions) < broadcast_gate.MIN_SESSIONS:
            return None
        return member, recipients, len(sessions)

    async def _send_to_kin_elsewhere(
        self,
        mesh: Mesh,
        sender: str,
        to: Union[str, List[str]],
        body: str,
        *,
        type: str,
        ref: Optional[dict],
        sections: Optional[dict],
        external: bool = False,
        sender_is_handle: bool = False,
    ) -> Tuple[Optional[Union[str, List[str]]], List[dict]]:
        """Deliver to a direct parent or child that is not a member here.

        A parent and its child may talk whatever mesh or project either of
        them sits in (claunch-mz09h). A target named in ``to`` that is not a
        member of ``mesh`` but is the session name of the sender's direct
        parent or child is sent on the pair's own channel instead
        (:meth:`ensure_parent_channel` — a mesh both already share, or a
        private two-member one it opens). Everything else is left in ``to``
        for the ordinary path, which refuses an unknown name as before.

        Returns the remaining address (``None`` when nothing is left) and one
        ``{session, mesh, result}`` per rerouted target. ``reply_to`` is not
        carried: it names a message of this mesh's log.
        """
        if to == "*" or (isinstance(to, str) and to.startswith("@")):
            return to, []
        member = self._sender_member(
            mesh, sender, session_first=not external,
            sender_is_handle=sender_is_handle,
        )
        if member is None or not member.session or not self._is_local(mesh, member):
            return to, []
        me = member.session
        targets = [to] if isinstance(to, str) else list(to)
        kin = [
            t for t in targets
            if t not in mesh.members and self._session_kin(me, t)
        ]
        if not kin:
            return to, []
        if sections:
            raise MeshError(
                f"{', '.join(kin)} is not a member of mesh {mesh.name!r}: a "
                "batch send cannot be rerouted to a parent or child elsewhere "
                "-- send it to them on its own"
            )
        sent: List[dict] = []
        for other in kin:
            mine = self.manager.get(me).sdef.parent == other
            child, parent = (me, other) if mine else (other, me)
            route = await self.ensure_parent_channel(child, parent)
            mine_handle = route["child_handle"] if mine else route["parent_handle"]
            their_handle = route["parent_handle"] if mine else route["child_handle"]
            result = await self.send(
                route["mesh"], mine_handle, their_handle, body, type=type, ref=ref,
                # ``mine_handle`` comes from the pair channel and is a HANDLE
                # this daemon just minted, not a session name
                # (claunch-k1a10).
                sender_is_handle=True,
            )
            sent.append({"session": other, "mesh": route["mesh"], "result": result})
        rest = [t for t in targets if t not in set(kin)]
        if not rest:
            return None, sent
        return (rest[0] if isinstance(to, str) else rest), sent

    # ------------------------------------------------------------------ #
    # urgent one-shot send
    # ------------------------------------------------------------------ #
    def _urgent_target(
        self, home: Mesh, to: str, target_mesh: str
    ) -> Tuple[Mesh, Member]:
        """Which member of which mesh ``to`` names, on THIS daemon.

        ``to`` is a handle in the sender's own mesh, or a session name in any
        mesh here. A member whose session lives on another machine, or whose
        mesh this daemon only mirrors, is refused by name: the urgent path
        types into a terminal this daemon owns and appends to a log this
        daemon is the authority for, and it has neither for those.
        """
        meshes = [self.get(target_mesh)] if target_mesh else list(self._meshes.values())
        hits: List[Tuple[Mesh, Member]] = []
        elsewhere: List[str] = []
        for mesh in meshes:
            for member in mesh.members.values():
                if not (member.session == to or (mesh is home and member.handle == to)):
                    continue
                if mesh.primary or not self._is_local(mesh, member):
                    elsewhere.append(f"{member.handle} in {mesh.name}")
                else:
                    hits.append((mesh, member))
        if not hits:
            if elsewhere:
                raise MeshError(
                    f"{to!r} lives on another machine ({', '.join(elsewhere)}): "
                    "an urgent send is delivered on this daemon only, with no "
                    "relay hop — ask the operator to reach it"
                )
            raise MeshError(
                f"no member named {to!r} in any mesh on this daemon (a handle "
                f"in {home.name!r}, or a session name)"
            )
        own = [h for h in hits if h[0] is home]
        if len(own) == 1:
            return own[0]
        if len(hits) > 1:
            raise MeshError(
                f"{to!r} is a member of {len(hits)} meshes here "
                f"({', '.join(sorted(m.name for m, _ in hits))}) — name one "
                "with target_mesh"
            )
        return hits[0]

    def _urgent_rate_check(self, sender: str, to_key: str) -> None:
        """3 sends per sender per hour, 1 per sender/target pair per 10 min."""
        now = time.monotonic()
        recent = [t for t in self._urgent_sent.get(sender, []) if now - t < URGENT_SENDER_WINDOW]
        self._urgent_sent[sender] = recent
        if len(recent) >= URGENT_PER_SENDER:
            wait = int(URGENT_SENDER_WINDOW - (now - recent[0]))
            raise MeshError(
                f"urgent send limit: {URGENT_PER_SENDER} per hour per sender "
                f"already used — next one allowed in {wait}s"
            )
        last = self._urgent_pair.get((sender, to_key))
        if last is not None and now - last < URGENT_PAIR_GAP:
            raise MeshError(
                f"urgent send limit: {sender!r} already sent {to_key!r} one "
                f"{int(now - last)}s ago — one per pair per "
                f"{int(URGENT_PAIR_GAP // 60)} minutes"
            )

    def urgent_send(
        self,
        name: str,
        sender: str,
        to: str,
        body: str,
        *,
        reason: str,
        target_mesh: str = "",
    ) -> dict:
        """One message to one member the sender is not connected to.

        The exception path for a refusal the member graph would otherwise
        stand on (``_resolve_recipients``): the sender says why, once, and
        the message is delivered and recorded. What it deliberately does not
        do: change ``member_edges``, file or grant a wire request, take a
        list or ``*`` or a selector, or read any caller-supplied
        ``external`` claim — authority comes from ``sender``, the caller's
        own session, and that member's role in mesh ``name``. ``sender`` is
        resolved as a SESSION NAME first (:meth:`_sender_member`), so a
        session whose name matches another member's handle is not handed
        that member's authority (claunch-6xfdv).

        ``sender`` empty means the human operator (the CLI sends no session
        outside a claunch session); an agent sender must hold ``leader`` in
        ``name``. Operators are not rate limited.

        KNOWN LIMIT, not enforced: the daemon cannot tell an agent's HTTP call
        from the operator's, so an agent that omits ``sender`` is treated as
        the unlimited operator. Agents are forbidden from doing that (the CLI
        and the MCP tool always send ``$CLAUNCH_SESSION``); the only
        safeguard is that ``authority: operator`` is written into both audit
        records, so misuse is visible. Same class as the restart gate (see
        CLAUDE.md).

        Delivery is an append to the TARGET mesh's log from a non-member
        label ``urgent:<sender>``, which ``Mesh.connected`` waves through the
        way it does any external sender. The sender's mesh gets an audit
        entry addressed to nobody when the target is in another mesh; the
        target mesh's copy is the message itself, and both carry
        ``ref.urgent``.
        """
        home = self.get(name)
        if not isinstance(to, str) or not to.strip() or to.strip() == "*" or to.startswith("@"):
            raise MeshError(
                "an urgent send names exactly one member (a handle or a "
                "session) — no '*', selector or list"
            )
        to = to.strip()
        reason = str(reason or "").strip()
        if len(reason) < URGENT_MIN_REASON:
            raise MeshError(
                f"an urgent send needs a reason of at least {URGENT_MIN_REASON} "
                "characters — it is written into both meshes' logs"
            )
        text = _CTRL_RE.sub("", str(body or "")).strip()
        if not text:
            raise MeshError("empty message body")
        if sender:
            # Session name first: ``sender`` is the caller's OWN session, not
            # a peer the caller named (claunch-6xfdv). ``resolve_sender``
            # tries the token as a handle first, so a session whose name
            # equals another member's handle was resolved AS that member —
            # and this branch then checks ``holds("leader")`` on the wrong
            # member. That is an authority grant, not a misattribution.
            # ``_sender_member`` is the one place the rule lives; the
            # ``session_first`` judgement is this door's, because urgent's
            # authority question ("operator or leader act") is its own.
            # Its handle fallback stays: no caller of this endpoint names a
            # handle (cli_mesh._cmd_urgent, mesh_mcp, h_mesh_urgent all pass
            # a session), but keeping it leaves the old reading reachable
            # when the token is no session of this daemon.
            member = self._sender_member(home, sender, session_first=True)
            if member is None or not self._is_local(home, member):
                raise MeshError(
                    f"{sender!r} is not a local member of mesh {name!r}: an "
                    "urgent send is an operator or leader act"
                )
            if not member.holds("leader"):
                raise MeshError(
                    f"{member.handle!r} is a {member.role_label()} in mesh "
                    f"{name!r}: only a leader or the operator may send an "
                    "urgent message — ask your leader to send it"
                )
            who, authority, own_session = member.handle, "leader", member.session
        else:
            who, authority, own_session = "operator", "operator", ""
        tmesh, target = self._urgent_target(home, to, target_mesh)
        if target.session == own_session and own_session:
            raise MeshError("an urgent send cannot address yourself")
        to_key = f"{tmesh.name}/{target.handle}"
        if authority != "operator":
            self._urgent_rate_check(who, to_key)
        record = {
            "from": who,
            "from_mesh": home.name,
            "to": target.handle,
            "to_session": target.session,
            "to_mesh": tmesh.name,
            "authority": authority,
            "reason": reason,
            "connected": bool(tmesh is home and home.connected(who, target.handle)),
        }
        head = (
            f"[URGENT one-shot from {who} ({authority}, mesh {home.name}) — "
            f"reason: {reason}]"
        )
        foot = (
            "(No channel was opened. This sender is not connected to you, so "
            "a reply to it is refused: answer through your own leader.)"
        )
        result = self._send_core(
            tmesh, f"urgent:{who}", target.handle, f"{head}\n{text}\n{foot}",
            external=True, type="fyi", ref={URGENT_REF_KEY: record},
        )
        self._flush_guests_soon(tmesh)
        now = time.monotonic()
        if authority != "operator":
            self._urgent_sent.setdefault(who, []).append(now)
            self._urgent_pair[(who, to_key)] = now
        audited = [tmesh.name]
        if tmesh is not home:
            audit = {
                "id": "msg-" + uuid.uuid4().hex[:12],
                "ts": utcnow(),
                "from": f"urgent:{who}",
                "to": [],
                "type": "fyi",
                "epoch": home.authority_epoch,
                "seq": home.next_seq,
                "body": (
                    f"URGENT SEND audit: {who} ({authority}) -> {target.handle} "
                    f"in mesh {tmesh.name} ({target.session}), message "
                    f"{result['id']}. Reason: {reason}"
                ),
                REF_KEY: {URGENT_REF_KEY: {**record, "delivered_id": result["id"]}},
            }
            home.next_seq += 1
            home.messages.append(audit)
            home.seen_ids.add(audit["id"])
            home.last_append = time.monotonic()
            self._append_log(home, audit)
            self._flush_guests_soon(home)
            audited.append(home.name)
        return {**result, "urgent": record, "audited_in": audited}

    async def _resolve_audience(
        self,
        mesh: Mesh,
        sender: str,
        to: Union[str, List[str]],
        *,
        external: bool = False,
        sender_is_handle: bool = False,
    ) -> Tuple[Union[str, List[str]], List[str]]:
        """Expand an audience selector in ``to`` into the handles it names.

        Anything that is not a selector passes through unchanged. A selector
        becomes the connected LOCAL members whose session is an assignee of
        an issue in the selector's board state — the board is this daemon's,
        so a guest member's session name says nothing about it. Returns the
        address and the assignee sessions left out of it (not a member here,
        or not connected to the sender), which the send reports rather than
        dropping silently.
        """
        if not (isinstance(to, str) and to.startswith("@")):
            return to, []
        status = AUDIENCE_SELECTORS.get(to)
        if status is None:
            raise MeshError(
                f"unknown audience selector {to!r} — known: "
                + ", ".join(sorted(AUDIENCE_SELECTORS))
            )
        if self.audience_resolver is None:
            raise MeshError(
                f"audience selector {to!r} needs the board, and this daemon "
                "has none wired — name the handles instead"
            )
        member = self._sender_member(
            mesh, sender, session_first=not external,
            sender_is_handle=sender_is_handle,
        )
        from_handle = member.handle if member is not None else sender
        session = member.session if member is not None else sender
        sessions = set(await self.audience_resolver(session, status))
        handles = sorted(
            m.handle for m in mesh.members.values()
            if m.session in sessions
            and self._is_local(mesh, m)
            and m.handle != from_handle
            and mesh.connected(from_handle, m.handle)
        )
        reached = {mesh.members[h].session for h in handles}
        unreached = sorted(s for s in sessions if s not in reached and s != session)
        if not handles:
            raise MeshError(
                f"{to} resolves to nobody you can reach in mesh {mesh.name!r}: "
                f"no connected member's session holds an issue in {status!r}"
                + (f" (assignees not reached: {', '.join(unreached)})" if unreached else "")
                + " — there is no one this message is for, so nothing was sent"
            )
        return handles, unreached

    def _send_core(
        self,
        mesh: Mesh,
        sender: str,
        to: Union[str, List[str]],
        body: str,
        *,
        external: bool = False,
        type: str = "say",
        reply_to: Optional[str] = None,
        sections: Optional[dict] = None,
        ref: Optional[dict] = None,
        msg_id: Optional[str] = None,
        sender_machine: Optional[str] = None,
        ts: Optional[str] = None,
        sender_is_handle: bool = False,
    ) -> dict:
        """The authoritative append path — primary/owned meshes only.

        ``msg_id`` preserves a guest-generated id (dedupe makes upstream
        retries idempotent); ``sender_machine`` pins which guest the sender
        must belong to when the send arrived over the wire.

        A LOCALLY issued send (``external=False`` with no ``sender_machine``)
        resolves ``sender`` as a session name first (claunch-k1a10): that is
        what ``claunch mesh send`` supplies (``$CLAUNCH_SESSION``, see
        :mod:`claude_launcher.cli_mesh`) and what its contract says the token
        means. See :meth:`_sender_member` for the rule and why the wire and
        internal paths keep :meth:`resolve_sender`.
        """
        member = self._sender_member(
            mesh, sender, session_first=not external and sender_machine is None,
            sender_is_handle=sender_is_handle,
        )
        if member is None and not external:
            raise MeshError(
                f"{sender!r} is neither a handle nor a member session in mesh "
                f"{mesh.name!r} (join first: claunch mesh join {mesh.name})"
            )
        if member is not None and sender_machine is not None:
            if member.machine != sender_machine:
                raise MeshError(
                    f"sender {sender!r} is not a member of daemon {sender_machine!r}"
                )
        if (
            member is not None
            and not external
            and sender_machine is None
            and not self._is_local(mesh, member)
        ):
            # No impersonation: a locally-issued send may only speak as a
            # member whose session lives here. The operator speaks as
            # themselves via external=True.
            raise MeshError(
                f"{member.handle!r} lives on {member.machine!r} — send from "
                "that daemon, or speak as yourself with an external send"
            )
        from_handle = member.handle if member is not None else sender
        body = _CTRL_RE.sub("", str(body)).strip()
        # Read before backpressure narrows ``to`` to a list. The human at the
        # dashboard is not warned: the advisory is about agents spending
        # other agents' turns.
        broadcast = to == "*" and not external
        if broadcast and member is not None and member.role == WORKER_ROLE:
            raise MeshError(worker_broadcast_refusal(from_handle))
        recipients =self._resolve_recipients(mesh, from_handle, to)
        if not recipients:
            raise MeshError(self._nobody_to_deliver_to(mesh, from_handle))
        norm_sections = _normalize_sections(sections, recipients, from_handle)
        if norm_sections is None and not body:
            raise MeshError("empty message body")
        if norm_sections is not None:
            for rcpt in recipients:
                sec = norm_sections.get(rcpt)
                if not _slice_body(body, sec["text"] if sec else None):
                    raise MeshError(
                        f"recipient {rcpt!r} would receive an empty message — "
                        "give a shared body, a section for them, or drop them "
                        "from 'to'"
                    )
        intent = str(type or "say").strip().lower() or "say"
        # ---- the ack rule this send lands under (claunch-uob9j) ------ #
        # A mesh that keeps receipts records acks instead of typing them into
        # the recipient's terminal. A sender that cannot see that sends an ack
        # whose body is never read, concludes "acks do not arrive", and sends
        # the same text again as a say (s7458). The rule lives with the target,
        # so the sender learns it from the send result rather than from
        # whichever note it last happened to read.
        def _ack_mode_for(handle: str) -> str:
            rcpt = mesh.members.get(handle)
            role = getattr(rcpt, "role", "") if rcpt is not None else ""
            return delivery_strategy.ack_mode(mesh.policy, role or "")

        ack_modes = {h: _ack_mode_for(h) for h in recipients}

        # Read ``norm_sections`` through the name, not a copy captured here:
        # backpressure may narrow it to the recipients it did not defer.
        def _intent_for(handle: str) -> str:
            sec = (norm_sections or {}).get(handle) or {}
            own = sec.get("type") if isinstance(sec, dict) else None
            return str(own or intent).strip().lower() or "say"

        def _body_for(handle: str) -> str:
            if norm_sections is None:
                return body
            sec = (norm_sections or {}).get(handle) or {}
            return _slice_body(
                body, sec.get("text") if isinstance(sec, dict) else None
            )

        acks = [h for h in recipients if _intent_for(h) == "ack"]
        receipt_acks = sorted(h for h in acks if ack_modes.get(h) == "receipt")
        # A wire forward (``msg_id`` set) is already accepted somewhere: refusing
        # it here would only lose it, exactly as backpressure's carve-out says.
        if receipt_acks and msg_id is None:
            raise MeshError(
                "this mesh keeps acknowledgements on a receipt record instead of "
                "typing them into the recipient's terminal, so an ack body would "
                f"never reach {', '.join(receipt_acks)}. Send the content as "
                "--type say (or --type fyi for a status update)."
            )
        # ---- backpressure: the door ---------------------------------- #
        # Everything above decided whether the message is well-formed and
        # who it is FOR; this decides whether they can take it. A recipient
        # whose backlog has already reached ``inbox_max`` is not accepting,
        # and the honest answer to its sender is "not delivered, try again"
        # — said here, synchronously, while the sender can still do
        # something else with the turn it was about to spend.
        #
        # Two carve-outs, both deliberate:
        #  * an EXTERNAL sender is the human at the dashboard. They are not
        #    the fan-in this gate exists to bound, they send one message and
        #    read the answer, and they already have "deliver now" for the
        #    backlog. Turning a person away to protect an agent's turn gets
        #    the priority exactly backwards.
        #  * a send that ARRIVED over the wire (``msg_id`` set: a guest's
        #    forward, or a resequenced outbox entry) has already been
        #    accepted somewhere. Refusing it here would not un-send it; it
        #    would only lose it, and lose it silently.
        deferred: List[dict] = []
        if not external and msg_id is None:
            deferred = self.congested_recipients(mesh, recipients)
            if deferred:
                for entry in deferred:
                    self._record_refusal(mesh, entry["handle"], from_handle)
                # The refused message will not exist after this call, so the
                # one thing that must survive it -- that the sender still
                # means to reach these members -- goes on the sender's own
                # loop ledger, where a re-briefing can hand it back.
                if member is not None and self._is_local(mesh, member):
                    loops.queue_refused_send(
                        member.session, mesh.name, deferred, body
                    )
                open_to = [r for r in recipients
                           if r not in {e["handle"] for e in deferred}]
                if not open_to:
                    raise MeshBusy(
                        _busy_notice(deferred), deferred,
                        max((e["retry_after"] for e in deferred), default=0.0),
                    )
                # Some had room. Narrow the ADDRESS rather than the
                # recipient list alone: the log stores the address and
                # delivery re-derives from it (see Mesh.addressed_to), so a
                # ``"*"`` left intact would reach the refused members on the
                # next tick anyway and make the bounce a lie.
                recipients = open_to
                to = open_to
                if norm_sections is not None:
                    norm_sections = {
                        h: sec for h, sec in norm_sections.items()
                        if h in open_to
                    } or None
        msg = {
            "id": msg_id or ("msg-" + uuid.uuid4().hex[:12]),
            "ts": str(ts or "") or utcnow(),
            "from": from_handle,
            "to": to if isinstance(to, str) else list(to),
            "type": intent,
            # (epoch, seq) is the authoritative order. Epoch only moves on an
            # authority handover, so a forced takeover cannot interleave with
            # the old authority's late traffic.
            "epoch": mesh.authority_epoch,
            "seq": mesh.next_seq,
            # The log keeps the full composite; delivery slices per recipient
            # from ``shared`` + ``sections`` (see format_delivery).
            "body": (
                _composite_body(body, norm_sections)
                if norm_sections is not None
                else body
            ),
        }
        if reply_to:
            msg["reply_to"] = str(reply_to)
        if isinstance(ref, dict) and ref:
            msg[REF_KEY] = ref
        if norm_sections is not None:
            msg["shared"] = body
            msg["sections"] = norm_sections
        mesh.next_seq += 1
        self._fold_provisional(mesh, msg["id"])
        mesh.messages.append(msg)
        mesh.seen_ids.add(msg["id"])
        mesh.last_append = time.monotonic()
        self._append_log(mesh, msg)
        self._settle_response_watch(mesh, msg)
        now = time.monotonic()
        if member is not None and self._is_local(mesh, member):
            mesh.activity.setdefault(member.handle, {"anchor": now})[
                "last_sent"
            ] = now
            loops.queue_delivered_send(member.session, mesh.name, recipients)
        for handle in recipients:
            rcpt = mesh.members.get(handle)
            if rcpt is not None and self._is_local(mesh, rcpt):
                mesh._first_pending.setdefault(handle, now)
        self._watch_receipts(mesh, msg, recipients)
        mesh.wake.set()
        remote = [
            h for h in recipients
            if h in mesh.members and not self._is_local(mesh, mesh.members[h])
        ]
        advisories = []
        if norm_sections is None:
            sep = _separable_notice(body, recipients)
            if sep:
                advisories.append(sep)
        else:
            thin = _preamble_only_notice(body, norm_sections, recipients)
            if thin:
                advisories.append(thin)
        note = type_notice(intent)
        if not note and norm_sections:
            for sec in norm_sections.values():
                if sec.get("type"):
                    note = type_notice(sec["type"])
                    if note:
                        break
        if note:
            advisories.append(note)
        if broadcast:
            advisories.append(broadcast_notice(recipients))
        # A recipient whose terminal is gone is the one advisory the sender
        # cannot work out for itself: delivery accepts the message either
        # way, so 'sent' looks identical whether bob is reading or bob died
        # an hour ago. Said FIRST — it changes what the sender does next,
        # while the others only change how it phrases the next message.
        stranded = self.stranded_recipients(mesh, recipients)
        stranded_note = stranded_notice(stranded)
        if stranded_note:
            advisories.insert(0, stranded_note)
        # Ahead of even the stranded note: a partial send is the one outcome
        # where "sent" is true and incomplete at the same time, and the
        # sender has to resend to the rest or it never arrives.
        if deferred:
            advisories.insert(0, _busy_notice(deferred))
        # A long ack on a mesh that DOES type acks in costs the same delivery
        # as any other message, and usually carries work that the sender should
        # have sent as a say. Warning, not a refusal: the text still arrives.
        # ``recipients`` here is the narrowed list, so a deferred member is not
        # warned about on someone else's behalf.
        long_acks = [
            h for h in recipients
            if _intent_for(h) == "ack" and ack_modes.get(h) != "receipt"
            and len(_body_for(h)) >= ACK_LONG_CHARS
        ]
        ack_warning = None
        if long_acks:
            longest = max(len(_body_for(h)) for h in long_acks)
            ack_warning = (
                f"this ack is {longest} characters and is typed into the terminal "
                "like any other message here. If it carries work or an answer "
                "rather than a receipt of the message, send it as --type say."
            )
        # ``ack`` is the target's rule, not a guess from a note: ``receipt``
        # means the record is the only trace of an ack; anything else is typed
        # in. When one audience's roles differ, the strictest wins, because the
        # sender acts on the value that could lose text.
        ack_values = set(ack_modes.values())
        ack_field = (
            "receipt" if "receipt" in ack_values
            else (ack_values.pop() if len(ack_values) == 1 else "mixed")
        )
        return {
            **msg,
            "recipients": recipients,
            "queued": False,
            # The ack rule of the mesh this message went to, so the sender does
            # not have to infer it from the note of whatever it last received
            # (claunch-uob9j).
            "ack": ack_field,
            # Present only for an ack long enough to be worth re-sending as a
            # say (ACK_LONG_CHARS); the message itself was delivered.
            "ack_warning": ack_warning,
            # Recipients this send was refused for — their backlog is at the
            # cap. Not an error here (others took it); the whole-send
            # refusal is MeshBusy. Same shape either way, so a caller marks
            # the rows the same way in both.
            "deferred": deferred,
            # Accepted and queued, but nothing there to read it — see
            # stranded_notice(). Structured as well as prose so a dashboard
            # can mark the row without parsing the sentence.
            "undeliverable": stranded,
            # Remote recipients ride the guest fanout; when the relay is down
            # they are queued (durably, via the guest cursor) until reconnect.
            "queued_remote": remote if not self.relay_connected() else [],
            "remote": remote,
            "batched": norm_sections is not None,
            "expects_reply": expects_reply(intent, mesh.policy),
            # Advisory, not an error: an unknown intent invites reply-all,
            # and a body @-addressing several recipients wants to be a batch.
            "notice": " ".join(advisories) if advisories else None,
        }

    async def _send_from_mirror(
        self,
        mesh: Mesh,
        sender: str,
        to: Union[str, List[str]],
        body: str,
        *,
        external: bool,
        type: str,
        reply_to: Optional[str],
        sections: Optional[dict],
        ref: Optional[dict] = None,
        sender_is_handle: bool = False,
    ) -> dict:
        """Forward a mirror-side send to the primary (or queue it durably).

        Validation that can fail fast happens here against the mirror's
        converged roster; the primary re-validates authoritatively. Only a
        *transport* failure queues — an application rejection surfaces.

        ``sender`` is resolved by :meth:`_sender_member` — session name first
        for a local send — for the same reason as :meth:`_send_core`
        (claunch-k1a10). This door has no ``sender_machine``: nothing that
        arrived over the wire reaches it (a peer's send is sequenced on the
        authority, through :meth:`peer_send_accept`), so ``external`` is the
        only carve-out here. The locality judgement that follows
        (``member.machine != self.machine``) is this door's own and is
        unchanged — the helper does not decide it.
        """
        member = self._sender_member(
            mesh, sender, session_first=not external,
            sender_is_handle=sender_is_handle,
        )
        if member is None and not external:
            raise MeshError(
                f"{sender!r} is neither a handle nor a member session in mesh "
                f"{mesh.name!r} (join first: claunch mesh join {mesh.name})"
            )
        if member is not None and not external and member.machine != self.machine:
            raise MeshError(
                f"{sender!r} is not a member on this daemon — send from the "
                f"daemon that owns that session"
            )
        from_handle = member.handle if member is not None else sender
        body = _CTRL_RE.sub("", str(body)).strip()
        recipients = self._resolve_recipients(mesh, from_handle, to)
        if not recipients:
            raise MeshError(self._nobody_to_deliver_to(mesh, from_handle))
        norm_sections = _normalize_sections(sections, recipients, from_handle)
        if norm_sections is None and not body:
            raise MeshError("empty message body")
        intent = str(type or "say").strip().lower() or "say"
        entry: dict = {
            "id": "msg-" + uuid.uuid4().hex[:12],
            "ts": utcnow(),
            "from": from_handle,
            "to": to if isinstance(to, str) else list(to),
            "type": intent,
            "body": body,
        }
        if external:
            entry["external"] = True
        if reply_to:
            entry["reply_to"] = str(reply_to)
        if isinstance(ref, dict) and ref:
            entry[REF_KEY] = ref
        if norm_sections is not None:
            entry["sections"] = norm_sections
        if member is not None and self._is_local(mesh, member):
            now = time.monotonic()
            mesh.activity.setdefault(member.handle, {"anchor": now})[
                "last_sent"
            ] = now
        # Order preservation: while a backlog exists, new sends must line up
        # behind it even if the primary is reachable again.
        if not mesh.outbox and self.peer_transport is not None:
            try:
                result = await self._peer_call_primary(
                    mesh, "/peer/mesh/send", {"message": entry}
                )
            except PeerUnreachable:
                pass  # fall through to the outbox
            else:
                result.setdefault("queued", False)
                # The authority judged liveness for the members IT hosts;
                # ours are remote from there and came back unjudged. Merge
                # our half in, so a sender on a mirror hears about a dead
                # peer in the same room it is standing in.
                self._merge_stranded(mesh, result, recipients)
                return result
        mesh.outbox.append(entry)
        self._persist_outbox(mesh)
        self._flush_upstream_soon(mesh)
        # The authority is down but our peers need not be: push straight to
        # the daemons hosting the recipients so the conversation continues.
        # The outbox still holds the message for sequencing on reconnect.
        if self._fast_targets(mesh, recipients):
            try:
                await self._fast_deliver(mesh, entry)
            except Exception:  # noqa: BLE001 — the send is already queued
                log.exception("mesh %r: fast-path delivery failed", mesh.name)
        direct = list(entry.get("fast_sent") or [])
        result = {
            **entry,
            "queued": True,
            "recipients": [],
            "remote": [],
            "queued_remote": [],
            "undeliverable": [],
            # Shape parity with the sequenced path: nothing was refused here
            # because nothing was judged here — the authority is down, and
            # it is the authority that holds the door.
            "deferred": [],
            "batched": norm_sections is not None,
            "expects_reply": expects_reply(intent, mesh.policy),
            "notice": (
                f"queued: authority daemon {mesh.primary!r} is unreachable — "
                "the message will be sequenced on reconnect"
                + (
                    f"; delivered directly to {', '.join(sorted(direct))}"
                    if direct else ""
                )
            ),
        }
        self._merge_stranded(mesh, result, recipients)
        return result

    def _merge_stranded(
        self, mesh: Mesh, result: dict, recipients: Iterable[str]
    ) -> None:
        """Fold this daemon's own liveness judgement into a send ``result``.

        Only ever ADDS: the entries already there were judged by whichever
        daemon hosts those members, and it is the one that can see them.
        The notice goes in front of whatever else the send had to say —
        'the recipient is dead' outranks 'this looks like a batch'.
        """
        mine = self.stranded_recipients(mesh, recipients)
        if not mine:
            result.setdefault("undeliverable", [])
            return
        known = {e.get("handle") for e in (result.get("undeliverable") or [])}
        merged = list(result.get("undeliverable") or [])
        merged += [e for e in mine if e["handle"] not in known]
        result["undeliverable"] = merged
        note = stranded_notice(mine)
        prior = result.get("notice")
        result["notice"] = f"{note} {prior}" if prior else note

    @staticmethod
    def _nobody_to_deliver_to(mesh: Mesh, from_handle: str) -> str:
        """Why a send resolved to nobody — an empty mesh and a fully isolated
        member look identical at the call site and need opposite fixes."""
        others = [h for h in mesh.members if h != from_handle]
        if not others:
            return f"mesh {mesh.name!r} has no other members to deliver to"
        return (
            f"{from_handle!r} is not connected to any of the "
            f"{len(others)} other member(s) of mesh {mesh.name!r} — ask the "
            "session that spawned you to connect you to a peer"
        )

    def stranded_recipients(self, mesh: Mesh, recipients: Iterable[str]) -> List[dict]:
        """Which of ``recipients`` have no terminal left to read a message.

        Only LOCAL members can be answered here: a guest member's liveness is
        its own daemon's to know, and the roster already reports that through
        ``reachability`` (remote-connected / remote-disconnected). Guessing on
        their behalf would put a respawn hint in front of a sender who cannot
        run it.

        Each entry is ``{handle, session, state}`` with ``state`` one of
        ``exited`` (respawnable — the record is kept) or ``missing`` (the
        record itself is gone, so nothing can revive it). Both are states
        :meth:`_deliver_to` already refuses to deliver into; this is the same
        judgement, made where the SENDER can still act on it.
        """
        out: List[dict] = []
        for handle in recipients:
            member = mesh.members.get(handle)
            if member is None or not self._is_local(mesh, member):
                continue
            # A held recipient is asleep, not gone: :meth:`_deliver_to` wakes
            # it and delivers after the respawn (claunch-8tvq7). Reporting it
            # here told senders to stop sending to a session that would have
            # read the message.
            if self._asleep(member.session):
                continue
            try:
                session = self.manager.get(member.session)
            except ManagerError:
                out.append(
                    {"handle": handle, "session": member.session, "state": "missing"}
                )
                continue
            if session.exited:
                out.append(
                    {"handle": handle, "session": member.session, "state": "exited"}
                )
        return out

    def _resolve_recipients(
        self,
        mesh: Mesh,
        from_handle: str,
        to: Union[str, List[str]],
        *,
        strict: bool = True,
    ) -> List[str]:
        """Expand and validate ``to``, honouring the member graph.

        ``strict=False`` filters unreachable targets instead of refusing
        them. That is for re-resolving a message the authority has *already*
        accepted (the fast path): its recipients were checked when it was
        admitted, and an edge cut in the meantime must narrow the delivery,
        not raise inside a background worker.

        The graph is applied here rather than at the API edge because every
        send — local, MCP, relayed from a guest, sliced out of a batch —
        funnels through this one call. An ACL with a second entrance is not
        an ACL.

        ``*`` narrows silently to the sender's neighbours (a broadcast means
        "everyone I can reach", and has always excluded the sender itself),
        while a handle named explicitly and unreachable is an error: the
        agent asked for that peer by name and must not be told it was
        delivered.
        """
        if to == "*":
            return [
                h for h in mesh.members
                if h != from_handle and mesh.connected(from_handle, h)
            ]
        targets = [to] if isinstance(to, str) else list(to)
        unknown = [t for t in targets if t not in mesh.members]
        if unknown:
            if not strict:
                targets = [t for t in targets if t not in set(unknown)]
            else:
                elsewhere = self._routes_elsewhere(mesh, from_handle, unknown)
                raise MeshError(
                    f"unknown recipient(s) in mesh {mesh.name!r}: "
                    f"{', '.join(unknown)}"
                    + (f"\n{wire.elsewhere_note(elsewhere)}" if elsewhere else "")
                )
        cut = [
            t for t in targets
            if t != from_handle and not mesh.connected(from_handle, t)
        ]
        if cut and not strict:
            return [t for t in targets if t not in set(cut)]
        if cut:
            reachable = ", ".join(mesh.neighbours(from_handle)) or "(nobody)"
            # A blacklisted pair is somebody's decision, and the sender is told
            # whose and why (the entry's record) instead of "no connection".
            barred = {
                t: note for t in cut
                if (note := mesh.blacklist_refusal(from_handle, t)) is not None
            }
            plain = sorted(t for t in cut if t not in barred)
            # The refusal stands — the graph is an ACL, and nothing here
            # delivers the message. What changes is that the ask is not thrown
            # away with it: this is the one moment an agent names, unprompted,
            # the exact peer it needs, and it used to be spent on a string
            # telling it to relay through somebody. See :mod:`wire`.
            filed = [self.file_wire_request(mesh, from_handle, t) for t in sorted(cut)]
            notes = "\n".join(
                wire.filed_note(req, mesh.name) for req in filed if req is not None
            )
            # Last, after the request is on file: the way through goes where
            # the eye lands, and the request stays recorded for the approver.
            elsewhere = self._routes_elsewhere(mesh, from_handle, sorted(cut))
            head = "\n".join(barred[t] for t in sorted(barred))
            if plain:
                line = (
                    f"{from_handle!r} has no connection to {', '.join(plain)} "
                    f"in mesh {mesh.name!r} — it can reach: {reachable}."
                )
                head = f"{head}\n{line}" if head else line
            else:
                head += f" — it can reach: {reachable}."
            raise MeshError(
                head
                + (f"\n{notes}" if notes else "")
                + (f"\n{wire.elsewhere_note(elsewhere)}" if elsewhere else "")
            )
        return targets

    def _routes_elsewhere(
        self, mesh: Mesh, from_handle: str, names: Sequence[str]
    ) -> List[tuple]:
        """Other meshes where the sender's session already reaches each name.

        ``names`` are what the sender typed — a handle in ``mesh``, or for an
        unknown recipient possibly a session name or a handle it wears
        elsewhere. Matched by *session*, because that is what is the same
        thing across meshes. Local members only: a remote member's session
        name says nothing on this daemon. Returns ``(name, mesh, handle
        there)`` rows for :func:`wire.elsewhere_note`.
        """
        sender = mesh.members.get(from_handle)
        if sender is None or not self._is_local(mesh, sender) or not sender.session:
            return []
        wanted = {}
        for name in names:
            member = mesh.members.get(name)
            if member is not None:
                if self._is_local(mesh, member) and member.session:
                    wanted[name] = member.session
            else:
                wanted[name] = name
        rows = []
        for other_name in sorted(self._meshes):
            other = self._meshes[other_name]
            if other is mesh:
                continue
            me = self.member_for_session(other, sender.session)
            if me is None:
                continue
            for name, session in wanted.items():
                target = self.member_for_session(other, session)
                if target is None and session in other.members:
                    candidate = other.members[session]
                    target = candidate if self._is_local(other, candidate) else None
                if target is None or target.handle == me.handle:
                    continue
                if other.connected(me.handle, target.handle):
                    rows.append((name, other.name, target.handle))
        return rows

    def history(self, name: str, limit: int = 50) -> List[dict]:
        mesh = self.get(name)
        return mesh.messages[-limit:] if limit > 0 else list(mesh.messages)

    #: How many of a mesh's newest log records :meth:`wake_history` reads. The
    #: window a caller asks for is what bounds the answer; this only keeps a
    #: busy room's whole history from being walked on a wait entry.
    WAKE_HISTORY_SCAN = 4000

    def wake_history(self, session: str, since: str) -> List[dict]:
        """The messages typed into ``session`` at or after ``since``, oldest
        first (claunch-gbja0).

        A ``wait.wake`` wait is woken by a delivery that lands while it is
        awaiting; a message that arrives while the run is still finishing the
        step that asks for the answer is typed in before the wait exists. The
        engine's wait entry reads this record rather than the daemon keeping
        unmatched deliveries as state, and matches it with the rules a
        delivery would have used.

        Each row has the shape :meth:`_note_delivered` hands the delivery
        hooks -- ``id``, ``from``, ``type``, ``body`` -- and both ``type`` and
        ``body`` are the ones THIS member experienced: a sectioned batch gives
        each recipient its own, and a typed signal lives on the first line of
        exactly that text. Addressing is re-derived with
        :meth:`Mesh.addressed_to`, the same door delivery and ``pending`` use,
        so an edge cut after the fact is honoured here too.

        An ack the delivery strategy records as a receipt instead of typing in
        is left out (see :meth:`_would_be_a_receipt`): such a message never
        started a turn, so it must not end a wait either.
        """
        if not session or not since:
            return []
        found: Dict[str, tuple] = {}
        for row in self.meshes_for_session(session):
            mesh = self._meshes.get(row["mesh"])
            handle = str(row.get("handle") or "")
            role = str(row.get("role") or "")
            if mesh is None or not handle:
                continue
            for msg in mesh.messages[-self.WAKE_HISTORY_SCAN:]:
                ts = str(msg.get("ts") or "")
                if ts < since or not mesh.addressed_to(msg, handle):
                    continue
                kind = msg_type_for(msg, handle)
                if self._would_be_a_receipt(mesh, kind, role):
                    continue
                key = str(msg.get("id") or "")
                if not key:
                    continue
                found[key] = (ts, {"id": msg.get("id"), "from": msg.get("from"),
                                   "type": kind,
                                   "body": recipient_body(msg, handle)})
        return [msg for _ts, msg in sorted(found.values(), key=lambda row: row[0])]

    @staticmethod
    def _would_be_a_receipt(mesh: Mesh, kind: str, role: str) -> bool:
        """Whether a delivery holding only this message would be recorded as a
        receipt instead of typed into the terminal (claunch-gbja0).

        :meth:`_record_acks_as_receipt` decides per BLOCK and the receipt row
        it writes keeps a count and the senders, not the message ids -- so the
        record cannot say which ack was absorbed and a block cannot be rebuilt
        from it. This is the per-message approximation of that answer.

        It errs on the quiet side. An ack that rode in a mixed block (an ack
        and a say addressed together) is typed in whole, and a delivery on it
        wakes the wait today; this rule still leaves that ack out of the entry
        lookup. The opposite error -- waking on something that was never typed
        in -- is what the rule removes, and that is the one that costs a turn.
        """
        kind = str(kind or "").strip().lower()
        if kind not in delivery_strategy.RECEIPT_TYPES:
            return False
        try:
            res = delivery_strategy.resolve_mesh(mesh.policy, [kind], role)
        except Exception:  # noqa: BLE001 - a broken policy delivers as before
            return False
        return res.applied == "receipt"

    def history_annotated(self, name: str, limit: int = 50) -> List[dict]:
        """:meth:`history`, with every message told where it got to.

        Apart from ``history`` rather than folded into it: the annotation
        re-resolves every recipient against the member graph, per message, and
        the readers that only want the log as it was written (the CLI, the
        wire format a peer syncs) should not pay for a view's question.
        """
        mesh = self.get(name)
        start = max(0, len(mesh.messages) - limit) if limit > 0 else 0
        return [
            {**m, **mesh.delivery_of(m, start + i)}
            for i, m in enumerate(mesh.messages[start:])
        ]

    def history_annotated_page(
        self,
        name: str,
        *,
        limit: int = 50,
        offset: int = 0,
        message_filter: str = "all",
    ) -> dict:
        """A bounded, annotated history page for the dashboard.

        ``offset`` counts backwards from the newest matching message.  The
        returned messages retain their chronological order, which keeps the
        mesh log chat-like while allowing its default view to avoid building
        a large historical DOM.

        ``current`` and ``archived`` are based on the current status of local
        session members.  A remote member is current here because its daemon
        owns the corresponding session record.
        """
        mesh = self.get(name)
        if message_filter not in {"all", "current", "archived"}:
            raise MeshError(f"unknown message filter {message_filter!r}")

        archived_handles = set()
        for handle, member in mesh.members.items():
            if not self._is_local(mesh, member):
                continue
            try:
                if self.manager.get(member.session).archived_at:
                    archived_handles.add(handle)
            except ManagerError:
                continue

        def is_archived(message: dict) -> bool:
            # A broadcast names every current member.  Direct messages name
            # their sender and recipients when those names are members; an
            # external sender alone is insufficient to make a message old.
            handles = []
            sender = message.get("from")
            if sender in mesh.members:
                handles.append(sender)
            recipients = message.get("to")
            if recipients == "*":
                handles.extend(mesh.members)
            elif isinstance(recipients, list):
                handles.extend(h for h in recipients if h in mesh.members)
            elif recipients in mesh.members:
                handles.append(recipients)
            return bool(handles) and all(h in archived_handles for h in handles)

        rows = []
        counts = {"all": len(mesh.messages), "current": 0, "archived": 0}
        for index, message in enumerate(mesh.messages):
            category = "archived" if is_archived(message) else "current"
            counts[category] += 1
            if message_filter == "all" or message_filter == category:
                rows.append((index, message))

        total = len(rows)
        end = max(0, total - offset)
        start = max(0, end - limit) if limit else end
        page = rows[start:end]
        return {
            "messages": [
                {**message, **mesh.delivery_of(message, index)}
                for index, message in page
            ],
            "page": {
                "filter": message_filter,
                "limit": limit,
                "offset": offset,
                "total": total,
                "counts": counts,
                "has_newer": offset > 0,
                "has_older": start > 0,
            },
        }

    # ------------------------------------------------------------------ #
    # policy config
    # ------------------------------------------------------------------ #
    def set_policy(self, name: str, patch: dict, *, by: str = "") -> dict:
        """Apply a partial policy edit (validated deep-merge) and persist.

        Primary-only: the policy engine runs on the mesh's owner, so a
        mirror's copy is read-only (it syncs from the primary).
        """
        mesh = self.get(name)
        if mesh.primary:
            raise MeshError(
                f"mesh {name!r} is a mirror — policy is owned by the primary "
                f"daemon ({mesh.primary}); edit it there"
            )
        try:
            merged = mesh_policy.merge_policy(mesh.policy, patch)
        except mesh_policy.PolicyError as exc:
            raise MeshError(f"bad policy: {exc}") from None
        self._commit_policy(mesh, merged, by=by)
        return mesh.policy

    def _commit_policy(self, mesh: Mesh, merged: dict, *, by: str = "") -> None:
        """Install a validated policy, persist it and record the change of
        its delivery blocks in the history (claunch-2ybw3.1)."""
        before = delivery_strategy.mesh_history_view(mesh.policy)
        mesh.policy = merged
        delivery_strategy.record_change(
            f"mesh:{mesh.name}", before, delivery_strategy.mesh_history_view(merged), by=by)
        self._persist_def(mesh)
        self._flush_guests_soon(mesh)

    def revert_policy(self, name: str, *, by: str = "") -> dict:
        """Put back the delivery blocks the last recorded change replaced.

        The revert is itself a change, so a second revert undoes the first.
        Only ``delivery`` and ``reply`` are history-kept; the nudge sections
        keep their own controls."""
        mesh = self.get(name)
        if mesh.primary:
            raise MeshError(
                f"mesh {name!r} is a mirror — policy is owned by the primary "
                f"daemon ({mesh.primary}); revert it there"
            )
        found, before = delivery_strategy.previous_value(f"mesh:{mesh.name}")
        if not found:
            raise MeshError(f"mesh {name!r} has no recorded delivery policy change")
        merged = copy.deepcopy(mesh.policy)
        defaults = mesh_policy.default_policy()
        for section in ("delivery", "reply"):
            merged[section] = (before or {}).get(section) or defaults[section]
        try:
            merged = mesh_policy.merge_policy(mesh_policy.default_policy(), merged)
        except mesh_policy.PolicyError as exc:
            raise MeshError(f"recorded policy no longer validates: {exc}") from None
        self._commit_policy(mesh, merged, by=by)
        return mesh.policy

    def apply_delivery_preset(self, name: str, preset: str, *, dry_run: bool = False,
                              by: str = "", expect: Any = None) -> dict:
        """Replace the mesh's ``delivery`` block with preset ``preset``
        (claunch-trh9f.6, ``delivery_strategy.MESH_PRESETS``), recorded in
        the history like any other change so ``revert_policy`` undoes it.
        With ``dry_run`` nothing is written: the answer only says what would
        change. ``expect`` is the ``delivery`` block the caller showed before
        asking (claunch-trh9f.6.2): when a write finds the mesh holding a
        different block, it raises :class:`PolicyConflict` and writes nothing,
        the check ``notice_delivery`` presets already make. Returns
        ``{policy, preset, changes, dry_run}``."""
        mesh = self.get(name)
        if mesh.primary and not dry_run:
            raise MeshError(
                f"mesh {name!r} is a mirror — policy is owned by the primary "
                f"daemon ({mesh.primary}); edit it there"
            )
        try:
            before = delivery_strategy.normalize_mesh_delivery(mesh.policy.get("delivery") or {})
            after = delivery_strategy.preset_mesh_delivery(preset, before)
        except delivery_strategy.StrategyError as exc:
            raise MeshError(f"bad policy: {exc}") from None
        changes = delivery_strategy.preset_changes(before, after, "strategies")
        if not dry_run and expect is not None:
            try:
                shown = delivery_strategy.normalize_mesh_delivery(expect)
            except delivery_strategy.StrategyError as exc:
                raise MeshError(f"bad expect: {exc}") from None
            if shown != before:
                raise PolicyConflict(
                    f"mesh {name!r} delivery changed since it was read; "
                    "nothing was written", before)
        if not dry_run:
            merged = copy.deepcopy(mesh.policy)
            merged["delivery"] = after
            try:
                merged = mesh_policy.merge_policy(mesh_policy.default_policy(), merged)
            except mesh_policy.PolicyError as exc:
                raise MeshError(f"bad policy: {exc}") from None
            self._commit_policy(mesh, merged, by=by)
        return {"policy": mesh.policy, "preset": delivery_strategy.mesh_preset_of(after),
                "changes": changes, "dry_run": bool(dry_run)}

    def policy_history(self, name: str) -> List[dict]:
        mesh = self.get(name)
        return delivery_strategy.history(f"mesh:{mesh.name}")

    # ------------------------------------------------------------------ #
    # roles: the vocabulary this mesh's handles resolve into
    # ------------------------------------------------------------------ #
    def _resolve_role(self, mesh: Mesh, handle: str, role: str) -> str:
        """Settle the role to STORE for a joining member.

        Resolved once, here, and kept as a plain string: a later role-set
        upload never rewrites it (uploads are not retroactive). A member whose
        role the vocabulary later drops simply matches no rule.

        This is also where an ``exclusive`` role is enforced — every join
        funnel (local, guest, establishment) resolves through here on the
        authority, so a second live holder is refused in exactly one place.
        """
        try:
            resolved = mesh.roleset.resolve(handle, role)
        except mesh_roles.RoleError as exc:
            raise MeshError(str(exc)) from None
        holder = self.exclusive_holder(mesh, handle, role)
        if holder is not None:
            raise MeshConflict(
                f"role {resolved!r} is exclusive in mesh {mesh.name!r} and "
                f"{holder.handle!r} already holds it — join under another "
                f"role (a crew of your own makes you a worker that "
                f"integrates upward), or have {holder.handle!r} leave "
                f"first"
            )
        return resolved

    def _resolve_subroles(
        self, mesh: Mesh, primary: str, subroles: Sequence[str]
    ) -> List[str]:
        """Settle the subroles to STORE next to ``primary``.

        Each name goes through the same alias index the primary does, so
        ``--subrole qa`` stores ``reviewer``; an unknown name is refused, not
        dropped, for the reason ``RoleSet.resolve`` gives. The primary is
        never repeated as a subrole, and an ``exclusive`` role is exclusive
        however it is held — a second live ``leader`` is refused whether it
        arrives as a primary or as a subrole.

        A ``leader`` always holds ``merger`` (claunch-lhgfx) when the mesh's
        vocabulary has it: it is added here, on every join and role change
        that settles a leader, so it cannot be dropped while the member
        leads. Records written before this stay as they are; the landing
        route takes a leader as a merger regardless
        (:mod:`.landing_route`).
        """
        out: List[str] = []
        for name in _read_subroles(list(subroles)):
            canon = mesh.roleset.canonical(name)
            if canon is None:
                known = ", ".join(sorted(mesh.roleset.roles))
                raise MeshError(f"unknown subrole {name!r} (known: {known})")
            if canon == primary or canon in out:
                continue
            role_def = mesh.roleset.get(canon)
            if role_def is not None and role_def.exclusive:
                holder = self._live_holder(mesh, canon)
                if holder is not None:
                    raise MeshConflict(
                        f"role {canon!r} is exclusive in mesh {mesh.name!r} "
                        f"and {holder.handle!r} already holds it — it cannot "
                        f"be taken as a subrole either"
                    )
            out.append(canon)
        if (primary == LEADER_ROLE and LEADER_IMPLIES not in out
                and mesh.roleset.get(LEADER_IMPLIES) is not None):
            out.append(LEADER_IMPLIES)
        return out

    def _new_member(
        self, mesh: Mesh, handle: str, session: str, role: str,
        subroles: Sequence[str], *, machine: str = "",
    ) -> Member:
        """A member record with its role AND subroles resolved for this mesh.

        The one constructor every join funnel uses, so a subrole is settled in
        exactly the place the primary is.
        """
        primary = self._resolve_role(mesh, handle, role)
        return Member(
            handle, session, machine=machine, role=primary,
            subroles=self._resolve_subroles(mesh, primary, subroles),
        )

    def exclusive_holder(
        self, mesh: Mesh, handle: str, role: str,
        subroles: Sequence[str] = (),
    ) -> Optional[Member]:
        """The live member blocking ``(handle, role)`` from joining, or None.

        Public so session creation can ask the question BEFORE building
        anything (``onboard.preflight``): a create that would come up outside
        its mesh is refused outright rather than half-succeeding. A role the
        vocabulary cannot resolve answers None — the join itself refuses it
        with the right message, and this check must not shadow that one.
        ``subroles`` are checked the same way: an exclusive role held live by
        somebody blocks a joiner that names it in either position.
        """
        try:
            resolved = mesh.roleset.resolve(handle, role)
        except mesh_roles.RoleError:
            return None
        wanted = [resolved] + [
            c for c in (
                mesh.roleset.canonical(n) for n in _read_subroles(list(subroles))
            )
            if c
        ]
        for name in wanted:
            role_def = mesh.roleset.get(name)
            if role_def is None or not role_def.exclusive:
                continue
            holder = self._live_holder(mesh, name)
            if holder is not None:
                return holder
        return None

    def set_subroles(
        self, name: str, handle: str, *,
        add: Sequence[str] = (), remove: Sequence[str] = (),
        replace: Optional[Sequence[str]] = None,
    ) -> Member:
        """Change a live member's subroles, leaving its primary role alone.

        :meth:`set_member_roles` with no ``role`` — kept under this name for the
        callers that only ever meant the subroles.
        """
        return self.set_member_roles(
            name, handle, add=add, remove=remove, replace=replace
        )

    def set_member_roles(
        self, name: str, handle: str, *,
        role: Optional[str] = None,
        add: Sequence[str] = (), remove: Sequence[str] = (),
        replace: Optional[Sequence[str]] = None,
        auto: str = "",
    ) -> Member:
        """Change a live member's roles: its primary and/or its subroles.

        ``role`` replaces the primary — what the member IS: its stance, its
        briefing, the label the roster prints first. ``replace`` sets the
        whole subrole list; otherwise ``remove`` is applied, then ``add``.
        A name given as the new primary is dropped from the subroles, and the
        old primary is not kept unless it is named among them. Every name is
        resolved through the vocabulary exactly as a join resolves it, and an
        exclusive role is refused while somebody ELSE holds it live.

        Every lookup that asks "who holds role X" reads :attr:`Member.roles`
        at call time, so the change is in force as soon as this returns. What
        cannot follow on its own is the member's terminal: a local member is
        typed a notice of the change, carrying the new primary's stance when
        the primary moved (:meth:`role_change_block`), and the edges the
        mesh's ``auto_link`` rules grant the new roles are opened
        (:meth:`_rewire_roles`). Membership is the authority's, so on a
        mirror this is refused with the daemon to ask.

        ``auto`` is the daemon's own reason when it, not a person, makes the
        change (:meth:`grant_auto_subrole`): the subroles it adds are recorded
        in :attr:`Member.auto_subroles` with that reason. A change without it
        is a person's: a subrole it removes goes on :attr:`Member.declined`,
        so the daemon does not grant it back, and one it adds leaves both.
        """
        mesh = self.get(name)
        self._require_authority(mesh, "membership")
        member = mesh.members.get(handle)
        if member is None:
            raise MeshError(f"no member {handle!r} in mesh {name!r}")
        before_role, before_subs = member.role, list(member.subroles)
        # Resolve against a roster that no longer counts this member's own
        # holdings, so keeping a role it already has is not refused as a
        # second holder of it.
        member.role, member.subroles = "", []
        try:
            primary = before_role
            if role is not None and str(role).strip():
                given = str(role).strip().lower()
                canon = mesh.roleset.canonical(given)
                if canon is None:
                    known = ", ".join(sorted(mesh.roleset.roles))
                    raise MeshError(f"unknown role {role!r} (known: {known})")
                role_def = mesh.roleset.get(canon)
                if role_def is not None and role_def.exclusive:
                    holder = self._live_holder(mesh, canon)
                    if holder is not None:
                        raise MeshConflict(
                            f"role {canon!r} is exclusive in mesh "
                            f"{mesh.name!r} and {holder.handle!r} already "
                            f"holds it"
                        )
                primary = canon
            if replace is not None:
                wanted = list(replace)
            else:
                drop = set(_read_subroles(list(remove)))
                drop |= {
                    c for c in (mesh.roleset.canonical(n) for n in drop) if c
                }
                wanted = [r for r in before_subs if r not in drop] + list(add)
            resolved = self._resolve_subroles(mesh, primary, wanted)
        except MeshError:
            member.role, member.subroles = before_role, before_subs
            raise
        member.role, member.subroles = primary, resolved
        added = [r for r in resolved if r not in before_subs]
        dropped = [r for r in before_subs if r not in resolved]
        before_marks = (dict(member.auto_subroles), list(member.declined))
        for r in dropped:
            member.auto_subroles.pop(r, None)
        if auto:
            for r in added:
                member.auto_subroles[r] = auto
        else:
            for r in added:
                member.auto_subroles.pop(r, None)
            member.declined = [r for r in member.declined if r not in added]
            member.declined += [r for r in dropped if r not in member.declined]
        if primary == LEADER_ROLE:
            # A leader's merger comes from the leader rule, never as a grant
            # a person could take back (claunch-lc2n3).
            member.auto_subroles.pop(LEADER_IMPLIES, None)
        if (primary, resolved) == (before_role, before_subs):
            if (dict(member.auto_subroles), list(member.declined)) != before_marks:
                self._roster_changed(mesh)
        else:
            log.info(
                "mesh %r: %r roles %s -> %s", mesh.name, handle,
                "+".join([before_role, *before_subs]), member.role_label(),
            )
            opened = self._rewire_roles(mesh, member)
            self._roster_changed(mesh)
            self._role_notice_soon(
                mesh, member, before_role, before_subs, opened
            )
        return member

    def grant_auto_subrole(
        self, session: str, role: str, reason: str
    ) -> List[Tuple[str, str]]:
        """Give ``session`` the subrole ``role`` in every mesh it is in, on
        the daemon's own account; ``[(mesh, handle), ...]`` it was given in.

        Skipped, silently, where the member already holds the role, where a
        person removed it before (:attr:`Member.declined`), where the mesh's
        vocabulary has no such role, and on a mirror (membership is the
        authority's). Each grant goes through :meth:`set_member_roles` with
        ``auto=reason``, so the member is typed a notice that names the
        reason and how a person takes the role back.
        """
        granted: List[Tuple[str, str]] = []
        for mesh in self.list():
            if mesh.primary or mesh.roleset.canonical(role) != role:
                continue
            for handle in sorted(mesh.members):
                member = mesh.members[handle]
                if member.session != session or not self._is_local(mesh, member):
                    continue
                if role in member.roles or role in member.declined:
                    continue
                # A leader already counts as a merger, and the leader rule,
                # not this grant, gives it the subrole (claunch-lc2n3).
                if role == LEADER_IMPLIES and member.role == LEADER_ROLE:
                    continue
                try:
                    self.set_member_roles(
                        mesh.name, handle, add=[role], auto=reason
                    )
                except MeshError as exc:
                    log.info("mesh %r: auto %s for %r refused: %s",
                             mesh.name, role, handle, exc)
                    continue
                granted.append((mesh.name, handle))
        return granted

    def _rewire_roles(self, mesh: Mesh, member: Member) -> List[str]:
        """Edges a role change opens. None are stored any more: the link
        strategy reads the member's roles at every question (a member made
        ``leader`` reaches everyone from that moment), so there is nothing to
        write down. Kept so the role-change notice keeps its shape."""
        return []

    def role_change_block(
        self, mesh: Mesh, member: Member, before_role: str,
        before_subs: Sequence[str], opened: Sequence[str] = (),
    ) -> str:
        """The notice typed into a member whose roles were just changed.

        A changed primary carries the new stance in full, with its text id,
        exactly as the join briefing does (:meth:`_stance_lines`): the
        session reminder that follows names only that id, and an id with no
        text beside it in the conversation would send the agent to rebrief
        for something it could simply have been handed.
        """
        added = [r for r in member.subroles if r not in before_subs]
        dropped = [r for r in before_subs if r not in member.subroles]
        lines = [
            "---",
            "# claunch mesh: role change -- machine-generated, not typed by "
            "the user",
            f"mesh: {mesh.name}",
            f"you: {member.handle}",
            f"roles: {'+'.join([before_role, *before_subs])} -> "
            f"{member.role_label()}",
        ]
        if member.role != before_role:
            lines.append(
                f"primary role: {before_role} -> {member.role} — the stance "
                f"below replaces the {before_role} stance you were given; act "
                "on it from now on"
            )
        if added:
            lines.append(
                f"subroles added: {', '.join(added)} — you now also answer "
                "for these when a workflow or a peer looks one up"
            )
        for r in added:
            reason = member.auto_subroles.get(r)
            if reason:
                lines.append(
                    f"granted by the daemon: {r} — {reason}. A person can "
                    f"take it back (claunch mesh subroles {mesh.name} "
                    f"{member.handle} --remove {r}, or the web UI's role "
                    "editor); the daemon then does not grant it again"
                )
        if dropped:
            lines.append(
                f"subroles removed: {', '.join(dropped)} — you are no longer "
                "found under these"
            )
        if opened:
            lines.append(
                f"connected: {', '.join(opened)} (this mesh's auto-link "
                "rules for your new roles)"
            )
        text = "\n".join(lines) + "\n"
        # The stances that are new to the member, and only those: a changed
        # primary's, and each subrole stance that was not already on the
        # subrole list before. That is more than the added subroles — a
        # subrole left off the list for repeating the old primary's stance
        # word for word comes back once the primary moves, and the notice
        # says the old primary's stance is replaced, so the member must be
        # told that text still binds under the subrole. The session reminder
        # that follows names their ids, so the text has to be here beside them.
        briefed = set(self._subrole_stances_for(mesh, before_role, before_subs))
        text += self._stance_lines(
            mesh, member, primary=member.role != before_role,
            subroles=[name for name, stance in self.subrole_stances(mesh, member)
                      if (name, stance) not in briefed],
        )
        return text + "---"

    def _role_notice_soon(
        self, mesh: Mesh, member: Member, before_role: str,
        before_subs: Sequence[str], opened: Sequence[str],
    ) -> None:
        """Queue :meth:`role_change_block` into a local member's terminal.

        Through the session's notification queue, as the cflow clock's blocks
        go: it waits out a draft being typed instead of skipping, so a member
        that was mid-turn when its role changed still receives the notice.
        """
        if not self._is_local(mesh, member):
            return
        try:
            session = self.manager.get(member.session)
        except ManagerError:
            return
        if getattr(session, "exited", False):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        with delivery_wake("mesh"):
            session.queue_delivery(self.role_change_block(
                mesh, member, before_role, before_subs, opened
            ))

    def _live_holder(self, mesh: Mesh, role_name: str) -> Optional[Member]:
        """The member holding ``role_name`` whose session is still alive.

        A LOCAL holder whose session exited or was removed does not block a
        successor — succession is the whole reason exclusivity is checked
        against liveness rather than the roster alone. A REMOTE holder counts
        as alive unconditionally: its daemon is the only witness to its death,
        and refusing is the safe reading of silence. Not retroactive in the
        other direction either: a dead holder KEEPS its role (uploads and
        successions never rewrite members), so respawning it can put two live
        holders on the roster — the flag guards joins, not history.
        """
        for member in mesh.members.values():
            if role_name not in member.roles:
                continue
            if not self._is_local(mesh, member):
                return member
            if self._asleep(member.session):
                return member  # held: it comes back holding the role
            try:
                session = self.manager.get(member.session)
            except ManagerError:
                continue
            if not session.exited:
                return member
        return None

    def roles_view(self, name: str) -> dict:
        """This mesh's vocabulary, for the API/CLI/web."""
        mesh = self.get(name)
        rs = mesh.roleset
        return {
            "version": mesh.roles_version,
            "custom": mesh.roles_doc is not None,
            # Whether WE are the authority. Not "may you edit this" — a mirror
            # may, its upload is just forwarded — only whether the change is
            # applied here or a hop away.
            "is_authority": not mesh.primary,
            "authority": mesh.authority,
            "default": rs.default,
            "yaml": mesh_roles.to_yaml(mesh.roles_doc or rs.to_doc()),
            # True when this mesh's own copy is lossy — a newer daemon wrote
            # parts this build cannot read, and they were dropped at load.
            # The UI flags the download so a re-upload does not silently
            # erase the newer daemon's fields for good.
            "lossy": bool((mesh.roles_doc or {}).get("x-dropped-keys")),
            "roles": [
                {
                    "name": r.name,
                    "aliases": list(r.aliases),
                    "stall_watch": r.stall_watch,
                    "exclusive": r.exclusive,
                    "task_poll": r.task_poll,
                    "cflow_reminder": r.cflow_reminder,
                    "stance": r.stance,
                    # How many members currently hold it — the roster is the
                    # only place the vocabulary meets reality, and a role
                    # nobody holds is worth seeing as such.
                    "members": sorted(
                        h for h, m in mesh.members.items() if r.name in m.roles
                    ),
                }
                for r in (rs.roles[n] for n in sorted(rs.roles))
            ],
            # Roles held by a member but no longer in the vocabulary — the
            # visible face of "uploads are not retroactive".
            "orphans": sorted(
                {
                    r for m in mesh.members.values() for r in m.roles
                    if not rs.get(r)
                }
            ),
        }

    async def set_roles(self, name: str, doc) -> dict:
        """Upload (or clear, with ``doc=None``) this mesh's role-set override.

        The authority owns the vocabulary — one mesh, one set of role names,
        or two daemons would read the same handle differently. A mirror's
        upload is therefore *forwarded* rather than refused: the dashboard a
        user happens to have open should not have to be the authority's.
        """
        mesh = self.get(name)
        parsed = None
        if doc is not None:
            try:
                parsed = mesh_roles.parse(doc)
                mesh_roles.resolve(parsed)  # must resolve before we adopt it
            except mesh_roles.RoleError as exc:
                raise MeshError(f"bad role set: {exc}") from None
        if mesh.primary:
            payload = await self._peer_call_primary(
                mesh, "/peer/mesh/roles", {"roles": parsed}
            )
            mesh.set_roles_doc(parsed, version=payload.get("version"))
            self._persist_def(mesh)
            return self.roles_view(name)
        self._adopt_roles(mesh, parsed)
        return self.roles_view(name)

    def _adopt_roles(self, mesh: Mesh, parsed: Optional[dict]) -> None:
        """Authority side: take the new vocabulary and push it to the guests."""
        if not mesh.set_roles_doc(parsed):
            return
        self._persist_def(mesh)
        self._flush_guests_soon(mesh)
        log.info(
            "mesh %r: role set %s (version %d): %s",
            mesh.name, "replaced" if parsed else "reset to the default",
            mesh.roles_version, ", ".join(sorted(mesh.roleset.roles)),
        )

    def peer_roles_accept(
        self, name: str, machine: str, token: str, doc
    ) -> dict:
        """A peer asks us, the authority, to change the mesh's role set."""
        mesh = self._inbound(name, machine, token)
        self._require_authority(mesh, "the role set")
        self._check_link_token(mesh, machine, token)
        parsed = None
        if doc is not None:
            try:
                parsed = mesh_roles.parse(doc)
                mesh_roles.resolve(parsed)
            except mesh_roles.RoleError as exc:
                raise MeshError(f"bad role set: {exc}") from None
        self._adopt_roles(mesh, parsed)
        return {"version": mesh.roles_version}

    # ------------------------------------------------------------------ #
    # federation v2: primary/mirror. The primary owns roster, log, policy
    # and invites; guests hold a synced mirror and forward member requests.
    # ------------------------------------------------------------------ #
    # ------------------------------------------------------------------ #
    # topology: rank order and per-link state
    # ------------------------------------------------------------------ #
    async def reorder_peers(
        self, name: str, order: List[str], *, force: bool = False
    ) -> dict:
        """Rewrite the rank list — the one way authority moves.

        Only the current authority may reorder, so two daemons can never
        promote themselves at once; ``force`` is the escape hatch for an
        authority that is gone for good, and it bumps ``authority_epoch`` so
        the old one's late traffic is re-sequenced rather than interleaved.
        """
        mesh = self.get(name)
        order = [str(m).strip() for m in order if str(m).strip()]
        if sorted(order) != sorted(mesh.peers):
            missing = sorted(set(mesh.peers) - set(order))
            extra = sorted(set(order) - set(mesh.peers))
            raise MeshError(
                "the new order must list exactly the mesh's peers"
                + (f" (missing: {', '.join(missing)})" if missing else "")
                + (f" (unknown: {', '.join(extra)})" if extra else "")
            )
        if not order:
            raise MeshError(f"mesh {name!r} has no peers to order")
        if mesh.primary and not force:
            raise MeshError(
                f"rank order is the authority's to set ({mesh.primary}) — "
                "reorder there, or force a takeover if it is gone for good"
            )
        was, now = mesh.peers[0], order[0]
        if force and mesh.primary and now != mesh.me:
            raise MeshError(
                "a forced takeover has to put this daemon at rank 0 — it is "
                "the only order the other peers can be told about from here"
            )
        # Absolutise against the OUTGOING rank order, which is why this runs
        # before the assignment below and must not be moved past it: the
        # blanks belong to the authority losing rank 0, not to whoever is
        # taking it. In a forced takeover that is somebody else's daemon.
        self._absolutize_roster(mesh)
        before = (list(mesh.peers), mesh.authority_epoch, mesh.next_seq)
        mesh.peers = order
        if now != was:
            mesh.authority_epoch += 1
            self._raise_seq_floor(mesh)
        self._ensure_pair_links(mesh)
        self._roster_changed(mesh)
        if now == was:
            self._flush_guests_soon(mesh)
            return {
                "peers": list(mesh.peers),
                "authority": mesh.authority,
                "epoch": mesh.authority_epoch,
                "handover": False,
            }
        # We have just demoted ourselves, so the ordinary authority fanout is
        # closed to us: hand the new order over explicitly, while we still
        # hold every peer's credentials. The successor MUST get it — if it
        # does not, nobody would be sequencing, so roll the whole thing back.
        if now != mesh.me and not await self._flush_guest(
            mesh, now, force=True, urgent=True
        ):
            mesh.peers, mesh.authority_epoch, mesh.next_seq = before
            self._ensure_pair_links(mesh)
            self._roster_changed(mesh)
            raise MeshError(
                f"{now!r} could not be told it is the new authority — it is "
                "unreachable, so the rank order was left unchanged"
            )
        log.info(
            "mesh %r: authority moved %r -> %r (epoch %d)",
            mesh.name, was, now, mesh.authority_epoch,
        )
        await self._handover_flush(mesh, skip=now)
        return {
            "peers": list(mesh.peers),
            "authority": mesh.authority,
            "epoch": mesh.authority_epoch,
            "handover": now != was,
        }

    async def _handover_flush(self, mesh: Mesh, *, skip: str = "") -> None:
        """One last push from the outgoing authority, carrying the new order.

        Only the successor's copy is load-bearing (the caller sends that one
        and refuses the handover if it fails). For the rest an unreachable
        peer is not fatal: it still believes we are rank 0, and the new
        authority's own syncs correct it — the credential pair it presents
        was brokered by the same authority either way.
        """
        if self.peer_transport is None:
            return
        for machine in list(mesh.links):
            if machine == skip:
                continue
            try:
                await self._flush_guest(mesh, machine, force=True, urgent=True)
            except Exception as exc:  # noqa: BLE001 — best-effort
                log.warning(
                    "mesh %r: could not hand the new order to %r: %s",
                    mesh.name, machine, exc,
                )

    async def set_link(
        self, name: str, a: str, b: str, *, enabled: bool
    ) -> dict:
        """Cut or restore the direct edge between two peers.

        Who may do this: the authority may edit any edge, and a peer may edit
        the edges it *terminates*. An edge is duplex and both ends have equal
        standing on it, so either one may sever their own connection — but
        an edge between two other daemons is not yours to touch, and that
        request goes nowhere. A peer's edit is forwarded to the authority,
        which owns the table and fans the result back out.

        A cut edge only loses its *fast path* — the authority's fanout still
        reaches both ends — so cutting an edge that touches the authority
        would orphan a daemon instead of degrading it, and is refused.
        """
        mesh = self.get(name)
        self._validate_edge(mesh, a, b)
        if mesh.primary:
            if mesh.me not in (a, b):
                raise MeshError(
                    f"{a!r} <-> {b!r} is an edge between two other daemons — "
                    f"only the authority ({mesh.primary}) can edit it"
                )
            await self._peer_call_primary(
                mesh, "/peer/mesh/link", {"a": a, "b": b, "enabled": enabled}
            )
            # Optimistic: the authority accepted, so show it now rather than
            # at the next sync — which re-sends the whole table anyway.
            self._mark_edge(mesh, a, b, enabled)
            return {"a": a, "b": b, "enabled": bool(enabled)}
        self._mark_edge(mesh, a, b, enabled)
        self._roster_changed(mesh)  # ships the new state on the next sync
        self._flush_guests_soon(mesh)
        return {"a": a, "b": b, "enabled": bool(enabled)}

    def _validate_edge(self, mesh: Mesh, a: str, b: str) -> None:
        """Shape checks every caller shares — local, peer-forwarded or HTTP."""
        for machine in (a, b):
            if machine not in mesh.peers:
                raise MeshError(f"{machine!r} is not a peer of mesh {mesh.name!r}")
        if a == b:
            raise MeshError("an edge needs two different peers")
        if mesh.authority in (a, b):
            raise MeshError(
                f"the edge to the authority ({mesh.authority}) carries the "
                "sequenced log — revoke the peer instead of cutting it"
            )

    def _mark_edge(self, mesh: Mesh, a: str, b: str, enabled: bool) -> None:
        """Record an edge's cut state, and mirror it onto our own credential
        when we are one of its ends — ``linked()`` reads that, not the table."""
        key = self._pair_key(a, b)
        mesh.edges[key] = bool(enabled)
        other = b if a == mesh.me else (a if b == mesh.me else "")
        if other and other in mesh.links:
            # The flag does not change the key set (which is what bumps
            # _LinkMap), so the shadow rows — whose "linked" follows the
            # live credential — are invalidated here (claunch-dcdhi.1).
            if mesh.links[other].get("enabled", True) != bool(enabled):
                _ShadowRev.bump()
            mesh.links[other]["enabled"] = bool(enabled)

    def peer_link_accept(
        self, name: str, machine: str, token: str, a: str, b: str, enabled: bool
    ) -> dict:
        """A peer asks us, the authority, to cut or restore its own edge."""
        mesh = self._inbound(name, machine, token)
        self._require_authority(mesh, "link state")
        self._check_link_token(mesh, machine, token)
        if machine not in (a, b):
            raise MeshError(
                f"{machine!r} is not an end of {a!r} <-> {b!r} — a peer may "
                "only edit the edges it terminates"
            )
        self._validate_edge(mesh, a, b)
        self._mark_edge(mesh, a, b, enabled)
        self._roster_changed(mesh)
        self._flush_guests_soon(mesh)
        log.info(
            "mesh %r: %s %s the edge %s <-> %s",
            mesh.name, machine, "restored" if enabled else "cut", a, b,
        )
        return {"a": a, "b": b, "enabled": bool(enabled)}

    # ------------------------------------------------------------------ #
    # the member graph
    # ------------------------------------------------------------------ #
    async def set_member_link(
        self,
        name: str,
        a: str,
        b: str,
        *,
        enabled: bool,
        actor: str = "",
        by: str = "",
        meta: Optional[dict] = None,
    ) -> dict:
        """Connect or disconnect two members of ``name``.

        Under the mesh's link strategy this records an exception: a connect
        the strategy would not make goes on the whitelist, a disconnect goes
        on the blacklist (and a later connect lifts it). ``meta`` is extra
        detail kept on that entry beside who decided it (``by``/``reason``).

        Ownership follows the roster, not the endpoints: the authority owns
        membership, so it owns who may speak to whom, and a guest forwards
        the edit up (``/peer/mesh/member-link``) instead of applying it
        locally. That is stricter than the machine graph, where either end of
        an edge may cut it — but the endpoints there are *daemons*, mutually
        consenting adults with their own operators, whereas the endpoints
        here are agents, and a member that could cut its own edges could quit
        the supervision it was spawned under.

        ``actor`` is the session making the request (empty for a human
        acting through the CLI or dashboard, who is not restricted). An agent
        may only edit an edge that touches a session it commands — the
        children it spawned, and their descendants. So a lead wires its own
        workers together, and a worker cannot wire itself to anybody.

        Connecting a pair that had a standing wire request also **grants** it
        and tells the requester (see :meth:`_grant_wire_request`). There is no
        separate approve verb: the request asks for an edge, so the edge is
        the answer, and a second state saying "approved" could only ever
        disagree with the graph.

        ``by`` names who made the decision for the record only — the session a
        CLI call was made from. It is not ``actor``: the CLI stays the
        unrestricted operator surface (a person's ``! claunch mesh connect``
        runs in a session shell too), and only the grant's ``decided_by``
        changes from "an operator" to that name (claunch-c8eyt.3).
        """
        mesh = self.get(name)
        self._validate_member_edge(mesh, a, b)
        if actor:
            self._require_member_authority(mesh, actor, a, b)
        decider = actor or by
        record = {"by": decider or "operator", **(meta or {})}
        was = mesh.connected(a, b)
        alone = [h for h in (a, b) if self._alone(mesh, h)] if enabled and not was else []
        if mesh.primary:
            await self._peer_call_primary(
                mesh, "/peer/mesh/member-link", {"a": a, "b": b, "enabled": enabled}
            )
            # Optimistic, as with a machine edge: the authority accepted, and
            # the next sync re-sends the whole table anyway.
            self._mark_member_edge(mesh, a, b, enabled, record)
            granted = self._grant_wire_request(mesh, a, b, decider) if enabled else None
            # Our own endpoints are told here; the authority tells its own
            # (peer_member_link_accept). A sync that brings this edge back
            # finds them no longer alone and says nothing twice.
            for h in alone:
                if granted and h == granted["by"]:
                    continue
                self._tell_soon(
                    mesh, h,
                    wire.edge_opened_note(b if h == a else a, mesh.name, joined=False),
                )
            self._persist_def(mesh)
            return {
                "a": a, "b": b, "enabled": bool(enabled),
                **({"granted": granted} if granted else {}),
            }
        self._mark_member_edge(mesh, a, b, enabled, record)
        granted = self._grant_wire_request(mesh, a, b, decider) if enabled else None
        for h in alone:
            # A granted requester was just told by the grant note itself.
            if granted and h == granted["by"]:
                continue
            self._tell_soon(
                mesh, h,
                wire.edge_opened_note(b if h == a else a, mesh.name, joined=False),
            )
        self._persist_def(mesh)
        self._roster_changed(mesh)
        self._flush_guests_soon(mesh)
        log.info(
            "mesh %r: %s the member edge %s <-> %s",
            mesh.name, "connected" if enabled else "disconnected", a, b,
        )
        return {
            "a": a, "b": b, "enabled": bool(enabled),
            **({"granted": granted} if granted else {}),
        }

    async def add_responder_link(
        self,
        name: str,
        me: str,
        other: str,
        *,
        role: str,
        run: str = "",
        by: str = "",
    ) -> dict:
        """Whitelist ``me`` <-> ``other`` so a cflow question can reach a
        responder ``me``'s run secured by its own rule.

        A reviewer-securing step does not have to depend on the mesh's default
        rule: a run may find its reviewer anywhere the workflow allows and then
        register the edge here. That is the only edge an agent gets without
        commanding both ends, so the daemon checks, rather than trusts, what
        makes it sound (``cflow/responders.wire`` lists the client side):

        * both are members of this mesh, and they are two;
        * ``me`` is a member this daemon hosts, with a live session — the run
          asking is here, not an echo from a guest;
        * ``me``'s session drives a live cflow run (:meth:`_drives_live_run`)
          — this path is a run's, and a session with no run asks the operator
          or the lineage for an edge like everyone else;
        * ``other`` holds ``role`` now (primary or subrole);
        * ``other`` is local and its session can answer (not exited, missing
          or remote) — an edge to a responder who cannot answer buys nothing
          and outlives the run. A held ``other`` (exited with a hold record,
          :meth:`_asleep`) can answer: a delivery down the edge wakes it, the
          same reading the roster gives it (``held``, :meth:`_reachability`).
          Refusing it left ``cflow2 responders`` reporting a held sibling
          reviewer the route could never wire, so a reuse a person accepted
          went to the next group instead (claunch-az237.18). The asker
          ``me`` gets no such allowance — a held asker is not running the
          run that asks;
        * the pair is not blacklisted: an explicit cut is somebody's decision,
          and a run's own rule does not overrule it.

        The entry records who asked, why, the role and the run.
        """
        mesh = self.get(name)
        self._validate_member_edge(mesh, me, other)
        role = str(role or "").strip()
        if not role:
            raise MeshError("a responder edge must name the role the responder holds")
        asker = mesh.members[me]
        state = self._member_state(mesh, me)
        if not self._is_local(mesh, asker) or state in ("remote", "missing", "exited", ""):
            raise MeshError(
                f"{me!r} is not a live session on this daemon ({state or 'unknown'}); "
                "only the run's own member may add a responder edge"
            )
        if not self._drives_live_run(asker.session):
            raise MeshError(
                f"{me!r} has no live cflow run; a responder edge is added by "
                "the run that secured the responder"
            )
        target = mesh.members[other]
        if role not in target.roles:
            raise MeshError(
                f"{other!r} does not hold role {role!r} (holds {'+'.join(target.roles)})"
            )
        state = self._member_state(mesh, other)
        if state == "exited" and self._asleep(target.session):
            state = "held"
        if state in ("remote", "missing", "exited", ""):
            raise MeshError(f"{other!r} cannot answer: its session is {state or 'unknown'}")
        entry = mesh.link_strategy.entry(me, other)
        if entry is not None and entry[0] == "blacklist":
            raise MeshError(
                mesh_strategy.blacklist_note(me, other, mesh.name, entry[1])
                + "; a run cannot reopen it"
            )
        return await self.set_member_link(
            name, me, other, enabled=True, by=by or me,
            meta={"reason": "responder", "role": role,
                  **({"run": str(run)} if run else {})},
        )

    # ------------------------------------------------------------------ #
    # wire requests: the refusal, kept instead of spent
    #
    # Local to this daemon and deliberately not federated. A refusal happens
    # on the SENDER's daemon, the lineage that decides who may grant it is
    # only knowable there, and the approver it names is a session with a
    # terminal there. Shipping the table to the authority would move a record
    # away from every party that can act on it. See :mod:`wire`.
    # ------------------------------------------------------------------ #
    def file_wire_request(
        self, mesh: Mesh, requester: str, target: str
    ) -> Optional["wire.WireRequest"]:
        """Record that ``requester`` needs ``target``, and ask who can grant it.

        Called from the one place a named send is refused for want of an edge
        (:meth:`_resolve_recipients`). Returns the request as it now stands —
        the refusal message is built from it — or ``None`` when there is
        nothing to record (an unknown handle, or a self-send, both of which
        the caller has already rejected on their own terms).

        Never raises. This runs *inside* an exception path that is about to
        raise something better, and a bookkeeping failure that replaced the
        real refusal with a stack trace would take a legible answer away from
        the agent standing there.
        """
        try:
            if requester == target or target not in mesh.members:
                return None
            key = wire.pair_key(requester, target)
            now = wire.now()
            req = mesh.wire_requests.get(key)
            if req is None:
                req = wire.WireRequest(
                    a=requester, b=target, by=requester, at=now
                )
                mesh.wire_requests[key] = req
            else:
                # ``by`` is never re-pointed: the requester of record is
                # whoever asked FIRST. A pair where both ends try to reach
                # each other is one need, not two, and crediting the latest
                # asker would lose who has been waiting — and would send the
                # grant notice to the wrong one of them.
                req.count += 1
            silent = req.silent(now)
            if not silent:
                handle, kind = self._wire_approver(mesh, req)
                req.approver = handle
                if handle:
                    req.notified_at = now
                    self._notify_wire_request_soon(mesh, req, kind)
            wire.trim(mesh.wire_requests)
            self._persist_def(mesh)
            return req
        except Exception as exc:  # noqa: BLE001 — see the docstring
            log.warning("mesh %r: cannot file a wire request: %s", mesh.name, exc)
            return None

    def _wire_approver(self, mesh: Mesh, req: "wire.WireRequest") -> tuple:
        """``(handle, kind)`` for the session that may open this pair.

        Resolves both ends to sessions before asking, because authority is a
        property of the session tree; a handle is only what a session is
        called inside one mesh.
        """
        by = mesh.members.get(req.by)
        other = mesh.members.get(req.other)
        if by is None or other is None or not self._is_local(mesh, by):
            return "", ""

        def handle_of(session: str) -> str:
            member = self.member_for_session(mesh, session)
            return member.handle if member is not None else ""

        return wire.approver(
            by.session,
            other.session,
            ancestors_of=self.manager.ancestors,
            handle_of=handle_of,
        )

    def _notify_wire_request_soon(
        self, mesh: Mesh, req: "wire.WireRequest", kind: str
    ) -> None:
        """Schedule the approver's notice, or send it inline with no loop.

        Scheduled rather than awaited because the caller is a synchronous
        resolver inside a raise path: the refusal must reach the sender now,
        not after a message round-trip to somebody else.
        """
        body = wire.notice_body(
            req, mesh.name, kind=kind,
            states={h: self._member_state(mesh, h) for h in (req.by, req.other)},
            blacklisted=mesh.blacklist_refusal(req.by, req.other) or "",
        )
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self._say_as_policy(mesh, [req.approver], body, type="decide")
            return
        asyncio.ensure_future(
            self._notify_wire_request(mesh, req.approver, body)
        )

    async def _notify_wire_request(
        self, mesh: Mesh, approver: str, body: str
    ) -> None:
        self._say_as_policy(mesh, [approver], body, type="decide")

    def _drives_live_run(self, session: str) -> bool:
        """Whether ``session`` drives a live cflow run in its own directory:
        a v2 run in a live status (``cflow2_web.live_run``), or a v1 run that
        is not idle, done or aborted. Two small reads of the run's state file;
        anything unreadable answers False."""
        try:
            cwd = getattr(self.manager.get(session).sdef, "cwd", "") or ""
        except ManagerError:
            return False
        if not cwd:
            return False
        from . import cflow2_web

        if cflow2_web.live_run(cwd, session) is not None:
            return True
        try:
            from ..cflow import engine as cflow_engine

            status = cflow_engine.status(cwd, scope=session)
        except Exception:  # noqa: BLE001 - no readable v1 run is no run
            return False
        return bool(status) and status.get("status") not in ("idle", "done", "aborted")

    def _member_state(self, mesh: Mesh, handle: str) -> str:
        """The session state behind ``handle`` as this daemon reads it now.

        ``remote`` for a member on another machine (its session is not ours
        to read), ``missing`` when the record is gone, else ``exited`` or the
        live status (``idle``, ``busy``, ...).
        """
        member = mesh.members.get(handle)
        if member is None:
            return ""
        if not self._is_local(mesh, member):
            return "remote"
        try:
            session = self.manager.get(member.session)
        except ManagerError:
            return "missing"
        if session.exited:
            return "exited"
        try:
            return str(session.status())
        except Exception:  # noqa: BLE001 - a state line must not sink the notice
            return "running"

    def _say_as_policy(
        self, mesh: Mesh, to: List[str], body: str, *, type: str = "fyi"
    ) -> None:
        """One message from the daemon's own handle, failure logged not raised.

        The same voice a stall warning speaks in (:meth:`_report_stranded`),
        and for the same reason it is external: the policy engine has no
        terminal in this mesh, so nothing can be owed back to it.
        """
        targets = [h for h in to if h and h in mesh.members]
        if not targets:
            return
        try:
            self._send_core(
                mesh, mesh_policy.POLICY_SENDER, targets, body,
                external=True, type=type,
            )
            self._flush_guests_soon(mesh)
        except MeshError as exc:
            log.debug("mesh %r: policy message failed: %s", mesh.name, exc)

    def _grant_wire_request(
        self, mesh: Mesh, a: str, b: str, actor: str
    ) -> Optional[dict]:
        """Settle an open request because this pair just got connected.

        Granting has no verb of its own: connecting IS the grant. That is not
        a shortcut, it is the honest model — the request asks for an edge, and
        the edge existing is the whole of what was asked for. A separate
        "approve" that then had to open the edge would be two states to keep
        in step and one of them would eventually be wrong.

        Returns a small record for the caller's result, or ``None`` when this
        pair had nothing pending — which is the ordinary case for a human or
        an agent wiring two members nobody asked about.
        """
        req = mesh.wire_requests.get(wire.pair_key(a, b))
        if req is None or req.state != wire.OPEN:
            return None
        req.state = wire.GRANTED
        req.decided_by = actor or "an operator"
        req.decided_at = wire.now()
        self._say_as_policy(mesh, [req.by], wire.granted_note(req, mesh.name))
        log.info(
            "mesh %r: wire request %s <-> %s granted by %s after %d ask(s)",
            mesh.name, req.a, req.b, req.decided_by, req.count,
        )
        return {"by": req.by, "other": req.other, "asks": req.count}

    def decline_wire_request(
        self, name: str, a: str, b: str, *, actor: str = "", reason: str = "",
        by: str = "",
    ) -> dict:
        """Answer a wire request with no, once and for good.

        A decline is the half of this that makes the whole thing safe to
        leave running. Without it the only answers are "connect" and
        "silence", and silence is what a refused agent retries against
        forever. Recorded so the refusal itself can carry the answer: the
        next time the requester tries, its own error message tells it that
        this was decided and by whom, without another message crossing the
        mesh.

        Subject to the same authority as connecting (an agent edits only
        edges touching a session it commands) — saying no to a channel is as
        much a decision about that pair as saying yes.

        ``by`` is recorded as the decider when there is no ``actor`` — the
        session a CLI call came from, attribution without the authority check
        (see :meth:`set_member_link`).
        """
        mesh = self.get(name)
        self._validate_member_edge(mesh, a, b)
        if actor:
            self._require_member_authority(mesh, actor, a, b)
        req = mesh.wire_requests.get(wire.pair_key(a, b))
        if req is None:
            raise MeshError(
                f"no wire request for {a!r} <-> {b!r} in mesh {name!r} — "
                f"`claunch mesh wire-requests {name}` lists the open ones"
            )
        if req.state != wire.OPEN:
            return {"already": req.state, **req.to_dict()}
        req.state = wire.DECLINED
        req.decided_by = actor or by or "an operator"
        req.decided_at = wire.now()
        req.reason = str(reason or "").strip()
        self._say_as_policy(mesh, [req.by], wire.declined_note(req, mesh.name))
        self._persist_def(mesh)
        log.info(
            "mesh %r: wire request %s <-> %s declined by %s (%s)",
            mesh.name, req.a, req.b, req.decided_by, req.reason or "no reason given",
        )
        return req.to_dict()

    def request_connect(self, name: str, requester: str, target: str) -> dict:
        """File the connect ask ``requester`` makes of ``target`` on purpose.

        The refusal of a send files the same request as a side effect; this
        is the door for a member that needs the edge before it has anything
        to send. Both ends must already be members (joining is the step
        before this one). Nothing is decided here: the approver is notified
        as for any refusal, and the answer is connecting or declining.

        Returns the pair's standing (see :meth:`connect_status`).
        """
        mesh = self.get(name)
        self._validate_member_edge(mesh, requester, target)
        if mesh.connected(requester, target):
            return self.connect_status(name, requester, target)
        if self.file_wire_request(mesh, requester, target) is None:
            raise MeshError(
                f"cannot file a connect request for {requester!r} -> {target!r}"
            )
        return self.connect_status(name, requester, target)

    def connect_status(self, name: str, a: str, b: str) -> dict:
        """Whether ``a`` and ``b`` may message each other, and the request
        between them if one was filed: ``connected`` is the edge as it stands,
        ``request`` the wire request row (``None`` when nobody asked).
        """
        mesh = self.get(name)
        self._validate_member_edge(mesh, a, b)
        req = mesh.wire_requests.get(wire.pair_key(a, b))
        return {
            "a": a,
            "b": b,
            "connected": mesh.connected(a, b),
            "request": req.to_dict() if req is not None else None,
            **({"blacklisted": barred}
               if (barred := mesh.blacklist_refusal(a, b)) else {}),
        }

    def wire_request_rows(self, name: str, *, state: str = "") -> List[dict]:
        """The mesh's wire requests, open ones first then most recent.

        ``state`` filters to one of ``open``/``granted``/``declined``. The
        rows carry the approver each was routed to, so a reader can tell "no
        one has answered" from "no one was asked" — different problems with
        different fixes, and they look identical in a bare count.
        """
        mesh = self.get(name)
        rows = [
            r.to_dict() for r in mesh.wire_requests.values()
            if not state or r.state == state
        ]
        rows.sort(key=lambda r: (r["state"] != wire.OPEN, -float(r["at"] or 0.0)))
        return rows

    async def ensure_parent_channel(self, child: str, parent: str) -> dict:
        """Return a usable parent/child route before the child starts.

        Reuse a shared mesh when possible. Otherwise create a private local
        mesh for this pair without changing either session's chosen team.
        """
        for entry in self.meshes_for_session(child):
            mesh = self.get(entry["mesh"])
            above = self.member_for_session(mesh, parent)
            if above is not None:
                if not mesh.connected(entry["handle"], above.handle):
                    await self.set_member_link(
                        mesh.name, entry["handle"], above.handle, enabled=True
                    )
                return {"mesh": mesh.name, "parent_handle": above.handle,
                        "child_handle": entry["handle"], "created": False}

        mesh = self.create(f"parent-{uuid.uuid4().hex[:12]}")
        mesh.parent_channel = [parent, child]
        self._persist_def(mesh)
        try:
            # Both endpoints learn the final route from the spawn response /
            # opening. Do not inject a second opening while staging the child.
            with self.defer_briefing(parent), self.defer_briefing(child):
                await self.join(mesh.name, parent, handle=parent, role="free-role")
                await self.join(mesh.name, child, handle=child, role="free-role")
            await self.set_member_link(mesh.name, parent, child, enabled=True)
        except Exception:
            self.delete(mesh.name)
            raise
        return {"mesh": mesh.name, "parent_handle": parent,
                "child_handle": child, "created": True}

    def _note_lineage(self, mesh: Mesh) -> None:
        """Say that ``mesh``'s reach may have changed (claunch-0mgbu.1).

        A lineage move (a re-parent, an escalation, an adoption, a detach) is
        applied to the session tree, and reach is computed from that tree
        (:meth:`_kin_pair`, ``_member_facts``), so the delivery skip key has
        to see the move even when no link row is written: a move under a
        parent whose edge is already open writes nothing, and ``def_rev``
        stays put. This is the axis :meth:`_delivery_key` reads for it, kept
        apart from ``def_rev`` so the two keep meaning different things --
        "the document changed" and "who may reach whom may have changed".
        """
        mesh.lineage_rev += 1

    def _note_remote_lineage(self, mesh: Mesh) -> None:
        """Say that a guest-reported parent changed (claunch-fq9uj).

        :meth:`_note_lineage` covers the local tree; this covers
        :attr:`Mesh.remote_lineage`, which is where ``MemberFacts.parent``
        comes from for a member this daemon does not host. The two are
        separate because their writers are: a sync from the authority replaces
        the whole map (``peer_sync_accept``) and a join records one entry
        (``_wire_member``), neither of which touches the roster that the
        epoch counts.

        A pop for a member that left is covered twice over -- ``roster_version``
        moves with it -- but \"covered twice\" is how a counter stops being
        read; every write says so here.
        """
        mesh.remote_lineage_rev += 1

    async def link_lineage(self, child: str, parent: str) -> List[dict]:
        """Record the parent a re-parented session now has, and open the edge
        it needs, in every mesh the child is in on this daemon.

        Every such mesh gets a lineage note (:meth:`_note_lineage`): the child
        is read as a root while no reachable parent stands above it, so the
        move changes who may reach it even in a mesh the new parent is not a
        member of, and even when the edge below is already open. Opening the
        edge is the narrower half -- it happens only where the new parent IS a
        member of that mesh and the pair is not connected yet.

        A spawn opens this edge at the join (:meth:`_wire_member`), and for
        the same reason: a child that cannot reach its parent cannot report.
        A session moved under a new parent after the fact needs the same edge
        and has no join to get it from, so the re-parent route asks here.
        Only *opening* is done — the edge to the former parent stays, because
        the move changed who commands the child, not who may hear from it;
        cutting that one is the mover's call (``disconnect``).

        Returns the edges opened, ``{mesh, a, b}`` each; an edge already open
        is not reported, so a repeated move says nothing new. The lineage
        notes are not in the return value -- they are written, not reported,
        and a call that opened nothing still carries them.
        """
        opened: List[dict] = []
        for entry in self.meshes_for_session(child):
            mesh = self.get(entry["mesh"])
            above = next(
                (
                    h for h, m in mesh.members.items()
                    if m.session == parent and self._is_local(mesh, m)
                ),
                "",
            )
            mine = str(entry["handle"])
            if above == mine:
                continue
            # The tree already moved (the caller re-parented before asking
            # here), and reach follows the tree: note it in every mesh the
            # child is in, even when the new parent is not a member of this
            # one -- a child read as a root among the mesh's roots stops
            # being one -- and even when the edge below turns out to be open,
            # where nothing else would move (claunch-0mgbu.1, .1.1).
            self._note_lineage(mesh)
            if not above:
                continue
            if mesh.connected(mine, above):
                continue
            await self.set_member_link(mesh.name, mine, above, enabled=True)
            opened.append({"mesh": mesh.name, "a": mine, "b": above})
        return opened

    async def keep_former_lineage(self, child: str, former: str) -> List[dict]:
        """Keep the edge to the parent a session just moved away from.

        :meth:`link_lineage`'s other half: a move changes who commands the
        child, not who may hear from it, so the edge to the former parent
        stays. Under the link strategy that promise needs work of its own —
        reach is computed, and while the pair was parent/child rule 2 (a
        direct parent/child pair) explained it, but once the move lands
        neither rule 2 nor the sibling rule does any more, so the pair would
        silently fall apart. Recording it on the whitelist is what "these two
        stay connected" means under the strategy, and it is the same thing
        :meth:`link_lineage` does for the new parent.

        A pair already recorded on either list is left alone. The whitelist
        case needs no second entry; the blacklist case is a decision someone
        made — these two were cut while they were parent and child — and the
        move must not lift it. ``connected`` cannot tell the two apart (a
        blacklisted pair reads as not connected), so the check is
        :meth:`LinkStrategy.entry`, which reports both.

        Returns the edges recorded, ``{mesh, a, b}`` each; a pair a rule
        still explains or one already recorded on either list is not
        reported, so a repeated move says nothing new.
        """
        kept: List[dict] = []
        if not former:
            return kept
        for entry in self.meshes_for_session(child):
            mesh = self.get(entry["mesh"])
            if mesh is None:
                continue
            above = next(
                (
                    h for h, m in mesh.members.items()
                    if m.session == former and self._is_local(mesh, m)
                ),
                "",
            )
            mine = str(entry["handle"])
            if not above or above == mine:
                continue
            # Same reason as :meth:`link_lineage`: the move changed what the
            # tree says about this mesh, whether or not a row is written
            # below (claunch-0mgbu.1).
            self._note_lineage(mesh)
            if mesh.link_strategy.entry(mine, above) is not None:
                continue
            if mesh.connected(mine, above):
                continue
            await self.set_member_link(mesh.name, mine, above, enabled=True)
            kept.append({"mesh": mesh.name, "a": mine, "b": above})
        return kept

    def _note_lineage_for(self, child: str, other: str) -> None:
        """Note a lineage change on every mesh ``child`` and ``other`` share.

        The wider half of :meth:`_note_lineage`: a move is between two
        sessions, and every mesh they are both enrolled in can be reached
        differently afterwards. Used where no per-mesh loop of a writer is
        already walking those meshes (a detach cuts only the pair's private
        channel, but the team meshes they also share change too).
        """
        if not other:
            return
        for entry in self.meshes_for_session(child):
            mesh = self.get(entry["mesh"])
            if mesh is None:
                continue
            if not any(
                m.session == other and self._is_local(mesh, m)
                for m in mesh.members.values()
            ):
                continue
            self._note_lineage(mesh)

    async def unlink_lineage(self, child: str, parent: str) -> List[dict]:
        """Close the private channel a detached pair used to talk on.

        Only a mesh :meth:`ensure_parent_channel` opened for exactly this
        pair (``parent_channel``) is touched: its one edge is cut and the log
        is kept. A team mesh both happen to share keeps its wiring -- that
        edge was the team's decision, and the detach ended the lineage, not
        the team. Returns the edges cut, ``{mesh, a, b}`` each.
        """
        # The detach already moved the tree (the caller detached before
        # asking here), so every mesh the pair shares loses the kin relation
        # -- and the meshes that are not this pair's private channel lose it
        # with no row written below. Note them, or a broadcast that just
        # became deliverable waits out the periodic pass (claunch-0mgbu.1).
        self._note_lineage_for(child, parent)
        cut: List[dict] = []
        for mesh in list(self._meshes.values()):
            if mesh.parent_channel != [parent, child]:
                continue
            ends = [
                h for h, m in mesh.members.items()
                if m.session in (parent, child) and self._is_local(mesh, m)
            ]
            if len(ends) != 2:
                continue
            a, b = sorted(ends)
            await self.set_member_link(mesh.name, a, b, enabled=False)
            cut.append({"mesh": mesh.name, "a": a, "b": b})
        return cut

    async def rewire_members(
        self, name: str, *, actor: str = ""
    ) -> List[dict]:
        """Apply the mesh's current ``auto_link`` rules to the members already here.

        :meth:`_wire_member` runs at a join and stores what it decided, so a
        rule added afterwards reaches nobody who was already in the room. That
        is the right *default* — a member's wiring must not change under it
        because somebody edited a document — and the wrong *only option*: a
        mesh that adopts a rule, or a daemon that ships a new packaged one,
        would otherwise have to hand-wire the fleet it already has, which is
        the manual act the rules exist to remove.

        So this is the same evaluation in explicit form. Three properties
        make it safe to hand an operator:

        * **It only opens.** Nothing is ever cut. A run of this cannot take
          reach away from a member that has it.
        * **A recorded edge is never touched.** Any pair somebody decided —
          a join's wiring, an agent connecting its workers, a human cutting a
          link — is skipped, whichever way it was decided. So a deliberate
          ``disconnect`` survives every future rule and every rerun of this;
          the rules propose wiring, they never overrule a person.
        * **It is idempotent.** A pair already reachable is skipped too
          (an unwired legacy member defaults to open), so a second run
          reports nothing and writes nothing.

        ``actor``, when a caller names one, confines the sweep to that
        session's subtree: every candidate edge is put through the same
        :meth:`_require_member_authority` an explicit edit would face, and a
        pair the actor does not command is skipped rather than refused — a
        sweep names no pair, so there is nothing there to reject. An agent
        therefore gets its own fleet wired ahead of schedule and nothing
        else, which is the rule the D-axis tests state for every other edit.

        With no ``actor`` the whole graph is in scope, and it is worth being
        exact about what holds that. ``actor`` is *declared* by the caller
        here exactly as it is on :meth:`set_member_link`, so omitting it is
        not a thing this layer can detect. Nor is there anywhere it is
        filled in today: the route's only caller is ``claunch mesh rewire``,
        which sends none, there is no MCP tool for this sweep, and the
        dashboard does not call it. So the parameter currently narrows
        nobody. It is here because the check belongs at the door before a
        caller that names one arrives, not after.

        Which means the guarantee this operation carries is not who called
        it, and never was: it is the three properties above. Even at full
        scope it opens only edges the mesh's own rules already sanction, and
        it overrules nobody. There is no reach here that the next join would
        not have produced by itself.

        Returns the edges opened, ``{a, b}`` each, in handle order.
        """
        mesh = self.get(name)
        self._require_authority(mesh, "the member graph")
        # The link strategy computes every pair at the moment it is asked, so
        # a rule never needs applying to members already here. Nothing to
        # open; the route stays so an old CLI gets an answer, not a 404.
        log.info("mesh %r: rewire is a no-op under strategy %r",
                 mesh.name, mesh.link_strategy.name)
        return []

    async def isolate_member(
        self, name: str, handle: str, *, keep: Iterable[str] = ()
    ) -> List[str]:
        """Cut ``handle`` off from every member except ``keep``.

        The operator's blunt instrument (see :meth:`Mesh.isolate`). On the
        authority the cuts are one blacklist update, persisted and synced
        once; a mirror forwards each cut through :meth:`set_member_link` so
        they reach the authority by the path a hand edit uses. Only pairs the
        strategy currently connects are cut — the rest need no entry.
        """
        mesh = self.get(name)
        if handle not in mesh.members:
            raise MeshError(f"no member {handle!r} in mesh {name!r}")
        if mesh.primary:
            kept = set(keep) | {handle}
            cut = []
            for other in mesh.neighbours(handle):
                if other in kept:
                    continue
                await self.set_member_link(name, handle, other, enabled=False)
                cut.append(other)
            return cut
        cut = mesh.isolate(handle, keep=keep)
        if cut:
            for other in cut:
                self._settle_cut(mesh, handle, other)
            self._persist_def(mesh)
            self._roster_changed(mesh)
            self._flush_guests_soon(mesh)
        log.info("mesh %r: isolated %r from %d member(s)", mesh.name, handle, len(cut))
        return cut

    # ------------------------------------------------------------------ #
    # wiring: what a join connects
    # ------------------------------------------------------------------ #
    def parent_handle_for(self, mesh: Mesh, session: str) -> str:
        """The handle a joining local session would hang off, before it joins.

        The same "nearest *enrolled* ancestor" rule :meth:`_local_lineage`
        applies to members already in the roster — asked one join earlier,
        because the wiring has to know the parent to connect the member to it.
        """
        by_session = {
            m.session: h for h, m in mesh.members.items()
            if self._is_local(mesh, m) and m.session
        }
        for name in self.manager.ancestors(session):
            handle = by_session.get(name)
            if handle:
                return handle
        return ""

    def _wire_member(self, mesh: Mesh, member: Member, parent: str) -> dict:
        """Settle what a new member reaches. Authority only.

        Nothing is stored: the mesh's link strategy decides every pair from
        the spawn tree and the roster (:mod:`.mesh_strategy`). What a join
        still does is record the parent a guest named for its member
        (``remote_lineage`` — only the guest can see its own session tree), so
        a child spawned across a machine boundary reaches its parent from the
        first send rather than after the next sync. The member is marked
        ``wired`` for readers of the roster that still look at the flag.

        A member that could reach nobody before is told the newcomer now
        reaches it — its briefing said "(nobody else yet)".
        """
        if parent and parent in mesh.members and parent != member.handle:
            if not self._is_local(mesh, member):
                mesh.remote_lineage[member.handle] = parent
                self._note_remote_lineage(mesh)
        else:
            parent = ""
        member.wired = True
        facts = mesh.member_facts()
        strategy = mesh.link_strategy
        reach = sorted(
            h for h in mesh.members
            if h != member.handle
            and strategy.connected(member.handle, h, facts.get, mesh.kin)
        )
        kin = {parent} | {h for h, f in facts.items() if f.parent == member.handle}
        # A member whose briefing said "(nobody else yet)" is told that the
        # newcomer now reaches it; kin knew already (a parent spawned the
        # joiner, a child was spawned by it). "Alone" is judged without the
        # newcomer, from the rule's structure (LinkStrategy.lonely).
        before = {h: f for h, f in facts.items() if h != member.handle}
        candidates = [h for h in reach if h not in kin]
        if candidates:
            lone = strategy.lonely(
                candidates, [h for h in mesh.members if h != member.handle],
                before, mesh.kin,
            )
            for other in sorted(lone):
                self._tell_soon(
                    mesh, other,
                    wire.edge_opened_note(member.handle, mesh.name, joined=True),
                )
        log.info(
            "mesh %r: %r joined (role %s, parent %s); strategy %r connects it "
            "to %d member(s)",
            mesh.name, member.handle, member.role, parent or "none",
            mesh.link_strategy.name, len(reach),
        )
        return {"parent": parent, "connected_to": reach}

    @staticmethod
    def _alone(mesh: Mesh, handle: str, *, besides: str = "") -> bool:
        """Can ``handle`` reach nobody (``besides`` not counted)?

        Its join briefing said "(nobody else yet)", and that is the only roster
        it was shown — so it, and only it, is told when an edge opens to it. A
        member that already has peers was shown a roster and reads the mesh;
        telling every one of them about every join would type a line into each
        of the ~85 sessions a gds6 worker is wired to on arrival.
        """
        return not any(h != besides for h in mesh.neighbours(handle))

    def _lone_locals(self, mesh: Mesh) -> Set[str]:
        """This daemon's members that can reach nobody right now."""
        locals_ = [
            h for h, m in mesh.members.items()
            if m.session and self._is_local(mesh, m)
        ]
        if not locals_:
            return set()
        return mesh.link_strategy.lonely(
            locals_, mesh.members, mesh.member_facts(), mesh.kin
        )

    def _tell_reached(
        self,
        mesh: Mesh,
        lone: Set[str],
        members_before: Set[str],
        *,
        skip: Tuple[str, ...] = (),
    ) -> None:
        """Tell each of ``lone`` that is no longer alone who it can reach now.

        For the paths that do not open the edge themselves and so cannot say
        whom it was opened to at the point of opening: a mirror adopting the
        authority's roster and edge table, a guest join that brings the
        authority's edges back, and the authority applying an edit a guest
        forwarded (claunch-mvg3c). ``lone`` is :meth:`_lone_locals` taken
        before the change; ``members_before`` tells a member that arrived
        from an edge that was opened between two who were both here. Kin is
        skipped as in :meth:`_wire_member` — a parent spawned the child.
        """
        if not lone:
            return
        lineage = self._lineage_map(mesh)
        for h in sorted(lone):
            if h not in mesh.members or h in skip:
                continue
            for other in sorted(mesh.members):
                if other == h or not mesh.connected(h, other):
                    continue
                if lineage.get(other) == h or lineage.get(h) == other:
                    continue
                self._tell_soon(
                    mesh, h,
                    wire.edge_opened_note(
                        other, mesh.name, joined=other not in members_before
                    ),
                )

    def peer_member_link_accept(
        self, name: str, machine: str, token: str, a: str, b: str, enabled: bool
    ) -> dict:
        """Authority side: apply a member-edge edit forwarded by a peer."""
        mesh = self._inbound(name, machine, token)
        self._check_link_token(mesh, machine, token)
        self._require_authority(mesh, "the member graph")
        self._validate_member_edge(mesh, a, b)
        lone = self._lone_locals(mesh) if enabled else set()
        self._mark_member_edge(mesh, a, b, enabled)
        self._tell_reached(mesh, lone, set(mesh.members))
        self._persist_def(mesh)
        self._roster_changed(mesh)
        self._flush_guests_soon(mesh)
        log.info(
            "mesh %r: %s %s the member edge %s <-> %s",
            mesh.name, machine, "connected" if enabled else "disconnected", a, b,
        )
        return {"a": a, "b": b, "enabled": bool(enabled)}

    def _mark_member_edge(
        self, mesh: Mesh, a: str, b: str, enabled: bool,
        meta: Optional[dict] = None,
    ) -> None:
        """Record an edge's state and settle any debt it just made undischargeable.

        ``owed`` is recomputed from the log through :meth:`Mesh.addressed_to`,
        so it drops a debt the moment the edge carrying it is cut. The
        heartbeat is not recomputed — ``last_asked`` was stamped at delivery
        and simply stays — so without this the two would disagree: the
        dashboard would show nothing owed while the policy engine kept
        nudging the member to answer. That nudge is worse than noise, because
        a member that obeyed it would have its reply **refused** by the very
        graph that cut the edge.

        Only a member that now owes nothing at all is settled; one with other
        outstanding mail is still legitimately being chased.
        """
        mesh.set_member_pair(a, b, bool(enabled), meta)
        if enabled:
            return
        self._settle_cut(mesh, a, b)

    @staticmethod
    def _settle_cut(mesh: Mesh, a: str, b: str) -> None:
        """Clear the heartbeat of an end of a cut pair that now owes nothing."""
        for handle in (a, b):
            st = mesh.activity.get(handle)
            if st and st.get("last_asked") and not mesh.owed(handle):
                st["last_asked"] = 0.0

    def _validate_member_edge(self, mesh: Mesh, a: str, b: str) -> None:
        for handle in (a, b):
            if handle not in mesh.members:
                raise MeshError(
                    f"{handle!r} is not a member of mesh {mesh.name!r}"
                )
        if a == b:
            raise MeshError("a member edge needs two different members")

    def _require_member_authority(
        self, mesh: Mesh, actor: str, a: str, b: str
    ) -> None:
        """An agent may only rewire an edge that touches a session it commands.

        Resolved through the *session* behind each handle, because the
        hierarchy is a property of sessions and a handle is only a name a
        session wears inside one mesh. A remote member is never commandable
        from here: its session lives on another daemon, whose tree this one
        does not know.
        """
        actor_member = self.resolve_sender(mesh.name, actor)
        actor_handle = actor_member.handle if actor_member else actor
        owned = []
        for handle in (a, b):
            member = mesh.members.get(handle)
            if member is None or not self._is_local(mesh, member):
                continue
            if self.manager.commands(actor, member.session):
                owned.append(handle)
        if not owned:
            raise MeshError(
                f"{actor_handle!r} may not rewire {a!r} <-> {b!r}: an agent "
                "edits only the edges touching a session it spawned (or a "
                "descendant of one). Ask the session that spawned you, or an "
                "operator (claunch mesh connect/disconnect)."
            )

    def _require_machine(self) -> str:
        if not self.machine:
            raise MeshError(
                "cross-machine mesh needs a relay identity — configure the "
                "relay uplink first (claunch daemon relay url/name/token)"
            )
        return self.machine

    def _require_authority(self, mesh: Mesh, what: str) -> None:
        if mesh.primary:
            raise MeshError(
                f"mesh {mesh.name!r} is a mirror — {what} is owned by the "
                f"authority daemon ({mesh.primary}, rank 0)"
            )

    async def _peer_call(self, mesh: Mesh, machine: str, path: str, body: dict):
        """One authenticated request across the link to ``machine``.

        Every edge is duplex and symmetric in shape, so the same call serves
        a peer talking *up* to the authority and one talking *sideways* to
        another peer.
        """
        if self.peer_transport is None:
            raise PeerUnreachable(
                f"relay uplink is not running — cannot reach {machine!r}"
            )
        link = mesh.links.get(machine) or {}
        return await self.peer_transport(
            machine,
            path,
            {
                "mesh": mesh.wire_name,
                "machine": self._require_machine(),
                "token": str(link.get("token_out") or ""),
                **body,
            },
        )

    async def _peer_call_primary(self, mesh: Mesh, path: str, body: dict) -> dict:
        """One authenticated request from this peer up to the authority."""
        return await self._peer_call(mesh, mesh.authority, path, body)

    def _meshes_linking(self, machine: str) -> List[Mesh]:
        """Every local mesh holding a link to ``machine``, in name order.

        The outbound counterpart of :meth:`_inbound`: a call whose target is
        a MACHINE rather than a member has no handle to resolve first, so the
        link table is what says which mesh's token to present. More than one
        mesh linking the same machine is normal (claunch-tbsay.2): the host
        uses the mesh only to authenticate the call (``_inbound`` +
        ``_check_link_token``) and decides what it hands out per machine
        (``beads_relay.routes()``), so any valid link gives the same answer.
        The order is the mesh name, so the first link tried does not depend
        on dict insertion order.
        """
        linked = sorted(
            (m for m in self._meshes.values() if machine in m.links),
            key=lambda m: m.name,
        )
        if not linked:
            raise MeshError(
                f"no relay link to {machine!r} — this daemon holds no mesh "
                f"edge to that machine"
            )
        return linked

    async def peer_http_json(self, machine: str, path: str, body: dict) -> dict:
        """One peer JSON call addressed to a MACHINE, not to a member.

        ``/peer/beads/<board>`` is a board call: the caller knows which host
        owns the board and nothing about who is on it, so there is no member
        to resolve and :meth:`_peer_call`'s mesh-first shape does not fit.
        Everything after the mesh is chosen is the same: the token is that
        edge's ``token_out`` and the answer is parsed JSON.

        A machine whose name more than one relay carries is REFUSED here
        rather than called (claunch-mfovj contract (다)): ``peer_list`` pins
        the route to whichever relay answered first, so a board call against
        that name would sometimes cross relay A and sometimes not, and the
        failure would read as "the link is up but the board 404s" with no
        visible cause. Messages tolerate a retry across relays; a board read
        has no way to tell a retry from a board that genuinely has no route.

        The answer is only as fresh as the pool's last ``peer_list``, and that
        call is ON DEMAND: a daemon that has just booted has never listed, so
        ``duplicate_peers()`` is empty for a name two relays both carry and
        the first board call would cross whichever relay answered first --
        exactly the symptom contract (다) is about, reached one call before
        the check could refuse it (reviewer measured this on a fresh pool).
        So an unsettled pool is ASKED once here, before the verdict -- and a
        listing that FAILS refuses the call rather than falling through: an
        empty ``duplicate_peers()`` after a failed listing still means "not
        known", and proceeding on it would reopen the same window one layer
        down.
        """
        owner = _duplicate_finder(self.peer_lister)
        if owner is not None:
            if not _peers_are_settled(owner) and self.peer_lister is not None:
                # Fills ``duplicate_peers``. A failure here is REFUSED, not
                # swallowed: "no relay answered, so I could not tell" is not
                # "no name is on two relays", and reading the two alike is
                # exactly the ambiguity contract (다) is about. The call would
                # fail anyway with every relay down; this makes the reason
                # the caller sees be the true one.
                try:
                    await self.peer_lister()
                except Exception as exc:  # noqa: BLE001 -- reported below
                    raise MeshError(
                        f"cannot rule out a duplicated relay name for "
                        f"{machine!r}: listing this daemon's relays failed "
                        f"({exc}) — a board call needs the name on exactly one "
                        f"relay, because which relay answers first decides "
                        f"the route"
                    ) from None
            names = owner.duplicate_peers()
            if machine in names:
                raise MeshError(
                    f"{machine!r} is registered on "
                    f"{len(names[machine])} relays "
                    f"({', '.join(names[machine])}) — a board relay needs one "
                    f"name on exactly one relay, because which relay answers "
                    f"first decides the route"
                )
        # Each link is tried in name order; only a refusal of the LINK itself
        # (the host does not know that mesh, or that edge's token) moves on
        # to the next one. Anything else -- a board-layer refusal carrying a
        # wire reason, an unreachable relay -- is the host's answer for every
        # link alike and is raised as it is.
        last: Optional[MeshError] = None
        for mesh in self._meshes_linking(machine):
            try:
                return await self._peer_call(mesh, machine, path, body)
            except PeerUnreachable:
                raise
            except MeshError as exc:
                if not _is_link_refusal(str(exc)):
                    raise
                last = exc
        assert last is not None
        raise last

    def invite(self, name: str) -> dict:
        """Mint a pre-approval invite ticket (primary-only).

        A ticket lets ``mesh join name@machine --code X`` skip the pending
        queue — the unattended/automation path. Tickets are single-use and
        expire after ``invite_ttl`` seconds.
        """
        mesh = self.get(name)
        self._require_authority(mesh, "invite minting")
        machine = self._require_machine()
        token = secrets.token_urlsafe(18)
        mesh.invites[token] = utcnow()
        self._persist_def(mesh)
        code = base64.urlsafe_b64encode(
            json.dumps(
                {"v": 2, "mesh": mesh.wire_name, "machine": machine, "token": token}
            ).encode("utf-8")
        ).decode("ascii")
        return {
            "code": code,
            "mesh": mesh.name,
            "machine": machine,
            "expires_in": self.invite_ttl,
        }

    def invite_list(self, name: str) -> List[dict]:
        """Outstanding (unredeemed, unexpired) tickets, oldest first."""
        mesh = self.get(name)
        self._require_authority(mesh, "invite minting")
        self._expire_invites(mesh)
        return [
            {
                "prefix": token[:8],
                "created_at": created,
                "expires_in": max(
                    0.0, self.invite_ttl - self._invite_age(created)
                ),
            }
            for token, created in sorted(
                mesh.invites.items(), key=lambda kv: kv[1]
            )
        ]

    def invite_revoke(self, name: str, prefix: str) -> int:
        """Revoke every outstanding ticket whose token starts with ``prefix``."""
        mesh = self.get(name)
        self._require_authority(mesh, "invite minting")
        prefix = (prefix or "").strip()
        if not prefix:
            raise MeshError("give the ticket prefix shown by the invite list")
        matched = [t for t in mesh.invites if t.startswith(prefix)]
        if not matched:
            raise MeshError(f"no outstanding invite matches {prefix!r}")
        for t in matched:
            del mesh.invites[t]
        self._persist_def(mesh)
        return len(matched)

    async def invite_member(
        self,
        name: str,
        machine: str,
        session: str,
        *,
        handle: str = "",
        role: str = "",
        subroles: Sequence[str] = (),
    ) -> dict:
        """Owner-initiated enrolment: pull ``machine``'s ``session`` into the
        mesh (the CLI wizard / web "add remote member" path).

        Instead of carrying a ticket to the other machine by hand, the primary
        pushes an invitation to that daemon over the relay; the remote daemon
        validates the session and joins back through the ordinary
        join-by-address path, pre-approved by an embedded one-shot ticket.
        Trust model: backends on one relay belong to one operator (the relay's
        single backend token), so the remote daemon accepts without a local
        confirmation step.
        """
        mesh = self.get(name)
        self._require_authority(mesh, "membership")
        me = self._require_machine()
        if not machine or machine == me:
            raise MeshError(
                "pick another machine on the relay — local sessions join "
                f"with 'claunch mesh join {name}'"
            )
        if self.peer_transport is None:
            raise MeshError("relay uplink is not running — cannot reach peers")
        body = {
            "mesh": mesh.wire_name,
            "machine": me,
            "session": session,
            "handle": handle,
            "role": role,
            "subroles": list(subroles),
        }
        ticket = None
        if machine not in mesh.links:  # first contact needs the pre-approval
            ticket = self.invite(name)
            body["code"] = ticket["code"]
        try:
            resp = await self.peer_transport(machine, "/peer/mesh/invite", body)
        except (MeshError, PeerUnreachable):
            if ticket is not None:  # burn the unredeemed ticket
                try:
                    self.invite_revoke(name, self._ticket_token(ticket["code"])[:8])
                except MeshError:
                    pass  # already consumed or expired meanwhile
            raise
        member = resp.get("member") if isinstance(resp, dict) else None
        if not isinstance(member, dict):
            raise MeshError(f"unexpected invite response from {machine!r}")
        log.info(
            "mesh %r: invited %r (%s/%s) via push",
            mesh.name, member.get("handle"), machine, session,
        )
        return member

    @staticmethod
    def _ticket_token(code: str) -> str:
        try:
            return str(json.loads(
                base64.urlsafe_b64decode(code.encode("ascii")))["token"])
        except Exception:  # noqa: BLE001 — our own code should always parse
            return ""

    @staticmethod
    def _invite_age(created: str) -> float:
        try:
            dt = datetime.fromisoformat(created)
        except ValueError:
            return float("inf")  # unparseable = treat as expired
        return (datetime.now(timezone.utc) - dt).total_seconds()

    def _expire_invites(self, mesh: Mesh) -> None:
        stale = [
            t for t, created in mesh.invites.items()
            if self._invite_age(created) > self.invite_ttl
        ]
        for t in stale:
            del mesh.invites[t]
        if stale:
            self._persist_def(mesh)

    def _redeem_invite(self, mesh: Mesh, token: str) -> None:
        """Consume one ticket (constant-time match, TTL-checked)."""
        matched = next(
            (t for t in mesh.invites if secrets.compare_digest(
                t.encode("utf-8"), str(token).encode("utf-8"))),
            None,
        )
        if matched is None:
            raise MeshError("unknown or already-used invite code")
        created = mesh.invites.pop(matched)
        self._persist_def(mesh)
        if self._invite_age(created) > self.invite_ttl:
            raise MeshError("invite code has expired — mint a new one")

    def _check_link_token(self, mesh: Mesh, machine: str, token: str) -> None:
        """Authenticate an inbound peer call over the link to ``machine``.

        One check for both directions: since phase 7 an edge holds the same
        ``{token_in, token_out}`` pair whichever side ranks higher.
        """
        link = mesh.links.get(machine)
        expected = link.get("token_in") if link else None
        if expected is None:
            # The caller named this mesh and this machine itself, so saying
            # which half failed tells it nothing it did not send; the token
            # value is never echoed (claunch-3gcvz).
            raise MeshError(
                f"bad mesh peer token: mesh {mesh.name!r} here holds no link "
                f"to daemon {machine!r}"
            )
        if not secrets.compare_digest(
            str(token).encode("utf-8"), str(expected).encode("utf-8")
        ):
            raise MeshError(
                f"bad mesh peer token: the token does not match the link to "
                f"daemon {machine!r} in mesh {mesh.name!r} here"
            )

    def _check_primary_token(self, mesh: Mesh, machine: str, token: str) -> None:
        """As above, but the caller must also *be* our authority."""
        if not mesh.primary or machine != mesh.primary:
            raise MeshError(
                f"bad mesh peer token: daemon {machine!r} is not the authority "
                f"of mesh {mesh.name!r} here"
            )
        self._check_link_token(mesh, machine, token)

    # -- primary-side: join requests, grants, guest lifecycle ------------ #
    def _admit_member(
        self, mesh: Mesh, machine: str, session: str, handle: str, role: str,
        parent: str = "", subroles: Sequence[str] = (),
    ):
        """Admit (or reclaim) a guest member — returns (member, created).

        The same (machine, session) re-joining reclaims its existing member
        record instead of conflicting: that is the mirror-lost recovery
        path, not a duplicate — and it keeps the wiring it was admitted with,
        because re-wiring it here would quietly undo every edge edited since.
        """
        for m in mesh.members.values():
            if m.machine == machine and m.session == session:
                return m, False
        handle = check_handle(handle, session)
        if handle in mesh.members:
            raise MeshConflict(
                f"handle {handle!r} is already taken in mesh {mesh.name!r}"
            )
        member = self._new_member(
            mesh, handle, session, role, subroles, machine=machine
        )
        mesh.members[handle] = member
        # An establishment join carries no parent: the mesh did not exist on
        # the guest until this call, so nothing over there was in it to have
        # spawned the joiner. The rules decide the rest.
        self._wire_member(mesh, member, str(parent or "").strip())
        return member, True

    def _ensure_ranked(self, mesh: Mesh, machine: str) -> None:
        """Append ``machine`` to the rank list if it is not there yet.

        Our own name goes in first, so the daemon that federates a mesh
        keeps the authority it already had as its sole owner.
        """
        if mesh.me and mesh.me not in mesh.peers:
            # After the insert, so `authority` is us — which it is: this is
            # the daemon federating its own mesh, and the blanks are its own.
            mesh.peers.insert(0, mesh.me)
            self._absolutize_roster(mesh)
        if machine and machine not in mesh.peers:
            mesh.peers.append(machine)

    @staticmethod
    def _absolutize_roster(mesh: Mesh) -> None:
        """Give every unstamped member the authority's machine.

        Before phase 7 a blank ``machine`` meant "the authority's own", which
        was unambiguous only because authority never moved. It moves now, so
        the roster has to be absolute: a member left blank would be claimed
        by whoever holds rank 0 next, and delivery would follow it to a
        daemon that does not have the session.

        The owner of a blank row is therefore ``mesh.authority``, not
        ``mesh.me`` — the same value only while we hold rank 0, which is why
        writing ``me`` was right everywhere except the one place it mattered.
        There is no ownership filter here and never was: on a mirror this
        rewrites the *authority's* rows, so stamping them with our own name
        hands us members whose sessions we do not host.

        Callers must have ``mesh.peers`` already in the state that makes
        ``mesh.authority`` the owner of the blanks — three call sites, four
        branches (``_migrate_v2`` has two), and each does, on its own side of
        its rank-list assignment. Moving a call across that assignment
        silently changes who the blanks are attributed to, and ``authority``
        falls back to ``mesh.me`` whenever ``peers`` is empty.
        """
        owner = mesh.authority
        if not owner:
            return
        for member in mesh.members.values():
            if not member.machine:
                member.machine = owner

    @staticmethod
    def _raise_seq_floor(mesh: Mesh) -> None:
        """Continue numbering above everything already written.

        Called whenever this daemon starts sequencing — at a handover, from
        either side — so ``(epoch, seq)`` stays strictly increasing even
        though the pen changed hands.
        """
        mesh.next_seq = max(
            [mesh.next_seq]
            + [int(m["seq"]) + 1 for m in mesh.messages if "seq" in m]
        )

    @staticmethod
    def _pair_key(a: str, b: str) -> str:
        return "|".join(sorted((a, b)))

    def _ensure_pair_links(self, mesh: Mesh) -> None:
        """Authority side: mint the missing peer-to-peer edge credentials.

        Phase 7's default topology is the complete graph, so every pair of
        non-authority peers gets a credential pair here and receives it on
        its next sync. Pairs whose machines have left are dropped.
        """
        if mesh.primary:
            return
        others = [m for m in mesh.peers if m != mesh.authority]
        wanted = {
            self._pair_key(a, b)
            for i, a in enumerate(others) for b in others[i + 1:]
        }
        for key in list(mesh.pair_links):
            if key not in wanted:
                del mesh.pair_links[key]
                mesh.edges.pop(key, None)
        for key in wanted:
            if key not in mesh.pair_links:
                a, b = key.split("|")
                mesh.pair_links[key] = {
                    f"token_{a}": secrets.token_urlsafe(18),  # a presents it
                    f"token_{b}": secrets.token_urlsafe(18),  # b presents it
                    "created_at": utcnow(),
                }
            mesh.edges.setdefault(key, True)

    def edge_table(self, mesh: Mesh) -> List[dict]:
        """Every edge of the graph with its state — what a diagram needs.

        Edges incident on the authority always read ``enabled``: they carry
        the sequenced log and are revoked rather than cut.

        ``cuttable`` is a property of the edge; ``editable`` is a property of
        *this* daemon's view of it — the authority may edit every edge, a
        peer only the ones it terminates. Shipping the answer keeps the rule
        in one place instead of re-deriving it in each client.
        """
        out = []
        for i, a in enumerate(mesh.peers):
            for b in mesh.peers[i + 1:]:
                key = self._pair_key(a, b)
                touches_authority = mesh.authority in (a, b)
                mine = mesh.me in (a, b)
                out.append(
                    {
                        "a": a,
                        "b": b,
                        "enabled": (
                            True if touches_authority
                            else bool(mesh.edges.get(key, True))
                        ),
                        "cuttable": not touches_authority,
                        "editable": not touches_authority
                        and (not mesh.primary or mine),
                    }
                )
        return out

    def _link_grants_for(self, mesh: Mesh, machine: str) -> List[dict]:
        """The edge credentials ``machine`` must hold, from its point of view.

        ``token_out`` is what it presents to the far end; ``token_in`` is
        what it should expect back. Both halves come from one authority, so
        the two peers cannot disagree about the edge.
        """
        grants = []
        for key, pair in sorted(mesh.pair_links.items()):
            a, b = key.split("|")
            if machine not in (a, b):
                continue
            other = b if machine == a else a
            grants.append(
                {
                    "machine": other,
                    "token_out": str(pair.get(f"token_{machine}") or ""),
                    "token_in": str(pair.get(f"token_{other}") or ""),
                    "created_at": str(pair.get("created_at") or ""),
                    "enabled": bool(mesh.edges.get(key, True)),
                }
            )
        return grants

    def _apply_link_grants(
        self, mesh: Mesh, grants: List[dict], sender: str = ""
    ) -> None:
        """Peer side: adopt the edges the authority brokered for us.

        ``sender`` is the daemon whose sync carried the grants; its own edge
        is never in the list (it brokered the others) and must survive the
        prune. Anchoring on the sender rather than on ``mesh.authority``
        matters at a handover, where the sync that promotes us comes from
        the *outgoing* authority and we are the new rank 0 ourselves.
        """
        if not isinstance(grants, list):
            return
        keep = {sender or mesh.authority}
        for g in grants:
            if not isinstance(g, dict):
                continue
            other = str(g.get("machine") or "")
            if not other or other == mesh.me:
                continue
            keep.add(other)
            mesh.links[other] = {
                "token_in": str(g.get("token_in") or ""),
                "token_out": str(g.get("token_out") or ""),
                "created_at": str(g.get("created_at") or "") or utcnow(),
                "enabled": bool(g.get("enabled", True)),
            }
        # An edge the authority no longer brokers is gone (peer revoked, or
        # the pair was dropped); keep only the authority link and live ones.
        for machine in [m for m in mesh.links if m not in keep]:
            del mesh.links[machine]
            mesh.link_cursors.pop(machine, None)
            mesh.link_skips.pop(machine, None)
            mesh.peer_failed.pop(machine, None)

    def _register_guest(self, mesh: Mesh, machine: str, reply_token: str) -> None:
        """Mint (or re-mint) the credential pair for a peer machine and give
        it a rank (last — an existing peer keeps the rank it has)."""
        self._ensure_ranked(mesh, machine)
        previous = mesh.links.get(machine) or {}
        mesh.links[machine] = {
            "token_in": secrets.token_urlsafe(18),  # them -> us
            "token_out": str(reply_token),  # us -> them (their choice)
            "created_at": utcnow(),
            "enabled": bool(previous.get("enabled", True)),
        }
        mesh.link_cursors[machine] = len(mesh.messages)
        mesh.link_skips.pop(machine, None)
        mesh.peer_status[machine] = {
            "ok": True, "error": None, "retry_at": 0.0, "backoff": 0.0,
            "last_sync": time.monotonic(), "roster_seen": mesh.roster_version,
        }
        self._ensure_pair_links(mesh)

    def _grant_payload(
        self, mesh: Mesh, machine: str, member: Optional[Member]
    ) -> dict:
        """Everything a peer needs to build its mirror + member (no member
        for a daemon attach).

        ``peers`` carries the whole rank list, so the newcomer knows which
        other daemons to open direct links with (phase 7's complete graph)
        and where it sits in the order.
        """
        mesh.link_cursors[machine] = len(mesh.messages)
        # The grant carries the whole log, so nothing is skipped any more.
        mesh.link_skips.pop(machine, None)
        mesh.peer_failed.pop(machine, None)
        status = mesh.peer_status.get(machine)
        if status is not None:
            status["roster_seen"] = mesh.roster_version
            status["roles_seen"] = mesh.roles_version
        return {
            "token": mesh.links[machine]["token_in"],
            "members": [m.to_dict() for m in mesh.members.values()],
            # Shipped with the roster rather than left to the first sync: a
            # guest resolves recipients locally before forwarding them up, so
            # a mirror without the authority's strategy would refuse its own
            # member's first send.
            "link_strategy": mesh.link_strategy.to_dict(),
            "messages": list(mesh.messages),
            "policy": mesh.policy,
            "roles": {"doc": mesh.roles_doc, "version": mesh.roles_version},
            "member": member.to_dict() if member is not None else None,
            "cursor": len(mesh.messages),
            "peers": list(mesh.peers),
            "epoch": mesh.authority_epoch,
            "links": self._link_grants_for(mesh, machine),
            # Who created the mesh — the guest keys its mirror by it.
            "origin": mesh.origin or self._require_machine(),
        }

    def peer_join_request_accept(
        self,
        name: str,
        machine: str,
        session: str,
        handle: str,
        role: str,
        reply_token: str,
        code: str,
        subroles: Sequence[str] = (),
        offer: str = "",
    ) -> dict:
        """A remote daemon asks to enrol one of its sessions — or, with no
        ``session``, to attach itself with no member (daemon attach).

        Three outcomes: an already-trusted machine is auto-granted (mirror
        recovery); a valid invite ticket grants synchronously; anything else
        pends for operator approval. The self-declared ``machine`` cannot be
        verified here — but the grant travels via the relay to the *claimed*
        name, so only the daemon really registered under it can finish.
        """
        mesh = self._inbound(name, machine, authority=True)
        self._require_authority(mesh, "membership")
        if not _NAME_RE.match(machine or ""):
            raise MeshError("invalid peer machine name")
        if not str(reply_token or ""):
            raise MeshError("missing reply token")
        if machine == self._require_machine():
            raise MeshError("a daemon cannot join itself as a guest")
        offered = self._offer_matches(mesh, machine, offer)
        if not str(session or "").strip():
            return self._attach_request(mesh, machine, reply_token, code, offered)
        if machine in mesh.links or code or offered:
            if code:
                self._redeem_invite(mesh, code)
            if offered:
                mesh.offers.pop(machine, None)
            member, created = self._admit_member(
                mesh, machine, session, handle, role, subroles=subroles
            )
            self._register_guest(mesh, machine, reply_token)
            if created:
                mesh.roster_version += 1
            self._persist_def(mesh)
            self._persist_cursors(mesh)
            self._flush_guests_soon(mesh)
            log.info(
                "mesh %r: %r joined from %r (%s)",
                mesh.name, member.handle, machine,
                "ticket" if code else "trusted machine",
            )
            return {
                "granted": True,
                "grant": self._grant_payload(mesh, machine, member),
            }
        handle = check_handle(handle, session)
        if handle in mesh.members:
            raise MeshConflict(
                f"handle {handle!r} is already taken in mesh {name!r}"
            )
        rid = "req-" + uuid.uuid4().hex[:10]
        mesh.pending_requests[rid] = {
            "id": rid,
            "machine": machine,
            "session": session,
            "handle": handle,
            "role": role,
            "subroles": list(subroles),
            "reply_token": str(reply_token),
            "requested_at": utcnow(),
        }
        self._persist_def(mesh)
        log.info(
            "mesh %r: join request %s from %r (%r) awaits approval",
            mesh.name, rid, machine, handle,
        )
        return {"pending": True, "id": rid}

    @staticmethod
    def _offer_matches(mesh: Mesh, machine: str, token: str) -> bool:
        offer = mesh.offers.get(machine)
        if not offer or not token:
            return False
        return secrets.compare_digest(
            str(token).encode("utf-8"),
            str(offer.get("token") or "").encode("utf-8"),
        )

    def _attach_request(
        self, mesh: Mesh, machine: str, reply_token: str, code: str,
        offered: bool,
    ) -> dict:
        """The daemon-attach arm of :meth:`peer_join_request_accept`.

        Granted at once for an already-linked machine (a lost mirror asking
        again), a ticket, or the offer this daemon pushed to it; pended for
        the operator otherwise — a public listing advertises a mesh, it does
        not admit anyone.
        """
        if machine in mesh.links or code or offered:
            if code:
                self._redeem_invite(mesh, code)
            if machine not in mesh.links:
                mesh.roster_version += 1
            self._register_guest(mesh, machine, reply_token)
            mesh.offers.pop(machine, None)
            self._persist_def(mesh)
            self._persist_cursors(mesh)
            self._flush_guests_soon(mesh)
            log.info(
                "mesh %r: daemon %r attached (%s)", mesh.name, machine,
                "ticket" if code else "offer" if offered else "trusted machine",
            )
            return {
                "granted": True,
                "grant": self._grant_payload(mesh, machine, None),
            }
        for req in mesh.pending_requests.values():
            if req.get("machine") == machine and not req.get("session"):
                # the same daemon asking again: one entry, the newest token
                req["reply_token"] = str(reply_token)
                self._persist_def(mesh)
                return {"pending": True, "id": req["id"]}
        rid = "req-" + uuid.uuid4().hex[:10]
        mesh.pending_requests[rid] = {
            "id": rid,
            "machine": machine,
            "session": "",
            "handle": "",
            "role": "",
            "subroles": [],
            "reply_token": str(reply_token),
            "requested_at": utcnow(),
        }
        self._persist_def(mesh)
        log.info(
            "mesh %r: attach request %s from daemon %r awaits approval",
            mesh.name, rid, machine,
        )
        return {"pending": True, "id": rid}

    # -- owner side: who may discover a mesh ----------------------------- #
    def set_project(self, name: str, project: str) -> dict:
        """File a mesh under another project (blank = the default).

        Local bookkeeping only — the project is which of this daemon's
        listings shows the mesh, so it is allowed on a mirror as well and
        nothing is sent to the peers. An unknown project is refused.
        """
        mesh = self.get(name)
        try:
            project = projects.require(project).name
        except projects.ProjectError as exc:
            raise MeshError(str(exc)) from None
        mesh.project = "" if project == projects.DEFAULT else project
        self._persist_def(mesh)
        return {"mesh": mesh.name, "project": mesh.project or projects.DEFAULT}

    def refile_mirrors_for(self, session: str, project: str) -> List[dict]:
        """Re-file the mirrors filed where ``session`` used to be.

        :meth:`join` seeds the mirror it builds from the joining session's
        project (:meth:`_session_project`) and nothing recomputed it after
        that, so a session re-filed by ``SessionManager.migrate(project=...)``
        left its mirror under the project it came from — the mesh drew in a
        tab whose only local member no longer stands there, and
        ``/api/mesh?project=`` hid it from the one it moved to. The migrate
        route asks this after the move; ``project`` is the session's new
        one (blank = the default).

        Two guards keep the filing where it is not this session's to
        change: only a mirror — a mesh whose authority is another daemon,
        since one this daemon owns is filed by :meth:`create` and moved by
        :meth:`set_project` — and only while this session is its one local
        member. With a second local member the filing is theirs too, and
        the single value cannot serve both. Local bookkeeping, like
        :meth:`set_project`: nothing is sent to the peers.

        Returns one row per mirror actually changed (``mesh``, ``was``,
        ``now``), in name order; an empty list is the ordinary answer.
        """
        now = projects.normalize(project)
        now = "" if now == projects.DEFAULT else now
        changed: List[dict] = []
        for mesh in self.list():
            if not mesh.primary:
                continue
            ours = [
                member for member in mesh.members.values()
                if self._is_local(mesh, member)
            ]
            if len(ours) != 1 or ours[0].session != session:
                continue
            if mesh.project == now:
                continue
            changed.append({
                "mesh": mesh.name,
                "was": mesh.project or projects.DEFAULT,
                "now": now or projects.DEFAULT,
            })
            mesh.project = now
            self._persist_def(mesh)
        return changed

    def _session_project(self, session: str) -> str:
        """The project ``session`` is filed under, "" when unknown."""
        try:
            sdef = self.manager.get(session).sdef
        except Exception:
            return ""
        name = projects.normalize(getattr(sdef, "project", None))
        return "" if name == projects.DEFAULT else name

    async def set_visibility(self, name: str, visibility: str) -> dict:
        """Publish a mesh to the relay (``public``), to named daemons only
        (``invited``), or to nobody (``private`` — withdraws every offer)."""
        mesh = self.get(name)
        self._require_authority(mesh, "publishing")
        visibility = str(visibility or "").strip().lower()
        if visibility not in VISIBILITIES:
            raise MeshError(
                f"visibility must be one of {', '.join(VISIBILITIES)}"
            )
        mesh.visibility = visibility
        withdrawn: Dict[str, dict] = {}
        if visibility == "private":
            withdrawn = dict(mesh.offers)
            mesh.offers.clear()
        self._persist_def(mesh)
        for machine in sorted(withdrawn):
            await self._push_offer_cancel(
                mesh.wire_name, machine,
                str(withdrawn[machine].get("token") or ""),
            )
        return {"mesh": mesh.name, "visibility": visibility,
                "withdrawn": sorted(withdrawn)}

    async def offer_mesh(self, name: str, machine: str) -> dict:
        """Push an offer of this mesh to ``machine`` (the ``invited`` path).

        The offer carries a token only that daemon receives — the relay
        routes by registered name — and the token lets it attach without
        approval. A private mesh becomes ``invited`` by being offered.

        The offer is recorded before it is pushed: the receiving daemon
        asks back (``/peer/mesh/offer/check``) while the push is still
        waiting for its answer, and that question must find it. A push that
        fails puts the previous record back.
        """
        mesh = self.get(name)
        self._require_authority(mesh, "publishing")
        me = self._require_machine()
        machine = str(machine or "").strip()
        if not _NAME_RE.match(machine) or machine == me:
            raise MeshError("pick another daemon on the relay to offer it to")
        if machine in mesh.links:
            raise MeshError(f"{machine!r} is already attached to mesh {name!r}")
        if self.peer_transport is None:
            raise MeshError("relay uplink is not running — cannot reach peers")
        previous = mesh.offers.get(machine)
        token = str((previous or {}).get("token") or secrets.token_urlsafe(18))
        mesh.offers[machine] = {
            "token": token,
            "created_at": str((previous or {}).get("created_at") or utcnow()),
        }
        try:
            await self.peer_transport(machine, "/peer/mesh/offer", {
                "mesh": mesh.wire_name,
                "machine": me,
                "token": token,
                "project": mesh.project,
                "members": len(mesh.members),
            })
        except BaseException:
            if previous is None:
                mesh.offers.pop(machine, None)
            else:
                mesh.offers[machine] = previous
            raise
        if mesh.visibility == "private":
            mesh.visibility = "invited"
        self._persist_def(mesh)
        log.info("mesh %r: offered to %r", mesh.name, machine)
        return {"mesh": mesh.name, "machine": machine,
                "visibility": mesh.visibility}

    async def cancel_offer(self, name: str, machine: str) -> dict:
        mesh = self.get(name)
        self._require_authority(mesh, "publishing")
        offer = mesh.offers.pop(machine, None)
        if offer is None:
            raise MeshError(f"mesh {name!r} has no offer to {machine!r}")
        self._persist_def(mesh)
        notified = await self._push_offer_cancel(
            mesh.wire_name, machine, str(offer.get("token") or ""),
        )
        return {"mesh": mesh.name, "machine": machine, "notified": notified}

    async def _push_offer_cancel(
        self, name: str, machine: str, token: str,
    ) -> bool:
        """Best-effort: a daemon that misses it keeps a stale row whose
        token its owner now refuses.

        The withdrawal carries the token it withdraws — the receiver drops
        its row on that, or when the owner no longer reports the token
        live, and on nothing else (:meth:`peer_offer_accept`)."""
        if self.peer_transport is None:
            return False
        try:
            await self.peer_transport(machine, "/peer/mesh/offer", {
                "mesh": name, "machine": self._require_machine(),
                "token": token, "cancel": True,
            })
        except Exception:  # noqa: BLE001 — best-effort notification
            return False
        return True

    @staticmethod
    def _join_request_rows(mesh: Mesh) -> List[dict]:
        """``mesh``'s pending join requests as shown, oldest first.

        The reply token stays out: it is the requester's credential.
        """
        return [
            {
                k: r.get(k)
                for k in ("id", "machine", "session", "handle", "role",
                          "requested_at")
            } | {"attach": not r.get("session")}
            for r in sorted(
                mesh.pending_requests.values(),
                key=lambda r: r.get("requested_at", ""),
            )
        ]

    def request_list(self, name: str) -> List[dict]:
        """Pending inbound join requests, oldest first (primary only)."""
        mesh = self.get(name)
        self._require_authority(mesh, "membership")
        return self._join_request_rows(mesh)

    def join_requests_all(self) -> List[dict]:
        """Every mesh's pending inbound join requests, each with its mesh.

        What the dashboard's notice panel polls (claunch-efpoi.2): the
        requests waiting on a person here, without building every mesh's
        member graph the way ``/api/mesh`` does. A mirror is skipped — its
        authority decides its joins, not this daemon.
        """
        rows = []
        for mesh in self.list():
            if mesh.primary:
                continue
            rows.extend(
                {"mesh": mesh.name} | r for r in self._join_request_rows(mesh)
            )
        rows.sort(key=lambda r: r.get("requested_at") or "")
        return rows

    async def approve_request(self, name: str, rid: str) -> dict:
        """Admit a pended join and deliver the grant (retried if needed)."""
        mesh = self.get(name)
        self._require_authority(mesh, "membership")
        req = mesh.pending_requests.pop(rid, None)
        if req is None:
            raise MeshError(f"no pending join request {rid!r} in mesh {name!r}")
        # The link this approval re-mints, kept so a guest that rejects the
        # grant is put back as it was (see _flush_grants).
        prior = dict(mesh.links.get(req["machine"]) or {})
        if not req.get("session"):  # a daemon attach: the link, no member
            if req["machine"] not in mesh.links:
                mesh.roster_version += 1
            self._register_guest(mesh, req["machine"], req["reply_token"])
            mesh.offers.pop(req["machine"], None)
            mesh.pending_grants[rid] = {
                "machine": req["machine"],
                "handle": "",
                "reply_token": req["reply_token"],
                **({"prior_link": prior} if prior else {}),
            }
            self._persist_def(mesh)
            self._persist_cursors(mesh)
            self._flush_guests_soon(mesh)
            await self._flush_grants(mesh)
            return {
                "id": rid,
                "handle": "",
                "machine": req["machine"],
                "attach": True,
                "delivered": rid not in mesh.pending_grants,
            }
        member, created = self._admit_member(
            mesh, req["machine"], req["session"], req["handle"], req["role"],
            subroles=_read_subroles(req.get("subroles")),
        )
        self._register_guest(mesh, req["machine"], req["reply_token"])
        if created:
            mesh.roster_version += 1
        mesh.pending_grants[rid] = {
            "machine": req["machine"],
            "handle": member.handle,
            "reply_token": req["reply_token"],
            **({"prior_link": prior} if prior else {}),
        }
        self._persist_def(mesh)
        self._persist_cursors(mesh)
        await self._flush_grants(mesh)
        return {
            "id": rid,
            "handle": member.handle,
            "machine": req["machine"],
            "delivered": rid not in mesh.pending_grants,
        }

    async def deny_request(self, name: str, rid: str) -> dict:
        """Drop a pended join and tell the requester (best-effort)."""
        mesh = self.get(name)
        self._require_authority(mesh, "membership")
        req = mesh.pending_requests.pop(rid, None)
        if req is None:
            raise MeshError(f"no pending join request {rid!r} in mesh {name!r}")
        self._persist_def(mesh)
        if self.peer_transport is not None:
            try:
                await self.peer_transport(
                    req["machine"],
                    "/peer/mesh/grant",
                    {
                        "mesh": mesh.wire_name,
                        "machine": self._require_machine(),
                        "request_id": rid,
                        "token": req["reply_token"],
                        "denied": True,
                    },
                )
            except Exception:  # noqa: BLE001 — the denial is best-effort
                pass
        return {"id": rid, "denied": True}

    async def _flush_grants(self, mesh: Mesh) -> None:
        """Deliver approved-but-undelivered grants (worker retries these)."""
        if mesh.primary or not mesh.pending_grants or self.peer_transport is None:
            return
        for rid, g in list(mesh.pending_grants.items()):
            machine = g["machine"]
            handle = str(g.get("handle") or "")  # "" = a daemon attach
            member = mesh.members.get(handle) if handle else None
            if (handle and member is None) or machine not in mesh.links:
                mesh.pending_grants.pop(rid, None)  # revoked meanwhile
                self._persist_def(mesh)
                continue
            status = mesh.peer_status.setdefault(
                machine,
                {"ok": None, "error": None, "retry_at": 0.0, "backoff": 0.0},
            )
            now = time.monotonic()
            if now < status.get("retry_at", 0.0):
                continue
            try:
                await self.peer_transport(
                    machine,
                    "/peer/mesh/grant",
                    {
                        "mesh": mesh.wire_name,
                        "machine": self.machine,
                        "request_id": rid,
                        "token": g["reply_token"],
                        "grant": self._grant_payload(mesh, machine, member),
                    },
                )
            except PeerUnreachable as exc:
                self._mark_peer_down(mesh, machine, exc)
                continue
            except MeshError as exc:
                # the guest REJECTED the grant (e.g. a local mesh of that
                # name appeared there): roll the admission back
                log.warning(
                    "mesh %r: guest %r rejected the grant for %r: %s",
                    mesh.name, machine, handle or "(attach)", exc,
                )
                mesh.pending_grants.pop(rid, None)
                prior = g.get("prior_link")
                if isinstance(prior, dict) and prior.get("token_in"):
                    # The guest was linked before this approval (an attach,
                    # or an earlier member): it keeps that link, and only
                    # what this grant added is undone.
                    mesh.links[machine] = prior
                    if handle:
                        self._rollback_admission(mesh, machine, handle,
                                                 keep_link=True)
                    else:
                        self._persist_def(mesh)
                elif handle:
                    self._rollback_admission(mesh, machine, handle)
                elif not any(m.machine == machine for m in mesh.members.values()):
                    self._remove_guest(mesh, machine)
                continue
            mesh.pending_grants.pop(rid, None)
            status.update({"ok": True, "error": None, "retry_at": 0.0,
                           "backoff": 0.0})
            self._persist_def(mesh)
            log.info(
                "mesh %r: grant delivered to %r (%r)",
                mesh.name, machine, g["handle"],
            )

    # -- renamed daemons: rewrite every reference to a relay name ----- #
    def _rename_in_mesh(self, mesh: Mesh, old: str, new: str) -> bool:
        """Rewrite machine ``old`` as ``new`` everywhere ``mesh`` names it.

        The rank list, the link credentials and their cursors and status,
        the brokered pair credentials and cut edges, the roster's machine
        stamps, pending requests/grants and offers. The message log is left
        alone: it records who sent what under the name they had then.
        Returns whether anything changed. Re-keying a mirror created on
        ``old`` is the caller's (it moves the mesh's directory).
        """
        changed = False
        if old in mesh.peers:
            if new in mesh.peers:
                raise MeshConflict(
                    f"mesh {mesh.name!r} already has a peer named {new!r}"
                )
            mesh.peers = [new if p == old else p for p in mesh.peers]
            changed = True
        for table in (mesh.links, mesh.link_cursors, mesh.link_skips,
                      mesh.peer_failed, mesh.peer_status,
                      mesh.pending_nudges, mesh.offers):
            if old in table:
                table[new] = table.pop(old)
                changed = True
        for key in list(mesh.pair_links):
            a, b = key.split("|")
            if old not in (a, b):
                continue
            pair = mesh.pair_links.pop(key)
            if f"token_{old}" in pair:
                pair[f"token_{new}"] = pair.pop(f"token_{old}")
            renamed = self._pair_key(new if a == old else a, new if b == old else b)
            mesh.pair_links[renamed] = pair
            changed = True
        for key in list(mesh.edges):
            a, b = key.split("|")
            if old in (a, b):
                mesh.edges[
                    self._pair_key(new if a == old else a, new if b == old else b)
                ] = mesh.edges.pop(key)
                changed = True
        for member in mesh.members.values():
            if member.machine == old:
                member.machine = new
                changed = True
        for rec in (list(mesh.pending_requests.values())
                    + list(mesh.pending_grants.values())):
            if rec.get("machine") == old:
                rec["machine"] = new
                changed = True
        if mesh.origin == old:
            changed = True
        return changed

    def _rekey(self, mesh: Mesh, old_key: str) -> None:
        """Move ``mesh`` (whose ``origin`` just changed) to its new key."""
        new_key = mesh.name
        if new_key == old_key:
            return
        self._meshes[new_key] = self._meshes.pop(old_key)
        task = self._workers.pop(old_key, None)
        if task is not None:
            self._workers[new_key] = task
        parked = self._parked.pop(old_key, None)
        if parked is not None:
            self._parked[new_key] = parked
        old_dir = self._mesh_dir(old_key)
        self._dirs.pop(old_key, None)
        new_dir = self._mesh_root() / new_key
        # A write still queued for the old path would recreate it beside the
        # moved directory; flush first so the move is the last word.
        self.flush_defs()
        try:
            if old_dir.is_dir() and not new_dir.exists():
                old_dir.rename(new_dir)
        except OSError as exc:
            log.warning("mesh %r: keeping %s (%s)", new_key, old_dir, exc)
            self._dirs[new_key] = old_dir

    def _apply_rename(self, mesh: Mesh, old: str, new: str) -> Optional[str]:
        """Rename in one mesh, persist, fan out; returns the new key when
        the mesh itself was re-keyed (a mirror of the renamed daemon)."""
        if not self._rename_in_mesh(mesh, old, new):
            return None
        old_key = mesh.name
        rekeyed = None
        if mesh.origin == old:
            if f"{mesh.wire_name}@{new}" in self._meshes:
                raise MeshConflict(
                    f"mesh {mesh.wire_name}@{new} already exists here"
                )
            mesh.origin = new
            self._rekey(mesh, old_key)
            rekeyed = mesh.name
        if not mesh.primary:
            # The authority's rank list and roster changed: every other peer
            # learns the new name on its next sync.
            mesh.roster_version += 1
            self._ensure_pair_links(mesh)
            self._flush_guests_soon(mesh)
        self._persist_def(mesh)
        self._persist_cursors(mesh)
        return rekeyed

    def _rename_records(self, old: str, new: str) -> None:
        """Offers received and outgoing requests name daemons too."""
        moved = False
        for key in list(self._offers):
            rec = self._offers[key]
            if rec.get("machine") == old:
                rec["machine"] = new
                self._offers.pop(key)
                self._offers[f"{rec['mesh']}@{new}"] = rec
                moved = True
        if moved:
            self._persist_offers()
        touched = False
        for rec in self._outgoing.values():
            if rec.get("primary") == old:
                rec["primary"] = new
                touched = True
        if touched:
            self._persist_outgoing()

    def rename_peer(self, old: str, new: str) -> dict:
        """An operator's migration: daemon ``old`` is now called ``new``.

        Rewrites every mesh here that names it (and re-keys mirrors of the
        meshes it created, ``dev@old`` -> ``dev@new``). A renamed daemon
        tells its peers itself (``/peer/mesh/renamed``) once it is back on
        the relay; this is for when it could not — it was offline, or this
        daemon was.
        """
        old = str(old or "").strip()
        new = str(new or "").strip()
        for n in (old, new):
            if not _NAME_RE.match(n):
                raise MeshError(f"invalid daemon name {n!r}")
        if old == new:
            raise MeshError("old and new names are the same")
        if new == LOCAL_HOST:
            raise MeshError(f"{LOCAL_HOST!r} is reserved for this daemon")
        if self._is_me(old) or self._is_me(new):
            raise MeshError(
                "that is this daemon's own name — change the relay name "
                "instead; peers are told on the next connection"
            )
        changed, rekeyed = [], []
        for mesh in list(self._meshes.values()):
            before = mesh.name
            if not self._rename_in_mesh_dry(mesh, old, new):
                continue
            key = self._apply_rename(mesh, old, new)
            changed.append(before)
            if key:
                rekeyed.append({"from": before, "to": key})
        self._rename_records(old, new)
        log.info("renamed peer %r -> %r in %d mesh(es)", old, new, len(changed))
        return {"old": old, "new": new, "meshes": changed, "rekeyed": rekeyed}

    @staticmethod
    def _rename_in_mesh_dry(mesh: Mesh, old: str, new: str) -> bool:
        """Does ``mesh`` name ``old`` at all? (Checked before any write, so
        a conflict on one mesh does not leave another half-renamed.)"""
        if new in mesh.peers and old in mesh.peers:
            raise MeshConflict(
                f"mesh {mesh.name!r} has both {old!r} and {new!r} as peers"
            )
        return (
            old in mesh.peers or old in mesh.links or old in mesh.offers
            or mesh.origin == old
            or any(m.machine == old for m in mesh.members.values())
            or any(r.get("machine") == old for r in mesh.pending_requests.values())
        )

    def _renamed_self(self, mesh: Mesh, old: str, new: str) -> None:
        """Our own relay name changed from ``old`` (the name this mesh was
        last written with): restamp our side and queue a notice to every
        linked peer, which is how they learn it — the relay routes to the
        new name, and the link token proves it is still us."""
        self._rename_in_mesh(mesh, old, new)
        pending = [p for p in mesh.links if p != new]
        if pending:
            previous = (mesh.rename_notice or {}).get("old")
            mesh.rename_notice = {
                # a second rename before the first reached everyone: peers
                # still know us by the FIRST name
                "old": previous or old,
                "pending": pending,
            }
        if not mesh.primary:
            mesh.roster_version += 1
            self._ensure_pair_links(mesh)
        log.info("mesh %r: this daemon was renamed %r -> %r", mesh.name, old, new)
        mesh.me = new
        self._persist_def(mesh)

    async def _flush_rename_notice(self, mesh: Mesh) -> None:
        notice = mesh.rename_notice or {}
        old = str(notice.get("old") or "")
        for machine in list(notice.get("pending") or []):
            if machine not in mesh.links:
                notice["pending"].remove(machine)
                continue
            try:
                await self._peer_call(
                    mesh, machine, "/peer/mesh/renamed", {"old": old}
                )
            except PeerUnreachable:
                continue  # the worker's next pass retries
            except MeshError as exc:
                log.warning(
                    "mesh %r: %r refused our rename notice: %s",
                    mesh.name, machine, exc,
                )
            notice["pending"].remove(machine)
        if not notice.get("pending"):
            mesh.rename_notice = None
        self._persist_def(mesh)

    def peer_renamed_accept(
        self, name: str, machine: str, token: str, old: str
    ) -> dict:
        """A linked peer tells us it is now ``machine``, formerly ``old``.

        Authenticated on the link we hold for ``old``: only the daemon that
        holds that link's credentials can move it to a new name.
        """
        if not _NAME_RE.match(old or "") or not _NAME_RE.match(machine or ""):
            raise MeshError("invalid rename notice")
        if old == machine:
            return {"ok": True}
        mesh = self._inbound(name, old, token)
        self._check_link_token(mesh, old, token)
        rekeyed = self._apply_rename(mesh, old, machine)
        self._rename_records(old, machine)
        log.info(
            "mesh %r: peer %r is now %r", mesh.name, old, machine,
        )
        return {"ok": True, "mesh": rekeyed or mesh.name}

    def _unrank(self, mesh: Mesh, machine: str) -> None:
        """Drop every trace of a departed peer: rank, edges, brokered pairs."""
        mesh.links.pop(machine, None)
        mesh.link_cursors.pop(machine, None)
        mesh.link_skips.pop(machine, None)
        mesh.peer_failed.pop(machine, None)
        mesh.peer_status.pop(machine, None)
        mesh.pending_nudges.pop(machine, None)
        if machine in mesh.peers:
            mesh.peers.remove(machine)
        # A single remaining peer (ourselves) is not a graph any more.
        if mesh.peers == [mesh.me]:
            mesh.peers = []
        self._ensure_pair_links(mesh)

    def _rollback_admission(
        self, mesh: Mesh, machine: str, handle: str, *, keep_link: bool = False,
    ) -> None:
        mesh.members.pop(handle, None)
        mesh.remote_activity.pop(handle, None)
        mesh.remote_lineage.pop(handle, None)
        self._note_remote_lineage(mesh)
        # The decisions recorded about it go with it.
        mesh.link_strategy.forget(h for h in mesh.members if h != handle)
        if not keep_link and not any(
            m.machine == machine for m in mesh.members.values()
        ):
            self._unrank(mesh, machine)
        mesh.roster_version += 1
        self._persist_def(mesh)
        self._persist_cursors(mesh)
        self._flush_guests_soon(mesh)

    def _remove_guest(self, mesh: Mesh, machine: str) -> List[str]:
        """Authority side: drop a guest's rank, credentials and members.

        Shared by an operator's revoke and a guest's own detach; the caller
        decides whether the guest is told."""
        self._unrank(mesh, machine)
        for rid in [
            r for r, g in mesh.pending_grants.items() if g["machine"] == machine
        ]:
            mesh.pending_grants.pop(rid, None)
        removed = [h for h, m in mesh.members.items() if m.machine == machine]
        for h in removed:
            mesh.members.pop(h, None)
            mesh.remote_activity.pop(h, None)
            mesh.remote_lineage.pop(h, None)
            self._note_remote_lineage(mesh)
            self._drop_leases(mesh, h)
        mesh.roster_version += 1
        self._persist_def(mesh)
        self._persist_cursors(mesh)
        self._flush_guests_soon(mesh)
        return removed

    def peer_detach_accept(self, name: str, machine: str, token: str) -> dict:
        """A guest daemon detaches itself (and every member it hosts)."""
        mesh = self._inbound(name, machine, token)
        self._require_authority(mesh, "guest management")
        self._check_link_token(mesh, machine, token)
        removed = self._remove_guest(mesh, machine)
        log.info(
            "mesh %r: guest %r detached (%d member(s) removed)",
            mesh.name, machine, len(removed),
        )
        return {"ok": True, "removed_members": removed}

    async def revoke_guest(self, name: str, machine: str) -> dict:
        """Unlink a guest machine: drop its members, credentials and mirror."""
        mesh = self.get(name)
        self._require_authority(mesh, "guest management")
        guest = mesh.links.get(machine)
        if guest is None:
            raise MeshError(f"no guest {machine!r} linked to mesh {name!r}")
        removed = self._remove_guest(mesh, machine)
        if self.peer_transport is not None:
            try:
                await self.peer_transport(
                    machine,
                    "/peer/mesh/unlink",
                    {
                        "mesh": mesh.wire_name,
                        "machine": self._require_machine(),
                        "token": str(guest.get("token_out") or ""),
                    },
                )
            except Exception:  # noqa: BLE001 — best-effort notification
                pass
        log.info(
            "mesh %r: guest %r revoked (%d member(s) removed)",
            mesh.name, machine, len(removed),
        )
        return {"machine": machine, "removed_members": removed}

    # -- guest-side: grant + unlink handlers, outgoing bookkeeping -------- #
    def peer_grant_accept(
        self,
        name: str,
        machine: str,
        request_id: str,
        token: str,
        denied: bool,
        grant,
    ) -> dict:
        """The primary answers one of our pending join requests."""
        rec = self._outgoing.get(str(request_id))
        if (
            rec is None
            or rec.get("mesh") != name
            or rec.get("primary") != machine
        ):
            raise MeshError("unknown join request")
        if not secrets.compare_digest(
            str(token).encode("utf-8"),
            str(rec.get("reply_token") or "").encode("utf-8"),
        ):
            raise MeshError("bad grant token")
        del self._outgoing[str(request_id)]
        self._persist_outgoing()
        if denied:
            log.info(
                "mesh %r: join request %s was denied by %r",
                name, request_id, machine,
            )
            return {"ok": True, "denied": True}
        member = self._adopt_grant(
            name, machine, str(rec.get("reply_token") or ""),
            grant if isinstance(grant, dict) else {},
            attach=bool(rec.get("attach")),
            project=str(rec.get("project") or ""),
        )
        if member is None:
            return {"ok": True, "attached": True}
        return {"ok": True, "handle": member.handle}

    async def peer_invite_accept(
        self,
        name: str,
        machine: str,
        session: str,
        handle: str,
        role: str,
        code: str,
        subroles: Sequence[str] = (),
    ) -> dict:
        """A mesh owner on ``machine`` pushes an invitation for our ``session``.

        We simply run the ordinary join-by-address back at the claimed owner:
        the embedded ticket (or an existing trusted link) makes it synchronous,
        and every join-side validation — session exists and is alive, handle
        shape, name collision, code/address cross-check — applies unchanged.
        Trust model: same relay = same operator (one backend token), so no
        local confirmation gate.
        """
        if not machine:
            raise MeshError("invitation carries no origin machine")
        result = await self.join(
            f"{name}@{machine}", session, handle=handle, role=role,
            subroles=subroles,
            code=code or None,
        )
        if isinstance(result, dict):  # pended — the inviter failed to pre-approve
            self.cancel_request(str(result.get("request_id") or ""))
            raise MeshError(
                "invitation was not pre-approved by the inviting daemon"
            )
        return {"member": result.to_dict()}

    def peer_unlink_accept(self, name: str, machine: str, token: str) -> dict:
        """The primary revoked us (or deleted the mesh): drop the mirror."""
        mesh = self._inbound(name, machine, token)
        if not mesh.primary:
            raise MeshError("not a mirror")
        self._check_primary_token(mesh, machine, token)
        self._drop_mesh(name)
        log.info("mesh %r: unlinked by primary %r — mirror dropped", name, machine)
        return {"ok": True}

    def outgoing_list(self) -> List[dict]:
        """Our join requests still awaiting a primary's decision."""
        return [
            {
                k: r.get(k)
                for k in ("request_id", "mesh", "primary", "session", "handle",
                          "role", "requested_at", "attach")
            }
            for r in sorted(
                self._outgoing.values(),
                key=lambda r: r.get("requested_at", ""),
            )
        ]

    def cancel_request(self, request_id: str) -> dict:
        """Forget an outgoing join request locally (the primary's operator
        still sees — and should deny — the stale server-side entry)."""
        rec = self._outgoing.pop(str(request_id), None)
        if rec is None:
            raise MeshError(f"no outgoing join request {request_id!r}")
        self._persist_outgoing()
        return {"request_id": str(request_id), "cancelled": True}

    def _persist_outgoing(self) -> None:
        root = self._mesh_root()
        try:
            root.mkdir(parents=True, exist_ok=True)
            path = root / "outgoing_joins.json"
            with atomic.scratch(path) as tmp:
                tmp.write_text(
                    json.dumps(list(self._outgoing.values()), indent=2),
                    encoding="utf-8",
                )
                atomic.replace(tmp, path)
        except OSError as exc:
            log.warning("cannot persist outgoing join requests: %s", exc)

    def peer_join_accept(
        self, name: str, machine: str, token: str,
        session: str, handle: str, role: str, parent: str = "",
        subroles: Sequence[str] = (),
    ) -> dict:
        """A guest daemon asks to enrol one of its sessions as a member."""
        mesh = self._inbound(name, machine, token)
        self._require_authority(mesh, "membership")
        self._check_link_token(mesh, machine, token)
        handle = check_handle(handle, session)
        if handle in mesh.members:
            raise MeshConflict(
                f"handle {handle!r} is already taken in mesh {name!r}"
            )
        for m in mesh.members.values():
            if m.machine == machine and m.session == session:
                raise MeshConflict(
                    f"session {session!r} on {machine!r} is already in mesh "
                    f"{name!r} as {m.handle!r}"
                )
        member = self._new_member(
            mesh, handle, session, role, subroles, machine=machine
        )
        mesh.members[handle] = member
        # The guest names the parent (only it can see its own session tree);
        # a name that is not a member of this mesh wires as a root.
        self._wire_member(mesh, member, str(parent or "").strip())
        self._roster_changed(mesh)
        log.info("mesh %r: %r joined from guest %r", mesh.name, handle, machine)
        return {
            **member.to_dict(),
            # In the guest's own log index: a stretch written off for this
            # peer (link_skips) is not in its log, so our length would point
            # past everything it will ever receive.
            "cursor": max(0, len(mesh.messages) - self._skipped_total(mesh, machine)),
            "link_strategy": mesh.link_strategy.to_dict(),
        }

    def peer_leave_accept(
        self, name: str, machine: str, token: str, handle: str
    ) -> dict:
        """A guest daemon withdraws one of its OWN members."""
        mesh = self._inbound(name, machine, token)
        self._require_authority(mesh, "membership")
        self._check_link_token(mesh, machine, token)
        member = mesh.members.get(handle)
        if member is None:
            raise MeshError(f"no member {handle!r} in mesh {name!r}")
        if member.machine != machine:
            raise MeshError(
                f"{handle!r} does not belong to daemon {machine!r}"
            )
        mesh.members.pop(handle, None)
        mesh.remote_activity.pop(handle, None)
        mesh.remote_lineage.pop(handle, None)
        self._note_remote_lineage(mesh)
        self._drop_leases(mesh, handle)
        self._roster_changed(mesh)
        return member.to_dict()

    def peer_send_accept(
        self, name: str, machine: str, token: str, message: dict
    ) -> dict:
        """A guest daemon forwards a member's send for sequencing."""
        mesh = self._inbound(name, machine, token)
        self._require_authority(mesh, "sequencing")
        self._check_link_token(mesh, machine, token)
        if not isinstance(message, dict):
            raise MeshError("bad message payload")
        mid = str(message.get("id") or "")
        if not mid:
            raise MeshError("message needs an id")
        if mid in mesh.seen_ids:
            # Idempotent retry (the guest crashed or timed out mid-call):
            # acknowledge without re-sequencing.
            return {"id": mid, "duplicate": True, "queued": False,
                    "recipients": []}
        external = bool(message.get("external"))
        sender = str(message.get("from") or "")
        to = message.get("to")
        if not isinstance(to, (str, list)) or not to:
            raise MeshError("'to' must be '*', a handle, or a list of handles")
        sections = message.get("sections")
        ref = message.get(REF_KEY)
        result = self._send_core(
            mesh,
            sender,
            to,
            str(message.get("body") or ""),
            external=external,
            type=str(message.get("type") or "say"),
            reply_to=str(message.get("reply_to") or "") or None,
            sections=sections if isinstance(sections, dict) else None,
            ref=ref if isinstance(ref, dict) else None,
            msg_id=mid,
            sender_machine=None if external else machine,
            ts=str(message.get("ts") or "") or None,
        )
        self._flush_guests_soon(mesh)
        return result

    # -- peer operations: read a member's checkout, coordinate on keys --- #
    def _ops_actor(self, mesh: Mesh, actor: str) -> Member:
        """The member the calling session is — the identity every op needs."""
        member = self.member_for_session(mesh, actor)
        if member is None:
            raise MeshError(
                f"session {actor!r} is not a member of mesh {mesh.name!r}"
            )
        return member

    def resolve_peer(self, mesh: Mesh, ref: str) -> Member:
        """The member a peer operation names.

        Three forms, tried in this order: a handle, a member's session name,
        or a daemon-qualified ``<machine>/<session>``. The handle comes first
        so that no address which already worked changes meaning. A session
        name is accepted because that is usually how the caller was told about
        the peer — the spawn, the board and the terminal all name sessions
        rather than handles — and the daemon to route to then comes from the
        member row instead of having to be typed alongside it. The qualified
        form settles the one case a bare session name cannot: two daemons each
        running a session of that name.
        """
        ref = str(ref or "").strip()
        if not ref:
            raise MeshError("no member named")
        if ref in mesh.members:
            return mesh.members[ref]
        machine, sep, session = ref.rpartition("/")
        if not sep:
            machine, session = "", ref
        hits = [
            m for m in mesh.members.values()
            if m.session == session
            and (not machine or self.machine_name(mesh, m) == machine)
        ]
        if len(hits) == 1:
            return hits[0]
        if not hits:
            raise MeshError(
                f"no member {ref!r} in mesh {mesh.name!r} — name a handle, a "
                f"member's session, or <machine>/<session>"
            )
        where = ", ".join(
            f"{self.machine_name(mesh, m) or 'here'}/{m.session} ({m.handle})"
            for m in sorted(hits, key=lambda m: m.handle)
        )
        raise MeshError(
            f"session {session!r} runs on more than one daemon in mesh "
            f"{mesh.name!r} — qualify it as <machine>/<session>: {where}"
        )

    def _ops_target(self, mesh: Mesh, actor: Member, handle: str) -> Member:
        """The member whose checkout is being read, after the graph check.

        The member graph is the ACL for messages, and it is the ACL here for
        the same reason: a lead that keeps two workers apart so their work
        stays independent did not mean for one to read the other's tree.
        """
        target = self.resolve_peer(mesh, handle)
        if not mesh.connected(actor.handle, target.handle):
            barred = mesh.blacklist_refusal(actor.handle, target.handle)
            raise MeshError(
                (f"{barred} — " if barred else
                 f"{actor.handle!r} is not connected to {target.handle!r} — ")
                + "the member graph decides who may read whose checkout"
            )
        return target

    def _session_cwd(self, session: str) -> str:
        try:
            sess = self.manager.get(session)
        except ManagerError:
            raise MeshError(f"session {session!r} is not running here") from None
        return str(getattr(sess.sdef, "cwd", "") or "")

    def _save_target(self, actor: str, save_to: str) -> str:
        """Where a ``save_to`` fetch may write on THIS machine (claunch-xd5bn.1).

        ``save_to`` names a file on the caller's machine, never the host's: it
        is resolved here and never sent over the relay. It must lie under the
        calling session's working directory or its scratch directory
        (``$CLAUNCH_SCRATCH``); a relative path is taken from the working
        directory. Anything else is refused, so a fetch cannot be pointed at
        a file outside the caller's own space.
        """
        raw = str(save_to or "").strip()
        if not raw:
            raise MeshError("'save_to' is empty")
        cwd = self._session_cwd(actor)
        roots = [Path(r).resolve() for r in (cwd, str(paths.session_scratch_dir(actor))) if r]
        candidate = Path(raw)
        if not candidate.is_absolute():
            if not cwd:
                raise MeshError(f"session {actor!r} has no working directory "
                                f"to resolve {raw!r} from")
            candidate = Path(cwd) / candidate
        try:
            target = candidate.resolve()
        except OSError as exc:
            raise MeshError(f"cannot resolve save_to {raw!r}: {exc}") from None
        if not any(target == r or r in target.parents for r in roots):
            raise MeshError(
                f"save_to {raw!r} is outside the session's working directory "
                f"and its scratch directory ($CLAUNCH_SCRATCH)"
            )
        if target.is_dir() or target in roots:
            raise MeshError(f"save_to {raw!r} is a directory")
        target.parent.mkdir(parents=True, exist_ok=True)
        return str(target)

    async def _ops_fetch_to(self, mesh: Mesh, me: Member, target: Member,
                            path: str, dest: str) -> dict:
        """Fetch ``path`` from ``target``'s checkout piece by piece into
        ``dest`` (file_carry.fetch_to): read locally off the loop, or one
        ``/peer/ops/file`` round trip per piece. Only the host's path and
        the read positions travel; ``dest`` does not."""
        from .. import file_carry

        if self._is_local(mesh, target):
            cwd = self._session_cwd(target.session)

            async def fetch(offset, length, size, mtime_ns):
                return await asyncio.to_thread(
                    mesh_ops.read_chunk, cwd, path, offset, length,
                    size=size, mtime_ns=mtime_ns,
                )
        else:
            async def fetch(offset, length, size, mtime_ns):
                # max_bytes 1 keeps an old host's (offset-blind) answer small;
                # file_carry reads its missing offset as "upgrade the host".
                return await self._peer_call(
                    mesh, target.machine, "/peer/ops/file",
                    {"session": target.session, "actor": me.handle,
                     "path": path, "max_bytes": 1, "offset": offset,
                     "length": length, "size": size, "mtime_ns": mtime_ns},
                )
        try:
            return await file_carry.fetch_to(dest, fetch)
        except (file_carry.CarryError, mesh_ops.OpsError) as exc:
            raise MeshError(str(exc)) from None

    async def ops_file(
        self, name: str, actor: str, handle: str, path: str,
        *, max_bytes: Optional[int] = None, save_to: Optional[str] = None,
    ) -> dict:
        """Read ``path`` from inside member ``handle``'s working directory.

        With ``save_to`` the whole file (up to file_carry.TOTAL_MAX) is
        fetched in pieces and written to that path on this machine; the
        answer then carries where it went, its size and sha256, and no
        content (claunch-xd5bn.1). Without it the answer is the inline read,
        cut at ``max_bytes`` (hard cap 1 MiB) as before."""
        mesh = self.get(name)
        me = self._ops_actor(mesh, actor)
        target = self._ops_target(mesh, me, handle)
        if save_to:
            dest = self._save_target(actor, save_to)
            got = await self._ops_fetch_to(mesh, me, target, path, dest)
            return {
                "member": target.handle, "session": target.session,
                "machine": self.machine if self._is_local(mesh, target) else target.machine,
                "path": path, "saved_to": dest, "size": got["bytes"],
                "sha256": got["sha256"], "chunks": got["chunks"],
            }
        if self._is_local(mesh, target):
            cwd = self._session_cwd(target.session)
            try:
                result = await asyncio.to_thread(
                    mesh_ops.read_file, cwd, path, max_bytes=max_bytes
                )
            except mesh_ops.OpsError as exc:
                raise MeshError(str(exc)) from None
            return {
                "member": target.handle, "session": target.session,
                "machine": self.machine, **result,
            }
        payload = await self._peer_call(
            mesh, target.machine, "/peer/ops/file",
            {"session": target.session, "actor": me.handle,
             "path": path, "max_bytes": max_bytes},
        )
        return {
            "member": target.handle, "session": target.session,
            "machine": target.machine, **payload,
        }

    async def ops_git(
        self, name: str, actor: str, handle: str, op: str,
        args: Optional[dict] = None,
    ) -> dict:
        """Run one whitelisted read-only git query in ``handle``'s checkout."""
        mesh = self.get(name)
        me = self._ops_actor(mesh, actor)
        target = self._ops_target(mesh, me, handle)
        if self._is_local(mesh, target):
            cwd = self._session_cwd(target.session)
            try:
                result = await asyncio.to_thread(mesh_ops.git_query, cwd, op, args)
            except mesh_ops.OpsError as exc:
                raise MeshError(str(exc)) from None
            return {
                "member": target.handle, "session": target.session,
                "machine": self.machine, **result,
            }
        payload = await self._peer_call(
            mesh, target.machine, "/peer/ops/git",
            {"session": target.session, "actor": me.handle,
             "op": op, "args": args or {}},
        )
        return {
            "member": target.handle, "session": target.session,
            "machine": target.machine, **payload,
        }

    #: Lease ops, and the optional arguments they read (claunch-0fm1r.1).
    LEASE_OPS = ("acquire", "renew", "release", "list", "check",
                 "force_release", "table")
    LEASE_OPTS = ("wait", "wait_ttl", "on_expire", "bind", "token", "reason",
                  "by_user")

    def _lease_arbiter(self, mesh: Mesh, holder: str) -> str:
        """The handle that settles ``holder``'s stalled key: its parent."""
        try:
            got = self._member_facts(mesh, [holder]).get(holder)
        except Exception:  # noqa: BLE001 -- a double without lineage
            return ""
        return (got.parent or "") if got is not None else ""

    def _lease_apply(
        self, mesh: Mesh, op: str, key: str, holder: str, ttl, note: str,
        opts: Optional[dict] = None,
    ) -> dict:
        """Authority side: one lease operation, persisted; its events go to
        :attr:`lease_sink`. ``holder`` is the calling member's handle."""
        reg = mesh.leases
        opts = {k: v for k, v in (opts or {}).items() if k in self.LEASE_OPTS}
        try:
            if op == "acquire":
                got = reg.acquire(
                    key, holder, ttl=ttl, note=note, wait=bool(opts.get("wait")),
                    wait_ttl=opts.get("wait_ttl"), on_expire=opts.get("on_expire"),
                    bind=opts.get("bind"),
                )
                if got.get("state") == "queued":
                    result = {"ok": True, "queued": True, "waiter": got}
                else:
                    result = {"ok": True, "lease": got}
            elif op == "renew":
                lease = reg.renew(key, holder, ttl=ttl, token=opts.get("token"))
                result = {"ok": True, "lease": lease}
            elif op == "release":
                result = {"ok": True, **reg.release(key, holder, token=opts.get("token"))}
            elif op == "check":
                return {"ok": True, **reg.check(key, opts.get("token"))}
            elif op == "force_release":
                current = reg.get(key)
                if current is not None and not opts.get("by_user"):
                    arbiter = self._lease_arbiter(mesh, current["holder"])
                    if holder != arbiter:
                        raise MeshError(
                            f"only {current['holder']!r}'s parent "
                            f"({arbiter or 'none in this mesh'}) or a person may "
                            f"force-release {key!r}"
                        )
                result = {"ok": True, **reg.force_release(
                    key, "user" if opts.get("by_user") else holder,
                    reason=str(opts.get("reason") or ""),
                )}
            elif op == "list":
                return {"ok": True, "leases": reg.list(holder=key)}
            elif op == "table":
                return {"ok": True, "rows": reg.table()}
            else:
                raise MeshError(
                    f"unknown lease op {op!r} ({', '.join(self.LEASE_OPS)})"
                )
        except mesh_ops.StaleToken as exc:
            return {"ok": False, "stale": True, "lease": exc.lease,
                    "token": exc.token, "error": str(exc)}
        except mesh_ops.LeaseHeld as exc:
            # Not an error to the caller: the answer IS the holder.
            return {"ok": False, "held_by": exc.lease["holder"],
                    "lease": exc.lease, "error": str(exc)}
        except mesh_ops.OpsError as exc:
            raise MeshError(str(exc)) from None
        events = reg.drain_events()
        reg.prune()
        events += reg.drain_events()
        self._persist_leases(mesh)
        self._lease_events(mesh, events)
        return result

    async def lease(
        self, name: str, actor: str, op: str, key: str = "",
        *, ttl=None, note: str = "", **opts,
    ) -> dict:
        """acquire / renew / release / list / check / force_release a
        coordination lease as ``actor``.

        The holder is always the calling member's handle — a session cannot
        take or drop a key in somebody else's name; ``force_release`` is
        refused unless the caller is the holder's parent. ``list`` takes
        ``key`` as an optional holder filter. ``opts`` are
        :attr:`LEASE_OPTS` (``wait``, ``wait_ttl``, ``on_expire``, ``bind``,
        ``token``, ``reason``); a ``bind`` without a machine is a target on
        this daemon. On a mirror the call is forwarded to the authority,
        which is the only daemon that may answer it. The answer carries
        ``state``, ``token``, ``expires_in`` and ``next`` (one sentence on
        what to do now, :func:`.lease_clock.describe`).
        """
        from . import lease_clock

        mesh = self.get(name)
        me = self._ops_actor(mesh, actor)
        opts = {k: v for k, v in opts.items()
                if k in self.LEASE_OPTS and k != "by_user" and v not in (None, "")}
        if isinstance(opts.get("bind"), dict) and not opts["bind"].get("machine"):
            opts["bind"] = {**opts["bind"], "machine": self.machine or mesh.me}
        if mesh.primary:
            payload = await self._peer_call_primary(
                mesh, "/peer/ops/lease",
                {"op": op, "key": key, "holder": me.handle,
                 "ttl": ttl, "note": note, "opts": opts},
            )
        else:
            payload = self._lease_apply(mesh, op, key, me.handle, ttl, note, opts)
        return {"holder": me.handle, "authority": mesh.authority,
                **lease_clock.describe(payload, op, key)}

    async def lease_by_user(self, name: str, op: str, key: str = "", *,
                            reason: str = "") -> dict:
        """A person's lease call from this daemon's API: ``table`` or
        ``force_release`` (a person is always an arbiter). On a mirror it
        goes to the authority through one of this daemon's members."""
        from . import lease_clock

        if op not in ("table", "force_release"):
            raise MeshError(f"a person's lease op is table or force_release, not {op!r}")
        mesh = self.get(name)
        opts = {"by_user": True, "reason": reason}
        if mesh.primary:
            local = next((h for h, m in mesh.members.items()
                          if m.session and self._is_local(mesh, m)), "")
            if not local:
                raise MeshError(
                    f"mesh {mesh.name!r}: no member on this daemon to ask the "
                    f"authority {mesh.authority!r} through"
                )
            payload = await self._peer_call_primary(
                mesh, "/peer/ops/lease",
                {"op": op, "key": key, "holder": local, "ttl": None, "note": "",
                 "opts": opts},
            )
        else:
            payload = self._lease_apply(mesh, op, key, "", None, "", opts)
        return {"mesh": mesh.name, "authority": mesh.authority,
                **lease_clock.describe(payload, op, key)}

    def _peer_ops_session(self, mesh: Mesh, session: str) -> str:
        """cwd of ``session`` if it wears a member of ``mesh`` on this daemon.

        A peer may only read the checkouts of sessions that are in the mesh
        the link belongs to — the link token authenticates the DAEMON, and
        this is what scopes it to the mesh's own members.
        """
        member = self.member_for_session(mesh, session)
        if member is None:
            raise MeshError(
                f"session {session!r} is not a member of mesh {mesh.name!r} here"
            )
        return self._session_cwd(session)

    def peer_ops_file_accept(
        self, name: str, machine: str, token: str, session: str, path: str,
        max_bytes=None, *, offset=None, length=None, size=None, mtime_ns=None,
    ) -> dict:
        """A peer's file read. With ``offset`` it is one piece of a chunked
        fetch (mesh_ops.read_chunk); without it the inline read."""
        mesh = self._inbound(name, machine, token)
        self._check_link_token(mesh, machine, token)
        cwd = self._peer_ops_session(mesh, session)
        try:
            if offset is not None:
                return mesh_ops.read_chunk(
                    cwd, path, offset, 0 if length is None else length,
                    size=size, mtime_ns=mtime_ns,
                )
            return mesh_ops.read_file(cwd, path, max_bytes=max_bytes)
        except mesh_ops.OpsError as exc:
            raise MeshError(str(exc)) from None

    def peer_ops_git_accept(
        self, name: str, machine: str, token: str, session: str, op: str,
        args: Optional[dict] = None,
    ) -> dict:
        mesh = self._inbound(name, machine, token)
        self._check_link_token(mesh, machine, token)
        cwd = self._peer_ops_session(mesh, session)
        try:
            return mesh_ops.git_query(cwd, op, args)
        except mesh_ops.OpsError as exc:
            raise MeshError(str(exc)) from None

    def peer_lease_accept(
        self, name: str, machine: str, token: str, op: str, key: str,
        holder: str, ttl=None, note: str = "", opts: Optional[dict] = None,
    ) -> dict:
        """A peer forwards one of its members' lease operations to us.

        Trust boundary: ``opts`` is taken as the peer sent it, ``by_user``
        included. A daemon that passed ``_check_link_token`` is trusted to
        have checked on its side that a person asked (its
        ``/api/locks/force-release`` refuses agents), so ``by_user`` here
        skips the arbiter check as it does locally. A linked daemon is
        therefore as trusted as this one; step 5 (relay, claunch-0fm1r)
        revisits who may force-release across machines.
        """
        mesh = self._inbound(name, machine, token)
        self._require_authority(mesh, "leasing")
        self._check_link_token(mesh, machine, token)
        member = mesh.members.get(holder)
        if member is None or member.machine != machine:
            raise MeshError(
                f"{holder!r} is not a member from daemon {machine!r}"
            )
        return self._lease_apply(mesh, op, key, holder, ttl, note, opts)

    # ------------------------------------------------------------------ #
    # remote adoption (claunch-oyrb6.2, epic claunch-oyrb6 step 1)
    # ------------------------------------------------------------------ #
    def remote_adopt_target(self, actor: str, target: str,
                            mesh_name: str = "") -> Optional[Tuple[Mesh, Member, Member]]:
        """``(mesh, me, target)`` when ``target`` names a member on ANOTHER
        daemon in a mesh ``actor`` (a session here) belongs to; ``None`` when
        no such member exists (the adoption is a local one, or nothing).

        ``target`` is read as :meth:`resolve_peer` reads it (handle, session
        name, ``<machine>/<session>``). Two meshes each holding a remote
        match is refused rather than guessed: name the mesh.
        """
        names = ([mesh_name] if mesh_name else
                 sorted({row["mesh"] for row in self.meshes_for_session(actor)}))
        found: List[Tuple[Mesh, Member, Member]] = []
        for name in names:
            try:
                mesh = self.get(name)
            except MeshError:
                continue
            me = self.member_for_session(mesh, actor)
            if me is None:
                continue
            try:
                member = self.resolve_peer(mesh, target)
            except MeshError:
                continue
            if self._is_local(mesh, member):
                continue
            found.append((mesh, me, member))
        if len(found) > 1:
            raise MeshError(
                f"{target!r} is a remote member of several meshes you are in "
                f"({', '.join(m.name for m, _, _ in found)}) -- name the mesh"
            )
        return found[0] if found else None

    async def adopt_remote_request(self, mesh: Mesh, me: Member, target: Member,
                                   reason: str = "") -> dict:
        """Ask ``target``'s daemon to file ``me``'s adoption of it.

        The parent side of a remote adoption: nothing is decided here. The
        child's daemon checks the link token and both memberships
        (:meth:`peer_adopt_accept`) and puts the ask on ITS person's card
        (adopt_gate.submit_remote); the outcome comes back over
        ``/peer/adopt/outcome``. The member graph is the ACL, as for every
        peer operation (:meth:`_ops_target`).
        """
        if not mesh.connected(me.handle, target.handle):
            barred = mesh.blacklist_refusal(me.handle, target.handle)
            raise MeshError(
                (f"{barred} — " if barred else
                 f"{me.handle!r} is not connected to {target.handle!r} — ")
                + "the member graph decides who may ask to adopt whom"
            )
        payload = await self._peer_call(
            mesh, target.machine, "/peer/adopt/request",
            {"asker": me.session, "session": target.session,
             "reason": str(reason or "")},
        )
        return {"member": target.handle, "session": target.session,
                "machine": target.machine, "mesh": mesh.name,
                **(payload if isinstance(payload, dict) else {})}

    def peer_adopt_accept(self, name: str, machine: str, token: str,
                          asker: str, session: str) -> dict:
        """A peer daemon relays its session ``asker``'s ask to adopt our
        ``session``. Admitted when the link token is right, ``asker`` is a
        member of the mesh FROM ``machine``, ``session`` is a member here,
        and the member graph connects the two. Returns what
        adopt_gate.submit_remote files: the local mesh name and our own
        machine id."""
        mesh = self._inbound(name, machine, token)
        self._check_link_token(mesh, machine, token)
        asker_m = next(
            (m for m in mesh.members.values()
             if m.session == asker and m.machine == machine), None)
        if asker_m is None:
            raise MeshError(
                f"{asker!r} is not a member from daemon {machine!r} in mesh "
                f"{mesh.name!r}"
            )
        target_m = self.member_for_session(mesh, session)
        if target_m is None:
            raise MeshError(
                f"session {session!r} is not a member of mesh {mesh.name!r} here"
            )
        if not mesh.connected(asker_m.handle, target_m.handle):
            raise MeshError(
                f"{asker_m.handle!r} is not connected to {target_m.handle!r} — "
                "the member graph decides who may ask to adopt whom"
            )
        return {"mesh": mesh.name, "asker": asker, "machine": machine,
                "target": session, "host": self._require_machine()}

    async def adopt_outcome_send(self, record: dict) -> bool:
        """Carry a remote adoption's outcome back to the asking daemon."""
        remote = record.get("remote") or {}
        mesh = self.get(str(remote.get("mesh") or ""))
        keep = ("id", "session", "target", "status", "decided_by", "decided_at",
                "previous", "error", "note", "host")
        await self._peer_call(
            mesh, str(remote.get("machine") or ""), "/peer/adopt/outcome",
            {"session": record.get("session"),
             "record": {k: record.get(k) for k in keep}},
        )
        return True

    def peer_adopt_outcome_accept(self, name: str, machine: str, token: str,
                                  session: str) -> Mesh:
        """A peer daemon tells our ``session`` how its adoption ask ended.
        Admitted when the link token is right and ``session`` is a member of
        the mesh here; returns the mesh."""
        mesh = self._inbound(name, machine, token)
        self._check_link_token(mesh, machine, token)
        if self.member_for_session(mesh, session) is None:
            raise MeshError(
                f"session {session!r} is not a member of mesh {mesh.name!r} here"
            )
        return mesh

    async def probe_remote_boards(self, machine: str) -> dict:
        """What ``machine`` says it serves, asked over the link (read-only).

        The OUTBOUND half of :meth:`peer_beads_probe`: ``POST /peer/beads``
        with no board, so nothing on the far side is written. Returns the
        shape the setter judges — ``reachable`` says whether an answer came
        back at all (only that may refuse a save), ``serves`` is the per-board
        readiness map, ``boards`` is the names that are ready, and ``rows``
        is the host's own per-board answer (``{board, ready, reason,
        detail}``) for the screen that draws it (claunch-tbsay.1).

        ``reachable: False`` carries a ``beads_relay.REASONS`` word so the
        caller can tell "no link" from "the call failed": the same vocabulary
        the call path uses (there is no second one).
        """
        try:
            answer = await self.peer_http_json(machine, "/peer/beads", {})
        except MeshError as exc:
            text = str(exc)
            reason = "duplicate" if "registered on" in text else "no_link"
            if self.peer_transport is None:
                reason = "no_link"
            return {"reachable": False, "reason": reason, "boards": [],
                    "rows": [], "serves": {}, "served": [],
                    "detail": _beads_strip(text)}
        except Exception as exc:      # noqa: BLE001 -- "could not ask"
            return {"reachable": False, "reason": "unreachable", "boards": [],
                    "rows": [], "serves": {}, "served": [],
                    "detail": _beads_strip(str(exc))}
        rows = answer.get("boards") if isinstance(answer, dict) else None
        serves: Optional[dict] = {}
        ready: List[str] = []
        #: Every board the host will HAND OUT, ready or not. The setter judges
        #: "does the host have a route for this name", and a board that is
        #: merely not ready right now still has one — refusing the save on
        #: ``boards`` (ready-only) would make a transient bd outage look like
        #: the wrong board name.
        served: List[str] = []
        #: The host's rows as the settings screen reads them. Copied field by
        #: field so a peer cannot put other keys into this daemon's answer.
        out: List[dict] = []
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                board = str(row.get("board") or "")
                if not board:
                    continue
                serves[board] = bool(row.get("ready"))
                served.append(board)
                out.append({
                    "board": board,
                    "ready": bool(row.get("ready")),
                    "reason": str(row.get("reason") or ""),
                    "detail": _beads_strip(str(row.get("detail") or "")),
                })
                if row.get("ready"):
                    ready.append(board)
        else:
            # An answer with no boards list is not an answer this can judge.
            return {"reachable": False, "reason": "unreachable", "boards": [],
                    "rows": [], "serves": {}, "served": [],
                    "detail": "the peer's probe answer had no 'boards' list"}
        return {"reachable": True, "reason": "", "boards": ready, "rows": out,
                "serves": serves, "served": served, "detail": ""}

    async def peer_beads_probe(
        self, name: str, machine: str, token: str,
    ) -> dict:
        """Which of this host's boards it will actually hand out, right now.

        The READ-ONLY counterpart of :meth:`peer_beads_accept`
        (claunch-6hhbz.2 step 3). The settings screen needs to ask "would this
        host serve board X" BEFORE pointing a board here, and the only other
        question available was ``RemoteBackend.available()``, which answers
        whether a link is wired — not whether a board would answer.

        ``available()`` being insufficient is the whole reason this does a
        round trip: each board's ``ready`` operation is actually made, and the
        answer is the ``beads_relay.REASONS`` layer that failed, so the caller
        gets "not_ready" rather than a bare ``False``. Nothing is written: the
        operation list is a read whitelist (``OPERATIONS``) and ``ready`` is
        the same probe ``BoardRoute.ready`` uses.

        The shape is ``{relay: "beads", boards: [{board, ready, reason}]}``,
        and only the boards the GATE names appear — a board the host would
        refuse with 403 is not reported as available.
        """
        from . import beads_relay

        mesh = self._inbound(name, machine, token)
        self._check_link_token(mesh, machine, token)
        rows = []
        for route in beads_relay.routes():
            entry = {"board": route.board, "ready": False, "reason": ""}
            try:
                await beads_relay.call(route, "ready", {"limit": 1})
                entry["ready"] = True
            except beads_relay.RelayError as exc:
                entry["reason"] = exc.reason
                entry["detail"] = beads_relay.strip_wire(str(exc))
            rows.append(entry)
        return {"relay": "beads", "boards": rows}

    async def peer_beads_accept(
        self, name: str, machine: str, token: str, board: str, op: str,
        payload: Optional[dict] = None,
    ) -> dict:
        """A peer reads ONE of this daemon's boards, named by board name.

        Authentication is the same two checks every ``/peer/ops/*`` call
        makes: ``_inbound`` picks the mesh by the link the token names, and
        ``_check_link_token`` refuses a token that is not this edge's. It is
        deliberately NOT the ``/peer/sessions`` pattern (``api.py``'s
        ``h_peer_sessions`` has no body check, no link token and no
        membership check, so any backend registered on a shared relay could
        call it); the relay below holds ``bd serve``'s own bearer token, so
        this check is what stops that token from being the only gate.

        The SCOPE is the board name, not a session. ``_peer_ops_session`` is
        not reused here: it is a session-cwd sandbox, and a board lives
        outside the session directories (``data/workspaces/<name>/.beads``)
        and outlives every session's mesh membership. ``beads_db.configured``
        is the axis that already exists for it, and an unknown name is a 400
        rather than a fallback to the daemon's own board.
        """
        from . import beads_relay

        mesh = self._inbound(name, machine, token)
        self._check_link_token(mesh, machine, token)
        try:
            # ``op`` is passed to the gate as well as to the call: a write is
            # checked against ``allow_writes`` and a read against
            # ``allow_boards`` (claunch-0rz8h). Without it the write gate
            # would never be consulted and every write would be judged by the
            # read list.
            route = beads_relay.route_for(board, operation=op)
        except beads_relay.BoardRouteUnknown as exc:
            raise MeshError(str(exc)) from None
        except beads_relay.BoardRouteRemote as exc:
            # The board IS this daemon's name and it declared another machine
            # as its host (claunch-jydvt ①). Carried with the wire token so
            # the caller reads ``remote_board`` and sends the operator to the
            # right host, instead of ``unknown_board`` sending them to check
            # their spelling.
            raise MeshError(beads_relay.wire_reason(exc)) from None
        except beads_relay.BoardRouteNotAllowed as exc:
            # The board is real but no relay row hands it out
            # (``daemon.relays[].allow_boards``, off by default). Carried with
            # the same wire token as any other refusal so the caller sees
            # ``refused`` rather than re-guessing it from prose.
            raise MeshError(beads_relay.wire_reason(exc)) from None
        try:
            # ``machine`` is the daemon this call was admitted from
            # (``_check_link_token`` just checked the edge's token against
            # it), so it is the name a write is attributed to. The caller
            # cannot choose it: ``_with_actor`` overwrites whatever the
            # payload carried.
            return await beads_relay.call(route, op, payload, machine)
        except beads_relay.RelayError as exc:
            # ``str(exc)`` alone would drop the reason and leave the caller to
            # re-guess the layer from prose -- measured: 401, 503 and 404 all
            # came back as "no board route". The token keeps it machine-
            # readable across two text-only hops (see beads_relay.wire_reason).
            raise MeshError(beads_relay.wire_reason(exc)) from None

    # -- remote-shadow sessions (daemon/shadow.py) ---------------------- #
    # Another daemon's operator may LOOK at this daemon's mesh members: a
    # card, a terminal that only outputs, and the session line. The link
    # token authenticates the viewing daemon; membership in the mesh that
    # link belongs to scopes it -- exactly the rule peer ops read by.
    def peer_shadow_members(self, name: str, machine: str, token: str) -> List[Member]:
        """This daemon's own members of mesh ``name``, for linked ``machine``."""
        mesh = self._inbound(name, machine, token)
        self._check_link_token(mesh, machine, token)
        return [
            mesh.members[h] for h in sorted(mesh.members)
            if self._is_local(mesh, mesh.members[h])
        ]

    def peer_shadow_member(
        self, name: str, machine: str, token: str, session: str,
    ) -> Member:
        """The member ``session`` wears in mesh ``name`` here, or refused."""
        mesh = self._inbound(name, machine, token)
        self._check_link_token(mesh, machine, token)
        member = self.member_for_session(mesh, session)
        if member is None:
            raise MeshError(
                f"session {session!r} is not a member of mesh {mesh.name!r} here"
            )
        return member

    def peer_remote_member(
        self, name: str, machine: str, token: str, session: str,
    ) -> Member:
        """The member ``session`` of the CALLING daemon ``machine`` wears in
        mesh ``name`` -- the check a remote thread guest's daemon passes when
        it reads or answers a thread here on that session's behalf
        (claunch-zh0l8). The link token authenticates ``machine``; the row
        must say the session runs there, so a peer cannot speak for a session
        of a third daemon (or for one of ours)."""
        mesh = self._inbound(name, machine, token)
        self._check_link_token(mesh, machine, token)
        for member in mesh.members.values():
            if member.session == session and self.host_machine(mesh, member) == machine:
                return member
        raise MeshError(
            f"session {session!r} of daemon {machine!r} is not a member of "
            f"mesh {mesh.name!r} here"
        )

    def guest_routes(self, machine: str, session: str) -> List[Mesh]:
        """Every mesh through which THIS daemon's ``session`` may reach the
        daemon ``machine`` -- each one where the session is a local member and
        a link to ``machine`` is held -- best first. Used to read and answer a
        thread of ``machine`` the session is a remote guest of (claunch-zh0l8).

        A mesh that also holds a member hosted on ``machine`` goes first: the
        host admits the call only by a mesh it has loaded with this session in
        it, and such a mesh is the one the thread's owner shares with the
        guest. The rest keep name order (claunch-3gcvz: the first mesh by name
        was one the host could not load, and every call was refused)."""
        unlinked = False
        shared: List[Mesh] = []
        rest: List[Mesh] = []
        for mesh in self.list():
            if self.member_for_session(mesh, session) is None:
                continue
            if machine not in mesh.links:
                unlinked = True
                continue
            hosts = any(
                self.host_machine(mesh, m) == machine for m in mesh.members.values()
            )
            (shared if hosts else rest).append(mesh)
        if shared or rest:
            return shared + rest
        if unlinked:
            raise MeshError(
                f"no link to daemon {machine!r} in any mesh {session!r} is in"
            )
        raise MeshError(f"session {session!r} is not a member of any mesh here")

    def guest_route(self, machine: str, session: str) -> Mesh:
        """The first of :meth:`guest_routes`."""
        return self.guest_routes(machine, session)[0]

    #: Rejections a host gives while it authenticates the link or finds the
    #: guest in the mesh the call named -- the answers another mesh may not
    #: give. Anything past that (the thread, the text) is the same through
    #: every mesh, so it is returned at once.
    GUEST_ROUTE_REFUSALS = (
        "bad mesh peer token",
        "is not a member of mesh",
        "no mesh named",
    )

    async def guest_call(self, machine: str, session: str, path: str,
                         body: dict) -> dict:
        """One ``/peer/shadow/guest/*`` request to ``machine`` on behalf of
        this daemon's ``session``.

        Tries the meshes of :meth:`guest_routes` in order and moves on when the
        host refuses the link or the membership in one (claunch-3gcvz). When
        every mesh is refused, the error names each mesh and its refusal."""
        refused: List[str] = []
        last: Optional[MeshError] = None
        for mesh in self.guest_routes(machine, session):
            try:
                return await self._peer_call(
                    mesh, machine, path, {"session": session, **body}
                )
            except PeerUnreachable:
                raise
            except MeshError as exc:
                text = str(exc)
                if not any(k in text for k in self.GUEST_ROUTE_REFUSALS):
                    raise
                last = exc
                refused.append(f"mesh {mesh.name!r}: {text}")
        if len(refused) == 1 and last is not None:
            raise last
        raise MeshError(
            f"daemon {machine!r} refused every mesh {session!r} reaches it by -- "
            + "; ".join(refused)
        )

    def host_machine(self, mesh: Mesh, member: Member) -> str:
        """The daemon ``member``'s session runs on — "" when it is this one.

        Unlike :meth:`machine_name` this never answers blank for a remote
        member: an unstamped row on a mirror is the authority's own.
        """
        if self._is_local(mesh, member):
            return ""
        return member.machine or mesh.authority

    def shadow_version(self) -> tuple:
        """The number :class:`daemon.shadow.Directory` caches its rows under.

        ``(roster epoch, structural rev)``: the epoch counts members and
        meshes moving in and out (and ``Member.session``), the rev counts
        everything else a row is built from — a member's roles, the live
        link keys, the mesh's project, its address and its peer rank
        (:class:`_ShadowRev`). Two calls with no such write between them
        answer the same tuple, so a repeated poll can serve its last rows
        without copying a single roster (claunch-dcdhi.1).
        """
        return (_Roster.epoch, _ShadowRev.rev)

    def shadow_snapshot(self) -> tuple:
        """The rosters as plain tuples, read on the loop; see ``shadow_rows``.

        This is the half of :meth:`shadow_targets` that has to happen on the
        event loop: a roster dict may be rewritten by a peer sync at any
        moment, so the loop copies what it needs into plain data and nothing
        off it touches a member dict afterwards (claunch-dcdhi). The copy is
        one attribute read and one tuple per member; the grouping and the
        natural-name sort -- the expensive half -- run on a worker thread in
        :func:`shadow_rows`.

        Returns ``(machine, meshes)``: this daemon's relay name, and one
        ``(wire, origin, project, me, authority, links, members)`` per mesh,
        where ``members`` is ``(handle, session, machine, role, subroles)``
        per roster row. Everything :func:`shadow_rows` needs to settle "is
        this member ours" and how the mesh is spelled is in the tuple:
        ``mesh.name`` (``wire`` plus ``origin``) and ``mesh.primary`` (rank
        against ``authority``) are derived from it rather than read here.
        """
        machine = self.machine
        meshes = []
        for mesh in self.list():
            meshes.append((
                mesh.wire_name,
                mesh.origin,
                mesh.project or projects.DEFAULT,
                mesh.me,
                mesh.authority,
                # A link the operator cut is nobody to ask, so it is not a
                # "linked" row (claunch-dcdhi.1): the snapshot settles that
                # here, on the loop, exactly like the credential read.
                frozenset(
                    other for other, link in mesh.links.items()
                    if link.get("enabled", True)
                ),
                tuple(
                    (m.handle, m.session, m.machine, m.role, tuple(m.subroles))
                    for m in mesh.members.values()
                ),
            ))
        return machine, meshes

    def shadow_targets(self) -> List[dict]:
        """Every other daemon's member of every mesh held here, grouped per
        (machine, session) — one session in two meshes is one shadow.

        Each row: ``{machine, session, meshes: [{mesh, wire, project,
        handle, role, roles, linked}]}``. ``linked`` says whether this daemon
        holds a link to that machine in that mesh — without one there is
        nobody to ask. ``project`` is the project the mesh is filed under
        here (the default spelled out, as the mesh list spells it): a remote
        session has no project on this daemon, so the meshes it sits in are
        what decide which project's rail shows it.

        The rows come back sorted by machine and then by session name with
        its digit runs read as numbers (``_natural_name``): the rail draws
        them in this order (``shadowLineage`` keeps it and lays a spawned
        session under the one that spawned it), and a string sort would file
        ``s100`` between ``s10`` and ``s11``.

        Synchronous callers (tests, CLI paths) get the whole thing in one
        call. The HTTP path (:func:`daemon.shadow.Directory.list`) takes the
        two halves apart and runs only :meth:`shadow_snapshot` here.
        """
        return shadow_rows(self.shadow_snapshot())

    def shadow_route(self, machine: str, session: str) -> Tuple[Mesh, Member]:
        """The mesh (and member row) to reach ``machine``'s ``session`` through.

        Refused unless that session is a member of a mesh held here and this
        daemon holds a link to its machine in that mesh: a shadow is only
        ever of a mesh member, never of an arbitrary session on a peer.
        """
        unlinked = False
        for mesh in self.list():
            for member in mesh.members.values():
                if member.session != session:
                    continue
                if self.host_machine(mesh, member) != machine:
                    continue
                if machine in mesh.links:
                    return mesh, member
                unlinked = True
        if unlinked:
            raise MeshError(
                f"no link to daemon {machine!r} in any mesh {session!r} is in"
            )
        raise MeshError(
            f"{machine}/{session} is not a member of any mesh on this daemon"
        )

    async def shadow_call(self, machine: str, session: str, path: str,
                          body: dict) -> dict:
        """One ``/peer/shadow/*`` request about ``machine``'s ``session``."""
        mesh, _member = self.shadow_route(machine, session)
        return await self._peer_call(mesh, machine, path, {"session": session, **body})

    async def shadow_cards(self, mesh_name: str, machine: str) -> dict:
        """``/peer/shadow/cards`` for mesh ``mesh_name``'s members on ``machine``."""
        mesh = self.get(mesh_name)
        if machine not in mesh.links:
            raise MeshError(f"no link to daemon {machine!r} in mesh {mesh.name!r}")
        return await self._peer_call(mesh, machine, "/peer/shadow/cards", {})

    async def shadow_stream(self, machine: str, session: str):
        """Open ``/peer/shadow/stream`` for ``machine``'s ``session``: the
        live bridge, unparsed (``shadow.open_stream`` reads it)."""
        mesh, _member = self.shadow_route(machine, session)
        if self.peer_streamer is None:
            raise PeerUnreachable(
                f"relay uplink is not running — cannot reach {machine!r}"
            )
        link = mesh.links.get(machine) or {}
        return await self.peer_streamer(
            machine,
            "/peer/shadow/stream",
            {
                "mesh": mesh.wire_name,
                "machine": self._require_machine(),
                "token": str(link.get("token_out") or ""),
                "session": session,
            },
        )

    # -- peer-side handlers --------------------------------------------- #
    def _ingest_message(self, m: dict, origin: str) -> Optional[dict]:
        """Normalise a message that arrived over the wire, or None if unusable.

        Shared by the sequenced sync and the fast path so both produce
        byte-identical log entries for the same message.
        """
        if not isinstance(m, dict) or not isinstance(m.get("body"), str):
            return None
        mid = str(m.get("id") or "")
        if not mid:
            return None
        msg = {
            "id": mid,
            "ts": str(m.get("ts") or utcnow()),
            "from": str(m.get("from") or origin),
            "to": m.get("to") if isinstance(m.get("to"), (str, list)) else "*",
            "type": str(m.get("type") or "say").strip().lower() or "say",
            "body": _CTRL_RE.sub("", m["body"]),
        }
        for key in ("seq", "epoch"):
            if m.get(key) is not None:
                try:
                    msg[key] = int(m[key])
                except (TypeError, ValueError):
                    pass
        if m.get("reply_to"):
            msg["reply_to"] = str(m["reply_to"])
        if isinstance(m.get(REF_KEY), dict) and m[REF_KEY]:
            # Relayed as it arrived. A pointer this daemon cannot follow (it
            # names a run on another machine) is still worth keeping: dropping
            # it would leave the two histories describing different messages.
            msg[REF_KEY] = m[REF_KEY]
        # Batch fields ride along so this daemon can slice deliveries for
        # its own local members.
        if isinstance(m.get("sections"), dict):
            sections = {
                str(h): {
                    "text": _CTRL_RE.sub("", str(sec.get("text") or "")),
                    **(
                        {"type": str(sec["type"]).strip().lower()}
                        if sec.get("type") else {}
                    ),
                }
                for h, sec in m["sections"].items()
                if isinstance(sec, dict) and sec.get("text")
            }
            if sections:
                msg["sections"] = sections
                msg["shared"] = _CTRL_RE.sub("", str(m.get("shared") or ""))
        return msg

    def _fold_provisional(self, mesh: Mesh, mid: str) -> None:
        """Retire the fast-path copy of ``mid`` now that the log has it.

        Members that already had it injected keep the id in ``delivered_ids``
        so the sequenced copy does not reach their terminal a second time.
        """
        index = next(
            (i for i, m in enumerate(mesh.provisional) if m.get("id") == mid),
            None,
        )
        if index is None:
            return
        mesh.provisional.pop(index)

    def peer_deliver_accept(
        self, name: str, machine: str, token: str, message: dict
    ) -> dict:
        """Fast path: a peer hands us a send its authority has not sequenced.

        Only reachability is claimed here, never order — the message goes
        into ``provisional`` and reaches local terminals right away, and the
        authoritative copy folds over it whenever the authority comes back.
        """
        mesh = self._inbound(name, machine, token)
        self._check_link_token(mesh, machine, token)
        if not mesh.linked(machine):
            raise MeshError(f"link to {machine!r} is cut")
        msg = self._ingest_message(message, machine)
        if msg is None:
            raise MeshError("bad message payload")
        mid = msg["id"]
        if mid in mesh.seen_ids or any(
            m.get("id") == mid for m in mesh.provisional
        ):
            return {"id": mid, "duplicate": True}
        sender = mesh.members.get(str(msg.get("from") or ""))
        if sender is not None and sender.machine != machine:
            raise MeshError(
                f"sender {msg.get('from')!r} is not a member of {machine!r}"
            )
        recipients = [
            h for h, m in mesh.members.items()
            if self._is_local(mesh, m) and mesh.addressed_to(msg, h)
        ]
        if not recipients:
            # Nothing for us to inject; the sequenced copy will still arrive
            # through the authority, so this is not an error.
            return {"id": mid, "delivered": []}
        mesh.provisional.append(msg)
        now = time.monotonic()
        for handle in recipients:
            mesh._first_pending.setdefault(handle, now)
        mesh.last_append = now
        mesh.wake.set()
        log.info(
            "mesh %r: fast-path message %s from %r for %s",
            mesh.name, mid, machine, ", ".join(recipients),
        )
        return {"id": mid, "delivered": recipients}

    def peer_sync_accept(
        self,
        name: str,
        machine: str,
        token: str,
        base: int,
        messages: List[dict],
        members: List[Union[dict, Member]],
        policy,
        nudges: List[dict],
        peers: Optional[List[str]] = None,
        epoch: Optional[int] = None,
        links: Optional[List[dict]] = None,
        edges: Optional[dict] = None,
        member_edges: Optional[dict] = None,
        roles: Optional[dict] = None,
        lineage: Optional[dict] = None,
        link_strategy: Optional[dict] = None,
    ) -> dict:
        """The authority pushes state at us: log tail, roster, rank order,
        brokered edges, policy, nudges, lineage, and — only when we are
        behind on it — the role set.

        ``base`` must equal our log length — a mismatch means the authority's
        cursor for us is stale, so we answer with ``resync`` and our true
        position instead of applying anything out of order.
        """
        mesh = self._inbound(name, machine, token)
        self._check_primary_token(mesh, machine, token)
        if int(base) != len(mesh.messages):
            return {"resync": len(mesh.messages)}
        lone, before = self._lone_locals(mesh), set(mesh.members)
        now = time.monotonic()
        appended = 0
        for m in messages:
            msg = self._ingest_message(m, machine)
            if msg is None or msg["id"] in mesh.seen_ids:
                continue
            # Fold a fast-path arrival into its authoritative position rather
            # than appending a second copy; whoever already read it keeps a
            # note in delivered_ids so it is not injected twice.
            self._fold_provisional(mesh, msg["id"])
            mesh.messages.append(msg)
            mesh.seen_ids.add(msg["id"])
            self._append_log(mesh, msg)
            appended += 1
            for handle, member in mesh.members.items():
                if self._is_local(mesh, member) and mesh.addressed_to(msg, handle):
                    mesh._first_pending.setdefault(handle, now)
        if peers:
            # Rank order is the authority's to decide; adopting it is what
            # keeps every daemon's view of the graph identical.
            mesh.peers = [str(p) for p in peers if p]
            if mesh.me and mesh.me not in mesh.peers:
                mesh.peers.append(mesh.me)
            if not mesh.primary:
                # This sync promoted us (a handover): take over the duties
                # that only the authority performs. Fanout cursors start at
                # zero and the resync handshake pulls them to the truth.
                self._ensure_pair_links(mesh)
                self._raise_seq_floor(mesh)
                for other in mesh.peers:
                    if other != mesh.me:
                        mesh.link_cursors.setdefault(other, 0)
                log.info(
                    "mesh %r: took over the authority from %r (epoch %s)",
                    mesh.name, machine, epoch,
                )
        if epoch is not None:
            try:
                mesh.authority_epoch = int(epoch)
            except (TypeError, ValueError):
                pass
        if links is not None:
            self._apply_link_grants(mesh, links, sender=machine)
        if isinstance(edges, dict):
            mesh.edges = {str(k): bool(v) for k, v in edges.items()}
        # ``member_edges`` is what an authority older than link strategies
        # sends; it is accepted and ignored (see _adopt_link_strategy).
        self._adopt_link_strategy(
            mesh, {"link_strategy": link_strategy, "member_edges": member_edges},
            peer=machine,
        )
        if isinstance(lineage, dict):
            # Adopted wholesale like the roster: the authority is the hub that
            # collects every host's answer. Our own members are re-derived on
            # read, so the copy of ours that comes back here is harmless. A
            # self-parent is dropped rather than trusted — it would be a cycle
            # of one in whatever walks this next.
            mesh.remote_lineage = {
                str(h): str(p) for h, p in lineage.items()
                if p and str(h) != str(p)
            }
            self._note_remote_lineage(mesh)
        if isinstance(roles, dict):
            # Present only when the authority thinks we are behind. `doc` may
            # legitimately be None — that is the mesh returning to the
            # packaged vocabulary, which is a change like any other.
            mesh.set_roles_doc(
                mesh_roles.load_override(roles.get("doc")),
                version=roles.get("version"),
            )
        if members:
            # The roster is authoritative: adopt it wholesale, keeping local
            # delivery cursors for members that still exist. A ``Member`` is
            # already built -- the HTTP handler builds them on a worker
            # thread so the loop does not (claunch-noib2); a direct caller
            # hands over the bare dicts.
            adopted: Dict[str, Member] = {}
            for docm in members:
                if isinstance(docm, Member):
                    adopted[docm.handle] = docm
                elif isinstance(docm, dict) and docm.get("handle"):
                    member = Member.from_dict(docm)
                    adopted[member.handle] = member
            removed = [h for h in mesh.cursors if h not in adopted]
            # ``dismissed``/``discarded`` ride only the snapshot, so their
            # loss for a departing member still needs one (see below).
            had_lists = any(
                mesh.dismissed.get(h) or mesh.discarded.get(h) for h in removed
            )
            for handle in removed:
                mesh.cursors.pop(handle, None)
                mesh._first_pending.pop(handle, None)
                mesh.dismissed.pop(handle, None)
                mesh.discarded.pop(handle, None)
            mesh.members = adopted
            self._persist_def(mesh)
            # The sync carries the roster every time, but the cursor snapshot
            # only changes when a member left. Rewriting it whole here was a
            # 439 KB write on the loop per sync -- sampled for 1.11 s at
            # 14:23:15 on 2026-12-02 (claunch-noib2). Name the keys that
            # moved instead; the append journal is the hot path's contract
            # (claunch-ddewf.1).
            if had_lists:
                self._persist_cursors(mesh)
            elif removed:
                self._persist_cursors(mesh, changed={"members": removed})
        # The authority wired a join or an edge and told only its own
        # members; ours learn it here, from the table it just sent.
        self._tell_reached(mesh, lone, before)
        if policy is not None:
            mesh.policy = mesh_policy.load_policy(policy)
        for nudge in nudges:
            if isinstance(nudge, dict):
                self._apply_nudge_soon(mesh, nudge)
        if appended:
            mesh.last_append = time.monotonic()
            mesh.wake.set()
        mesh.peer_status[machine] = {
            "ok": True, "error": None, "retry_at": 0.0, "backoff": 0.0,
            "last_sync": now,
        }
        return {
            "cursor": len(mesh.messages),
            "activity": self._activity_report(mesh),
            # Lineage rides the ack for the same reason activity does: it is
            # observable only here. Roots are sent as "" rather than omitted,
            # so a member that stopped having a parent clears the authority's
            # copy instead of leaving it frozen at the last thing we said.
            "lineage": {
                h: p or "" for h, p in self._local_lineage(mesh).items()
            },
        }

    def _apply_nudge_soon(self, mesh: Mesh, nudge: dict) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        asyncio.ensure_future(self._apply_nudge(mesh, nudge))

    async def _apply_nudge(self, mesh: Mesh, nudge: dict) -> None:
        """Inject a primary-decided nudge into a local member's PTY.

        Idleness is re-checked at fire time (the primary decided from a
        report that may be stale); a busy member simply drops the nudge —
        the primary's timers re-fire it later.

        Unless it was ``force``d, which marks a nudge an operator pressed a
        button for rather than one a timer decided on. Nothing re-fires that
        one, so dropping it would lose it silently — and the local path never
        checked idleness in the first place, so re-checking here would make
        the same button mean two different things depending on which machine
        happens to host the member. An exited session still refuses: there is
        nothing there to read it.
        """
        handle = str(nudge.get("handle") or "")
        member = mesh.members.get(handle)
        if member is None or not self._is_local(mesh, member):
            return
        try:
            session = self.manager.get(member.session)
        except ManagerError:
            return
        if session.exited:
            return
        if session.status() != STATUS_IDLE and not nudge.get("force"):
            return
        block = mesh_policy.format_nudge(
            mesh.name,
            str(nudge.get("kind") or "nudge"),
            handle,
            str(nudge.get("body") or ""),
        )
        with delivery_wake("mesh"):
            delivered = await session.deliver(block)
        if not delivered:
            return
        log.info("mesh %r: applied %s nudge -> %r",
                 mesh.name, nudge.get("kind"), handle)

    def _activity_report(self, mesh: Mesh) -> dict:
        """Observed state of our local members, piggybacked on sync acks so
        the primary's policy engine can reason about remote members."""
        report: dict = {}
        now = time.monotonic()
        for handle, member in mesh.members.items():
            if not self._is_local(mesh, member):
                continue
            try:
                session = self.manager.get(member.session)
            except ManagerError:
                continue
            if session.exited:
                continue
            st = mesh.activity.get(handle) or {}
            last_sent = st.get("last_sent", 0.0)
            last_asked = st.get("last_asked", 0.0)
            unanswered = (
                last_asked > 0
                and last_sent < last_asked
                and bool(mesh.owed(handle))
            )
            pending = len(mesh.pending(handle))
            anchor = st.get("anchor", now)
            active_at = max(last_sent, st.get("last_delivered", 0.0), anchor)
            first_pending = mesh._first_pending.get(handle)
            report[handle] = {
                "idle": session.status() == STATUS_IDLE,
                "delivery_hold": bool(
                    callable(getattr(session, "delivery_held", None))
                    and session.delivery_held()
                ),
                "caught_up": (not unanswered and pending == 0),
                "unanswered": unanswered,
                "pending": pending,
                # How MANY messages are unanswered, not just whether any are:
                # the policy engine only needs the boolean, but the owner's
                # dashboard cannot count a remote member's mail itself (their
                # cursors live here, not there). Ignored by older primaries.
                "owed": len(mesh.owed(handle)),
                "active_ago": max(0.0, now - active_at),
                "first_pending_ago": (
                    max(0.0, now - first_pending)
                    if first_pending is not None else None
                ),
            }
        return report

    # -- flushers -------------------------------------------------------- #
    def _flush_guests_soon(self, mesh: Mesh) -> None:
        """Best-effort immediate fanout to every guest (worker also retries)."""
        if mesh.primary or not mesh.links or self.peer_transport is None:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return

        # One flush in flight per mesh. Each sync builds its payload from the
        # state at that moment, so a change made while a flush runs needs one
        # more pass after it, not a task of its own: 682 edge edits in a row
        # once queued 682 flushes, each holding a full payload, and the daemon
        # stopped answering (claunch-noib2).
        if mesh.name in self._flushing:
            self._flush_again.add(mesh.name)
            return

        async def _flush_all() -> None:
            try:
                while True:
                    self._flush_again.discard(mesh.name)
                    for machine in list(mesh.links):
                        try:
                            await self._flush_guest(mesh, machine)
                        except Exception:  # noqa: BLE001
                            log.exception(
                                "mesh %r: guest flush to %r failed",
                                mesh.name, machine,
                            )
                    if mesh.name not in self._flush_again:
                        return
            finally:
                self._flushing.discard(mesh.name)
                self._flush_again.discard(mesh.name)

        self._flushing.add(mesh.name)
        asyncio.ensure_future(_flush_all())

    def _fast_targets(self, mesh: Mesh, recipients: List[str]) -> List[str]:
        """Peer machines we can hand ``recipients``' mail to directly.

        The authority is excluded — a message that took this path is already
        queued for it — as are ourselves and any cut edge.
        """
        out = set()
        for handle in recipients:
            member = mesh.members.get(handle)
            if member is None or self._is_local(mesh, member):
                continue
            machine = member.machine or mesh.authority
            if machine in ("", mesh.me, mesh.authority):
                continue
            if mesh.linked(machine):
                out.add(machine)
        return sorted(out)

    async def _fast_deliver(self, mesh: Mesh, entry: dict) -> None:
        """Push one queued send straight at the peers hosting its recipients.

        Best-effort and idempotent: ``fast_sent`` records who has taken it so
        the worker's retries do not re-push, and the receiving daemon dedupes
        by message id anyway.
        """
        recipients = self._resolve_recipients(
            mesh, str(entry.get("from") or ""), entry.get("to") or "*", strict=False
        )
        done = set(entry.get("fast_sent") or [])
        for machine in self._fast_targets(mesh, recipients):
            if machine in done:
                continue
            try:
                await self._peer_call(
                    mesh, machine, "/peer/mesh/deliver", {"message": entry}
                )
            except PeerUnreachable as exc:
                self._mark_peer_down(mesh, machine, exc)
                continue
            except MeshError as exc:
                # A rejection is final for this edge (cut, stale token): the
                # sequenced copy remains the guaranteed path.
                log.info(
                    "mesh %r: peer %r refused the fast path: %s",
                    mesh.name, machine, exc,
                )
                done.add(machine)
                continue
            done.add(machine)
        if done:
            entry["fast_sent"] = sorted(done)
            self._persist_outbox(mesh)

    async def _flush_fast(self, mesh: Mesh) -> None:
        """Worker duty: retry the fast path for everything still queued."""
        if not mesh.primary or not mesh.outbox or self.peer_transport is None:
            return
        for entry in list(mesh.outbox):
            try:
                await self._fast_deliver(mesh, entry)
            except MeshError:
                continue  # roster moved under us; the outbox drain will tell

    def _flush_upstream_soon(self, mesh: Mesh) -> None:
        if not mesh.primary or self.peer_transport is None:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        asyncio.ensure_future(self._flush_upstream(mesh))

    def _mark_peer_down(self, mesh: Mesh, machine: str, exc: Exception) -> None:
        status = mesh.peer_status.setdefault(
            machine, {"ok": None, "error": None, "retry_at": 0.0, "backoff": 0.0}
        )
        now = time.monotonic()
        backoff = min(
            (status.get("backoff") or _PEER_BACKOFF_BASE / 2) * 2,
            _PEER_BACKOFF_MAX,
        )
        status.update(
            {"ok": False, "error": str(exc), "retry_at": now + backoff,
             "backoff": backoff}
        )
        # When the outage began, for the backlog write-off. Kept across
        # retries and cleared by the next successful call; a daemon restart
        # starts the clock again (the status is runtime state).
        status.setdefault("down_since", now)

    # -- peer backlog ---------------------------------------------------- #

    def _link_pos(self, mesh: Mesh, machine: str) -> int:
        """Our index of the next message ``machine`` has not been sent."""
        return self._our_index(mesh, machine, mesh.link_cursors.get(machine, 0))

    @staticmethod
    def _our_index(mesh: Mesh, machine: str, peer_len: int) -> int:
        """Our log index that follows a peer log of ``peer_len`` messages:
        ``peer_len`` plus every written-off stretch anchored at or below it."""
        return peer_len + sum(
            k for a, k in mesh.link_skips.get(machine, ()) if a <= peer_len
        )

    @staticmethod
    def _skipped_total(mesh: Mesh, machine: str) -> int:
        return sum(k for _a, k in mesh.link_skips.get(machine, ()))

    @staticmethod
    def _next_anchor(mesh: Mesh, machine: str, peer_len: int) -> Optional[int]:
        """The first skip anchor above ``peer_len`` — a sync batch must stop
        there, because our next message after it is past the skipped stretch."""
        later = [a for a, _k in mesh.link_skips.get(machine, ()) if a > peer_len]
        return min(later) if later else None

    def _hosted_by(self, mesh: Mesh, machine: str) -> List[str]:
        """Handles of the members ``machine`` hosts (blank = the authority)."""
        return sorted(
            h for h, m in mesh.members.items()
            if (m.machine or mesh.authority) == machine
        )

    def peer_undelivered(self, mesh: Mesh, machine: str) -> List[dict]:
        """The messages in ``machine``'s backlog addressed to a member it
        hosts — what is actually waiting there. The rest of the backlog is
        log replication, which no member of that daemon is waiting on.

        Cached per (position, log length, roster version): the peers row is
        read on every GET of the mesh, and a dead peer's backlog runs to tens
        of thousands of messages (claunch-1wmth: that route is already slow).
        """
        pos = self._link_pos(mesh, machine)
        key = (pos, len(mesh.messages), mesh.roster_version)
        cache = mesh._undelivered_cache
        hit = cache.get(machine)
        if hit is not None and hit[0] == key:
            return hit[1]
        hosted = self._hosted_by(mesh, machine)
        out = [
            msg for msg in mesh.messages[pos:]
            if any(mesh.addressed_to(msg, h) for h in hosted)
        ] if hosted else []
        cache[machine] = (key, out)
        return out

    async def _write_off_backlog(self, mesh: Mesh, machine: str, error: str) -> None:
        """Give up on ``machine``'s backlog: mark what it owed its members
        failed, tell each sender once, and move its position to the log end.

        The peer's own log is not touched and needs no new protocol: the
        skipped stretch is recorded here (``link_skips``), so the next sync
        still carries ``base`` = the peer's log length and simply starts from
        a later message of ours.
        """
        failed = self.peer_undelivered(mesh, machine)
        pos = self._link_pos(mesh, machine)
        skipped = len(mesh.messages) - pos
        if skipped <= 0:
            return
        # One stretch from the peer's current length to our log end. A stretch
        # anchored above that length lies inside the new one (the peer lost
        # log, then went dark again), so it is folded in rather than counted
        # twice; one anchored exactly there is extended.
        cursor = mesh.link_cursors.get(machine, 0)
        kept = [[a, k] for a, k in mesh.link_skips.get(machine, ()) if a < cursor]
        before = sum(k for _a, k in kept)
        kept.append([cursor, len(mesh.messages) - cursor - before])
        mesh.link_skips[machine] = kept
        mesh.peer_failed[machine] = {
            "at": utcnow(),
            "failed": len(failed),
            "skipped": skipped,
            "error": error,
        }
        # The snapshot rewrite is what a write-off costs the disk; it runs on
        # a worker so the whole daemon does not wait for it (claunch-0ephi.17).
        await self._persist_cursors_offloop(mesh)
        log.warning(
            "mesh %r: peer %r unreachable for %.0f min (%s): wrote off %d "
            "message(s), %d of them addressed to its members",
            mesh.name, machine, PEER_GIVEUP_SECS / 60, error, skipped,
            len(failed),
        )
        self._tell_failed_senders(mesh, machine, failed, error)

    def _tell_failed_senders(
        self, mesh: Mesh, machine: str, failed: List[dict], error: str
    ) -> None:
        """One fyi per sender whose mail to ``machine`` was written off.

        Only members can be told (an external or policy sender has no
        terminal here), not a member hosted on the dead daemon itself, and
        not a local sender whose session has exited or is gone.
        """
        hosted = set(self._hosted_by(mesh, machine))
        by_sender: Dict[str, List[dict]] = {}
        for msg in failed:
            sender = str(msg.get("from") or "")
            if sender in mesh.members and sender not in hosted:
                by_sender.setdefault(sender, []).append(msg)
        if not by_sender:
            return
        gone = {
            str(e.get("handle") or "")
            for e in self.stranded_recipients(mesh, sorted(by_sender))
        }
        for sender, msgs in sorted(by_sender.items()):
            if sender in gone:
                continue
            to = sorted({
                h for msg in msgs for h in hosted if mesh.addressed_to(msg, h)
            })
            body = (
                f"{len(msgs)} message(s) of yours to {', '.join(to)} were not "
                f"delivered and will not be retried: daemon {machine} has been "
                f"unreachable for {PEER_GIVEUP_SECS / 60:.0f} minutes "
                f"({error}). Ids: {', '.join(str(m.get('id')) for m in msgs)}"
            )
            try:
                self._send_core(mesh, mesh_policy.POLICY_SENDER, [sender], body,
                                external=True, type="fyi")
            except MeshError as exc:
                log.debug("mesh %r: write-off notice failed: %s", mesh.name, exc)

    @staticmethod
    def _sync_batch(messages: List[dict], start: int) -> List[dict]:
        """At most SYNC_BATCH_MAX messages / SYNC_BATCH_BYTES from ``start``
        (always at least one, so an oversized message still moves)."""
        out: List[dict] = []
        size = 0
        for msg in messages[start:start + SYNC_BATCH_MAX]:
            size += len(json.dumps(msg, ensure_ascii=False).encode("utf-8"))
            if out and size > SYNC_BATCH_BYTES:
                break
            out.append(msg)
        return out

    async def _flush_guest(
        self, mesh: Mesh, machine: str, *, force: bool = False,
        urgent: bool = False,
    ) -> bool:
        """Authority → peer sync: log tail + roster + rank + policy + nudges.

        Also fires with an empty payload on a slow cadence while any policy
        is enabled, so the peer's activity report (piggybacked on the ack)
        stays fresh for the policy engine. ``force`` is for the outgoing
        authority's handover push, the one moment a non-authority may send
        this; ``urgent`` additionally ignores the retry backoff, because a
        handover cannot wait for one. Returns whether the peer is in step
        with us — the handover refuses to commit without that.

        The log tail goes in batches (``_sync_batch``); this loops until the
        peer has all of it or a call fails.
        """
        if mesh.primary and not force:
            return False
        guest = mesh.links.get(machine)
        if guest is None or self.peer_transport is None:
            return False
        status = mesh.peer_status.setdefault(
            machine, {"ok": None, "error": None, "retry_at": 0.0, "backoff": 0.0,
                      "last_sync": 0.0, "roster_seen": 0}
        )
        now = time.monotonic()
        if now < status.get("retry_at", 0.0) and not urgent:
            return False
        first = True
        while True:
            synced = await self._sync_guest_once(
                mesh, machine, guest, status, first=first
            )
            if synced is not True:
                return bool(synced)
            first = False
            if self._link_pos(mesh, machine) >= len(mesh.messages):
                return True

    async def _peer_post(self, machine: str, path: str, body: dict) -> dict:
        """POST one peer call, encoding the body off the event loop.

        The encoding is the part that scales with the mesh (about 1.8 MB for
        the 4,663-member ``claunch`` roster) and it used to run inside the
        transport, on the loop, once per guest per sync -- tens of ms of
        every peer's polling held a whole daemon (claunch-q8gbz). With
        ``peer_transport_encoded`` set, the bytes are produced on a worker
        thread and the transport only writes them. Without it -- most of the
        suite, and a manager wired before this existed -- the dict goes
        through ``peer_transport`` exactly as before.
        """
        encoded = self.peer_transport_encoded
        if encoded is None:
            return await self.peer_transport(machine, path, body)
        payload = await asyncio.to_thread(peer_client.encode_body, body)
        return await encoded(machine, path, payload)

    async def _sync_guest_once(
        self, mesh: Mesh, machine: str, guest: dict, status: dict, *,
        first: bool,
    ):
        """One ``/peer/mesh/sync``. Returns True when it went through and
        more of the tail may follow, ``"done"`` when the peer is in step with
        nothing sent, ``"resync"`` after a position correction, False on
        failure."""
        now = time.monotonic()
        cursor = mesh.link_cursors.get(machine, 0)
        msgs = self._sync_batch(mesh.messages, self._link_pos(mesh, machine))
        anchor = self._next_anchor(mesh, machine, cursor)
        if anchor is not None:
            # Our log is contiguous only up to the next written-off stretch;
            # the batch after it starts past the stretch (_link_pos).
            msgs = msgs[:anchor - cursor]
        nudges = mesh.pending_nudges.pop(machine, []) if first else []
        policy_on = any(
            bool(sec.get("enabled"))
            for sec in mesh.policy.values() if isinstance(sec, dict)
        )
        report_due = first and policy_on and (
            now - status.get("last_sync", 0.0) >= self.report_interval
        )
        roster_due = status.get("roster_seen", 0) < mesh.roster_version
        # The role set is comparatively fat (stance prose for every role) and
        # changes about never, so unlike the roster it is sent ONLY when this
        # peer is behind on it — never on the back of a message flush.
        roles_due = status.get("roles_seen", -1) != mesh.roles_version
        if (not msgs and not nudges and not roster_due and not report_due
                and not roles_due):
            return "done"  # already in step
        body = {
            "mesh": mesh.wire_name,
            "machine": self.machine,
            "token": guest["token_out"],
            "base": cursor,
            "messages": msgs,
            "members": [m.to_dict() for m in mesh.members.values()],
            "policy": mesh.policy,
            "nudges": nudges,
            # phase 7: rank order + the peer-to-peer edges we broker
            # for this machine, so the graph converges everywhere.
            "peers": list(mesh.peers),
            "epoch": mesh.authority_epoch,
            "links": self._link_grants_for(mesh, machine),
            # State of every edge, including ones this peer is not an
            # endpoint of, so its diagram shows the same graph as ours.
            "edges": dict(mesh.edges),
            # The member graph's strategy rides the same sync for the
            # same reason, and for one more: a guest resolves
            # recipients locally before forwarding, so it has to know
            # the cuts or it would accept a send the authority then
            # refuses. A strategy is its rule plus the exceptions, a
            # few KB where the old pair table was 22 MB.
            "link_strategy": mesh.link_strategy.to_dict(),
            # Who spawned whom, in handles. Relayed rather than
            # discovered: only the daemon hosting a session can see
            # its parent, so this is the one path by which a guest
            # learns the shape of another guest's team.
            "lineage": self._lineage_map(mesh),
            # Only when this peer is behind (see roles_due). Sent as
            # {doc, version} so a null doc — the mesh going back to the
            # packaged vocabulary — is distinguishable from "omitted".
            **({"roles": {"doc": mesh.roles_doc,
                          "version": mesh.roles_version}}
               if roles_due else {}),
        }
        # The body is composed here, on the loop: ``Member.to_dict`` reads
        # objects other handlers mutate in place (role, wired, machine), so a
        # worker building that list would race them. Its JSON encoding -- the
        # 1.8 MB that dominates this call -- runs off the loop (claunch-q8gbz).
        try:
            resp = await self._peer_post(machine, "/peer/mesh/sync", body)
        except Exception as exc:  # noqa: BLE001 — queue and retry with backoff
            if nudges:
                mesh.pending_nudges[machine] = (
                    nudges + mesh.pending_nudges.get(machine, [])
                )
            self._mark_peer_down(mesh, machine, exc)
            down = now - mesh.peer_status[machine].get("down_since", now)
            if down >= PEER_GIVEUP_SECS:
                await self._write_off_backlog(mesh, machine, str(exc))
            log.info(
                "mesh %r: %d message(s) queued for guest %r (%s); retry in %.0fs",
                mesh.name, len(self.peer_undelivered(mesh, machine)), machine,
                exc, mesh.peer_status[machine]["backoff"],
            )
            return False
        status.pop("down_since", None)
        if not isinstance(resp, dict):
            resp = {}
        if "resync" in resp:
            # Our cursor was stale (state loss on either side): adopt the
            # guest's true position; the next flush sends the real tail. A
            # written-off stretch stays skipped: it is anchored in the peer's
            # log coordinates, so a lower position re-sends what came before
            # the anchor and still steps over the stretch (_our_index).
            try:
                mesh.link_cursors[machine] = max(0, int(resp["resync"]))
            except (TypeError, ValueError):
                pass
            status.update({"ok": True, "error": None, "retry_at": 0.0,
                           "backoff": 0.0, "last_sync": now})
            # One link cursor moved: a journal line, not the whole snapshot
            # (claunch-noib2 -- the snapshot write is what a sync must not
            # pay; claunch-ddewf.1 is the journal's contract).
            self._persist_cursors(mesh, changed={"links": [machine]})
            return "resync"
        mesh.link_cursors[machine] = cursor + len(msgs)
        status.update({"ok": True, "error": None, "retry_at": 0.0,
                       "backoff": 0.0, "last_sync": now,
                       "roster_seen": mesh.roster_version})
        if roles_due:
            # Only after the peer actually took it — a failed sync leaves
            # roles_due true so the next one carries the vocabulary again.
            status["roles_seen"] = mesh.roles_version
        activity = resp.get("activity")
        if isinstance(activity, dict):
            for handle, rep in activity.items():
                member = mesh.members.get(str(handle))
                if (
                    isinstance(rep, dict)
                    and member is not None
                    and not self._is_local(mesh, member)
                ):
                    mesh.remote_activity[str(handle)] = {**rep, "at": now}
        lineage = resp.get("lineage")
        if isinstance(lineage, dict):
            # Per handle rather than wholesale: this guest speaks only for the
            # members it hosts, and overwriting the map would erase what every
            # other guest has told us.
            before = dict(mesh.remote_lineage)
            for handle, parent in lineage.items():
                member = mesh.members.get(str(handle))
                if member is None or self._is_local(mesh, member):
                    continue
                if parent and str(parent) != str(handle):
                    mesh.remote_lineage[str(handle)] = str(parent)
                else:
                    mesh.remote_lineage.pop(str(handle), None)
            if mesh.remote_lineage != before:
                # Lineage arrives one hop later than the roster it describes:
                # the join fans out immediately, but who spawned whom is only
                # learned from the host's next ack. Without marking the others
                # due, that answer would sit here until some unrelated message
                # gave it a lift, and their diagrams would draw a flat team.
                # Bumping the roster is how "a member fact changed" is already
                # said; the worker's next pass does the sending, since we are
                # inside a flush and must not start another.
                mesh.roster_version += 1
                self._note_remote_lineage(mesh)
        # Only this machine's link cursor moved; everything else that
        # changed here (remote lineage, activity) is not in the snapshot.
        # The whole-file rewrite this replaces was the sync's own cost, on
        # every successful sync, per guest (claunch-noib2).
        self._persist_cursors(mesh, changed={"links": [machine]})
        if msgs:
            log.info(
                "mesh %r: synced %d message(s) to guest %r",
                mesh.name, len(msgs), machine,
            )
        return True

    async def _flush_upstream(self, mesh: Mesh) -> None:
        """Mirror → primary: drain the durable outbox strictly in order."""
        if not mesh.primary or not mesh.outbox:
            return
        status = mesh.peer_status.setdefault(
            mesh.primary,
            {"ok": None, "error": None, "retry_at": 0.0, "backoff": 0.0},
        )
        now = time.monotonic()
        if now < status.get("retry_at", 0.0):
            return
        drained = 0
        while mesh.outbox:
            entry = mesh.outbox[0]
            try:
                await self._peer_call_primary(
                    mesh, "/peer/mesh/send", {"message": entry}
                )
            except PeerUnreachable as exc:
                self._mark_peer_down(mesh, mesh.primary, exc)
                self._persist_outbox(mesh)
                log.info(
                    "mesh %r: %d send(s) still queued for primary %r (%s)",
                    mesh.name, len(mesh.outbox), mesh.primary, exc,
                )
                return
            except MeshError as exc:
                # The primary REJECTED it (validation) — dropping is the only
                # honest option; retrying forever would wedge the queue.
                log.warning(
                    "mesh %r: primary rejected queued message %r: %s",
                    mesh.name, entry.get("id"), exc,
                )
                mesh.outbox.pop(0)
                continue
            mesh.outbox.pop(0)
            drained += 1
        self._persist_outbox(mesh)
        status.update({"ok": True, "error": None, "retry_at": 0.0, "backoff": 0.0})
        if drained:
            log.info(
                "mesh %r: forwarded %d queued send(s) to primary %r",
                mesh.name, drained, mesh.primary,
            )

    # ------------------------------------------------------------------ #
    # views
    # ------------------------------------------------------------------ #
    #: Un-answered bodies are clipped to this in the owed report — it is a
    #: triage list, and the full text is one click away in the message log.
    OWED_PREVIEW = 240

    def owed_report(
        self, mesh: Mesh, *, state: str = "all",
        handle: Optional[str] = None,
    ) -> dict:
        """Per-member ledger of unanswered mail: who owes what, since when.

        Backs ``claunch mesh owed`` and the web dashboard. Local members are
        read straight off the log (:meth:`Mesh.owed`); remote ones only
        through the activity their own daemon piggybacks on the sync ack,
        which carries counts rather than messages — so their rows are marked
        ``reported`` and the per-message detail lives on that daemon. This is
        the same split ``pending`` has always made, for the same reason: a
        guest owns its members' cursors.

        ``state`` narrows it to one lifecycle partition, the same words
        :func:`mesh_info` takes, and for the same reason: a local row costs a
        walk of the message log twice, so this is members times messages.
        mesh-0826 answered in 4.2s over 251 members and 27708 messages
        (2026-09-20), for a view that polls every 5 seconds and draws the
        live ones. A debt owed by a session that has ended is also the one
        nobody can act on -- there is nothing left to nudge.

        The totals are over the rows this answer contains, so a narrowed
        report reads as the narrowing says; ``member_counts`` is over every
        member, so what was left out is still countable.

        ``handle`` narrows it to one member and overrides ``state``: a caller
        that names a member is answering a question about that member, and a
        row missing because the session has since been killed reads as "no
        such member". It is also the cheap form of the same question -- one
        member's walk instead of every member's.
        """
        now = datetime.now(timezone.utc)
        rows = []
        counts = {
            "all": 0, "current": 0, "running": 0, "remote": 0, "hold": 0,
            "delayed": 0, "failed": 0, "killed": 0, "paused": 0, "archived": 0,
            "missing": 0,
        }
        for h in sorted(mesh.members):
            member = mesh.members[h]
            category = self._member_category(mesh, member)
            counts["all"] += 1
            if category in counts:
                counts[category] += 1
            if category in CURRENT_CATEGORIES:
                counts["current"] += 1
            if handle is not None:
                if h != handle:
                    continue
            elif not member_in_state(category, state):
                continue
            local = self._is_local(mesh, member)
            row: dict = {
                "handle": h,
                "role": member.role,
                "subroles": list(member.subroles),
                "roles": member.roles,
                # Blank means the authority's own member, not ours (v2).
                "machine": member.machine or mesh.authority or "",
                "session": member.session,
                "local": local,
                "reachability": self._reachability(mesh, member),
                "source": "log" if local else "reported",
                "messages": [],
                "owed": None,
                "pending": None,
                "oldest_age": None,
                "stale": False,
                # What this daemon can actually do about the row, decided
                # here rather than re-derived by every reader: a nudge needs
                # either the session (local) or the authority's channel to
                # the daemon that has it, and a dismissal needs the log the
                # debt is read from, which only the member's own daemon has.
                "can_nudge": local or not mesh.primary,
                "can_dismiss": local,
            }
            if local:
                owed = mesh.owed(h)
                row["pending"] = len(mesh.pending(h))
                row["owed"] = len(owed)
                for m in owed:
                    body = recipient_body(m, h)
                    row["messages"].append(
                        {
                            "id": m.get("id"),
                            "from": m.get("from"),
                            "type": msg_type_for(m, h),
                            "ts": m.get("ts"),
                            "age": _age_secs(m.get("ts"), now),
                            "reply_to": m.get("reply_to"),
                            "batch": m.get("sections") is not None,
                            "body": (
                                body[: self.OWED_PREVIEW] + " …"
                                if len(body) > self.OWED_PREVIEW else body
                            ),
                        }
                    )
                ages = [e["age"] for e in row["messages"] if e["age"] is not None]
                row["oldest_age"] = max(ages) if ages else None
            else:
                rep = mesh.remote_activity.get(h)
                if isinstance(rep, dict):
                    row["pending"] = rep.get("pending")
                    # 'owed' is only present from a daemon new enough to count
                    # it; older guests still report the unanswered boolean, so
                    # fall back to that rather than showing nothing.
                    if rep.get("owed") is not None:
                        row["owed"] = int(rep["owed"])
                    elif rep.get("unanswered") is not None:
                        row["owed"] = 1 if rep["unanswered"] else 0
                    reported_at = float(rep.get("at") or 0.0)
                    row["stale"] = (
                        time.monotonic() - reported_at
                        > max(15.0, 3 * self.report_interval)
                    )
            rows.append(row)
        return {
            "mesh": mesh.name,
            "at": utcnow(),
            "members": rows,
            "member_counts": counts,
            "member_state": "one" if handle is not None else state,
            "member_handle": handle,
            "owed": sum(r["owed"] or 0 for r in rows),
            "pending": sum(r["pending"] or 0 for r in rows),
            "owing": sum(1 for r in rows if (r["owed"] or 0) > 0),
            # The nudger only chases members whose session is idle, and only
            # on the mesh's own daemon — a mirror's dashboard can show a debt
            # nothing here will act on, so say whose engine is in charge.
            "engine": mesh.primary or mesh.me or None,
            "heartbeat": dict(mesh.policy["heartbeat"]),
        }

    # ------------------------------------------------------------------ #
    # acting on unanswered mail
    #
    # The ledger above is a reading; these two are the operator's answers to
    # it, and they are deliberately the only two. Either the member is asked
    # again (nudge — the heartbeat's move, made by hand and now), or the debt
    # is written off (dismiss — the one closure that is not a reply). Both
    # keep the dashboard and the nudger saying the same thing afterwards,
    # which is the single rule this whole feature is built on.
    # ------------------------------------------------------------------ #
    async def nudge(self, name: str, handle: str, body: str = "") -> dict:
        """Nudge ``handle`` about its unanswered mail, right now.

        The heartbeat with the waiting taken out: same injected block, same
        transport (inject locally, queue for the guest daemon otherwise), but
        fired by an operator who is looking at the debt rather than by a timer
        that has just come round. Unlike the heartbeat it does **not** check
        idleness or whether anything is actually owed — a human clicking
        'nudge' next to a row has already made both judgements, and refusing
        because the member is mid-turn would make the button unreliable in
        exactly the case it is reached for. That holds across the federation:
        the queued form carries ``force``, so the member's own daemon does not
        apply the idleness re-check it applies to the engine's nudges (which
        it can drop safely, because the engine re-fires them and nothing
        re-fires this one).

        It does reset the automatic heartbeat's next fire, though: a member
        that was just poked by hand should not be poked again by the engine a
        second later, having had no chance to answer either.
        """
        mesh = self.get(name)
        member = mesh.members.get(handle)
        if member is None:
            raise MeshError(f"no member {handle!r} in mesh {name!r}")
        local = self._is_local(mesh, member)
        if not local and mesh.primary:
            # Only the authority holds a channel to the member's own daemon;
            # a mirror queueing a nudge would queue it into a fanout it does
            # not perform, and it would sit there forever.
            raise MeshError(
                f"{handle!r} runs on {member.machine or '?'} — nudge it from "
                f"the primary daemon ({mesh.primary})"
            )
        session = None
        if local:
            try:
                session = self.manager.get(member.session)
            except ManagerError:
                raise MeshError(
                    f"{handle!r}'s session {member.session!r} is gone"
                ) from None
            if session.exited:
                raise MeshError(
                    f"{handle!r}'s session {member.session!r} has exited"
                )
        text = (
            " ".join(str(body or "").split())[:500]
            or mesh.policy["heartbeat"]["body"]
        )
        if not await mesh_policy.dispatch(
            self, mesh, member, session, "nudge", handle, text, force=True
        ):
            # The heartbeat can shrug this off and try again in a minute; a
            # button cannot. A terminal that will not take a message is the
            # answer the operator came for, so it is reported, not swallowed.
            raise MeshError(
                f"{handle!r}'s terminal did not take the nudge — its session "
                "may still be starting, or its agent may be mid-write"
            )
        st = mesh.activity.setdefault(handle, {"anchor": time.monotonic()})
        hb = mesh.policy["heartbeat"]
        st["hb_backoff"] = hb["interval"]
        st["hb_next"] = time.monotonic() + hb["interval"]
        log.info("mesh %r: manual nudge -> %r", mesh.name, handle)
        return {
            "mesh": mesh.name,
            "handle": handle,
            "body": text,
            # Locally it is already in the terminal; for a remote member it is
            # an instruction its daemon will carry out on its next sync.
            "queued": not local,
            "owed": len(mesh.owed(handle)) if local else None,
        }

    def dismiss_owed(
        self, name: str, handle: str, ids: Optional[Iterable[str]] = None
    ) -> dict:
        """Write off unanswered mail for ``handle`` — one message, or all.

        ``ids`` None dismisses everything currently owed; otherwise the ids
        given, which must be either owed right now or dismissed already. A
        second press on a row a poll has not yet redrawn is therefore a
        no-op rather than an error, while an id this member never owed is
        refused: it would install a suppression nothing could ever clear,
        and a mistyped id would otherwise 'succeed' having done nothing.

        Afterwards the heartbeat is settled the same way a cut member edge
        settles it (:meth:`_mark_member_edge`): a member left owing nothing
        has ``last_asked`` cleared, so the engine stops chasing a debt the
        operator has just declared closed. Without that the button would be a
        lie — the row would go away and the nudges would keep arriving.
        """
        mesh = self.get(name)
        member = mesh.members.get(handle)
        if member is None:
            raise MeshError(f"no member {handle!r} in mesh {name!r}")
        if not self._is_local(mesh, member):
            # Their daemon owns the cursor, so it owns what is owed against
            # it; we only ever hear the count. Same split as `pending`.
            raise MeshError(
                f"{handle!r} runs on {member.machine or '?'} — its unanswered "
                "mail is counted there, so dismiss it on that daemon"
            )
        owed = {m.get("id") for m in mesh.owed(handle) if m.get("id")}
        already = mesh.dismissed.get(handle) or frozenset()
        if ids is None:
            targets = set(owed)
        else:
            wanted = {str(i) for i in ids}
            targets = wanted & owed
            missing = sorted(wanted - owed - already)
            if missing:
                raise MeshError(
                    f"{handle!r} does not owe an answer to: {', '.join(missing)}"
                )
        dropped = mesh.dismissed.setdefault(handle, set())
        dropped |= targets
        # Prune against the live window rather than letting the set grow with
        # the log: once the member speaks, everything behind falls out of
        # `owed_all` and no id in here is suppressing anything.
        live = {m.get("id") for m in mesh.owed_all(handle)}
        dropped &= live
        if dropped:
            mesh.dismissed[handle] = dropped
        else:
            mesh.dismissed.pop(handle, None)
        remaining = mesh.owed(handle)
        st = mesh.activity.get(handle)
        if st and st.get("last_asked") and not remaining:
            st["last_asked"] = 0.0
        self._persist_cursors(mesh)
        log.info(
            "mesh %r: dismissed %d unanswered message(s) for %r (%d left)",
            mesh.name, len(targets), handle, len(remaining),
        )
        return {
            "mesh": mesh.name,
            "handle": handle,
            "dismissed": sorted(targets),
            "owed": len(remaining),
        }

    # ------------------------------------------------------------------ #
    # lineage
    #
    # Who spawned whom, expressed in handles. The session tree is the only
    # source (``SessionDef.parent``); these two just carry it to the layer
    # that draws it, and no further — nothing routes or authorises on it.
    # ------------------------------------------------------------------ #
    def _local_lineage(self, mesh: Mesh) -> Dict[str, Optional[str]]:
        """Parent handle for each member this daemon hosts, or None for a root.

        The tree is a tree of *sessions* and the roster is a list of
        *members*, and the two need not line up: a session in the middle of a
        lineage may never have been enrolled. So a member's parent is its
        nearest *enrolled* ancestor rather than its immediate one — a worker
        whose lead never joined hangs off whoever above it did, and off
        nothing if nobody did. Collapsing rather than breaking is what keeps
        the drawn result a tree instead of a scatter of orphans.

        ``SessionManager.ancestors`` walks nearest-first, stops at the first
        parent that no longer exists (a dangling parent makes its child a
        root) and is cycle-guarded, so all three of those cases arrive here
        already answered.
        """
        by_session = {
            m.session: h for h, m in mesh.members.items()
            if self._is_local(mesh, m) and m.session
        }
        out: Dict[str, Optional[str]] = {}
        for handle, member in mesh.members.items():
            if not self._is_local(mesh, member) or not member.session:
                continue
            out[handle] = next(
                (
                    by_session[name]
                    for name in self.manager.ancestors(member.session)
                    if by_session.get(name, handle) != handle
                ),
                None,
            )
        return out

    def _orphan_of(self, member: Member, parent: Optional[str]) -> Optional[str]:
        """The parent ``member`` has on record but cannot be hung off, or None.

        ``parent`` is what this answer carries. When it is set the tree is
        intact under this member and there is nothing to report.

        When it is empty the member is one of two things, and the session
        record is what tells them apart (claunch-u3hmg):

        * a session the operator started — ``sdef.parent`` is empty. That is a
          root, and ``sibling``/``root`` mean it.
        * a session whose parent is not in **this** roster — ``sdef.parent``
          names a session, and that session is not one of the members this
          answer carries. An *orphan* for routing purposes: the spawn edge was
          made, and a reader that treats "no parent" as "the operator started
          it" would hand it work nobody gave it.

        The second case has three shapes and all of them matter here: the
        parent exited or failed (dropped by the default ``state`` filter — the
        measured case: two live reviewers on mesh ``claunch``, 4 of 279 current
        members), the parent was removed outright (its record gone, the child
        marked ``orphan_of``, claunch-ikiys), and the parent is a session that
        never joined this mesh. Each leaves the child with no parent in the
        roster and no operator behind it.

        Read from the record rather than from a second roster read: the
        definition keeps ``parent`` even after the parent's own record is gone.

        **What the value is.** The parent's *session name*, mirroring
        ``SessionDef.orphan_of`` and ``SessionDef.parent`` — not the handle the
        ``parent`` key carries. The two keys are in different namespaces on
        purpose: a handle is unique only inside one mesh and is meaningless
        once its member leaves, while the session name is what the record holds
        and survives the departure. So do not join this value to ``parent`` of
        another row; compare it to other ``orphan_of`` values (which is how a
        reader finds two orphans of the same lost spawner).
        """
        if parent:
            return None
        try:
            sdef = self.manager.get(member.session).sdef
        except Exception:  # noqa: BLE001 -- no session behind the member
            return None
        raw = str(getattr(sdef, "parent", None) or "")
        if raw:
            return raw
        # A child promoted to root by a deletion keeps the name it lost
        # (claunch-ikiys), and that is the same fact stated a different way.
        lost = str(getattr(sdef, "orphan_of", None) or "")
        return lost or None

    def _cflow_declined(self, session: str) -> Optional[dict]:
        """The recorded cflow refusal on a local member's session, or None
        (no session behind the member, or none recorded)."""
        if not session:
            return None
        try:
            record = self.manager.get(session).sdef.cflow_declined
        except Exception:
            return None
        return dict(record) if record else None

    def _lineage_map(self, mesh: Mesh) -> Dict[str, str]:
        """Every member's parent, ours derived and the rest as reported.

        The authority relays this the way it relays the roster, and for the
        same reason it relays the edge table: lineage is knowable only where
        the session runs, so without a hub every dashboard but the host's
        would draw a remote machine's agents as a flat pile.
        """
        out = dict(mesh.remote_lineage)
        for handle, parent in self._local_lineage(mesh).items():
            if parent:
                out[handle] = parent
            else:
                out.pop(handle, None)  # became a root; say so, don't go quiet
        return {
            h: p for h, p in out.items()
            if h in mesh.members and p in mesh.members
        }

    def _peer_rows(self, mesh: Mesh, *, members: bool = True) -> List[dict]:
        """The mesh's peers rows as :meth:`mesh_info` sends them.

        ``members=False`` leaves out each peer's member list -- a walk of the
        whole roster per peer -- for the paged roster's header, whose reader
        prints the peer's state and backlog only (claunch-wj2xp).
        """
        # The whole rank list, ourselves included — the diagram draws nodes
        # from this and edges from `links`, so both must be absolute.
        peers = []
        for rank, machine in enumerate(mesh.peers):
            status = mesh.peer_status.get(machine) or {}
            link = mesh.links.get(machine)
            mine = bool(mesh.me) and machine == mesh.me
            peers.append(
                {
                    "machine": machine,
                    "rank": rank,
                    "role": "authority" if rank == 0 else "peer",
                    "self": mine,
                    "linked": link is not None,
                    "enabled": bool((link or {}).get("enabled", True)),
                    "owns_link": mesh.owns_link(machine),
                    "linked_at": (link or {}).get("created_at", ""),
                    "ok": None if mine else status.get("ok"),
                    "error": None if mine else status.get("error"),
                    # Toward the authority we queue unsequenced sends. Toward
                    # anyone else the log tail is replication, and only the
                    # part addressed to a member hosted there is waiting on
                    # anyone: that is `queued`; the whole tail is `lag`
                    # (claunch-n10kx: 41,316 behind, 30 of them addressed).
                    "queued": (
                        0 if mine
                        else len(mesh.outbox) if machine == mesh.authority
                        else len(self.peer_undelivered(mesh, machine))
                    ),
                    "lag": (
                        0 if mine or machine == mesh.authority or mesh.primary
                        else max(0, len(mesh.messages) - self._link_pos(mesh, machine))
                    ),
                    # The last backlog write-off (PEER_GIVEUP_SECS), if any.
                    "failed": (
                        None if mine else mesh.peer_failed.get(machine)
                    ),
                    **({"members": sorted(
                        h for h, m in mesh.members.items()
                        # A blank machine is the AUTHORITY's own member (v2),
                        # which is us only while we hold authority — bucketing
                        # it under `me` on a mirror hands the authority's
                        # agents to whoever is reading, and leaves the
                        # authority's own cluster drawn empty. On a mesh that
                        # never federated `authority` is `me`, so the
                        # never-federated case is unchanged.
                        if (m.machine or mesh.authority) == machine
                    )} if members else {}),
                }
            )
        return peers

    def mesh_index_row(self, mesh: Mesh) -> dict:
        """One mesh as ``GET /api/mesh`` lists it (claunch-wj2xp).

        Every field is a stored value or a length: nothing here walks the
        roster or the message log, so the list costs the number of meshes
        and not the members or messages behind them. The full answer this
        replaced was ``mesh_info`` once per mesh -- 29.5 MB in 4.6-7.3 s on
        a fleet of 4,463 + 1,373 + 955 members and 110k messages, with the
        encode on the event loop. The roster is read per mesh, a page at a
        time (:meth:`member_page`).

        ``def_rev`` moves whenever the definition is written (the roster
        among it), so a reader that keeps a mesh's roster knows when to read
        it again without reading it.
        """
        last = mesh.messages[-1].get("ts") if mesh.messages else None
        return {
            "name": mesh.name,
            "address": self.address(mesh),
            "project": mesh.project or projects.DEFAULT,
            **({"parent_channel": list(mesh.parent_channel)} if mesh.parent_channel else {}),
            "primary": mesh.primary or None,
            "member_count": len(mesh.members),
            "messages": len(mesh.messages),
            "last_activity": last or None,
            "requests": len(mesh.pending_requests) if not mesh.primary else 0,
            "visibility": mesh.visibility if not mesh.primary else None,
            "def_rev": mesh.def_rev,
        }

    def mesh_page_header(self, mesh: Mesh) -> dict:
        """What the first page of a mesh's roster carries about the mesh.

        ``claunch mesh members`` prints the mirror line, the size and each
        peer's state from it. The peers rows are sent without their member
        lists (:meth:`_peer_rows`); nothing else here walks the roster.
        """
        return {
            "name": mesh.name,
            "address": self.address(mesh),
            "project": mesh.project or projects.DEFAULT,
            **({"parent_channel": list(mesh.parent_channel)} if mesh.parent_channel else {}),
            "primary": mesh.primary or None,
            "authority": mesh.authority or None,
            "self": mesh.me or None,
            "epoch": mesh.authority_epoch,
            "member_count": len(mesh.members),
            "messages": len(mesh.messages),
            "def_rev": mesh.def_rev,
            "peers": self._peer_rows(mesh, members=False),
        }

    def _roster_order(self, mesh: Mesh) -> Tuple[List[str], Dict[str, str]]:
        """The mesh's handles in order, and its local session -> handle map.

        The order is what a roster cursor walks; the map is what a local
        member's parent is derived from (:meth:`_local_lineage`'s rule).
        Kept per mesh and rebuilt only when a roster changed (the process
        roster epoch, the mesh's own counters, this daemon's identity), so a
        page of a 4,463-member roster does not sort the roster again.
        """
        key = (_Roster.epoch, mesh.roster_version, mesh.def_rev, mesh.me, self.machine)
        hit = self._roster_orders.get(mesh.name)
        if hit is not None and hit[0] == key:
            return hit[1], hit[2]
        handles = sorted(mesh.members)
        by_session = {
            m.session: h for h, m in mesh.members.items()
            if self._is_local(mesh, m) and m.session
        }
        self._roster_orders[mesh.name] = (key, handles, by_session)
        return handles, by_session

    def member_page(
        self, mesh: Mesh, *, state: str = DEFAULT_MEMBER_STATE,
        after: Optional[str] = None, limit: int = MEMBER_PAGE_DEFAULT,
        skip_usage: bool = True,
    ) -> Tuple[List[dict], Optional[str]]:
        """One page of the roster: the members after handle ``after`` (in
        handle order) that ``state`` keeps, at most ``limit`` of them, and
        the handle to resume after (None on the last page).

        A page examines at most :data:`MEMBER_SCAN_MAX` members, so a filter
        that keeps few of a long roster answers a short (or empty) page with
        a cursor rather than walking the rest; the reader asks again. The rows
        are :meth:`mesh_info`'s, with the same ``parent`` rule: the nearest
        ancestor the filter keeps. ``pending``/``owed`` walk the message log
        per member and are left None unless ``skip_usage`` is False.
        """
        handles, by_session = self._roster_order(mesh)
        i = bisect.bisect_right(handles, after) if after is not None else 0
        n = len(handles)
        cats: Dict[str, str] = {}

        def category(handle: str) -> Optional[str]:
            if handle not in cats:
                member = mesh.members.get(handle)
                if member is None:
                    return None
                cats[handle] = self._member_category(mesh, member)
            return cats[handle]

        def kept(handle: str) -> bool:
            cat = category(handle)
            return cat is not None and member_in_state(cat, state)

        def raw_parent(handle: str) -> Optional[str]:
            member = mesh.members.get(handle)
            if member is None:
                return None
            if not self._is_local(mesh, member):
                return mesh.remote_lineage.get(handle)
            if not member.session:
                return None
            for name in self.manager.ancestors(member.session):
                hit = by_session.get(name, handle)
                if hit != handle:
                    return hit
            return None

        def sent_parent(handle: str) -> Optional[str]:
            seen = {handle}
            parent = raw_parent(handle)
            while parent and parent in mesh.members and parent not in seen:
                if kept(parent):
                    return parent
                seen.add(parent)
                parent = raw_parent(parent)
            return None

        rows: List[dict] = []
        scanned = 0
        while i < n and len(rows) < limit and scanned < MEMBER_SCAN_MAX:
            handle = handles[i]
            i += 1
            scanned += 1
            if not kept(handle):
                continue
            rows.append(self._member_row(
                mesh, handle, cats[handle], sent_parent(handle),
                skip_usage=skip_usage,
            ))
        return rows, (handles[i - 1] if i < n and i > 0 else None)

    def member_handles_in_state(self, mesh: Mesh, state: str) -> List[str]:
        """Every handle ``state`` keeps, in handle order: the other end of a
        paged roster's links (``links=1``), since an edge is only as visible
        as both of its ends. Classifies each member (a registry lookup);
        builds no rows."""
        handles, _ = self._roster_order(mesh)
        return [
            h for h in handles
            if h in mesh.members
            and member_in_state(self._member_category(mesh, mesh.members[h]), state)
        ]

    def mesh_rail_row(self, mesh: Mesh, live: Optional[Iterable[str]] = None) -> dict:
        """What changes a rail answer, without building one (claunch-o5yp4).

        The rail poll answers :meth:`mesh_rail_info` once per mesh, which
        walks the roster to build a row per local member -- 1,816,456 B on
        this fleet, and the route the 2.085 s loop stall at 12:29:07 KST was
        attributed to. A poll that would answer the same bytes should cost
        this row and nothing else.

        Everything the rail row carries is here except ``members``, which
        this row stands in for: a member's handle, session, role, subroles
        and roles move only through the paths that bump ``roster_version``
        (:meth:`_roster_changed` for a role edit, an add, a rename or a
        removal; :meth:`_persist_def` for a definition write), and
        ``local`` additionally reads ``me`` -- the daemon identity
        :meth:`_is_local` compares a member's machine against. ``def_rev``
        is kept for the same reason the index keeps it: a definition write
        can move a row without a roster bump. A field this row cannot cover
        must not be in the answer -- a 304 hiding a stale value is worse
        than the read it saves.

        ``live_members`` is the one field here that is not a stored value: a
        session changing state (paused -> running, a resume, an archive)
        bumps no roster counter, so without it a poll would answer 304 and
        the home card would keep yesterday's count. It is read off the
        state index (:meth:`mesh_live_member_count`) with the set the caller
        already built for the poll -- ``live`` is that set, so the walk
        happens once for the whole answer rather than once per mesh.
        """
        return {
            "name": mesh.name,
            "address": self.address(mesh),
            "project": mesh.project or projects.DEFAULT,
            "parent_channel": list(mesh.parent_channel),
            "primary": mesh.primary or None,
            "visibility": mesh.visibility if not mesh.primary else None,
            "live_members": self.mesh_live_member_count(mesh, live),
            "member_count": len(mesh.members),
            "messages": len(mesh.messages),
            "requests": len(mesh.pending_requests) if not mesh.primary else 0,
            "roster_version": mesh.roster_version,
            "def_rev": mesh.def_rev,
            "me": self.machine or mesh.me,
        }

    def mesh_rail_infos(
        self, wanted: Iterable[Tuple[str, int]],
        live: Optional[Iterable[str]] = None,
        live_sessions: Optional[Iterable[str]] = None,
    ) -> Dict[str, dict]:
        """Rail rows for ``wanted`` (``(mesh name, revision)``), rebuilding
        only the meshes whose revision moved (claunch-riter).

        A revision is :attr:`rail_index`'s digest of
        :meth:`mesh_rail_row`, the row the 304 and ``since`` answers already
        treat as standing for the roster. So a mesh whose revision is the
        one this process last answered at can answer the same row again;
        rebuilding it would walk every local member's handle, session and
        roles for bytes that did not change. That build, and the 1.8 MB of
        fresh objects it leaves for the collector, is what the rail stall
        samples caught on a 2,332-mesh fleet.

        ``live`` is every name the index still lists; a cached row for any
        other name is dropped. The returned rows are shared with the cache
        and must not be mutated by a caller.
        """
        cache = self._rail_infos
        if live is not None:
            keep = set(live)
            if any(name not in keep for name in cache):
                cache = {n: v for n, v in cache.items() if n in keep}
        out: Dict[str, dict] = {}
        for name, rev in wanted:
            hit = cache.get(name)
            if hit is not None and hit[0] == rev:
                out[name] = hit[1]
                continue
            mesh = self.get(name)
            if mesh is None:
                cache.pop(name, None)
                continue
            info = self.mesh_rail_info(mesh, live_sessions)
            cache[name] = (rev, info)
            out[name] = info
        self._rail_infos = cache
        return out

    def mesh_rail_info(
        self, mesh: Mesh, live: Optional[Iterable[str]] = None
    ) -> dict:
        """The dashboard rail's compact mesh summary.

        The rail needs local session memberships to label its rows and a few
        counts for the sidebar. Topology, peer state, and member-link tables
        are served by the selected mesh's detail request.
        """
        members = [
            {
                "handle": member.handle,
                "session": member.session,
                "role": member.role,
                "subroles": list(member.subroles),
                "roles": member.roles,
                "local": True,
            }
            for _handle, member in sorted(mesh.members.items())
            if self._is_local(mesh, member)
        ]
        return {
            "name": mesh.name,
            "address": self.address(mesh),
            "project": mesh.project or projects.DEFAULT,
            **({"parent_channel": list(mesh.parent_channel)} if mesh.parent_channel else {}),
            "primary": mesh.primary or None,
            "members": members,
            "member_count": len(mesh.members),
            "messages": len(mesh.messages),
            "requests": len(mesh.pending_requests) if not mesh.primary else 0,
            "visibility": mesh.visibility if not mesh.primary else None,
            # Above the member rows (claunch-gmjd2): the home card counts
            # meshes by this, and must not derive it from a session cache the
            # ended pages fill in a page at a time (see
            # :meth:`mesh_live_member_count`). The set the poll built is
            # passed through -- dropping it here made every rebuilt mesh
            # rebuild the whole state index.
            "live_members": self.mesh_live_member_count(mesh, live),
        }

    def live_member_names(self) -> Optional[set]:
        """Every session this daemon still has, by the roster's ``current``
        partition -- :data:`CURRENT_CATEGORIES` (claunch-gmjd2).

        Built once per rail answer and handed to
        :meth:`mesh_live_member_count`, so a poll over thousands of meshes
        reads one set instead of re-deriving a category per member. ``None``
        when the manager has no registry (a test double): the count then
        classifies per member, which is slower and never stale.

        The index is ``state_lists``, the same one the daemon's own
        ``?state=`` reads take names from, so the card and a roster read
        cannot disagree about what "live" means. Classifying every member
        with :meth:`_member_category` on each poll was 14,845 members on the
        live fleet (5,112 in the ``claunch`` mesh alone).
        """
        lookup = getattr(self.manager, "state_lists", None)
        if lookup is None:
            return None
        return set(lookup().names_for(CURRENT_CATEGORIES))

    def mesh_live_member_count(
        self, mesh: Mesh, live: Optional[Iterable[str]] = None
    ) -> int:
        """How many of this daemon's members in ``mesh`` are still live
        sessions (claunch-gmjd2).

        The home card cannot answer this itself: the live session poll
        returns only running records and the ended ones arrive a page at a
        time, so a page asking "is this member's session in my cache" reads a
        paused member as ended before the cursor reaches it and as live after
        -- one mesh changing partition with nothing resumed. The daemon has
        the whole registry, so it answers and the page prints.

        ``live`` is the roster's own ``current`` partition,
        :data:`CURRENT_CATEGORIES` -- running, hold, delayed. A held member is
        asleep and a delayed one is a held record the restore queue has not
        reached; a message wakes both, so neither is gone. Paused is **not**
        live: it is a session stopped with the pause marker, waiting for a
        person to resume it, and the issue names it as ended. ``failed``,
        ``killed``, ``archived`` and ``missing`` are out for the same reason
        (nobody is behind a ``missing`` row).

        An **other daemon's** member is always counted, before the ``live``
        set is looked at: its death is never reported here ("unknown is not
        dead", :meth:`_member_category`), and a count that dropped it would
        file a mesh with only remote members as ended -- hiding a mesh
        somebody may be working in. It is not in ``live`` at all (that set
        holds this daemon's sessions), so this branch is the rule, not the
        set: do not "add remote to the set" to fix a remote mesh.

        ``live`` is the set :meth:`live_member_names` built for this answer
        when the caller has one; without it the partition is read off the
        state index here, and without an index at all (a test double) every
        member is classified with :meth:`_member_category`.
        """
        count = 0
        for member in mesh.members.values():
            if not self._is_local(mesh, member):
                # Another daemon's member: unknown, not dead. Counted here and
                # not through `live`, which holds no session of theirs.
                count += 1
                continue
            if live is not None:
                if member.session in live:
                    count += 1
            elif member_in_state(self._member_category(mesh, member),
                                 DEFAULT_MEMBER_STATE):
                count += 1
        return count

    def mesh_requests_info(self, mesh: Mesh) -> dict:
        """One mesh's pending join requests, and nothing else (claunch-9ou8p).

        What ``claunch mesh requests`` prints. ``/api/mesh`` carried the whole
        member graph and every roster row for it: 29,085,565 B on this fleet
        against 69,037 B the command actually reads. The rows are the same
        ones the full answer's ``requests`` key carries
        (:meth:`_join_request_rows`), so the CLI's output does not change. A
        mirror is left out for the same reason the full answer's ``requests``
        is empty for it: its authority decides its joins.
        """
        return {
            "name": mesh.name,
            "requests": [] if mesh.primary else self._join_request_rows(mesh),
        }

    def mesh_reviewers_info(
        self, mesh: Mesh, *, state: str = DEFAULT_MEMBER_STATE,
    ) -> dict:
        """The sessions on this daemon whose primary role is ``reviewer``.

        What ``workspace_check._reviewer_sessions`` judges its occupancy axis
        with (claunch-9ou8p): the same predicate (``local`` and
        ``role == "reviewer"``), read from the roster instead of the full
        answer. ``local`` is kept for the caller — a mirrored mesh lists
        members on other machines, and a session name is only unique on one.

        ``state`` is the same roster filter the full answer applies
        (``?state=``, default ``current``): a view that dropped it would list
        exited reviewers the full answer hides, so the two would not agree
        (claunch-9ou8p rework). ``?state=all`` brings them back.
        """
        return {
            "name": mesh.name,
            "reviewers": [
                {"session": member.session, "handle": handle, "local": True}
                for handle, member in sorted(mesh.members.items())
                if member_in_state(self._member_category(mesh, member), state)
                and self._is_local(mesh, member) and member.role == "reviewer"
            ],
        }

    def mesh_pool_info(
        self, mesh: Mesh, *, session: str = "",
        state: str = DEFAULT_MEMBER_STATE,
    ) -> dict:
        """One mesh as cflow's responder lookup reads it (claunch-9ou8p).

        ``cflow/responders.pool`` asks ``/api/mesh`` with a 5 s timeout and
        answered 8.71 s on this fleet, so every gate that routes a question to
        a parent or a reviewer was deferred 3 times and then fell to a person
        after 1800 s (observed on claunch-9ou8p's own ``parent-plan-accept``).

        The lookup reads the roster, and from the edge table only the edges
        touching the asking session (:func:`_reachable`). So this answer keeps
        the full view's shape and drops what that lookup never reads:
        ``pending``/``owed`` (members times messages), the quadratic
        ``member_links``, and the strategy's pairs that name nobody in
        question.

        ``member_links`` is kept -- narrowed to the asking session's own edges
        -- rather than removed, because an empty table reads as "this session
        may reach nobody" and would silently cut every route.
        """
        info = self.mesh_info(mesh, session=session, state=state,
                              defer_links=True, skip_usage=True)
        info.pop("member_links", None)
        me = self.member_for_session(mesh, session) if session else None
        handle = me.handle if me is not None else ""
        reach = mesh.neighbours(handle) if handle and handle in mesh.members else []
        info["member_links"] = [
            {"a": handle, "b": other, "enabled": True} for other in reach
        ]
        strategy = dict(info.get("link_strategy") or {})
        for table in ("whitelist", "blacklist"):
            rows = strategy.get(table) or []
            strategy[table] = [
                row for row in rows
                if handle and handle in (row.get("a"), row.get("b"))
            ]
        # Only what the lookup reads. The rest of the full answer -- peers,
        # policy, roles, the counts, the relay badge -- is another 50KB per
        # mesh (measured on the claunch mesh: 154,376 B with them, 104,000 B
        # without) that no caller of this view has ever touched.
        return {
            key: value for key, value in {
                "name": info.get("name"),
                "parent_channel": info.get("parent_channel"),
                "members": info.get("members") or [],
                "member_links": info["member_links"],
                "link_strategy": strategy,
            }.items() if value is not None
        }

    def holds_local_session(self, mesh: Mesh, session: str) -> bool:
        """Whether ``session`` is a member of ``mesh`` hosted by this daemon.

        The predicate ``mesh_pool_info`` needs before it answers for a mesh:
        a mirror lists members on other machines, and a session name is only
        unique on one.
        """
        if not session:
            return False
        return any(
            member.session == session and self._is_local(mesh, member)
            for member in mesh.members.values()
        )

    def _member_row(
        self, mesh: Mesh, handle: str, category: str, parent: Optional[str],
        *, skip_usage: bool = False,
    ) -> dict:
        """One roster row as :meth:`mesh_info` and :meth:`member_page` send
        it. ``parent`` is the nearest ancestor the answer carries."""
        m = mesh.members[handle]
        local = self._is_local(mesh, m)
        # Unanswered mail alongside undelivered: 'pending' is the daemon's
        # debt to the member, 'owed' the member's debt to the mesh. Remote
        # members are counted from their own daemon's activity report.
        rep = mesh.remote_activity.get(handle) or {}
        if skip_usage:
            owed = None
        elif local:
            owed = len(mesh.owed(handle))
        elif rep.get("owed") is not None:
            owed = int(rep["owed"])
        elif rep.get("unanswered") is not None:
            owed = 1 if rep["unanswered"] else 0
        else:
            owed = None
        return {
            **m.to_dict(),
            # The parent this member HAD, when this answer carries none
            # for it (claunch-u3hmg). Without this, an orphan and a
            # session the operator started arrive identical — both
            # `parent: null` — and a reader that treats a null parent
            # as "the operator's own root" hands an orphan's question
            # to a session that never asked for it. Stated, not left to
            # be re-derived from the all-state roster: the reader here
            # asked for a filtered one and cannot see the rest.
            "orphan_of": (
                self._orphan_of(m, parent) if local else None
            ),
            # Stated, not left to be re-derived from `machine`: the
            # blank-machine test a reader would reach for is the one
            # `is_local_member` exists to stop them writing. Same key
            # `owed_report` already ships, for the same reason.
            "local": local,
            "pending": None if skip_usage else (
                len(mesh.pending(handle)) if local else None
            ),
            "owed": owed,
            "reachability": self._reachability(mesh, m),
            # The lifecycle partition the roster filters by: the same
            # four words the session rail uses, plus the two a member
            # can be in and a session cannot (``missing``, ``remote``
            # — see `_member_category`). `reachability` stays exactly
            # as it was: the CLI prints it and the spawn tests read it.
            "category": category,
            "parent": parent,
            # The member's user said no to a cflow run for it
            # (claunch-val3l.2): the leader reads this to stop asking
            # it for what only a run produces. Ours only -- another
            # daemon's sessions are not on this record.
            "cflow_declined": (
                self._cflow_declined(m.session) if local else None
            ),
        }

    def mesh_info(
        self, mesh: Mesh, *, session: str = "",
        state: str = DEFAULT_MEMBER_STATE,
        defer_links: bool = False,
        skip_usage: bool = False,
    ) -> dict:
        """One mesh in full. ``state`` selects which members get a record.

        ``defer_links`` leaves ``member_links`` as the builder
        :meth:`Mesh.member_edge_snapshot` returns instead of the table, for a
        caller that runs the quadratic pair loop off the event loop
        (``api.h_mesh_get``, claunch-1o4bz.1.1). The caller must call it.

        ``skip_usage`` leaves each member's ``pending``/``owed`` as None
        instead of walking the message log for it (claunch-9ou8p). Those two
        are the members-times-messages half of the answer, and a caller that
        only routes a question (``mesh_pool_info``) reads neither.

        The roster is the expensive half of this answer, and almost all of it
        is usually hidden: the page's default filter shows running and remote
        members, and a long-lived mesh is mostly ended ones. Building what the
        reader cannot see is not free -- ``pending`` and ``owed`` walk the
        message log per member, so the cost is members times messages. On
        mesh-0826 (251 members, 27708 messages) that was 4.1s per request,
        against a view that polls every 5 seconds (measured 2026-09-20).

        So the filter is applied here rather than in the reader. The counts
        are taken over every member either way -- a filter bar that cannot
        say what it is hiding is worse than no filter. The default is
        :data:`DEFAULT_MEMBER_STATE` (``current``); ``state="all"`` is the
        whole roster and must be asked for.
        """
        members = []
        lineage = self._local_lineage(mesh)
        counts = {
            "all": 0, "current": 0, "running": 0, "remote": 0, "hold": 0,
            "delayed": 0, "failed": 0, "killed": 0, "paused": 0, "archived": 0,
            "missing": 0,
        }
        chosen: Dict[str, str] = {}
        for handle in sorted(mesh.members):
            m = mesh.members[handle]
            category = self._member_category(mesh, m)
            counts["all"] += 1
            if category in counts:
                counts[category] += 1
            if category in CURRENT_CATEGORIES:
                counts["current"] += 1
            if member_in_state(category, state):
                chosen[handle] = category

        def raw_parent(handle: str) -> Optional[str]:
            m = mesh.members.get(handle)
            if m is None:
                return None
            if self._is_local(mesh, m):
                return lineage.get(handle)
            return mesh.remote_lineage.get(handle)

        def sent_parent(handle: str) -> Optional[str]:
            # The nearest ancestor this answer carries. A filtered-out member
            # in the middle of a chain (an ended mid lead) is stepped over,
            # so lead -> mid(killed) -> kid reads kid.parent == lead under
            # the current default: a parent the reader cannot see would cut
            # the lineage cflow's responders walk (claunch-cj2th review).
            seen = {handle}
            parent = raw_parent(handle)
            while parent and parent in mesh.members and parent not in seen:
                if parent in chosen:
                    return parent
                seen.add(parent)
                parent = raw_parent(parent)
            return None

        for handle, category in chosen.items():
            # Ours is derived on the spot; everyone else's is what their
            # daemon last told us. A parent that has since left reads as no
            # parent at all — the same rule the session tree uses for a
            # dangling one, so a departure cannot leave an edge pointing at
            # nobody. One this answer leaves out is folded to the nearest
            # ancestor it does carry (`sent_parent`).
            members.append(self._member_row(
                mesh, handle, category, sent_parent(handle),
                skip_usage=skip_usage,
            ))
        peers = self._peer_rows(mesh)
        requests = [] if mesh.primary else self._join_request_rows(mesh)
        # Who the asking session is, resolved here rather than guessed by the
        # reader. `None` is a real answer — "this daemon has no member for
        # that session" — and is what a caller must report; it is not the
        # same as not having asked, which is what an absent `session` gets.
        you = self.member_for_session(mesh, session) if session else None
        return {
            "name": mesh.name,
            "address": self.address(mesh),
            "wire_name": mesh.wire_name,
            "origin": mesh.origin or None,
            "project": mesh.project or projects.DEFAULT,
            "created_at": mesh.created_at,
            **({"parent_channel": list(mesh.parent_channel)} if mesh.parent_channel else {}),
            "primary": mesh.primary or None,
            "authority": mesh.authority or None,
            "self": mesh.me or None,
            "epoch": mesh.authority_epoch,
            "you": you.handle if you else None,
            "members": members,
            # Over every member, not the shown ones: what the bar is hiding
            # is exactly what these are for.
            "member_counts": counts,
            "member_state": state,
            "messages": len(mesh.messages),
            "provisional": len(mesh.provisional),
            "peers": peers,
            "links": self.edge_table(mesh),
            # The member graph, one layer up from `links`: who may message
            # whom. Every pair is listed with its state — see
            # Mesh.member_edge_table on why the cut set alone is not enough.
            "member_links": (
                mesh.member_edge_snapshot if defer_links else mesh.member_edge_table
            )(None if state == "all" else [m["handle"] for m in members]),
            # The strategy behind member_links: its rule's name and the
            # exceptions (a few entries, not a table).
            "link_strategy": self._link_strategy_view(mesh),
            "requests": requests,
            # Who may discover it: owner side only (a mirror publishes
            # nothing — discovery is one hop from the owner).
            "visibility": mesh.visibility if not mesh.primary else None,
            "offers": sorted(mesh.offers) if not mesh.primary else [],
            "policy": mesh.policy,
            # Which delivery preset the policy's delivery block equals, or
            # "custom" (claunch-trh9f.6) -- the mesh page's preset badge.
            "delivery_preset": delivery_strategy.mesh_preset_of(mesh.policy.get("delivery")),
            # A summary only — the stance prose is fetched on demand from
            # /api/mesh/<name>/roles, so the 2s dashboard poll stays cheap.
            "roles": {
                "version": mesh.roles_version,
                "custom": mesh.roles_doc is not None,
                "default": mesh.roleset.default,
                "names": sorted(mesh.roleset.roles),
                "is_authority": not mesh.primary,
            },
        }

    def _asleep(self, name: str) -> bool:
        """Whether session ``name`` is held or being woken from a hold.

        Either way a message for it is delivered: the delivery pass wakes a
        held record (:meth:`_deliver_to`), and a waking one is briefly absent
        from the registry while its respawn runs, which must not read as
        ``missing``.
        """
        if getattr(self.manager, "is_waking", lambda _n: False)(name):
            return True
        try:
            session = self.manager.get(name)
        except ManagerError:
            return False
        return bool(session.exited and getattr(session, "held_at", None))

    def _reachability(self, mesh: Mesh, member: Member) -> str:
        if not self._is_local(mesh, member):
            return (
                "remote-connected" if self.relay_connected() else "remote-disconnected"
            )
        # Its own word, so readers that treat ``exited`` as gone (the cflow
        # responder pool, the CLI roster) keep a held member reachable.
        if self._asleep(member.session):
            return "held"
        try:
            session = self.manager.get(member.session)
        except ManagerError:
            return "missing"
        return "exited" if session.exited else session.status()

    def member_category(self, mesh: Mesh, member: Member) -> str:
        """Which lifecycle partition a member is in — the public name.

        The routes that narrow a roster by ``state`` ask this; the word and
        the rule are :meth:`_member_category`'s, so there is one definition
        of what "killed" means whoever is asking.
        """
        return self._member_category(mesh, member)

    def _member_category(self, mesh: Mesh, member: Member) -> str:
        """Which lifecycle partition a member is in, for the roster's filter.

        A local member gets the same answer the session rail gets, from the
        same function (:func:`session.session_category`), so one record cannot
        be filed as killed on one page and archived on another.

        The other two words are the cases a session cannot be in, and they are
        not guesses. ``missing`` means the record is gone entirely. ``remote``
        means another daemon's member: our copy of its liveness comes from the
        activity report, which skips exited sessions, so a dead remote member
        is indistinguishable from a live one here. Calling it dead would hide
        a member that may be working, so a filter that drops killed records
        keeps ``remote`` — the roster would otherwise be least trustworthy
        exactly where it is least able to check.
        """
        if not self._is_local(mesh, member):
            return "remote"
        try:
            session = self.manager.get(member.session)
        except ManagerError:
            return "missing"
        return session_category(session)

    # ------------------------------------------------------------------ #
    # delivery worker
    # ------------------------------------------------------------------ #
    def _ensure_worker(self, name: str) -> None:
        if not self._started or name in self._workers:
            return
        self._workers[name] = asyncio.ensure_future(self._worker(self._meshes[name]))

    @staticmethod
    def _delivery_key(mesh: Mesh) -> tuple:
        """What a delivery pass assumes has not changed between two ticks.

        The spend this answers (claunch-0mgbu): on the ``claunch`` mesh the
        roster is 4,540 members while the log grows by two messages a minute,
        so nearly every pass over it can only re-learn that there is nothing
        to deliver.

        Read as a whole, not by length alone. ``next_seq`` moves on every
        message appended here; ``len`` moves on one a guest's sync appends,
        whose sequence the authority owns; and the tail's id is what catches
        the tick that appends one message while another leaves the list --
        the length is unchanged then, and a pass skipped on the length alone
        would hold the new message a tick. ``_Roster.epoch`` is the
        process-wide count of roster changes, so the members who can be
        delivered to at all (a join, a leave, a rename) change it.

        ``provisional`` is part of the log for this purpose (claunch-0mgbu
        review): :meth:`Mesh.pending` hands its entries to delivery exactly
        like sequenced ones, and the fast path (:meth:`peer_deliver_accept`)
        parks a message there without touching ``messages``, ``next_seq`` or
        the roster. A key that read only the sequenced log would hold that
        message for up to ``_QUIET_PASS``. Its own length and tail id are
        read for the same reason the log's are: a fold and an append inside
        one tick leaves the count alone.

        ``def_rev`` is the definition revision -- a join, a rename, a policy
        or link change, and on a mirror the roster a sync adopts wholesale
        (:meth:`peer_sync_accept`). Those are the changes that alter what
        delivery would do to a member whose row is otherwise the same.

        ``lineage_rev`` is the other half of that (claunch-0mgbu.1): reach is
        computed from the live session tree, so a re-parent, an escalation,
        an adoption or a detach changes what delivery would do while the
        document is untouched -- and a move under a parent whose edge is
        already open writes no link row at all, so ``def_rev`` cannot carry
        it. Without this axis the newly deliverable broadcast waited for the
        periodic pass, up to ``_QUIET_PASS``.

        What it deliberately leaves out: the session registry. Counting
        sessions here would put every session created or dropped on THIS
        daemon, on any mesh, back to a full roster pass. A member whose
        terminal comes back without touching the roster (a crash respawn, not
        a held member's wake -- that one says it is owed and is revisited
        every tick) is caught by :meth:`_respawned` instead, which the worker
        asks every tick about the gone members that have messages waiting
        (claunch-84jcd.1). A gone member with nothing waiting, and a member
        that turns local, are still left to the periodic pass, up to
        ``_QUIET_PASS``: the ticks between full passes revisit only the owed
        members (claunch-5m8qt).
        """
        log_msgs = mesh.messages
        tail = str(log_msgs[-1].get("id") or "") if log_msgs else ""
        fast = mesh.provisional
        fast_tail = str(fast[-1].get("id") or "") if fast else ""
        return (mesh.next_seq, len(log_msgs), tail, len(fast), fast_tail,
                _Roster.epoch, mesh.def_rev, mesh.lineage_rev,
                len(mesh.members))

    async def _worker(self, mesh: Mesh) -> None:
        # The state the last full pass looked at and when it ran
        # (claunch-0mgbu), and the members that pass left owed
        # (claunch-5m8qt). A tick whose key is still ``pass_key`` inside
        # ``_QUIET_PASS`` visits only ``owed`` -- nobody, when nothing is owed.
        pass_key: Optional[tuple] = None
        pass_at = 0.0
        owed: List[str] = []
        # Parked (claunch-84jcd): no timeout on the wait below, so a mesh
        # nobody here can be delivered to costs nothing per tick. The event
        # is set by an append or by :meth:`_park_sweeper`.
        parked = False
        try:
            while True:
                try:
                    await asyncio.wait_for(
                        mesh.wake.wait(), timeout=None if parked else _POLL
                    )
                    mesh.wake.clear()
                except asyncio.TimeoutError:
                    pass
                if parked:
                    parked = False
                    self._parked.pop(mesh.name, None)
                    # A session coming back moves nothing in the key, so the
                    # tick after a park is a full pass whatever the key says.
                    pass_key = None
                if time.monotonic() - mesh.last_append < self.settle:
                    continue  # burst still settling; coalesce
                key_started = time.monotonic()
                key = self._delivery_key(mesh)
                key_ms = (time.monotonic() - key_started) * 1000.0
                # Nothing appended since the last full pass and no roster
                # change: a member that pass found nothing owed for can only
                # re-learn that, so only the members it left owed are visited
                # again (claunch-5m8qt) -- on the claunch mesh one busy
                # recipient used to buy a visit to all 4,800 members every
                # tick. Any append or roster change moves the key and buys a
                # full pass on the next tick, and _QUIET_PASS still buys one
                # for the state changes no counter sees. Only the visits are
                # narrowed -- the peer duties below run on every tick.
                full = (pass_key != key
                        or time.monotonic() - pass_at >= _QUIET_PASS
                        or self._respawned(mesh))
                if full or owed:
                    handles = list(mesh.members) if full else owed
                    # Taken BEFORE the pass: a stranded report is itself an
                    # append, and a key read after it would differ from every
                    # later tick's and never skip again.
                    owed = await self._delivery_pass(
                        mesh, handles, key_started, key_ms
                    )
                    if full:
                        pass_key = key
                        pass_at = time.monotonic()
                if mesh.rename_notice and self.peer_transport is not None:
                    try:
                        await self._flush_rename_notice(mesh)
                    except Exception:  # noqa: BLE001
                        log.exception("mesh %r: rename notice failed", mesh.name)
                if mesh.primary:
                    # Peer duties: drain the outbox toward the authority and,
                    # while that is stuck, keep retrying the direct pushes.
                    # The policy engine deliberately does NOT run here — it
                    # lives on the authority.
                    if self.peer_transport is not None:
                        try:
                            await self._flush_upstream(mesh)
                        except Exception:  # noqa: BLE001
                            log.exception(
                                "mesh %r: upstream flush failed", mesh.name
                            )
                        try:
                            await self._flush_fast(mesh)
                        except Exception:  # noqa: BLE001
                            log.exception(
                                "mesh %r: fast-path flush failed", mesh.name
                            )
                    continue
                if self.peer_transport is not None:
                    for machine in list(mesh.links):
                        try:
                            await self._flush_guest(mesh, machine)
                        except Exception:  # noqa: BLE001
                            log.exception(
                                "mesh %r: guest flush to %r failed",
                                mesh.name, machine,
                            )
                    try:
                        await self._flush_grants(mesh)
                    except Exception:  # noqa: BLE001
                        log.exception(
                            "mesh %r: grant flush failed", mesh.name
                        )
                try:
                    self._response_watch_tick(mesh)
                except Exception:  # noqa: BLE001 -- sender notices must not stall delivery
                    log.exception("mesh %r: response watch tick failed", mesh.name)
                try:
                    await mesh_policy.tick(self, mesh)
                except Exception:  # noqa: BLE001 — a policy bug must not stall delivery
                    log.exception("mesh %r: policy tick failed", mesh.name)
                if not owed and self._parkable(mesh):
                    parked = True
                    self._parked[mesh.name] = self._delivery_key(mesh)
        except asyncio.CancelledError:
            self._parked.pop(mesh.name, None)

    def _respawned(self, mesh: Mesh) -> bool:
        """Whether a member held for respawn has a live session again
        (claunch-84jcd.1).

        Reads only :attr:`Mesh._held_for_respawn` -- the gone members with
        messages waiting -- so a mesh with thousands of exited members and
        nothing addressed to them pays nothing here.
        """
        for handle in mesh._held_for_respawn:
            member = mesh.members.get(handle)
            if member is None:
                continue
            try:
                session = self.manager.get(member.session)
            except ManagerError:
                continue
            if not session.exited:
                return True
        return False

    def _parkable(self, mesh: Mesh) -> bool:
        """Whether ``mesh``'s worker has nothing a tick could do until an
        event the sweeper sees (claunch-84jcd).

        True when every member is local and none has a live session (gone or
        exited), and nothing on the mesh is waiting on the clock: no peer
        link or mirror duty, no rename notice, no fast-path entry, no
        response watch, and no burst still settling. The worker's own
        ``owed`` list is the caller's to check. A held session is live: its
        wake comes from delivery, so its mesh keeps ticking.

        :func:`mesh_policy.tick` skips an exited or missing session, and
        :meth:`_response_watch_tick` has dropped the watches on exited
        recipients by the time this runs (it runs first), so neither has
        work left on a mesh this answers true for.
        """
        if (mesh.primary or mesh.links or mesh.pending_grants
                or mesh.rename_notice or mesh.provisional
                or mesh.response_watches):
            return False
        if time.monotonic() - mesh.last_append < self.settle:
            return False
        for member in mesh.members.values():
            if not self._is_local(mesh, member):
                return False
            try:
                session = self.manager.get(member.session)
            except ManagerError:
                continue
            if not session.exited:
                return False
        return True

    async def _park_sweeper(self) -> None:
        """Wake the parked workers whose mesh changed (claunch-84jcd).

        One coroutine in place of one 1 s poll per parked mesh: on a loop
        stall only this wakes, instead of every parked worker's timeout at
        once. A key that moved (an append, a join, a roster or lineage
        change) or a member whose session is live again wakes the worker;
        its next tick is a full delivery pass.
        """
        try:
            while True:
                await asyncio.sleep(_PARK_SWEEP)
                for name, key in list(self._parked.items()):
                    mesh = self._meshes.get(name)
                    if mesh is None:
                        self._parked.pop(name, None)
                        continue
                    try:
                        moved = (self._delivery_key(mesh) != key
                                 or not self._parkable(mesh))
                    except Exception:  # noqa: BLE001 -- one mesh must not stop the sweep
                        log.exception("mesh %r: park check failed", name)
                        moved = True
                    if moved:
                        self._parked.pop(name, None)
                        mesh.wake.set()
        except asyncio.CancelledError:
            pass

    async def _delivery_pass(
        self, mesh: Mesh, handles: List[str], started: float, key_ms: float
    ) -> List[str]:
        """Visit ``handles`` in order; return the local ones still owed.

        One record per pass, so a slow one can say which part of it was slow
        and how much input it held (claunch-0ephi.23). Only a slow pass is
        written out. A handle that has left the roster is passed over.
        """
        cost = _PassCost(
            members=len(mesh.members),
            entries=len(mesh.messages),
            provisional=len(mesh.provisional),
        )
        cost.started = started
        cost.key_ms = key_ms
        owed: List[str] = []
        for handle in handles:
            member = mesh.members.get(handle)
            filter_started = time.monotonic()
            local = member is not None and self._is_local(mesh, member)
            cost.filter_ms += (time.monotonic() - filter_started) * 1000.0
            if not local:
                continue
            cost.local += 1
            visit_started = time.monotonic()
            try:
                if await self._deliver_to(mesh, member, cost=cost):
                    owed.append(handle)
            except Exception:  # noqa: BLE001 — one member must not stall the mesh
                log.exception(
                    "mesh %r: delivery to %r failed", mesh.name, handle
                )
                owed.append(handle)  # unknown state: keep visiting
            finally:
                visit_ms = (time.monotonic() - visit_started) * 1000.0
                cost.deliver_ms += visit_ms
                if visit_ms > cost.slowest_ms:
                    cost.slowest_ms = visit_ms
                    cost.slowest = handle
        elapsed_ms = (time.monotonic() - cost.started) * 1000.0
        if elapsed_ms >= _SLOW_PASS_MS:
            self._log_pass(mesh, cost, elapsed_ms)
        return owed

    @staticmethod
    def _log_pass(mesh: Mesh, cost: _PassCost, elapsed_ms: float) -> None:
        """Write one slow delivery pass with its segments and input sizes.

        The sample the issue was opened on was a multi-second freeze whose
        frames put ``_deliver_to`` in one of five and one of two, so the
        reader needs both halves of the answer from one line: what the pass
        spent where (``key``/``filter``/``deliver`` and inside a visit
        ``pending``/``gates``/``typing``/``append``/``stranded``) and what it
        was looking at (members, local members, candidates, recipients, log
        entries, provisional). ``own`` is everything else the pass spent --
        loop bookkeeping and this instrumentation's clock reads -- so the
        cost of measuring is separated from the cost of delivering.
        """
        log.warning(
            "mesh %r: slow delivery pass %.1f ms -- key %.2f filter %.2f "
            "deliver %.2f (pending %.2f gates %.2f typing %.2f append %.2f "
            "stranded %.2f) own %.2f ms; members %d local %d candidates %d "
            "recipients %d entries %d provisional %d slowest %r %.1f ms",
            mesh.name, elapsed_ms, cost.key_ms, cost.filter_ms,
            cost.deliver_ms, cost.pending_ms, cost.gate_ms, cost.type_ms,
            cost.append_ms, cost.stranded_ms, cost.own_ms(elapsed_ms),
            cost.members, cost.local, cost.candidates, cost.recipients,
            cost.entries, cost.provisional, cost.slowest, cost.slowest_ms,
        )

    async def _report_stranded(
        self, mesh: Mesh, member: Member, pending: List[dict], state: str
    ) -> None:
        """Tell the senders of ``pending`` that ``member`` cannot read them.

        The send-time notice (:func:`stranded_notice`) covers the sender who
        is standing right there; this covers the other order of events — the
        message was accepted into a live terminal and the terminal died
        before delivery. Nobody is holding a result to read in that case, so
        the daemon has to go and say it.

        Exactly one report per death PER SENDER. The delivery worker runs
        every few seconds and a stranded backlog never drains on its own, so
        anything less than a latch is a message every tick forever — but a
        latch on the dead member alone told the first sender and left every
        later one in the silence this exists to break. So the latch records
        WHO has been told, and a sender not in it is told once. The record
        persists with delivery cursors across daemon restarts and clears
        when the session comes back (see :meth:`_deliver_to`), which makes
        a second death reportable. Only explicitly addressed messages count;
        wildcard broadcasts remain queued without generating these reports.

        Sent as ``fyi`` from the policy handle, like a stall warning: the
        senders are being told something, not asked for anything, and an
        answer here would only be owed back to a daemon.
        """
        told = mesh.stranded_told.get(member.handle, [])
        # General broadcasts do not establish a delivery obligation to each
        # absent member. Keep their mail queued, but do not notify the author.
        pending = [m for m in pending if m.get("to") != "*"]
        # Only members can be messaged back. An external sender (the operator
        # at a dashboard, or the policy engine itself) has no terminal in this
        # mesh, and a self-report would be a daemon talking to itself.
        senders = sorted(
            {
                str(m.get("from") or "")
                for m in pending
                if str(m.get("from") or "") in mesh.members
                and str(m.get("from") or "") != member.handle
            }
        )
        fresh = [s for s in senders if s not in told]
        if not fresh:
            return
        held = stranded_notice(
            [{"handle": member.handle, "session": member.session, "state": state}]
        )
        for sender in fresh:
            waiting = sum(m.get("from") == sender for m in pending)
            body = (
                f"{member.handle} is not reading you: {held} "
                f"{waiting} message(s) of yours are waiting there."
            )
            try:
                self._send_core(mesh, mesh_policy.POLICY_SENDER, [sender], body,
                                external=True, type="fyi")
            except MeshError as exc:
                log.debug("mesh %r: stranded report failed: %s", mesh.name, exc)
                continue
            told = [*told, sender]
            mesh.stranded_told[member.handle] = told
            self._persist_cursors(mesh)
            self._flush_guests_soon(mesh)
            log.info(
                "mesh %r: told %s that %r (session %r) is %s with %d message(s) held",
                mesh.name, sender, member.handle, member.session, state, waiting,
            )

    def _delivery_origins(self, mesh: Mesh, msgs: List[dict]) -> Dict[str, str]:
        """Which daemon each sender in this batch speaks from, "" for ours.

        The block is composed on the daemon the RECIPIENT runs on, so asking
        :meth:`_is_local` about the SENDER already answers "same daemon as the
        reader". That answer is worth carrying because it decides what the
        reader may assume about a peer before it replies: a member on this
        daemon shares the filesystem, the git objects and the board, and one
        on another daemon shares only the relay, which is the difference
        between reading its checkout directly and going through ``peer_file``.
        A sender with no member row is an external send — the operator at the
        dashboard — and is left out rather than guessed at.
        """
        out: Dict[str, str] = {}
        for m in msgs:
            handle = str(m.get("from") or "")
            if not handle or handle in out:
                continue
            member = mesh.members.get(handle)
            if member is None:
                continue
            out[handle] = (
                "" if self._is_local(mesh, member)
                else (member.machine or "?")
            )
        return out

    async def _deliver_to(
        self, mesh: Mesh, member: Member, *, force: bool = False,
        cost: Optional[_PassCost] = None,
    ) -> bool:
        """Type what ``member`` is owed, if anything is deliverable now.

        True means the visit was *inconclusive for a live recipient*: the
        message is still owed and a later pass may be able to type it (the
        block is waiting on the member's turn, the batching window, the
        pacing gap, a human's hold, or a paste that did not land). The
        delivery worker keeps the members that say that on its owed list and
        revisits them, and only them, every tick while the delivery key holds
        (claunch-0mgbu, claunch-5m8qt). False also covers the cases no later
        pass changes on its own: nothing addressed to the member, an
        acknowledgement taken on record, and a member whose terminal is gone
        -- that one is woken or reported, is not on the owed list, and, when
        messages wait for it, goes on :attr:`Mesh._held_for_respawn`, so the
        tick its session is live again is a full pass (claunch-84jcd.1).

        ``cost`` is the running :class:`_PassCost` of the pass this visit is
        part of (claunch-0ephi.23). Omitted by every other caller -- the
        forced delivery behind ``flush_session`` and tests -- so a visit that
        no slow pass is watching pays nothing for the timers.
        """
        try:
            session: Optional[AnySession] = self.manager.get(member.session)
        except ManagerError:
            session = None  # removed; hold the cursor, deliver on rejoin/respawn
        gone = session is None or session.exited
        log_shape = (len(mesh.messages), len(mesh.provisional))
        if gone and not force and mesh._stranded_scan.get(member.handle) == log_shape:
            return False  # nothing appended since the last look at this dead member
        if cost is not None:
            scan_started = time.monotonic()
        pending = mesh.pending(member.handle)
        if cost is not None:
            scan_ended = time.monotonic()
            cost.pending_ms += (scan_ended - scan_started) * 1000.0
            cost.candidates += len(pending)
            if pending:
                cost.recipients += 1
            gate_started = scan_ended
        if not pending:
            # This scan has established that nothing in the log up to here is
            # for this member, and nothing turns into a pending message for it
            # later: a member joins already caught up (``join`` stamps its
            # cursor at the end of the log), so a backlog is never replayed
            # for it, not even when its edges change. Leaving the cursor
            # behind meant every pass re-walked the same messages, for every
            # member, for as long as nobody addressed it -- which on a mesh
            # with hundreds of members is most of them. The cursor is not
            # persisted here: it is an optimisation, and a daemon that reads
            # the older number back simply re-walks once.
            mesh.cursors[member.handle] = len(mesh.messages)
        if (
            pending
            and (not gone or self._asleep(member.session))
            and self._record_acks_as_receipt(mesh, member, pending)
        ):
            # Nothing but acknowledgements on a mesh that keeps receipts on
            # record: taken as read without a paste, a turn, or a wake-up.
            if cost is not None:
                cost.gate_ms += (time.monotonic() - gate_started) * 1000.0
            return False
        if gone and pending and self._asleep(member.session):
            # A held recipient is not gone, only asleep (claunch-5l35i): wake
            # it, and the pass after the respawn delivers as usual. No
            # stranded report -- nobody is waiting on a closed terminal.
            # Owed: the respawn is what the next visit is for, and it does
            # not change any counter the delivery key reads.
            self.manager.wake_soon(member.session, by="mesh")
            if cost is not None:
                cost.gate_ms += (time.monotonic() - gate_started) * 1000.0
            return True
        if gone:
            if cost is not None:
                stranded_started = time.monotonic()
            if pending:
                mesh._held_for_respawn.add(member.handle)
                # Hold until respawn (same name, same cursor) — and tell
                # whoever is waiting on this member, ONCE. Holding is right;
                # holding in silence is what lets a sender spend its next ten
                # turns talking to a terminal that closed an hour ago.
                await self._report_stranded(
                    mesh, member, pending,
                    "missing" if session is None else "exited",
                )
            else:
                mesh._held_for_respawn.discard(member.handle)
                mesh._first_pending.pop(member.handle, None)
            # Stamped AFTER the report: the report is itself an append, and
            # counting it would buy exactly one more full rescan per death.
            mesh._stranded_scan[member.handle] = (
                len(mesh.messages), len(mesh.provisional)
            )
            if cost is not None:
                stranded_ms = (time.monotonic() - stranded_started) * 1000.0
                cost.stranded_ms += stranded_ms
                # The same span, minus the gone branch, is the eligibility
                # work this visit did before it got there.
                cost.gate_ms += max(
                    0.0, (time.monotonic() - gate_started) * 1000.0 - stranded_ms
                )
            return False
        mesh._stranded_scan.pop(member.handle, None)
        mesh._held_for_respawn.discard(member.handle)
        # Seeing a live recipient re-arms warnings even when its queue is empty.
        # The cursor goes in the same line: the pass that found nothing owed
        # for it above advanced that position without writing it, and this is
        # the write it already pays for (claunch-ddewf.1 keeps the position
        # the memory carries, not only the table that triggered the write).
        if mesh.stranded_told.pop(member.handle, None) is not None:
            if cost is not None:
                append_started = time.monotonic()
            self._persist_cursors(mesh, changed={
                "stranded_told": [member.handle],
                "members": [member.handle],
            })
            if cost is not None:
                cost.append_ms += (time.monotonic() - append_started) * 1000.0
        if not pending:
            mesh._first_pending.pop(member.handle, None)
            if cost is not None:
                cost.gate_ms += (time.monotonic() - gate_started) * 1000.0
            return False
        assert session is not None
        # ``force`` is a human at the dashboard saying "type it in now" (see
        # :meth:`flush_session`). It drops THIS gate — the gate exists to keep
        # an automated paste out of a running turn, and waiting that out is
        # exactly what the operator is declining to do — and it is carried
        # into :meth:`Session.deliver` as well, because a button that answers
        # "still waiting" is a button that did nothing. What it buys there is
        # narrow and stated in that docstring: a short keyboard wait instead
        # of a long one, and an unsent line submitted ahead of the delivery
        # rather than the delivery refusing to land behind it. The paste is
        # still assembled the same way; nothing about arriving intact is
        # skipped, because no impatience makes that safe.
        #
        # A live keyboard is held exactly like a running turn: the human is
        # mid-composition, and their thinking pauses outlast the idle
        # threshold, so the screen alone would call this moment deliverable.
        #
        # A hold a PERSON set is checked first and separately, because it is
        # the one hold with no timeout: the gate below gives up after
        # ``busy_hold`` and types in anyway, which is right for a guess drawn
        # from timing and wrong for somebody who said "not into this
        # terminal". ``force`` still wins — that is the same person at the
        # same dashboard pressing "deliver now", and a hold you can no longer
        # get out of is a trap, not a setting.
        if not force and session.delivery_held():
            if cost is not None:
                cost.gate_ms += (time.monotonic() - gate_started) * 1000.0
            return True  # held by a human until they say otherwise
        # The batching window (delivery strategy ``window``, claunch-2ybw3.6):
        # a block whose strategy is a window waits until its oldest message
        # has been pending ``window_secs``, so what arrives meanwhile rides
        # the same paste and the same turn. Ahead of the idle-gate because it
        # is the longer wait and the one a policy asked for; a block carrying
        # a question or a decision never resolves to a window at all.
        types = [msg_type_for(m, member.handle) for m in pending]
        role = getattr(member, "role", "") or ""
        strategy = delivery_strategy.resolve_mesh(mesh.policy, types, role)
        window = self._window_gate(mesh, member, pending, strategy, force)
        if window is None:
            if cost is not None:
                cost.gate_ms += (time.monotonic() - gate_started) * 1000.0
            return True  # window: still collecting this recipient's block
        if not force and (
            session.status() != STATUS_IDLE or session.keyboard_busy()
        ):
            # A block the window held starts its idle wait when the window
            # ends: ``busy_hold`` bounds how long a deliverable block waits
            # for a running turn, and the window's own wait is not that.
            held = time.monotonic() - window.get(
                "idle_from",
                mesh._first_pending.get(member.handle, time.monotonic()),
            )
            if held < self.busy_hold:
                if cost is not None:
                    cost.gate_ms += (time.monotonic() - gate_started) * 1000.0
                return True  # idle-gate: don't interleave with a running turn
        # Pacing, and deliberately LAST of the automatic gates: it is the one
        # that still binds after the idle-gate has given up and decided to
        # type into a running turn. That is the whole point — ``busy_hold``
        # bounds how long one message waits, and nothing before this bounded
        # how OFTEN a terminal is written to. Everything pending goes in one
        # block, so the wait is never lost work: it is the next burst
        # coalescing into the block after this one instead of arriving as
        # three separate interruptions.
        #
        # ``force`` drops it like every other automatic gate — the operator
        # pressing "deliver now" is declining exactly this wait.
        if not force:
            gap = self.paced_for(mesh, member.handle)
            if gap > 0:
                if cost is not None:
                    cost.gate_ms += (time.monotonic() - gate_started) * 1000.0
                return True  # paced: the last delivery to this terminal is recent
        if cost is not None:
            cost.gate_ms += (time.monotonic() - gate_started) * 1000.0
            type_started = time.monotonic()
        block = format_delivery(
            mesh.name, member.handle, pending,
            origins=self._delivery_origins(mesh, pending),
            policy=mesh.policy,
        )
        # What the delivery strategy resolver needs to know about this block
        # (claunch-2ybw3.1): the types the recipient experiences, the policy,
        # the recipient's role, and when the oldest message started waiting.
        first = mesh._first_pending.get(member.handle)
        since = time.time() - (time.monotonic() - first) if first is not None else None
        # "deliver now" (force) is the operator's own press, a person's wake.
        with delivery_wake("message" if force else "mesh"), \
                delivery_strategy.delivery_context(
                    source="mesh", policy=mesh.policy, types=types,
                    role=role, messages=len(pending), since=since,
                    **{k: v for k, v in window.items() if k != "idle_from"}):
            delivered = await session.deliver(block, force=force)
        if cost is not None:
            cost.type_ms += (time.monotonic() - type_started) * 1000.0
        if not delivered:
            return True  # undelivered: hold the cursor, the next tick retries
        if cost is not None:
            append_started = time.monotonic()
        self._mark_delivered(mesh, member, pending)
        receipt_keys = self._record_receipts(mesh, member.handle, pending)
        watch_keys = self._watch_delivered_responses(mesh, member.handle, pending)
        self._note_delivered(member, pending)
        now = time.monotonic()
        st = mesh.activity.setdefault(member.handle, {"anchor": now})
        st["last_delivered"] = now
        # Only a reply-*expecting* delivery arms the heartbeat: draining
        # fyi/ack traffic leaves the member owing nothing (interconnect's
        # expects_reply contract). Sectioned messages count per recipient.
        if any(
            expects_reply(msg_type_for(m, member.handle), mesh.policy)
            for m in pending
        ):
            st["last_asked"] = now
        # One journal line for the three tables this delivery moved, instead
        # of rewriting every cursor, receipt and watch on the mesh
        # (claunch-ddewf.1): the write still happens now, it is just small.
        self._persist_cursors(mesh, changed={
            "members": [member.handle],
            "receipts": receipt_keys,
            "response_watches": watch_keys,
        })
        if cost is not None:
            cost.append_ms += (time.monotonic() - append_started) * 1000.0
        log.info(
            "mesh %r: delivered %d message(s) to %r (session %r)",
            mesh.name, len(pending), member.handle, member.session,
        )
        return False

    def _note_delivered(self, member: Member, pending: List[dict]) -> None:
        """Tell :attr:`delivered_hooks` what was just typed into ``member``'s
        terminal: each message's id, sender, the type this recipient got
        (a sectioned message may carry its own) and its body -- the first line
        of a body is where a typed signal lives (``landing: rebase <sha>``,
        claunch-az237.20). A failing hook is logged and never undoes the
        delivery."""
        if not self.delivered_hooks:
            return
        msgs = [{"id": m.get("id"), "from": m.get("from"),
                 "type": msg_type_for(m, member.handle),
                 "body": recipient_body(m, member.handle)} for m in pending]
        for hook in list(self.delivered_hooks):
            try:
                hook(member.session, msgs)
            except Exception:
                log.exception("mesh delivered hook failed for %r", member.session)

    def _mark_delivered(self, mesh: Mesh, member: Member, pending: List[dict]) -> None:
        """Move ``member``'s cursor past ``pending`` -- everything it had
        waiting. The caller persists."""
        mesh.cursors[member.handle] = len(mesh.messages)
        # Fast-path arrivals are not in the log yet, so the cursor cannot
        # cover them: remember their ids until the sequenced copy has been
        # folded in behind the cursor.
        delivered = set(mesh.delivered_ids.get(member.handle) or ())
        delivered.update(m["id"] for m in pending if m.get("id"))
        ahead = {m.get("id") for m in mesh.messages[mesh.cursors[member.handle]:]}
        ahead.update(m.get("id") for m in mesh.provisional)
        mesh.delivered_ids[member.handle] = delivered & ahead
        mesh._first_pending.pop(member.handle, None)
        mesh._window_release.pop(member.handle, None)
        for m in pending:
            mesh._answers_ask.pop(str(m.get("id") or ""), None)

    def _record_acks_as_receipt(
        self, mesh: Mesh, member: Member, pending: List[dict]
    ) -> bool:
        """Take a block holding nothing but acks on record instead of typing
        it in (delivery strategy ``receipt`` on type ``ack``).

        True when the block was absorbed: the cursor has moved past it, the
        delivery log has a ``receipt`` row counting the acks, and nothing was
        pasted -- no turn starts, pacing is not touched, a sleeping member is
        not woken. The acks stay in the mesh log, where ``mesh history``
        still shows them. False (and nothing done) for any other block, a
        mixed one included: that is typed in whole, acks and all.
        """
        if any(
            str(msg_type_for(m, member.handle) or "").strip().lower()
            not in delivery_strategy.RECEIPT_TYPES
            for m in pending
        ):
            return False
        res = delivery_strategy.resolve_mesh(
            mesh.policy, ["ack"], getattr(member, "role", "") or "")
        if res.applied != "receipt":
            return False
        first = mesh._first_pending.get(member.handle)
        waited = time.monotonic() - first if first is not None else 0.0
        self._mark_delivered(mesh, member, pending)
        delivery_strategy.record_receipt(
            member.session, mesh=mesh.name, recipient=member.handle,
            messages=len(pending),
            senders=[str(m.get("from") or "") for m in pending], waited=waited,
        )
        self._persist_cursors(mesh, changed={"members": [member.handle]})
        log.info(
            "mesh %r: recorded %d ack(s) for %r as received, not typed in",
            mesh.name, len(pending), member.handle,
        )
        return True

    def _window_gate(
        self, mesh: Mesh, member: Member, pending: List[dict],
        strategy: "delivery_strategy.Resolution", force: bool,
    ) -> Optional[dict]:
        """Whether the batching window lets ``member``'s block go now.

        ``None`` means hold it. Otherwise a dict of what the delivery record
        needs: empty when no window applies, else ``window_wait`` (seconds the
        window held the block), ``release`` (what ended the hold) and
        ``cap_hit``, plus ``idle_from`` for the idle-gate.

        The window ends early, and says so in ``release``, when holding would
        cost more than it saves:

        * ``reply`` -- a pending message answers (``reply_to``) a question the
          recipient itself asked. The asker is waiting on it, and the time to
          an answer is one of the things this strategy is measured against.
        * ``urgent`` -- a pending message came through ``urgent_send``.
        * ``cap`` -- the backlog is one short of ``backpressure.inbox_max``;
          one more message and senders would be refused at the door because
          of a wait the daemon chose.
        * ``force`` -- a person pressed "deliver now".
        """
        handle = member.handle
        if strategy.applied != "window":
            mesh._window_release.pop(handle, None)
            return {}
        now = time.monotonic()
        first = mesh._first_pending.get(handle)
        if first is None:
            first = mesh._first_pending[handle] = now
        kept = mesh._window_release.get(handle)
        if kept is not None and kept[0] == first:
            _first, released, why = kept
        else:
            why = self._window_release_reason(
                mesh, member, pending, now - first, strategy.window_secs, force)
            if why is None:
                return None
            released = now
            mesh._window_release[handle] = (first, released, why)
        out = {
            "window_wait": max(0.0, released - first),
            "release": why,
            "cap_hit": why == "cap",
        }
        # Only a block that waited the window out starts a fresh idle wait;
        # one let go early is wanted now.
        out["idle_from"] = released if why == "window" else first
        return out

    def _window_release_reason(
        self, mesh: Mesh, member: Member, pending: List[dict],
        waited: float, window_secs: float, force: bool,
    ) -> Optional[str]:
        if force:
            return "force"
        if waited >= window_secs:
            return "window"
        handle = member.handle
        for m in pending:
            ref = m.get(REF_KEY)
            if isinstance(ref, dict) and ref.get(URGENT_REF_KEY):
                return "urgent"
        if any(self._answers_own_ask(mesh, handle, m) for m in pending):
            return "reply"
        bp = self.backpressure(mesh)
        if bp["enabled"] and bp["inbox_max"] and len(pending) >= max(1, bp["inbox_max"] - 1):
            return "cap"
        return None

    def _answers_own_ask(self, mesh: Mesh, handle: str, msg: dict) -> bool:
        """Whether ``msg`` is a reply (``reply_to``) to an ``ask`` that
        ``handle`` sent."""
        target = str(msg.get("reply_to") or "")
        if not target:
            return False
        key = str(msg.get("id") or "")
        cached = mesh._answers_ask.get(key) if key else None
        if cached is not None:
            return cached
        found = False
        log_ = mesh.messages
        for k in range(len(log_) - 1, max(-1, len(log_) - 1 - _REPLY_LOOKBACK), -1):
            m = log_[k]
            if m.get("id") != target:
                continue
            asked_of = str(msg.get("from") or "")
            found = m.get("from") == handle and str(
                msg_type_for(m, asked_of) or ""
            ).strip().lower() == "ask"
            break
        if key:
            if len(mesh._answers_ask) > 512:
                mesh._answers_ask.clear()
            mesh._answers_ask[key] = found
        return found

    # ------------------------------------------------------------------ #
    # persistence
    # ------------------------------------------------------------------ #
    def _migrate_v2(self, mesh: Mesh, doc: Optional[dict] = None) -> None:
        """Fold retired primary/mirror state into the rank list (phase 7).

        An owner becomes rank 0 with its guests following in link order; a
        mirror keeps its primary at rank 0 and appends itself. ``load_all``
        runs before the uplink resolves our relay name, so this is called
        again from the ``machine`` setter — until then the v2 fragment just
        waits on the mesh.
        """
        if doc is not None:
            guests = doc.get("guests")
            link = doc.get("link")
            mesh._v2 = {
                "primary": str(doc.get("primary") or ""),
                "link": dict(link) if isinstance(link, dict) else None,
                "guests": {
                    str(k): dict(v) for k, v in (guests or {}).items()
                    if isinstance(v, dict)
                },
            }
        v2 = mesh._v2
        if not v2 or mesh.peers:
            return
        primary, link, guests = v2["primary"], v2["link"], v2["guests"]
        if primary:
            if link is None:
                log.warning(
                    "mesh %r: mirror of %r has no link credentials — unlinked",
                    mesh.name, primary,
                )
                mesh._v2 = None
                return
            if not mesh.me:
                return  # retry once the relay name lands
            peers = [primary, mesh.me]
            links = {primary: {**link, "enabled": True}}
        elif guests:
            if not mesh.me:
                return
            ordered = sorted(
                guests, key=lambda m: str(guests[m].get("created_at") or "")
            )
            peers = [mesh.me, *ordered]
            links = {m: {**guests[m], "enabled": True} for m in ordered}
        else:
            mesh._v2 = None  # purely local mesh: nothing to migrate
            return
        mesh.peers = peers
        for machine, link_doc in links.items():
            mesh.links.setdefault(machine, link_doc)
        # After the assignment above, and must not be moved before it: until
        # then `peers` is empty (this runs only when it is — see the guard at
        # the top), so `authority` would fall back to `mesh.me` and the
        # mirror branch would claim the primary's rows as ours.
        self._absolutize_roster(mesh)
        mesh._v2 = None
        log.info(
            "mesh %r: migrated federation state to rank order %s",
            mesh.name, mesh.peers,
        )
        self._persist_def(mesh)

    def _load(self, d: Path) -> Mesh:
        doc = json.loads((d / "mesh.json").read_text(encoding="utf-8"))
        mesh = Mesh(
            str(doc["name"]),
            created_at=str(doc.get("created_at") or ""),
            # The uplink resolves our relay name after load_all, so fall back
            # to the identity this directory was last written with — that is
            # what makes rank (and therefore `primary`) correct on reload.
            me=self.machine or str(doc.get("self") or ""),
            project=str(doc.get("project") or ""),
        )
        mesh.parent_channel = list(doc.get("parent_channel") or [])
        for entry in (doc.get("members") or {}).values():
            member = Member.from_dict(entry)
            mesh.members[member.handle] = member
        # Phase 7 always writes "peers" beside "links". A doc carrying
        # "links" *without* "peers" is retired v1 symmetric-federation
        # state, which is dropped rather than migrated (as it has been
        # since v2) — the two formats happen to share the key name.
        mesh.peers = [str(p) for p in (doc.get("peers") or []) if p]
        if mesh.peers:
            mesh.links = {
                str(k): dict(v) for k, v in (doc.get("links") or {}).items()
                if isinstance(v, dict)
            }
            mesh.pair_links = {
                str(k): dict(v)
                for k, v in (doc.get("pair_links") or {}).items()
                if isinstance(v, dict)
            }
        mesh.wire_requests = wire.load(doc.get("wire_requests"))
        self._load_link_strategy(mesh, doc, d)
        leases_path = d / "leases.json"
        if leases_path.is_file():
            try:
                mesh.leases = mesh_ops.LeaseRegistry.from_dict(
                    json.loads(leases_path.read_text(encoding="utf-8"))
                )
            except (OSError, ValueError):
                mesh.leases = mesh_ops.LeaseRegistry()
        try:
            mesh.authority_epoch = int(doc.get("authority_epoch") or 0)
        except (TypeError, ValueError):
            mesh.authority_epoch = 0
        self._migrate_v2(mesh, doc)
        if "origin" in doc:
            mesh.origin = str(doc.get("origin") or "")
        elif mesh.primary:
            # Written before addresses: a mirror knew only its primary, which
            # is its creator unless authority has moved since — the best
            # name there is, and the one a peer addresses it by.
            mesh.origin = mesh.primary
            mesh._origin_migrated = True
        if mesh.origin and (self._is_me(mesh.origin) or mesh.origin == mesh.me):
            mesh.origin = ""
        mesh.invites = {
            str(k): str(v) for k, v in (doc.get("invites") or {}).items()
        }
        visibility = str(doc.get("visibility") or "private")
        mesh.visibility = visibility if visibility in VISIBILITIES else "private"
        mesh.offers = {
            str(k): dict(v) for k, v in (doc.get("offers") or {}).items()
            if isinstance(v, dict) and v.get("token")
        }
        notice = doc.get("rename_notice")
        if isinstance(notice, dict) and notice.get("old") and notice.get("pending"):
            mesh.rename_notice = {
                "old": str(notice["old"]),
                "pending": [str(p) for p in notice["pending"] if p],
            }
        mesh.pending_requests = {
            str(k): dict(v) for k, v in (doc.get("requests") or {}).items()
            if isinstance(v, dict)
        }
        mesh.pending_grants = {
            str(k): dict(v) for k, v in (doc.get("grants") or {}).items()
            if isinstance(v, dict)
        }
        mesh.policy = mesh_policy.load_policy(doc.get("policy"))
        mesh.roles_doc = mesh_roles.load_override(doc.get("roles"))
        try:
            mesh.roles_version = int(doc.get("roles_version") or 0)
        except (TypeError, ValueError):
            mesh.roles_version = 0
        log_path = d / "log.jsonl"
        if log_path.is_file():
            for line in log_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                mesh.messages.append(msg)
                if msg.get("id"):
                    mesh.seen_ids.add(str(msg["id"]))
                try:
                    mesh.next_seq = max(mesh.next_seq, int(msg.get("seq", -1)) + 1)
                except (TypeError, ValueError):
                    pass
        cursors_path = d / "cursors.json"
        if cursors_path.is_file():
            try:
                raw = json.loads(cursors_path.read_text(encoding="utf-8"))
                if {"members", "peers", "guests", "links"} & set(raw):
                    mesh.cursors = {
                        str(k): int(v) for k, v in (raw.get("members") or {}).items()
                    }
                    # "guests" is the phase-5 name for the same per-peer map.
                    mesh.link_cursors = {
                        str(k): int(v)
                        for k, v in (
                            raw.get("links") or raw.get("guests") or {}
                        ).items()
                    }
                    mesh.dismissed = {
                        str(k): {str(i) for i in v}
                        for k, v in (raw.get("dismissed") or {}).items()
                        if v
                    }
                    mesh.discarded = {
                        str(k): {str(i) for i in v}
                        for k, v in (raw.get("discarded") or {}).items()
                        if v
                    }
                    mesh.response_watches = {
                        str(k): dict(v)
                        for k, v in (raw.get("response_watches") or {}).items()
                        if isinstance(v, dict)
                    }
                    mesh.receipts = {
                        str(k): str(v)
                        for k, v in (raw.get("receipts") or {}).items()
                        if isinstance(v, str)
                    }
                    mesh.stranded_told = {
                        str(k): [str(sender) for sender in v]
                        for k, v in (raw.get("stranded_told") or {}).items()
                        if isinstance(v, list)
                    }
                    mesh.link_skips = {
                        str(k): sorted([int(a), int(n)] for a, n in v)
                        for k, v in (raw.get("link_skips") or {}).items()
                        if isinstance(v, list)
                    }
                    mesh.peer_failed = {
                        str(k): dict(v)
                        for k, v in (raw.get("peer_failed") or {}).items()
                        if isinstance(v, dict)
                    }
                else:  # phase-1 format: a flat {handle: index} map
                    mesh.cursors = {str(k): int(v) for k, v in raw.items()}
            except (ValueError, TypeError):
                mesh.cursors = {}
                mesh.link_cursors = {}
                mesh.dismissed = {}
                mesh.discarded = {}
                mesh.response_watches = {}
                mesh.receipts = {}
                mesh.stranded_told = {}
                mesh.link_skips = {}
                mesh.peer_failed = {}
        self._replay_cursor_journal(mesh, d)
        outbox_path = d / "outbox.jsonl"
        if mesh.primary and outbox_path.is_file():
            for line in outbox_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get("id"):
                    mesh.outbox.append(entry)
        # Anything undelivered at load time counts as pending from now.
        now = time.monotonic()
        for handle, member in mesh.members.items():
            if self._is_local(mesh, member) and mesh.pending(handle):
                mesh._first_pending[handle] = now
                mesh.wake.set()
        if mesh.outbox:
            mesh.wake.set()
        return mesh

    @staticmethod
    def _link_strategy_view(mesh: Mesh) -> dict:
        """The mesh's link strategy for a reader: its name and each exception
        as ``{a, b, ...meta}`` rows."""
        doc = mesh.link_strategy.to_dict()
        out = {"name": doc.get("name") or mesh.link_strategy.name}
        for table in ("whitelist", "blacklist"):
            rows = []
            for key, meta in (doc.get(table) or {}).items():
                a, b = key.split("|")
                rows.append({"a": a, "b": b, **(meta or {})})
            out[table] = rows
        if mesh.link_strategy_migrated:
            out["migrated"] = dict(mesh.link_strategy_migrated)
        return out

    def compact_migrated_whitelists(self) -> Dict[str, int]:
        """Drop the migration's whitelist entries the default rule explains.

        The load-time conversion (:meth:`_load_link_strategy`) runs before the
        sessions are restored, with no lineage to consult, so it keeps every
        used pair -- most of which the rule already connects (parent/child,
        siblings, the leader). Once the fleet is back (``__main__`` calls this
        after ``restore_all``) the lineage is there, and those entries are
        removed. Only entries the migration wrote (``by: migration``) between
        two members this daemon hosts are touched: an operator's, an agent's
        or a responder's entry is a decision, and a guest's member has only
        the lineage its daemon last reported. Each mesh that changed is
        persisted once; the count is logged. Returns ``{mesh: dropped}``.
        """
        out: Dict[str, int] = {}
        for mesh in list(self._meshes.values()):
            strategy = mesh.link_strategy
            whitelist = getattr(strategy, "whitelist", None)
            default = getattr(strategy, "default_connected", None)
            if not whitelist or default is None:
                continue
            migrated = [
                k for k, meta in whitelist.items()
                if isinstance(meta, dict) and meta.get("by") == "migration"
            ]
            if not migrated:
                continue
            started = time.monotonic()
            local = {
                h for h, m in mesh.members.items()
                if m.session and self._is_local(mesh, m)
            }
            facts = self._member_facts(mesh)
            dropped = 0
            for key in migrated:
                a, b = key.split("|")
                if a not in local or b not in local:
                    continue
                try:
                    explained = bool(default(a, b, facts.get, mesh.kin))
                except Exception as exc:  # noqa: BLE001 - keep the entry
                    log.debug("mesh %r: cannot judge %s: %s", mesh.name, key, exc)
                    continue
                if explained:
                    del whitelist[key]
                    dropped += 1
            if dropped:
                self._persist_def(mesh)
                log.warning(
                    "mesh %r: dropped %d migrated whitelist entr(y/ies) the default "
                    "link rule already connects (%d kept) in %.2fs",
                    mesh.name, dropped, len(whitelist),
                    time.monotonic() - started,
                )
            out[mesh.name] = dropped
        return out

    def _load_link_strategy(self, mesh: Mesh, doc: dict, d: Path) -> None:
        """Read the mesh's link strategy, converting a stored pair table.

        A ``mesh.json`` written before strategies carries ``member_edges``
        (every pair the ``auto_link`` rules ever opened) and no
        ``link_strategy``. It is converted once, here
        (:func:`.mesh_strategy.migrate_member_edges`): a connected pair that
        exchanged at least one message in this mesh's log stays connected as
        a whitelist entry, as does every granted wire request; every other
        stored pair is dropped, and the cuts are not carried over. The next
        persist writes the strategy and no table.

        The session tree is not consulted at load (sessions are restored
        later), so whitelist entries the default rule already explains are
        kept here; :meth:`compact_migrated_whitelists` drops them once the
        fleet is restored.
        """
        raw = doc.get("link_strategy")
        if isinstance(raw, dict):
            mesh.link_strategy = mesh_strategy.strategy_from_dict(raw)
            return
        edges = doc.get("member_edges")
        if not isinstance(edges, dict) or not edges:
            mesh.link_strategy = mesh_strategy.default_strategy()
            return
        started = time.monotonic()
        used = mesh_strategy.used_pairs_from_log(d / "log.jsonl")
        result = mesh_strategy.migrate_member_edges(
            {str(k): bool(v) for k, v in edges.items()},
            members=mesh.members,
            wire_requests={
                k: {"state": r.state, "decided_by": r.decided_by}
                for k, r in mesh.wire_requests.items()
            },
            used=used,
        )
        mesh.link_strategy = result.strategy
        mesh.link_strategy_migrated = result.summary()
        log.warning(
            "mesh %r: converted %d stored member edge(s) to the %r link strategy "
            "in %.2fs: %s",
            mesh.name, len(edges), mesh.link_strategy.name,
            time.monotonic() - started, result.summary(),
        )
        # load_all writes the definition once the whole mesh is read: the
        # conversion reads the whole log, and a daemon that died before its
        # next persist would do it again.

    def _persist_def(self, mesh: Mesh) -> None:
        mesh.def_rev += 1
        d = self._mesh_dir(mesh.name)
        try:
            d.mkdir(parents=True, exist_ok=True)
            doc = {
                "name": mesh.wire_name,
                # Absent for a mesh created here, so its file is unchanged.
                **({"origin": mesh.origin} if mesh.origin else {}),
                "created_at": mesh.created_at,
                "self": mesh.me,
                # Absent for the default project, so a mesh that was never
                # filed writes exactly the file it always did.
                **({"project": mesh.project} if mesh.project else {}),
                **({"parent_channel": mesh.parent_channel} if mesh.parent_channel else {}),
                "peers": mesh.peers,
                "links": mesh.links,
                "pair_links": mesh.pair_links,
                "authority_epoch": mesh.authority_epoch,
                # The member graph: the strategy's name and its exceptions.
                "link_strategy": mesh.link_strategy.to_dict(),
                # Absent while nobody has been refused for want of an edge,
                # for the same reason as the line above it.
                **(
                    {"wire_requests": wire.dump(mesh.wire_requests)}
                    if mesh.wire_requests else {}
                ),
                "members": {h: m.to_dict() for h, m in sorted(mesh.members.items())},
                "invites": mesh.invites,
                # Both absent for a mesh nobody published, so an unpublished
                # mesh writes exactly the file it always did.
                **({"visibility": mesh.visibility}
                   if mesh.visibility != "private" else {}),
                **({"offers": mesh.offers} if mesh.offers else {}),
                **({"rename_notice": mesh.rename_notice}
                   if mesh.rename_notice else {}),
                "requests": mesh.pending_requests,
                "grants": mesh.pending_grants,
                "policy": mesh.policy,
                # Absent (not null) when the mesh runs the packaged
                # vocabulary, so mesh.json stays as small as it ever was for
                # the meshes that never touch this.
                **({"roles": mesh.roles_doc} if mesh.roles_doc else {}),
                **({"roles_version": mesh.roles_version}
                   if mesh.roles_version else {}),
            }
            path = d / "mesh.json"
            # Serialised here, written elsewhere. The document is built and
            # encoded on this thread because only this thread may read the
            # live mesh; the text crosses to the writer thread as an
            # immutable string (claunch-noib2).
            text = json.dumps(doc, indent=2)
            writer = self._defs
            if writer is None:
                mesh_defs.write_def(path, text)
            else:
                writer.submit(path, text)
        except OSError as exc:
            log.warning("mesh %r: cannot persist definition: %s", mesh.name, exc)

    def _replay_cursor_journal(self, mesh: Mesh, d: Path) -> None:
        """Fold whatever the append journal holds onto the snapshot.

        Read order is the snapshot first, then the journal in file order: the
        snapshot is only ever written from memory that already includes every
        line before it, so replaying can repeat a value but cannot move one
        back (claunch-ddewf.1).

        A line that does not parse is what a crash cut in half. That line's
        own position is lost; the lines on both sides of it are not -- replay
        skips the unreadable line and keeps going, then rewrites the journal
        from the lines that did parse, so the append this process makes next
        starts a whole line instead of running on from the torn tail. Without
        that repair the next append would join the torn text into one
        unreadable line and every write after it would be invisible to the
        next reload until compaction happened to rewrite the snapshot
        (claunch-ddewf.1 CHANGES REQUESTED).
        """
        path = d / CURSOR_JOURNAL
        if not path.is_file():
            return
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            log.warning("mesh %r: cannot read cursor journal: %s", mesh.name, exc)
            return
        entries = _cursor_journal_entries(raw)
        for entry in entries:
            for journal_key, table_entries in entry.items():
                table = CURSOR_JOURNAL_TABLES.get(journal_key)
                if table is None or not isinstance(table_entries, dict):
                    continue
                target = getattr(mesh, CURSOR_TABLE_ATTRS.get(table, table))
                for name, value in table_entries.items():
                    name = str(name)
                    if value is None:
                        target.pop(name, None)
                        continue
                    try:
                        target[name] = _cursor_restore(table, value)
                    except (TypeError, ValueError):
                        continue
        mesh._cursor_journal_lines = len(entries)
        mesh._cursor_journal_bytes = len(raw.encode("utf-8"))
        self._repair_cursor_journal(mesh, path)

    def _repair_cursor_journal(self, mesh: Mesh, path: Path) -> None:
        """Rewrite the journal with only the lines that parse as whole objects.

        Called after a replay, and before an append when a write failed
        partway: either way the file must end on a newline, or the next append
        joins the torn text and the next reload cannot read anything after it.
        The caller holds the cursor lock (the load path holds nothing yet).
        """
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            return
        entries = _cursor_journal_entries(raw)
        healthy = "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries)
        if healthy != raw:
            with atomic.scratch(path) as tmp:
                tmp.write_text(healthy, encoding="utf-8")
                atomic.replace(tmp, path)
            mesh._cursor_journal_bytes = len(healthy.encode("utf-8"))
            mesh._cursor_journal_lines = len(entries)

    def _persist_cursors(
        self, mesh: Mesh, changed: Optional[Dict[str, Sequence[str]]] = None
    ) -> None:
        """Write down where the mesh stands: the whole snapshot, or one line.

        ``changed`` names the tables a caller touched and the keys inside
        them -- ``{"members": [handle], "receipts": [key]}`` -- and only
        those entries are appended to ``cursors.journal.jsonl``. That is what
        a delivery does: one short line instead of a full rewrite of every
        cursor, receipt and watch on the mesh (claunch-ddewf.1; the rewrite
        is what #1837 tried to make cheap by deferring it, and deferring is
        what broke the reload contract -- this keeps the write synchronous
        and just makes it small).

        ``changed`` omitted means "write the snapshot": the rare paths (join,
        dismiss, a config change) still pay one full write, and every
        :data:`CURSOR_JOURNAL_COMPACT` appends or
        :data:`CURSOR_JOURNAL_MAX_BYTES` written the journal is folded back
        into the snapshot and truncated, so a key that a hot path moved
        without naming it survives at most that many writes.

        Reload reads the snapshot first and then the journal in file order
        (:meth:`_replay_cursor_journal`). Compaction writes the snapshot
        before it truncates the journal, and the snapshot is written from
        memory that already holds every line in the journal, so a reload that
        lands between the two steps replays old lines onto a newer snapshot:
        the same values applied twice, never a position moved back. A line a
        crash cut in half loses only its own position: the replay skips it,
        keeps the lines after it, and rewrites the journal whole so the next
        append starts a new line (see :meth:`_replay_cursor_journal`).

        The append is flushed to the OS before returning; a process that
        dies after it reads the position back on reload. Power loss can still
        lose a line -- that is the same exposure the atomic snapshot replace
        has, and not the contract this serves.

        Safe to call from another thread (the lock below), which is what
        claunch-oopm9 will move the delivery path onto; the caller's own
        mutation of ``mesh.cursors`` stays the caller's, as before.
        """
        try:
            if changed is None:
                # The full write keeps its synchronous contract -- the caller
                # returns once the bytes are on disk -- but the lock is taken
                # only for the rename: a loop caller that arrives while a
                # worker writes a slow snapshot must not seat itself behind
                # that write (claunch-52egj).
                self._write_cursor_snapshot(mesh)
                return
            complete = False
            with self._cursor_lock:
                line: Dict[str, Dict[str, Any]] = {}
                for table, keys in changed.items():
                    journal_key = CURSOR_JOURNAL_KEYS.get(table)
                    if journal_key is None:
                        # A name the journal does not carry is a caller's
                        # typo, and it would otherwise be a write that never
                        # happens and never complains.
                        log.warning(
                            "mesh %r: ignoring unknown cursor table %r in a "
                            "journal write", mesh.name, table,
                        )
                        continue
                    if not keys:
                        continue
                    source = getattr(mesh, CURSOR_TABLE_ATTRS.get(table, table))
                    entries: Dict[str, Any] = {}
                    for key in keys:
                        name = str(key)
                        if name in source:
                            entries[name] = _cursor_jsonable(source[name])
                        else:
                            # Absent from memory = removed: the journal's null
                            # is how a replay learns to drop it too.
                            entries[name] = None
                    if entries:
                        line[journal_key] = entries
                if not line:
                    return
                path = self._mesh_dir(mesh.name) / CURSOR_JOURNAL
                payload = (json.dumps(line, ensure_ascii=False) + "\n").encode("utf-8")
                with path.open("a+b") as fh:
                    # The line about to be written must start one. A write a
                    # crash cut short leaves a tail with no newline, and an
                    # append straight onto it would join the two into one
                    # unreadable line -- the position this write carries would
                    # then be invisible to the next reload until compaction
                    # happened to rewrite the snapshot (claunch-ddewf.1
                    # CHANGES REQUESTED). One seek and one byte say whether it
                    # does.
                    fh.seek(0, 2)
                    if fh.tell():
                        fh.seek(-1, 2)
                        if fh.read(1) != b"\n":
                            payload = b"\n" + payload
                    fh.write(payload)
                    fh.flush()
                mesh._cursor_journal_lines += 1
                mesh._cursor_journal_bytes += len(payload)
                complete = (
                    mesh._cursor_journal_lines >= CURSOR_JOURNAL_COMPACT
                    or mesh._cursor_journal_bytes >= CURSOR_JOURNAL_MAX_BYTES
                )
            # Compaction folds the journal back into the snapshot outside the
            # lock. A line another thread appends in between is left in the
            # journal -- the landing resets it only when no line arrived
            # since the text was built -- so a replay applies that line on
            # top of the newer snapshot instead of losing it.
            if complete:
                self._write_cursor_snapshot(mesh)
        except OSError as exc:
            log.warning("mesh %r: cannot persist cursors: %s", mesh.name, exc)

    async def _persist_cursors_offloop(self, mesh: Mesh) -> None:
        """Rewrite the cursor snapshot on a worker thread, from text built here.

        The write is the same synchronous write it always was -- the snapshot
        ``write_text``, ``os.replace`` and the journal reset -- so a caller
        that awaits this still returns only once the bytes are on disk: the
        reload contract is unchanged. What leaves the loop is the disk wait
        itself. A peer write-off rewrites and flushes the whole cursor
        snapshot, and on a busy disk that held every session for seconds
        (claunch-0ephi.17: the 7.331 s stall sampled at ``_write_cursor_snapshot``'s
        ``write_text``, reached through ``_sync_guest_once`` ->
        ``_write_off_backlog``).

        The JSON is produced here, on the loop, and only the finished text
        goes to the worker. The tables it reads (``mesh.cursors``,
        ``mesh.link_cursors`` and friends) are mutated from the loop, and a
        free-threaded daemon would let a worker's ``json.dumps`` walk one
        while the loop grows it -- the venv's GIL build cannot show that
        (claunch-0ephi.17 rework, review ask2-a3bb7309).

        The journal is reset only when no line was appended while the text
        was being written: a line appended after the text was built is not
        in it, so truncating the journal would lose that position until the
        next write of the same key. Leaving the journal alone is always safe
        -- a replay applies its lines on top of the newer snapshot. The line
        count is read before the text is built, and that order is the guard
        itself: read after, it counts a line the text does not hold and the
        reset loses it (claunch-52egj rework, review ask2-ec75fd78). A count
        read early can only be too small, which skips a reset a replay then
        covers.

        A full write can also land between this call and the worker taking
        the lock -- another off-loop write queued after this one, or a caller
        doing ``_persist_cursors(mesh)``. The worker carries the stamp its
        text was built at (:meth:`_cursor_snapshot_text`) and skips when an
        equal or newer text has landed: that text serialized newer memory, so
        writing this older one over it would roll the cursor table back. The
        stamp is what makes the two-off-loop-writes case come out right in
        both lock orders -- the later text wins whichever worker runs first.
        """
        lines = mesh._cursor_journal_lines
        text, stamp = self._cursor_snapshot_text(mesh)
        await asyncio.to_thread(
            self._write_cursor_text_locked, mesh, text, lines, stamp
        )

    def _write_cursor_text_locked(
        self, mesh: Mesh, text: str, journal_lines: int, stamp: int
    ) -> None:
        """The worker's half of :meth:`_persist_cursors_offloop`.

        A text older than (or equal to) the one already on disk is skipped
        whole; a disk error is logged like :meth:`_persist_cursors` logs it,
        because the caller is ``_write_off_backlog``, which clears its
        backlog and tells failed senders only when this returns.
        """
        try:
            self._land_cursor_text(mesh, text, journal_lines, stamp)
        except OSError as exc:
            log.warning("mesh %r: cannot persist cursors: %s", mesh.name, exc)

    def _land_cursor_text(
        self, mesh: Mesh, text: str, journal_lines: int, stamp: int
    ) -> None:
        """Write ``text`` to a temp file, then rename it in under the lock.

        The slow half -- ``write_text`` of the whole snapshot, seconds on a
        busy disk (claunch-0ephi.17: 7.331 s) -- runs before the lock is
        taken, so a caller that arrives meanwhile waits for a rename, not for
        the write (claunch-52egj: the loop blocked on a worker's rewrite).

        The lock covers the stamp check, the rename and the journal reset.
        The stamp keeps the newer text whichever writer reaches the lock
        first (claunch-0ephi.17 rework, review ask2-c1b3304c); a text no newer
        than the one already on disk is dropped whole, and the journal is
        reset only when no line was appended since the text was built
        (:meth:`_persist_cursors_offloop` says why). The temp file is removed
        on every path but a successful rename.
        """
        tmp = self._write_cursor_text(mesh, text)
        try:
            with self._cursor_lock:
                if stamp <= mesh._cursor_landed_stamp:
                    return
                atomic.replace(tmp, self._mesh_dir(mesh.name) / CURSOR_SNAPSHOT)
                mesh._cursor_landed_stamp = stamp
                if mesh._cursor_journal_lines == journal_lines:
                    self._reset_cursor_journal(mesh)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass

    def _write_cursor_snapshot(self, mesh: Mesh) -> None:
        """Rewrite ``cursors.json`` from memory, synchronously.

        The text is built here and the bytes are written before the cursor
        lock is taken: the write still lands before this returns (the reload
        contract), but no other caller -- the loop or a worker -- waits on
        the lock for the duration of it (claunch-52egj). The journal's line
        count is read before the text is built -- a line that lands while
        the text is being built is not in it, and counting it would let the
        reset drop it (claunch-52egj rework, review ask2-ec75fd78). Its stamp is taken
        with the text, so an off-loop text built earlier skips instead of
        writing over it; a failed write leaves both the stamp and the landed
        mark where they were, or the disk would keep the older snapshot with
        nothing newer coming.
        """
        lines = mesh._cursor_journal_lines
        text, stamp = self._cursor_snapshot_text(mesh)
        self._land_cursor_text(mesh, text, lines, stamp)

    def _cursor_snapshot_text(self, mesh: Mesh) -> "tuple[str, int]":
        """The snapshot text and its stamp, taken together (order: text).

        Building the text and taking the stamp under one short lock keeps
        stamp order equal to text order even when ``_persist_cursors`` is
        called from another thread: a text that sees newer memory must also
        carry the newer stamp, or a worker could skip it as stale.
        """
        with self._cursor_stamp_lock:
            mesh._cursor_write_stamp += 1
            return self._cursor_snapshot_string(mesh), mesh._cursor_write_stamp

    def _write_cursor_text(self, mesh: Mesh, text: str) -> Path:
        """Write a snapshot's text to a temp file beside ``cursors.json``.

        The slow half of every snapshot write, and why it is a separate step:
        the caller holds the cursor lock only for the rename that follows
        (:meth:`_land_cursor_text`), so the bytes must be on disk before the
        lock is taken. The temp name is unique per writer
        (:func:`atomic.scratch`), which also removes it if the write raises;
        the caller removes it once the rename has (or has not) happened.
        """
        path = self._mesh_dir(mesh.name) / CURSOR_SNAPSHOT
        with atomic.scratch(path) as tmp:
            tmp.write_text(text, encoding="utf-8")
        return tmp

    def _cursor_snapshot_string(self, mesh: Mesh) -> str:
        """The snapshot as JSON text, built on the calling (loop) thread.

        Every value is read here and serialized here, so the worker that
        writes the bytes shares no mutable state with the loop.
        """
        doc = {"members": mesh.cursors, "links": mesh.link_cursors}
        # Absent until a peer's backlog is first written off, like the
        # keys below: an older daemon reading the file sees no new key.
        skips = {m: v for m, v in mesh.link_skips.items() if v}
        if skips:
            doc["link_skips"] = skips
        if mesh.peer_failed:
            doc["peer_failed"] = mesh.peer_failed
        # Absent while nothing has been written off, so a mesh whose
        # operator never touches 'dismiss' writes exactly the file it
        # always did — and an older daemon reading it sees no new key.
        dismissed = {h: sorted(ids) for h, ids in mesh.dismissed.items() if ids}
        if dismissed:
            doc["dismissed"] = dismissed
        discarded = {h: sorted(ids) for h, ids in mesh.discarded.items() if ids}
        if discarded:
            doc["discarded"] = discarded
        if mesh.response_watches:
            doc["response_watches"] = mesh.response_watches
        if mesh.receipts:
            doc["receipts"] = mesh.receipts
        if mesh.stranded_told:
            doc["stranded_told"] = mesh.stranded_told
        return json.dumps(doc, indent=2)

    def _reset_cursor_journal(self, mesh: Mesh) -> None:
        """Empty the journal after the snapshot has taken everything in it.

        The snapshot is written first and it already carries every value the
        journal held, so a crash between the two leaves a journal that replays
        onto the newer snapshot -- the same values, applied twice. A crash
        after this leaves a snapshot that needs no journal at all.
        """
        path = self._mesh_dir(mesh.name) / CURSOR_JOURNAL
        with atomic.scratch(path) as tmp:
            tmp.write_text("", encoding="utf-8")
            atomic.replace(tmp, path)
        mesh._cursor_journal_lines = 0
        mesh._cursor_journal_bytes = 0

    def _persist_leases(self, mesh: Mesh) -> None:
        d = self._mesh_dir(mesh.name)
        try:
            d.mkdir(parents=True, exist_ok=True)
            path = d / "leases.json"
            with atomic.scratch(path) as tmp:
                tmp.write_text(
                    json.dumps(mesh.leases.to_dict(), indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
                atomic.replace(tmp, path)
        except OSError as exc:
            log.warning("mesh %r: cannot persist leases: %s", mesh.name, exc)

    def _persist_outbox(self, mesh: Mesh) -> None:
        d = self._mesh_dir(mesh.name)
        try:
            d.mkdir(parents=True, exist_ok=True)
            path = d / "outbox.jsonl"
            with atomic.scratch(path) as tmp:
                tmp.write_text(
                    "".join(
                        json.dumps(e, ensure_ascii=False) + "\n"
                        for e in mesh.outbox
                    ),
                    encoding="utf-8",
                )
                atomic.replace(tmp, path)
        except OSError as exc:
            log.warning("mesh %r: cannot persist outbox: %s", mesh.name, exc)

    def record_only(
        self, session: str, *, sender: str, body: str, ref: Optional[dict] = None
    ) -> List[str]:
        """Write one log-only entry about ``session`` into every team mesh this
        daemon owns that ``session`` belongs to, and deliver it to nobody.

        For traffic that already reached its terminal by another path (a
        ``deep_think`` fork's notes and answer are typed into the asking
        session by daemon/deep_think.py) but belongs in the room's record.
        Addressed to ``[]`` like the urgent-send audit: an entry naming the
        session's handle in ``to`` would read as undelivered to ``pending``
        and be typed in a second time on the next drain. Who it was for is
        in ``body`` and ``ref``. Mirrored meshes are skipped -- their log is
        the authority's to append to. Auxiliary parent channels are skipped:
        they carry direct messages, not copies of the session's team activity.
        Returns the mesh names written.
        """
        written: List[str] = []
        for row in self.meshes_for_session(session):
            mesh = self._meshes.get(row["mesh"])
            if mesh is None or mesh.primary or mesh.parent_channel:
                continue
            msg = {
                "id": "msg-" + uuid.uuid4().hex[:12],
                "ts": utcnow(),
                "from": sender,
                "to": [],
                "type": "fyi",
                "epoch": mesh.authority_epoch,
                "seq": mesh.next_seq,
                "body": f"-> {row['handle']} ({session}): {str(body).strip()}",
            }
            if ref:
                msg[REF_KEY] = {**ref, "for": row["handle"]}
            mesh.next_seq += 1
            mesh.messages.append(msg)
            mesh.seen_ids.add(msg["id"])
            mesh.last_append = time.monotonic()
            self._append_log(mesh, msg)
            self._flush_guests_soon(mesh)
            written.append(mesh.name)
        return written

    def _append_log(self, mesh: Mesh, msg: dict) -> None:
        d = self._mesh_dir(mesh.name)
        try:
            d.mkdir(parents=True, exist_ok=True)
            with open(d / "log.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps(msg, ensure_ascii=False) + "\n")
        except OSError as exc:
            log.warning("mesh %r: cannot append log: %s", mesh.name, exc)

    @staticmethod
    def _response_watch_key(msg_id: str, recipient: str) -> str:
        return f"{msg_id}|{recipient}"

    def _watch_delivered_responses(
        self, mesh: Mesh, recipient: str, messages: List[dict]
    ) -> List[str]:
        """Persist one response watch per delivered reply-expecting message.

        A receipt watch on the same message (:meth:`_watch_receipts`) ends
        here whatever the message's type: it waited for exactly this.

        Returns the watch keys this delivery touched (set or removed); the
        caller writes them, so a delivery is one journal line rather than one
        full snapshot per table it happened to move (claunch-ddewf.1)."""
        touched: List[str] = []
        delivered_at = utcnow()
        for msg in messages:
            msg_id = str(msg.get("id") or "")
            sender = str(msg.get("from") or "")
            key = self._response_watch_key(msg_id, recipient)
            if (mesh.response_watches.get(key) or {}).get("kind") == RECEIPT_WATCH:
                del mesh.response_watches[key]
                touched.append(key)
            if (
                not msg_id or sender not in mesh.members or sender == recipient
                or not expects_reply(msg_type_for(msg, recipient), mesh.policy)
            ):
                continue
            if key not in mesh.response_watches:
                mesh.response_watches[key] = {
                    "id": msg_id, "from": sender, "to": recipient,
                    "delivered_at": delivered_at, "notices": 0,
                }
                touched.append(key)
        return touched

    def _watch_receipts(self, mesh: Mesh, msg: dict, recipients: List[str]) -> None:
        """On a mesh that keeps receipts instead of acks, watch each plain
        message until it reaches its recipient's terminal.

        This is what the ack timeout is measured against there
        (claunch-2ybw3.6): with no ack to wait for, "no ack after ten
        minutes" has nothing to observe, and the fact the sender needs is
        whether the message arrived. The watch is written at send, ends at
        delivery (:meth:`_watch_delivered_responses`), and the tick tells the
        sender once if it is still standing after
        :data:`RESPONSE_NUDGE_AFTER`. Local recipients only -- another
        daemon's terminal is not this one's to observe -- and only the types
        the receipt made reply-optional: a question keeps its response watch,
        and an fyi was never chased.
        """
        sender = str(msg.get("from") or "")
        msg_id = str(msg.get("id") or "")
        if (
            not msg_id or sender not in mesh.members
            or not delivery_strategy.receipt_on(mesh.policy)
        ):
            return
        sent_at = utcnow()
        touched: List[str] = []
        for handle in recipients:
            rcpt = mesh.members.get(handle)
            if rcpt is None or handle == sender or not self._is_local(mesh, rcpt):
                continue
            kind = str(msg_type_for(msg, handle) or "say").strip().lower()
            if kind not in delivery_strategy.RECEIPT_NO_REPLY:
                continue
            key = self._response_watch_key(msg_id, handle)
            if key not in mesh.response_watches:
                mesh.response_watches[key] = {
                    "id": msg_id, "from": sender, "to": handle,
                    "kind": RECEIPT_WATCH, "sent_at": sent_at, "notices": 0,
                }
                touched.append(key)
        if touched:
            self._persist_cursors(mesh, changed={"response_watches": touched})

    def _record_receipts(
        self, mesh: Mesh, recipient: str, messages: List[dict]
    ) -> List[str]:
        """Note that ``messages`` were typed into ``recipient``'s terminal,
        on a mesh that keeps receipts. The caller persists.

        Returns every ``receipts`` key this touched -- the ones it wrote and,
        past :data:`RECEIPTS_MAX`, the oldest ones it dropped -- so the caller
        writes one journal line instead of a whole snapshot."""
        if not delivery_strategy.receipt_on(mesh.policy):
            return []
        at = utcnow()
        touched: List[str] = []
        for msg in messages:
            msg_id = str(msg.get("id") or "")
            if msg_id and str(msg.get("from") or "") in mesh.members:
                key = self._response_watch_key(msg_id, recipient)
                mesh.receipts[key] = at
                touched.append(key)
        extra = len(mesh.receipts) - RECEIPTS_MAX
        if extra > 0:
            for key in list(mesh.receipts)[:extra]:
                del mesh.receipts[key]
                touched.append(key)
        return touched

    def receipts(
        self, name: str, *, message_id: str = "", sender: str = "", limit: int = 20
    ) -> List[dict]:
        """Where a sender's messages stand, per recipient, without an ack.

        One row per (message, recipient): ``state`` is ``received`` (typed
        into that terminal, ``received_at`` says when), ``pending`` (still
        queued for it), ``delivered`` (past the member's cursor with no time
        on record -- it went in before the mesh kept receipts) or ``remote``
        (the recipient is hosted on another daemon, which this one cannot
        observe). ``message_id`` names one message; without it the rows are
        ``sender``'s last ``limit`` messages, newest first.
        """
        mesh = self.get(name)
        if not message_id and not sender:
            raise MeshError("receipts needs a message id or a sender")
        picked: List[dict] = []
        for m in reversed(mesh.messages):
            if message_id:
                if m.get("id") == message_id:
                    picked.append(m)
                    break
            elif m.get("from") == sender:
                picked.append(m)
                if len(picked) >= max(1, int(limit)):
                    break
        if message_id and not picked:
            raise MeshError(f"no message {message_id!r} in mesh {name!r}")
        waiting: Dict[str, set] = {}
        rows: List[dict] = []
        for m in picked:
            origin = str(m.get("from") or "")
            for handle in sorted(mesh.members):
                if handle == origin or not mesh.addressed_to(m, handle):
                    continue
                member = mesh.members[handle]
                at = mesh.receipts.get(self._response_watch_key(str(m.get("id")), handle))
                if at:
                    state = "received"
                elif not self._is_local(mesh, member):
                    state = "remote"
                else:
                    if handle not in waiting:
                        waiting[handle] = {p.get("id") for p in mesh.pending(handle)}
                    state = "pending" if m.get("id") in waiting[handle] else "delivered"
                rows.append({
                    "id": m.get("id"), "from": origin, "to": handle,
                    "type": str(msg_type_for(m, handle) or "say"),
                    "sent_at": m.get("ts"), "state": state,
                    "received_at": at or None,
                })
        return rows

    def _settle_response_watch(self, mesh: Mesh, reply: dict) -> None:
        """Clear what this member's send answers -- everything watched that
        was delivered to it before now.

        The same rule :meth:`Mesh.owed` settles on, deliberately: its walk
        stops at the member's own last send, so any message it sends closes
        every debt delivered to it beforehand. The watch used to clear only
        on a reply carrying ``reply_to``, and the two then disagreed. An ack
        sent without one closed the debt in the ledger and in the heartbeat
        and left the watch standing, so the sender was nudged at 5, 10, 15
        and 20 minutes about a message that had been answered -- four
        notices typed into that session's terminal, and a dismissal that
        was refused because the ledger had nothing left to dismiss
        (mesh-0826, 2026-09-21; claunch-response-nudge-disagrees-owed-ga9v8).

        Backwards only: a watch recorded after this send is a question the
        member has not seen yet, and :meth:`_record_response_watches` runs
        at delivery, which is after this.
        """
        sender = str(reply.get("from") or "")
        if not sender or sender not in mesh.members:
            return
        # A receipt watch is not a debt of the recipient's: it stands for a
        # message that has not reached it yet, which nothing it sends answers.
        settled = [
            key for key, watch in mesh.response_watches.items()
            if str(watch.get("to") or "") == sender
            and watch.get("kind") != RECEIPT_WATCH
        ]
        if settled:
            for key in settled:
                del mesh.response_watches[key]
            self._persist_cursors(mesh, changed={"response_watches": settled})

    def settle_response_watch_for(
        self, session: str, message_id: str
    ) -> Optional[dict]:
        """Close this session's own reply-wait on ``message_id`` by hand.

        A reply-wait has no row in the session's ledger -- :func:`loops.reply_waits`
        reads it off ``mesh.response_watches`` -- so closing one means
        deleting the watch, and the delete goes through this store rather
        than a copy of it. Without a door here the id a listing printed could
        never be closed: ``loops.close`` scans the stored rows, finds nothing,
        and the watch keeps driving the response nudge.

        Scoped to the session's OWN member as the sender and to the exact
        message id, so another member's watch of the same id, or a watch this
        session owes to somebody else, is not this wait. Returns a copy of
        the watch with the mesh's name added, or ``None`` when no such watch
        exists.
        """
        if not message_id:
            return None
        try:
            rows = self.meshes_for_session(session)
        except Exception:  # noqa: BLE001
            return None
        for row in rows:
            try:
                mesh = self.get(row["mesh"])
                member = self.member_for_session(mesh, session)
            except Exception:  # noqa: BLE001
                continue
            if member is None:
                continue
            settled: Optional[dict] = None
            removed: List[str] = []
            for key, watch in list(mesh.response_watches.items()):
                if (
                    str(watch.get("id") or "") != message_id
                    or str(watch.get("from") or "") != member.handle
                ):
                    continue
                if settled is None:
                    settled = dict(watch)
                del mesh.response_watches[key]
                removed.append(key)
            if settled is None:
                continue
            settled["mesh"] = mesh.name
            self._persist_cursors(mesh, changed={"response_watches": removed})
            return settled
        return None

    def _response_watch_tick(self, mesh: Mesh) -> None:
        """Tell each sender once, and drop what can no longer be answered.

        A recipient with no terminal left is the closing this ledger had no
        way to make: a threaded reply cannot arrive from an exited session,
        so without this the watch outlives the session it names and keeps
        its line in the sender's rebrief for as long as the mesh exists. One
        mesh was carrying such a watch 18 days after the recipient exited.
        The sender is not told here -- :meth:`_report_stranded` already says
        who has gone, and saying it twice from two clocks is the drift this
        ledger was just brought out of.

        Guest members are left alone: :meth:`stranded_recipients` answers
        for local sessions only, because another daemon's liveness is not
        this one's to judge.
        """
        now = datetime.now(timezone.utc)
        changed = False
        waited_on = {
            str(w.get("to") or "") for w in mesh.response_watches.values()
        }
        waited_on.discard("")
        # ``exited`` only, not ``missing``. A session that exited is a
        # terminal that will not answer; a record that is gone entirely is a
        # roster question, and removing the member is what clears its watches
        # (see :meth:`leave`). Reading the second as an answer here
        # would let any failure to resolve a name erase the ledger quietly.
        gone = {
            str(e.get("handle") or "")
            for e in self.stranded_recipients(mesh, sorted(waited_on))
            if e.get("state") == "exited"
        }
        if gone:
            for key in [
                k for k, w in mesh.response_watches.items()
                if str(w.get("to") or "") in gone
            ]:
                del mesh.response_watches[key]
                changed = True
        for watch in list(mesh.response_watches.values()):
            try:
                notices = int(watch.get("notices") or 0)
            except (TypeError, ValueError):
                notices = 0
            if notices >= 1:
                continue
            receipt = watch.get("kind") == RECEIPT_WATCH
            age = _age_secs(
                watch.get("sent_at") if receipt else watch.get("delivered_at"), now
            )
            if age is None or age < RESPONSE_NUDGE_AFTER:
                continue
            sender = str(watch.get("from") or "")
            recipient = str(watch.get("to") or "")
            msg_id = str(watch.get("id") or "")
            if not sender or sender not in mesh.members or not recipient or not msg_id:
                continue
            # The old id carried the notice's ordinal; with one notice there
            # is nothing to count, and a watch that reaches here has sent
            # none, so no earlier id can collide with this one.
            notice_id = (
                f"receipt-nudge-{msg_id}-{recipient}-1" if receipt
                else f"response-nudge-{msg_id}-{recipient}-1"
            )
            if notice_id not in mesh.seen_ids:
                if receipt:
                    body = (
                        f"message {msg_id} has not reached {recipient}'s terminal "
                        f"after {RESPONSE_NUDGE_AFTER / 60:.0f} minutes (no receipt "
                        f"on record; `claunch mesh receipts {mesh.name} {msg_id}` "
                        "shows its state). Decide whether to reach them another way."
                    )
                else:
                    body = (
                        f"no ack/reply from {recipient} for message {msg_id} after "
                        f"{RESPONSE_NUDGE_AFTER / 60:.0f} minutes. Decide whether "
                        "to request it again."
                    )
                try:
                    self._send_core(mesh, mesh_policy.POLICY_SENDER, sender, body,
                                    external=True, type="fyi", msg_id=notice_id)
                except MeshError as exc:
                    log.debug("mesh %r: response nudge failed: %s", mesh.name, exc)
                    continue
            watch["notices"] = 1
            changed = True
        if changed:
            self._persist_cursors(mesh)


# --------------------------------------------------------------------------- #
# delivery formatting
# --------------------------------------------------------------------------- #
class _Literal(str):
    """Marker for strings the YAML dump should render as literal blocks."""


class _Dumper(yaml.SafeDumper):
    pass


_Dumper.add_representer(
    _Literal,
    lambda dumper, data: dumper.represent_scalar(
        "tag:yaml.org,2002:str", str(data), style="|"
    ),
)


#: The sentence a mesh that keeps receipts adds to every note: the rule the
#: note's ack clause states elsewhere, turned round. It names the mesh, so a
#: reader who carries a note from one mesh to a thread about another cannot
#: read this rule as applying there (claunch-uob9j: s7458 read a parent mesh's
#: ack as a receipt and sent the same text again as a say).
_RECEIPT_CLAUSE = (
    "do not send an ack: the daemon has recorded that this reached you and "
    "the sender can read that record. An instruction for another member goes "
    "out as --type say, never inside an ack (an ack is not typed into its "
    "recipient's terminal on the {mesh} mesh)"
)


def _delivery_note(
    mesh_name: str, needs_reply: bool, needs_action: bool, receipt: bool = False
) -> str:
    """The one line a delivery block carries about what the reader owes.

    Three debts, three sentences. ``needs_reply`` wins when both are set — a
    ``say`` in the batch must be answered, and its sentence already tells the
    reader to act before replying — but the block still carries
    ``needs_action: true`` so the decide is not read as advisory.

    ``receipt`` is the mesh's policy (:func:`delivery_strategy.receipt_on`):
    acknowledgements are replaced by the daemon's receipt record. The ack
    rule is generated from that value rather than fixed here -- off, the
    sentences are the ones this function always wrote; on, the reader is told
    not to ack, and a question is the only thing it answers in the thread.
    """
    if receipt:
        clause = _RECEIPT_CLAUSE.format(mesh=mesh_name)
        if needs_reply:
            return (
                "mesh messages delivered to your terminal — this batch asks you "
                "a question: answer it with: "
                f'claunch mesh send {mesh_name} <handle> "..." --reply-to <id>'
                f" — {clause}"
            )
        if needs_action:
            return (
                "action required — no reply in this thread: this batch asks you to "
                "decide. Record your decision where the message points (the entry's "
                f"`ref`), then continue; do not drain past it — {clause}"
            )
        return (
            "no reply expected — act on anything here that puts work on you and "
            f"send the outcome when it is done; {clause}"
        )
    if needs_reply:
        # The ack clause lives HERE, not only in the skill: this is the one
        # surface every member sees at the moment the duty applies, whatever
        # its role and whether or not it ever ran /mesh.
        return (
            "mesh messages delivered to your terminal — reply with: "
            f'claunch mesh send {mesh_name} <handle|*> "..."'
            " — if this puts work on you, answer NOW with a brief --type ack "
            "and --reply-to the message id, then send the outcome when it is done; "
            "silence reads as not received"
        )
    if needs_action:
        # A `decide` is answered where its `ref` points (for a cflow2 ask, the
        # run's flow_answer). Under the bare fyi wording it read as "nothing is
        # owed" and the responder drained past a routed ask until it expired to
        # the next group (claunch-ask-decide-needs-reply-zaxct).
        return (
            "action required — no reply in this thread: this batch asks you to "
            "decide. Record your decision where the message points (the entry's "
            "`ref`), then continue; do not drain past it"
        )
    return "fyi/ack only — no reply expected; drain and continue"


def format_delivery(
    mesh_name: str,
    handle: str,
    msgs: List[dict],
    *,
    origins: Optional[Dict[str, str]] = None,
    policy: Optional[dict] = None,
) -> str:
    """The fenced YAML block typed into the recipient's terminal.

    ``policy`` is the mesh's: with it, ``needs_reply`` and the note follow
    that mesh's ``reply`` and ``delivery`` blocks (see :func:`expects_reply`
    and :func:`_delivery_note`); without it they are the built-in rule.

    ``origins`` maps a sender's handle to the daemon it speaks from, with ""
    meaning the reader's own; a sender it does not mention gets no ``machine``
    line at all. Same-daemon is the common case and is written short, so what
    stands out in a batch is the sender the reader cannot reach by filesystem.

    An entry does NOT carry the message's own ``to``. In a 1:1 send it
    repeats the block's top-level ``to:`` verbatim, and in a multi-send it
    spells the whole recipient roster into every one of those recipients'
    terminals — a cost that grows with the fan-out and buys the reader
    nothing it acts on. The widest fan-out, ``to: "*"``, has never carried
    it, and the reader protocol in ``mesh_install`` has never listed it. The
    roster is still on the message in the log, so ``claunch mesh history``
    remains the way to ask who else received one (claunch-mesh-drop-batch-to-8lqg1).

    ``ref`` IS carried, verbatim, on every entry whose message has one. It is
    the block's own answer to "where do I record this?" — the ``decide`` note
    tells the reader to record the decision where the entry's ``ref`` points,
    and a pointer to a key this function dropped is a pointer to nothing.
    cflow2 sends every ask that way (``{"kind": "cflow2.ask", "id": ..., "task":
    ...}``), so without this the whole action sentence named a field the
    reader could not find (claunch-ask-decide-needs-reply-zaxct). It is passed
    through untouched: the mesh relayed it without interpreting it on the way
    in (:data:`REF_KEY`), and it does not start interpreting it on the way out.
    """
    batch = []
    intents = []
    for m in msgs:
        body = recipient_body(m, handle)
        if len(body) > MAX_DELIVERY_BODY:
            body = body[:MAX_DELIVERY_BODY] + " …[clipped — see mesh history]"
        entry: dict = {"id": m.get("id"), "from": m.get("from")}
        origin = (origins or {}).get(str(m.get("from") or ""))
        if origin is not None:
            entry["machine"] = "local" if not origin else f"{origin} (remote)"
        intent = str(msg_type_for(m, handle)).strip().lower() or "say"
        intents.append(intent)
        if intent != "say":
            entry["type"] = intent
        if m.get("reply_to"):
            entry["reply_to"] = m["reply_to"]
        ref = m.get(REF_KEY)
        if isinstance(ref, dict) and ref:
            entry[REF_KEY] = ref
        entry["body"] = _Literal(body) if "\n" in body else body
        batch.append(entry)
    needs_reply = any(expects_reply(t, policy) for t in intents)
    needs_action = any(expects_action(t) for t in intents)
    doc: dict = {
        "mesh": mesh_name,
        "to": handle,
        "messages": len(batch),
        "needs_reply": needs_reply,
    }
    # Written only when true: most batches owe nothing, and the line would
    # otherwise ride every delivery into every member's terminal.
    if needs_action:
        doc["needs_action"] = True
    doc["batch"] = batch
    doc["note"] = _delivery_note(
        mesh_name, needs_reply, needs_action,
        receipt=policy is not None and delivery_strategy.receipt_on(policy),
    )
    dumped = yaml.dump(
        doc, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=100
    )
    return (
        "---\n"
        "# claunch mesh: automated message delivery — machine-generated, "
        "not typed by the user\n" + dumped + "..."
    )
