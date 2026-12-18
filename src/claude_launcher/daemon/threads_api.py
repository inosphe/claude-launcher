"""Session thread routes (claunch-doj98): sub-topic conversations between the
user and a session, held in the session's threads pane.

  GET  /api/threads?session=<name>[&closed=0]    one session's threads (with
                                                 the session's live ``hold``)
  GET  /api/threads/rail                         per session: open, agent_seq, replies
  GET  /api/threads/forkable?session=<name>      can a thread be started in a fork? {ok, why}
  POST /api/threads                              open    {session | to, title?, text?, qa?, from?, fork?, fork_owner?, muted?}
  GET  /api/threads/{id}[?after=&before=&limit=&reader=&unread=&context=&tail=] the thread and its messages
  POST /api/threads/{id}/messages                post    {session?, text, ask_qa?}
  POST /api/threads/{id}/asks                    ask     {session, text, type?, choices? | gate, cwd?, scope?} (thread_ask)
  POST /api/threads/{id}/asks/{seq}/answer       answer  {decision?, text?} — the user answers
  POST /api/threads/{id}/asks/{seq}/withdraw     withdraw {kind?, text?, session?} — the user calls it off (thread_ask 취소/재논의), or the asking session cancels it with a reason
  POST /api/threads/{id}/close                   close   {session?}
  POST /api/threads/{id}/reopen                  reopen  {session?}
  POST /api/threads/{id}/title                   rename  {session?, title}
  POST /api/threads/{id}/topic                   topic   {session?, summary} — what the thread is about now (claunch-f9q9z)
  POST /api/threads/{id}/topic-refresh           refresh {} — the person asks the session to rewrite that summary (claunch-f9q9z.1)
  POST /api/threads/{id}/mute                    mute    {session?} — no notice cards for the person (claunch-1a6ol)
  POST /api/threads/{id}/unmute                  unmute  {session?}
  POST /api/threads/{id}/favorite                favorite {} — the person's mark; a session is refused (claunch-8aw16.12)
  POST /api/threads/{id}/unfavorite              unfavorite {}
  POST /api/threads/{id}/guests                  invite  {session?, guest}
  POST /api/threads/{id}/guests/{guest}/remove   uninvite (or leave) {session?}
  POST /api/threads/{id}/guests/{guest}/brief    rewrite a guest's role {brief?, preset?, session?}
  GET  /api/threads/guest-presets                the built-in guest role presets
  POST /api/threads/images                       stage one image (raw body)
  GET  /api/threads/{id}/images/{name}           an image a message carries
  GET  /api/threads/{id}/files/{fid}/{name}      a file a message carries

Files (claunch-5gpcf). A message may also carry files of any kind (a
profiling capture): each is staged with ``POST /api/uploads`` and the post
names the ids in ``files``. They are kept in ``<daemon dir>/thread-files``
for 30 days (daemon/uploads.py); every message returns its ``files`` with
each one's ``path``, or ``expired: true`` once it is gone, and the block
typed into the session lists them as ``[claunch attachment]`` lines.

Images (claunch-shl2r). The user may attach images to a message: each is
staged first (``POST /api/threads/images``, the opening-image upload) and
the post names the staged ids in ``images``; a message may then have no
text. The files are kept for the thread's record (daemon/thread_images.py)
and every message returns its ``images`` with each file's ``path``. The
block typed into the session lists those paths; on a live session whose
harness takes images, the images are first pasted into its composer the
way the session line's image paste does, so the message arrives with them.
The agent attaches images the same way (claunch-euaz6): thread_reply /
thread_open stage each file it names through the same upload and post the
ids, and the pane shows them on the agent's message; nothing is typed into
the session for its own message.

A blank title opens the thread under the session's next default name
(``Thread #N``); without ``text`` the thread starts empty and nothing is
typed into the session until the first message.

Who is calling follows sim_api: the ``X-Claunch-Actor`` header is the
canonical declaration, then ``X-Claunch-Session`` (what a session's MCP
transport sends, and what an agent's direct-HTTP fallback sends when it has
lost MCP), then a body naming ``session`` (the thread_* MCP tools send
``$CLAUNCH_SESSION``). A body without any of them is the user (the
dashboard), who names the session a new thread belongs to with ``to``. A
bearer MESSAGE that declares nothing is refused with 400 rather than
recorded as the person (claunch-lgpaw): that is how an agent's header-less
fallback used to be stored as ``author=user``. The other write routes keep
the person's fallback -- the person's own shell sends no declaration by
design. A read with ``reader=<session>`` moves that session's read position
when it owns the thread.

A message the user writes is typed into the owning session as a
``[claunch thread <id>]`` block carrying the thread's title and the message,
so the agent can answer into the right thread without a read; a held session
is woken for it. An exited session has no terminal to type into: the block
is queued durably (daemon/thread_notices.py) and typed in when the session
is launched again — a person's respawn or the daemon's restore — so a
message written while the session was gone still reaches it (claunch-sgxfh).
``delivered`` says the message was accepted for that
session, not that it is in the terminal yet: when something at the session
end is holding it back, ``hold`` names it (claunch-a41i5), so the pane can say
why nothing appeared instead of looking like a lost message.

QA links (claunch-78dpm, daemon/talk_links.py). A thread may be opened about
one of the session's QA questions (``qa`` on open); the question must exist
and be the same session's. Every thread this module returns carries
``links``: the question it is about and the questions filed out of it. A
user message about a question repeats the question in the delivered block,
and a post with ``ask_qa: true`` asks the agent to file what the thread
settled as a QA question linked back to it (qa_ask ``thread=``).
Opened without ``qa``, a thread whose title (or first message) names
exactly one of the session's question ids is linked to that question, and a
user message naming other questions of the session lists them in its
delivered block (claunch-236ei, talk_links.subject_in / mentioned).

Started from a message (claunch-vkkmp.1.1.1). ``from: {thread, message}`` on
open says the new thread was started from a message of another thread. The
route checks that the named thread holds that message id and refuses one
that does not, then stores a copy of what the message said -- its author
(and the session, when the author is an agent or a guest), its time and its
first line -- on the new thread. The copy is what the close and the
all-threads page draw above the conversation, so the box reads the same on
both screens and stays after the source thread is closed; it is the
thread's field, so a thread opened with no first message still shows it.
``from`` is not exclusive with ``qa`` or ``fork``: those say what the
thread is about and who owns it, ``from`` says where it came from.

Guests (claunch-p9wes). The user or the owner may invite another session
into a thread as a guest; the guest is told with a block that names its
role. The role is the guest's brief (claunch-c6uni, threads/guest_brief.py):
a preset (reviewer and advisor, investigator, collaborator) or words the
inviter wrote, given on the invite and rewritable later with
``POST .../guests/{guest}/brief`` -- the guest is typed the new brief in full
when it changes, and the owner is told when the user changed it. No brief is
the reviewer and advisor role every guest had before: it reads the thread
and writes advice in it, and does not do the thread's work or use the QA
tools for it. Whatever the brief, a guest cannot close, rename or invite
into the thread, or ask the user through it. The owner's own replies are not typed into the guests -- they read them with
thread_read -- so two agents never answer each other in a loop. The guest's
session lists the thread apart from its own (``guest_threads`` of the list
route).

Mentions (claunch-p9wes.1.1). A message body may name who it is for:
``@all`` names every participant of the thread (its owner and its guests),
``@<session>`` names one. With no mention at all the message is typed into
the owner alone -- a thread with guests then behaves like one without them,
and the guests read it later with thread_read. With one or more mentions it
is typed only into the sessions named, the owner included only when it is
named; the author never receives its own message, and a name that is not a
participant of the thread is reported back as ``unknown_mentions`` instead
of delivered (daemon/threads_api.session_mentions, threads/store.py
``parse_mentions``). ``@user`` (claunch-ikcvw) names the person reading the
thread and no session: a guest writes it to answer the user alone, and a
message carrying only ``@user`` is typed into nobody, the owner included.
``@<session>@<daemon>`` names a session of another daemon (claunch-zh0l8);
it counts as a mention only when it is a guest of the thread or names a
daemon this one knows on a mesh, so an e-mail address like
``@bob@example.com`` is no mention at all (claunch-e3j7m).

Fork mode (claunch-uaxp8). ``fork: true`` on open starts the thread in a
COPY of the session's conversation: the daemon quick-forks the session
(:func:`daemon.api.stage_quick_fork`) and the copy owns the thread, with the
original session seated as its guest in the same store write. The fork's
name is the usual ``<origin>-qf<n>`` and the fork's opening task names the
thread, so the copy knows why it exists. The first message is typed into the
copy, not the origin. A fork is the user's press only -- an agent opening a
thread for itself has ``deep_think`` -- and it refuses a ``qa`` link: the
question belongs to the origin and the thread will belong to the copy. The
pane redirects to the copy, which is where the conversation now lives; its
checkbox is drawn from ``GET /api/threads/forkable``.

Which side owns a forked thread is the user's pick (claunch-x0q1f),
``fork_owner`` on the open: ``"copy"`` (the default, the behaviour above) or
``"origin"`` -- the origin keeps the thread and does the work, and the copy
is seated as its guest to investigate and review in the same context. Then
the first message is typed into the origin (with a line naming the copy),
the copy's opening task is the guest's brief (read the thread, advise, do
not do the work), and the pane stays where it is. ``fork.owner`` in the
answer says which it was.

Asks (claunch-etw0s). The agent's ``thread_ask`` MCP tool posts a simple
question into one of its threads -- kind 'ask', type 'approve' | 'choice' |
'text', mirroring the operator conversation's ask (daemon/operators_v2.py).
The user answers in the threads pane (``POST .../asks/{seq}/answer``); the
answer is recorded on the entry (``data.answer = {decision, text, at}``)
and typed into the owning session as one block, the way a QA answer
arrives. Only the user answers; the asking session waits, and the pane
shows an unanswered ask as 답변 대기. A session may hold at most
store.MAX_OPEN_ASKS unanswered asks. Simpler than the QA tools on purpose:
no QA pane record, no revisions -- one question, one answer, kept in the
thread.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections import deque
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from aiohttp import web

from .. import thread_cards, thread_cards_gds6stop
from ..threads import guest_brief
from ..threads import store as thread_store
from . import (actors, paths, shadow_threads, shared_reads, talk_links, thread_gates,
               thread_images, thread_notices, uploads)

log = logging.getLogger(__name__)

PREFIX = "[claunch thread"

#: The agent's ask text is short -- the operator conversation's cap
#: (daemon/operators_v2.py).
ASK_TEXT_MAX = 4000
ASK_CHOICE_MAX = 300
ASK_CHOICES_MIN = 2
ASK_CHOICES_MAX = 10

#: An invite's first request (claunch-8aw16.13) is one box of the invite form:
#: the role brief's cap keeps it one message the guest can take in at once, and
#: it is checked before the guest is seated so a refused text seats nobody.
FIRST_REQUEST_MAX = 4000

#: Background flushes of notices queued for an ended session (see
#: :func:`flush_notices`); held so none is collected mid-flight.
_flush_tasks: set = set()

#: The labels of the last :data:`HOP_LOG` event-loop hops the thread routes
#: took, oldest first (claunch-jh22y). A thread read's cost on the daemon that
#: measured it (loadavg 41, loop thread 89%) was the number of hops it took off
#: the event loop -- 0.4-0.6 s each -- not the cost of its queries (0.09 ms).
#: So the hop count is what a test pins and what a later measurement reads:
#: ``HOPS.clear()`` before a request, ``list(HOPS)`` after. Always on (a
#: debugging switch would make the measured number and the shipped number
#: differ), bounded, because a daemon serves requests for days.
HOP_LOG = 256
HOPS: "deque[str]" = deque(maxlen=HOP_LOG)


async def hop(label: str, fn, *args, **kw):
    """``fn(*args)`` on a worker thread, recorded in :data:`HOPS` under
    ``label``.

    Every event-loop hop on the thread paths goes through here so the count is
    one number attributed to one label (claunch-jh22y). Nothing else about
    ``asyncio.to_thread`` changes: it is the same call, the same executor.
    """
    HOPS.append(label)
    return await asyncio.to_thread(fn, *args, **kw)


#: Seconds a second press of the pane's topic-refresh button types nothing
#: (claunch-f9q9z.1): the first request is still fresh, and the owner reads
#: every block typed into it.
TOPIC_REFRESH_COOLDOWN = 60


def notice_id(thread: dict, message: Optional[dict], kind: str = "m") -> str:
    """The id a queued notice is recorded under for one thread message.

    Derived from the store's own message seq, so a post that is queued
    twice is one notice (daemon/thread_notices.py).
    """
    seq = (message or {}).get("seq")
    return f"{thread['id']}:{kind}{seq}" if seq else ""


def _quote(text: str) -> str:
    return "\n".join("  > " + line for line in (text or "").splitlines()) or "  > (empty)"


def block_head(thread: dict, message: Optional[dict], head: str) -> str:
    """The first line of a ``[claunch thread ...]`` block: the thread, the id
    of the message it carries, and what happened (claunch-vkkmp). The id is
    what a reply names -- ``thread_reply(..., reply_to="m-xxxxxxxx")``."""
    mid = (message or {}).get("id")
    return (f"{PREFIX} {thread['id']} \"{thread['title']}\"]"
            + (f" (message {mid})" if mid else "") + f" {head}")


def _reply_lines(message: dict, who: str = "") -> list[str]:
    """The line naming the message this one answers (claunch-vkkmp): the id
    a reader can follow with thread_read, plus what it said when the route
    resolved it (``reply_to_message``, attached in :func:`call`)."""
    mid = (message or {}).get("reply_to")
    if not mid:
        return []
    origin = message.get("reply_to_message") or {}
    if not origin:
        return [f"  (a reply to message {mid})"]
    author = {"user": "the user", "agent": "the session"}.get(origin.get("author"), origin.get("guest") or "")
    lines = [ln.strip() for ln in (origin.get("body") or "").splitlines() if ln.strip()]
    said = lines[0][:160] if lines else ""
    line = f"  (a reply to message {mid}"
    if author:
        line += f" -- {author}"
    if said:
        line += f': "{said}"'
    return [line + ")"]


def quote_record(thread: dict, message: dict) -> dict:
    """What a new thread keeps of the message it was started from
    (claunch-vkkmp.1.1.1): the source it names, who wrote it, when, and the
    first line as it read at that moment. The copy is what the two screens
    draw, so the box survives the source thread being closed or renamed.

    An ask's message carries its question and options as data, not as body
    text alone (``thread_ask``, and a run gate whose whole question comes
    from the run): the quoted box names the kind first (claunch-xo3bu) so a
    thread started from a question says it was a question, and a bodyless
    one still shows what was asked."""
    lines = [ln.strip() for ln in (message.get("body") or "").splitlines() if ln.strip()]
    who = (message.get("session") or "") if message.get("author") in ("agent", "guest") else ""
    text = lines[0][:240] if lines else ""
    if message.get("kind") == "ask":
        ask = (message.get("data") or {}).get("type") or "text"
        label = {"approve": "승인 요청", "choice": "선택"}.get(ask, "질문")
        text = f"[{label}] {text}" if text else f"[{label}] (본문 없음)"
    return {"thread": thread.get("id") or message.get("thread") or "",
            "id": message.get("id") or "",
            "author": message.get("author") or "",
            "who": who,
            "at": message.get("at") or "",
            "text": text[:240]}


def _from_lines(thread: dict) -> list[str]:
    """The line naming the message this thread was STARTED from
    (claunch-vkkmp.1.1.1): the id a session can read with thread_read, the
    thread it lives in, and what it said -- so the new thread's reader knows
    what the user was quoting without being asked for it."""
    q = (thread or {}).get("quote") or {}
    if not q.get("id"):
        return []
    said = (q.get("text") or "").strip()
    line = f"The user started this thread from message {q['id']}"
    if q.get("thread"):
        line += f" of thread {q['thread']}"
    if q.get("who"):
        line += f" ({q['who']})"
    if said:
        line += f': "{said}"'
    return [line + ". thread_read that thread if the earlier conversation matters."]


def _ask_text(value) -> str:
    """The ask's question: nonempty, capped like the operator's."""
    if not isinstance(value, str) or not value.strip():
        raise thread_store.ThreadError("text is required")
    value = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(value) > ASK_TEXT_MAX:
        raise thread_store.ThreadError(f"text is longer than {ASK_TEXT_MAX} characters")
    return value


def _ask_kind(body: dict):
    """(type, choices): 'choice' takes 2..10 nonempty choices of at most
    ASK_CHOICE_MAX characters; the other types take none."""
    kind = body.get("type") or "approve"
    if kind not in thread_store.ASK_TYPES:
        raise thread_store.ThreadError("type is one of " + ", ".join(thread_store.ASK_TYPES))
    choices = body.get("choices") or []
    if kind == "choice":
        if (not isinstance(choices, list) or not ASK_CHOICES_MIN <= len(choices) <= ASK_CHOICES_MAX
                or any(not isinstance(c, str) or not c.strip() or len(c) > ASK_CHOICE_MAX for c in choices)):
            raise thread_store.ThreadError(
                f"a choice ask needs {ASK_CHOICES_MIN}..{ASK_CHOICES_MAX} nonempty choices, "
                f"each at most {ASK_CHOICE_MAX} characters")
    elif choices:
        raise thread_store.ThreadError("choices belong to a choice ask")
    return kind, choices


def _gate_answer_check(data: dict, decision, text) -> None:
    """The answer contract of a gate entry, checked before the run is touched.

    The store checks the same contract when it records the answer, but by then
    the run has already moved -- a press with a decision the entry cannot hold
    must be refused before it counts."""
    kind = data.get("type") or "text"
    if kind == "approve":
        if decision not in ("approve", "deny"):
            raise thread_store.ThreadError("decision must be 'approve' or 'deny'")
    elif kind == "choice":
        if decision not in (data.get("choices") or []):
            raise thread_store.ThreadError("decision must be one of the ask's choices")
    elif not (isinstance(text, str) and text.strip()):
        raise thread_store.ThreadError("answer is required")
    # A gate option that declares ``input: required`` (claunch-9wghc) takes
    # the card's note as the run's reason; the run would refuse it without
    # one, so the press is refused here with the option's own label.
    gate = data.get("gate") if isinstance(data.get("gate"), dict) else None
    for o in (gate or {}).get("options") or []:
        if o.get("name") == decision and o.get("input") == "required" \
                and not (isinstance(text, str) and text.strip()):
            raise thread_store.ThreadError(
                f"'{decision}' needs text in the note box: "
                f"{o.get('input_label') or 'the reason this option reads'}")


def _subject_line(thread: dict) -> list[str]:
    for link in thread.get("links") or []:
        if link["rel"] == "subject":
            if link["status"] == "deleted":
                return [f"This thread is about your QA question {link['id']} (since deleted)."]
            return [f"This thread is about your QA question {link['id']} ({link['status']}): \"{link['title']}\". "
                    "If the discussion changes the question, qa_update it; if it settles it, say so here."]
    return []


def _mention_lines(mentions: list[dict]) -> list[str]:
    return [f"The user's message names your QA question {q['id']} ({q['status']}): \"{q['title']}\"."
            for q in mentions]


def _file_lines(message: dict, who: str = "The user") -> list[str]:
    files = [f for f in message.get("files") or [] if f.get("path")]
    if not files:
        return []
    return [f"{who} attached {len(files)} file(s) to this message; each line ends with its path "
            "on this machine (read it from there):",
            *(uploads.line(f["name"], f["bytes"], f["path"]) for f in files)]


def _image_lines(message: dict, who: str = "The user") -> list[str]:
    images = message.get("images") or []
    if not images:
        return []
    return [f"{who} attached {len(images)} image(s) to this message (the files are on this machine; "
            "open them to see what is meant):",
            *(f"  - {img['path']}" for img in images)]


def _owner_image_lines(text: str, images) -> list[str]:
    """The lines of a block that name this machine's image paths
    (:func:`_image_lines`): each path line, and the line above the first one
    that says the images were attached. A remote guest's daemon drops them
    and names its own copies instead (claunch-kkcy8)."""
    wanted = {f"  - {img['path']}" for img in images or [] if isinstance(img, dict) and img.get("path")}
    if not wanted:
        return []
    lines = (text or "").split("\n")
    out: list[str] = []
    for i, line in enumerate(lines):
        if line in wanted:
            if not out and i > 0 and "image(s) to this message" in lines[i - 1]:
                out.append(lines[i - 1])
            out.append(line)
    return out


def user_wrote_text(thread: dict, message: dict, *, opened: bool = False, reopened: bool = False,
                    ask_qa: bool = False, mentions: Optional[list[dict]] = None,
                    note: str = "") -> str:
    tid = thread["id"]
    if opened:
        head = "The user opened a new thread with you:"
    elif reopened:
        head = "The user reopened this thread and wrote:"
    else:
        head = "The user wrote in this thread:"
    lines = [block_head(thread, message, head)]
    # A resend after a revert says so up front: the earlier copy the session
    # may hold is not to be acted on (claunch-tpbqz).
    if note:
        lines.append(note)
    lines += [_body_lines(message), *_reply_lines(message), *_from_lines(thread),
              *_image_lines(message), *_file_lines(message), *_subject_line(thread),
              *_mention_lines(mentions or [])]
    if ask_qa:
        lines.append(
            "The user asks you to turn this thread into a QA question: file the decision it needs from them "
            f"with qa_ask(..., thread=\"{tid}\") so the question links back here, then reply in the thread "
            "with the question id. If there is nothing to decide, reply in the thread saying why.")
    lines.append(
        f"Answer in the thread, not the terminal: thread_reply(thread_id=\"{tid}\", text=...), "
        "the text in markdown (the pane renders it). "
        f"To answer this message specifically, pass reply_to=\"{_mid_of(message)}\" -- it is quoted, and a "
        "reply that names no session goes to this message's author. "
        f"thread_read(thread_id=\"{tid}\") has the whole conversation; thread_list shows all your threads. "
        "Keep this sub-topic's discussion in this thread.")
    return "\n".join(lines)


def _mid_of(message: Optional[dict]) -> str:
    """A message's referenceable id ("" when the route has none to name)."""
    return str((message or {}).get("id") or "")


