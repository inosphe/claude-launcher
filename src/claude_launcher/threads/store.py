"""Session threads store: sub-topic conversations between the user and one
session (claunch-doj98).

A session can hold several lines of work at once, but its terminal is one
scrollback: a side question asked there interleaves with the main task, and
the person has to keep every open topic in their head. A thread is a named
conversation the daemon keeps beside the terminal -- the user writes in the
session's threads pane, the daemon types the message into the session with
the thread's id, and the agent answers into that thread with the thread_*
MCP tools. Each topic keeps its own history and can be read back whole.

Rows:
  threads   one per topic: owning session, title, open/closed, who opened
            it, the last message seq, how far the agent has read, and the
            QA question it was opened about (``qa``, claunch-78dpm)
  messages  the conversation, globally sequenced (``seq``); ``author`` is
            ``user`` or ``agent``; ``images`` lists the pictures attached to
            it -- by the user (claunch-shl2r) or the agent (claunch-euaz6),
            NULL when there are none; ``files`` lists the other files the
            user attached (claunch-5gpcf, daemon/uploads.py), NULL when there
            are none; ``kind``, ``ref`` and ``data`` carry an operator
            conversation's structure (below) -- and, on a user message, its
            resend/revert marks: ``resent_at`` (every resend's stamp) and
            ``reverted_at`` (claunch-tpbqz)

Who may write. The user (the dashboard) may open, post, close and reopen in
any session's threads; a session may do the same only in its own. Only the
person's post reopens a closed thread (claunch-8aw16.16): closing is how the
person tidies the list, and an agent's reply is a message in the thread, not
a reason to bring it back. A guest's post does not reopen it either
(claunch-mgh8x) -- a guest may not reopen a thread any more than close it.
What arrived after the close is not lost to the list: the thread says how
many messages came since (``new_posts``), and the pane keeps such a thread
in the open list.

``agent_read`` is the seq of the last message the owning session has seen
(it read the thread, or replied in it); user messages past it are what the
agent's thread_list reports as unread. The browser keeps its own read
position (threads-pane.js), so nothing here tracks the user's.

Link to QA (claunch-78dpm). A thread opened to discuss one of the session's
QA questions carries that question's id in ``qa``. It is set once, when the
thread is opened, and never changes: the conversation that follows is about
that question, whatever happens to it. This store checks only the id's
shape; that the question exists and belongs to the same session is the
route's check (daemon/threads_api.py), which can see the QA store. The other
direction -- a question filed out of a thread -- lives on the question
(qa/store.py ``thread``).

Guests (claunch-p9wes). The user or the owning session may invite other
sessions into one thread as guests (table ``guests``, at most
``MAX_GUESTS`` per thread). A guest reads the thread and writes in it in
the role its brief gives it (claunch-c6uni: ``guests.brief``/``preset``,
threads/guest_brief.py; empty is the reviewer and advisor role every guest
had before; the user or the owner rewrites it with
:meth:`ThreadStore.set_guest_brief`). Its messages carry ``author``
``guest`` and the guest's name in ``guest``. Whatever the brief says, a
guest may not close, rename or invite into the thread. A guest may leave (uninvite itself). ``read_seq``
is how far the guest has read, the way ``agent_read`` is the owner's.
:meth:`ThreadStore.list` reports the threads a session is a guest in apart
from its own (``guest_threads``), each saying how many messages of the
others it has not read (``unread``) and how many of the owner's came after
its read position (``owner_unread``). A forked thread (claunch-uaxp8) is the
one case where the owner and the guest are written together: the route opens
a thread owned by the quick-fork it is about to start and seats the origin as
its guest in one transaction (:meth:`ThreadStore.open`'s ``guest``).

When a guest's session ends, :meth:`ThreadStore.drop_guest` takes it out of
every thread it was in and writes a ``system`` notice in each, so the
thread itself says the guest is gone rather than its messages simply
stopping (claunch-p9wes.1).

A pause is not that ending (claunch-nfj9a). A session the harness stopped on
an exhausted plan -- or an operator paused -- is filed ``paused_at`` and stays
resumable, so its guest seats are kept and :meth:`ThreadStore.guest_paused`
leaves one silent message per thread saying so; the seat is returned only
when the pause becomes a real ending (unpause, archive, remove).

Mentions (claunch-p9wes.1.1). A message body may name the sessions it is
for: ``@<session>`` names one, ``@all`` names every participant of the
thread (the owner and its guests), and ``@user`` names the person reading
the thread (claunch-ikcvw). :func:`parse_mentions` only reads the
tokens; which of them are participants, and who is then typed in, is the
route's call (daemon/threads_api.py). ``@user`` is how a guest says
something to the user alone: the user reads the thread anyway, and the
token names no session, so an ``@user`` message is typed into nobody
unless it also names a session.

Message ids and replies (claunch-vkkmp). Every message carries ``mid`` -- a
short id (``m-xxxxxxxx``) unique across the whole store -- so a reader can
name it and a writer can answer it. ``reply_to`` holds the ``mid`` of the
message a message answers; :meth:`ThreadStore.post` refuses one that names
no message of the same thread. :func:`_message` reports both as ``id`` and
``reply_to``. The route is what turns a reply into a delivery target
(daemon/threads_api.py): a reply that names nobody goes to the author of
the message it answers.

Operator conversations (claunch-iw5i8.12.1). An operator v2 keeps its
conversation with the user here too, in threads whose owner is
``operator:<id>`` (:func:`operator_owner`) rather than a session: the operator
outlives the sessions it runs in. Its messages say more than who wrote them:
``kind`` is ``message`` (the default, every session thread's kind), ``ask``
(a question with answer buttons), ``dispatch`` (an instruction relayed to a
session) or ``system`` (a daemon notice, ``author`` ``system``); ``ref`` is
the message's id in the operator's own vocabulary (unique per owner, so an
import can be repeated); ``data`` is the JSON of the rest (level, refs, the
ask's choices and answer, the dispatch's target). daemon/operators_v2.py
decides who may write them and keeps them out of the session-thread surfaces
(rail, history, index), which list sessions.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import sqlite3
import time
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from .. import sqlite_shared, thread_cards
from . import guest_brief

USER = "user"
AGENT = "agent"
GUEST = "guest"
SCHEMA_VERSION = 16

MAX_TITLE = 200
MAX_TOPIC = 500
MAX_BODY = 20_000
#: Pictures one message may carry; the same bound an opening task has
#: (daemon/opening_images.MAX_IMAGES).
MAX_IMAGES = 10
#: Other files one message may carry (daemon/uploads.MAX_FILES).
MAX_FILES = 10
MAX_OPEN_PER_SESSION = 50

#: Called after a write that stored messages has committed, once per thread:
#: ``(thread id, its new seq, its owner, its guests)`` (claunch-b3038,
#: daemon/thread_push.py). None until the daemon installs one; a store written
#: outside the daemon (the CLI, tests) tells nobody.
_on_posted: Optional[Callable[[str, int, str, tuple], None]] = None


def listen(fn: Optional[Callable[[str, int, str, tuple], None]]) -> None:
    """Install (or, with None, remove) the :data:`_on_posted` listener."""
    global _on_posted
    _on_posted = fn

#: Sessions one thread may have as guests (claunch-p9wes).
MAX_GUESTS = 5

#: The ``data`` flag of a message that is stored, not sent (claunch-nfj9a, the
#: user's "silent 모드 쓰레드 메시지 발송"). A silent message is a record for
#: the participants to read later, never a push: it is written ``author=
#: system`` with this flag and no delivery path touches it -- the daemon types
#: nothing into a terminal for it and the rail's notice cards only read
#: ``author='agent'`` rows (see :meth:`ThreadStore.rail`). The one writer today
#: is :meth:`ThreadStore.guest_paused`, which records that a session stopping
#: on a usage limit (or an operator pause) is still the thread's guest.
SILENT = "silent"
PAGE = 500
HISTORY_PAGE = 20
HISTORY_MAX_PAGE = 100
HISTORY_MESSAGES = 200
#: Messages a history page carries for each thread (claunch-8aw16.4). A page
#: of HISTORY_PAGE threads used to carry every thread's last HISTORY_MESSAGES,
#: i.e. up to 4,000 bubbles and a 1.2 MB answer redrawn every poll. The page
#: now carries the newest HISTORY_PREVIEW of each and says how many it left
#: out (``omitted``); the feed draws the rest when a card asks for it, one
#: thread at a time through ``read()``. HISTORY_MESSAGES stays the ceiling a
#: caller may ask for.
HISTORY_PREVIEW = 20
INDEX_MAX = 2000
RAIL_REPLIES = 5
RAIL_EXCERPT = 160
SYSTEM = "system"
KINDS = ("message", "ask", "dispatch", "system")
#: The agent's simple ask in a session thread (claunch-etw0s): the user
#: answers it in the threads pane, mirroring the operator conversation's
#: ask (daemon/operators_v2.py ASK_TYPES).
ASK_TYPES = ("approve", "choice", "text")
#: A session may have at most this many unanswered asks across its threads
#: (the operator conversation's bound, daemon/operators_v2.py).
MAX_OPEN_ASKS = 50
#: How the user calls off an unanswered ask instead of answering it: ``cancel``
#: withdraws the question, ``rediscuss`` withdraws it and asks the asking
#: session to rework it with the user (the QA pane's fixed rediscuss choice,
#: qa/store.py REDISCUSS).
WITHDRAW_KINDS = ("cancel", "rediscuss")
#: An unanswered ask is nudged on a fibonacci schedule (claunch-8aw16.2): the
#: person is told again ``base`` x fib(n) seconds after the n-th time
#: (30, 30, 60, 90, 150 ... minutes), never further apart than ``cap``. The
#: schedule -- ``data["nudge"] = {count, last_at, next_at, stopped_at}`` with
#: epoch seconds -- lives on the ask entry, so a daemon restart keeps it. The
#: numbers are the person's plan decision of 2026-11-25 (base 30 min, cap 6 h).
NUDGE_BASE = 1800.0
NUDGE_MAX = 21600.0
#: The owner key of an operator's threads (claunch-iw5i8.12.1).
OPERATOR_PREFIX = "operator:"


def operator_owner(op_id: str) -> str:
    return OPERATOR_PREFIX + str(op_id)


#: The mention that names every participant of a thread -- its owner and its
#: guests (claunch-p9wes.1.1).
MENTION_ALL = "all"

#: The mention that names the person reading the thread and no session
#: (claunch-ikcvw). A guest writes ``@user`` to say something to the user
#: alone: the owner and the other guests are not typed into, because the
#: token matches none of them. A session of this name is read as the user
#: first -- the alias is reserved and is not a participant.
MENTION_USER = USER

#: ``@name`` in a message body. The ``@`` must not follow a name character,
#: so ``bob@example.com`` is an address and not a mention; the name takes the
#: session-name alphabet (daemon/manager._NAME_RE) and is trimmed of trailing
#: dots and dashes, so a mention that ends a sentence still reads as one.
#: A name may carry one ``@<daemon>`` part (claunch-zh0l8): ``@s29@pcB`` names
#: session ``s29`` of the daemon ``pcB`` -- a remote guest -- as one token.
MENTION_RE = re.compile(
    r"(?<![\w.@-])@([A-Za-z0-9][A-Za-z0-9._-]*(?:@[A-Za-z0-9][A-Za-z0-9._-]*)?)")

#: A session name and a daemon (relay machine) name, joined: the name a
#: session of ANOTHER daemon wears as a guest of a thread here
#: (claunch-zh0l8). Local session names never hold ``@``
#: (daemon/manager._NAME_RE), so the form cannot collide with one.
REMOTE_NAME_RE = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)@([A-Za-z0-9][A-Za-z0-9._-]*)")


def split_remote(name) -> Optional[tuple[str, str]]:
    """``(session, machine)`` for a remote name ``<session>@<machine>``,
    None for a local session name (or anything else)."""
    m = REMOTE_NAME_RE.fullmatch(str(name or ""))
    return (m.group(1), m.group(2)) if m else None


def remote_name(session: str, machine: str) -> str:
    return f"{session}@{machine}"


#: Fenced code blocks and inline code spans (claunch-lzqdw). A name written
#: as an example -- ``@s3`` in an explanation, ``s2`` in a code sample -- is
#: not the sender naming that session, and reading it as one routes a message
#: nobody meant to send (a review reply quoting a mention reached the quoted
#: name and reported it as ``unknown_mentions``). Only the code is blanked,
#: keeping the line structure, so the mention positions of the prose around it
#: are unchanged.
_FENCE_RE = re.compile(r"^(```|~~~)[^\n]*\n.*?(?:^\1[^\n]*$|\Z)", re.MULTILINE | re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")


def _prose_only(text: str) -> str:
    """``text`` with fenced blocks and inline code spans blanked out."""
    def blank(match):
        return "\n" * match.group(0).count("\n")

    text = _FENCE_RE.sub(blank, text)
    return _INLINE_CODE_RE.sub(lambda m: " " * len(m.group(0)), text)


def parse_mentions(text) -> list[str]:
    """The ``@name`` tokens of a message body, in order, each once.

    Only the tokens: whether a name is a participant of the thread, and what
    an unknown one means, is the caller's call (daemon/threads_api.py).
    Names inside fenced blocks and inline code are not mentions
    (claunch-lzqdw): a body that explains ``@s3`` is talking about a mention,
    not making one."""
    out: list[str] = []
    for match in MENTION_RE.finditer(_prose_only(str(text or ""))):
        token = match.group(1).rstrip(".-")
        if token and token not in out:
            out.append(token)
    return out


def reply_notifies(muted, kind, body) -> bool:
    """Whether a reply puts up a notice card for the person (claunch-1a6ol).

    Every reply of a thread that is not muted does. A muted thread's replies
    do not, except those that wait on the person (user decision D1): an
    ``ask`` (thread_ask, and the run gate cards posted as one) and a message
    that names ``@user``."""
    if not muted:
        return True
    if kind == "ask":
        return True
    return USER in parse_mentions(body)


def new_nudge(at: float) -> dict:
    """The schedule an ask is posted with (claunch-8aw16.2): the first nudge
    is ``NUDGE_BASE`` seconds after the ask, and nothing has been sent yet."""
    return {"count": 0, "next_at": float(at) + NUDGE_BASE,
            "last_at": None, "stopped_at": None}


def nudge_due_at(msg: dict) -> Optional[float]:
    """When the ask's next nudge is due (epoch seconds), or None when its own
    message time cannot be read.

    An ask posted before this feature has no schedule block at all, and those
    are exactly the cards that sat unanswered for days -- giving them no
    nudge would keep the oldest problems quietest. Its message time stands in
    as the schedule's origin, so such an ask is due at the first tick after
    ``at + NUDGE_BASE``."""
    nudge = (msg.get("data") or {}).get("nudge") or {}
    when = nudge.get("next_at")
    if isinstance(when, (int, float)) and not isinstance(when, bool):
        return float(when)
    at = msg.get("at")
    if not at:
        return None
    try:
        stamp = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp() + NUDGE_BASE


class ThreadError(Exception):
    status = 400


class NotFound(ThreadError):
    status = 404


class Forbidden(ThreadError):
    status = 403


class Conflict(ThreadError):
    status = 409


_SCHEMA = """
CREATE TABLE IF NOT EXISTS threads (
    id TEXT PRIMARY KEY,
    session TEXT NOT NULL CHECK (length(session) > 0),
    title TEXT NOT NULL CHECK (length(title) > 0),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    opened_by TEXT NOT NULL CHECK (opened_by IN ('user', 'agent')),
    last_seq INTEGER NOT NULL DEFAULT 0,
    agent_read INTEGER NOT NULL DEFAULT 0,
    user_read INTEGER NOT NULL DEFAULT 0,
    user_read_at TEXT,
    -- claunch-lzqdw: how far the owner has been TYPED this thread's
    -- messages -- not how far it has read them (agent_read). A message
    -- routed away by its @-mentions is never typed here, so the position
    -- lags behind agent_read and the next delivery carries the skipped
    -- messages ahead of itself. NULL (not 0) on a row written before the
    -- column existed: nothing was recorded, so nothing is carried -- 0
    -- would mean everything was.
    typed_seq INTEGER,
    -- claunch-lzqdw.1: the newest message the carry window left out when the
    -- owner was last typed (NULL: none). The position above moves past it,
    -- so a screen that only read ``typed_seq`` would draw those messages as
    -- delivered.
    typed_skipped_to INTEGER,
    qa TEXT,
    quote TEXT,
    muted INTEGER NOT NULL DEFAULT 0,
    topic_summary TEXT,
    topic_by TEXT,
    topic_at TEXT,
    closed_seq INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS threads_session ON threads (session, status);
CREATE TABLE IF NOT EXISTS thread_reads (
    thread TEXT NOT NULL REFERENCES threads (id),
    seq INTEGER NOT NULL,
    at TEXT NOT NULL,
    PRIMARY KEY (thread, seq)
);
CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    thread TEXT NOT NULL REFERENCES threads (id),
    session TEXT NOT NULL,
    author TEXT NOT NULL CHECK (author IN ('user', 'agent', 'system', 'guest')),
    body TEXT NOT NULL,
    at TEXT NOT NULL,
    images TEXT,
    kind TEXT NOT NULL DEFAULT 'message' CHECK (kind IN ('message', 'ask', 'dispatch', 'system')),
    ref TEXT,
    data TEXT,
    files TEXT,
    guest TEXT,
    mid TEXT,
    reply_to TEXT,
    embeds TEXT,
    CHECK (length(body) > 0 OR images IS NOT NULL OR files IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS messages_thread ON messages (thread, seq);
CREATE INDEX IF NOT EXISTS messages_session ON messages (session, author, seq);
CREATE UNIQUE INDEX IF NOT EXISTS messages_ref ON messages (session, ref) WHERE ref IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS messages_mid ON messages (mid) WHERE mid IS NOT NULL;
CREATE TABLE IF NOT EXISTS guests (
    thread TEXT NOT NULL REFERENCES threads (id),
    session TEXT NOT NULL CHECK (length(session) > 0),
    invited_by TEXT NOT NULL,
    invited_at TEXT NOT NULL,
    read_seq INTEGER NOT NULL DEFAULT 0,
    -- claunch-lzqdw: the guest's own typed position, the owner's
    -- ``threads.typed_seq``. NULL when nothing was recorded.
    typed_seq INTEGER,
    -- claunch-lzqdw.1: the same skipped boundary per guest.
    typed_skipped_to INTEGER,
    brief TEXT NOT NULL DEFAULT '',
    preset TEXT NOT NULL DEFAULT '',
    brief_by TEXT NOT NULL DEFAULT '',
    brief_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (thread, session)
);
CREATE INDEX IF NOT EXISTS guests_session ON guests (session);
-- claunch-zh0l8: the threads of OTHER daemons a session of this one is a
-- guest in. The thread lives on its host; this row is only what a guest's
-- thread_list shows and where its thread_read/thread_reply are sent.
CREATE TABLE IF NOT EXISTS remote_guests (
    session TEXT NOT NULL,
    machine TEXT NOT NULL,
    thread TEXT NOT NULL,
    owner TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    topic_summary TEXT NOT NULL DEFAULT '',
    topic_by TEXT NOT NULL DEFAULT '',
    -- claunch-b4myo: what ``closed_seq`` and ``last_seq`` were on the host
    -- the last time it told this daemon about the thread, so the guest's own
    -- list can count what arrived after the close. NULL means the host has
    -- not said (an older daemon, or a row written before these columns
    -- existed); it is not zero. A closed remote row whose count is unknown
    -- is drawn unfolded rather than folded, because the posts folding would
    -- hide were never counted.
    closed_seq INTEGER,
    last_seq INTEGER,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (session, machine, thread)
);
CREATE INDEX IF NOT EXISTS remote_guests_thread ON remote_guests (thread);
-- claunch-8aw16.12: the threads the person marked as favorites. Keyed by the
-- thread id alone, so a local thread, a thread a session here is a guest in
-- and a remote guest thread (whose row lives on another daemon and has no
-- ``threads`` row here) are marked the same way. Only the person writes it.
CREATE TABLE IF NOT EXISTS thread_favorites (
    thread TEXT PRIMARY KEY,
    at TEXT NOT NULL
);
"""


_last_now = ""


def _link_row(r) -> Optional[dict]:
    """A link card's message row as the status clock reads it:
    ``{thread, seq, id, owner, poster, at, card}``, or None when the
    message carries no link card."""
    try:
        card = (json.loads(r["data"] or "null") or {}).get("link_card")
    except (ValueError, AttributeError):
        return None
    if not isinstance(card, dict):
        return None
    return {"thread": r["thread"], "seq": int(r["seq"]), "id": r["mid"], "owner": r["session"],
            "poster": r["guest"] or r["session"], "at": r["at"], "card": card}


def _now() -> str:
    """The current time to the second, never earlier than one this process
    already stamped: the wall clock can step back (VM time sync), and threads
    sort by these stamps."""
    global _last_now
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    _last_now = stamp = max(stamp, _last_now)
    return stamp


def _exclude_args(ids) -> tuple:
    """The parameter tuple for :func:`_not_in`'s placeholders."""
    return tuple(str(i) for i in (ids or ()))


#: The fields of the rail's watermark (claunch-ke84b), in token order. The
#: token is what the dashboard sends back as `since`; it is not a hash, so the
#: daemon can read the old values out of it and pick the sessions that moved.
RAIL_MARK_FIELDS = ("seq", "at", "threads", "open", "titles", "muted")
_RAIL_TOKEN_SEP = "|"


def _rail_token(mark: dict) -> str:
    """The watermark as the wire value: url-safe base64, so it rides a query
    string untouched (an ISO stamp carries ``+`` and ``:``, and a ``+`` in a
    query is a space to some parsers). Short enough for every poll's address;
    the caller only ever echoes it."""
    raw = _RAIL_TOKEN_SEP.join(str(mark[k]) for k in RAIL_MARK_FIELDS)
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _rail_mark_of(token) -> "dict | None":
    """The watermark a caller sent back, or None when it is not one ours.

    Anything unreadable is None, and None makes the caller take the whole
    answer: a stale or foreign token is not evidence that nothing changed."""
    try:
        raw = str(token)
        raw = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()
        parts = raw.split(_RAIL_TOKEN_SEP)
        if len(parts) != len(RAIL_MARK_FIELDS):
            return None
        seq, at, threads, open_, titles, muted = parts
        return {"seq": int(seq), "at": at, "threads": int(threads),
                "open": int(open_), "titles": int(titles), "muted": int(muted)}
    except (TypeError, ValueError):
        return None


def _not_in(column: str, ids) -> str:
    """``AND (<column> IS NULL OR <column> NOT IN (?,...))``, or ``""``.

    The 「답변 대기」 reads drop the asks whose run no longer waits on the gate
    (claunch-8aw16.1). The run is the authority for that and lives outside this
    database, so the caller decides and hands the message ids back here rather
    than joining a second source of truth into the SQL.

    The ``IS NULL`` arm is not decoration: a message written before the
    ``mid`` column existed has no id to exclude, and ``NULL NOT IN (...)``
    evaluates to NULL, which a ``WHERE`` treats as false -- the row would
    vanish from the list and the count the moment any exclusion is passed.
    A row nobody could name is a row nobody judged, so it stays counted
    (claunch-8aw16.1 review; the column is backfilled on open, but a store
    handed an exclusion must not depend on that having run)."""
    values = _exclude_args(ids)
    if not values:
        return ""
    return f" AND ({column} IS NULL OR {column} NOT IN ({','.join('?' for _ in values)}))"


def _text(value, name: str, cap: int, *, required: bool = True) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ThreadError(f"{name} must be a string")
    value = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if required and not value:
        raise ThreadError(f"{name} is required")
    if len(value) > cap:
        raise ThreadError(f"{name} is longer than {cap} characters")
    return value


def _qa_id(value) -> Optional[str]:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not re.fullmatch(r"qa-[0-9a-f]{1,32}", value.strip()):
        raise ThreadError("qa must be a QA question id (qa-xxxxxxxx)")
    return value.strip()


_IMAGE_NAME = re.compile(r"[0-9a-f]{20}\.(png|jpg|gif|webp)")


def _images(value) -> list[dict]:
    """``images`` of a write: ``[{name, type, bytes}]`` as the route stored
    them (daemon/thread_images.py). Only the shape is checked here; the
    files themselves are the route's."""
    if value in (None, []):
        return []
    if not isinstance(value, list):
        raise ThreadError("images must be a list")
    if len(value) > MAX_IMAGES:
        raise ThreadError(f"a message carries at most {MAX_IMAGES} images ({len(value)} given)")
    out = []
    for item in value:
        if not (isinstance(item, dict) and isinstance(item.get("name"), str)
                and _IMAGE_NAME.fullmatch(item["name"])):
            raise ThreadError(f"{item!r} is not a stored thread image")
        out.append({"name": item["name"], "type": str(item.get("type") or ""),
                    "bytes": int(item.get("bytes") or 0)})
    return out


_FILE_ID = re.compile(r"[0-9a-f]{20}")


def _files(value) -> list[dict]:
    """``files`` of a write: ``[{id, name, bytes}]`` as the route kept them
    (daemon/uploads.py). Only the shape is checked here."""
    if value in (None, []):
        return []
    if not isinstance(value, list):
        raise ThreadError("files must be a list")
    if len(value) > MAX_FILES:
        raise ThreadError(f"a message carries at most {MAX_FILES} files ({len(value)} given)")
    out = []
    for item in value:
        if not (isinstance(item, dict) and isinstance(item.get("id"), str) and _FILE_ID.fullmatch(item["id"])
                and isinstance(item.get("name"), str) and item["name"]):
            raise ThreadError(f"{item!r} is not a kept thread file")
        out.append({"id": item["id"], "name": item["name"], "bytes": int(item.get("bytes") or 0)})
    return out


def as_flag(value) -> int:
    """A boolean field from a request: true, \"true\", \"1\", 1 are on."""
    if isinstance(value, str):
        return 1 if value.strip().lower() in ("1", "true", "yes", "on") else 0
    return 1 if value else 0


def _excerpt(body: str) -> str:
    """The first non-blank line of a message, cut to RAIL_EXCERPT."""
    line = next((ln.strip() for ln in (body or "").splitlines() if ln.strip()), "")
    return line if len(line) <= RAIL_EXCERPT else line[:RAIL_EXCERPT - 1] + "…"


def _reply_excerpt(body: str, images, files=None) -> str:
    """A reply's notice line: its excerpt, with the pictures it carries
    counted (claunch-euaz6) so an images-only reply is not a blank card --
    the same wording as the threads pane's list (threads-pane.js lastLine)."""
    text = _excerpt(body)
    n = len(json.loads(images)) if images else 0
    k = len(json.loads(files)) if files else 0
    if n:
        text = f"{text} 🖼{n}" if text else f"🖼 이미지 {n}장"
    if k:
        text = f"{text} 📎{k}" if text else f"📎 파일 {k}개"
    return text


def _default_title(db, session: str) -> str:
    """``Thread #N`` for a thread opened without a title: N counts the
    session's threads (closed ones too), moved past a title already taken."""
    n = db.execute("SELECT COUNT(*) FROM threads WHERE session = ?", (session,)).fetchone()[0] + 1
    while db.execute("SELECT 1 FROM threads WHERE session = ? AND title = ?",
                     (session, f"Thread #{n}")).fetchone():
        n += 1
    return f"Thread #{n}"


def _author(actor: str) -> str:
    return USER if actor == USER else AGENT


def _brief_fields(r) -> dict:
    """A guest row's role (claunch-c6uni): ``brief`` as stored ("" is the
    reviewer role), ``preset``, ``role`` (the preset's label, for the pane),
    and who set it when (empty for a guest that kept the default)."""
    keys = r.keys() if hasattr(r, "keys") else ()
    brief = (r["brief"] if "brief" in keys else "") or ""
    pid = (r["preset"] if "preset" in keys else "") or ""
    return {"brief": brief, "preset": pid or (guest_brief.REVIEWER if not brief else guest_brief.CUSTOM),
            "role": guest_brief.label(pid, brief),
            "brief_by": (r["brief_by"] if "brief_by" in keys else "") or "",
            "brief_at": (r["brief_at"] if "brief_at" in keys else "") or ""}


def _typed_fields(r) -> dict:
    """A reader's delivery cursor as a screen reads it (claunch-lzqdw.1):
    ``typed_seq`` is how far messages were typed into it (None: nothing was
    recorded) and ``typed_skipped_to`` the newest message the carry window
    left out when it was last typed (None: none). The two are different
    facts -- the cursor moves past a skipped stretch, so the cursor alone
    would show those messages as delivered."""
    keys = r.keys() if hasattr(r, "keys") else ()
    ts = r["typed_seq"] if "typed_seq" in keys else None
    sk = r["typed_skipped_to"] if "typed_skipped_to" in keys else None
    return {"typed_seq": None if ts is None else int(ts),
            "typed_skipped_to": None if sk is None else int(sk)}


def _thread(r: sqlite3.Row, unread: int = 0, last: Optional[dict] = None,
            guests: Optional[list] = None, reads: Optional[list] = None,
            user_unread: int = 0, favorite: bool = False) -> dict:
    out = {
        "id": r["id"],
        "session": r["session"],
        "title": r["title"],
        "status": r["status"],
        "opened_by": r["opened_by"],
        "last_seq": r["last_seq"],
        "agent_read": r["agent_read"],
        # how far the owner was typed this thread's messages, and the newest
        # one its carry window skipped (claunch-lzqdw.1)
        **_typed_fields(r),
        # where the person stopped reading (dashboard thread panel, th-e526d4)
        "user_read": r["user_read"] if "user_read" in r.keys() else 0,
        "user_read_at": r["user_read_at"] if "user_read_at" in r.keys() else None,
        # what the person has not read yet, counted from that stored position
        # (claunch-8aw16.6): the rows after ``user_read`` that the person did
        # not write itself. Derived, never recomputed from times -- a message
        # is unread exactly while its ``seq`` is past the cursor.
        "user_unread": user_unread,
        "agent_unread": unread,
        "qa": r["qa"],
        # the message of another thread this one was started from
        # (claunch-vkkmp.1.1.1), or None
        "quote": json.loads(r["quote"]) if r["quote"] is not None else None,
        # the person gets no notice card for its messages (claunch-1a6ol);
        # its list row, unread marks and content stay as they are
        "muted": bool(r["muted"]) if "muted" in r.keys() else False,
        # the person marked it as a favorite (claunch-8aw16.12); the threads
        # page gathers these across sessions
        "favorite": bool(favorite),
        # what the thread is about now, as its agent wrote it (claunch-f9q9z):
        # a separate field from ``title`` so the pane shows the person's name
        # and the agent's summary side by side
        "topic_summary": r["topic_summary"] if "topic_summary" in r.keys() else None,
        "topic_by": r["topic_by"] if "topic_by" in r.keys() else None,
        "topic_at": r["topic_at"] if "topic_at" in r.keys() else None,
        # what ``last_seq`` was when the thread was closed (claunch-8aw16.16),
        # and the messages that arrived after it. A closed thread with
        # ``new_posts`` is drawn in the list, never folded away; an open one
        # reads 0. Counted from seqs, not from times.
        "closed_seq": r["closed_seq"] if "closed_seq" in r.keys() else 0,
        "new_posts": (max(0, int(r["last_seq"]) - int(r["closed_seq"]))
                      if r["status"] == "closed" and "closed_seq" in r.keys() else 0),
        "last": _last_without_work_rows(last),
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
    }
    if guests is not None:
        out["guests"] = guests
    if reads is not None:
        # one row per read position: the timeline closes a report at the first
        # read that reached it (claunch-ue1q6.3.1)
        out["user_reads"] = reads
    return out


def _message(r: sqlite3.Row) -> dict:
    raw = r["images"]
    out = {"seq": r["seq"], "id": r["mid"], "thread": r["thread"], "author": r["author"], "body": r["body"],
           "at": r["at"], "images": json.loads(raw) if raw else [], "kind": r["kind"]}
    if r["reply_to"] is not None:
        out["reply_to"] = r["reply_to"]
    if r["files"]:
        out["files"] = json.loads(r["files"])
    if r["ref"] is not None:
        out["ref"] = r["ref"]
    if r["data"] is not None:
        out["data"] = json.loads(r["data"])
    if r["embeds"] is not None:
        out["embeds"] = json.loads(r["embeds"])
    if r["guest"] is not None:
        out["guest"] = r["guest"]
    return out


def _quote(value) -> Optional[str]:
    """The message another thread was started from, as stored (claunch-vkkmp.1.1.1).

    ``thread`` and ``id`` name the source; ``who``, ``at`` and ``text`` are
    the copy of what it said when the thread was opened. The store keeps the
    copy rather than reading the source on every draw: the pane and the
    archive page then show the same box, and closing or renaming the source
    thread changes neither."""
    if value in (None, {}):
        return None
    if not isinstance(value, dict):
        raise ThreadError("quote must be an object: {thread, id, who?, at?, text?}")
    out = {}
    for key, raw in value.items():
        if raw in (None, ""):
            continue
        if not isinstance(key, str) or not isinstance(raw, str):
            raise ThreadError("quote is an object of strings: {thread, id, who?, at?, text?}")
        out[key] = raw[:MAX_BODY]
    for key in ("thread", "id"):
        if not out.get(key):
            raise ThreadError(f"quote.{key} is required: the message the thread was started from")
    return json.dumps(out, ensure_ascii=False)


# The embed grammar lives with the card kinds (claunch-gi2ru): each kind
# declares how it is written, resolved and acted on in ``thread_cards``. The
# names below stay for the modules that import them from here.
THREAD_ID_RE = thread_cards.THREAD_ID_RE
EMBED_MAX = thread_cards.EMBED_MAX
PLAN_REF_RE = thread_cards.PLAN_REF_RE


def _embeds(value) -> Optional[str]:
    """The references this message embeds (claunch-8aw16.10/11, claunch-gi2ru).

    References only -- ``[{"thread": "th-…", "id": "m-…"}]`` for a message,
    ``[{"plan": {"session": "…", "item": "…"}}]`` for a plan item,
    ``[{"gds6": {"ws": "…", "run": "…", "key": "…"}}]`` for a gds6 design
    decision -- because the user chose a live reference over a snapshot: a
    read resolves the card from the original, so an edited or deleted message
    shows through instead of leaving a stale copy, and a plan item or a
    decision shows its state as it stands now.

    A message reference is written ``m-xxxxxxxx`` (the owning thread is looked
    up on the read when this store holds it) or ``<th-id>/m-xxxxxxxx``. A bare
    ``m-xxxxxxxx`` this store does not hold is reported missing on the read --
    there is no thread id to ask about it. A ``<th-id>/m-xxxxxxxx`` this store
    does not hold is resolved remotely when the reader is a guest of that
    thread on another daemon (title and owner session only), and reported
    missing otherwise. The other kinds are written ``<kind>:<...>``; each
    kind's grammar is in :mod:`claude_launcher.thread_cards`."""
    try:
        out = thread_cards.parse_embeds(value)
    except thread_cards.EmbedError as exc:
        raise ThreadError(str(exc)) from None
    return None if out is None else json.dumps(out, ensure_ascii=False)


#: A work report (claunch-z9bx5): the list of work a session is watching and
#: the sessions each item belongs to, written as one message the pane draws as
#: a card. The states are a closed set so the card can mark each row the same
#: way in every report; what a state does not say goes in the row's ``note``.
WORK_STATES = ("todo", "doing", "review", "waiting", "blocked", "landed", "done", "stopped")
#: The states as the card and the text form print them.
WORK_STATE_LABELS = {"todo": "예정", "doing": "진행 중", "review": "리뷰 중", "waiting": "대기",
                     "blocked": "막힘", "landed": "착지됨", "done": "완료", "stopped": "중단"}
WORK_MAX_ITEMS = 30
WORK_MAX_SESSIONS = 8
WORK_MAX_HEADING = 200
WORK_MAX_TITLE = 300
WORK_MAX_NOTE = 500
WORK_ISSUE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,79}")
WORK_SESSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,79}(@[A-Za-z0-9_.\-]{1,80})?")
WORK_HEADING = "작업 현황"