def _body_lines(message: dict) -> str:
    if message["body"] or not (message.get("images") or message.get("files")):
        return _quote(message["body"])
    return "  > (images only)" if not message.get("files") else "  > (attachments only)"


#: Who owns a thread opened in fork mode (claunch-x0q1f): the copy, with the
#: origin as its guest (the default, claunch-uaxp8), or the origin, with the
#: copy as its guest.
FORK_OWNER_COPY = "copy"
FORK_OWNER_ORIGIN = "origin"
FORK_OWNERS = (FORK_OWNER_COPY, FORK_OWNER_ORIGIN)


def fork_task(tid: str, origin: str, copy_owns: bool) -> str:
    """The quick-fork's opening task for a thread opened in fork mode: which
    seat of thread ``tid`` the copy holds (claunch-uaxp8, claunch-x0q1f)."""
    if copy_owns:
        return (
            f"You own thread {tid}: it was opened in fork mode, so this session is a copy of "
            f"{origin}'s conversation made for it. The user's messages arrive as "
            f"'[claunch thread {tid}]' blocks -- answer them with thread_reply. "
            f"{origin} is a guest in this thread."
        )
    return (
        f"You are a guest in thread {tid}, which {origin} owns: it was opened in fork mode with the "
        f"origin keeping the thread, so this session is a copy of {origin}'s conversation made to "
        f"investigate and review it with the same context. Read it now with thread_read(thread_id=\"{tid}\") "
        f"and answer with thread_reply(thread_id=\"{tid}\", text=...), naming @{origin} (or @user when the "
        f"answer is for the user alone). Messages that name nobody are typed into {origin} only: "
        f"thread_list's guest_threads row says when there is something new to read. "
        + _guest_role(tid, origin)
    )


def fork_origin_note(copy: str) -> str:
    """The line the origin's opening block carries when it keeps a forked
    thread and the copy sits in it as a guest (claunch-x0q1f)."""
    return (f"This thread was opened in fork mode with you keeping it: {copy}, a copy of your conversation, "
            f"sits in it as a guest to investigate and review. The work stays yours; name @{copy} to ask it "
            "something.")


def _guest_role(tid: str, owner: str, brief: str = "") -> str:
    """The role paragraph every block typed into a guest carries: its brief
    (claunch-c6uni, threads/guest_brief.py), or the reviewer and advisor
    role when it has none, after the two tools it works the thread with."""
    return (f"Read the conversation with thread_read(thread_id=\"{tid}\") and write with "
            f"thread_reply(thread_id=\"{tid}\", text=...). " + guest_brief.render(brief, owner))


def guest_brief_of(thread: dict, guest: str) -> str:
    """Guest ``guest``'s brief as the thread record carries it ("" for the
    default role, or when the record names no such guest)."""
    for g in (thread or {}).get("guests") or []:
        if isinstance(g, dict) and g.get("session") == guest:
            return str(g.get("brief") or "")
    return ""


def _guest_role_name(thread: dict, guest: str) -> str:
    for g in (thread or {}).get("guests") or []:
        if isinstance(g, dict) and g.get("session") == guest:
            return guest_brief.role_name(g.get("preset"), g.get("brief"))
    return guest_brief.role_name(None, "")


def _named_line() -> str:
    """Why a guest that reads none of the thread's traffic by default got
    this one: the message named it (claunch-p9wes.1.1)."""
    return ("This message names you with an @-mention (or @all), so it is typed in here. Messages that name "
            "nobody stay in the thread: read them with thread_read, and thread_list's guest_threads row says "
            "how many you have not read.")


#: How many skipped messages one delivery carries ahead of itself
#: (claunch-lzqdw; the user's "at most about 10"). What is older than that
#: is not pasted -- it would be paid for in the receiving agent's context on
#: every later delivery -- and one line tells the reader to fetch the rest.
#: A configuration could hold this later; the user gave a number and one
#: number is what this build honours.
CARRY_MAX = 10

#: How many replies deep reply-all keeps widening an audience (claunch-lzqdw).
#: Past this the reply is typed only into the names it carries: two agents
#: answering each other must not wake each other forever (the loop
#: claunch-p9wes.1.1 kept out by never typing a guest's reply into a guest).
REPLY_WIDEN_DEPTH = 3


def carried_text(thread: dict, carried: list[dict], more: int) -> str:
    """The messages ``reader`` was not typed, ahead of the one being typed now
    (claunch-lzqdw). Carried so a mention-routed thread does not leave holes:
    a message that named one guest skipped the other, and without this the
    other reads the thread only if it thinks to.

    Each carried message is quoted with its id, who wrote it and when, so the
    reader can answer it, quote it, or fetch the thread around it. They are
    marked as earlier messages, not as the delivery that woke the session --
    the block's head line keeps naming the one message this delivery is
    about."""
    if not carried:
        return ""
    lines = [f"(Earlier in this thread, typed to you now because the messages below named other sessions: "
             f"{len(carried)} message(s) you were not sent when they were posted.)"]
    for m in carried:
        who = {"user": "the user", "agent": f"session {thread['session']}"}.get(
            m.get("author"), f"guest {m.get('guest') or '?'}")
        lines.append("")
        lines.append(f"  --- message {m.get('id')} -- {who}, {m.get('at')} ---")
        lines.append(_quote(m.get("body") or ""))
    if more:
        lines.append("")
        lines.append(f"  ({more} earlier message(s) are not included. Read them with "
                     f"thread_read(thread_id=\"{thread['id']}\") -- pass after=\"<the id above>\" to continue "
                     "from there, bodies=\"full\" for their text.)")
    lines.append("")
    return "\n".join(lines)


def recipients_line(thread: dict, targets, reader: str, author: Optional[str] = None) -> str:
    """Who one message was routed to, for the block typed into ``reader``
    (claunch-jr04t): the participants it is typed into and those it is not,
    each with its seat, so the reader can tell who already has it before
    deciding to forward or broadcast it. ``targets`` is the route's
    ``targets`` (:func:`install`'s ``session_mentions``); ``author`` -- the
    writing session, None for the user -- is left out of both lists, since a
    message is never typed back into its writer. The line states the route,
    not each terminal's acceptance: a target that is asleep or ended still
    gets it later (thread_notices, the wake queue)."""
    owner = thread["session"]
    guests = [g["session"] for g in thread.get("guests") or [] if isinstance(g, dict) and g.get("session")]
    chosen = set(targets or [])

    def seat(name: str) -> str:
        role = "owner" if name == owner else "guest"
        return f"{name} ({role}, you)" if name == reader else f"{name} ({role})"

    order = [owner, *[g for g in guests if g != owner]]
    typed = [seat(n) for n in order if n in chosen and n != author]
    rest = [seat(n) for n in order if n not in chosen and n != author]
    line = "  (recipients: typed into " + (", ".join(typed) or "nobody")
    if rest:
        line += "; not typed into " + ", ".join(rest) + " -- they see it only by reading the thread"
    return line + "; the user reads every message in the pane)"


def with_carry(text: str, carry: str) -> str:
    """``carry`` inserted after the block's head and recipients lines, before
    the body (claunch-lzqdw).

    The head line stays the first line: it names the thread and the message
    of this delivery, and both the transcript reader (daemon/chat_stream.py)
    and the session's own reading of a block key on it. The carried messages
    follow the routing line, so the reader meets "who this one is for" before
    the earlier conversation it is being caught up on."""
    if not carry:
        return text
    lines = text.split("\n", 2)
    if len(lines) < 2:
        return text + "\n" + carry
    # head, then the recipients line when there is one
    if lines[1].lstrip().startswith("(recipients:"):
        rest = lines[2] if len(lines) > 2 else ""
        return lines[0] + "\n" + lines[1] + "\n" + carry + rest
    return lines[0] + "\n" + carry + lines[1] + ("\n" + lines[2] if len(lines) > 2 else "")


def with_recipients(text: str, line: str) -> str:
    """``text`` with the recipients line right under its head line, where a
    reader meets it before the quoted body; the head line itself is left as
    it is (daemon/chat_stream.py reads it)."""
    head, sep, rest = text.partition("\n")
    return head + "\n" + line + (sep + rest if sep else "")


def guest_invited_text(thread: dict, by: str, guest: str = "") -> str:
    tid, owner = thread["id"], thread["session"]
    inviter = "the user" if by == thread_store.USER else f"session {by}"
    brief = guest_brief_of(thread, guest)
    return "\n".join([
        f"{PREFIX} {tid} \"{thread['title']}\"] You are invited by {inviter} as a guest to this thread of "
        f"session {owner}" + (f", with a role written for you ({_guest_role_name(thread, guest)}):"
                              if brief else "."),
        _guest_role(tid, owner, brief),
        "Your role is this brief: it may be rewritten while you are a guest, and the new one is typed in "
        "here when it is. Whatever it says, you cannot close, rename or invite into the thread.",
        "A message is typed in here only when it names you (@<your session>) or names everyone (@all); the rest "
        f"-- {owner}'s replies included -- you read with thread_read, which with no cursor gives what came "
        "after the last message you read (and the 5 before it). To answer the user alone, write @user: "
        f"the message stays in the thread and no session -- {owner} included -- is typed into. "
        "thread_list lists this thread under "
        "guest_threads, whose guest.owner_unread counts messages since your last read. You cannot close or "
        f"rename it; thread_uninvite(thread_id=\"{tid}\") leaves it."])


def topic_refresh_text(thread: dict, *, again: bool = False) -> str:
    """The block the pane's ↻ button types into a thread's session
    (claunch-f9q9z.1). The person pressed it, so a summary that still holds
    is the only reason not to write one -- the pack's rule (mcp-threads)
    makes an unchanged value a thing to say rather than to write."""
    tid = thread["id"]
    current = (thread.get("topic_summary") or "").strip()
    lines = [
        f"{PREFIX} {tid} \"{thread['title']}\"] The user pressed the topic refresh button on this thread: "
        "rewrite what the thread is about now.",
        f"Read it first -- thread_read(thread_id=\"{tid}\") with no cursor gives the whole conversation -- then "
        f"write thread_topic(thread_id=\"{tid}\", summary=...): one or two lines in Korean, what the conversation "
        "is about now rather than what you are doing this minute.",
        (f"The summary it carries now: {current}" if current else "It carries no summary yet -- this is the "
         "first one."),
        f"If those lines still describe the thread, do not write the same value again: reply in the thread "
        f"(thread_reply(thread_id=\"{tid}\", text=...)) saying the summary still holds."
        + (" The request repeats one pressed a moment ago: nothing changed in between." if again else ""),
    ]
    return "\n".join(lines)


def remote_guest_note(thread: dict) -> str:
    """What a guest of another daemon's thread reads in addition
    (claunch-zh0l8)."""
    return ("This thread is kept on another daemon: thread_list shows it under guest_threads with `remote` "
            "naming that daemon, and thread_read / thread_reply reach it from here. Attachments do not cross, "
            "and thread_uninvite does not reach it -- ask the user to remove you.")


def parent_channel_guest_text(thread: dict, parent: str, *, at_spawn: bool) -> str:
    """The block the parent gets for its seat in a child's parent-child
    thread (claunch-pubfq). Its role there is the plan's: discuss the child's
    plan and give the parent's accept -- not the reviewer's seat
    (:func:`guest_invited_text`)."""
    tid, child = thread["id"], thread["session"]
    how = ("The daemon opened this thread for you as your child session started"
           if at_spawn else "You opened your parent-child thread")
    return "\n".join([
        f"{PREFIX} {tid} \"{thread['title']}\"] {how}: you are the guest of child session {child} here, "
        f"as its parent.",
        f"Your role here is the parent's: discuss {child}'s plan with it and give your accept when its run "
        f"asks (parent-plan-accept, answered with flow_answer on {child}'s scope). Read its plan with "
        f"plan_get session={child}; plan changes and the user's picks on it are sent to you as "
        f"[claunch plan] notices. {child} does its own work -- do not carry it out yourself.",
        f"A message is typed in here only when it names you (@<your session>) or @all; read the rest with "
        f"thread_read(thread_id=\"{tid}\"). Write with thread_reply(thread_id=\"{tid}\", text=...). "
        f"If this thread is closed later it stays closed: what you write is kept in it and shows as new "
        f"posts, and only the person's own message reopens it."])


def parent_channel_owner_text(thread: dict, parent: str, *, at_spawn: bool, created: bool = False) -> str:
    """The block the child gets about its parent-child thread (claunch-pubfq)."""
    tid = thread["id"]
    if at_spawn:
        how = "This thread is your channel with your parent session"
    elif created:
        how = f"Your parent session {parent} opened a parent-child thread in your conversation"
    else:
        # The channel existed: the parent's call only wrote in it, and a
        # closed one stays closed (claunch-8aw16.16).
        how = f"Your parent session {parent} wrote in your parent-child thread"
    closed = (" This thread is closed: what your parent writes is kept here and shows as new posts to the "
              "user; only the user's own message reopens it."
              if thread.get("status") not in (None, "open") else "")
    return (f"{PREFIX} {tid} \"{thread['title']}\"] {how} ({parent} is its guest). Discuss your plan with "
            f"{parent} here -- name it (@{parent}) so the message is typed into it -- and do not open "
            f"another thread for that. When your run asks for the parent's plan accept, {parent} answers it; "
            f"the user's gates after it stay as they are. Answer here with "
            f"thread_reply(thread_id=\"{tid}\", text=...).{closed}")


def guest_removed_text(thread: dict) -> str:
    return (f"{PREFIX} {thread['id']} \"{thread['title']}\"] You are no longer a guest of this thread of session "
            f"{thread['session']}: nothing more from it is typed in here, and you cannot write in it.")


def guest_ended_text(thread: dict, guest: str) -> str:
    tid = thread["id"]
    return (f"{PREFIX} {tid} \"{thread['title']}\"] Guest session {guest} ended, so it is no longer a guest of "
            f"this thread (the thread itself now says so). Nothing more is typed in here from it; its review "
            f"stays in the thread -- thread_read(thread_id=\"{tid}\") has it. The work stays yours.")


def guest_paused_text(thread: dict, guest: str, stop: str) -> str:
    """The silent record left in a thread whose guest was paused (claunch-nfj9a).

    Stored as a message, never typed anywhere: a paused session has no
    terminal to act in, and the pause is something to read, not act on. It
    says the seat is kept so a reader of the conversation does not read the
    quiet as the guest having left."""
    return (f"Guest session {guest} was paused{stop}. Its seat in this thread is kept -- a pause is not an "
            f"ending, and the same conversation comes back when it resumes. This notice is a record: nothing "
            f"is typed into any session for it. It is written as a silent message, so thread_read (and this "
            f"conversation in the pane) shows it to whoever looks.")