def _last_without_work_rows(last: Optional[dict]) -> Optional[dict]:
    """A thread row's last message without a work report's rows.

    The row rides in every thread list, which is polled; the rows are in the
    message itself (and, as text, in its body), so the row keeps only their
    count. A copy: the caller's message keeps its data."""
    work = (last.get("data") or {}).get("work_report") if isinstance(last, dict) else None
    if not isinstance(work, dict):
        return last
    return {**last, "data": {**last["data"], "work_report": {"items": len(work.get("items") or [])}}}


def work_report(value) -> Optional[dict]:
    """A work report as the store keeps it, or None when none was given.

    ``{"heading"?: str, "items": [{"title": str, "state": str, "issue"?: str,
    "sessions"?: [str], "note"?: str}]}``. Every item names what the work is
    and one of :data:`WORK_STATES`; the issue id and the session names are
    kept as written (the pane links them, nothing is resolved here), so the
    report is the state its author saw when it was written."""
    if value in (None, {}):
        return None
    if not isinstance(value, dict):
        raise ThreadError("work must be an object with 'items'")
    unknown = sorted(set(value) - {"heading", "items"})
    if unknown:
        raise ThreadError("work has no field " + ", ".join(unknown) + ": it holds 'heading' and 'items'")
    items = value.get("items")
    if not isinstance(items, list) or not items:
        raise ThreadError("work.items must be a non-empty list")
    if len(items) > WORK_MAX_ITEMS:
        raise ThreadError(f"work.items holds at most {WORK_MAX_ITEMS} items")
    out: dict = {}
    heading = value.get("heading")
    if heading not in (None, ""):
        out["heading"] = _work_line(heading, "work.heading", WORK_MAX_HEADING)
    rows = []
    for n, raw in enumerate(items, 1):
        where = f"work.items[{n}]"
        if not isinstance(raw, dict):
            raise ThreadError(f"{where} must be an object")
        extra = sorted(set(raw) - {"title", "state", "issue", "sessions", "note"})
        if extra:
            raise ThreadError(f"{where} has no field " + ", ".join(extra)
                              + ": an item holds title, state, issue, sessions, note")
        row = {"title": _work_line(raw.get("title"), f"{where}.title", WORK_MAX_TITLE)}
        state = raw.get("state")
        if state not in WORK_STATES:
            raise ThreadError(f"{where}.state is one of " + ", ".join(WORK_STATES))
        row["state"] = state
        issue = raw.get("issue")
        if issue not in (None, ""):
            issue = str(issue).strip()
            if not WORK_ISSUE_RE.fullmatch(issue):
                raise ThreadError(f"{where}.issue {issue!r} is not an issue id")
            row["issue"] = issue
        sessions = raw.get("sessions")
        if sessions not in (None, []):
            if not isinstance(sessions, list):
                raise ThreadError(f"{where}.sessions must be a list of session names")
            if len(sessions) > WORK_MAX_SESSIONS:
                raise ThreadError(f"{where}.sessions holds at most {WORK_MAX_SESSIONS} names")
            names = []
            for s in sessions:
                name = str(s).strip().lstrip("@") if isinstance(s, str) else ""
                if not WORK_SESSION_RE.fullmatch(name):
                    raise ThreadError(f"{where}.sessions holds {s!r}, which is not a session name")
                if name not in names:
                    names.append(name)
            row["sessions"] = names
        note = raw.get("note")
        if note not in (None, ""):
            row["note"] = _work_line(note, f"{where}.note", WORK_MAX_NOTE)
        rows.append(row)
    out["items"] = rows
    return out


def _work_line(value, what: str, limit: int) -> str:
    """One line of a work report: text, trimmed, with no line break."""
    if not isinstance(value, str) or not value.strip():
        raise ThreadError(f"{what} is required")
    line = " ".join(value.split())
    if len(line) > limit:
        raise ThreadError(f"{what} is at most {limit} characters")
    return line


def work_report_text(report: dict) -> str:
    """The report as markdown: what a reader without the card gets (a block
    typed into a terminal, a notice, ``thread_read``, the CLI). One row per
    item -- state, title, then the issue and sessions in brackets, then the
    note -- which is the form the reports were written in by hand."""
    lines = [f"**{report.get('heading') or WORK_HEADING}** ({len(report['items'])}건)"]
    for row in report["items"]:
        line = f"- [{WORK_STATE_LABELS[row['state']]}] {row['title']}"
        refs = ([row["issue"]] if row.get("issue") else []) + list(row.get("sessions") or [])
        if refs:
            line += " (" + ", ".join(refs) + ")"
        if row.get("note"):
            line += f" — {row['note']}"
        lines.append(line)
    return "\n".join(lines)


def work_report_body(text, report: dict) -> str:
    """The body of a work report message: the author's own lead text, if any,
    then the report's text form.

    The length check is here because the fields' own limits do not bound it:
    thirty rows at the title and note limits come to more than
    :data:`MAX_BODY`. Every writer builds the body with this function (the
    store, the relay to another daemon, the MCP tool before it opens a
    thread), so the refusal names the report and comes before anything is
    written."""
    if text is not None and not isinstance(text, str):
        raise ThreadError("text must be a string")
    lead = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    body = (lead + "\n\n" if lead else "") + work_report_text(report)
    if len(body) > MAX_BODY:
        raise ThreadError(
            f"the work report as text is {len(body)} characters, at most {MAX_BODY}: "
            "shorten the titles and notes, or post fewer items")
    return body


#: A gds6 page link card (claunch-qssy1): a card that opens one planner screen
#: of a gds6 workspace. The poster names the workspace and a hash route under
#: ``/w/<workspace>/plane/``; the address (LAN, relay) is never written here --
#: the thread read joins the route to every public address the daemon setting
#: names, so a changed relay moves every card. ``state`` is the daemon's: what
#: the gds6 status read last said about the screen (waiting / answered / gone).
LINK_FIELDS = ("workspace", "path", "title", "scope_id", "scope_title", "milestone", "worker",
               "question", "recommendation", "waiting", "decision", "waiting_session")
LINK_REQUIRED = ("workspace", "path", "title")
LINK_LABELS = {"scope_id": "범위", "milestone": "마일스톤", "worker": "작업자", "question": "질문",
               "recommendation": "추천", "waiting": "대기 중", "decision": "결정",
               "waiting_session": "대기 세션"}
LINK_MAX_LINE = 500
LINK_MAX_TITLE = 200
LINK_MAX_ROUTE = 500
LINK_WORKSPACE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,79}")
LINK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:\-]{0,119}")
#: The characters a route may hold: the unreserved and sub-delim set of a URL
#: fragment, ``%`` escapes included. No quote, angle bracket, backslash or
#: space, so the route is the same string in an href and in a terminal.
LINK_ROUTE_RE = re.compile(r"#/[A-Za-z0-9\-._~!$&()*+,;=:@/?%]*")
#: The final states of :func:`link_card` ``state.status``.
LINK_FINAL = ("answered", "gone")


def link_route(value) -> str:
    """A planner hash route as kept: ``#/frames/f1?tab=delivery``.

    The route is relative to the workspace's planner screen
    (``/w/<workspace>/plane/``): it starts with ``#/`` (a leading ``/plane/``
    is dropped, the form the issue examples are written in), and names no
    scheme, host, parent segment (``..``, escaped or not), empty segment
    (``//``) or backslash. Which routes gds6 serves is gds6's: any route of
    that form is kept."""
    if not isinstance(value, str) or not value.strip():
        raise ThreadError("link.path is required: a hash route under /w/<workspace>/plane/, e.g. "
                          "#/frames/<frame>?tab=delivery")
    route = value.strip()
    for prefix in ("/plane/", "plane/"):
        if route.startswith(prefix):
            route = route[len(prefix):]
            break
    if not route.startswith("#/"):
        raise ThreadError(f"link.path {value!r} is not a hash route: it starts with '#/' and is relative "
                          "to /w/<workspace>/plane/ (no scheme, host or /w/ prefix)")
    if len(route) > LINK_MAX_ROUTE:
        raise ThreadError(f"link.path is at most {LINK_MAX_ROUTE} characters")
    if not LINK_ROUTE_RE.fullmatch(route):
        raise ThreadError(f"link.path {value!r} holds a character a route does not take")
    if re.search(r"%(?![0-9A-Fa-f]{2})", route):
        raise ThreadError(f"link.path {value!r} holds a broken %-escape")
    try:
        plain = urllib.parse.unquote(route, errors="strict")
    except UnicodeDecodeError:
        raise ThreadError(f"link.path {value!r} holds a broken %-escape") from None
    if "//" in plain or "\\" in plain or "://" in plain or ".." in plain:
        raise ThreadError(f"link.path {value!r} names a parent, host or empty segment: "
                          "a route stays under the workspace's planner screen")
    return route


def link_card(value) -> Optional[dict]:
    """A link card as the store keeps it, or None when none was given.

    ``{workspace, path, title, scope_id?, scope_title?, milestone?, worker?,
    question?, recommendation?, waiting?, decision?, waiting_session?}``, each
    one line. Whether the workspace is one the daemon knows is the API's
    check (it needs the boards); this checks the form."""
    if value in (None, {}):
        return None
    if not isinstance(value, dict):
        raise ThreadError("link must be an object with 'workspace', 'path' and 'title'")
    unknown = sorted(set(value) - set(LINK_FIELDS))
    if unknown:
        raise ThreadError("link has no field " + ", ".join(unknown) + ": it holds " + ", ".join(LINK_FIELDS))
    for k in LINK_REQUIRED:
        if value.get(k) in (None, ""):
            raise ThreadError(f"link.{k} is required" + (
                ": the gds6 planner workspace (e.g. shelter-zero); the root /plane/ is not linked"
                if k == "workspace" else ""))
    ws = value.get("workspace")
    if not isinstance(ws, str) or not LINK_WORKSPACE_RE.fullmatch(ws.strip()):
        raise ThreadError(f"link.workspace {ws!r} is not a workspace name")
    out = {"workspace": ws.strip(), "path": link_route(value.get("path")),
           "title": _work_line(value.get("title"), "link.title", LINK_MAX_TITLE)}
    for k in LINK_FIELDS[3:]:
        raw = value.get(k)
        if raw in (None, ""):
            continue
        line = _work_line(raw, f"link.{k}", LINK_MAX_LINE)
        if k in ("scope_id", "decision") and not LINK_ID_RE.fullmatch(line):
            raise ThreadError(f"link.{k} {raw!r} is not an id")
        if k == "waiting_session" and (not WORK_SESSION_RE.fullmatch(line) or "@" in line):
            raise ThreadError(f"link.waiting_session {raw!r} is not a session name of this daemon")
        out[k] = line
    return out