def owner_invited_text(thread: dict, guest: str) -> str:
    tid = thread["id"]
    brief = guest_brief_of(thread, guest)
    role = (f"as a guest with the role {_guest_role_name(thread, guest)}. Its brief:\n"
            + _quote(guest_brief.render(brief, thread["session"])) + "\n"
            if brief else "as a guest reviewer and advisor. ")
    return (f"{PREFIX} {tid} \"{thread['title']}\"] The user invited session {guest} into this thread {role}"
            f"Its messages are typed in here; you decide what to act on, and the thread stays yours. Your "
            f"replies here are not typed into {guest} unless you name it (@{guest}, or @all); otherwise it "
            "reads the thread.")


def guest_brief_changed_text(thread: dict, guest: str, by: str, previous: dict) -> str:
    """The block typed into a guest whose brief was rewritten
    (claunch-c6uni): the new role in full, so the guest acts on it from this
    message on, and the role it replaces by name."""
    tid, owner = thread["id"], thread["session"]
    who = "The user" if by == thread_store.USER else f"Session {by}"
    old = guest_brief.role_name((previous or {}).get("preset"), (previous or {}).get("brief"))
    return "\n".join([
        f"{PREFIX} {tid} \"{thread['title']}\"] {who} changed your role as a guest of this thread of session "
        f"{owner} (was: {old}; now: {_guest_role_name(thread, guest)}). From this message on, act on the new "
        "role below; where it differs from what you were told before, this one counts.",
        _guest_role(tid, owner, guest_brief_of(thread, guest)),
        "You still cannot close, rename or invite into the thread."])


def owner_brief_changed_text(thread: dict, guest: str) -> str:
    """The line the owner gets when the user rewrote a guest's brief."""
    tid = thread["id"]
    return (f"{PREFIX} {tid} \"{thread['title']}\"] The user changed guest {guest}'s role in this thread to "
            f"{_guest_role_name(thread, guest)}. Its brief now:\n"
            + _quote(guest_brief.render(guest_brief_of(thread, guest), thread["session"])))


def guest_user_wrote_text(thread: dict, message: dict, *, reopened: bool = False,
                          note: str = "", guest: str = "") -> str:
    tid = thread["id"]
    head = "The user reopened this thread and wrote:" if reopened else "The user wrote in this thread:"
    lines = [block_head(thread, message,
                        f"(you are a guest of session {thread['session']} here) {head}")]
    if note:
        lines.append(note)
    lines += [_body_lines(message), *_reply_lines(message), *_image_lines(message), *_file_lines(message),
              _named_line(), _guest_role(tid, thread["session"], guest_brief_of(thread, guest))]
    return "\n".join(lines)


def guest_wrote_text(thread: dict, message: dict, guest: str) -> str:
    tid = thread["id"]
    who = f"Guest {guest}"
    return "\n".join([
        block_head(thread, message,
                   f"Guest session {guest} ({_guest_role_name(thread, guest)}) wrote in this thread:"),
        _body_lines(message), *_reply_lines(message), *_image_lines(message, who), *_file_lines(message, who),
        f"The thread stays yours: you decide what to act on. If it needs an answer, thread_reply(thread_id=\"{tid}\", "
        f"text=...); name it (@{guest} or @all) in that reply to type it into {guest}'s terminal, otherwise it "
        "reads the thread."])


def guest_mentioned_text(thread: dict, message: dict, guest: str, to: str = "") -> str:
    """A guest named another guest: typed into the one named (``to``,
    claunch-p9wes.1.1)."""
    tid, owner = thread["id"], thread["session"]
    who = f"Guest {guest}"
    return "\n".join([
        block_head(thread, message, f"Guest session {guest} named you in this thread of session {owner}:"),
        _body_lines(message), *_reply_lines(message), *_image_lines(message, who), *_file_lines(message, who),
        _named_line(), _guest_role(tid, owner, guest_brief_of(thread, to))])


def owner_mentioned_text(thread: dict, message: dict, owner: str, to: str = "") -> str:
    """The owner named a guest (``to``) in its message: typed into that guest."""
    tid = thread["id"]
    who = f"Session {owner}"
    return "\n".join([
        block_head(thread, message,
                   f"Session {owner}, the owner of this thread, named you in a message:"),
        _body_lines(message), *_reply_lines(message), *_image_lines(message, who), *_file_lines(message, who),
        _named_line(), _guest_role(tid, owner, guest_brief_of(thread, to))])


def ask_answered_text(thread: dict, message: dict) -> str:
    """The block typed into the owning session when the user answers its
    ask (claunch-etw0s) -- the thread counterpart of a QA answer block."""
    tid = thread["id"]
    answer = ((message.get("data") or {}).get("answer")) or {}
    gate = ((message.get("data") or {}).get("gate")) or {}
    decision = answer.get("decision")
    said = {"approve": "approved", "deny": "denied"}.get(decision, decision)
    lines = [block_head(thread, message,
                        "The user answered the cflow2 gate you posted:" if gate
                        else "The user answered your ask:")]
    if said:
        lines.append(f"  decision: {said}")
    if answer.get("text"):
        lines.append(_quote(answer["text"]))
    receipt = gate.get("result") or {}
    if receipt:
        lines.append(f"  gate: {gate.get('label') or gate.get('instance')} on run {gate.get('scope')} "
                     f"-- the run took it (status {receipt.get('run_status')})")
    return "\n".join(lines)


def ask_withdrawn_text(thread: dict, message: dict) -> str:
    """The block typed into the owning session when the user calls off its
    ask instead of answering it (claunch-c6wtt): ``cancel`` drops the
    question, ``rediscuss`` drops it and asks for a reworked one."""
    wd = ((message.get("data") or {}).get("withdrawal")) or {}
    kind = wd.get("kind") or "cancel"
    if kind == "rediscuss":
        lines = [block_head(thread, message,
                            "The user withdrew your ask and wants to discuss it again -- they chose "
                            "'rediscuss' instead of answering:")]
    else:
        lines = [block_head(thread, message, "The user withdrew your ask instead of answering it:")]
    lines.append(_quote(message.get("body") or ""))
    if wd.get("text"):
        lines.append("their comment:")
        lines.append(_quote(wd["text"]))
    if kind == "rediscuss":
        lines.append("Do not act on the question as it was asked. Read the comment and rework it: ask "
                     f"again with thread_ask in this thread if it still needs an answer, or carry on "
                     "without it if it no longer applies.")
    else:
        lines.append("Do not act on the question as it was asked, and do not ask it again as it stands. "
                     "Carry on with what you can decide, and tell the user in this thread what you chose.")
    return "\n".join(lines)


#: Typed ahead of a message resent after a revert, so the session that holds
#: the earlier copy is told explicitly which one counts (claunch-tpbqz).
REVERT_NOTE = ("This message is sent again because the user reverted its earlier delivery: "
               "disregard the earlier copy of it (if any) and act on this one.")