def link_card_text(card: dict) -> str:
    """The card as markdown for readers without it (a terminal block, a
    notice, ``thread_read``): enough to find the screen and to answer --
    the workspace and route, the question and the recommendation."""
    lines = [f"**[gds6 링크] {card['title']}**"]
    if card.get("scope_id") or card.get("scope_title"):
        lines.append(f"- {LINK_LABELS['scope_id']}: "
                     + " ".join(x for x in (card.get("scope_id"), card.get("scope_title")) if x))
    for k in ("milestone", "worker", "question", "recommendation", "waiting", "decision", "waiting_session"):
        if card.get(k):
            lines.append(f"- {LINK_LABELS[k]}: {card[k]}")
    lines.append(f"- 화면: {card['workspace']} /w/{card['workspace']}/plane/{card['path']}")
    return "\n".join(lines)


def link_card_body(text, card: dict) -> str:
    """The body of a link card message: the author's lead, then the text form."""
    if text is not None and not isinstance(text, str):
        raise ThreadError("text must be a string")
    lead = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    body = (lead + "\n\n" if lead else "") + link_card_text(card)
    if len(body) > MAX_BODY:
        raise ThreadError(f"the link card as text is {len(body)} characters, at most {MAX_BODY}")
    return body


#: A shell request card (claunch-ontps): a proposal an agent put in its own
#: session's shell (``shell_suggest``), posted in a thread so the user sees it
#: where they read the session and can accept it there. The fields come from
#: the daemon's proposal record, never from the poster's own words, so the
#: card shows the input the accept will type.
SHELL_REQUEST_ID_RE = re.compile(r"sh-[0-9a-f]{1,32}")
SHELL_REQUEST_MAX_TEXT = 4096
SHELL_REQUEST_MAX_WHY = 1000


def shell_request(value) -> Optional[dict]:
    """A shell request as the store keeps it, or None when none was given.

    ``{"session": str, "suggestion": "sh-...", "text": str, "why"?: str}``:
    the session whose shell the proposal is in, its id in that shell's queue,
    the exact input, and the proposer's one-sentence reason. Whether the
    proposal is still waiting is not kept here: the pane reads the queue when
    it draws the card, so the card says what the queue says now."""
    if value in (None, {}):
        return None
    if not isinstance(value, dict):
        raise ThreadError("shell must be an object with 'session', 'suggestion' and 'text'")
    unknown = sorted(set(value) - {"session", "suggestion", "text", "why"})
    if unknown:
        raise ThreadError("shell has no field " + ", ".join(unknown)
                          + ": it holds session, suggestion, text, why")
    session = value.get("session")
    if not isinstance(session, str) or not WORK_SESSION_RE.fullmatch(session.strip()) or "@" in session:
        raise ThreadError("shell.session must be a session name")
    sid = value.get("suggestion")
    if not isinstance(sid, str) or not SHELL_REQUEST_ID_RE.fullmatch(sid.strip()):
        raise ThreadError("shell.suggestion must be a suggestion id (sh-xxxxxx)")
    text = value.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ThreadError("shell.text is required")
    if len(text) > SHELL_REQUEST_MAX_TEXT:
        raise ThreadError(f"shell.text is at most {SHELL_REQUEST_MAX_TEXT} characters")
    out = {"session": session.strip(), "suggestion": sid.strip(), "text": text.strip()}
    why = value.get("why")
    if why not in (None, ""):
        if not isinstance(why, str):
            raise ThreadError("shell.why must be a string")
        if len(why) > SHELL_REQUEST_MAX_WHY:
            raise ThreadError(f"shell.why is at most {SHELL_REQUEST_MAX_WHY} characters")
        out["why"] = " ".join(why.split())
    return out


def shell_request_text(req: dict) -> str:
    """The request as markdown, for every reader that draws no card (a block
    typed into a terminal, a notice, ``thread_read``): what would run, why,
    and where the user decides. The fence is longer than any run of
    backticks in the input, so the input cannot close it."""
    longest = max((len(m) for m in re.findall(r"`+", req["text"])), default=0)
    fence = "`" * max(3, longest + 1)
    lines = [f"**실행 요청** — `{req['session']}` 세션의 셸 ({req['suggestion']})",
             fence + "sh", req["text"], fence]
    if req.get("why"):
        lines.append(f"이유: {req['why']}")
    lines.append("수락하면 이 입력이 세션의 셸에 입력되어 실행됩니다. 이 카드나 세션의 "
                 "❯ cli 창에서 수락·거절합니다.")
    return "\n".join(lines)


def shell_request_body(text, req: dict) -> str:
    """The body of a shell request message: the author's lead, if any, then
    the request's text form. Checked here, like a work report's body, so a
    refusal comes before anything is written."""
    if text is not None and not isinstance(text, str):
        raise ThreadError("text must be a string")
    lead = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    body = (lead + "\n\n" if lead else "") + shell_request_text(req)
    if len(body) > MAX_BODY:
        raise ThreadError(f"the shell request as text is {len(body)} characters, at most {MAX_BODY}")
    return body


def _kind(value) -> str:
    value = value or "message"
    if value not in KINDS:
        raise ThreadError("kind is one of " + ", ".join(KINDS))
    return value


def _data(value) -> Optional[str]:
    if value in (None, {}):
        return None
    if not isinstance(value, dict):
        raise ThreadError("data must be an object")
    return json.dumps(value, ensure_ascii=False)


#: v3 (claunch-shl2r): ``messages`` gains ``images`` and a body may be empty
#: when a picture is the message. v4 (claunch-iw5i8.12.1): it gains ``kind``,
#: ``ref`` and ``data``, and ``author`` may be ``system``. v5 (claunch-5gpcf):
#: it gains ``files``, and a body may be empty when files are the message. v6 (claunch-p9wes):
#: it gains ``guest`` and ``author`` may be ``guest``. SQLite cannot change
#: a CHECK, so an older table is rebuilt under the new definition with every
#: row and seq kept; ``{cols}`` is the columns the old table has.
_REBUILD_MESSAGES = """
ALTER TABLE messages RENAME TO messages_old;
DROP INDEX IF EXISTS messages_thread;
DROP INDEX IF EXISTS messages_session;
CREATE TABLE messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    thread TEXT NOT NULL REFERENCES threads (id),
    session TEXT NOT NULL,
    author TEXT NOT NULL CHECK (author IN ('user', 'agent', 'system', 'guest')),
    body TEXT NOT NULL,
    at TEXT NOT NULL,
    images TEXT,
    kind TEXT NOT NULL DEFAULT 'message' CHECK (kind IN ('message', 'ask', 'dispatch', 'system')),
    ref TEXT,
    data TEXT,
    files TEXT,
    guest TEXT,
    mid TEXT,
    reply_to TEXT,
    embeds TEXT,
    CHECK (length(body) > 0 OR images IS NOT NULL OR files IS NOT NULL)
);
INSERT INTO messages ({cols}) SELECT {cols} FROM messages_old ORDER BY seq;
DROP TABLE messages_old;
"""

#: v7 (claunch-vkkmp): every message already written gets an id. Derived
#: from ``seq``, which is unique and stable (a rebuild keeps it), so the
#: backfill cannot collide with itself; new ids are random and the insert
#: retries on the one-in-a-store chance that one lands on a derived value.
_BACKFILL_MID = "UPDATE messages SET mid = printf('m-%08x', seq) WHERE mid IS NULL;"

#: A message's referenceable id (claunch-vkkmp): ``m-`` and eight hex
#: digits, unique across the whole store. Longer than a thread id because a
#: store holds far more messages than threads, and a migration stamps the
#: whole table at once -- six digits would collide in a table of a few
#: thousand rows.
MID_PREFIX = "m-"
_MID_RE = re.compile(r"m-[0-9a-f]{8}")

#: How many ids one ``mid IN (...)`` statement names (claunch-jh22y). SQLite's
#: bound-variable cap is 999 on older builds and far higher on current ones;
#: 500 stays under the older cap and is above any page ``read`` returns, so
#: only a deliberately huge batch is split.
_MID_CHUNK = 500


def new_mid() -> str:
    return MID_PREFIX + secrets.token_hex(4)


class ThreadStore:
    """One SQLite file for the daemon (``daemon_dir()/threads.sqlite3``)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite_shared.SharedConnection(self.path, row_factory=sqlite3.Row)
        # thread id -> what the open write stored there (see _write)
        self._posted: Optional[dict] = None
        with self._connect() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise ThreadError(f"{self.path} has schema version {version}; this claunch knows {SCHEMA_VERSION}")
            cols = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
            if cols and "qa" not in cols:
                # v2 (claunch-78dpm): the QA question a thread is about.
                db.execute("ALTER TABLE threads ADD COLUMN qa TEXT")
            if cols and "user_read" not in cols:
                # th-e526d4: where the person stopped reading in the
                # dashboard's thread panel. The timeline closes a thread
                # report when this reaches the message it is about.
                db.execute("ALTER TABLE threads ADD COLUMN user_read INTEGER NOT NULL DEFAULT 0")
                db.execute("ALTER TABLE threads ADD COLUMN user_read_at TEXT")
            if cols and "user_first_read_at" in cols:
                # claunch-ue1q6.3.1 took that column back out: one first-read
                # time cannot say when a report written after it was read. The
                # backfill below moves what it holds into thread_reads.
                db.execute("UPDATE threads SET user_read_at = COALESCE(user_read_at, user_first_read_at)"
                           " WHERE user_read_at IS NULL AND user_first_read_at IS NOT NULL")
            mcols = {r[1] for r in db.execute("PRAGMA table_info(messages)")}
            if mcols and "guest" not in mcols:
                cols = ", ".join(c for c in ("seq", "thread", "session", "author", "body", "at", "images",
                                             "kind", "ref", "data", "files") if c in mcols)
                db.executescript("BEGIN IMMEDIATE;" + _REBUILD_MESSAGES.format(cols=cols) + "COMMIT;")
                mcols = {r[1] for r in db.execute("PRAGMA table_info(messages)")}
            if mcols and "mid" not in mcols:
                # v7 (claunch-vkkmp): a message's referenceable id and the
                # message it replies to. Columns only -- no CHECK changes, so
                # the table is altered, not rebuilt.
                db.execute("ALTER TABLE messages ADD COLUMN mid TEXT")
                db.execute("ALTER TABLE messages ADD COLUMN reply_to TEXT")
                mcols = {r[1] for r in db.execute("PRAGMA table_info(messages)")}
            if cols and "quote" not in cols:
                # v8 (claunch-vkkmp.1.1.1): the message of another thread this
                # one was started from. It sits on the thread, not on a
                # message: ``reply_to`` never points outside its own
                # conversation, and a thread opened with no first message has
                # no bubble to draw the quote on. The record keeps a copy of
                # what the source said (who, when, text), so the box draws the
                # same on both screens and closing the source changes nothing.
                db.execute("ALTER TABLE threads ADD COLUMN quote TEXT")
                cols = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
            if cols and "muted" not in cols:
                # v9 (claunch-1a6ol): the thread puts up no notice card for the
                # person. Existing threads are not muted.
                db.execute("ALTER TABLE threads ADD COLUMN muted INTEGER NOT NULL DEFAULT 0")
                cols = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
            if cols and "topic_summary" not in cols:
                # v10 (claunch-f9q9z): the agent's own one-or-two-line account of what
                # the thread is about now. It is a field of its own -- the
                # title stays the name the person (or the opener) gave it, so
                # the pane can show both and say which is which.
                db.execute("ALTER TABLE threads ADD COLUMN topic_summary TEXT")
                db.execute("ALTER TABLE threads ADD COLUMN topic_by TEXT")
                db.execute("ALTER TABLE threads ADD COLUMN topic_at TEXT")
                cols = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
            if cols and "closed_seq" not in cols:
                # v13 (claunch-8aw16.16): the thread's ``last_seq`` at the
                # moment it was closed, so a closed thread can say how many
                # messages arrived after that (``new_posts``). 0 means never
                # closed -- no row is closed without it after this.
                db.execute("ALTER TABLE threads ADD COLUMN closed_seq INTEGER NOT NULL DEFAULT 0")
                # A thread closed before this version had nothing said "after
                # the close" that this table can tell apart from what was
                # already there, so its mark starts at its last message: no
                # old closed thread comes back with a count of old news.
                db.execute("UPDATE threads SET closed_seq = last_seq WHERE status = 'closed'")
                cols = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
            if cols and "typed_seq" not in cols:
                # v15 (claunch-lzqdw): how far this thread's messages have
                # been TYPED into the owner, as distinct from how far it has
                # read them. NULL and not 0 on existing rows: no position was
                # ever recorded for them, so the first delivery after this
                # upgrade carries nothing on their account.
                db.execute("ALTER TABLE threads ADD COLUMN typed_seq INTEGER")
                cols = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
            if cols and "typed_skipped_to" not in cols:
                # v16 (claunch-lzqdw.1): the newest message the carry window
                # left out, so a screen can tell "typed" from "skipped over".
                db.execute("ALTER TABLE threads ADD COLUMN typed_skipped_to INTEGER")
                cols = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
            gcols = {r[1] for r in db.execute("PRAGMA table_info(guests)")}
            if gcols and "typed_skipped_to" not in gcols:
                db.execute("ALTER TABLE guests ADD COLUMN typed_skipped_to INTEGER")
                gcols = {r[1] for r in db.execute("PRAGMA table_info(guests)")}
            if gcols and "typed_seq" not in gcols:
                # v15 (claunch-lzqdw): the same position per guest.
                db.execute("ALTER TABLE guests ADD COLUMN typed_seq INTEGER")
                gcols = {r[1] for r in db.execute("PRAGMA table_info(guests)")}
            if gcols and "brief" not in gcols:
                # v12 (claunch-c6uni): each guest's role brief, the preset it
                # came from, and who last set it when. Empty is the reviewer
                # role guests always had, so existing rows read as before.
                for col in ("brief", "preset", "brief_by", "brief_at"):
                    db.execute(f"ALTER TABLE guests ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
            rcols = {r[1] for r in db.execute("PRAGMA table_info(remote_guests)")}
            if rcols and "topic_summary" not in rcols:
                # v11 (claunch-xf9wv): the host's summary, kept with the rest of
                # the pointer a guest daemon holds to a thread of another one.
                # Empty for rows written by a peer that does not send it; the
                # pane draws no summary line then.
                db.execute("ALTER TABLE remote_guests ADD COLUMN topic_summary TEXT NOT NULL DEFAULT ''")
                db.execute("ALTER TABLE remote_guests ADD COLUMN topic_by TEXT NOT NULL DEFAULT ''")
            if rcols and "last_seq" not in rcols:
                # v14 (claunch-b4myo): the host's seqs at the last pointer
                # refresh, so a closed remote thread can be counted the way a
                # local one is. Nullable on purpose -- existing rows have no
                # count, and NULL reads as "unknown", which the pane treats as
                # unfolded rather than as zero new posts.
                db.execute("ALTER TABLE remote_guests ADD COLUMN closed_seq INTEGER")
                db.execute("ALTER TABLE remote_guests ADD COLUMN last_seq INTEGER")
            if mcols and "embeds" not in mcols:
                # v13 (claunch-8aw16.10): the messages of other threads this
                # message embeds, as references only. The store keeps the
                # reference -- ``[{"thread": "th-…", "id": "m-…"}]`` -- and a
                # read resolves it, so an edited or deleted original shows
                # through rather than leaving a stale copy (the user chose a
                # live reference over a snapshot).
                db.execute("ALTER TABLE messages ADD COLUMN embeds TEXT")
                mcols = {r[1] for r in db.execute("PRAGMA table_info(messages)")}
            if mcols and db.execute("SELECT 1 FROM messages WHERE mid IS NULL LIMIT 1").fetchone():
                # Rows written before the column existed -- including the ones
                # a rebuild above carried over with its {cols} list, which does
                # not name the new columns.
                db.executescript(_BACKFILL_MID)
            db.executescript(_SCHEMA)
            if cols and not db.execute(
                    "SELECT 1 FROM thread_reads LIMIT 1").fetchone() and db.execute(
                    "SELECT 1 FROM threads WHERE user_read > 0 AND user_read_at IS NOT NULL LIMIT 1").fetchone():
                # A thread database written before thread_reads has one read
                # position and one time; seed it so reports already closed in
                # the timeline keep the moment they closed (claunch-ue1q6.3.1).
                db.execute("INSERT OR IGNORE INTO thread_reads (thread, seq, at)"
                           " SELECT id, user_read, user_read_at FROM threads"
                           " WHERE user_read > 0 AND user_read_at IS NOT NULL")
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _connect(self):
        """The store's one connection, held by this thread for the block
        (claude_launcher/sqlite_shared.py says why it is never reopened)."""
        return self._db.use()

    @contextmanager
    def _write(self):
        """A write transaction. The messages :meth:`_append` stored in it are
        told to :data:`_on_posted` after the outermost write commits, so a
        reader that hears of a seq finds it stored (claunch-b3038)."""
        with self._db.write() as db:
            outer = self._posted is None
            if outer:
                self._posted = {}
            try:
                yield db
                posted = self._posted if outer else None
                if posted and _on_posted is not None:
                    for tid, entry in posted.items():
                        entry["guests"] = tuple(r[0] for r in db.execute(
                            "SELECT session FROM guests WHERE thread = ?", (tid,)))
            finally:
                if outer:
                    self._posted = None
        listener = _on_posted
        if posted and listener is not None:
            for tid, entry in posted.items():
                try:
                    listener(tid, entry["seq"], entry["owner"], entry["guests"])
                except Exception:  # noqa: BLE001 -- a notice never fails the write
                    pass

    def close_connection(self) -> None:
        self._db.close()

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _row(db, tid: str) -> sqlite3.Row:
        r = db.execute("SELECT * FROM threads WHERE id = ?", (str(tid or ""),)).fetchone()
        if r is None:
            raise NotFound(f"no thread {tid!r}")
        return r

    @staticmethod
    def _may(row, actor: str) -> None:
        if actor != USER and row["session"] != actor:
            raise Forbidden(f"thread {row['id']} belongs to session {row['session']}; only it (or the user) may write there")

    @staticmethod
    def _guest_row(db, tid: str, session: str) -> Optional[sqlite3.Row]:
        return db.execute("SELECT * FROM guests WHERE thread = ? AND session = ?", (tid, session)).fetchone()

    def _writer(self, db, row, actor: str) -> str:
        """Who ``actor`` writes as in thread ``row``: the user, the owner
        (``agent``) or one of its guests; anyone else is refused."""
        if actor == USER:
            return USER
        if row["session"] == actor:
            return AGENT
        if self._guest_row(db, row["id"], actor) is not None:
            return GUEST
        raise Forbidden(f"thread {row['id']} belongs to session {row['session']}; only it, its guests "
                        "(or the user) may write there")

    @staticmethod
    def _guests(db, tid: str) -> list[dict]:
        return [{"session": r["session"], "invited_by": r["invited_by"], "invited_at": r["invited_at"],
                 **_typed_fields(r), **_brief_fields(r)}
                for r in db.execute("SELECT * FROM guests WHERE thread = ? ORDER BY invited_at, session", (tid,))]

    @staticmethod
    def _reads(db, tid: str) -> list[dict]:
        """Every read position the person reached, with the moment they reached
        it (claunch-ue1q6.3.1).

        ``user_read_at`` holds only the latest one, which cannot say when an
        older message was read -- a report written after an earlier read is
        covered by the next one, and closing it at the earlier time puts its
        ``t_close`` before it existed."""
        return [{"seq": int(r["seq"]), "at": r["at"]} for r in
                db.execute("SELECT seq, at FROM thread_reads WHERE thread = ? ORDER BY seq", (tid,))]

    def _view(self, db, row, last: Optional[dict] = None, *, find_last: bool = True) -> dict:
        """The thread as every write and read returns it: with its unread
        count, its last message, its guests and its read positions."""
        if last is None and find_last:
            last = self._last(db, row["id"])
        return _thread(row, self._unread(db, row), last, self._guests(db, row["id"]),
                       self._reads(db, row["id"]), self._user_unread(db, row),
                       self._favorite(db, row["id"]))

    @staticmethod
    def _favorite(db, tid: str) -> bool:
        """Whether the person marked ``tid`` as a favorite (claunch-8aw16.12)."""
        return db.execute("SELECT 1 FROM thread_favorites WHERE thread = ?", (tid,)).fetchone() is not None

    @staticmethod
    def _user_unread(db, row) -> int:
        """How many messages the person has not seen (claunch-8aw16.6): the
        rows after the thread's stored ``user_read`` that the person did not
        write itself. The position is the one a ``mark_read`` read keeps
        (th-e526d4); nothing here looks at clocks or at render order, so two
        browsers reading the same thread draw the same marks."""
        return int(db.execute(
            "SELECT COUNT(*) FROM messages WHERE thread = ? AND author <> ? AND seq > ?",
            (row["id"], USER, row["user_read"]),
        ).fetchone()[0])

    @staticmethod
    def _unread(db, row) -> int:
        # A guest's message is input to the owner the way the user's is.
        return int(db.execute(
            "SELECT COUNT(*) FROM messages WHERE thread = ? AND author IN ('user', 'guest') AND seq > ?",
            (row["id"], row["agent_read"]),
        ).fetchone()[0])

    @staticmethod
    def _last(db, tid: str) -> Optional[dict]:
        r = db.execute("SELECT * FROM messages WHERE thread = ? ORDER BY seq DESC LIMIT 1", (tid,)).fetchone()
        return _message(r) if r else None

    def _append(self, db, row, actor: str, body: str, images: Optional[list] = None, *,
                kind: str = "message", ref: Optional[str] = None, data: Optional[str] = None,
                author: Optional[str] = None, at: Optional[str] = None,
                files: Optional[list] = None, guest: Optional[str] = None,
                reply_to: Optional[str] = None, reopen: bool = True,
                embeds: Optional[str] = None) -> dict:
        """Append one message to ``row``'s thread. ``reopen`` false keeps a
        closed thread closed (a daemon notice is a record, not a reply);
        ``reply_to`` is the id of the message of this thread it answers."""
        now = at or _now()
        author = author or _author(actor)
        images = images or []
        for _attempt in range(5):
            mid = new_mid()
            try:
                cur = db.execute(
                    "INSERT INTO messages (thread, session, author, body, at, images, kind, ref, data, files,"
                    " guest, mid, reply_to, embeds) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (row["id"], row["session"], author, body, now, json.dumps(images) if images else None,
                     kind, ref, data, json.dumps(files, ensure_ascii=False) if files else None, guest,
                     mid, reply_to, embeds),
                )
                break
            except sqlite3.IntegrityError as exc:
                if ref is not None and "messages" in str(exc) and "ref" in str(exc):
                    raise Conflict(f"{row['session']} already has a message {ref!r}") from None
                if "mid" not in str(exc):
                    raise
                # An id collision: draw another. Never silent -- it retries,
                # and five misses in a store this size is not a collision.
        else:
            raise Conflict("could not draw a message id")
        seq = int(cur.lastrowid)
        if self._posted is not None:
            self._posted[row["id"]] = {"seq": seq, "owner": row["session"], "guests": ()}
        # The agent writing in a thread has seen everything in it so far.
        # Only the person reopens a closed thread (claunch-8aw16.16): an
        # agent's reply stays in it and the thread stays closed, and so does a
        # guest's (claunch-mgh8x) and a notice that passes ``reopen`` false.
        # What came in after the close is visible as the thread's
        # ``new_posts``, which is why the closing does not have to be undone
        # to be seen.
        db.execute(
            "UPDATE threads SET last_seq = ?, updated_at = ?"
            + (", status = 'open'" if author == USER and reopen else "")
            + (", agent_read = ?" if author == AGENT else "") + " WHERE id = ?",
            (seq, now, seq, row["id"]) if author == AGENT else (seq, now, row["id"]),
        )
        if author == GUEST and guest:
            # A guest writing in it has seen everything only when it had read
            # up to the message before its own (claunch-2ybw3.10): a guest
            # reads, then answers, and what arrived in between is still
            # unread -- moving past it would hide it from the guest's next
            # default read. The owner's ``agent_read`` above keeps the old
            # rule.
            db.execute("UPDATE guests SET read_seq = ? WHERE thread = ? AND session = ? AND read_seq >= ?",
                       (seq, row["id"], guest, int(row["last_seq"])))
        return _message(db.execute("SELECT * FROM messages WHERE seq = ?", (seq,)).fetchone())

    # -- writes ------------------------------------------------------------

    def open(self, actor: str, session: str, title, text=None, *, qa=None, images=None, files=None,
             guest=None, quote=None, muted=False) -> dict:
        """A new thread in ``session``, optionally with its first message
        (text, attached ``images`` and ``files``, any of them) and the QA question it is about
        (``qa``). A blank title is given the session's next default name
        (``Thread #N``).

        ``quote`` ({thread, id, who?, at?, text?}) is the message of another
        thread this one was started from (claunch-vkkmp.1.1.1): both screens
        draw it above the conversation, and it is the thread's own field --
        a thread opened with no first message still says where it came from.

        ``guest`` registers another session as the thread's guest in the same
        transaction (claunch-uaxp8). It is what a forked thread needs: the
        thread's owner does not exist when the request is made (it is the
        quick-fork being staged), so the two rows that make the fork a
        conversation -- the owner's thread and the origin's guest seat -- are
        written together or not at all.

        ``muted`` opens it muted (claunch-1a6ol): its messages put up no
        notice card for the person (see :meth:`rail`)."""
        session = str(session or "").strip()
        guest = str(guest or "").strip() or None
        if not session:
            raise ThreadError("session is required: the session the thread belongs to")
        if actor != USER and actor != session:
            raise Forbidden(f"session {actor} may open threads only in its own conversation, not in {session}")
        if guest is not None:
            if guest.startswith(OPERATOR_PREFIX):
                raise ThreadError("an operator cannot be a thread's guest")
            if guest == session:
                raise ThreadError(f"{guest} owns the new thread; it cannot be its guest")
        title = _text(title, "title", MAX_TITLE, required=False)
        body = _text(text, "text", MAX_BODY, required=False)
        images = _images(images)
        files = _files(files)
        qa = _qa_id(qa)
        quote = _quote(quote)
        with self._write() as db:
            if not title:
                title = _default_title(db, session)
            live = db.execute(
                "SELECT COUNT(*) FROM threads WHERE session = ? AND status = 'open'", (session,)
            ).fetchone()[0]
            if live >= MAX_OPEN_PER_SESSION:
                raise Conflict(f"session {session} already has {live} open threads; close some first")
            tid = "th-" + secrets.token_hex(3)
            while db.execute("SELECT 1 FROM threads WHERE id = ?", (tid,)).fetchone():
                tid = "th-" + secrets.token_hex(3)
            now = _now()
            db.execute(
                "INSERT INTO threads (id, session, title, opened_by, qa, quote, muted, created_at, updated_at, typed_seq) "
                "VALUES (?,?,?,?,?,?,?,?,?,0)",
                (tid, session, title, _author(actor), qa, quote, as_flag(muted), now, now),
            )
            if guest is not None:
                # ``invited_by`` as :meth:`invite` writes it: "user" for the
                # dashboard, the opening session's name otherwise.
                db.execute("INSERT INTO guests (thread, session, invited_by, invited_at, typed_seq) VALUES (?,?,?,?,0)",
                           (tid, guest, actor, now))
            message = (self._append(db, self._row(db, tid), actor, body, images, files=files)
                       if body or images or files else None)
            row = self._row(db, tid)
            return {"thread": self._view(db, row, message, find_last=False), "message": message}

    def parent_channel(self, child: str, parent: str) -> Optional[dict]:
        """The thread of ``child`` that ``parent`` sits in as a guest, the
        most recently active first (claunch-pubfq) -- the parent-child
        channel, open or closed. None when there is none."""
        with self._connect() as db:
            r = db.execute(
                "SELECT t.* FROM threads t JOIN guests g ON g.thread = t.id "
                "WHERE t.session = ? AND g.session = ? ORDER BY t.updated_at DESC, t.id LIMIT 1",
                (str(child or ""), str(parent or "")),
            ).fetchone()
            return self._view(db, r) if r is not None else None

    def open_for_parent(self, parent: str, child: str, title=None, text=None, *, muted=False) -> dict:
        """``parent``'s channel into ``child``'s conversation (claunch-pubfq).

        The caller (the daemon) has checked that ``parent`` is an ancestor of
        ``child`` in the session tree; the store has no tree and does not
        decide that. The channel is reused when there is one
        (:meth:`parent_channel`); otherwise a new thread is opened in
        ``child`` with ``parent`` in its guest seat. Either way the record
        names the parent, not the person: the guest
        row's ``invited_by`` is ``parent`` and a first ``text`` is the
        parent's guest message. ``opened_by`` of a new thread is ``agent`` --
        the column admits only user/agent, and the thread is a session's.

        A closed channel is NOT reopened (claunch-8aw16.16): the same rule
        :meth:`post` applies to every writer holds here too -- only the
        person's own message reopens a closed thread. The parent's text is
        kept in the closed channel and shows as new posts (``closed_seq``),
        so the row stays listed with 「닫힘 · 새 글 N」 instead of coming back
        open.

        ``muted`` applies to a NEW channel only (claunch-1a6ol, user decision
        D2): a reused one keeps the muted state it has, so a person who
        unmuted it is not overridden.

        ``{"thread", "message", "created"}``."""
        parent = str(parent or "").strip()
        child = str(child or "").strip()
        if not parent or not child:
            raise ThreadError("parent and child are required")
        if parent == child:
            raise ThreadError(f"{child} cannot be its own parent's guest")
        if parent.startswith(OPERATOR_PREFIX) or child.startswith(OPERATOR_PREFIX):
            raise ThreadError("an operator has no parent-child thread")
        title = _text(title, "title", MAX_TITLE, required=False)
        body = _text(text, "text", MAX_BODY, required=False)
        with self._write() as db:
            r = db.execute(
                "SELECT t.* FROM threads t JOIN guests g ON g.thread = t.id "
                "WHERE t.session = ? AND g.session = ? ORDER BY t.updated_at DESC, t.id LIMIT 1",
                (child, parent),
            ).fetchone()
            created = False
            now = _now()
            if r is not None:
                # Reused as it is. A closed channel stays closed: only the
                # person's own message reopens a thread (post()), so the
                # parent's text below is kept in it and shows as new posts.
                tid = r["id"]
            else:
                if not title:
                    title = _default_title(db, child)
                live = db.execute(
                    "SELECT COUNT(*) FROM threads WHERE session = ? AND status = 'open'", (child,)
                ).fetchone()[0]
                if live >= MAX_OPEN_PER_SESSION:
                    raise Conflict(f"session {child} already has {live} open threads; close some first")
                tid = "th-" + secrets.token_hex(3)
                while db.execute("SELECT 1 FROM threads WHERE id = ?", (tid,)).fetchone():
                    tid = "th-" + secrets.token_hex(3)
                db.execute(
                    "INSERT INTO threads (id, session, title, opened_by, muted, created_at, updated_at, typed_seq) "
                    "VALUES (?,?,?,?,?,?,?,0)",
                    (tid, child, title, AGENT, as_flag(muted), now, now),
                )
                db.execute("INSERT INTO guests (thread, session, invited_by, invited_at, typed_seq) VALUES (?,?,?,?,0)",
                           (tid, parent, parent, now))
                created = True
            message = (self._append(db, self._row(db, tid), parent, body, author=GUEST, guest=parent)
                       if body else None)
            row = self._row(db, tid)
            return {"thread": self._view(db, row, message, find_last=message is None),
                    "message": message, "created": created}

    def post(self, actor: str, tid: str, text, *, images=None, kind=None, ref=None, data=None,
             system: bool = False, files=None, reply_to=None, embeds=None, work=None,
             shell=None, link=None) -> dict:
        """A message: text, attached ``images``, or both. ``kind``, ``ref``
        and ``data`` give it an operator conversation's structure; ``system``
        writes it as the daemon (``author`` ``system``) on ``actor``'s
        authority. ``reply_to`` names the message of this thread it answers
        (``id`` of :meth:`entry`; ``seq`` is accepted too) -- one that names
        no message of this thread is refused, so a reply never points at a
        conversation the thread does not hold. ``embeds`` names messages of
        **other** threads to show as cards (claunch-8aw16.10): references
        only, resolved when the thread is read. ``work`` makes the message a
        work report (claunch-z9bx5, :func:`work_report`): the report is kept
        in ``data["work_report"]`` with the author's own text as its ``lead``,
        and the body carries the lead followed by the report's text form, so
        every reader that draws no card still gets the report. ``shell``
        makes it a shell request card (claunch-ontps, :func:`shell_request`)
        the same way, in ``data["shell_request"]``; the caller resolves it
        from the daemon's proposal queue, so this store trusts its fields.
        ``link`` makes it a gds6 page link card (claunch-qssy1,
        :func:`link_card`) in ``data["link_card"]``; the caller has checked
        that its workspace is one the daemon knows."""
        report = work_report(work)
        request = shell_request(shell)
        card = link_card(link)
        if report is not None and request is not None:
            raise ThreadError("a message is a work report or a shell request, not both")
        if card is not None and (report is not None or request is not None):
            raise ThreadError("a message is one card: a link card takes no work report or shell request")
        if card is not None:
            if data or kind not in (None, "message"):
                raise ThreadError("a link card is a plain message: it takes no kind or data")
            lead = text.strip() if isinstance(text, str) else ""
            text = link_card_body(text, card)
            data = {"link_card": {**card, "lead": lead} if lead else card}
        if request is not None:
            if data or kind not in (None, "message"):
                raise ThreadError("a shell request is a plain message: it takes no kind or data")
            lead = text.strip() if isinstance(text, str) else ""
            text = shell_request_body(text, request)
            data = {"shell_request": {**request, "lead": lead} if lead else request}
        if report is not None:
            if data or kind not in (None, "message"):
                raise ThreadError("a work report is a plain message: it takes no kind or data")
            lead = text.strip() if isinstance(text, str) else ""
            text = work_report_body(text, report)
            data = {"work_report": {**report, "lead": lead} if lead else report}
        images = _images(images)
        files = _files(files)
        body = _text(text, "text", MAX_BODY, required=not (images or files))
        kind, data = _kind(kind), _data(data)
        embeds = _embeds(embeds)
        with self._write() as db:
            row = self._row(db, tid)
            who = self._writer(db, row, actor)
            origin = self._resolve_mid(db, row, reply_to)
            # Only the person's own message reopens a closed thread
            # (claunch-8aw16.16). The agent's reply and a guest's are kept in
            # it and the thread stays closed; a daemon notice opens nothing.
            reopened = row["status"] == "closed" and who == USER and not system
            message = self._append(db, row, actor, body, images, kind=kind, ref=ref or None, data=data,
                                   author=SYSTEM if system else who, files=files,
                                   guest=actor if who == GUEST and not system else None,
                                   reply_to=origin["id"] if origin else None, embeds=embeds)
            row = self._row(db, tid)
            return {"thread": self._view(db, row, message), "message": message,
                    "reopened": reopened, "as": who}

    def set_status(self, actor: str, tid: str, status: str) -> dict:
        if status not in ("open", "closed"):
            raise ThreadError("status is open or closed")
        with self._write() as db:
            row = self._row(db, tid)
            self._may(row, actor)
            if row["status"] != status:
                # Closing remembers where the conversation stood
                # (claunch-8aw16.16): the messages after that point are what
                # the list keeps showing, so a closed thread with new posts is
                # never folded away. Reopening leaves the mark alone -- it is
                # read only while the thread is closed, and the next close
                # moves it.
                db.execute(
                    "UPDATE threads SET status = ?, updated_at = ?"
                    + (", closed_seq = last_seq" if status == "closed" else "")
                    + " WHERE id = ?", (status, _now(), tid))
                row = self._row(db, tid)
            return {"thread": self._view(db, row)}

    def rename(self, actor: str, tid: str, title) -> dict:
        title = _text(title, "title", MAX_TITLE)
        with self._write() as db:
            row = self._row(db, tid)
            self._may(row, actor)
            db.execute("UPDATE threads SET title = ?, updated_at = ? WHERE id = ?", (title, _now(), tid))
            row = self._row(db, tid)
            return {"thread": self._view(db, row)}

    def set_topic(self, actor: str, tid: str, summary) -> dict:
        """Record what the thread is about now (claunch-f9q9z).

        The summary is a field of its own; ``title`` is never written here --
        a name the person gave the thread stays theirs. The owner and the
        person may set it, and an empty summary clears it. ``updated_at`` is
        not touched: the summary is a description of the conversation, not
        activity in it."""
        summary = _text(summary, "summary", MAX_TOPIC, required=False)
        with self._write() as db:
            row = self._row(db, tid)
            self._may(row, actor)
            if summary:
                db.execute("UPDATE threads SET topic_summary = ?, topic_by = ?, topic_at = ? WHERE id = ?",
                           (summary, _author(actor), _now(), tid))
            else:
                db.execute("UPDATE threads SET topic_summary = NULL, topic_by = NULL, topic_at = NULL"
                           " WHERE id = ?", (tid,))
            row = self._row(db, tid)
            return {"thread": self._view(db, row)}

    def set_muted(self, actor: str, tid: str, muted) -> dict:
        """Mute or unmute ``tid`` for the person (claunch-1a6ol). The owner
        and the person may; ``updated_at`` is not touched -- muting is not
        activity in the conversation."""
        with self._write() as db:
            row = self._row(db, tid)
            self._may(row, actor)
            flag = as_flag(muted)
            if int(row["muted"] or 0) != flag:
                db.execute("UPDATE threads SET muted = ? WHERE id = ?", (flag, tid))
                row = self._row(db, tid)
            return {"thread": self._view(db, row)}

    def set_favorite(self, actor: str, tid: str, favorite) -> dict:
        """Mark or unmark ``tid`` as one of the person's favorites
        (claunch-8aw16.12). Only the person may -- a session's call is
        refused, owner or guest alike: the mark is the person's way of
        finding a thread again, not something an agent decides. ``tid`` is a
        thread of this daemon or a remote guest thread it holds a pointer to;
        anything else is NotFound. ``updated_at`` is not touched: marking is
        not activity in the conversation. The answer is the thread as a read
        returns it; for a remote guest thread, which has no row here, it is
        ``{"id", "favorite", "remote": true}``."""
        if actor != USER:
            raise Forbidden("a thread's favorite mark is the person's; a session may not set it")
        tid = str(tid or "")
        flag = bool(as_flag(favorite))
        with self._write() as db:
            row = db.execute("SELECT * FROM threads WHERE id = ?", (tid,)).fetchone()
            if row is None and db.execute(
                    "SELECT 1 FROM remote_guests WHERE thread = ? LIMIT 1", (tid,)).fetchone() is None:
                raise NotFound(f"no thread {tid!r}")
            if flag:
                db.execute("INSERT OR IGNORE INTO thread_favorites (thread, at) VALUES (?, ?)", (tid, _now()))
            else:
                db.execute("DELETE FROM thread_favorites WHERE thread = ?", (tid,))
            if row is None:
                return {"thread": {"id": tid, "favorite": flag, "remote": True}}
            return {"thread": self._view(db, row)}

    def _check_invite(self, db, row, actor: str, guest: str) -> bool:
        tid = row["id"]
        if not guest:
            raise ThreadError("guest is required: the session to invite")
        if guest.startswith(OPERATOR_PREFIX):
            raise ThreadError("an operator cannot be a thread's guest")
        if str(row["session"]).startswith(OPERATOR_PREFIX):
            raise ThreadError(f"thread {tid} is an operator's conversation; it takes no guests")
        self._may(row, actor)
        if guest == row["session"]:
            raise ThreadError(f"{guest} owns thread {tid}; it cannot be its guest")
        added = self._guest_row(db, tid, guest) is None
        if added:
            n = db.execute("SELECT COUNT(*) FROM guests WHERE thread = ?", (tid,)).fetchone()[0]
            if n >= MAX_GUESTS:
                raise Conflict(f"thread {tid} already has {n} guests; remove one first")
        return added

    def check_invite(self, actor: str, tid: str, guest: str) -> dict:
        """Validate a future guest before creating its session; write nothing.

        invite rechecks this in its write transaction, since the guest cap or
        the thread may change while a session is being launched.
        """
        with self._connect() as db:
            row = self._row(db, tid)
            self._check_invite(db, row, actor, guest)
            return self._view(db, row)

    def invite(self, actor: str, tid: str, guest, *, brief=None, preset=None) -> dict:
        """Make session ``guest`` a guest of thread ``tid``: the user or the
        owner may. ``added`` is false when it already was one.

        ``brief``/``preset`` (claunch-c6uni) set the guest's role; both empty
        is the reviewer role. Inviting a session that already is a guest
        changes nothing -- its brief is rewritten with :meth:`set_guest_brief`,
        which tells the guest."""
        guest = str(guest or "").strip()
        try:
            text, pid = guest_brief.normalise(brief, preset)
        except guest_brief.BriefError as exc:
            raise ThreadError(str(exc)) from None
        with self._write() as db:
            row = self._row(db, tid)
            added = self._check_invite(db, row, actor, guest)
            if added:
                by, now = (_author(actor) if actor == USER else actor), _now()
                db.execute("INSERT INTO guests (thread, session, invited_by, invited_at, brief, preset,"
                           " brief_by, brief_at) VALUES (?,?,?,?,?,?,?,?)",
                           (tid, guest, by, now, text, pid, by if (text or pid) else "", now if (text or pid) else ""))
            return {"thread": self._view(db, row), "guest": guest, "added": added}

    def set_guest_brief(self, actor: str, tid: str, guest, *, brief=None, preset=None) -> dict:
        """Rewrite guest ``guest``'s role brief in thread ``tid``
        (claunch-c6uni): the user or the owner may; the guest may not set
        its own. ``changed`` is false when the brief and preset are the same
        as before. ``previous`` is what it was, for the notice."""
        guest = str(guest or "").strip()
        try:
            text, pid = guest_brief.normalise(brief, preset)
        except guest_brief.BriefError as exc:
            raise ThreadError(str(exc)) from None
        with self._write() as db:
            row = self._row(db, tid)
            self._may(row, actor)
            g = self._guest_row(db, tid, guest)
            if g is None:
                raise NotFound(f"{guest or '(nobody)'} is not a guest of thread {tid}")
            previous = _brief_fields(g)
            changed = (g["brief"] or "") != text or (g["preset"] or "") != pid
            if changed:
                db.execute("UPDATE guests SET brief = ?, preset = ?, brief_by = ?, brief_at = ?"
                           " WHERE thread = ? AND session = ?",
                           (text, pid, _author(actor) if actor == USER else actor, _now(), tid, guest))
            current = _brief_fields(self._guest_row(db, tid, guest))
            return {"thread": self._view(db, row), "guest": guest, "changed": changed,
                    "brief": current, "previous": previous}

    def brief_of(self, tid: str, guest: str) -> Optional[dict]:
        """Guest ``guest``'s brief fields in thread ``tid`` (None when it is
        no guest there)."""
        with self._connect() as db:
            g = self._guest_row(db, str(tid or ""), str(guest or ""))
            return _brief_fields(g) if g is not None else None

    def uninvite(self, actor: str, tid: str, guest) -> dict:
        """Remove guest ``guest`` from thread ``tid``: the user, the owner,
        or the guest itself (leaving) may."""
        guest = str(guest or "").strip()
        with self._write() as db:
            row = self._row(db, tid)
            if actor != guest:
                self._may(row, actor)
            if self._guest_row(db, tid, guest) is None:
                raise NotFound(f"{guest or '(nobody)'} is not a guest of thread {tid}")
            db.execute("DELETE FROM guests WHERE thread = ? AND session = ?", (tid, guest))
            return {"thread": self._view(db, row), "guest": guest, "removed": True}

    # -- reads -------------------------------------------------------------

    def _cursor(self, tid: str, after) -> int:
        """``after`` as a seq cursor: an integer, or the id of a message of
        ``tid`` (claunch-ioter). An id that is no message of this thread is
        refused rather than read as 0 -- a cursor silently reset to the top
        would hand the reader messages it has already seen."""
        if isinstance(after, str) and not after.strip().lstrip("-").isdigit():
            mid = after.strip()
            got = self.by_mid(tid, mid) if _MID_RE.fullmatch(mid) else None
            if got is None:
                raise ThreadError(f"no message {mid or '(blank)'} in thread {tid}")
            return int(got["seq"])
        try:
            return max(0, int(after or 0))
        except (TypeError, ValueError):
            raise ThreadError("after is a message id (m-xxxxxxxx) or an integer cursor") from None

    def read(self, tid: str, *, after=0, before=None, limit: int = PAGE, reader: str = USER,
             mark_read: bool = False, unread: bool = False, context: int = 0, tail: int = 0) -> dict:
        """A thread and its messages after ``after``. When ``reader`` is the
        owning session, its read position moves to the last message.

        ``after`` is a seq cursor or a message id (``m-xxxxxxxx``,
        claunch-ioter): ids are what a reader is given, so paging from one
        does not need the cursor it hides behind.

        ``before`` pages from the other end (claunch-jfb6u): the ``limit``
        messages just before that cursor, oldest first, for a reader that
        starts at the conversation's end and walks back. ``has_older`` says
        whether anything precedes them. ``before=0`` (or an empty value) is
        the newest page -- the end of the thread. ``after`` and ``before``
        are not combined: a caller picks the direction it is reading in.

        ``mark_read`` is the person reading the thread in the dashboard's
        thread panel (th-e526d4). Only that read moves ``user_read`` -- the
        timeline closes a thread report once the person has seen it, and the
        user is clear that an agent's context fetch and the timeline's own
        thread page are not reading it (m-8981dd85).

        ``unread`` is the reader's default window (claunch-2ybw3.10): the
        messages after ``reader``'s own read position -- a guest's
        ``read_seq``, the owner's ``agent_read`` -- at most ``limit`` of them,
        with the ``context`` messages just before that position in front.
        A reader that has read nothing yet gets the newest ``tail``
        (``limit`` when 0) instead. ``after`` and ``before`` are ignored:
        the position is read, the window cut and the position moved in one
        transaction, so a write that lands meanwhile is either in the window
        or after it. ``window`` says which of the two shapes came back and
        how many of each. ``more`` says unread messages were left past the
        limit; the position stops at the last one returned, so the next
        read continues there.

        A guest reading the thread gets its own position back as
        ``thread.guest`` (``read_seq``, after this read).

        ``next`` (claunch-trh9f.16) is where the next page starts: the ``id``
        of the last message returned, which ``after`` takes back as its cursor.
        It rides only on an answer that left messages behind (``more``), so a
        caller can page without unpacking the last message and an answer that
        was already whole keeps the fields it had."""
        if unread:
            before = None
        back = before is not None
        if back and str(before).strip() in ("", "0"):
            before = None            # from the end; resolved against the thread below
        else:
            before = self._cursor(tid, before) if back else 0
        after = 0 if unread else self._cursor(tid, after)
        try:
            limit = max(1, min(PAGE, int(limit or PAGE)))
            context = max(0, min(PAGE, int(context or 0)))
            tail = max(0, min(PAGE, int(tail or 0)))
        except (TypeError, ValueError):
            raise ThreadError("after, limit, context and tail are integers") from None
        with (self._write() if (reader != USER or mark_read) else self._connect()) as db:
            row = self._row(db, tid)
            guest = self._guest_row(db, tid, reader) if reader not in (USER, row["session"]) else None
            window = None
            fresh: list = []
            if unread:
                if reader == row["session"]:
                    mark = int(row["agent_read"])
                else:
                    mark = int(guest["read_seq"]) if guest is not None else 0
                if mark <= 0:
                    rows = db.execute(
                        "SELECT * FROM messages WHERE thread = ? ORDER BY seq DESC LIMIT ?", (tid, tail or limit),
                    ).fetchall()[::-1]
                    fresh = rows
                    window = {"kind": "tail", "context": 0, "unread": len(rows)}
                else:
                    ctx = db.execute(
                        "SELECT * FROM messages WHERE thread = ? AND seq <= ? ORDER BY seq DESC LIMIT ?",
                        (tid, mark, context),
                    ).fetchall()[::-1] if context else []
                    fresh = db.execute(
                        "SELECT * FROM messages WHERE thread = ? AND seq > ? ORDER BY seq LIMIT ?", (tid, mark, limit),
                    ).fetchall()
                    rows = list(ctx) + list(fresh)
                    window = {"kind": "unread", "context": len(ctx), "unread": len(fresh)}
                after = max(mark, 0)     # where an empty window stands, for has_older below
            elif back:
                if before is None:
                    before = int(row["last_seq"]) + 1
                rows = db.execute(
                    "SELECT * FROM messages WHERE thread = ? AND seq < ? ORDER BY seq DESC LIMIT ?",
                    (tid, before, limit),
                ).fetchall()[::-1]
            else:
                rows = db.execute(
                    "SELECT * FROM messages WHERE thread = ? AND seq > ? ORDER BY seq LIMIT ?", (tid, after, limit)
                ).fetchall()
            messages = [_message(r) for r in rows]
            moved_from: Optional[int] = None
            if reader == row["session"] and messages and messages[-1]["seq"] > row["agent_read"]:
                db.execute("UPDATE threads SET agent_read = ? WHERE id = ?", (messages[-1]["seq"], tid))
                row = self._row(db, tid)
            elif reader != USER and messages:
                # A guest's read position (no-op for a session that is none).
                db.execute("UPDATE guests SET read_seq = MAX(read_seq, ?) WHERE thread = ? AND session = ?",
                           (messages[-1]["seq"], tid, reader))
            elif mark_read and reader == USER and messages and messages[-1]["seq"] > row["user_read"]:
                reached = messages[-1]["seq"]
                # Where the person stood BEFORE this read moved the cursor
                # (claunch-8aw16.6): the answer that carries the moved cursor
                # cannot say which of its messages the person had not seen --
                # every one of them is past the new position. So the old
                # value rides along, and the page marks `seq > user_read_before`
                # for the conversation it is showing.
                moved_from = int(row["user_read"])
                # One moment for both rows. SQLite fixes 'now' within a single
                # statement only; two statements that each ask for it can land
                # on either side of a millisecond and disagree (claunch-0q62b).
                at = db.execute("SELECT strftime('%Y-%m-%dT%H:%M:%fZ','now')").fetchone()[0]
                db.execute("UPDATE threads SET user_read = ?, user_read_at = ? WHERE id = ?",
                           (reached, at, tid))
                # the position and the moment it was reached: the timeline
                # closes a report at the first read that covered it, so each
                # read keeps its own time (claunch-ue1q6.3.1)
                db.execute("INSERT OR IGNORE INTO thread_reads (thread, seq, at) VALUES (?, ?, ?)",
                           (tid, reached, at))
                row = self._row(db, tid)
            if unread:
                more = window["kind"] == "unread" and len(fresh) == limit and fresh[-1]["seq"] < row["last_seq"]
            elif back:
                more = False
            else:
                more = bool(rows) and len(rows) == limit and rows[-1]["seq"] < row["last_seq"]
            # Does anything precede the first message of this answer? Asked of
            # the store rather than derived from the cursor, so an answer that
            # came back empty still says what is before the cursor's place
            # (claunch-jfb6u).
            oldest = messages[0]["seq"] if messages else (before if back else after + 1)
            older = db.execute(
                "SELECT 1 FROM messages WHERE thread = ? AND seq < ? LIMIT 1", (tid, oldest)
            ).fetchone() is not None
            view = self._view(db, row)
            if moved_from is not None:
                # Only a read that actually moved the position says where it
                # was; a look (or a read that had nothing new) leaves the key
                # out, so a page can tell "nothing was marked" from "marked,
                # and here is what was unread before it" (claunch-8aw16.6).
                view["user_read_before"] = moved_from
            if guest is not None:
                g = self._guest_row(db, tid, reader)
                view["guest"] = {"read_seq": int(g["read_seq"]) if g is not None else 0}
            out = {"thread": view, "messages": messages, "more": more, "has_older": older, "before": bool(back)}
            if more:
                # Where the next page starts, named the way a reader is given
                # messages: the id of the last one here, which ``after`` takes
                # back (claunch-trh9f.16). Without it a caller that pages by
                # ``after`` has to unpack the last message's id itself, and one
                # that does not is left with a short answer and no way to tell.
                # Only an answer with something left carries it, so an answer
                # that was already whole keeps the fields it had.
                out["next"] = messages[-1]["id"]
            if window is not None:
                out["window"] = window
            return out

    def tail(self, tid: str, *, limit: int = 12) -> list[dict]:
        """The thread's last ``limit`` messages, oldest first.

        :meth:`read` pages from the start, which is what a reader working
        through the conversation wants; a reader that has to judge what the
        conversation is about now wants its end (claunch-v5nhp). No read
        cursor moves: this is a look, not a read.
        """
        try:
            limit = max(1, min(PAGE, int(limit or 12)))
        except (TypeError, ValueError):
            raise ThreadError("limit is an integer") from None
        with self._connect() as db:
            self._row(db, tid)
            rows = db.execute(
                "SELECT * FROM messages WHERE thread = ? ORDER BY seq DESC LIMIT ?", (tid, limit)
            ).fetchall()
        return [_message(r) for r in reversed(rows)]

    def typed_seq(self, tid: str, reader: str) -> Optional[int]:
        """How far ``reader`` has been TYPED this thread, or None.

        The owner's ``threads.typed_seq`` and a guest's
        ``guests.typed_seq`` (claunch-lzqdw). None means no position was ever
        recorded -- a row read before the column existed, or a guest who has
        been typed nothing yet -- and a caller must read it as "nothing to
        carry", not as position 0 (which would mean every message was
        typed)."""
        with self._connect() as db:
            row = self._row(db, tid)
            if str(reader or "") == row["session"]:
                return None if row["typed_seq"] is None else int(row["typed_seq"])
            g = self._guest_row(db, tid, reader)
            if g is None:
                return None
            return None if g["typed_seq"] is None else int(g["typed_seq"])

    def untyped_messages(self, tid: str, reader: str, *, limit: int = 10,
                         before: Optional[int] = None) -> tuple[list[dict], int]:
        """The messages ``reader`` was not typed, oldest first, and a count
        left unread past ``limit`` (claunch-lzqdw).

        "Not typed" is measured from the reader's own ``typed_seq``, not from
        its read position: a message routed to the other guest passed the
        owner by entirely, and the read position cannot tell that apart from
        a message the owner simply has not got to yet. Messages the reader
        wrote itself are never carried -- it has them by construction.

        ``(rows, more)``: the **newest** ``limit`` of them, oldest first --
        what a reader needs to follow is what just came before the message
        being delivered, not the oldest of a long backlog. ``more`` is how
        many older untyped messages wait before that window, for the one line
        that tells the reader to fetch them with ``thread_read``.

        ``before`` stops the window at a message: the block being typed now
        names itself as the message of this delivery, so it is quoted by the
        block's own head rather than a second time here. None means no
        ceiling (any caller that is not typing a message right now)."""
        try:
            limit = max(0, min(200, int(limit)))
            before = None if before is None else int(before)
        except (TypeError, ValueError):
            raise ThreadError("limit and before are integers") from None
        with self._connect() as db:
            row = self._row(db, tid)
            if str(reader or "") == row["session"]:
                mark = row["typed_seq"]
                author_of_reader = AGENT
            else:
                g = self._guest_row(db, tid, reader)
                if g is None:
                    return [], 0
                mark = g["typed_seq"]
                author_of_reader = GUEST
            if mark is None:
                return [], 0
            ceiling = int(row["last_seq"]) + 1 if before is None else before
            if ceiling <= int(mark):
                return [], 0
            # The NEWEST ``limit`` rows: read from the top down to the
            # position, then turned back to oldest-first. A backlog of forty
            # skipped messages is context the reader cannot use past about
            # ten; the ten closest to now are the ones it needs.
            rows = db.execute(
                "SELECT * FROM messages WHERE thread = ? AND seq > ? AND seq < ?"
                " AND NOT (author = ? AND (guest IS NULL OR guest = ?))"
                " ORDER BY seq DESC LIMIT ?",
                (tid, int(mark), ceiling, author_of_reader, str(reader or ""), limit + 1),
            ).fetchall()
            # How many older ones wait before the window, as a count of its
            # own: the LIMIT above returns one row more than the window and
            # nothing beyond it, so a length taken from it would say "1 more"
            # however many are left.
            more = 0
            if len(rows) > limit:
                window = rows[:limit]
                more = int(db.execute(
                    "SELECT COUNT(*) FROM messages WHERE thread = ? AND seq > ? AND seq < ?"
                    " AND NOT (author = ? AND (guest IS NULL OR guest = ?))",
                    (tid, int(mark), int(window[-1]["seq"]), author_of_reader, str(reader or "")),
                ).fetchone()[0])
        return [_message(r) for r in reversed(rows[:limit])], more

    def set_typed_seq(self, tid: str, reader: str, seq: int, skipped_to: Optional[int] = None) -> None:
        """Record that messages up to ``seq`` were typed into ``reader``.

        Only moves forward, and only for a reader of this thread (the owner
        or one of its guests) -- a session that is neither has no delivery
        from it to record. Called after a block is accepted for typing, not
        when the post is stored. A block that waits in an exited or held
        session's queue counts as accepted: its text, carried rows included,
        is already in that queue and is typed when the session is back, so the
        position moves with it and the same rows are not carried a second
        time. A delivery that was refused moves nothing (claunch-lzqdw).

        ``skipped_to`` is the newest message the carry window left out of this
        delivery (claunch-lzqdw.1); it only moves forward too, and is recorded
        in the same write as the position that passes over it."""
        try:
            seq = int(seq)
            skipped_to = None if skipped_to is None else int(skipped_to)
        except (TypeError, ValueError):
            raise ThreadError("seq and skipped_to are integers") from None
        with self._write() as db:
            row = self._row(db, tid)
            if str(reader or "") == row["session"]:
                db.execute("UPDATE threads SET typed_seq = MAX(COALESCE(typed_seq, 0), ?),"
                           " typed_skipped_to = CASE WHEN ? IS NULL THEN typed_skipped_to"
                           " ELSE MAX(COALESCE(typed_skipped_to, 0), ?) END WHERE id = ?",
                           (seq, skipped_to, skipped_to, tid))
                return
            g = self._guest_row(db, tid, reader)
            if g is None:
                raise Forbidden(f"session {reader} is not a reader of thread {tid}")
            db.execute("UPDATE guests SET typed_seq = MAX(COALESCE(typed_seq, 0), ?),"
                       " typed_skipped_to = CASE WHEN ? IS NULL THEN typed_skipped_to"
                       " ELSE MAX(COALESCE(typed_skipped_to, 0), ?) END"
                       " WHERE thread = ? AND session = ?", (seq, skipped_to, skipped_to, tid, str(reader)))

    def list(self, session: str, *, closed: bool = True, exclude_asks: Any = ()) -> dict:
        with self._connect() as db:
            sql = "SELECT * FROM threads WHERE session = ?"
            if not closed:
                sql += " AND status = 'open'"
            rows = db.execute(sql + " ORDER BY status = 'closed', updated_at DESC, id", (session,)).fetchall()
            threads = [self._view(db, r) for r in rows]
            agent_seq = db.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM messages WHERE session = ? AND author = 'agent'", (session,)
            ).fetchone()[0]
            guest_threads = self._guest_threads(db, session, closed=closed)
            asks = self._open_ask_list(db, session, exclude=exclude_asks)
        return {
            "session": session,
            "threads": threads,
            "guest_threads": guest_threads,
            "asks": asks,
            "open": sum(1 for t in threads if t["status"] == "open"),
            "agent_seq": int(agent_seq),
        }

    def recent_writes(self, session: str, *, limit: int = 5) -> list[dict]:
        """The open threads ``session`` wrote in most recently, newest first
        (claunch-4bm7l: the session reminder's Thread reporting section).

        A write is a message by the session: an agent message in a thread it
        owns, or a guest message it posted in a thread it was invited to.
        Each row: ``id``, ``title``, ``topic`` (the stated summary, or
        ``None``), ``at`` (the session's last write there), ``guest`` (True
        in a thread it does not own).
        """
        limit = max(0, int(limit))
        if not limit:
            return []
        with self._connect() as db:
            rows = db.execute(
                "SELECT t.id, t.title, t.topic_summary, MAX(m.seq) AS seq, MAX(m.at) AS at, 0 AS guest"
                " FROM messages m JOIN threads t ON t.id = m.thread"
                " WHERE m.session = ? AND m.author = 'agent' AND t.status = 'open'"
                " GROUP BY t.id"
                " UNION ALL"
                " SELECT t.id, t.title, t.topic_summary, MAX(m.seq), MAX(m.at), 1"
                " FROM guests g JOIN threads t ON t.id = g.thread"
                " JOIN messages m ON m.thread = g.thread AND m.author = 'guest' AND m.guest = g.session"
                " WHERE g.session = ? AND t.status = 'open'"
                " GROUP BY t.id"
                " ORDER BY 4 DESC LIMIT ?",
                (session, session, limit),
            ).fetchall()
        return [{"id": r[0], "title": r[1], "topic": r[2] or None, "at": r[4],
                 "guest": bool(r[5])} for r in rows]

    def work_threads(self, owners: Any, issues: Any = (), *, limit: int = 200) -> list[dict]:
        """Thread summaries for the work board (daemon/workboard.py,
        claunch-7oy1d).

        The threads owned by ``owners``, plus any thread whose work report
        names one of ``issues``. Each row carries what the board's thread
        event needs -- title, open/closed, topic, last activity, the last
        message's excerpt, the unanswered ask count and id -- and ``issues``,
        the issue ids its work reports name, so the board can file a thread
        under the right row. ``participants`` names the sessions the thread
        involves: its owner, the guests seated in it, and every session a work
        report item names. Newest activity first, at most ``limit``.
        """
        names = [str(o) for o in owners or () if o]
        wanted = {str(i) for i in issues or () if i}
        with self._connect() as db:
            ids: set = set()
            for start in range(0, len(names), 500):
                chunk = names[start:start + 500]
                marks = ", ".join("?" for _ in chunk)
                for r in db.execute(
                        f"SELECT id FROM threads WHERE session IN ({marks})", tuple(chunk)):
                    ids.add(r["id"])
            issue_of: dict = {}
            if wanted:
                rows = db.execute(
                    "SELECT thread, data FROM messages"
                    " WHERE data IS NOT NULL AND json_extract(data, '$.work_report') IS NOT NULL"
                ).fetchall()
                for r in rows:
                    try:
                        data = json.loads(r["data"] or "{}")
                    except ValueError:
                        continue
                    work = data.get("work_report") if isinstance(data, dict) else None
                    items = work.get("items") if isinstance(work, dict) else None
                    for item in items or []:
                        if isinstance(item, dict) and item.get("issue") in wanted:
                            ids.add(r["thread"])
                            issue_of.setdefault(r["thread"], set()).add(item["issue"])
            out = []
            for tid in ids:
                row = db.execute("SELECT * FROM threads WHERE id = ?", (tid,)).fetchone()
                if row is None:
                    continue
                last = db.execute(
                    "SELECT body, author, at, data FROM messages"
                    " WHERE thread = ? ORDER BY seq DESC LIMIT 1", (tid,)).fetchone()
                if last is not None and last["data"]:
                    try:
                        data = json.loads(last["data"] or "{}")
                    except ValueError:
                        data = {}
                    work = data.get("work_report") if isinstance(data, dict) else None
                    for item in (work or {}).get("items") or []:
                        if isinstance(item, dict) and item.get("issue"):
                            issue_of.setdefault(tid, set()).add(item["issue"])
                asks = db.execute(
                    "SELECT mid FROM messages WHERE thread = ? AND kind = 'ask'"
                    " AND author = 'agent' AND json_extract(data, '$.answer') IS NULL"
                    " AND json_extract(data, '$.withdrawal') IS NULL ORDER BY seq",
                    (tid,)).fetchall()
                participants = set()
                if row["session"]:
                    participants.add(str(row["session"]))
                for gr in db.execute("SELECT session FROM guests WHERE thread = ?", (tid,)):
                    if gr["session"]:
                        participants.add(str(gr["session"]))
                for mr in db.execute(
                        "SELECT data FROM messages WHERE thread = ? AND data IS NOT NULL"
                        " AND json_extract(data, '$.work_report') IS NOT NULL", (tid,)):
                    try:
                        mdata = json.loads(mr["data"] or "{}")
                    except ValueError:
                        continue
                    work = mdata.get("work_report") if isinstance(mdata, dict) else None
                    for item in (work or {}).get("items") or []:
                        if not isinstance(item, dict):
                            continue
                        for name in item.get("sessions") or []:
                            name = str(name).strip().lstrip("@") if isinstance(name, str) else ""
                            if name:
                                participants.add(name)
                out.append({
                    "id": tid, "thread": tid, "session": row["session"],
                    "title": row["title"] or "", "status": row["status"],
                    "topic": row["topic_summary"] if "topic_summary" in row.keys() else "",
                    "updated_at": row["updated_at"],
                    "excerpt": _excerpt(last["body"] or "") if last is not None else "",
                    "last_author": last["author"] if last is not None else "",
                    "open_asks": len(asks), "open_ask_id": asks[0]["mid"] if asks else None,
                    "issues": sorted(issue_of.get(tid) or ()),
                    "participants": sorted(participants),
                })
            out.sort(key=lambda t: (t["updated_at"] or "", t["id"]), reverse=True)
            return out[:limit]

    def open_plain_asks(self, owners: Any) -> list[dict]:
        """The unanswered, un-withdrawn asks of ``owners`` that carry no run
        gate, oldest first, each with its ``session`` and thread title -- the
        work board's thread questions (daemon/workboard.py, claunch-29dda).
        A gate ask is left out: the gate registry already has that decision."""
        names = [str(o) for o in owners or () if o]
        if not names:
            return []
        out: list[dict] = []
        with self._connect() as db:
            for start in range(0, len(names), 500):
                chunk = names[start:start + 500]
                marks = ", ".join("?" for _ in chunk)
                rows = db.execute(
                    "SELECT m.seq, m.mid, m.thread, m.session, m.body, m.data, m.at,"
                    " t.title AS title"
                    " FROM messages m JOIN threads t ON t.id = m.thread"
                    f" WHERE m.session IN ({marks}) AND m.kind = 'ask' AND m.author = 'agent'"
                    " AND json_extract(m.data, '$.answer') IS NULL"
                    " AND json_extract(m.data, '$.withdrawal') IS NULL"
                    " AND json_extract(m.data, '$.gate') IS NULL"
                    " ORDER BY m.at, m.seq", tuple(chunk)).fetchall()
                for r in rows:
                    data = json.loads(r["data"]) if r["data"] else {}
                    out.append({
                        "session": r["session"], "thread": r["thread"],
                        "title": r["title"] or "", "id": r["mid"], "seq": r["seq"],
                        "at": r["at"], "type": data.get("type") or "text",
                        "choices": [c for c in (data.get("choices") or []) if isinstance(c, str)],
                        "text": _excerpt(r["body"] or ""),
                    })
        out.sort(key=lambda a: (a["at"] or "", a["seq"]))
        return out

    def open_gate_asks(self, *, session: Optional[str] = None) -> list[dict]:
        """``session``'s open asks that carry a run gate, with the gate's
        identity -- what :mod:`daemon.thread_gates` needs to decide which of
        them a run still waits on (claunch-8aw16.1).

        The 「답변 대기」 lists and counts drop an ask whose run has moved on
        (``gate["state"] == "closed"``), and the run is the authority for that;
        this database cannot answer it. So the daemon asks this method for the
        candidates once per read, judges them in one :func:`thread_gates.states_of`
        batch, and passes the settled ones back as ``exclude_asks``."""
        sql = ("SELECT m.seq, m.mid, m.thread, m.session, m.data"
               " FROM messages m WHERE m.kind = 'ask' AND m.author = 'agent'"
               " AND json_extract(m.data, '$.answer') IS NULL"
               " AND json_extract(m.data, '$.withdrawal') IS NULL"
               " AND json_extract(m.data, '$.gate') IS NOT NULL")
        args: list = []
        if session:
            sql += " AND m.session = ?"
            args.append(str(session))
        with self._connect() as db:
            rows = db.execute(sql + " ORDER BY m.at, m.seq", tuple(args)).fetchall()
        out = []
        for r in rows:
            data = json.loads(r["data"]) if r["data"] else {}
            gate = data.get("gate")
            if not isinstance(gate, dict):
                continue
            out.append({
                "thread": r["thread"],
                "session": r["session"],
                "seq": int(r["seq"]),
                "id": r["mid"],
                "gate": dict(gate),
            })
        return out

    def _open_ask_list(self, db, owner: str, *, exclude: Any = ()) -> list[dict]:
        """``owner``'s unanswered, un-withdrawn asks in any of its threads,
        oldest first, each with its thread's title -- the pane's ask tab
        (claunch-6djkn).

        The predicate is the one :meth:`open_asks` counts, so the tab's length
        and the 50-card bound cannot disagree about what is waiting. Each row
        names the message (``id``, ``seq``) so the pane can scroll to it, and
        carries only the gate's identifying fields: the gate's live state is
        annotated on a thread read, not here -- this list rides the pane's
        poll, and what the list is worth does not extend to drawing each
        card's state. (The status read the exclusion does need is now reused
        across polls when the run's files are unchanged, claunch-52tf7.)"""
        rows = db.execute(
            "SELECT m.seq, m.mid, m.thread, m.body, m.data, m.at,"
            " t.title AS title, t.status AS tstatus"
            " FROM messages m JOIN threads t ON t.id = m.thread"
            " WHERE m.session = ? AND m.kind = 'ask' AND m.author = 'agent'"
            " AND json_extract(m.data, '$.answer') IS NULL"
            " AND json_extract(m.data, '$.withdrawal') IS NULL" + _not_in("m.mid", exclude) +
            " ORDER BY m.at, m.seq", (owner, *_exclude_args(exclude))).fetchall()
        out = []
        for r in rows:
            data = json.loads(r["data"]) if r["data"] else {}
            gate = data.get("gate")
            gate = gate if isinstance(gate, dict) else None
            nudge = data.get("nudge")
            nudge = nudge if isinstance(nudge, dict) else None
            out.append({
                "thread": r["thread"],
                "title": r["title"] or "",
                "status": r["tstatus"],
                "seq": r["seq"],
                "id": r["mid"],
                "at": r["at"],
                "type": data.get("type") or "text",
                # A choice ask's options ride the list (claunch-6djkn.2): the
                # ask tab answers it in place, and the options are the ask's
                # own text, not the run's state -- nothing has to be read for
                # them. A gate's options stay off this list for the reason the
                # gate field carries only its identity: they come from the run.
                "choices": [c for c in (data.get("choices") or []) if isinstance(c, str)],
                "gate": ({"kind": gate.get("kind"), "scope": gate.get("scope"),
                          "child": gate.get("child")} if gate else None),
                "text": _excerpt(r["body"] or ""),
                # Whether this ask's repeated nudge was stopped
                # (claunch-8aw16.2): the ask tab's card shows 「nudge 꺼짐」
                # instead of the button, so it does not offer a stop twice.
                "nudge": ({"count": int(nudge.get("count") or 0),
                           "stopped_at": nudge.get("stopped_at")} if nudge else None),
            })
        return out

    def _guest_threads(self, db, session: str, *, closed: bool = True) -> list[dict]:
        """The threads ``session`` is a guest in, each with ``guest``: who
        invited it, when, how far it has read, how many messages of the
        others it has not (``unread``) and how many of those the owner wrote
        (``owner_unread``, claunch-p9wes.1)."""
        sql = ("SELECT t.*, g.invited_by AS g_by, g.invited_at AS g_at, g.read_seq AS g_read,"
               " g.brief AS brief, g.preset AS preset, g.brief_by AS brief_by, g.brief_at AS brief_at"
               " FROM guests g JOIN threads t ON t.id = g.thread WHERE g.session = ?")
        if not closed:
            sql += " AND t.status = 'open'"
        out = []
        for r in db.execute(sql + " ORDER BY t.status = 'closed', t.updated_at DESC, t.id", (session,)).fetchall():
            t = self._view(db, r)
            unread = db.execute(
                "SELECT COUNT(*) FROM messages WHERE thread = ? AND seq > ? AND author != 'system'"
                " AND NOT (author = 'guest' AND guest = ?)", (r["id"], r["g_read"], session)).fetchone()[0]
            owner_unread = db.execute(
                "SELECT COUNT(*) FROM messages WHERE thread = ? AND seq > ? AND author = 'agent'",
                (r["id"], r["g_read"])).fetchone()[0]
            t["guest"] = {"invited_by": r["g_by"], "invited_at": r["g_at"], "read_seq": r["g_read"],
                          "unread": int(unread), "owner_unread": int(owner_unread), **_brief_fields(r)}
            out.append(t)
        return out

    def guests_of(self, tid: str) -> list[str]:
        """The names of thread ``tid``'s guests."""
        with self._connect() as db:
            return [g["session"] for g in self._guests(db, str(tid or ""))]

    # -- remote guest threads (claunch-zh0l8) -------------------------------
    # The GUEST side's record of a thread of another daemon that one of this
    # daemon's sessions is a guest in. The host keeps the thread and the guest
    # row (``guests.session`` = ``<session>@<this machine>``); this table is
    # only what lets the guest's own thread_* tools find it again.

    def remote_guest_put(self, session: str, machine: str, tid: str, *, owner: str = "",
                         title: str = "", status: str = "open",
                         topic_summary: Optional[str] = None,
                         topic_by: Optional[str] = None,
                         closed_seq: Optional[int] = None,
                         last_seq: Optional[int] = None) -> dict:
        """Record (or refresh) that ``session`` is a guest of ``machine``'s
        thread ``tid``.

        ``topic_summary``/``topic_by`` are what the host said the thread is
        about (claunch-xf9wv). ``None`` means the peer said nothing about it --
        an older daemon that does not send the fields -- and the stored value
        stays as it was. A string, **including the empty one**, is what the peer
        said: an empty summary is the host clearing it, and it clears here too
        (claunch-xf9wv rework). A fresh row keeps both empty either way, which
        is how the pane knows to draw no summary line.

        ``closed_seq``/``last_seq`` are the host's seqs (claunch-b4myo), and
        follow the same rule: ``None`` is "the host did not send them" and
        leaves the stored pair alone, a number is what the host said. Both
        must arrive for the pair to move; a lone key is not a count."""
        session, machine, tid = str(session or ""), str(machine or ""), str(tid or "")
        if not (session and machine and tid):
            raise ThreadError("session, machine and thread are required")
        status = status if status in ("open", "closed") else "open"
        said_seqs = closed_seq is not None and last_seq is not None
        with self._write() as db:
            db.execute(
                "INSERT INTO remote_guests (session, machine, thread, owner, title, status,"
                " topic_summary, topic_by, closed_seq, last_seq, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT (session, machine, thread) DO UPDATE SET"
                " owner = CASE WHEN excluded.owner != '' THEN excluded.owner ELSE owner END,"
                " title = CASE WHEN excluded.title != '' THEN excluded.title ELSE title END,"
                " status = excluded.status,"
                " topic_summary = CASE WHEN ? THEN excluded.topic_summary ELSE topic_summary END,"
                " topic_by = CASE WHEN ? THEN excluded.topic_by ELSE topic_by END,"
                " closed_seq = CASE WHEN ? THEN excluded.closed_seq ELSE closed_seq END,"
                " last_seq = CASE WHEN ? THEN excluded.last_seq ELSE last_seq END,"
                " updated_at = excluded.updated_at",
                (session, machine, tid, str(owner or "")[:MAX_TITLE], str(title or "")[:MAX_TITLE],
                 status, str(topic_summary or "")[:MAX_TOPIC], str(topic_by or "")[:16],
                 int(closed_seq) if said_seqs else None, int(last_seq) if said_seqs else None, _now(),
                 topic_summary is not None, topic_by is not None, said_seqs, said_seqs))
        return self.remote_guest_get(session, tid) or {}

    def remote_guest_drop(self, session: str, machine: str, tid: str) -> bool:
        with self._write() as db:
            cur = db.execute("DELETE FROM remote_guests WHERE session = ? AND machine = ? AND thread = ?",
                             (str(session or ""), str(machine or ""), str(tid or "")))
            # The favorite mark goes with the last pointer to the thread
            # (claunch-8aw16.12): another guest session here, or a thread of
            # this daemon under the same id, still shows it.
            db.execute("DELETE FROM thread_favorites WHERE thread = ?"
                       " AND NOT EXISTS (SELECT 1 FROM remote_guests WHERE thread = ?)"
                       " AND NOT EXISTS (SELECT 1 FROM threads WHERE id = ?)",
                       (str(tid or ""),) * 3)
            return cur.rowcount > 0

    def remote_guest_get(self, session: str, tid: str) -> Optional[dict]:
        """The remote thread ``tid`` that ``session`` is a guest in, or None.
        A thread id is drawn at random on its host; two hosts minting the
        same id for one guest is not guarded beyond taking the newest."""
        with self._connect() as db:
            r = db.execute("SELECT * FROM remote_guests WHERE session = ? AND thread = ?"
                           " ORDER BY updated_at DESC LIMIT 1",
                           (str(session or ""), str(tid or ""))).fetchone()
        return dict(r) if r else None

    def remote_guest_threads(self, session: str, *, closed: bool = True) -> list[dict]:
        """``session``'s remote guest threads, newest first, in the shape a
        ``guest_threads`` row has where it can (``remote`` names the host).

        ``new_posts`` is counted out of the host's seqs the same way a local
        row counts it (``max(0, last_seq - closed_seq)`` while closed), but
        ``None`` when the host never sent them: unknown is not zero, and the
        pane folds a closed row only on a known zero (claunch-b4myo)."""
        sql = "SELECT * FROM remote_guests WHERE session = ?"
        if not closed:
            sql += " AND status = 'open'"
        with self._connect() as db:
            rows = db.execute(sql + " ORDER BY status = 'closed', updated_at DESC", (str(session or ""),)
                              ).fetchall()
            favs = {r[0] for r in db.execute("SELECT thread FROM thread_favorites")}
        out = []
        for r in rows:
            known = r["closed_seq"] is not None and r["last_seq"] is not None
            if r["status"] != "closed":
                new_posts = 0            # an open thread shows no count, as locally
            elif known:
                new_posts = max(0, int(r["last_seq"]) - int(r["closed_seq"]))
            else:
                new_posts = None         # unknown is not zero (claunch-b4myo)
            out.append({"id": r["thread"], "session": r["owner"], "title": r["title"],
                        "status": r["status"],
                        "updated_at": r["updated_at"], "remote": r["machine"],
                        "favorite": r["thread"] in favs,
                        "topic_summary": r["topic_summary"] or "", "topic_by": r["topic_by"] or "",
                        "new_posts": new_posts,
                        "guest": {"remote": True, "unread": None, "owner_unread": None}})
        return out

    def get(self, tid: str) -> dict:
        """One thread's row (no messages, read position untouched)."""
        with self._connect() as db:
            row = self._row(db, tid)
            return self._view(db, row)

    def entry(self, tid: str, seq: int) -> Optional[dict]:
        """One message of a thread, or None.

        The threads answer route reads the entry before it touches anything
        else: a run gate is answered on the run first, and the entry says
        whether there is a gate to answer (claunch-1kd6q). ``read`` pages, so
        it cannot answer for an old entry."""
        try:
            seq = int(seq)
        except (TypeError, ValueError):
            return None
        with self._connect() as db:
            self._row(db, tid)
            r = db.execute("SELECT * FROM messages WHERE seq = ? AND thread = ?",
                           (seq, tid)).fetchone()
            return _message(r) if r is not None else None

    @staticmethod
    def _resolve_mid(db, row, reply_to) -> Optional[dict]:
        """The message of ``row``'s thread that ``reply_to`` names, or None
        when it names nothing. An id (``m-xxxxxxxx``) or a ``seq``; a value
        that names no message of this thread is an error, never a silent
        None (claunch-vkkmp)."""
        if reply_to in (None, ""):
            return None
        raw = str(reply_to).strip()
        r = None
        if _MID_RE.fullmatch(raw):
            r = db.execute("SELECT * FROM messages WHERE mid = ? AND thread = ?",
                           (raw, row["id"])).fetchone()
        elif raw.isdigit():
            r = db.execute("SELECT * FROM messages WHERE seq = ? AND thread = ?",
                           (int(raw), row["id"])).fetchone()
        if r is None:
            raise NotFound(f"thread {row['id']} has no message {raw!r} to reply to")
        return _message(r)

    def by_mid(self, tid: str, mid: str) -> Optional[dict]:
        """The message of thread ``tid`` whose id is ``mid``, or None."""
        with self._connect() as db:
            r = db.execute("SELECT * FROM messages WHERE mid = ? AND thread = ?",
                           (str(mid or ""), str(tid or ""))).fetchone()
            return _message(r) if r is not None else None

    def set_embed(self, tid: str, mid: str, index: int, ref: dict) -> dict:
        """Replace the ``index``-th embed of message ``mid`` of thread ``tid``
        with ``ref`` (claunch-px83d): a card kind whose stored reference
        carries what a person was shown -- a gds6 stop card's judgement and
        its request id -- writes the new one when the original moved on. The
        reference goes through the same parser as a new message's, so it
        must stay the same kind; the thread's activity is not touched."""
        parsed = thread_cards.parse_embeds([ref])
        if not parsed:
            raise ThreadError("set_embed: no reference")
        with self._write() as db:
            r = db.execute("SELECT * FROM messages WHERE mid = ? AND thread = ?",
                           (str(mid or ""), str(tid or ""))).fetchone()
            if r is None:
                raise NotFound(f"{tid} has no message {mid}")
            refs = json.loads(r["embeds"]) if r["embeds"] is not None else []
            if not 0 <= int(index) < len(refs):
                raise NotFound(f"message {mid} of {tid} has no card {index}")
            old = thread_cards.kind_of(refs[int(index)])
            new = thread_cards.kind_of(parsed[0])
            if old is None or new is None or old.name != new.name:
                raise ThreadError(f"set_embed: card {index} of {mid} is not a "
                                  f"{new.name if new else 'known'} card")
            refs[int(index)] = parsed[0]
            db.execute("UPDATE messages SET embeds = ? WHERE seq = ?",
                       (json.dumps(refs, ensure_ascii=False), r["seq"]))
            return _message(db.execute("SELECT * FROM messages WHERE seq = ?", (r["seq"],)).fetchone())

    def by_mids(self, tid: str, mids) -> dict:
        """The messages of thread ``tid`` whose ids are among ``mids``, keyed by
        id (claunch-jh22y): the same answer as :meth:`by_mid` for every id, in
        one statement per :data:`_MID_CHUNK` ids instead of one connection per
        id.

        The thread is part of the statement exactly as in :meth:`by_mid`, so
        an id of another thread still answers nothing, and a value that is not
        a message id (a ``seq``, written as digits) still matches no ``mid``:
        a caller that read ``by_mid`` gets the same missing origins here. The
        chunk is there because SQLite caps a statement's bound variables; the
        cap is far above any page a read returns, so a chunk boundary is only
        reached by a very long thread.
        """
        ids = [str(m) for m in mids if m]
        out: dict = {}
        for start in range(0, len(ids), _MID_CHUNK):
            chunk = ids[start:start + _MID_CHUNK]
            with self._connect() as db:
                rows = db.execute(
                    "SELECT * FROM messages WHERE thread = ? AND mid IN (%s)"
                    % ", ".join(["?"] * len(chunk)),
                    (str(tid or ""), *chunk)).fetchall()
            for r in rows:
                out[r["mid"]] = _message(r)
        return out

    def message_by_mid(self, mid: str) -> Optional[dict]:
        """The message with this id in whichever thread of this store holds it
        (claunch-8aw16.10): an embed may name only the message, and its thread
        is then looked up here."""
        with self._connect() as db:
            r = db.execute("SELECT * FROM messages WHERE mid = ?", (str(mid or ""),)).fetchone()
            return _message(r) if r is not None else None

    def has_image(self, tid: str, name: str) -> bool:
        """Whether a message of thread ``tid`` carries the image ``name``."""
        if not _IMAGE_NAME.fullmatch(str(name or "")):
            return False
        with self._connect() as db:
            for r in db.execute("SELECT images FROM messages WHERE thread = ? AND images IS NOT NULL", (str(tid),)):
                if any(i.get("name") == name for i in json.loads(r["images"])):
                    return True
        return False

    def has_file(self, tid: str, file_id: str, name: str) -> bool:
        """Whether a message of thread ``tid`` carries the file ``file_id``/``name``."""
        if not _FILE_ID.fullmatch(str(file_id or "")):
            return False
        with self._connect() as db:
            for r in db.execute("SELECT files FROM messages WHERE thread = ? AND files IS NOT NULL", (str(tid),)):
                if any(f.get("id") == file_id and f.get("name") == name for f in json.loads(r["files"])):
                    return True
        return False

    def link_rows(self, session: str) -> list[dict]:
        """Every thread of ``session``, reduced to what a QA card needs to
        draw a link to it: id, title, status and the question it is about."""
        with self._connect() as db:
            return [dict(r) for r in db.execute(
                "SELECT id, title, status, qa FROM threads WHERE session = ? ORDER BY created_at, id", (session,))]

    def stamp(self) -> str:
        """A short value that moves whenever what the threads page shows
        moves (claunch-8vofx): a thread opened or deleted, a message
        appended (``last_seq``), a status flip, a rename, an answered ask
        (``updated_at``). One aggregate over the threads table, so the page
        can poll it every few seconds and fetch the list only when it
        changed. Read positions ARE counted (``SUM(user_read)``,
        claunch-8aw16.6): the page draws an unread mark per row from them, so
        a read that clears one is a change the page has to see -- left out,
        the row kept saying "N 안 읽음" until something else moved.
        A rename to a title of the same length within the same second as
        the thread's last change is the one change it misses; the next
        change of any kind carries it."""
        with self._connect() as db:
            r = db.execute(
                "SELECT COUNT(*), COALESCE(MAX(updated_at), ''), COALESCE(SUM(last_seq), 0),"
                " COALESCE(SUM(status = 'open'), 0), COALESCE(SUM(LENGTH(title)), 0),"
                " COALESCE(SUM(user_read), 0)"
                " FROM threads WHERE session NOT LIKE ?", (OPERATOR_PREFIX + "%",),
            ).fetchone()
            # The favorite marks (claunch-8aw16.12): the page draws ☆ per row
            # and filters on it, so a mark set or cleared -- in this browser
            # or another -- is a change the page has to see. The ids
            # themselves, not a count: unmarking one thread and marking
            # another keeps the count.
            fav = db.execute("SELECT COALESCE(group_concat(thread, ','), '') FROM"
                             " (SELECT thread FROM thread_favorites ORDER BY thread)").fetchone()
            r = (*r, *fav)
        # Hashed: short, and safe in a query string as it is (the raw
        # timestamp's "+" would read back as a space).
        return hashlib.blake2b("|".join(str(v) for v in r).encode(), digest_size=8).hexdigest()

    def list_stamp(self, session: str, *, closed: bool = True) -> str:
        """A short value that moves whenever one session's list answer draws
        something different (claunch-6vnkx, review): the poll cursor of
        :meth:`list`.

        :meth:`stamp` covers the page as a whole, but three writes the list
        rows draw leave ``updated_at`` alone on purpose -- ``muted``
        (:meth:`set_muted`), the topic fields (:meth:`set_topic`) and
        ``agent_read`` (an agent's read position, :meth:`read`) -- and a
        guest's ``read_seq`` moves with no write to the thread at all. A
        cursor built from :meth:`stamp` alone would answer "unchanged" over a
        row whose muted mark, topic or unread count the pane draws, so the
        poll adds this aggregate: the same fields the rows carry, counted per
        session, plus the guests of its threads and its own guest rows (the
        ``guest_threads`` the answer merges in) and the nudge state of its
        open asks, which the nudge clock writes without touching the thread.
        Cheap -- a few aggregates over indexed columns, no message bodies and
        no run reads."""
        sql = ("SELECT COUNT(*), COALESCE(MAX(updated_at), ''), COALESCE(SUM(last_seq), 0),"
               " COALESCE(SUM(status = 'open'), 0), COALESCE(SUM(LENGTH(title)), 0),"
               " COALESCE(SUM(user_read), 0), COALESCE(SUM(muted), 0),"
               " COALESCE(SUM(LENGTH(COALESCE(topic_summary, ''))), 0),"
               " COALESCE(SUM(LENGTH(COALESCE(topic_by, ''))), 0),"
               " COALESCE(MAX(COALESCE(topic_at, '')), ''), COALESCE(SUM(agent_read), 0),"
               " COALESCE(SUM(closed_seq), 0)"
               " FROM threads WHERE session = ?")
        own = "SELECT id FROM threads WHERE session = ?"
        if not closed:
            sql += " AND status = 'open'"
            own += " AND status = 'open'"
        with self._connect() as db:
            row = db.execute(sql, (str(session),)).fetchone()
            # A guest's read position, brief and preset are drawn on the
            # owner's rows; the same fields on the threads this session is a
            # guest of are drawn in ``guest_threads``.
            mine = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(read_seq), 0), COALESCE(SUM(LENGTH(brief)), 0),"
                " COALESCE(SUM(LENGTH(preset)), 0), COALESCE(MAX(brief_at), '')"
                f" FROM guests WHERE thread IN ({own})", (str(session),)).fetchone()
            theirs = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(read_seq), 0) FROM guests WHERE session = ?",
                (str(session),)).fetchone()
            # The ask tab's rows draw an ask's nudge state
            # (``count``/``stopped_at``), and the nudge clock writes it onto
            # the message without touching ``updated_at`` -- a tick would
            # otherwise be a change no cursor saw (claunch-6vnkx review).
            nudged = db.execute(
                "SELECT COALESCE(group_concat(v, ','), '') FROM (SELECT m.mid || '|'"
                " || COALESCE(json_extract(m.data, '$.nudge.count'), 0) || '|'"
                " || COALESCE(json_extract(m.data, '$.nudge.stopped_at'), '') AS v"
                " FROM messages m WHERE m.session = ? AND m.kind = 'ask' AND m.author = 'agent'"
                " AND json_extract(m.data, '$.answer') IS NULL"
                " AND json_extract(m.data, '$.withdrawal') IS NULL ORDER BY m.at, m.seq)",
                (str(session),)).fetchone()
        return hashlib.blake2b("|".join(str(v) for v in (*row, *mine, *theirs, *nudged)).encode(),
                               digest_size=8).hexdigest()

    def history(self, *, page=1, per_page=HISTORY_PAGE, session=None, status=None, since=None,
                messages=None) -> dict:
        """Every session's threads with their conversations, most recently
        active first, one page at a time (claunch-8k02k). Each thread carries
        its last ``messages`` messages in order (default ``HISTORY_PREVIEW``,
        at most ``HISTORY_MESSAGES`` -- claunch-8aw16.4); ``omitted`` counts
        the older ones left out, ``more`` those one thread read can still
        add, and ``total_messages`` how many the thread has. ``sessions``
        lists every session that has threads (with how many), for the page's
        filter. ``stamp`` is ``stamp()`` read before the page; given back as
        ``since`` while it still holds, the answer is only
        ``{"unchanged": true, "stamp"}``."""
        try:
            page = max(1, int(page or 1))
            per_page = max(1, min(HISTORY_MAX_PAGE, int(per_page or HISTORY_PAGE)))
            messages = max(1, min(HISTORY_MESSAGES, int(messages or HISTORY_PREVIEW)))
        except (TypeError, ValueError):
            raise ThreadError("page, per_page and messages are integers") from None
        if status not in (None, "", "open", "closed"):
            raise ThreadError("status is open or closed")
        mark = self.stamp()
        if since and str(since) == mark:
            return {"unchanged": True, "stamp": mark}
        # Operator conversations are not a session's (claunch-iw5i8.12.1).
        where, args = ["session NOT LIKE ?"], [OPERATOR_PREFIX + "%"]
        if session:
            where.append("session = ?")
            args.append(str(session))
        if status:
            where.append("status = ?")
            args.append(status)
        cond = " WHERE " + " AND ".join(where)
        with self._connect() as db:
            total = int(db.execute("SELECT COUNT(*) FROM threads" + cond, args).fetchone()[0])
            rows = db.execute(
                "SELECT * FROM threads" + cond + " ORDER BY updated_at DESC, id LIMIT ? OFFSET ?",
                (*args, per_page, (page - 1) * per_page),
            ).fetchall()
            threads = []
            for r in rows:
                t = _thread(r, self._unread(db, r), self._last(db, r["id"]), self._guests(db, r["id"]),
                            user_unread=self._user_unread(db, r), favorite=self._favorite(db, r["id"]))
                recent = db.execute(
                    "SELECT * FROM messages WHERE thread = ? ORDER BY seq DESC LIMIT ?",
                    (r["id"], messages),
                ).fetchall()
                count = int(db.execute("SELECT COUNT(*) FROM messages WHERE thread = ?", (r["id"],)).fetchone()[0])
                t["messages"] = [_message(m) for m in reversed(recent)]
                t["omitted"] = count - len(recent)
                # What one thread read can still add (claunch-8aw16.4): the
                # history page carried only ``messages`` of this thread, and a
                # single read returns up to HISTORY_MESSAGES. The feed offers
                # the difference behind 「이전 메시지」 and names the rest as
                # readable only in the session's pane.
                t["total_messages"] = count
                t["more"] = max(0, min(count, HISTORY_MESSAGES) - len(recent))
                threads.append(t)
            sessions = [{"session": r["session"], "threads": int(r["n"])} for r in db.execute(
                "SELECT session, COUNT(*) AS n FROM threads WHERE session NOT LIKE ? GROUP BY session"
                " ORDER BY MAX(updated_at) DESC, session", (OPERATOR_PREFIX + "%",))]
        return {
            "threads": threads,
            "total": total,
            "page": page,
            "per_page": per_page,
            "pages": max(1, -(-total // per_page)),
            "sessions": sessions,
            "stamp": mark,
        }

    def index(self, *, session=None, status=None, since=None, exclude_asks: Any = ()) -> dict:
        """Every session's threads without their conversations, most recently
        active first, for the threads page's list panel (claunch-zny1o): each
        thread's row with ``messages`` (its message count) and ``excerpt``
        (the first line of its last message) instead of the messages.
        ``sessions`` groups them by session (threads, open, the latest
        ``updated_at``), most recently active first. ``all_sessions`` is every
        session that has threads whatever the filters say (as ``history``
        lists them), for the page's session filter. At most ``INDEX_MAX``
        threads; ``truncated`` says the rest were left out. ``stamp`` and
        ``since`` are as in ``history``.

        Each thread also carries its unanswered asks (claunch-8a47v):
        ``open_asks`` counts them by the predicate :meth:`open_asks` uses,
        and ``open_ask_seq``/``open_ask_id`` name the oldest one, so the
        page can say that a card waits and jump to it without reading every
        conversation first."""
        if status not in (None, "", "open", "closed"):
            raise ThreadError("status is open or closed")
        mark = self.stamp()
        if since and str(since) == mark:
            return {"unchanged": True, "stamp": mark}
        where, args = ["t.session NOT LIKE ?"], [OPERATOR_PREFIX + "%"]
        if session:
            where.append("t.session = ?")
            args.append(str(session))
        if status:
            where.append("t.status = ?")
            args.append(status)
        cond = " WHERE " + " AND ".join(where)
        with self._connect() as db:
            total = int(db.execute("SELECT COUNT(*) FROM threads t" + cond, args).fetchone()[0])
            rows = db.execute(
                "SELECT t.*,"
                " (SELECT COUNT(*) FROM messages m WHERE m.thread = t.id) AS n,"
                " (SELECT COUNT(*) FROM messages m WHERE m.thread = t.id AND m.author IN ('user', 'guest')"
                "  AND m.seq > t.agent_read) AS unread,"
                # the person's side of the same comparison (claunch-8aw16.6):
                # the list panel marks and filters by this without reading a
                # single conversation
                " (SELECT COUNT(*) FROM messages m WHERE m.thread = t.id AND m.author <> 'user'"
                "  AND m.seq > t.user_read) AS user_unread,"
                # the person's favorite mark (claunch-8aw16.12): the page's
                # 「즐겨찾기만」 view filters on it without another request
                " EXISTS (SELECT 1 FROM thread_favorites f WHERE f.thread = t.id) AS favorite,"
                " (SELECT body FROM messages m WHERE m.thread = t.id ORDER BY m.seq DESC LIMIT 1) AS last_body,"
                " (SELECT COUNT(*) FROM messages m WHERE m.thread = t.id AND m.kind = 'ask'"
                "  AND m.author = 'agent' AND json_extract(m.data, '$.answer') IS NULL"
                "  AND json_extract(m.data, '$.withdrawal') IS NULL"
                + _not_in("m.mid", exclude_asks) + ") AS open_asks,"
                " (SELECT m.seq FROM messages m WHERE m.thread = t.id AND m.kind = 'ask'"
                "  AND m.author = 'agent' AND json_extract(m.data, '$.answer') IS NULL"
                "  AND json_extract(m.data, '$.withdrawal') IS NULL"
                + _not_in("m.mid", exclude_asks) + " ORDER BY m.seq LIMIT 1) AS open_ask_seq,"
                " (SELECT m.mid FROM messages m WHERE m.thread = t.id AND m.kind = 'ask'"
                "  AND m.author = 'agent' AND json_extract(m.data, '$.answer') IS NULL"
                "  AND json_extract(m.data, '$.withdrawal') IS NULL"
                + _not_in("m.mid", exclude_asks) + " ORDER BY m.seq LIMIT 1) AS open_ask_id"
                " FROM threads t" + cond + " ORDER BY t.updated_at DESC, t.id LIMIT ?",
                (*_exclude_args(exclude_asks) * 3, *args, INDEX_MAX),
            ).fetchall()
            every = [{"session": r["session"], "threads": int(r["n"])} for r in db.execute(
                "SELECT session, COUNT(*) AS n FROM threads WHERE session NOT LIKE ? GROUP BY session"
                " ORDER BY MAX(updated_at) DESC, session", (OPERATOR_PREFIX + "%",))]
        threads, groups = [], {}
        for r in rows:
            t = _thread(r, int(r["unread"]), user_unread=int(r["user_unread"] or 0),
                        favorite=bool(r["favorite"]))
            del t["last"]
            t["messages"] = int(r["n"])
            t["excerpt"] = _excerpt(r["last_body"]) if r["last_body"] else ""
            t["open_asks"] = int(r["open_asks"] or 0)
            t["open_ask_seq"] = int(r["open_ask_seq"]) if r["open_ask_seq"] is not None else None
            t["open_ask_id"] = r["open_ask_id"]
            threads.append(t)
            g = groups.setdefault(t["session"], {"session": t["session"], "threads": 0, "open": 0,
                                                 "updated_at": t["updated_at"]})
            g["threads"] += 1
            g["open"] += t["status"] == "open"
        return {"threads": threads, "sessions": list(groups.values()), "all_sessions": every,
                "total": total, "truncated": total > len(threads), "stamp": mark}

    def rail_mark(self) -> dict:
        """The rail's watermark (claunch-ke84b): the aggregates whose movement
        means some session's rail row may have changed.

        ``seq`` is the newest agent message -- ``messages.seq`` is the rowid,
        so a ``seq >`` window over it is a range scan, not a walk of the
        table. The rest is one aggregate over ``threads``: ``at`` (newest
        ``updated_at``: opens, closes, renames, answers), ``threads`` (a
        shrink is a deletion -- there is no tombstone, so the caller sends a
        whole answer), ``open``, ``titles`` (same-second renames move this
        even when ``at`` cannot), and ``muted`` (muting touches no
        ``updated_at`` -- it "is not activity" -- yet it decides every
        reply's ``notify``)."""
        skip = OPERATOR_PREFIX + "%"
        with self._connect() as db:
            seq = db.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM messages"
                " WHERE author = 'agent' AND session NOT LIKE ?", (skip,)
            ).fetchone()[0]
            t = db.execute(
                "SELECT COALESCE(MAX(updated_at), ''), COUNT(*),"
                " COALESCE(SUM(status = 'open'), 0), COALESCE(SUM(LENGTH(title)), 0),"
                " COALESCE(SUM(muted), 0) FROM threads WHERE session NOT LIKE ?",
                (skip,),
            ).fetchone()
        return {"seq": int(seq or 0), "at": t[0] or "", "threads": int(t[1] or 0),
                "open": int(t[2] or 0), "titles": int(t[3] or 0),
                "muted": int(t[4] or 0)}

    def _rail_changed_since(self, old: dict, mark: dict):
        """The sessions to re-send for a caller holding ``old``, or None when
        only a whole answer will do.

        None for a deletion (a row vanishes and there is no tombstone), for a
        muting change (it moves ``notify`` without moving any ``updated_at``,
        so no watermark names the sessions it touched; the change is rare and
        a stale card decision waits until something else moves), and for a
        token from another timeline (a store that was rebuilt: its ``seq`` or
        ``updated_at`` may run ahead of this one, and a window that finds
        nothing new would leave the caller holding rows this daemon does not
        have).

        One reading this cannot make: a delete and an open in the same window
        leave ``COUNT(threads)`` where it was, and the deleted session is then
        not named by anything -- its row lingers until that session moves
        again. The dashboard asks for a whole answer every few minutes for
        exactly this kind of drift.
        """
        if old["seq"] > mark["seq"] or old["at"] > mark["at"]:
            return None
        if mark["threads"] < old["threads"]:
            return None
        if mark["muted"] != old["muted"]:
            return None
        names = set()
        skip = OPERATOR_PREFIX + "%"
        with self._connect() as db:
            for r in db.execute(
                "SELECT DISTINCT session FROM messages WHERE seq > ?"
                " AND author = 'agent' AND session NOT LIKE ?", (old["seq"], skip),
            ):
                names.add(r["session"])
            # ``>=``, not ``>``: ``updated_at`` is stamped to the second, so a
            # write in the same second the caller's stamp was read does not
            # sort past it. Sending that row again is idempotent -- rows
            # travel whole.
            for r in db.execute(
                "SELECT DISTINCT session FROM threads WHERE updated_at >= ?"
                " AND session NOT LIKE ?", (old["at"], skip),
            ):
                names.add(r["session"])
        return names

    def _rail_rows(self, only=None) -> dict:
        """The rail rows, per session with threads (see :meth:`rail`); with
        ``only``, just those sessions."""
        out: dict[str, dict] = {}

        def row(session: str) -> dict:
            return out.setdefault(session, {"open": 0, "agent_seq": 0, "replies": []})

        if only is not None:
            if not only:
                return out
            sql_only = " AND session IN (%s)" % ",".join("?" * len(only))
            args_only = tuple(sorted(only))
        else:
            sql_only, args_only = "", ()
        # Sessions only: an operator's conversation has its own view
        # (claunch-iw5i8.12.1).
        skip = OPERATOR_PREFIX + "%"
        with self._connect() as db:
            for r in db.execute(
                "SELECT session, SUM(status = 'open') AS open FROM threads WHERE session NOT LIKE ?"
                + sql_only + " GROUP BY session", (skip, *args_only),
            ):
                row(r["session"])["open"] = int(r["open"] or 0)
            for r in db.execute(
                "SELECT session, MAX(seq) AS seq FROM messages WHERE author = 'agent' AND session NOT LIKE ?"
                + sql_only + " GROUP BY session", (skip, *args_only),
            ):
                row(r["session"])["agent_seq"] = int(r["seq"] or 0)
            for r in db.execute(
                "SELECT m.seq, m.session, m.thread, m.body, m.images, m.files, m.at, m.kind, t.title, t.muted FROM ("
                " SELECT seq, session, thread, body, images, files, at, kind,"
                " ROW_NUMBER() OVER (PARTITION BY session ORDER BY seq DESC) AS n"
                " FROM messages WHERE author = 'agent' AND session NOT LIKE ?" + sql_only + ") AS m"
                " JOIN threads t ON t.id = m.thread WHERE m.n <= ? ORDER BY m.seq",
                (skip, *args_only, RAIL_REPLIES),
            ):
                row(r["session"])["replies"].append({
                    "seq": r["seq"], "thread": r["thread"], "title": r["title"],
                    "excerpt": _reply_excerpt(r["body"], r["images"], r["files"]), "at": r["at"],
                    "notify": reply_notifies(r["muted"], r["kind"], r["body"]),
                })
        return out

    def rail(self, since: "str | None" = None) -> dict:
        """The dashboard's thread rail: per session with threads, how many are
        open, the seq of the last agent message (the page lights its button
        when that passes what this browser has seen), and the last
        RAIL_REPLIES agent messages, oldest first.

        ``replies`` (seq, thread, title, excerpt, at) is what the dashboard
        turns into a notice card and a row of its notification history for
        each reply it has not announced yet (claunch-gfv7l), the way a QA
        question is announced from ``waiting`` in the QA rail.

        Each reply also carries ``notify`` (claunch-1a6ol): whether the
        dashboard puts up a card for it. It is false in a muted thread, except
        for what asks the person to decide -- an ``ask`` message (a
        thread_ask question, a run gate card) and a message that names
        ``@user`` (user decision D1). The row stays in ``replies`` either way:
        the rail pill and the observer card read it as an unread mark, and
        muting changes the cards only. The decision is the server's so every
        reader of the rail agrees on it.

        ``since`` (claunch-ke84b) is the ``stamp`` of an answer the caller
        already holds:

        * the same watermark back -> ``{"unchanged": True, "stamp"}``: no
          rows at all;
        * an older one -> ``{"sessions", "stamp", "partial": True,
          "removed"}``, ``sessions`` holding only the sessions whose rows
          moved since then, each row whole (so applying it is idempotent).
          ``removed`` names sessions the caller must drop; it is always empty
          today -- a deleted thread makes the answer whole instead, because a
          vanished row leaves no trace to name it by;
        * unreadable, or one only a whole answer can follow -> the whole
          answer with ``"partial": False``.

        The watermark is read *before* the rows, deliberately: a write that
        lands between the two is then outside the stamp the caller keeps, so
        the next poll sends that row again. Read after, the write would be
        missing from the rows and inside the caller's next window."""
        mark = self.rail_mark()
        token = _rail_token(mark)
        old = _rail_mark_of(since) if since else None
        if old == mark:
            return {"unchanged": True, "stamp": token}
        only = self._rail_changed_since(old, mark) if old is not None else None
        return {"sessions": self._rail_rows(only), "stamp": token,
                "partial": only is not None, "removed": []}

    # -- the daemon's copy (a quick-fork, claunch-yydhs) -------------------

    def copy_session(self, source: str, target: str) -> int:
        """Copy ``source``'s open threads onto ``target``, whole: one new
        thread per source thread with the same title, and every message as
        it was written (author, body, stamps, images, files, ``kind``,
        ``ref``, ``data``). A copy is history, so nothing in it counts as
        the target's unread input.

        Two things do not travel: the ``qa`` link (the copied question has a
        new id, and which one is the link is the caller's to make) and the
        guest list (guests were invited to the origin's conversation; the
        copy's participants are the copy's to invite). Closed threads stay
        with the source. Returns how many threads landed."""
        with self._write() as db:
            threads = db.execute(
                "SELECT * FROM threads WHERE session = ? AND status = 'open' ORDER BY created_at, id",
                (source,),
            ).fetchall()
            copied = 0
            for t in threads:
                tid = "th-" + secrets.token_hex(3)
                while db.execute("SELECT 1 FROM threads WHERE id = ?", (tid,)).fetchone():
                    tid = "th-" + secrets.token_hex(3)
                messages = db.execute(
                    "SELECT * FROM messages WHERE thread = ? ORDER BY seq", (t["id"],)
                ).fetchall()
                db.execute(
                    "INSERT INTO threads (id, session, title, status, opened_by, muted, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (tid, target, t["title"], "open", t["opened_by"], int(t["muted"] or 0),
                     t["created_at"], t["updated_at"]),
                )
                last = 0
                # Ids are the store's, not the conversation's: a copy gets a
                # fresh id per message and its replies point at the copy's
                # ids, so naming a message of the origin never reaches a
                # message of the copy and the unique index holds.
                renumbered = {}
                for m in messages:
                    mid = new_mid()
                    while db.execute("SELECT 1 FROM messages WHERE mid = ?", (mid,)).fetchone():
                        mid = new_mid()
                    cur = db.execute(
                        "INSERT INTO messages (thread, session, author, body, at, images, kind, ref, data, files,"
                        " guest, mid, reply_to) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (tid, target, m["author"], m["body"], m["at"], m["images"], m["kind"],
                         m["ref"], m["data"], m["files"], m["guest"], mid,
                         renumbered.get(m["reply_to"])),
                    )
                    renumbered[m["mid"]] = mid
                    last = int(cur.lastrowid)
                db.execute(
                    "UPDATE threads SET last_seq = ?, agent_read = ? WHERE id = ?", (last, last, tid)
                )
                copied += 1
            return copied

    # -- operator conversations (claunch-iw5i8.12.1) -----------------------

    def import_thread(self, owner: str, title: str, rows: list[dict]) -> Optional[str]:
        """One thread of ``owner`` holding ``rows`` as they were written
        (``author``, ``body``, ``at``, ``kind``, ``ref``, ``data``,
        ``images``), in one transaction: either every row lands or none
        does. The thread is dated by its first and last rows. None when
        there are no rows."""
        if not rows:
            return None
        title = _text(title, "title", MAX_TITLE)
        with self._write() as db:
            tid = "th-" + secrets.token_hex(3)
            while db.execute("SELECT 1 FROM threads WHERE id = ?", (tid,)).fetchone():
                tid = "th-" + secrets.token_hex(3)
            first = rows[0].get("at") or _now()
            db.execute(
                "INSERT INTO threads (id, session, title, opened_by, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                (tid, owner, title, USER, first, first),
            )
            row = self._row(db, tid)
            for r in rows:
                author = r.get("author") or AGENT
                if author not in (USER, AGENT, SYSTEM):
                    raise ThreadError(f"author {author!r} is not one of user, agent, system")
                body = str(r.get("body") or "").strip() or "(내용 없음)"
                self._append(db, row, author, body[:MAX_BODY], _images(r.get("images")),
                             kind=_kind(r.get("kind")), ref=r.get("ref"), data=_data(r.get("data")),
                             author=author, at=r.get("at"))
            # An imported conversation is history: nothing in it is the
            # owner's unread input by the store's count.
            db.execute("UPDATE threads SET agent_read = last_seq WHERE id = ?", (tid,))
            return tid

    def by_ref(self, owner: str, ref: str) -> Optional[dict]:
        """The message of ``owner`` whose ``ref`` is ``ref``, or None."""
        with self._connect() as db:
            r = db.execute("SELECT * FROM messages WHERE session = ? AND ref = ?",
                           (owner, str(ref or ""))).fetchone()
            return _message(r) if r else None

    def by_request(self, owner: str, request_id: str) -> Optional[dict]:
        """The message of ``owner`` whose ``data.request_id`` is
        ``request_id`` (a retried write), or None."""
        with self._connect() as db:
            r = db.execute(
                "SELECT * FROM messages WHERE session = ? AND data IS NOT NULL"
                " AND json_extract(data, '$.request_id') = ? ORDER BY seq LIMIT 1",
                (owner, str(request_id)),
            ).fetchone()
            return _message(r) if r else None

    def update_data(self, owner: str, seq: int, data: dict, *, touch: bool = True) -> dict:
        """Replace the ``data`` of ``owner``'s message ``seq`` (an ask that
        was answered); its thread counts as active now unless ``touch`` is
        false (a read mark is not activity)."""
        raw = _data(data)
        with self._write() as db:
            r = db.execute("SELECT * FROM messages WHERE seq = ? AND session = ?", (int(seq), owner)).fetchone()
            if r is None:
                raise NotFound(f"{owner} has no message {seq}")
            db.execute("UPDATE messages SET data = ? WHERE seq = ?", (raw, int(seq)))
            if touch:
                db.execute("UPDATE threads SET updated_at = ? WHERE id = ?", (_now(), r["thread"]))
            return _message(db.execute("SELECT * FROM messages WHERE seq = ?", (int(seq),)).fetchone())

    def open_link_cards(self) -> list:
        """The link cards (claunch-qssy1) the status clock still reads: in an
        open thread, with no final ``state`` (:data:`LINK_FINAL`) and not
        given up. Each ``{thread, seq, id, owner, poster, at, card}``;
        ``poster`` is the session that wrote it (a guest's own name, else the
        thread's owner)."""
        out = []
        with self._connect() as db:
            rows = db.execute(
                "SELECT m.seq, m.mid, m.thread, m.session, m.guest, m.author, m.at, m.data FROM messages m"
                " JOIN threads t ON t.id = m.thread"
                " WHERE t.status = 'open' AND m.data IS NOT NULL"
                " AND json_extract(m.data, '$.link_card') IS NOT NULL ORDER BY m.seq").fetchall()
        for r in rows:
            row = _link_row(r)
            if row is None:
                continue
            state = row["card"].get("state") if isinstance(row["card"].get("state"), dict) else {}
            if state.get("status") in LINK_FINAL or state.get("gave_up"):
                continue
            out.append(row)
        return out

    def link_card_row(self, tid: str, mid: str) -> Optional[dict]:
        """Link card ``mid`` of thread ``tid`` in the row shape of
        :meth:`open_link_cards`, whatever its state or its thread's
        (claunch-qssy1.2: a person's recheck reads a final or given-up card
        too). None when the message is gone or is no link card."""
        with self._connect() as db:
            r = db.execute(
                "SELECT seq, mid, thread, session, guest, author, at, data FROM messages"
                " WHERE mid = ? AND thread = ?", (str(mid or ""), str(tid or ""))).fetchone()
        return _link_row(r) if r is not None else None

    def set_link_state(self, seq: int, state: dict) -> Optional[dict]:
        """Record what the gds6 status read said about link card ``seq``
        (``data.link_card.state``). None when the message is gone or is no
        link card.

        The thread's ``updated_at`` moves only when the card's ``status`` or
        ``gave_up`` changes (claunch-f2vpy): an open pane re-reads a
        conversation whose ``updated_at`` moved while ``last_seq`` did not
        (the in-place path of claunch-etw0s), so that is how the badge
        changes without a reload. That happens once or twice per card; a
        write that changes nothing the card shows does not move it."""
        with self._write() as db:
            r = db.execute("SELECT * FROM messages WHERE seq = ?", (int(seq),)).fetchone()
            if r is None or not r["data"]:
                return None
            data = json.loads(r["data"])
            card = data.get("link_card") if isinstance(data, dict) else None
            if not isinstance(card, dict):
                return None
            was = card.get("state") if isinstance(card.get("state"), dict) else {}
            data["link_card"] = {**card, "state": dict(state)}
            db.execute("UPDATE messages SET data = ? WHERE seq = ?", (_data(data), int(seq)))
            if (was.get("status"), bool(was.get("gave_up"))) != (state.get("status"), bool(state.get("gave_up"))):
                db.execute("UPDATE threads SET updated_at = ? WHERE id = ?", (_now(), r["thread"]))
            return _message(db.execute("SELECT * FROM messages WHERE seq = ?", (int(seq),)).fetchone())

    def record_delivery(self, owner: str, seq: int, *, resent: bool = False, reverted: bool = False) -> dict:
        """Record a resend/revert on ``owner``'s user message ``seq``
        (claunch-tpbqz). The flags live in the message's ``data``:
        ``resent_at`` is every resend's stamp (newest last) and
        ``reverted_at`` the first revert's -- reverting twice does not move
        it, and neither flag clears. Only a user's message can be resent or
        reverted: an agent's or guest's words are read in the thread, never
        typed into a session, so there is nothing to resend. The thread
        counts the mark as activity (``updated_at``)."""
        with self._write() as db:
            r = db.execute("SELECT * FROM messages WHERE seq = ? AND session = ?", (int(seq), owner)).fetchone()
            if r is None:
                raise NotFound(f"{owner} has no message {seq}")
            if r["author"] != USER:
                raise Forbidden(f"message {seq} is {r['author']}'s; only a user's message can be resent or reverted")
            data = json.loads(r["data"] or "{}")
            now = _now()
            if resent:
                data.setdefault("resent_at", []).append(now)
            if reverted and not data.get("reverted_at"):
                data["reverted_at"] = now
            db.execute("UPDATE messages SET data = ? WHERE seq = ?", (_data(data), int(seq)))
            db.execute("UPDATE threads SET updated_at = ? WHERE id = ?", (now, r["thread"]))
            return _message(db.execute("SELECT * FROM messages WHERE seq = ?", (int(seq),)).fetchone())

    def open_asks(self, owner: str, *, exclude: Any = ()) -> int:
        """How many of ``owner``'s asks (the agent's, in any of its threads)
        have no answer yet -- the bound a new thread_ask is checked against.
        An ask the user withdrew (:meth:`withdraw`) counts as settled: it can
        no longer be answered, so holding a slot would only cap asking.

        ``exclude`` drops the asks the caller judged settled for the same
        reason the lists do (:func:`_not_in`): a gate the run no longer waits
        on cannot be answered either, and counting it would hold one of the
        fifty slots forever (claunch-8aw16.1). The daemon decides; the store
        only takes the ids back, so this count and the tab's length cannot
        disagree about what is waiting."""
        values = _exclude_args(exclude)
        with self._connect() as db:
            return db.execute(
                "SELECT COUNT(*) FROM messages WHERE session = ? AND kind = 'ask'"
                " AND author = 'agent' AND json_extract(data, '$.answer') IS NULL"
                " AND json_extract(data, '$.withdrawal') IS NULL"
                + _not_in("mid", exclude),
                (owner, *values),
            ).fetchone()[0]

    def due_asks(self, now: float) -> list:
        """The asks whose nudge is due at ``now`` (claunch-8aw16.2): an
        unanswered, un-withdrawn agent ask that is not stopped and whose next
        firing has come -- the stored ``nudge.next_at``, or, for an ask that
        predates the schedule (the cards that waited longest), its message
        time plus ``NUDGE_BASE`` (:func:`nudge_due_at`). The clock reads this
        and stamps each one (:meth:`stamp_nudge`); whether a *gate* entry
        still waits on the person is the caller's check (daemon/ask_nudge.py),
        because the run is the authority for that and the entry is not. The
        same caller drops an ask whose session has ended (paused, killed,
        archived): the store cannot read the daemon's session registry, so the
        category check lives there too (claunch-evjml)."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM messages WHERE kind = 'ask' AND author = 'agent'"
                " AND session NOT LIKE ?"
                " AND json_extract(data, '$.answer') IS NULL"
                " AND json_extract(data, '$.withdrawal') IS NULL"
                " AND json_extract(data, '$.nudge.stopped_at') IS NULL"
                " AND json_extract(data, '$.nudge.gate_closed_at') IS NULL"
                " ORDER BY seq", (OPERATOR_PREFIX + "%",),
            ).fetchall()
        out = []
        for r in rows:
            msg = _message(r)
            due = nudge_due_at(msg)
            if due is None or due > float(now):
                continue
            msg["session"] = r["session"]   # who is waiting, for the nudge card
            out.append(msg)
        return out

    def stamp_nudge(self, tid: str, seq: int, *, count: int, last_at: float,
                    next_at: float) -> bool:
        """Record that the ``count``-th nudge of ask ``seq`` went out at
        ``last_at``, and when the next one is due. False when the ask was
        answered or withdrawn while the clock was reading it -- the entry is
        the record of what happened, and a settled ask is not nudged."""
        with self._write() as db:
            r = db.execute("SELECT * FROM messages WHERE seq = ? AND thread = ?",
                           (int(seq), tid)).fetchone()
            if r is None or r["kind"] != "ask" or r["author"] != AGENT:
                raise NotFound(f"thread {tid} has no ask {seq}")
            data = json.loads(r["data"] or "{}")
            if (data.get("answer") or {}).get("at") or data.get("withdrawal"):
                return False
            nudge = dict(data.get("nudge") or {})
            if nudge.get("stopped_at"):
                return False
            nudge.update({"count": int(count), "last_at": float(last_at),
                          "next_at": float(next_at)})
            data["nudge"] = nudge
            db.execute("UPDATE messages SET data = ? WHERE seq = ?", (_data(data), int(seq)))
            return True

    def mark_gate_closed(self, tid: str, seq: int, *, at: float) -> bool:
        """Record that this gate entry's run no longer waits on it, so the
        clock stops asking: without the mark a closed gate stays in the due
        set and costs a run-status read on every tick (claunch-8aw16.2
        review). False when the ask was answered, withdrawn or stopped while
        the clock was reading it -- those are settled already."""
        with self._write() as db:
            r = db.execute("SELECT * FROM messages WHERE seq = ? AND thread = ?",
                           (int(seq), tid)).fetchone()
            if r is None or r["kind"] != "ask" or r["author"] != AGENT:
                raise NotFound(f"thread {tid} has no ask {seq}")
            data = json.loads(r["data"] or "{}")
            if (data.get("answer") or {}).get("at") or data.get("withdrawal"):
                return False
            nudge = dict(data.get("nudge") or {})
            if nudge.get("gate_closed_at") or nudge.get("stopped_at"):
                return False
            nudge["gate_closed_at"] = float(at)
            nudge["next_at"] = None
            data["nudge"] = nudge
            db.execute("UPDATE messages SET data = ? WHERE seq = ?", (_data(data), int(seq)))
            return True

    def stop_nudge(self, actor: str, tid: str, seq: int, *, at: Optional[float] = None) -> dict:
        """The user stops the nudges of ask ``seq`` (claunch-8aw16.2): the ask
        still waits for its answer, it just stops telling them again. Stored
        on the entry, so a daemon restart keeps it; stopping again is
        idempotent, and an ask already answered or withdrawn is a conflict --
        there is nothing left to nudge."""
        if actor != USER:
            raise Forbidden("only the user stops an ask's nudges; the asking session waits for them")
        with self._write() as db:
            row = self._row(db, tid)
            self._may(row, actor)
            r = db.execute("SELECT * FROM messages WHERE seq = ? AND thread = ?",
                           (int(seq), tid)).fetchone()
            if r is None or r["kind"] != "ask" or r["author"] != AGENT:
                raise NotFound(f"thread {tid} has no ask {seq}")
            data = json.loads(r["data"] or "{}")
            if (data.get("answer") or {}).get("at"):
                raise Conflict("ask already answered")
            if data.get("withdrawal"):
                raise Conflict("ask withdrawn")
            nudge = dict(data.get("nudge") or {})
            if not nudge.get("stopped_at"):
                nudge["stopped_at"] = float(at if at is not None else time.time())
                nudge["next_at"] = None
                data["nudge"] = nudge
                db.execute("UPDATE messages SET data = ? WHERE seq = ?", (_data(data), int(seq)))
                db.execute("UPDATE threads SET updated_at = ? WHERE id = ?", (_now(), tid))
            return _message(db.execute("SELECT * FROM messages WHERE seq = ?", (int(seq),)).fetchone())

    def rail_nudges(self, *, limit_per_session: int = MAX_OPEN_ASKS,
                    category_of: Optional[Any] = None,
                    ended_categories: Any = frozenset()) -> dict:
        """Per session, the asks a nudge has gone out for and that are still
        waiting (claunch-8aw16.2) -- what the dashboard draws the nudge card
        from. A session missing here has nothing to be nudged about; the
        newest ``limit_per_session`` rows per session, oldest first, so the
        frontend can announce them in order by their count.

        The cap is ``MAX_OPEN_ASKS`` because the dashboard treats an ask's
        absence from this answer as "its card comes down": a smaller cap
        would drop the oldest of a session's nudged asks and silently take a
        card down for a question that still waits.

        ``category_of`` (claunch-dq4e5) is the daemon's name -> category
        lookup, the same one the nudge clock gets (``ask_nudge``); a session
        whose category is in ``ended_categories`` is left out, so a card does
        not outlive the session that asked. The store cannot tell a category
        itself, so a caller that gives neither keeps every row, and a name the
        lookup cannot resolve is kept -- unknown is waited on, the same rule
        the clock's ``_ended`` follows."""
        out: dict = {}
        skip = OPERATOR_PREFIX + "%"
        seen: dict = {}
        with self._connect() as db:
            for r in db.execute(
                "SELECT m.seq, m.session, m.thread, m.body, m.at, m.data, t.title FROM ("
                " SELECT seq, session, thread, body, at, data,"
                " ROW_NUMBER() OVER (PARTITION BY session ORDER BY seq DESC) AS n"
                " FROM messages WHERE kind = 'ask' AND author = 'agent'"
                "  AND session NOT LIKE ?"
                "  AND json_extract(data, '$.answer') IS NULL"
                "  AND json_extract(data, '$.withdrawal') IS NULL"
                "  AND json_extract(data, '$.nudge.stopped_at') IS NULL"
                "  AND json_extract(data, '$.nudge.gate_closed_at') IS NULL"
                "  AND CAST(json_extract(data, '$.nudge.count') AS INTEGER) > 0) AS m"
                " JOIN threads t ON t.id = m.thread WHERE m.n <= ? ORDER BY m.seq",
                (skip, int(limit_per_session)),
            ):
                session = r["session"]
                if category_of is not None:
                    if session not in seen:
                        try:
                            seen[session] = category_of(session)
                        except Exception:  # noqa: BLE001 -- unknown is waited on
                            seen[session] = None
                    if seen[session] in ended_categories:
                        continue
                data = json.loads(r["data"] or "{}")
                nudge = data.get("nudge") or {}
                out.setdefault(r["session"], []).append({
                    "thread": r["thread"], "seq": r["seq"], "title": r["title"],
                    "count": int(nudge.get("count") or 0),
                    "at": nudge.get("last_at"), "excerpt": _reply_excerpt(r["body"], None, None),
                })
        return out

    def answer(self, actor: str, tid: str, seq: int, *, decision=None, text=None,
               gate_result: Optional[dict] = None) -> dict:
        """Record ``actor``'s answer to the agent's ask ``seq`` of thread
        ``tid``: only the user answers (the asking session waits, as in the
        operator conversation). ``decision`` is 'approve'/'deny' for an
        'approve' ask and one of the ask's choices for a 'choice' ask; a
        'text' ask takes the answer as its note. Answering again with the
        same decision and note is idempotent -- compared without the ``at``
        stamp, the way the operator conversation's answer works
        (daemon/operators_v2.py) -- and only a different answer is a
        conflict.

        An ask that carries a run gate (``data["gate"]``, claunch-1kd6q) also
        records the run's receipt under ``gate["result"]``: the answer was
        applied to the run before this call, and the entry says what the run
        did with it."""
        if actor != USER:
            raise Forbidden("only the user answers an ask; the asking session waits for them")
        with self._write() as db:
            row = self._row(db, tid)
            self._may(row, actor)
            r = db.execute("SELECT * FROM messages WHERE seq = ? AND thread = ?", (int(seq), tid)).fetchone()
            if r is None or r["kind"] != "ask" or r["author"] != AGENT:
                raise NotFound(f"thread {tid} has no ask {seq}")
            data = json.loads(r["data"] or "{}")
            if data.get("withdrawal"):
                raise Conflict("ask withdrawn")
            ask_type = data.get("type", "text")
            if ask_type == "approve":
                if decision not in ("approve", "deny"):
                    raise ThreadError("decision must be 'approve' or 'deny'")
                note = _text(text, "text", MAX_BODY, required=False)
            elif ask_type == "choice":
                if decision not in (data.get("choices") or []):
                    raise ThreadError("decision must be one of the ask's choices")
                note = _text(text, "text", MAX_BODY, required=False)
            else:
                decision = None
                note = _text(text, "answer", MAX_BODY)
            answer = {"decision": decision, "text": note or None, "at": _now()}
            if (data.get("answer") or {}).get("at"):
                old = {k: data["answer"].get(k) for k in ("decision", "text")}
                if old != {"decision": decision, "text": note or None}:
                    raise Conflict("ask already answered")
                return _message(r)
            data["answer"] = answer
            if gate_result is not None and isinstance(data.get("gate"), dict):
                data["gate"] = {**data["gate"], "result": gate_result}
            db.execute("UPDATE messages SET data = ? WHERE seq = ?", (_data(data), int(seq)))
            db.execute("UPDATE threads SET updated_at = ? WHERE id = ?", (_now(), tid))
            return _message(db.execute("SELECT * FROM messages WHERE seq = ?", (int(seq),)).fetchone())

    def withdraw(self, actor: str, tid: str, seq: int, *, kind: str = "cancel", text=None) -> dict:
        """Call off the agent's ask ``seq`` of thread ``tid`` without answering
        it, and only an ask still waiting: an answered ask is a record the
        session acted on, so withdrawing it is a conflict, not a rewrite.

        Two hands may withdraw (claunch-8aw16.14): the user, who would have
        answered it, and the session that asked it -- the thread's owner --
        once the question stopped mattering (it got its answer elsewhere, the
        work was reassigned). Any other session is refused, guests included.

        ``kind`` is one of :data:`WITHDRAW_KINDS`. ``cancel`` drops the
        question; ``rediscuss`` drops it and tells the asking session to
        rework it with the user, which takes the note saying why (the QA
        pane's fixed rediscuss choice, qa/store.py). The asking session only
        cancels, and always says why: the note is what the user reads in
        place of the question. The record lives under ``data["withdrawal"]``
        beside the absent ``answer`` -- ``by`` names which hand it was
        (``user`` or ``agent``) -- so every reader that asks "is this ask
        still waiting" keeps one answer.

        Agreeing on the same kind again is idempotent; a different kind is a
        conflict. A gate entry cannot be withdrawn: the question is the run's,
        and calling it off here would leave the run waiting with no card to
        answer it on."""
        if kind not in WITHDRAW_KINDS:
            raise ThreadError("kind is one of " + ", ".join(WITHDRAW_KINDS))
        by = USER if actor == USER else AGENT
        if by == AGENT and kind != "cancel":
            raise ThreadError("the asking session only cancels its ask; rediscuss is the user's")
        note = _text(text, "text", MAX_BODY, required=(kind == "rediscuss" or by == AGENT))
        with self._write() as db:
            row = self._row(db, tid)
            if by == AGENT and row["session"] != actor:
                raise Forbidden(f"thread {row['id']} belongs to session {row['session']}; only it "
                                "(or the user) withdraws its asks")
            self._may(row, actor)
            r = db.execute("SELECT * FROM messages WHERE seq = ? AND thread = ?", (int(seq), tid)).fetchone()
            if r is None or r["kind"] != "ask" or r["author"] != AGENT:
                raise NotFound(f"thread {tid} has no ask {seq}")
            data = json.loads(r["data"] or "{}")
            if isinstance(data.get("gate"), dict):
                raise ThreadError(
                    "this ask is a run gate: answer it here or in the run panel; it is not the thread's to call off")
            if (data.get("answer") or {}).get("at"):
                raise Conflict("ask already answered")
            old = data.get("withdrawal")
            if old:
                if old.get("kind") != kind:
                    raise Conflict("ask already withdrawn")
                return _message(r)
            data["withdrawal"] = {"kind": kind, "text": note or None, "at": _now(), "by": by}
            db.execute("UPDATE messages SET data = ? WHERE seq = ?", (_data(data), int(seq)))
            db.execute("UPDATE threads SET updated_at = ? WHERE id = ?", (_now(), tid))
            return _message(db.execute("SELECT * FROM messages WHERE seq = ?", (int(seq),)).fetchone())

    def scan(self, owner: str, *, kinds=None, author: Optional[str] = None, after: int = 0,
             thread: Optional[str] = None, newest: bool = False, limit: Optional[int] = None) -> list[dict]:
        """``owner``'s messages across its threads (or in ``thread``), in seq
        order (``newest`` first when asked), filtered by ``kinds``, ``author``
        and a seq floor."""
        sql, args = "SELECT * FROM messages WHERE session = ? AND seq > ?", [owner, int(after or 0)]
        if thread:
            sql += " AND thread = ?"
            args.append(str(thread))
        if kinds:
            sql += " AND kind IN (%s)" % ",".join("?" * len(kinds))
            args.extend(kinds)
        if author:
            sql += " AND author = ?"
            args.append(author)
        sql += " ORDER BY seq" + (" DESC" if newest else "")
        if limit:
            sql += " LIMIT ?"
            args.append(int(limit))
        with self._connect() as db:
            return [_message(r) for r in db.execute(sql, args)]

    def counts(self, owner: str) -> dict:
        """Messages per thread of ``owner``: ``{thread id: n}``."""
        with self._connect() as db:
            return {r["thread"]: int(r["n"]) for r in db.execute(
                "SELECT thread, COUNT(*) AS n FROM messages WHERE session = ? GROUP BY thread", (owner,))}

    def drop_guest(self, session: str) -> list[dict]:
        """Remove ``session`` from every thread it is a guest in (it ended,
        claunch-tee5g); returns the threads it left, each with ``guest`` set
        to ``session``. Its messages stay in those threads.

        Each thread gets a ``system`` message saying the guest is gone
        (claunch-p9wes.1) -- written where a reader of the conversation sees
        it, and kept from reopening a closed thread. The owner's notification
        is the route's (daemon/threads_api.py)."""
        session = str(session or "")
        left = []
        with self._write() as db:
            rows = db.execute(
                "SELECT t.* FROM guests g JOIN threads t ON t.id = g.thread WHERE g.session = ?"
                " ORDER BY t.status = 'closed', t.id", (session,)).fetchall()
            for row in rows:
                self._append(db, row, session,
                             f"Guest session {session} ended and is no longer in this thread. "
                             "Its messages stay above.",
                             kind="system", author=SYSTEM, reopen=False)
                db.execute("DELETE FROM guests WHERE thread = ? AND session = ?", (row["id"], session))
                left.append({**self._view(db, row), "guest": session})
        return left

    def guest_paused(self, session: str, body_for: Callable[[dict], str],
                     *, pause: Optional[dict] = None) -> list[dict]:
        """Say ``session`` was paused, in every thread it is a guest in, and
        keep its seats (claunch-nfj9a).

        A pause is not the ending :meth:`drop_guest` records: the session is
        filed ``paused_at`` and comes back with ``--resume``, so its guest
        rows stay and the thread is told what happened instead. Each message
        is a **silent** one -- ``author=system``, ``kind=system``, and
        ``data[SILENT]`` true -- which is a record for a reader, not a push:
        no delivery path types it into a terminal and the rail's notice cards
        do not read it (see :data:`SILENT`). ``body_for(thread)`` builds each
        message, so the daemon can name the stop the way only it can (the
        fault's reset, the actor that paused it).

        ``pause`` identifies the stop -- today ``{"session", "at"}`` with the
        session's ``paused_at`` -- and is stored on the message so a second
        call for the same stop (the exit hook running twice, a daemon restart
        offering the paused record again) adds nothing: one message per stop
        per thread. Returns the threads it wrote in, each with ``guest`` set
        to ``session``, the same shape :meth:`drop_guest` returns.

        A thread whose guest row is gone is not written to: this is about a
        seat that is kept, and a session that already left has none."""
        session = str(session or "")
        stamp = dict(pause or {})
        wrote = []
        with self._write() as db:
            rows = db.execute(
                "SELECT t.* FROM guests g JOIN threads t ON t.id = g.thread WHERE g.session = ?"
                " ORDER BY t.status = 'closed', t.id", (session,)).fetchall()
            for row in rows:
                if stamp and self._paused_notice(db, row["id"], session, stamp):
                    continue
                data = {SILENT: True}
                if stamp:
                    data["pause"] = stamp
                self._append(db, row, session, body_for(self._view(db, row)),
                             kind="system", author=SYSTEM, data=json.dumps(data, ensure_ascii=False),
                             guest=session, reopen=False)
                wrote.append({**self._view(db, row), "guest": session})
        return wrote

    @staticmethod
    def _paused_notice(db, tid: str, session: str, stamp: dict) -> bool:
        """Whether ``tid`` already holds the notice for ``stamp``'s pause.

        Read from the stored messages, not from memory, so a daemon restart
        (which empties whatever the hooks kept) does not write it twice."""
        for r in db.execute(
            "SELECT data FROM messages WHERE thread = ? AND guest = ? AND author = 'system'"
            " AND data IS NOT NULL AND json_extract(data, '$.silent') = 1", (tid, session),
        ).fetchall():
            try:
                seen = json.loads(r["data"] or "{}").get("pause") or {}
            except ValueError:
                continue
            if all(seen.get(k) == v for k, v in stamp.items()):
                return True
        return False

    def delete_thread(self, tid: str) -> None:
        """Remove one thread with its messages and guests.

        The rollback of a forked thread whose fork was then refused
        (claunch-uaxp8): the thread is written before the copy exists, so a
        refused copy has to take it away again. It removes exactly the thread
        named -- not everything one session owns -- because a second fork
        racing for the same name may have written another one there.
        Raises :class:`NotFound` when it is already gone."""
        with self._write() as db:
            self._row(db, tid)
            db.execute("DELETE FROM messages WHERE thread = ?", (tid,))
            db.execute("DELETE FROM guests WHERE thread = ?", (tid,))
            db.execute("DELETE FROM thread_favorites WHERE thread = ?", (tid,))
            db.execute("DELETE FROM threads WHERE id = ?", (tid,))

    def delete_owner(self, owner: str) -> int:
        """Remove every thread and message of ``owner`` (an operator that was
        deleted); returns how many threads went."""
        with self._write() as db:
            db.execute("DELETE FROM messages WHERE session = ?", (owner,))
            db.execute("DELETE FROM guests WHERE thread IN (SELECT id FROM threads WHERE session = ?)", (owner,))
            db.execute("DELETE FROM thread_favorites WHERE thread IN (SELECT id FROM threads WHERE session = ?)",
                       (owner,))
            return db.execute("DELETE FROM threads WHERE session = ?", (owner,)).rowcount