def install(app, store: Optional[thread_store.ThreadStore] = None):
    manager = app["manager"]
    threads = store or thread_store.ThreadStore(paths.threads_db())
    app["threads"] = threads

    async def keep_loop(_app):
        # A block for a remote guest is sent on this loop; a worker thread
        # waits for it there (shadow_threads.deliver_remote).
        app["threads_loop"] = asyncio.get_running_loop()
        # The manager's own wake scheduling reads this too: a delivery that
        # runs off the loop (a thread with a remote guest routes it through
        # ``asyncio.to_thread``) asks for a held session's wake from a worker
        # thread, where "the running loop" is not the daemon's
        # (claunch-98u4y). A stand-in manager without the verb keeps its own
        # timing -- the tests' doubles schedule nothing.
        bind = getattr(manager, "bind_loop", None)
        if callable(bind):
            bind(app["threads_loop"])

    app.on_startup.append(keep_loop)

    def guest_ended(session) -> None:
        """Exit hook: a session that ended is no guest any more
        (claunch-tee5g) -- off the chips, the delivery list and the cap --
        and each thread it was in says so and tells its owner
        (claunch-p9wes.1).

        A **paused** session did not end (claunch-nfj9a): its record is
        ``paused_at`` and comes back with a resume, so its seats are kept and
        each thread gets a silent message instead (nothing is typed). The
        seats are returned when the pause becomes an ending -- kill, archive
        or remove -- through :func:`guest_settled` on the manager's settle
        hooks."""
        if getattr(session, "paused_at", None):
            guest_paused(session)
            return
        release(session.sdef.name)

    def release(name: str) -> None:
        """Return ``name``'s guest seats and tell each owner it ended."""
        try:
            left = threads.drop_guest(name)
        except Exception:  # noqa: BLE001 -- never break the exit fan-out
            log.exception("threads: could not drop the ended guest %s", name)
            return
        for thread in left:
            try:
                deliver(thread["session"], guest_ended_text(thread, thread["guest"]))
            except Exception:  # noqa: BLE001 -- the notice is not the ending
                log.exception("threads: could not tell %s its guest ended", thread.get("session"))

    def pause_stop(session) -> str:
        """The words that say what a paused session is waiting on, for the
        silent record: the fault's label and reset when the harness painted
        one (a usage limit usually does), else who paused it and when."""
        try:
            record = session.fault() if callable(getattr(session, "fault", None)) else None
        except Exception:  # noqa: BLE001 -- a broken reading costs the words, not the record
            record = None
        if record and record.get("kind"):
            line = f" ({record.get('label') or record.get('kind')}"
            if record.get("reset"):
                line += f"; reset {record['reset']}"
            elif record.get("until"):
                line += f"; until {record['until']}"
            return line + ")"
        ender = actors.label(getattr(session, "ended_by", None))
        return f" by {ender}" if ender and ender != "unknown" else ""

    def guest_paused(session) -> None:
        """Leave the silent pause record in every thread ``session`` is a
        guest in (claunch-nfj9a). Never raises into the exit fan-out."""
        name = session.sdef.name
        stamp = {"session": name, "at": getattr(session, "paused_at", "") or ""}
        stop = pause_stop(session)
        try:
            threads.guest_paused(name, lambda thread: guest_paused_text(thread, name, stop), pause=stamp)
        except Exception:  # noqa: BLE001 -- one hook must not silence the next
            log.exception("threads: could not leave the pause record of %s", name)

    def guest_settled(session) -> None:
        """Settle hook: return the seats a pause kept (claunch-nfj9a).

        It reads no marker. ``SessionManager.unpause`` clears ``paused_at``
        *before* it runs the settle hooks, so a hook that returned unless the
        marker was set never ran on that path: the operator's kill of a paused
        record would have left its seats behind for good (found in review,
        CHANGES REQUESTED @ 595bd3aac). Every other settle hook reads no
        marker either (``beads.session_settled``); and calling ``release``
        for a session that was never a guest is harmless -- ``drop_guest``
        answers an empty list."""
        release(session.sdef.name)

    def paste_step(session, images: list[dict], text: str):
        """``(before, text)`` for a message carrying images: the images go
        into the composer first, the way the session line's image paste does
        (api._opening_image_step), and the text names any that could not be
        pasted. ``(None, text)`` when the harness declares no image transport
        -- the block's paths are then the only way the images arrive."""
        from .. import harnesses as harness_registry
        from . import api as api_mod, opening_images
        entry = harness_registry.registry().get(getattr(session.sdef, "harness", "") or "")
        if not images or not (entry and entry.takes_images):
            return None, text
        files = [opening_images.Image(Path(img["path"]), img["type"]) for img in images]
        return api_mod._opening_image_step(session, files, text, what="thread images")

    def deliver(name: str, text: str, images: Optional[list[dict]] = None,
                notice: str = "", thread: str = "") -> bool:
        """Type ``text`` into session ``name``; a held session is woken for
        it. An exited session has no terminal to type into, so a block that
        carries ``notice`` is queued (daemon/thread_notices.py) and typed in
        when the session is launched again — a person's respawn or the
        daemon's restore. False when there is nobody to tell (unknown). With
        ``images``, a live session gets them pasted in ahead of the text.

        A remote guest (``<session>@<machine>``, claunch-zh0l8) is told on its
        own daemon: the block crosses without the exited-session queue, and
        ``thread`` names the thread its daemon records. The images cross by
        name; the guest's daemon pulls their bytes and names its own copies
        in place of this machine's paths (claunch-kkcy8)."""
        remote = thread_store.split_remote(name)
        if remote:
            return shadow_threads.deliver_remote(app, remote[0], remote[1], text, thread,
                                                 images=images or None,
                                                 image_lines=_owner_image_lines(text, images))
        try:
            session = manager.get(name)
        except Exception:  # noqa: BLE001 -- gone or not deliverable
            return False
        if (notice and getattr(session, "exited", False)
                and not getattr(session, "held_at", None)):
            # A held one is only asleep: the wake queue below types it in.
            return thread_notices.queue(name, notice, text, thread=thread)
        try:
            before, body = paste_step(session, images or [], text)
            # ``before`` only when there is one, so a text-only message makes
            # exactly the call it made before images existed.
            if session.queue_delivery(body, **({"before": before} if before else {})):
                return True
        except Exception:  # noqa: BLE001 -- gone or not deliverable
            # Not ``pass``: the acceptance of this message is what the thread
            # row reports back, so a delivery that raised must not read as
            # one that simply had nowhere to go (claunch-0ccn4.1). The wake
            # queue below is still tried -- a session that is merely asleep
            # takes it there -- but the failure is on the record now.
            log.exception("threads: delivering to %s raised", name)
        try:
            return bool(manager.wake_soon(name, by="thread", deliver=text))
        except Exception:  # noqa: BLE001
            log.info("threads: could not deliver to %s", name)
            return False

    def flush_notices(session) -> None:
        """Launch hook: type the notices queued while ``session`` was ended.

        Scheduled, not awaited: the flush waits for the program to take
        input, which is seconds after launch."""
        try:
            if not thread_notices.pending(session.sdef.name):
                return
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(thread_notices.flush(session))
        _flush_tasks.add(task)
        task.add_done_callback(_flush_tasks.discard)

    hooks = getattr(manager, "exit_hooks", None)
    if hooks is not None:
        hooks.append(guest_ended)
    # A paused guest keeps its seats at the exit (claunch-nfj9a); the settle
    # hooks are where that pause becomes a real ending.
    settle = getattr(manager, "settle_hooks", None)
    if settle is not None:
        settle.append(guest_settled)
    launch_hooks = getattr(manager, "launch_hooks", None)
    if launch_hooks is not None:
        launch_hooks.append(flush_notices)

    def hold_of(name: str) -> Optional[str]:
        """Why a message just accepted for ``name`` is not typed in yet, read
        from the same signals :meth:`Session.deliver` waits on: ``asleep``
        (a held session being woken; it goes in once it is back), ``exited``
        (queued until a respawn or restore; daemon/thread_notices.py),
        ``draft`` (an unsent line in that terminal's composer; it goes in
        after the human sends or clears it), ``typing`` (keys in the last few
        seconds). None when nothing is in the way. Read when asked: a post's
        answer is a snapshot at accept time (claunch-a41i5), and the session's
        thread list reads it again on every poll so the pane can let a stale
        note go (claunch-pb2gk)."""
        try:
            s = manager.get(name)
        except Exception:  # noqa: BLE001 -- gone between deliver and here
            return None
        if getattr(s, "held_at", None):
            return "asleep"
        if getattr(s, "exited", False):
            return "exited"
        draft = getattr(s, "draft_open", None)
        if callable(draft) and draft():
            return "draft"
        busy = getattr(s, "keyboard_busy", None)
        if callable(busy) and busy():
            return "typing"
        return None

    def link(res_threads: list[dict], session: str) -> None:
        talk_links.attach_to_threads(res_threads, app.get("qa"), session)

    def question_of(qid: str) -> Optional[dict]:
        qa = app.get("qa")
        if qa is None:
            return None
        try:
            return qa.get(qid)
        except Exception:  # noqa: BLE001 -- no such question
            return None

    def qa_rows(session: str) -> list[dict]:
        """The session's questions as link rows; empty when QA is not
        installed or unreadable (no id is then matched, nothing refused)."""
        qa = app.get("qa")
        if qa is None:
            return []
        try:
            return qa.link_rows(session)
        except Exception:  # noqa: BLE001 -- the QA store is unreadable
            return []

    def mentions_in(thread: dict, message: Optional[dict]) -> list[dict]:
        if not message:
            return []
        return talk_links.mentioned(message["body"], qa_rows(thread["session"]),
                                    skip=[thread["qa"]] if thread.get("qa") else [])

    def reply_origin(thread: dict, message: Optional[dict]) -> dict:
        """The message ``message`` answers, or ``{}`` when it is no reply (or
        its origin is gone). Carried on the message when the route resolved
        it, read from the store otherwise."""
        mid = (message or {}).get("reply_to")
        if not mid:
            return {}
        origin = (message or {}).get("reply_to_message") or {}
        if origin:
            return origin
        try:
            return threads.by_mid(thread["id"], mid) or {}
        except thread_store.ThreadError:
            return {}

    def reply_author(thread: dict, origin: dict) -> Optional[str]:
        """Who wrote the message ``message`` replies to, as a delivery
        target (claunch-vkkmp): the guest's name, the thread's owner for its
        own or the daemon's message, and ``"user"`` when the user wrote it --
        a reply to the user's message is typed into no session, exactly as
        ``@user`` behaves. None when there is no origin."""
        if not origin:
            return None
        author = origin.get("author")
        if author == thread_store.USER:
            return thread_store.USER
        if author == thread_store.GUEST:
            return origin.get("guest") or None
        # The owner's message, or the daemon's notice about this thread.
        return thread["session"]

    def reply_target(thread: dict, message: Optional[dict]) -> Optional[str]:
        """``reply_author`` for the message ``message`` answers. None when
        the message is no reply (or its origin is gone), so the no-mention
        default stands."""
        return reply_author(thread, reply_origin(thread, message))

    def reply_depth(thread: dict, message: Optional[dict], limit: int = REPLY_WIDEN_DEPTH + 1) -> int:
        """How long a chain of replies ``message`` stands in, counted up to
        ``limit`` (claunch-lzqdw). The default limit is one past
        ``REPLY_WIDEN_DEPTH`` so that "deeper than the bound" is a value the
        count can reach; capped at the bound itself it could never exceed it.

        Reply-all widens a reply's audience by what the message it answers
        reached. Two agents answering each other would then wake each other
        forever, which is the loop claunch-p9wes.1.1 kept out by not typing
        a guest's reply anywhere but the owner. The chain is the bound: past
        ``REPLY_WIDEN_DEPTH`` replies the widening stops and only names
        written in the reply itself are typed, so an exchange that went three
        turns without anyone naming a session becomes explicit or stops."""
        depth, seen = 0, set()
        origin = reply_origin(thread, message)
        while origin and depth < limit:
            mid = origin.get("id")
            if not mid or mid in seen:
                break
            seen.add(mid)
            depth += 1
            nxt = origin.get("reply_to")
            if not nxt:
                break
            try:
                origin = threads.by_mid(thread["id"], nxt) or {}
            except thread_store.ThreadError:
                break
        return depth

    def session_mentions(thread: dict, message: Optional[dict], author: Optional[str]) -> dict:
        """Who a message's ``@``-mentions route it to (claunch-p9wes.1.1).

        ``tokens`` is every name the body carries; ``unknown`` those that are
        no participant of this thread -- reported back, not delivered.
        ``targets`` are the sessions it is typed into: with no mention at all
        the owner alone, so a thread with guests behaves like one without
        them and the guests read it later; with mentions only those named, by
        ``@<session>`` or by ``@all`` (the owner and every guest). A body that
        names only sessions that are no participant is typed into nobody, and
        the author never receives its own message.

        ``@user`` (claunch-ikcvw) names the person reading the thread, not a
        session: it is what a guest writes to answer the user alone. Because
        the token matches no participant it also cancels the no-mention
        default, so ``@user`` by itself is typed into nobody -- the owner is
        not woken for a message meant for the user. Naming a session or
        ``@all`` alongside it still reaches those sessions (``@all`` names
        every participant, so it wins over the narrower ``@user``).

        A **reply** keeps the conversation it answers whole (claunch-lzqdw,
        the user's request: "a reply to a message several sessions were
        mentioned in should reach them too, like reply-all"). Its targets are
        the union of:

        * the names the reply itself carries,
        * the author of the message it answers (when that author is a
          session -- a reply to the user's message adds none, exactly as
          ``@user`` does), and
        * the sessions the answered message's own body named.

        With no mention and no reply the old default stands (the owner). A
        reply that names nobody and answers nobody reachable is typed into
        the message's author, as before. ``@all`` on either message still
        means every participant, and the author of the reply never receives
        it.
        """
        tokens = thread_store.parse_mentions((message or {}).get("body") or "")
        owner = thread["session"]
        guests = [g["session"] for g in thread.get("guests") or []]
        everyone = [owner, *guests]
        # A qualified token is a mention only when it names a guest of this
        # thread or a session of a daemon this one knows; any other
        # ``@a@b.c`` is an e-mail address and no mention at all -- it is not
        # reported and does not cancel the no-mention default
        # (claunch-p9wes.1.1, claunch-e3j7m).
        if any(thread_store.split_remote(t) and t not in everyone for t in tokens):
            known = shadow_threads.known_machines(app)
            tokens = [t for t in tokens
                      if not thread_store.split_remote(t) or t in everyone
                      or thread_store.split_remote(t)[1] in known]
        all_named = thread_store.MENTION_ALL in tokens
        # ``@user`` is the user even when a session of this thread is named
        # ``user`` (claunch-ikcvw): the alias is reserved, so it never names
        # that session here. ``@all`` still reaches it -- it is a real
        # participant of the thread.
        named = [n for n in everyone
                 if n in tokens and n != thread_store.MENTION_USER]
        # The conversation this message answers, when it answers one
        # (claunch-lzqdw). Its author and the sessions its body named are
        # part of the reply's audience: a reply that carries one name must
        # not stop reaching the message it quotes.
        origin = reply_origin(thread, message)
        origin_author = reply_author(thread, origin)
        # Past REPLY_WIDEN_DEPTH replies, the widening stops: the message's
        # own names decide again, so an exchange of replies between two
        # guests ends instead of waking each other forever (claunch-lzqdw).
        widened = bool(origin) and reply_depth(thread, message) <= REPLY_WIDEN_DEPTH
        origin_named: list[str] = []
        if widened:
            origin_tokens = thread_store.parse_mentions(origin.get("body") or "")
            for n in everyone:
                if n in origin_tokens and n != thread_store.MENTION_USER and n not in origin_named:
                    origin_named.append(n)
        reply_all = widened and bool(
            thread_store.MENTION_ALL in tokens
            or thread_store.MENTION_ALL in thread_store.parse_mentions(origin.get("body") or ""))
        if all_named or reply_all:
            chosen = everyone
        elif named or (widened and (origin_author not in (None, thread_store.USER) or origin_named)):
            # Reply-all: what this message names, the author of the message
            # it answers, and what that message named -- each once, in
            # address order so the recipients line reads the same every time.
            chosen = [n for n in everyone if n in named or n == origin_author or n in origin_named]
        elif tokens:
            chosen = []          # names nobody here: reported, delivered to nobody
        else:
            # No mention: a reply goes to the author of the message it answers
            # (claunch-vkkmp) -- answering a guest reaches the guest, and a
            # reply to the user's own message reaches the owner when the user
            # wrote it (the owner answers), and nobody when a session wrote
            # it (the user reads it in the pane). Any other message goes to
            # the owner, as if the thread had no guests.
            if origin_author == thread_store.USER:
                chosen = [owner] if author is None else []
            else:
                chosen = [origin_author] if origin_author else [owner]
        # ``@user`` names the user, who reads the thread rather than a
        # terminal: it adds no target and is not an unknown name
        # (claunch-ikcvw).
        return {
            "all": all_named or reply_all,
            "named": named,
            "tokens": tokens,
            "user": thread_store.MENTION_USER in tokens,
            "reply_all": widened and bool([n for n in chosen if n != author]),
            "targets": [n for n in chosen if n != author],
            "unknown": [t for t in tokens
                        if t not in (thread_store.MENTION_ALL, thread_store.MENTION_USER)
                        and t not in everyone],
        }

    def mention_fields(res: dict, route: dict) -> None:
        """The routing a write returns: what the body named and what it did
        not match. Both only when there is a mention, so a message that names
        nobody answers as it always did."""
        if route["tokens"]:
            res["mentions"] = {"all": route["all"], "targets": route["targets"]}
            if route.get("user"):
                res["mentions"]["user"] = True
        elif route.get("reply_all"):
            # A reply that names nobody still reaches more than its author
            # when the message it answers named sessions (claunch-lzqdw);
            # the answer says so without inventing a mention.
            res["mentions"] = {"all": route["all"], "targets": route["targets"], "reply": True}
        if route["unknown"]:
            res["unknown_mentions"] = route["unknown"]

    def carry_start(name: str, tid: str) -> None:
        """Open a reader's typed position at the thread's newest message.

        Called when a session becomes a reader (a guest joins), so the
        conversation before it joined is not pasted in as "messages you
        missed" -- it was never its to receive. Without this a new guest
        would be handed up to ``CARRY_MAX`` messages it had no part in."""
        try:
            # 0 is a real position ("typed nothing, and that is correct"): a
            # guest joining an empty thread must still start recorded, or the
            # first messages posted while it watched would be carried back to
            # it later as if it had missed them.
            threads.set_typed_seq(tid, name, int(threads.get(tid).get("last_seq") or 0))
        except Exception:  # noqa: BLE001 -- bookkeeping; delivery still works
            log.exception("threads: typed position for %s in %s could not be opened", name, tid)

    def carry_of(name: str, tid: str, message: Optional[dict]) -> tuple[str, list[dict], int]:
        """The messages ``name`` was not typed, rendered ahead of the block
        being typed now, and the rows behind that text (claunch-lzqdw).

        Returns ``(text, rows, more)``; ``text`` is "" when there is nothing
        to carry. The block in hand is excluded from the window: it names
        itself in its head line, so quoting it here would say it twice.
        Read failures are the caller's to degrade: a thread whose carry
        cannot be read is still delivered (a lost carry costs context, a
        refused delivery costs the message)."""
        try:
            seq = (message or {}).get("seq")
            rows, more = threads.untyped_messages(tid, name, limit=CARRY_MAX,
                                                  before=None if seq is None else int(seq))
        except Exception:  # noqa: BLE001 -- a store read must not swallow the delivery
            log.exception("threads: carry for %s in %s could not be read", name, tid)
            return "", [], 0
        try:
            owner = threads.get(tid).get("session") or ""
        except Exception:  # noqa: BLE001 -- the row is only a label in the text
            owner = ""
        return carried_text({"id": tid, "session": owner}, rows, more), rows, more

    def carry_skipped(rows: list[dict], more: int) -> Optional[int]:
        """The newest message the carry window left out, or None when it left
        none out (claunch-lzqdw.1).

        ``more`` older untyped messages wait before the window's oldest row,
        so everything below that row's seq was passed over: the position
        moves past it, and a screen that read only the position would draw it
        as delivered."""
        if not more or not rows:
            return None
        try:
            return int(rows[0]["seq"]) - 1
        except (KeyError, TypeError, ValueError):
            return None

    def carry_advance(name: str, tid: str, upto: Optional[int], skipped_to: Optional[int] = None) -> None:
        """Record that the messages up to ``upto`` reached ``name``: its own
        carried rows and the block it rides on all go together, so one write
        covers them. ``skipped_to`` is the newest message the carry window
        left out of this delivery (:func:`carry_skipped`), written with the
        position that passes over it."""
        if upto is None:
            return
        try:
            threads.set_typed_seq(tid, name, int(upto), skipped_to)
        except Exception:  # noqa: BLE001 -- bookkeeping, never the delivery
            log.exception("threads: typed position for %s in %s could not be recorded", name, tid)

    def delivery_note(res: dict, name: str, ok: bool, *, why: str = "") -> None:
        """One entry of ``delivery``: whether ``name`` was typed this message,
        and why not when it was not (claunch-lzqdw, the user's request on
        th-ce0757: a session that could not be sent a message says so, and a
        remote daemon is not a separate shape).

        The owner, a local guest and a remote guest all land here, so a caller
        reads one map and does not have to know which kind a name is. Why a
        delivery that WAS accepted may still not be typed yet is in ``hold``
        (the owner) and ``guests_hold`` (guests) as before; this map says
        accepted or not, which is the fact the thread row reports."""
        entry = {"ok": bool(ok)}
        if not ok:
            entry["why"] = why or "not delivered"
        res.setdefault("delivery", {})[name] = entry

    def delivery_why(name: str) -> str:
        """The one line a failed delivery is reported with, for a name."""
        if thread_store.split_remote(name):
            return "remote daemon did not take it"
        try:
            manager.get(name)
        except Exception:  # noqa: BLE001 -- the only reason a local one fails this way
            return "no such session"
        return "the terminal did not take it"

    def tell(res: dict, name: str, text: str, notice: str = "", thread: str = "") -> None:
        message = res.get("message") or {}
        carry, carried, more = carry_of(name, thread, message) if thread else ("", [], 0)
        res["delivered"] = deliver(name, with_carry(text, carry), message.get("images"),
                                   notice=notice, thread=thread)
        res["hold"] = hold_of(name) if res["delivered"] else None
        delivery_note(res, name, res["delivered"], why=delivery_why(name))
        if carry:
            res["carried"] = {"messages": len(carried), "more": more}
        if res["delivered"]:
            carry_advance(name, thread, message.get("seq"), carry_skipped(carried, more))

    def guest_holds(res: dict, delivered: dict) -> None:
        """``guests_hold``: why a guest that accepted the message is not typed
        into yet, read the same way as the owner's ``hold``. A caller that
        reports "delivered" as "typed into a terminal" (mega threads'
        ledger) needs it to tell a queued guest from a typed one
        (claunch-p9wes.1.1)."""
        holds = {name: hold_of(name) for name, ok in delivered.items() if ok}
        holds = {name: why for name, why in holds.items() if why}
        if holds:
            res["guests_hold"] = holds

    def tell_user_message(res: dict, thread: dict, *, ask_qa: bool = False, note: str = "",
                          notice: str = "") -> None:
        """Type a user message into the sessions it is meant for: the owner
        when the body names nobody, otherwise only the sessions it names
        (claunch-p9wes.1.1). ``guests_delivered`` says per named guest whether
        the message was accepted, and ``guests_hold`` why one that was
        accepted is not typed in yet -- the owner's ``hold`` for a guest.
        ``note`` rides the block for a resend after a revert
        (claunch-tpbqz); ``notice`` overrides the id the exited-session
        queue keys on -- a resend carries its own attempt id so the journal
        dedupe cannot swallow it (claunch-tpbqz review)."""
        route = session_mentions(thread, res.get("message"), None)
        mention_fields(res, route)
        targets = set(route["targets"])
        qa_mentions = mentions_in(thread, res.get("message"))
        notice = notice or notice_id(thread, res.get("message"))
        if thread["session"] in targets:
            tell(res, thread["session"],
                 with_recipients(user_wrote_text(thread, res["message"], reopened=res.get("reopened", False),
                                                 ask_qa=ask_qa, mentions=qa_mentions, note=note),
                                 recipients_line(thread, targets, thread["session"])),
                 notice=notice, thread=thread["id"])
        images = (res.get("message") or {}).get("images")
        delivered, carried = {}, {}
        for g in thread.get("guests") or []:
            if g["session"] not in targets:
                continue
            carry, rows, more = carry_of(g["session"], thread["id"], res.get("message"))
            text = with_recipients(
                guest_user_wrote_text(thread, res["message"], reopened=res.get("reopened", False),
                                      note=note, guest=g["session"]),
                recipients_line(thread, targets, g["session"]))
            text = with_carry(text, carry)
            delivered[g["session"]] = deliver(g["session"], text, images, notice=notice, thread=thread["id"])
            delivery_note(res, g["session"], delivered[g["session"]], why=delivery_why(g["session"]))
            if carry:
                carried[g["session"]] = {"messages": len(rows), "more": more}
            if delivered[g["session"]]:
                carry_advance(g["session"], thread["id"], (res.get("message") or {}).get("seq"),
                              carry_skipped(rows, more))
        if carried:
            res["carried"] = carried
        if delivered:
            res["guests_delivered"] = delivered
            guest_holds(res, delivered)

    def mention_delivery(res: dict, thread: dict, actor: str, *, guest: bool,
                         route: Optional[dict] = None) -> None:
        """Type a message its author wrote into the guests it names: the
        owner's or another guest's message reaches a guest only through
        ``@<guest>`` or ``@all``, so two agents never answer each other in a
        loop (claunch-p9wes.1.1)."""
        route = route or session_mentions(thread, res.get("message"), actor)
        mention_fields(res, route)
        images = (res.get("message") or {}).get("images")
        out = {}
        carried = {}
        for g in thread.get("guests") or []:
            if g["session"] not in route["targets"]:
                continue
            text = (guest_mentioned_text(thread, res["message"], actor, g["session"]) if guest
                    else owner_mentioned_text(thread, res["message"], actor, g["session"]))
            text = with_recipients(text, recipients_line(thread, route["targets"], g["session"], actor))
            # What this guest was never sent since it last received anything
            # (claunch-lzqdw): the mention that routed this block away from it
            # earlier is exactly the hole this closes.
            carry, rows, more = carry_of(g["session"], thread["id"], res.get("message"))
            out[g["session"]] = deliver(g["session"], with_carry(text, carry), images, thread=thread["id"])
            delivery_note(res, g["session"], out[g["session"]], why=delivery_why(g["session"]))
            if carry:
                carried[g["session"]] = {"messages": len(rows), "more": more}
            if out[g["session"]]:
                carry_advance(g["session"], thread["id"], (res.get("message") or {}).get("seq"),
                              carry_skipped(rows, more))
        if carried:
            res["carried"] = carried
        if out:
            res["guests_delivered"] = out
            guest_holds(res, out)

    def owner_message(tid: str, text: str) -> dict:
        """Post a user message into one thread and type it into the sessions
        its mentions name -- a thread with guests and no mention behaves as
        one without guests (claunch-p9wes.1.1): the text-only half of
        :func:`h_post`, for callers inside the daemon that already hold a
        thread id (mega threads, claunch-v5nhp). Exposed as
        ``app["threads_post_user"]``."""
        res = threads.post(thread_store.USER, tid, text)
        t = res["thread"]
        link([t], t["session"])
        tell_user_message(res, t)
        return res

    def post_first_request(actor: str, thread: dict, guest: str, ask: str) -> dict:
        """An invite's first request as a message (claunch-8aw16.13): the
        inviter's words in the thread, naming the guest, so the guest is typed
        them once as a mention and the history keeps the ask. The author is
        whoever invited -- the user, or the owner session -- and the invite
        block itself carries the words nowhere (the guest would read them
        twice). Sync like :func:`owner_message`; callers run it off the loop,
        where a remote guest's typing can wait for its answer."""
        res = threads.post(actor, thread["id"], f"@{guest} {ask}")
        t = res["thread"]
        link([t], t["session"])
        if actor == thread_store.USER:
            tell_user_message(res, t)
        else:
            mention_delivery(res, t, actor, guest=False)
        return res

    # Handed to daemon/megathread_api.py: a mega thread delivers by posting a
    # user message into one thread, and that path (store row, owner and guest
    # typing, QA links) belongs here (claunch-v5nhp).
    app["threads_post_user"] = owner_message

    def known(name: str) -> bool:
        try:
            manager.get(name)
            return True
        except Exception:  # noqa: BLE001 -- no such session
            return False

    async def body_of(request) -> dict:
        try:
            body = await request.json()
        except (ValueError, UnicodeError):
            body = None
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text='{"error": "body must be a JSON object"}',
                                     content_type="application/json")
        return body

    async def optional_body_of(request) -> dict:
        """The JSON body when a route's body is optional, ``{}`` otherwise.

        ``GET /api/threads/{id}`` takes its arguments in the query string, and
        an ``empty body`` is the normal request; the body is read anyway
        because a caller may name its actor there, and the documented 403 on
        an agent's ``mark_read`` is decided from that (claunch-ra1vt)."""
        try:
            body = await request.json()
        except (ValueError, UnicodeError):
            return {}
        return body if isinstance(body, dict) else {}

    def actor_of(request, body: dict, *, require_declaration: bool = False) -> str:
        """The actor as the string the store records (``actors.name_of``).

        The judgement itself is ``actors.for_request``: the declared header,
        then ``X-Claunch-Session``, then a ``session`` in the body read as
        that agent, then the person (claunch-ra1vt, claunch-lgpaw).

        ``require_declaration`` belongs to the routes that record a person's
        prose (``h_post``: a message's author, claunch-lgpaw). There a bearer
        request that names nothing is refused instead of being stored as the
        person's writing -- an agent whose client dropped its headers used to
        land there. The other routes keep the person's own shell working: its
        client sends no actor at all by design (``actors.env_header`` returns
        ``None`` outside a session), so ``claunch thread mute`` from the
        person's shell must still be judged the person."""
        try:
            actor = actors.for_request(
                request, body, require_declaration=require_declaration)
        except actors.UndeclaredActor as exc:
            raise web.HTTPBadRequest(
                text=json.dumps({"error": str(exc)}), content_type="application/json")
        return actors.name_of(actor)

    def attach_reply_to(messages: list) -> None:
        """Give each reply the message it answers (claunch-vkkmp): the block
        quotes it and the pane draws it, and the mention routing reads its
        author without a second read.

        The ids are collected first and read one statement per thread
        (claunch-jh22y) -- one hop for the page where the per-message read
        cost one hop per reply (71 of them on the 200-message page that
        measured 42.5 s). An id no message of that thread holds is left
        without ``reply_to_message``, exactly as the single reads left it:
        a ``seq`` written as digits matches no ``mid`` then and now.
        """
        want: dict = {}
        for m in messages:
            if not m or not m.get("reply_to") or m.get("reply_to_message"):
                continue
            tid = m.get("thread")
            if not tid:
                continue
            want.setdefault(str(tid), set()).add(str(m["reply_to"]))
        found: dict = {}
        for tid, mids in want.items():
            try:
                origins = threads.by_mids(tid, mids)
            except thread_store.ThreadError:  # a read that fails leaves the reply plain, as before
                continue
            for mid, origin in origins.items():
                found[(tid, mid)] = origin
        if not found:
            return
        for m in messages:
            if not m or not m.get("reply_to") or m.get("reply_to_message"):
                continue
            origin = found.get((str(m.get("thread") or ""), str(m["reply_to"])))
            if origin:
                m["reply_to_message"] = origin

    def finish(res):
        """The enrichment every answer leaves with, done on the worker so it
        costs no hop of its own: each message's images' paths on this machine,
        and each reply's origin."""
        if isinstance(res, dict):
            messages = [m for m in [res.get("message"), *(res.get("messages") or [])] if m]
            for m in messages:
                thread_images.attach(m)
                uploads.attach(m)
            attach_reply_to(messages)
        return res

    def run(fn, args, kw):
        return finish(fn(*args, **kw))

    def store_error(exc):
        """A store error as the response every thread route answers it with."""
        return web.json_response({"error": str(exc)}, status=exc.status)

    def shell_request_for(actor: str, sid):
        """The shell request card a post names by ``shell`` (claunch-ontps):
        ``(request, None)`` or ``(None, error response)``.

        The card is built from the daemon's own proposal record in the
        posting session's shell, never from the post's words, so what the
        card shows is what the user's accept types. Only a session posts one,
        only for a proposal in its own shell (the shell API has no other
        address), and only while the proposal waits on the user."""
        if actor == thread_store.USER:
            return None, web.json_response(
                {"error": "a shell request is posted by the session whose shell holds the proposal"},
                status=400)
        sid = str(sid or "").strip()
        if not thread_store.SHELL_REQUEST_ID_RE.fullmatch(sid):
            return None, web.json_response(
                {"error": "shell must be a suggestion id (sh-xxxxxx) from shell_suggest"}, status=400)
        shells = app.get("session_shells")
        shell = shells.get(actor) if shells is not None else None
        row = next((r for r in (shell.suggestions() if shell is not None else []) if r.get("id") == sid),
                   None)
        if row is None:
            return None, web.json_response(
                {"error": f"{sid} is not a proposal in {actor}'s shell (make it with shell_suggest)"},
                status=404)
        if row.get("state") != "pending":
            return None, web.json_response(
                {"error": f"{sid} was already {row.get('state')}: only a waiting proposal gets a card"},
                status=409)
        try:
            return thread_store.shell_request({"session": actor, "suggestion": sid,
                                               "text": row.get("text") or "",
                                               "why": row.get("why") or ""}), None
        except thread_store.ThreadError as exc:
            return None, store_error(exc)

    async def call(fn, *args, **kw):
        """``fn`` and its answer's enrichment in one worker hop (claunch-jh22y):
        the enrichment used to take a hop per reply. A completed page that is
        not a dict -- :func:`read_page`'s ``(pointer, page, refused)`` -- passes
        through untouched; it finishes its own page."""
        try:
            res = await hop("call", run, fn, args, kw)
        except thread_store.ThreadError as exc:
            return None, store_error(exc)
        return res, None

    def read_page(tid: str, reader: str, kw: dict, mark_refused: bool):
        """A thread page, complete, in one worker hop (claunch-jh22y).

        The branch order is the one the route has always had, kept inside the
        worker so folding the hops cannot reorder it: the remote pointer
        first (a thread of another daemon is relayed and is never read here),
        then the person's ``mark_read`` refusal (an agent's read is not the
        person's, and the refusal has to come before a read that would move
        the user's position), then the page itself. A local page leaves here
        finished -- images, replies' origins, gate cards, embed cards and the
        thread's QA links -- each of which used to cost a hop of its own.

        ``(pointer, page, refused)``: ``pointer`` is set for a thread on
        another daemon, ``refused`` for a ``mark_read`` this caller may not
        make, and ``page`` only when neither is.
        """
        pointer = shadow_threads.remote_pointer(app, reader, tid)
        if pointer:
            return pointer, None, False
        if mark_refused:
            return None, None, True
        res = finish(threads.read(tid, reader=reader, **kw))
        # A gate entry says whether the run still waits on it (claunch-1kd6q):
        # answered in the run panel, or moved past, it stops offering buttons.
        thread_gates.annotate(res["messages"])
        resolve_embeds(app, threads, reader, res["messages"])
        link([res["thread"]], res["thread"]["session"])
        return None, res, False

    def link_card_refusal(raw):
        """A 400 for a link card whose form is wrong or whose workspace no
        planner block names (claunch-qssy1), a 503 while the gds6 server list
        has not been read yet (the post waited ``POST_COLD_WAIT`` for it,
        claunch-5ms4g), else None."""
        from .. import thread_cards_gds6, thread_link_cards
        try:
            card = thread_store.link_card(raw)
        except thread_store.ThreadError as exc:
            return store_error(exc)
        if card is None:
            return None
        server, why = thread_link_cards.server_for(card["workspace"], thread_link_cards.POST_COLD_WAIT)
        if not server and why == thread_cards_gds6.COLD_WHY:
            return web.json_response({"error": why}, status=503)
        if not server:
            return web.json_response(
                {"error": f"link.workspace {card['workspace']!r} is not a known gds6 planner workspace: {why}"},
                status=400)
        return None

    def operator_thread(tid: str):
        """A refusal when ``tid`` is an operator's thread: its writes go
        through the operator routes (daemon/operators_v2.py), which nudge
        the operator instead of typing into a session."""
        try:
            row = threads.get(tid)
        except thread_store.ThreadError:
            return None
        if str(row["session"]).startswith(thread_store.OPERATOR_PREFIX):
            return web.json_response(
                {"error": f"thread {tid} is an operator's conversation; write to it in the Operator view"},
                status=400)
        return None

    async def keep_images(body: dict):
        """``body["images"]`` (staged ids) moved into the kept folder, as
        the store's records; or an error response."""
        raw = body.get("images")
        if raw in (None, []):
            return [], None
        try:
            ids = thread_images.check(raw)
            return await asyncio.to_thread(thread_images.keep, ids), None
        except thread_images.ThreadImageError as exc:
            return None, web.json_response({"error": str(exc)}, status=400)

    async def keep_files(body: dict):
        """``body["files"]`` (staged ids) moved into the thread folder, as
        the store's records; or an error response."""
        raw = body.get("files")
        if raw in (None, []):
            return [], None
        try:
            ids = uploads.check_ids(raw, field="files", what="a thread message")
            return await asyncio.to_thread(uploads.keep_for_thread, ids), None
        except uploads.UploadError as exc:
            return None, web.json_response({"error": str(exc)}, status=400)

    async def keep_attachments(body: dict):
        """Images and files of a post, kept; ``(images, files, error)``."""
        images, err = await keep_images(body)
        if err:
            return None, None, err
        files, err = await keep_files(body)
        if err:
            await asyncio.to_thread(thread_images.unkeep, images)
            return None, None, err
        return images, files, None

    async def unkeep_attachments(images, files):
        await asyncio.to_thread(thread_images.unkeep, images)
        await asyncio.to_thread(uploads.unkeep_thread, files)

    def settled_gate_asks(session=None) -> set:
        """The open asks whose run no longer waits on their gate
        (claunch-8aw16.1).

        A thread ask may carry a run gate (``data["gate"]``); when the run
        answers it another way, times out, or moves on, the card inside the
        thread says so but the 「답변 대기」 lists and counts kept it -- the
        message has no answer of its own, so the database's predicate cannot
        tell the two apart. The run is the authority for that, so the same
        judgement the thread read draws its cards with
        (:func:`thread_gates.states_of`) decides here which asks have settled,
        and the stores take those message ids back as ``exclude_asks``.
        """
        try:
            rows = threads.open_gate_asks(session=session)
        except Exception:  # noqa: BLE001 - a read that cannot prove a gate closed keeps it
            return set()
        return settled_of(rows)

    def settled_of(rows) -> set:
        """The ids among ``rows`` (open gate asks) whose run no longer waits."""
        states = thread_gates.states_of([r["gate"] for r in rows])
        return {r["id"] for r, waited in zip(rows, thread_gates.still_waited(states)) if not waited}

    def _list_rev(res: dict) -> str:
        """The change cursor of one list answer (claunch-8aw16.9).

        A hash over the answer itself, so nothing that the pane draws can
        change without moving it. Short: it rides every poll's address.
        """
        body = {k: v for k, v in res.items() if k != "rev"}
        raw = json.dumps(body, sort_keys=True, ensure_ascii=False, default=str).encode()
        return hashlib.sha1(raw).hexdigest()[:16]

    def list_cursor(session: str, closed: bool):
        """``(cursor, reused)`` for one session's list poll, from cheap facts
        only (claunch-6vnkx).

        The expensive part of this poll was its first step: every open gate ask
        judged against its run (3.4-6.0 s cold) before the answer could say
        whether anything had changed at all. This cursor is what the answer
        draws, measured without reading a run or assembling a row:

        * the thread store's ``stamp`` -- threads, messages, status, reads,
          favorites -- and :meth:`ThreadStore.list_stamp` for this session:
          the fields the rows draw that leave ``updated_at`` alone on purpose
          (``muted``, the topic fields, ``agent_read``, a guest's
          ``read_seq``), so a mute, a retopic or a read that only moves those
          is still a change the poll reports;
        * the open gate asks' ids and :func:`thread_gates.signature_of` their
          gates -- a gate settles in the run without a thread write, so the
          stamp alone would miss it;
        * the QA link rows ``link`` attaches, the remote guest threads
          ``merge_remote_list`` merges and ``hold_of(session)``.

        An equal cursor is answered "unchanged" only while ``reused`` says
        ``states_of`` would answer every slot from the cache: a slot the cache
        would read again is read, and the answer goes out whole. ``(None,
        False)`` whenever a part cannot be measured -- the caller then falls
        back to the answer hash, as before."""
        try:
            stored = threads.stamp()
            shown = threads.list_stamp(session, closed=closed)
            rows = threads.open_gate_asks(session=session)
            remote = threads.remote_guest_threads(session, closed=closed)
        except Exception:  # noqa: BLE001 - a part that cannot be measured promises nothing
            return None, False
        mark, reused = thread_gates.signature_of([r["gate"] for r in rows])
        if mark is None:
            return None, False
        parts = [session, "1" if closed else "0", stored, shown,
                 ",".join(str(r["id"]) for r in rows), mark,
                 json.dumps(qa_rows(session), sort_keys=True, ensure_ascii=False, default=str),
                 json.dumps(remote, sort_keys=True, ensure_ascii=False, default=str),
                 json.dumps(hold_of(session), sort_keys=True, ensure_ascii=False, default=str)]
        return hashlib.blake2b("|".join(parts).encode(), digest_size=8).hexdigest(), reused

    async def h_list(request):
        session = request.query.get("session") or ""
        if not session:
            return web.json_response({"error": "session is required"}, status=400)
        closed = request.query.get("closed", "1") not in ("0", "false", "no")
        cursor, reused = await asyncio.to_thread(list_cursor, session, closed)
        since = (request.query.get("since") or "").strip('"')
        inm = (request.headers.get("If-None-Match") or "").strip('"')
        # The unchanged poll is answered here, before any run is read and
        # before the rows are assembled (claunch-6vnkx). Only a caller that
        # sends `since` gets the short answer (a caller holding no copy cannot
        # read "unchanged" as "no threads"); `If-None-Match` is the browser's
        # own revalidation and is answered with 304.
        if cursor and reused:
            headers = {"ETag": f'"{cursor}"'}
            if since and since == cursor:
                return web.json_response({"session": session, "rev": cursor, "unchanged": True},
                                         headers=headers)
            if inm and inm == cursor:
                return web.Response(status=304, headers=headers)
        settled = await asyncio.to_thread(settled_gate_asks, session)
        res, err = await call(threads.list, session, closed=closed, exclude_asks=settled)
        if err:
            return err
        await asyncio.to_thread(link, res["threads"], session)
        await asyncio.to_thread(shadow_threads.merge_remote_list, app, res, session, closed=closed)
        # What would hold a message sent to this session *now* (claunch-pb2gk).
        # A post answers with a snapshot at accept time, which goes stale the
        # moment the session wakes and takes the message; the pane reads this
        # every poll so its "waking the session" note can go. Always present,
        # null when nothing is in the way, so a reader can tell "none" from a
        # daemon that does not answer the field.
        res["hold"] = hold_of(session)
        # How many messages one delivery carries (claunch-lzqdw.1.1): the
        # pane words the "skipped" chip's tooltip with it, so the number the
        # chip quotes is the constant the carry uses and not a copy of it.
        # An older daemon sends no such field and the pane drops the number.
        res["carry_max"] = CARRY_MAX
        # The poll's answer carries a change cursor (claunch-8aw16.9): the pane
        # sends back the `rev` it holds and a poll that finds nothing changed
        # costs a short answer instead of the whole list. The cursor is
        # :func:`list_cursor` -- every part of the answer is in what it hashes,
        # so nothing the pane draws can change without moving it, and a
        # deletion (the store does delete threads) is a change like any other:
        # the client replaces its copy instead of merging rows, so no tombstone
        # is needed here. A request without `since` (or with a stale one) still
        # gets the full answer, byte for byte as before, plus `rev`
        # (claunch-6vnkx: the value is measured from cheap facts, so the cheap
        # judgement and the cursor the client sends back are the same one).
        #
        # The short answer itself was given above, before `settled_gate_asks`
        # and the rows. The two checks below are the fallback: a cursor that
        # could not be measured (`cursor` is None) keeps the answer-hash rule,
        # and a cached-slot miss still answers 304 when the client's own copy
        # is this answer.
        rev = cursor or _list_rev(res)
        headers = {"ETag": f'"{rev}"'}
        if since and since == rev and not cursor:
            return web.json_response({"session": session, "rev": rev, "unchanged": True},
                                     headers=headers)
        if inm and inm == rev and not cursor:
            return web.Response(status=304, headers=headers)
        res["rev"] = rev
        return web.json_response(res, headers=headers)

    @shared_reads.shared("threads-rail")
    async def h_rail(request):
        """The dashboard's thread rail: every session's reply cards and the
        asks a nudge went out for (claunch-628aj).

        Built from the whole thread store -- 1.4 MB on the daemon that
        measured it, 114-213 ms in-process and a 0.86 s median over HTTP
        because every dashboard polls it. It depends on its own path, its
        query and the store, and on nothing about the caller, so it is served
        through :mod:`daemon.shared_reads`: a write under ``/api/threads`` or a
        nudge tick drops it, and anything else is bounded by its ``max_age`` --
        the 1.5 s ceiling in :data:`shared_reads.PER_NAME_MAX_AGE`, which
        covers the writers that reach the thread store without a request under
        that prefix (a fleet human-step card, an operator conversation, a fleet
        proposal's background post).

        ``?since=`` (claunch-ke84b) is the ``stamp`` of the answer the caller
        holds, and the answer is then only what moved since (`threads.rail`
        says which): the rows of the changed sessions with ``"partial": true``,
        or ``{"unchanged": true, "stamp"}`` when nothing did. Every answer
        carries ``stamp``, so the caller can send it back next poll. The
        query is part of the cache key, so a since-answer is cached beside the
        whole one instead of replacing it.

        ``nudges`` rides the answer whole -- it is small, it says what the
        dashboard draws a nudge card from, and it can move without moving the
        watermark (the nudge clock stamps an ask's own row) -- so an
        ``unchanged`` answer still carries it and the caller applies it to the
        rows it holds."""
        since = (request.query.get("since") or "").strip('"') or None
        res, err = await call(threads.rail, since=since)
        if err:
            return err
        rows = res.get("sessions")
        # The asks a nudge has gone out for, per session (claunch-8aw16.2):
        # the dashboard draws the nudge card from these, beside the reply
        # cards it already draws. Only sessions the rail already lists take
        # them -- an ask is an agent message, so its session is in `rows`;
        # a partial answer carries them top-level for the rows it does not.
        # A failed read says so (`nudges_error`) instead of answering with no
        # nudges: the dashboard takes a card down for an ask missing from the
        # answer, and a read error is not the ask having settled.
        # A card for a session that has ended is not shown (claunch-dq4e5):
        # the same lookup the nudge clock uses, so the tick and the rail agree
        # on which sessions have ended. Without a manager both stay ``None``
        # and every nudged ask keeps its card, as before.
        from . import ask_nudge
        nudges, nerr = await call(
            threads.rail_nudges,
            category_of=ask_nudge.session_categories(manager),
            ended_categories=ask_nudge.ENDED_CATEGORIES)
        if not nerr and rows is not None:
            for session, items in (nudges or {}).items():
                if session in rows:
                    rows[session]["nudges"] = items
        out = dict(res)
        out["nudges_error"] = bool(nerr)
        if not nerr:
            out["nudges"] = nudges or {}
        # 1.5 MB on the live daemon, encoded on a cache miss: off the loop, in
        # the bytes ``web.json_response`` wrote (claunch-ay0vd). Compressed when
        # the client accepts it (claunch-d5yp4.1): this answer rode the relay
        # uplink raw on every dashboard tick, and gzip takes it to a fraction
        # of that. The body is the same bytes once the client decodes it.
        from .api import json_response_offloop
        return await json_response_offloop(out, dumps=json.dumps, compress=True)

    async def h_history(request):
        q = request.query
        res, err = await call(threads.history, page=q.get("page") or 1,
                              per_page=q.get("per_page") or thread_store.HISTORY_PAGE,
                              session=q.get("session") or None, status=q.get("status") or None,
                              since=q.get("since") or None,
                              # Per-thread messages in the answer (claunch-8aw16.4):
                              # the feed draws the newest HISTORY_PREVIEW and asks for
                              # one thread's older ones when its card is opened.
                              messages=q.get("messages") or thread_store.HISTORY_PREVIEW)
        return err or web.json_response(res)

    def index_answer(session=None, status=None, since=None) -> dict:
        """The threads page's list, its unchanged poll answered before any run
        is read (claunch-6vnkx).

        The poll used to judge every open gate ask against its run first
        (3.4-6.0 s cold) and only then let ``threads.index`` compare ``since``
        with the store's stamp. That stamp aggregates the threads table, and a
        gate settles in the run without a thread write, so it cannot be the
        whole cursor either: the answer's ``stamp`` is the store's stamp, the
        open gate asks' ids and :func:`thread_gates.signature_of` their gates,
        all measured before anything they cover is read, so a change racing
        this answer moves the next poll's value.

        An equal stamp is answered "unchanged" only while every run slot would
        come from the run-state cache (``reused``): a slot the cache would read
        again -- aged past ``RUN_STATE_MAX_AGE``, dropped, or a read that
        failed -- is read, and the answer goes out whole, as before. The stamp
        does not move for that read, so a run that answers as it did costs
        the client nothing more than that one whole answer."""
        if status not in (None, "", "open", "closed"):
            raise thread_store.ThreadError("status is open or closed")
        stored = threads.stamp()
        try:
            rows = threads.open_gate_asks(session=session)
        except Exception:  # noqa: BLE001 - a read that cannot prove a gate closed keeps it
            rows = None
        mark, reused = (None, False) if rows is None else \
            thread_gates.signature_of([r["gate"] for r in rows])
        ids = ",".join(str(r["id"]) for r in rows or ())
        stamp = hashlib.blake2b(f"{stored}|{ids}|{mark}".encode(), digest_size=8).hexdigest()
        if mark is not None and reused and since and str(since) == stamp:
            return {"unchanged": True, "stamp": stamp}
        settled = settled_of(rows) if rows else set()
        res = threads.index(session=session, status=status, exclude_asks=settled)
        res["stamp"] = stamp
        return res

    async def h_index(request):
        q = request.query
        res, err = await call(index_answer, session=q.get("session") or None,
                              status=q.get("status") or None, since=q.get("since") or None)
        return err or web.json_response(res)

    def fork_blocked(name: str) -> str:
        """Why a thread cannot be started in a quick-fork of ``name``: "" when
        it can (claunch-uaxp8).

        The same facts :func:`daemon.api.stage_quick_fork` refuses on -- its
        own words, through ``api.quick_fork_blocked``, so the offer and the
        refusal cannot drift apart -- asked *before* the thread is written so
        a refusal costs neither a thread nor a fork. The pane's checkbox asks
        the same question through ``GET /api/threads/forkable``.
        """
        from . import api as api_mod

        try:
            session = manager.get(name)
        except Exception:  # noqa: BLE001 -- no such session
            return f"no session {name!r} on this daemon"
        why = api_mod.quick_fork_blocked(session, name)
        if why:
            return why
        try:
            report = manager.spawn_capabilities(name)
        except Exception:  # noqa: BLE001 -- the report is advice; the spawn gate is the authority
            report = {}
        blocked = list(report.get("blocked_by") or [])
        return "; ".join(blocked)

    async def open_forked(request, target: str, body: dict, images, files, owner_side: str = FORK_OWNER_COPY,
                          quote=None):
        """Open a thread in fork mode (claunch-uaxp8). ``(res, error_response)``.

        ``owner_side`` is which of the two owns it (claunch-x0q1f): the copy,
        with ``target`` as its guest (``"copy"``, the default), or ``target``
        itself, with the copy as its guest (``"origin"``). Either way the two
        rows are written in one transaction and the copy's opening task says
        which seat it holds.

        The thread is written FIRST, under the name the fork will carry: the
        owner must exist in the store before the session does, because the
        fork's opening task names the thread. The name is chosen from the
        sessions this daemon knows and handed to the spawn, so a takeover of
        the same name is refused there (409) rather than reused. When the fork
        refuses, the thread written for it goes too -- by id, so a second fork
        that raced for the same name keeps its own.
        """
        from . import api as api_mod, handoff as handoff_mod

        name = handoff_mod.fork_name(target, {s.sdef.name for s in manager.list()})
        copy_owns = owner_side == FORK_OWNER_COPY
        owner, guest = (name, target) if copy_owns else (target, name)
        res, err = await call(threads.open, thread_store.USER, owner, body.get("title"), body.get("text"),
                              images=images, files=files, guest=guest, quote=quote,
                              muted=body.get("muted") or False)
        if err:
            return None, err
        tid = res["thread"]["id"]
        task = fork_task(tid, target, copy_owns)
        try:
            forked = await api_mod.stage_quick_fork(request, target, {"name": name, "task": task})
        except api_mod.QuickForkError as exc:
            await asyncio.to_thread(threads.delete_thread, tid)
            return None, web.json_response({"error": str(exc)}, status=exc.status)
        except Exception:
            # Every refusal stage_quick_fork knows is a QuickForkError above;
            # anything else is the daemon breaking, and the thread it opened
            # must not outlive that. The fork itself is left alone: killing a
            # half-staged copy is not this route's decision to make.
            await asyncio.to_thread(threads.delete_thread, tid)
            raise
        res["fork"] = {"session": name, "origin": target, "thread": tid, "owner": owner_side,
                       "marker": forked.get("marker"), "forked_at": forked.get("forked_at")}
        if forked.get("warnings"):
            res["fork"]["warnings"] = forked["warnings"]
        return res, None

    async def h_open(request):
        body = await body_of(request)
        actor = actor_of(request, body)
        target = actor if actor != thread_store.USER else str(body.get("to") or "")
        if not target:
            return web.json_response({"error": "to is required: the session the thread is with"}, status=400)
        if not known(target):
            return web.json_response({"error": f"no session {target!r} on this daemon"}, status=404)
        forking = body.get("fork") in (True, "true", "1", 1)
        owner_side = str(body.get("fork_owner") or FORK_OWNER_COPY).strip()
        if owner_side not in FORK_OWNERS:
            return web.json_response(
                {"error": f"fork_owner must be one of {', '.join(FORK_OWNERS)}, not {owner_side!r}"}, status=400)
        if body.get("fork_owner") not in (None, "") and not forking:
            return web.json_response(
                {"error": "fork_owner says who owns a forked thread; it needs fork: true"}, status=400)
        # A thread started FROM a message (claunch-vkkmp.1.1.1): `from` names
        # the message, and the copy of what it said rides the thread so both
        # screens draw the box without reading the source again. The id is
        # checked against the thread that should hold it -- a quote that
        # names no message there is refused, never stored as a dangling one.
        source_quote = None
        source = body.get("from")
        if source not in (None, "", {}):
            if not isinstance(source, dict):
                return web.json_response(
                    {"error": "from must be an object: {thread, message}"}, status=400)
            stid = str(source.get("thread") or "").strip()
            smid = str(source.get("message") or "").strip()
            if not stid or not smid:
                return web.json_response(
                    {"error": "from needs both thread and message: the message the new thread is about"},
                    status=400)
            try:
                src = await asyncio.to_thread(threads.get, stid)
            except thread_store.ThreadError:
                return web.json_response({"error": f"no thread {stid!r}"}, status=404)
            origin = await asyncio.to_thread(threads.by_mid, stid, smid)
            if origin is None:
                return web.json_response(
                    {"error": f"thread {stid} holds no message {smid!r}"}, status=400)
            source_quote = quote_record(src, origin)
        qid = body.get("qa")
        if forking:
            # A fork hands the thread to a session that does not exist yet.
            # Two things the plain route allows are refused here: an agent
            # opening it (that would move the thread out of its own pane, and
            # a quick fork of itself is deep_think's job), and a QA link (the
            # question belongs to the origin; the thread will belong to the
            # copy). Neither is dropped silently.
            if actor != thread_store.USER:
                return web.json_response(
                    {"error": "fork is the user's: a session opens threads in its own conversation, "
                              "it does not copy itself into one"}, status=400)
            if qid:
                return web.json_response(
                    {"error": f"a thread about QA question {qid} cannot be forked: the question "
                              f"belongs to {target} and the thread would belong to the copy"}, status=400)
            why = await asyncio.to_thread(fork_blocked, target)
            if why:
                return web.json_response({"error": why}, status=400)
        elif qid:
            q = await asyncio.to_thread(question_of, str(qid))
            if q is None:
                return web.json_response({"error": f"no QA question {qid!r}"}, status=404)
            if q["session"] != target:
                return web.json_response(
                    {"error": f"question {qid} belongs to session {q['session']}, not {target}"}, status=400)
        else:
            # No explicit link: a question id in the title (or the first
            # message) is the subject when it names one of the session's
            # questions (claunch-236ei).
            rows = await asyncio.to_thread(qa_rows, target)
            qid = talk_links.subject_in(body.get("title"), body.get("text"), rows)
        images, files, err = await keep_attachments(body)
        if err:
            return err
        if forking:
            res, err = await open_forked(request, target, body, images, files, owner_side, quote=source_quote)
        else:
            res, err = await call(threads.open, actor, target, body.get("title"), body.get("text"), qa=qid,
                                  images=images, files=files, quote=source_quote,
                                  muted=body.get("muted") or False)
        if err:
            await unkeep_attachments(images, files)
            return err
        # A forked thread's owner is whichever side the user picked -- the
        # copy by default, not the session the request named: the link and
        # the typed block follow the owner.
        owner = res["thread"]["session"]
        await asyncio.to_thread(link, [res["thread"]], owner)
        if actor == thread_store.USER and res["message"]:
            mentions = await asyncio.to_thread(mentions_in, res["thread"], res["message"])
            fork = res.get("fork") or {}
            note = (fork_origin_note(fork["session"])
                    if fork.get("owner") == FORK_OWNER_ORIGIN else "")
            tell(res, owner, user_wrote_text(res["thread"], res["message"], opened=True, mentions=mentions,
                                             note=note),
                 notice=notice_id(res["thread"], res["message"]), thread=res["thread"]["id"])
        return web.json_response(res)

    async def h_forkable(request):
        """Whether a thread may be started in a fork of this session, and why
        not -- what the pane's checkbox is drawn from (claunch-uaxp8)."""
        session = request.query.get("session") or ""
        if not session:
            return web.json_response({"error": "session is required"}, status=400)
        why = await asyncio.to_thread(fork_blocked, session)
        return web.json_response({"session": session, "ok": not why, "why": why})

    async def h_read(request):
        q = request.query
        body = await optional_body_of(request)
        # mark_read=1: this read is the person reading the thread in the
        # dashboard's thread panel, so it moves the thread's user read
        # position and the timeline closes what it has now seen (th-e526d4).
        # Fetches that are not that read -- an agent's context fetch, the
        # timeline's own thread page, a resend -- leave it alone, and an agent
        # that asked for it is refused: an agent's read is not the person's.
        mark = str(q.get("mark_read") or "").lower() in ("1", "true", "yes")
        unread = str(q.get("unread") or "").lower() in ("1", "true", "yes")
        reader = q.get("reader") or thread_store.USER
        mark_refused = mark and actors.for_request(request, body).get("kind") != actors.USER
        # The page and everything drawn on it in one hop (claunch-jh22y): the
        # pointer check, the read, its replies' origins, the gate cards, the
        # embed cards and the thread's QA links.
        try:
            pointer, res, refused = await hop(
                "read", read_page, request.match_info["id"], reader,
                {"after": q.get("after") or 0, "before": q.get("before") or None,
                 "limit": q.get("limit") or thread_store.PAGE, "mark_read": mark,
                 "unread": unread, "context": q.get("context") or 0, "tail": q.get("tail") or 0},
                mark_refused)
        except thread_store.ThreadError as exc:
            return store_error(exc)
        if refused:
            return web.json_response({"error": "mark_read is the person's read"}, status=403)
        if pointer:
            out = {k: q[k] for k in ("after", "before") if q.get(k)}
            for key in ("limit", "context", "tail"):
                if q.get(key):
                    try:
                        out[key] = int(q[key])
                    except ValueError:
                        return web.json_response({"error": f"{key} must be a number"}, status=400)
            if unread:
                out["unread"] = True
            return await shadow_threads.relay_guest(app, q["reader"], pointer, "/peer/shadow/guest/read", out)
        return web.json_response(res)

    async def h_ask(request):
        """The agent's ask in one of its threads (thread_ask MCP tool,
        claunch-etw0s): kind 'ask', the user answers in the pane. Nothing is
        typed into the session for its own ask.

        ``gate`` (claunch-1kd6q) posts an open gate of this session's own run
        instead of a free-form question: the text, type and choices come from
        the run, the entry keeps the gate's reference, and answering it applies
        the person's decision to the run through the same path the run panel
        uses (daemon/thread_gates.py). ``scope`` (claunch-sfyz8) names a child
        session instead, so a parent hands a waiting child's question to the
        person here; the child must be one ``flow_gates`` lists for it."""
        body = await body_of(request)
        actor = actor_of(request, body)
        tid = request.match_info["id"]
        err = await asyncio.to_thread(operator_thread, tid)
        if err:
            return err
        if actor == thread_store.USER:
            return web.json_response({"error": "session is required: a session asks, the user answers"},
                                     status=400)
        try:
            t = await asyncio.to_thread(threads.get, tid)
        except thread_store.ThreadError as exc:
            # call() maps store errors, but this read sits outside it; without
            # the mapping an unknown thread's ask dies as a 500 (claunch-etw0s
            # rework, reviewer s1389-rev).
            return web.json_response({"error": str(exc)}, status=exc.status)
        if actor != t["session"]:
            return web.json_response(
                {"error": "a session asks in its own thread; a guest advises and does not ask"}, status=403)
        gate_spec = body.get("gate")
        gate = None
        if gate_spec:
            if body.get("text") or body.get("type") or body.get("choices"):
                return web.json_response(
                    {"error": "a gate ask takes its text and options from the run: give 'gate' alone"},
                    status=400)
            try:
                spec = gate_spec
                scope = str(body.get("scope") or body.get("child") or "").strip()
                if scope and isinstance(gate_spec, str):
                    spec = {"gate": gate_spec, "scope": scope}
                children = await asyncio.to_thread(thread_gates.children_of, manager, actor)
                gate = await asyncio.to_thread(thread_gates.resolve, actor, spec,
                                               cwd=str(body.get("cwd") or "") or None,
                                               children=children)
                text, kind, choices = thread_gates.render(gate)
            except thread_store.ThreadError as exc:
                return web.json_response({"error": str(exc)}, status=exc.status)
        else:
            try:
                text = _ask_text(body.get("text"))
                kind, choices = _ask_kind(body)
            except thread_store.ThreadError as exc:
                return web.json_response({"error": str(exc)}, status=exc.status)
        settled = await asyncio.to_thread(settled_gate_asks, actor)
        if await asyncio.to_thread(threads.open_asks, actor, exclude=settled) >= thread_store.MAX_OPEN_ASKS:
            return web.json_response(
                {"error": f"{thread_store.MAX_OPEN_ASKS} unanswered asks; wait for the user before asking more"},
                status=400)
        data = {"type": kind, "choices": choices, "answer": None,
                "nudge": thread_store.new_nudge(time.time())}
        if gate is not None:
            data["gate"] = gate
        res, err = await call(threads.post, actor, tid, text, kind="ask", data=data)
        if err:
            return err
        await asyncio.to_thread(link, [res["thread"]], res["thread"]["session"])
        return web.json_response(res)

    async def h_nudge_stop(request):
        """The user stops an ask's nudges (claunch-8aw16.2).

        The ask keeps waiting for its answer; it just stops telling the person
        again every 30, 30, 60 ... minutes. The mark lands on the entry, so a
        daemon restart keeps it. Only the user stops them, as only the user
        answers -- an ask already answered or withdrawn is a conflict, since
        there is nothing left to nudge."""
        body = await body_of(request)
        actor = actor_of(request, body)
        tid, seq = request.match_info["id"], request.match_info["seq"]
        err = await asyncio.to_thread(operator_thread, tid)
        if err:
            return err
        if actor != thread_store.USER:
            return web.json_response({"error": "only the user stops an ask's nudges"}, status=403)
        try:
            seq = int(seq)
        except (TypeError, ValueError):
            return web.json_response({"error": "seq must be an integer"}, status=400)
        msg, err = await call(threads.stop_nudge, actor, tid, seq)
        if err:
            return err
        return web.json_response({"message": msg})

    async def h_answer(request):
        """The user's answer to the agent's ask (the threads pane): recorded
        on the entry and typed into the owning session.

        A gate entry (claunch-1kd6q) is answered in the run as well: the same
        calls the run panel makes apply the decision first, so a press on a
        gate that closed in the meantime is refused with the run's reason and
        nothing is recorded on the entry.

        The run is applied before the entry is written, so that order inverts
        for a store failure: the run took the answer but the entry could not
        say so (claunch-1kd6q.2). That path is retried once and then answered
        as ``recorded: false`` with the run's receipt, so a press is never
        reported as lost when the run has it -- the pane's next read annotates
        the card from the run and stops offering buttons."""
        body = await body_of(request)
        actor = actor_of(request, body)
        tid, seq = request.match_info["id"], request.match_info["seq"]
        err = await asyncio.to_thread(operator_thread, tid)
        if err:
            return err
        if actor != thread_store.USER:
            return web.json_response({"error": "only the user answers an ask"}, status=403)
        try:
            seq = int(seq)
        except (TypeError, ValueError):
            return web.json_response({"error": "seq must be an integer"}, status=400)
        receipt = None
        gate = None
        try:
            t = await asyncio.to_thread(threads.get, tid)
            row = await asyncio.to_thread(threads.entry, tid, seq)
        except thread_store.ThreadError as exc:
            return web.json_response({"error": str(exc)}, status=exc.status)
        data = (row or {}).get("data") or {}
        if isinstance(data.get("gate"), dict):
            gate = data["gate"]
        if gate is not None and not ((data.get("answer") or {}).get("at")):
            decision = body.get("decision")
            try:
                _gate_answer_check(data, decision, body.get("text"))
                receipt = await asyncio.to_thread(thread_gates.apply, gate,
                                                  None if decision in (None, "") else str(decision),
                                                  body.get("text"))
            except thread_store.ThreadError as exc:
                return web.json_response({"error": str(exc)}, status=exc.status)
        msg = None
        if receipt is not None:
            failure = None
            for _attempt in (1, 2):
                try:
                    msg = await asyncio.to_thread(
                        threads.answer, actor, tid, seq, decision=body.get("decision"),
                        text=body.get("text"), gate_result=receipt)
                    failure = None
                    break
                except thread_store.ThreadError as exc:
                    failure = exc
            if failure is not None:
                return web.json_response(
                    {"recorded": False, "run_applied": True, "gate_result": receipt,
                     "error": f"the run took this answer, but recording it on the entry "
                              f"failed: {failure}"})
        else:
            msg, err = await call(threads.answer, actor, tid, seq, decision=body.get("decision"),
                                  text=body.get("text"), gate_result=None)
            if err:
                return err
        res = {"message": msg}
        t = await asyncio.to_thread(threads.get, tid)
        tell(res, t["session"], ask_answered_text(t, msg),
             notice=notice_id(t, msg), thread=tid)
        await asyncio.to_thread(link, [t], t["session"])
        return web.json_response(res)

    async def h_withdraw(request):
        """The user calls off the agent's ask instead of answering it
        (claunch-c6wtt, the pane's 취소 / 재논의 buttons).

        ``kind`` is 'cancel' (drop the question) or 'rediscuss' (drop it and
        ask the asking session to rework it with the user); ``rediscuss``
        takes the note. The withdrawal is recorded on the entry and typed
        into the owning session as one thread block, so the session stops
        waiting on a question nobody will answer. A gate entry is refused:
        the question is the run's, and only the run panel or its card can
        settle it.

        The session that asked may withdraw it too (claunch-8aw16.14, the
        ``thread_ask_withdraw`` tool), with the reason it no longer matters;
        the store refuses any other session. That withdrawal is quiet (the
        user's decision d-notify): nothing is typed into the session, which
        did it itself, and no notice is raised -- the card turns into a
        withdrawn one and the nudges stop. ``seq`` may be the entry's
        message id (``m-xxxxxxxx``), the only name the MCP tools hand out."""
        body = await body_of(request)
        actor = actor_of(request, body)
        tid, seq = request.match_info["id"], request.match_info["seq"]
        err = await asyncio.to_thread(operator_thread, tid)
        if err:
            return err
        if str(seq).startswith("m-"):
            entry = await asyncio.to_thread(threads.by_mid, tid, seq)
            if entry is None:
                return web.json_response({"error": f"thread {tid} has no ask {seq}"}, status=404)
            seq = entry.get("seq")
        try:
            seq = int(seq)
        except (TypeError, ValueError):
            return web.json_response({"error": "seq must be an integer or a message id"}, status=400)
        msg, err = await call(threads.withdraw, actor, tid, seq,
                              kind=body.get("kind") or "cancel", text=body.get("text"))
        if err:
            return err
        res = {"message": msg}
        t = await asyncio.to_thread(threads.get, tid)
        if actor == thread_store.USER:
            tell(res, t["session"], ask_withdrawn_text(t, msg),
                 notice=notice_id(t, msg, kind="w"), thread=tid)
        await asyncio.to_thread(link, [t], t["session"])
        return web.json_response(res)

    async def h_post(request):
        # Segment times, logged once per post (claunch-7v2e7). The pane draws
        # the sent text only after this handler answers, so the wait a person
        # sees is this handler plus the thread read the pane issues right
        # after it; without the split, a slow post and a slow read look the
        # same from outside. ``marks`` covers the local path (an attachment
        # or operator refusal returns before it is complete) and the log line
        # names each leg in seconds.
        began = time.monotonic()
        leg = began
        marks = []

        def mark(name: str) -> None:
            nonlocal leg
            now = time.monotonic()
            marks.append((name, now - leg))
            leg = now

        body = await body_of(request)
        actor = actor_of(request, body, require_declaration=True)
        shell_req = None
        if body.get("shell") not in (None, ""):
            shell_req, err = shell_request_for(actor, body.get("shell"))
            if err:
                return err
        pointer = await asyncio.to_thread(shadow_threads.remote_pointer, app, actor, request.match_info["id"])
        mark("pointer")
        if pointer:
            if body.get("files") or body.get("embeds"):
                return web.json_response(
                    {"error": "files and embeds do not cross to a thread of another daemon"}, status=400)
            # Images do (claunch-kkcy8): the thread's daemon pulls them.
            image_ids: list = []
            if body.get("images") not in (None, []):
                try:
                    image_ids = thread_images.check(body.get("images"))
                except thread_images.ThreadImageError as exc:
                    return web.json_response({"error": str(exc)}, status=400)
            out = {"text": body.get("text")}
            if shell_req is not None:
                # A shell request crosses as its text form (claunch-ontps):
                # the card's buttons reach this daemon's shell, which the
                # other daemon's pane cannot.
                try:
                    out["text"] = thread_store.shell_request_body(body.get("text"), shell_req)
                except thread_store.ThreadError as exc:
                    return store_error(exc)
            if body.get("work"):
                # A work report (claunch-z9bx5) crosses as its text form: the
                # other daemon keeps the thread, and the card's data is this
                # store's to keep.
                try:
                    out["text"] = thread_store.work_report_body(
                        body.get("text"), thread_store.work_report(body.get("work")))
                except thread_store.ThreadError as exc:
                    return store_error(exc)
            if body.get("link"):
                # A link card (claunch-qssy1) crosses as its text form too: its
                # addresses are this daemon's setting.
                try:
                    out["text"] = thread_store.link_card_body(
                        body.get("text"), thread_store.link_card(body.get("link")))
                except thread_store.ThreadError as exc:
                    return store_error(exc)
            if body.get("reply_to"):
                out["reply_to"] = body["reply_to"]
            if image_ids:
                return await shadow_threads.relay_guest_post(app, actor, pointer, out, image_ids)
            return await shadow_threads.relay_guest(app, actor, pointer, "/peer/shadow/guest/post", out)
        err = await asyncio.to_thread(operator_thread, request.match_info["id"])
        mark("operator")
        if err:
            return err
        if body.get("link"):
            err = await asyncio.to_thread(link_card_refusal, body.get("link"))
            mark("link_card")
            if err:
                return err
        images, files, err = await keep_attachments(body)
        mark("attachments")
        if err:
            return err
        res, err = await call(threads.post, actor, request.match_info["id"], body.get("text"), images=images,
                              files=files, reply_to=body.get("reply_to"), embeds=body.get("embeds"),
                              work=body.get("work"), shell=shell_req, link=body.get("link"))
        mark("store")
        if err:
            await unkeep_attachments(images, files)
            return err
        t = res["thread"]
        await asyncio.to_thread(link, [t], t["session"])
        mark("link")
        if actor == thread_store.USER:
            if shadow_threads.remote_guests(t):
                await asyncio.to_thread(tell_user_message, res, t, ask_qa=body.get("ask_qa") is True)
            else:
                tell_user_message(res, t, ask_qa=body.get("ask_qa") is True)
        elif res.get("as") == thread_store.GUEST:
            route = await asyncio.to_thread(session_mentions, t, res["message"], actor)
            if t["session"] in route["targets"]:
                tell(res, t["session"],
                     with_recipients(guest_wrote_text(t, res["message"], actor),
                                     recipients_line(t, route["targets"], t["session"], actor)),
                     thread=t["id"])
            await asyncio.to_thread(mention_delivery, res, t, actor, guest=True, route=route)
        else:
            await asyncio.to_thread(mention_delivery, res, t, actor, guest=False)
        mark("deliver")
        answer = web.json_response(res)
        mark("encode")
        # Which declaration the request brought, and how it authenticated, so
        # a wrong author can be traced to a sending path afterwards
        # (claunch-lgpaw). The message body is not logged.
        headers = request.headers
        log.info("threads.post timing thread=%s actor=%s actor_header=%s session_header=%s auth=%s total=%.3fs %s",
                 request.match_info["id"], actor,
                 "yes" if headers.get(actors.HEADER) else "no",
                 "yes" if headers.get(actors.SESSION_HEADER) else "no",
                 request.get(actors.AUTH_VIA_KEY) or "none",
                 time.monotonic() - began,
                 " ".join(f"{name}={seconds:.3f}" for name, seconds in marks))
        return answer

    async def resend_or_revert(request, *, reverted: bool):
        """Re-type one user message into the sessions its mentions name
        (claunch-tpbqz). The pane offers this for a message the daemon
        accepted but whose typing never reached the harness (a hung process,
        a daemon restart): acceptance happened, so the post's answer said
        delivered, and the loss leaves no other trace. The block is rebuilt
        from the stored message and delivered down the same route as the
        original post. A revert marks the message ``reverted_at`` and rides
        the resent block with a note telling the session to disregard the
        earlier copy -- deleting words already typed into a context is not
        possible, so the mark plus the note is the whole revert."""
        body = await body_of(request)
        actor = actor_of(request, body)
        tid = request.match_info["id"]
        err = await asyncio.to_thread(operator_thread, tid)
        if err:
            return err
        if actor != thread_store.USER:
            return web.json_response({"error": "only the user resends or reverts a message"}, status=403)
        try:
            seq = int(request.match_info["seq"])
        except (TypeError, ValueError):
            return web.json_response({"error": "seq must be an integer"}, status=400)
        # reader=USER: a resend is not a read, and no cursor may move for it.
        res, err = await call(threads.read, tid, after=seq - 1, limit=1, reader=thread_store.USER)
        if err:
            return err
        msg = (res.get("messages") or [None])[0]
        if not msg or msg["seq"] != seq:
            return web.json_response({"error": f"thread {tid} has no message {seq}"}, status=404)
        if msg["author"] != thread_store.USER:
            return web.json_response(
                {"error": f"message {seq} is {msg['author']}'s; only a user's message can be resent or reverted"},
                status=403)
        t = res["thread"]
        # The mark lands first: a delivery that raises must not lose it.
        updated, err = await call(threads.record_delivery, t["session"], seq, resent=True, reverted=reverted)
        if err:
            return err
        await asyncio.to_thread(link, [t], t["session"])
        # ``call`` attaches paths only to a ``{"message": ...}`` envelope, and
        # ``record_delivery`` returns the message itself -- so the block
        # rebuilt below read images with no ``path`` (a 500 on every resend of
        # an image message) and ``_file_lines`` dropped the attachment lines
        # without a word (claunch-sp0ut).
        await asyncio.to_thread(thread_images.attach, updated)
        await asyncio.to_thread(uploads.attach, updated)
        out = {"message": updated}
        # This attempt gets its own notice id: a resend to an exited session
        # must land in the durable queue even when the original notice (or a
        # previous attempt) already settled -- thread_notices.queue() dedupes
        # on a record with the same id existing at all. The resent_at list
        # grew above, so its length is unique per attempt.
        nid = f"{tid}:m{seq}:r{len((updated.get('data') or {}).get('resent_at') or [])}"
        await asyncio.to_thread(tell_user_message, out, t, note=REVERT_NOTE if reverted else "",
                                notice=nid)

        def queued(name: str) -> bool:
            return any(r["notice"] == nid for r in thread_notices.pending(name))

        # hold must not call a queue entry what the journal does not hold: an
        # exited target whose notice did not get in says so.
        if out.get("hold") == "exited" and not queued(t["session"]):
            out["hold"] = "exited-unqueued"
        for name, why in list((out.get("guests_hold") or {}).items()):
            if why == "exited" and not queued(name):
                out["guests_hold"][name] = "exited-unqueued"
        return web.json_response(out)

    async def h_resend(request):
        return await resend_or_revert(request, reverted=False)

    async def h_revert(request):
        return await resend_or_revert(request, reverted=True)

    def status_route(status: str):
        async def handler(request):
            body = await body_of(request)
            err = await asyncio.to_thread(operator_thread, request.match_info["id"])
            if err:
                return err
            res, err = await call(threads.set_status, actor_of(request, body), request.match_info["id"], status)
            if err:
                return err
            await asyncio.to_thread(link, [res["thread"]], res["thread"]["session"])
            return web.json_response(res)
        return handler

    def author_cwd(author) -> str:
        """The checkout of the session that wrote a message, ``""`` when the
        author is no session this daemon runs (the person, a remote guest)."""
        try:
            return str(manager.get(str(author or "")).sdef.cwd or "")
        except Exception:  # noqa: BLE001 -- no such session: no board
            return ""

    async def h_link_recheck(request):
        """``POST /api/threads/{id}/messages/{mid}/link-recheck``
        (claunch-qssy1.2): a person's 「다시 확인」 on link card ``mid`` --
        the card's gds6 status is read now and recorded as the status clock
        records it (a new status moves the thread, an answer sends the
        one-time notice). Answers ``{result, card, checked_at}``: ``result``
        is ``changed``, ``unchanged`` or ``unknown`` (gds6 does not know the
        screen), ``card`` the link card as a read draws it.

        Only the person presses it (403 for an agent or a bearer request).
        It never waits: a server table not built yet is a 503 at once
        (claunch-5ms4g's cold wait is the post's only), a workspace with no
        server a 503, an unreachable gds6 a 502 with the card unchanged. The
        same card is read at most once per ``RECHECK_GAP`` seconds: a press
        sooner is a 429 with ``retry_after``."""
        from .. import thread_cards_gds6, thread_link_cards
        from . import link_card_clock
        body = await body_of(request)
        actor = actors.for_request(request, body)
        if actor.get("kind") != actors.USER or request.get(actors.AUTH_VIA_KEY) == actors.AUTH_BEARER:
            return web.json_response({"error": "a link card's recheck is the person's, from the dashboard"},
                                     status=403)
        tid, mid = request.match_info["id"], request.match_info["mid"]
        try:
            row = await asyncio.to_thread(threads.link_card_row, tid, mid)
        except thread_store.ThreadError as exc:
            return store_error(exc)
        if row is None:
            return web.json_response({"error": f"message {mid} of {tid} is no link card"}, status=404)
        clock = app.get("link_card_clock")
        if clock is None:
            return web.json_response({"error": "이 데몬에서 링크 카드 상태 확인이 돌고 있지 않다"}, status=503)
        ws = str(row["card"].get("workspace") or "")
        server, why = await asyncio.to_thread(thread_link_cards.server_for, ws, 0.0)
        if not server:
            if why == thread_cards_gds6.COLD_WHY:
                why = "gds6 서버 목록을 읽는 중이다: 잠시 뒤 다시 확인한다"
            return web.json_response({"error": why}, status=503)
        wait = clock.claim_recheck(f"{tid}/{mid}")
        if wait > 0:
            secs = max(1, int(wait + 0.999))
            return web.json_response({"error": f"이 카드는 {secs}초 뒤에 다시 확인할 수 있다",
                                      "retry_after": secs}, status=429, headers={"Retry-After": str(secs)})
        out = await asyncio.to_thread(clock.check_one, row, server)
        if out["result"] == "unreachable":
            return web.json_response({"error": f"gds6에 닿지 못했다: {out.get('why') or ''}".rstrip(": "),
                                      "result": "unreachable"}, status=502)
        msg = await asyncio.to_thread(threads.by_mid, tid, mid)
        messages = [msg] if msg else []
        await asyncio.to_thread(thread_link_cards.attach_links, messages, 0.0)
        card = ((messages[0].get("data") or {}).get("link_card") if messages else None) or row["card"]
        return web.json_response({"result": out["result"], "card": card,
                                  "checked_at": link_card_clock._now_iso()})

    async def h_card_action(request):
        """``POST /api/threads/{id}/messages/{mid}/cards/{n}`` (claunch-gi2ru):
        a person's click on the ``n``-th embed card of message ``mid`` --
        ``{action, ...}`` handed to that card kind's declared action, which
        records it at the original (a gds6 decision's pick).

        Only the person acts here: a request an agent sends (the actor
        headers, a body ``session``) or a bearer request is refused 403. A
        card whose kind declares no action is a 400. The thread keeps no copy
        of what the action wrote: the answer carries the card as it reads
        now, and the next read resolves it again."""
        body = await body_of(request)
        actor = actors.for_request(request, body)
        if actor.get("kind") != actors.USER or request.get(actors.AUTH_VIA_KEY) == actors.AUTH_BEARER:
            return web.json_response({"error": "a card's action is the person's, from the dashboard"},
                                     status=403)
        tid, mid = request.match_info["id"], request.match_info["mid"]
        try:
            n = int(request.match_info["n"])
        except ValueError:
            return web.json_response({"error": "the card index must be a number"}, status=400)
        try:
            msg = await asyncio.to_thread(threads.by_mid, tid, mid)
        except thread_store.ThreadError as exc:
            return store_error(exc)
        refs = (msg or {}).get("embeds") or []
        if msg is None or not 0 <= n < len(refs):
            return web.json_response({"error": f"message {mid} of {tid} has no card {n}"}, status=404)
        kind = thread_cards.kind_of(refs[n])
        if kind is None or kind.action is None:
            return web.json_response({"error": f"a {kind.name if kind else 'unknown'} card has no action"},
                                     status=400)
        ref = refs[n]
        if kind.name == thread_cards_gds6stop.NAME:
            # The board a stop's STOPPED note goes to is the daemon's to name:
            # the checkout of the session that posted the card, never a path
            # the embed carries (px83d review b).
            ref = thread_cards_gds6stop.with_board(ref, author_cwd(msg.get("author")))
        status, answer = await asyncio.to_thread(kind.action, app, ref, body, gds6_person())
        # A kind whose reference carries what the person was shown (a gds6
        # stop card's judgement, claunch-px83d) answers the reference as it
        # is now; the message keeps that one, so the next read and the next
        # press see the same judgement and request id.
        embed = answer.pop("embed", None) if isinstance(answer, dict) else None
        if isinstance(embed, dict):
            try:
                await asyncio.to_thread(threads.set_embed, tid, mid, n, embed)
            except thread_store.ThreadError as exc:
                answer["embed_error"] = str(exc)
        return web.json_response(answer, status=status)

    async def h_title(request):
        body = await body_of(request)
        err = await asyncio.to_thread(operator_thread, request.match_info["id"])
        if err:
            return err
        res, err = await call(threads.rename, actor_of(request, body), request.match_info["id"], body.get("title"))
        if err:
            return err
        await asyncio.to_thread(link, [res["thread"]], res["thread"]["session"])
        return web.json_response(res)

    async def h_topic(request):
        """``POST /api/threads/{id}/topic`` (claunch-f9q9z): what the thread
        is about now, as its agent writes it. ``summary`` empty clears it;
        the title is never changed here."""
        body = await body_of(request)
        err = await asyncio.to_thread(operator_thread, request.match_info["id"])
        if err:
            return err
        res, err = await call(threads.set_topic, actor_of(request, body), request.match_info["id"], body.get("summary"))
        if err:
            return err
        await asyncio.to_thread(link, [res["thread"]], res["thread"]["session"])
        return web.json_response(res)

    #: When the pane last asked each thread's session to refresh its summary
    #: (claunch-f9q9z.1), by thread id: the cooldown above.
    topic_refreshed: dict[str, float] = {}

    async def h_topic_refresh(request):
        """``POST /api/threads/{id}/topic-refresh`` (claunch-f9q9z.1): the
        person pressed the pane's ↻ button and asks the thread's session to
        rewrite its summary. The request is typed into the owner and writes
        no message, so the conversation is not padded with requests and no
        read position moves; the session answers in the thread when it has
        written the summary (or says the current one still holds).

        Only the person: the button is theirs, the block it types says the user
        pressed it, and a session asking for its own thread can write the
        summary directly with ``thread_topic``. A request that comes as an
        agent (the actor header, or a ``session`` in the body) is 403, the way
        an agent's ``mark_read`` and ``favorite`` are.

        A press repeated inside :data:`TOPIC_REFRESH_COOLDOWN` types nothing
        and answers ``again: true`` -- the owner has to read every block, and
        a double press is one request."""
        body = await optional_body_of(request)
        if actors.for_request(request, body).get("kind") != actors.USER:
            return web.json_response(
                {"error": "the topic refresh button is the person's; a session writes the summary "
                          "with thread_topic"}, status=403)
        tid = request.match_info["id"]
        err = await asyncio.to_thread(operator_thread, tid)
        if err:
            return err
        try:
            row = await asyncio.to_thread(threads.get, tid)
        except thread_store.ThreadError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        owner = str(row["session"])
        if thread_store.split_remote(owner):
            return web.json_response(
                {"error": f"thread {tid} is kept on another daemon; its session is told there"},
                status=400)
        now = time.monotonic()
        last = topic_refreshed.get(tid)
        again = last is not None and now - last < TOPIC_REFRESH_COOLDOWN
        if again:
            return web.json_response({"ok": True, "session": owner, "delivered": False, "again": True,
                                      "why": "the same request was typed a moment ago"})
        topic_refreshed[tid] = now
        res: dict = {"ok": True, "session": owner, "again": False}
        tell(res, owner, topic_refresh_text(row), notice=f"{tid}:topic-refresh:{int(now)}", thread=tid)
        return web.json_response(res)

    def mute_route(muted: bool):
        """``POST /api/threads/{id}/mute`` and ``/unmute`` (claunch-1a6ol):
        the owner session or the person turns the thread's notice cards off
        or on. The thread, its list row and its unread marks are unchanged."""
        async def handler(request):
            body = await body_of(request)
            err = await asyncio.to_thread(operator_thread, request.match_info["id"])
            if err:
                return err
            res, err = await call(threads.set_muted, actor_of(request, body), request.match_info["id"], muted)
            if err:
                return err
            return web.json_response(res)
        return handler

    def favorite_route(favorite: bool):
        """``POST /api/threads/{id}/favorite`` and ``/unfavorite``
        (claunch-8aw16.12): the person marks a thread to find it again on the
        threads page. Only the person: a request that comes as an agent (the
        actor header, or a ``session`` in the body) is 403, the way an
        agent's ``mark_read`` is. The id may be a thread of this daemon or a
        remote guest thread it holds a pointer to; any other is 404."""
        async def handler(request):
            body = await body_of(request)
            if actors.for_request(request, body).get("kind") != actors.USER:
                return web.json_response({"error": "a thread's favorite mark is the person's"}, status=403)
            err = await asyncio.to_thread(operator_thread, request.match_info["id"])
            if err:
                return err
            res, err = await call(threads.set_favorite, actor_of(request, body), request.match_info["id"], favorite)
            if err:
                return err
            return web.json_response(res)
        return handler

    async def invite_guest(actor: str, tid: str, guest: str, *, brief=None, preset=None,
                           first_request=None) -> dict:
        """Shared by the HTTP invite and session creation's on_created hook.
        ``brief``/``preset`` set the guest's role (claunch-c6uni).

        ``first_request`` (claunch-8aw16.13) is the ask the inviter writes for
        the guest in the invite box: once the guest is seated it is posted to
        the thread as the inviter's message naming the guest, so the guest is
        typed it as a mention and everyone else reads it in the history. The
        invite block itself does not carry it -- the guest would otherwise
        read the same words twice. Empty text is no first request; an invite
        that seats nobody posts nothing and answers ``first_request_skipped``
        so the typed words are not dropped in silence."""
        ask = str(first_request or "").strip()
        if len(ask) > FIRST_REQUEST_MAX:
            # Checked before the seat: a refused text must not leave a guest
            # behind with no request posted for it.
            raise thread_store.ThreadError(f"first_request is longer than {FIRST_REQUEST_MAX} characters")
        res = await asyncio.to_thread(threads.invite, actor, tid, guest, brief=brief, preset=preset)
        t = res["thread"]
        await asyncio.to_thread(link, [t], t["session"])
        if res["added"]:
            # Its typed position opens at the newest message: the conversation
            # from before it joined was never its to receive, so the first
            # mention does not arrive with the whole thread in front of it
            # (claunch-lzqdw). The position is kept HERE -- this daemon holds
            # the thread, whether the guest is local or on another one -- so a
            # remote guest is seated the same way (the user's request on
            # th-ce0757: no separate rule for a remote daemon).
            await asyncio.to_thread(carry_start, guest, t["id"])
        if res["added"]:
            text = guest_invited_text(t, actor, guest)
            if thread_store.split_remote(guest):
                text += "\n" + remote_guest_note(t)
                await asyncio.to_thread(tell, res, guest, text, thread=t["id"])
            else:
                tell(res, guest, text, thread=t["id"])
            if actor == thread_store.USER:
                res["owner_delivered"] = deliver(t["session"], owner_invited_text(t, guest))
            if ask:
                # Seat first, post second: a mention reaches a guest only once
                # it is one (session_mentions reads thread["guests"]), and the
                # daemon types a guest only through a mention.
                posted = await asyncio.to_thread(post_first_request, actor, t, guest, ask)
                message = posted.get("message") or {}
                res["first_request_message"] = message.get("id") or ""
                res["first_request_delivered"] = bool(
                    (posted.get("guests_delivered") or {}).get(guest))
        elif ask:
            # Nothing was posted, and the inviter is told so: an invite of a
            # session that already is a guest seats nobody, and the words
            # typed in the box must not vanish in silence (parent review,
            # claunch-8aw16.13).
            res["first_request_skipped"] = "already a guest"
        return res

    app["thread_invite"] = invite_guest

    async def parent_channel(parent: str, child: str, *, title=None, text=None,
                             at_spawn: bool = False, muted: bool = True) -> dict:
        """Open (or reuse) ``parent``'s channel into ``child``'s
        conversation and tell both (claunch-pubfq). The caller has checked the
        tree. Shared by the spawn path and ``POST /api/threads/parent-channel``.

        A channel this opens is muted (claunch-1a6ol): it is the machinery's
        plan conversation, not one the person started. A reused channel keeps
        whatever the person set (user decision D2).

        A closed channel is reused but stays closed (claunch-8aw16.16): the
        parent's text is kept in it and shows as new posts; only the person's
        own message reopens it."""
        res = await asyncio.to_thread(threads.open_for_parent, parent, child, title, text, muted=muted)
        t = res["thread"]
        await asyncio.to_thread(link, [t], t["session"])
        if res["created"]:
            res["parent_delivered"] = deliver(parent, parent_channel_guest_text(
                t, parent, at_spawn=at_spawn))
        if not at_spawn:
            # At spawn the child's opening carries its own block (api.py);
            # otherwise the child learns of the channel here, with the
            # parent's first message when there is one.
            note = parent_channel_owner_text(t, parent, at_spawn=False, created=res["created"])
            if res.get("message"):
                note += "\n" + f"{parent} wrote:\n" + "\n".join(
                    "  > " + line for line in (res["message"].get("body") or "").splitlines())
            tell(res, child, note)
        return res

    app["thread_parent_channel"] = parent_channel

    async def h_parent_channel(request):
        """``{child, session: <parent>, title?, text?}``: a parent session's
        own way into its child's conversation. Only an ancestor of ``child``
        may call it (the session tree, ``manager.require_commands``); the user
        has the pane and its invite button instead."""
        body = await body_of(request)
        actor = actor_of(request, body)
        child = str(body.get("child") or "").strip()
        if actor == thread_store.USER:
            return web.json_response({"error": "this route is a parent session's: name it as 'session'"},
                                     status=400)
        if not child or not known(child):
            return web.json_response({"error": f"no session {child!r} on this daemon"}, status=404)
        if not known(actor):
            return web.json_response({"error": f"no session {actor!r} on this daemon"}, status=404)
        try:
            manager.require_commands(actor, child)
        except Exception as exc:  # noqa: BLE001 -- ManagerError: not an ancestor
            return web.json_response({"error": str(exc)}, status=403)
        if actor == child:
            return web.json_response({"error": "a session is not its own parent"}, status=400)
        try:
            # Muted unless the parent asks otherwise (claunch-1a6ol); only a
            # new channel takes it -- see parent_channel.
            muted = thread_store.as_flag(body.get("muted")) if "muted" in body else True
            res = await parent_channel(actor, child, title=body.get("title"), text=body.get("text"),
                                       muted=bool(muted))
        except thread_store.ThreadError as exc:
            return web.json_response({"error": str(exc)}, status=exc.status)
        return web.json_response(res)

    async def h_invite(request):
        body = await body_of(request)
        actor = actor_of(request, body)
        tid = request.match_info["id"]
        err = await asyncio.to_thread(operator_thread, tid)
        if err:
            return err
        guest = str(body.get("guest") or "").strip()
        if guest and thread_store.split_remote(guest):
            why = await asyncio.to_thread(shadow_threads.check_remote_invite, request.app, guest)
            if why:
                return web.json_response({"error": f"cannot invite {guest}: {why}"}, status=404)
        elif guest and not known(guest):
            return web.json_response({"error": f"no session {guest!r} on this daemon"}, status=404)
        try:
            res = await invite_guest(actor, tid, guest, brief=body.get("brief"), preset=body.get("preset"),
                                     first_request=body.get("first_request"))
        except thread_store.ThreadError as exc:
            return web.json_response({"error": str(exc)}, status=exc.status)
        return web.json_response(res)

    async def h_guest_presets(_request):
        """``GET /api/threads/guest-presets`` (claunch-c6uni): the built-in
        role presets the invite form and the guest chips offer."""
        return web.json_response({"presets": guest_brief.catalogue(), "default": guest_brief.REVIEWER,
                                  "max_brief": guest_brief.MAX_BRIEF})

    async def h_guest_brief(request):
        """``POST /api/threads/{id}/guests/{guest}/brief`` ``{brief?, preset?,
        session?}`` (claunch-c6uni): the user or the owner rewrites a guest's
        role. A change is typed into the guest in full; when the user made it,
        the owner is told in one block too. ``changed: false`` (same words)
        tells nobody."""
        body = await body_of(request)
        actor = actor_of(request, body)
        tid, guest = request.match_info["id"], request.match_info["guest"]
        err = await asyncio.to_thread(operator_thread, tid)
        if err:
            return err
        res, err = await call(threads.set_guest_brief, actor, tid, guest,
                              brief=body.get("brief"), preset=body.get("preset"))
        if err:
            return err
        t = res["thread"]
        if res["changed"]:
            text = guest_brief_changed_text(t, guest, actor, res.get("previous") or {})
            if thread_store.split_remote(guest):
                await asyncio.to_thread(tell, res, guest, text, thread=t["id"])
            else:
                tell(res, guest, text, thread=t["id"])
            if actor == thread_store.USER:
                res["owner_delivered"] = deliver(t["session"], owner_brief_changed_text(t, guest))
        return web.json_response(res)

    async def h_uninvite(request):
        body = await body_of(request)
        actor = actor_of(request, body)
        tid, guest = request.match_info["id"], request.match_info["guest"]
        err = await asyncio.to_thread(operator_thread, tid)
        if err:
            return err
        res, err = await call(threads.uninvite, actor, tid, guest)
        if err:
            return err
        t = res["thread"]
        await asyncio.to_thread(link, [t], t["session"])
        if actor != guest:
            remote = thread_store.split_remote(guest)
            if remote:
                res["delivered"] = await asyncio.to_thread(
                    shadow_threads.deliver_remote, request.app, remote[0], remote[1],
                    guest_removed_text(t), t["id"], removed=True)
                res["hold"] = None
            else:
                tell(res, guest, guest_removed_text(t))
        return web.json_response(res)

    async def h_image(request):
        tid, name = request.match_info["id"], request.match_info["name"]
        try:
            path = thread_images.path_of(name)
        except thread_images.ThreadImageError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        if not (await asyncio.to_thread(threads.has_image, tid, name)) or not path.is_file():
            return web.json_response({"error": f"thread {tid} has no image {name}"}, status=404)
        return web.FileResponse(path, headers={
            "Content-Type": thread_images.media_type(name),
            # The name is the file's random id and never names other bytes.
            "Cache-Control": "private, max-age=31536000, immutable",
        })

    async def h_file(request):
        tid, fid, name = request.match_info["id"], request.match_info["fid"], request.match_info["name"]
        if not await asyncio.to_thread(threads.has_file, tid, fid, name):
            return web.json_response({"error": f"thread {tid} has no file {fid}/{name}"}, status=404)
        path = await asyncio.to_thread(uploads.thread_file, fid, name)
        if path is None:
            return web.json_response(
                {"error": f"{name} has expired: thread files are kept {uploads.THREAD_TTL_SECONDS // 86400} days",
                 "expired": True}, status=410)
        return web.FileResponse(path, headers={
            "Content-Type": "application/octet-stream",
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(name),
        })

    shadow_threads.install(app, {
        "threads": threads, "call": call, "link": link, "deliver": deliver, "tell": tell,
        "tell_user_message": tell_user_message, "mention_delivery": mention_delivery,
        "session_mentions": session_mentions, "guest_wrote_text": guest_wrote_text,
        "recipients_line": recipients_line, "with_recipients": with_recipients,
        # claunch-lzqdw: a remote guest is caught up by the same rule a local
        # one is. The calling daemon hands the block over already composed
        # (carry, recipients line and all), because the typed position lives
        # in the store of the daemon that holds the thread -- this one.
        "carry_of": carry_of, "with_carry": with_carry, "carry_advance": carry_advance,
        "delivery_note": delivery_note, "delivery_why": delivery_why,
    })

    r = app.router
    r.add_get("/api/threads", h_list)
    r.add_get("/api/threads/rail", h_rail)
    r.add_get("/api/threads/history", h_history)
    r.add_get("/api/threads/index", h_index)
    r.add_get("/api/threads/forkable", h_forkable)
    r.add_get("/api/threads/guest-presets", h_guest_presets)
    r.add_post("/api/threads", h_open)
    r.add_post("/api/threads/parent-channel", h_parent_channel)
    r.add_get("/api/threads/{id}", h_read)
    r.add_post("/api/threads/{id}/messages", h_post)
    r.add_post("/api/threads/{id}/messages/{seq}/resend", h_resend)
    r.add_post("/api/threads/{id}/messages/{seq}/revert", h_revert)
    r.add_post("/api/threads/{id}/messages/{mid}/cards/{n}", h_card_action)
    r.add_post("/api/threads/{id}/messages/{mid}/link-recheck", h_link_recheck)
    r.add_post("/api/threads/{id}/asks", h_ask)
    r.add_post("/api/threads/{id}/asks/{seq}/answer", h_answer)
    r.add_post("/api/threads/{id}/asks/{seq}/withdraw", h_withdraw)
    r.add_post("/api/threads/{id}/asks/{seq}/nudge-stop", h_nudge_stop)
    r.add_post("/api/threads/{id}/close", status_route("closed"))
    r.add_post("/api/threads/{id}/reopen", status_route("open"))
    r.add_post("/api/threads/{id}/title", h_title)
    r.add_post("/api/threads/{id}/topic", h_topic)
    r.add_post("/api/threads/{id}/topic-refresh", h_topic_refresh)
    r.add_post("/api/threads/{id}/mute", mute_route(True))
    r.add_post("/api/threads/{id}/unmute", mute_route(False))
    r.add_post("/api/threads/{id}/favorite", favorite_route(True))
    r.add_post("/api/threads/{id}/unfavorite", favorite_route(False))
    r.add_post("/api/threads/{id}/guests", h_invite)
    r.add_post("/api/threads/{id}/guests/{guest}/remove", h_uninvite)
    r.add_post("/api/threads/{id}/guests/{guest}/brief", h_guest_brief)
    r.add_get("/api/threads/{id}/images/{name}", h_image)
    r.add_get("/api/threads/{id}/files/{fid}/{name}", h_file)
    return threads


EMBED_EXCERPT = thread_cards.EMBED_EXCERPT
_plan_item_card = thread_cards._plan_item_card


def gds6_person() -> str:
    """The name a dashboard card action records (``person:<OS login>``); see
    :func:`claude_launcher.thread_cards_gds6.person_name` for when to change it."""
    from .. import thread_cards_gds6
    return thread_cards_gds6.person_name()


def resolve_embeds(app, threads, reader: str, messages: list) -> None:
    """Attach the card each embed reference resolves to (claunch-8aw16.10).

    The store keeps references, not copies (the user chose a live reference
    over a snapshot), so the card is built here, on the read path: an edited
    or deleted original shows through, and a thread of another daemon shows
    only what the guest pointer holds -- title and owner session. Each kind
    of card (message, plan item, gds6 decision) declares its own resolve in
    :mod:`claude_launcher.thread_cards` (claunch-gi2ru); a kind that fails
    leaves its cards ``missing`` and the read goes on.

    It is built **only** here, never in the thread list: the list answer is
    hashed into the 8aw16.9 change cursor, and a card that carried a clock or
    changed shape between polls would move that cursor on every poll
    (claunch-8aw16.10 parent note)."""
    thread_cards.resolve_messages(thread_cards.ReadContext(app, threads, reader), messages)
    # A gds6 page link card's addresses come from the live setting
    # (claunch-qssy1): built on the read, like the embed cards above.
    from .. import thread_link_cards
    thread_link_cards.attach_links(messages)
