"""MCP tools for session threads (claunch-doj98).

Thin clients of the daemon's ``/api/threads`` routes. A thread is one
sub-topic of the conversation between the user and this session, held in
the session's threads pane on the dashboard; the daemon keeps the messages
in SQLite. Every call carries ``$CLAUNCH_SESSION``: a session reads and
writes only its own threads.

Images (claunch-euaz6). thread_reply and thread_open take ``images``, paths
of image files on this machine. Each file is read here and staged as its own
raw body (``POST /api/threads/images``, the upload the threads pane uses for
the user's pictures), and the message names the staged ids; the daemon keeps
them with the thread and the pane shows them on the agent's message. Every
file is checked before the first upload, so a bad path posts nothing.

Guests (claunch-p9wes). thread_invite asks another session into one of this
session's threads as a guest, in the role its brief gives it (claunch-c6uni:
a preset or the owner's own words; the default is reviewer and advisor) and
thread_guest_brief rewrites that role later; thread_uninvite removes
it, or -- called by the guest on itself -- leaves. A guest reads and replies
in the thread with the same thread_read / thread_reply, and thread_list
returns the threads it is a guest in apart from its own (guest_threads),
each with how many of the owner's messages it has not read (owner_unread,
claunch-p9wes.1). A guest's session ending is written into each thread as a
system message and typed to its owner as one line.

Message ids and replies (claunch-vkkmp). Every message carries a short id
(``m-xxxxxxxx``): ``thread_read`` reports it as ``id``, and the block typed
into a session shows it. That id is the only name these tools give a message
(claunch-ioter): ``seq``, the store's own cursor, is not in their responses,
and ``thread_read(after=<id>)`` pages from a message by that id. Name a
message to the person by its id -- the number is not on their screen.
``thread_reply(reply_to=...)`` answers one message;
a reply that names no session is delivered to that message's author (the
guest who asked, rather than the thread's owner), and an explicit mention
still wins over that default.

Mentions (claunch-p9wes.1.1). A message body names who it is for with
``@<session>`` or ``@all`` (the owner and every guest). A thread's guests are
not typed into by default -- they read the thread with thread_read -- so a
reply reaches a guest's terminal only by naming it; with no mention the
message goes to the owner alone, as in a thread without guests. A name that
is no participant of the thread is returned in ``unknown_mentions``.
``@user`` (claunch-ikcvw) names the person reading the thread and no
session: it is what a guest writes to answer the user alone, and a message
carrying only ``@user`` is typed into nobody.

Run gates (claunch-1kd6q). ``thread_ask(gate=...)`` posts an open gate of the
asking session's own cflow v2 run -- an ask id or a ``chooser: user`` choice's
instance -- instead of a free-form question. The daemon reads the gate from the
run and draws the question and its buttons; the person's press is applied to the
run through the same calls the run panel makes (``asks.human_approve`` /
``runtime.select`` as a person), and the entry records the run's receipt.

Children's gates (claunch-sfyz8). ``thread_ask(gate=..., scope=<child>)`` posts
the same kind of card for a child session's gate, so a parent hands a waiting
child's question to the person in the thread instead of describing it in prose.
The child must be one ``flow_gates`` lists for the asking session (live, or
held), which is the set that session may already answer; the daemon reads the
gate from the child's own directory, and a read of the thread marks the card
``open``/``answered``/``closed`` from that run, so a gate answered in the header
bar or a notification card stops offering buttons here.

Brief answers (claunch-2ybw3.5). These tools hand back only what the next
step of the conversation uses, because every answer lands in the calling
session's context and is paid again on each later turn. A write answers with
the thread's id and status, the new message's id and the routing the daemon
did (``unknown_mentions``, ``mentions``, ``delivered`` and the like) -- not
the thread's read log (``user_reads``, one row per read the person ever made,
so a long thread's every answer grew with its length), its last message, or
the body just written. ``thread_read`` with no cursor returns the messages
this session has not read plus the ``READ_CONTEXT`` before them; a guest
gets the same from its own read position (``read_seq``), at most
``GUEST_UNREAD`` unread at a time, and the last ``GUEST_TAIL`` on its first
read (claunch-2ybw3.10); ``after``, ``before`` and ``limit`` page the rest.
Each message body comes back cut to ``BODY_PREVIEW`` characters unless the
call asks for ``bodies="full"`` (claunch-trh9f.16), and an answer that left
messages behind carries ``next``, the id to page from.

Carried messages (claunch-lzqdw). A guest is typed only the messages that
name it, so a block may arrive with the messages it was not sent since it
last received one pasted ahead of itself, marked ``Earlier in this thread``
-- at most ten, each quoted with its id, author and time. Anything older is
one line that names ``thread_read``; use it (``after=<the id above>``,
``bodies="full"``) rather than asking for the thread again. The same block
is what a remote guest gets: the rule does not change across daemons.

Every block also carries ``delivery``: one entry per session it was meant
for, ``{"ok": true}`` or ``{"ok": false, "why": "..."}``, the owner and
remote guests alike. Every tool
takes ``full: true`` for the daemon's whole answer. The four counts and
whether an answer is brief by default are daemon settings read on every call
(:data:`SETTINGS`, claunch-2ybw3.16); the constants are their defaults. The daemon's own routes
are unchanged: the threads pane reads them directly.
"""

from __future__ import annotations

import urllib.parse
from pathlib import Path

from . import daemon_client, mcp_rpc, store, thread_link_cards
from .threads import store as thread_store
from .threads.store import WORK_MAX_ITEMS, WORK_MAX_SESSIONS, WORK_STATES
from claude_launcher import request_context

INSTRUCTIONS = """\
Session threads (thread_* tools): answer a "[claunch thread th-... ]" block
with thread_reply there, in markdown. thread_ask asks a simple question or
posts a cflow run gate (qa_ask is for the QA pane); thread_topic states the
thread's subject; thread_work_report posts a work list as a card;
thread_shell_request posts a shell proposal the user must accept as a card;
thread_link_card posts a card that opens a gds6 planner screen.
When the user must act now, alert them in a thread (each message there is a
dashboard notice). Guide: 'mcp-threads' pack.
"""

_TID = {"thread_id": {"type": "string", "description": "thread id (th-xxxxxx)"}}
_FULL = {"full": {"type": "boolean",
                  "description": "return the daemon's whole answer (every thread field, its read log, the "
                                 "message bodies) instead of the brief one (default: the daemon "
                                 "setting thread_reply_brief, on unless changed)"}}

#: A default thread_read (no cursor) shows this many already-read messages
#: before the first unread one, for context.
READ_CONTEXT = 5
#: A guest's first default thread_read (it has read nothing yet): the newest
#: this many messages. A daemon older than the guest's unread window answers
#: every guest read this way.
GUEST_TAIL = 10
#: A guest's later default thread_read: at most this many unread messages per
#: call (plus READ_CONTEXT before them); 'more' says the rest wait for the
#: next call, which continues from the last one returned.
GUEST_UNREAD = 50
#: Characters of the last message thread_list shows per thread.
EXCERPT = 160
#: Characters of each message body a preview thread_read shows
#: (claunch-trh9f.16): paging to check a ``reply_to`` id or to skim a long
#: thread paid for every body in full, so a brief answer cuts them. The full
#: text is one argument away (``bodies="full"``, or ``full=true``).
BODY_PREVIEW = 200
#: The two ``bodies`` values, and the default.
BODIES = ("preview", "full")

#: The four numbers above and the brief default are daemon settings
#: (claunch-2ybw3.16): setting key -> (the constant it defaults to, lowest,
#: highest). :func:`policy` reads them from the settings file on every tool
#: call, so a change made on Settings > Session usage (or with
#: ``claunch daemon config``) applies from the next call with no restart.
#: The constants stay the defaults; ``store.DAEMON_DEFAULTS`` holds the same
#: values. The API (daemon/api.REDUCE_SETTINGS_FIELDS) refuses a value
#: outside these ranges; a hand-edited file's out-of-range value is clamped.
SETTINGS = {
    "thread_read_context": (READ_CONTEXT, 0, 100),
    "thread_guest_tail": (GUEST_TAIL, 1, 500),
    "thread_guest_unread": (GUEST_UNREAD, 1, 1000),
    "thread_list_excerpt": (EXCERPT, 20, 2000),
}
#: Whether an answer is brief when the call passes no ``full``.
BRIEF_KEY = "thread_reply_brief"


def policy(cfg: dict | None = None) -> dict:
    """The thread tool settings in force: ``{key: int, BRIEF_KEY: bool}``.
    An unreadable settings file keeps every default."""
    if cfg is None:
        try:
            cfg = store.daemon_config()
        except Exception:  # noqa: BLE001 - an unreadable config keeps the defaults
            cfg = {}
    out: dict = {}
    for key, (default, low, high) in SETTINGS.items():
        value = cfg.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            value = default
        out[key] = min(high, max(low, int(value)))
    brief = cfg.get(BRIEF_KEY, True)
    out[BRIEF_KEY] = brief if isinstance(brief, bool) else True
    return out


def _full(args: dict, pol: dict) -> bool:
    """A call's ``full`` when it passes one, else the brief default's inverse."""
    if args.get("full") is None:
        return not pol[BRIEF_KEY]
    return bool(args.get("full"))

#: The image types the daemon keeps (daemon/opening_images.TYPES), by the
#: leading bytes of the file: the type is read from the content, so a
#: misnamed file still goes up as what it is.
_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)
#: At most this many images on one message (daemon/opening_images.MAX_IMAGES).
MAX_IMAGES = 10
#: The upload route's ceiling per image (daemon/api.PASTE_IMAGE_MAX_BYTES).
MAX_IMAGE_BYTES = 24 * 1024 * 1024

_IMAGES = {"images": {"type": "array", "items": {"type": "string"},
                      "description": f"paths of image files on this machine (PNG, JPEG, GIF or WebP, at most "
                                     f"{MAX_IMAGES}) to attach to the message -- a screenshot, a chart you "
                                     "rendered; the pane shows them under the text"}}

#: A guest's role on thread_invite / thread_guest_brief (claunch-c6uni).
_BRIEF = {
    "preset": {"type": "string", "enum": ["reviewer", "investigator", "collaborator", "custom"],
               "description": "a built-in role: reviewer (default), investigator, collaborator, or custom "
                              "(your own 'brief')"},
    "brief": {"type": "string",
              "description": "the guest's role in your own words (replaces the preset's text; at most "
                             "4000 characters). Name the owner as {owner} if you like"},
}

TOOLS = [
    {"name": "thread_list",
     "description": "Your threads with the user: id, title, status, the last message, how many user "
                    "and guest messages you have not read (agent_unread), the QA questions each touches "
                    "(links) and its guests. 'guest_threads' lists apart the other sessions' threads you "
                    "were invited into as a guest (reviewer and advisor only), each with 'guest' (who "
                    "invited you, how many messages you have not read, and how many of those the owner "
                    "wrote -- owner_unread). 'asks' lists the asks still waiting for the user (thread, "
                    "title, seq, id, type, choices, text), the same count the 50-card thread_ask bound "
                    "counts; 'choices' are a choice ask's own options, so a card can be answered "
                    "without reading the thread again.",
     "inputSchema": {"type": "object", "properties": {
         "closed": {"type": "boolean", "description": "include closed threads (default false)"}, **_FULL}}},
    {"name": "thread_read",
     "description": "One thread's conversation, oldest first. Marks it read. With no cursor it returns the "
                    "messages you have not read and a few before them (as a guest: from where you "
                    "last read, a bounded number at a time with 'more' saying the rest come next call; the "
                    "newest few on your first read -- the counts are daemon settings, defaults "
                    f"{READ_CONTEXT}, {GUEST_UNREAD} and {GUEST_TAIL}); 'has_older' says whether more precede them. "
                    "Pass before=<message id> "
                    "(with limit) to walk back through older messages, or after=<message id> to get only "
                    "what came after a message you already have; when messages are left over 'more' is true "
                    "and 'next' is the id to pass as the next call's 'after'. A user message may carry "
                    "images: each "
                    "entry of its 'images' has the file's 'path' on this machine -- open it to see the picture. "
                    f"Each body is cut to {BODY_PREVIEW} characters ('body_chars' is its whole length) and a "
                    "note says so; pass bodies=\"full\" (or full=true) for the whole text when you read to "
                    "act on it -- a review opinion, a decision, a plan. "
                    "Name a message by its 'id' ('m-xxxxxxxx'): that is the only id a message has here, and the "
                    "only one the person reading the thread ever sees.",
     "inputSchema": {"type": "object", "properties": {
         **_TID, "after": {"type": ["string", "integer"],
                           "description": "only messages after this one: the id of a message you already have "
                                          "(m-xxxxxxxx), or its integer seq cursor"},
         "before": {"type": "string",
                    "description": "only messages before this one (m-xxxxxxxx), the newest 'limit' of them; "
                                   "'0' is the end of the thread"},
         "limit": {"type": "integer", "description": "at most this many messages (default 500 with after; "
                                                     "with before, the page size)"},
         "bodies": {"type": "string", "enum": list(BODIES),
                    "description": f"how much of each message's text: 'preview' (default) cuts body to its "
                                   f"first {BODY_PREVIEW} characters and adds body_chars, keeping every other "
                                   "field; 'full' returns the whole bodies"},
         **_FULL},
         "required": ["thread_id"]}},
    {"name": "thread_reply",
     "description": "Write a message in one of your threads. The text is GitHub-flavored markdown, "
                    "rendered in the threads pane (lists, code fences, tables, links). Attach pictures "
                    "with 'images' (file paths); a message may be images alone. Name who the message is for "
                    "with @<session> or @all (the thread's owner and every guest): a thread's guests are not "
                    "typed into unless a message names them, and naming a session is how a reply reaches it. "
                    "@user names the person reading the thread and no session: as a guest, write it to answer "
                    "the user alone without typing the message into the owner. "
                    "A name that is no participant of the thread is returned in 'unknown_mentions' and "
                    "delivered to nobody. "
                    "'reply_to' answers one message: pass the id every message carries ('id' in thread_read, "
                    "and 'message: m-xxxxxxxx' in the block typed into your terminal). The reply quotes that "
                    "message and carries its audience: the author of the message it answers AND the sessions "
                    "that message named are typed as well as any name this reply adds, so a reply to a "
                    "message several sessions were mentioned in reaches all of them (reply-all). With no "
                    "mention and no reply it goes to the owner. A name that is no participant is returned in "
                    "'unknown_mentions'; names inside code fences are not mentions. "
                    "Replying to a "
                    "closed thread does NOT reopen it (claunch-8aw16.16): the message is kept, the thread "
                    "stays closed and the answer says so ('stayed_closed'). Only the user's own reply "
                    "reopens a closed thread. Only for the thread's own topic: when the text is about "
                    "another subject than the thread's title, use thread_open for a new thread instead.",
     "inputSchema": {"type": "object", "properties": {
         **_TID, "text": {"type": "string", "description": "the message, in markdown"}, **_IMAGES,
         "embeds": {"type": "array", "items": {"type": "string"},
                    "description": "messages, plan items and gds6 design decisions to embed in this one, "
                                   "as references: 'm-xxxxxxxx', '<th-id>/m-xxxxxxxx', "
                                   "'plan:<session>/<item-id>' or 'gds6:<ws>/<run>/<key>'. "
                                   "Each renders as a card resolved when the thread is read -- an "
                                   "edited original shows through; a thread of another daemon shows "
                                   "title and session only; a card that cannot be resolved still links "
                                   "to its place. A plan item's card names its title, kind and state "
                                   "and links to `#/s/<session>?pane=plan&item=<item-id>`. A gds6 decision's "
                                   "card shows the question, options and recommendation as gds6 holds them "
                                   "now; the person picks an option on the card and the pick is recorded at "
                                   "gds6 (an agent cannot pick; confirming stays on gds6's delivery tab) -- "
                                   "embed it instead of copying the question into thread_ask. The body's "
                                   "plain th-/m- links stay links; embeds are the cards."},
         "reply_to": {"type": "string",
                      "description": "id of the message this one answers (m-xxxxxxxx, from thread_read or the "
                                     "block); a reply that names no session is delivered to that message's "
                                     "author"}, **_FULL},
         "required": ["thread_id"]}},
    {"name": "thread_ask",
     "description": "Ask the user a simple question in one of your threads, answered in the threads "
                    "pane: 'approve' (they approve or deny), 'choice' (they pick one of 'choices'), or "
                    "'text' (they answer freely). Simpler than a QA question (qa_ask): no QA pane "
                    "record, no revisions -- one question, one answer, kept in the thread. The answer "
                    "is typed back to you as a thread block when it comes. The user may also call the "
                    "question off instead of answering it (the pane's 질문 취소 / 재논의 요청): that "
                    "arrives as a block too, saying the ask was withdrawn -- do not act on it as asked. "
                    "'gate' posts an open gate of your own cflow run instead of a free-form question: "
                    "the ask id (ask2-...) from flow_asks, or a chooser 'user' choice's instance from "
                    "flow_status. The question and its buttons come from the run, and the user's press "
                    "answers the run itself -- exactly as the run panel or the notification card does, "
                    "as a person's answer -- so give 'gate' without text/type/choices. "
                    "'scope' names a child session instead, to put a waiting child's gate in front of "
                    "the user here: flow_gates lists the children whose gates you may post.",
     "inputSchema": {"type": "object", "properties": {
         **_TID,
         "text": {"type": "string", "description": "the question, at most 4000 characters"},
         "type": {"type": "string", "enum": ["approve", "choice", "text"],
                  "description": "approve: the user approves or denies (default); choice: the user "
                                 "picks one of 'choices'; text: a free-text answer"},
         "choices": {"type": "array", "items": {"type": "string"},
                     "description": "2..10 nonempty options, each at most 300 characters -- a choice "
                                    "ask only"},
         "gate": {"type": "string",
                  "description": "an open gate of your own run to post instead of a question: its ask "
                                 "id or a user choice's instance"},
         "scope": {"type": "string",
                   "description": "with 'gate': the child session whose gate to post (a live or held "
                                  "child, as flow_gates lists). Omitted, the gate is your own run's"}, **_FULL},
         "required": ["thread_id"]}},
    {"name": "thread_ask_withdraw",
     "description": "Call off one of your own thread_ask questions that no longer needs an answer -- you "
                    "got the answer another way, the work moved elsewhere, the situation changed. Give "
                    "'reason': the user reads it on the card in place of the question. The card turns "
                    "into a withdrawn one (marked as withdrawn by you), its nudges stop, and no notice "
                    "is raised. Refused for an ask already answered, a run gate ask (answer it in the "
                    "run), and an ask of another session's thread.",
     "inputSchema": {"type": "object", "properties": {
         **_TID,
         "message": {"type": "string",
                     "description": "the ask's message id (m-xxxxxxxx, from thread_read or the ask's reply)"},
         "reason": {"type": "string", "description": "why the question no longer matters, one or two lines"},
         **_FULL},
         "required": ["thread_id", "message", "reason"]}},
    {"name": "thread_open",
     "description": "Start a new thread with the user on a sub-topic, optionally with its first message. "
                    "Open one whenever what you have to say has diverged from an existing thread's "
                    "topic. Returns the thread (id).",
     "inputSchema": {"type": "object", "properties": {
         "title": {"type": "string", "description": "the topic, one line"},
         "text": {"type": "string", "description": "first message, in markdown"},
         **_IMAGES,
         "qa": {"type": "string", "description": "the QA question (qa-xxxxxxxx) this thread discusses; "
                                                 "it is linked both ways and shown on its QA card. Omitted, "
                                                 "a single qa-id of yours in the title links it"},
         "muted": {"type": "boolean",
                   "description": "open it muted: its messages put up no notice card for the user (a "
                                  "thread_ask question and a message naming @user still do). For threads "
                                  "the workflow opens by rote (a review report); default false"}, **_FULL},
         "required": ["title"]}},
    {"name": "thread_work_report",
     "description": "Report the work you are watching -- your own items and the ones your children or "
                    "peers hold -- as one card in a thread, instead of a hand-written bullet list. Each "
                    "item is one row: what the work is, its beads issue, the sessions on it, a state from "
                    "a fixed set and a one-line note. The pane draws the rows as a card with the issue and "
                    "sessions as links; readers without the card (a terminal block, a notice, thread_read) "
                    "get the same rows as a markdown list in the message body. The card is the state you "
                    "saw when you wrote it: it does not update, so post a new one when the picture has "
                    "changed, not on a timer. Give 'thread_id' to post in a thread whose topic this "
                    "belongs to, or 'thread_title' to open a new thread for it. 'text' is your own lead "
                    "above the card (what just happened, what the reader should look at); the rows go in "
                    "'items', not in 'text'.",
     "inputSchema": {"type": "object", "properties": {
         **_TID,
         "thread_title": {"type": "string",
                          "description": "instead of thread_id: open a new thread with this title (one "
                                         "line naming the subject) and post the card as its first message"},
         "heading": {"type": "string",
                     "description": "the card's heading, one line (default '작업 현황')"},
         "text": {"type": "string", "description": "your lead above the card, in markdown (optional)"},
         "items": {"type": "array", "minItems": 1, "maxItems": WORK_MAX_ITEMS,
                   "description": f"the rows, at most {WORK_MAX_ITEMS}, in the order to read them",
                   "items": {"type": "object", "properties": {
                       "title": {"type": "string",
                                 "description": "what the work is, one line the user recognises"},
                       "state": {"type": "string", "enum": list(WORK_STATES),
                                 "description": "todo: not started; doing: being worked on; review: in "
                                                "review; waiting: waits on a person or another change; "
                                                "blocked: cannot proceed; landed: merged; done: finished "
                                                "(nothing to merge, or merged and confirmed); stopped: "
                                                "dropped or ended unfinished"},
                       "issue": {"type": "string", "description": "its beads issue id, when it has one"},
                       "sessions": {"type": "array", "items": {"type": "string"},
                                    "description": "session names on it (sNNNN, sNNNN-x; a session of "
                                                   "another daemon as <session>@<daemon>), at most "
                                                   f"{WORK_MAX_SESSIONS}"},
                       "note": {"type": "string",
                                "description": "one line the state does not say: what step it is at, "
                                               "what it waits on, the commit or PR"}},
                       "required": ["title", "state"]}},
         **_FULL},
         "required": ["items"]}},
    {"name": "thread_link_card",
     "description": "Post a card that opens one gds6 planner screen (claunch-qssy1), so the user goes there in "
                    "one click instead of hunting for it. Name the planner 'workspace' (e.g. shelter-zero) and "
                    "the screen's hash route under /w/<workspace>/plane/ as 'path' (e.g. "
                    "#/frames/<frame>?tab=delivery, or #/frames/<frame>?tab=delivery&decision=<impl id> for "
                    "one decision card) -- never a full URL: the daemon joins the route to every public "
                    "address (LAN, relays) it is set with, and the pane offers them. Refused for a route "
                    "with a scheme, host or '..', and for a workspace no milestone planner block names. "
                    "Fill the fields the user needs to answer without opening it: the scope, milestone, "
                    "worker, the one-line question, your recommendation and what waits on the answer. "
                    "Readers without the card get the same fields as text. When gds6 reports the screen "
                    "answered or gone, the daemon tells you and 'waiting_session' in one line. Give "
                    "'thread_id', or 'thread_title' to open a new thread for it.",
     "inputSchema": {"type": "object", "properties": {
         **_TID,
         "thread_title": {"type": "string",
                          "description": "instead of thread_id: open a new thread with this title and post the "
                                         "card as its first message"},
         "text": {"type": "string", "description": "your lead above the card, in markdown (optional)"},
         "workspace": {"type": "string", "description": "the gds6 planner workspace, e.g. shelter-zero"},
         "path": {"type": "string",
                  "description": "the hash route under /w/<workspace>/plane/, starting with '#/'"},
         "title": {"type": "string", "description": "the card's heading, one line"},
         "scope_id": {"type": "string", "description": "the scope's id"},
         "scope_title": {"type": "string", "description": "the scope's title"},
         "milestone": {"type": "string", "description": "the milestone"},
         "worker": {"type": "string", "description": "the worker the screen concerns"},
         "question": {"type": "string", "description": "what the user is asked, one line"},
         "recommendation": {"type": "string", "description": "your recommended answer, one line"},
         "waiting": {"type": "string",
                     "description": "what waits on the answer, e.g. \"w3's cmd design waits on this answer\""},
         "decision": {"type": "string", "description": "the decision id, when the screen is one decision"},
         "waiting_session": {"type": "string",
                             "description": "the session that waits on the answer; it is told when it comes"},
         **_FULL},
         "required": ["workspace", "path", "title"]}},
    {"name": "thread_shell_request",
     "description": "Ask the user to run input in your session's shell, as a card in a thread (claunch-ontps). "
                    "A proposal made with shell_suggest only waits in your session's CLI pane, which the "
                    "user may not have open; this posts it where the user reads you -- every thread "
                    "message is a dashboard notice -- and the card carries the input, your reason and "
                    "accept / reject buttons that act on the same proposal (only the user's accept types "
                    "it, as in the CLI pane). Give 'text' (and 'why') to propose and post in one call, or "
                    "'suggestion' to post a proposal you already made. Give 'thread_id' to post in a "
                    "thread whose topic this belongs to, or 'thread_title' to open a new one. 'lead' is "
                    "your own line above the card (what it is for). The card reads the proposal's state "
                    "when drawn, so it shows when the user has decided; withdraw with shell_withdraw.",
     "inputSchema": {"type": "object", "properties": {
         **_TID,
         "thread_title": {"type": "string",
                          "description": "instead of thread_id: open a new thread with this title and post "
                                         "the card as its first message"},
         "text": {"type": "string",
                  "description": "the exact input to run; it is proposed first (as shell_suggest)"},
         "why": {"type": "string", "description": "why you need it, one sentence (shown on the card)"},
         "suggestion": {"type": "string",
                        "description": "instead of text: a pending proposal of yours (sh-xxxxxx)"},
         "lead": {"type": "string", "description": "your line above the card, in markdown (optional)"},
         **_FULL}}},
    {"name": "thread_invite",
     "description": "Invite another session into one of your threads as a guest. Its role is the brief you "
                    "give it: a preset ('reviewer' -- the default: reads and advises, does not do the work; "
                    "'investigator' -- gathers evidence with commands and measurements, does not edit; "
                    "'collaborator' -- does pieces of the work in its own worktree and reports them) or "
                    "your own words in 'brief'. It is told its role. Nothing is typed into it unless a "
                    "message in the thread names it (@<session> or @all); its messages are typed into you, "
                    "and naming it in your reply is how your answer reaches its terminal. thread_guest_brief "
                    "changes the role later. 'first_request' is the ask you want it to start with: once it "
                    "is seated, that text is posted to the thread as the inviter's message naming the guest "
                    "(@<session>), so the guest is typed it once as a mention and everyone else reads it in "
                    "the history; the invite block itself does not carry it.",
     "inputSchema": {"type": "object", "properties": {
         **_TID, "session": {"type": "string", "description": "the session to invite: its session name on this daemon, "
                                                     "or <session>@<daemon> for a mesh member of a linked daemon"},
         "first_request": {"type": "string",
                           "description": "the guest's first request, in markdown: posted to the thread as "
                                          "the inviter's message naming the guest once it is seated "
                                          "(empty: none)"},
         **_BRIEF, **_FULL},
         "required": ["thread_id", "session"]}},
    {"name": "thread_guest_brief",
     "description": "Change the role of a guest of one of your threads (its brief). The guest is typed the "
                    "new role in full and acts on it from then on. Give 'preset', 'brief' or both; with "
                    "neither the guest goes back to the default reviewer role.",
     "inputSchema": {"type": "object", "properties": {
         **_TID, "session": {"type": "string", "description": "the guest whose role to change"},
         **_BRIEF, **_FULL},
         "required": ["thread_id", "session"]}},
    {"name": "thread_open_child",
     "description": "As a parent session: open your parent-child thread in a child's conversation and take "
                    "your guest seat in it (claunch-pubfq). The thread a child got at spawn is reused; a "
                    "child with none (an older session, a thread removed) gets a new one. A closed thread "
                    "is not reopened -- only the person's own message reopens a thread (claunch-8aw16.16), "
                    "so your message is kept in it and shows as new posts. Only an ancestor of the child "
                    "may call it. Use it to discuss the child's plan before answering its "
                    "parent-plan-accept. The child is told; your first message ('text') is written as "
                    "yours.",
     "inputSchema": {"type": "object", "properties": {
         "child": {"type": "string", "description": "the child session"},
         "title": {"type": "string", "description": "title of a new thread (ignored when one is reused)"},
         "text": {"type": "string", "description": "your first message, in markdown"},
         "muted": {"type": "boolean",
                   "description": "whether a NEW thread is muted for the user (default true: the plan "
                                  "channel is the workflow's). A reused thread keeps its setting"}, **_FULL},
         "required": ["child"]}},
    {"name": "thread_uninvite",
     "description": "Remove a guest from one of your threads; without 'session', leave a thread you are a "
                    "guest in.",
     "inputSchema": {"type": "object", "properties": {
         **_TID, "session": {"type": "string", "description": "the guest to remove (default: you, leaving)"},
         **_FULL},
         "required": ["thread_id"]}},
    {"name": "thread_mute",
     "description": "Mute or unmute one of your threads for the user: a muted thread's messages put up no "
                    "notice card on the dashboard (a thread_ask question and a message naming @user still "
                    "do). The thread, its list row and unread marks stay as they are.",
     "inputSchema": {"type": "object", "properties": {
         **_TID, "muted": {"type": "boolean", "description": "true mutes, false unmutes (default true)"},
         **_FULL},
         "required": ["thread_id"]}},
    {"name": "thread_topic",
     "description": "Record what one of your threads is about now, in one or two lines, so the user can tell "
                    "its subject at a glance. The summary is a field of its own: the title the user set is "
                    "never changed by it, and the pane shows the two side by side. Write it when the "
                    "subject moves -- an answer that sets it out, a decision, a direction change -- and not "
                    "on a follow-up question, a confirmation or a progress report on the same subject "
                    "(claunch-f9q9z.1); write it whenever the user asks for a refresh, unless the value would "
                    "be the one already there. An empty 'summary' clears it.",
     "inputSchema": {"type": "object", "properties": {
         **_TID, "summary": {"type": "string",
                             "description": "one or two lines on what the thread is about now; empty clears it"},
         **_FULL},
         "required": ["thread_id"]}},
    {"name": "thread_close",
     "description": "Close one of your threads once its topic is settled (kept for the record; a new "
                    "message from you or the user reopens it; a guest's does not).",
     "inputSchema": {"type": "object", "properties": {**_TID, **_FULL}, "required": ["thread_id"]}},
]


class ThreadMcpError(Exception):
    pass


def _client():
    client, why = daemon_client.connect_with_diagnosis()
    if client is None:
        raise ThreadMcpError(f"cannot reach the claunch daemon: {daemon_client.unreachable_reason(why)}")
    return client


def _session() -> str:
    session = request_context.getenv("CLAUNCH_SESSION")
    if not session:
        raise ThreadMcpError("no $CLAUNCH_SESSION -- threads only work inside a managed claunch session")
    return session


def _tid(args: dict) -> str:
    tid = str(args.get("thread_id") or "")
    if not tid:
        raise ThreadMcpError("thread_id is required")
    return urllib.parse.quote(tid, safe="")


def _masked(obj):
    """``obj`` with every message entry's ``seq`` dropped (claunch-ioter).

    A message has two names: ``id`` (``m-xxxxxxxx``), which is what the
    pane, the typed block and ``reply_to`` all use, and ``seq``, the store's
    cursor. Only the id goes out of these tools: a reader handed both names
    quotes the number, and the person it is quoted to has never seen one.
    ``seq`` stays in the daemon's own responses -- the pane answers a gate
    through ``/asks/{seq}/answer``, so the browser still needs it.
    """
    if isinstance(obj, dict):
        msg = isinstance(obj.get("id"), str) and obj["id"].startswith("m-") and "thread" in obj
        return {k: _masked(v) for k, v in obj.items() if not (msg and k == "seq")}
    if isinstance(obj, list):
        return [_masked(v) for v in obj]
    return obj


def _image_type(head: bytes) -> str:
    for magic, kind in _MAGIC:
        if head.startswith(magic):
            return kind
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _read_images(raw) -> list[tuple[str, bytes]]:
    """``images`` of a call as ``(media type, bytes)``, every file checked
    before any is uploaded."""
    if raw in (None, []):
        return []
    if not isinstance(raw, list) or not all(isinstance(p, str) and p.strip() for p in raw):
        raise ThreadMcpError("images must be a list of image file paths")
    if len(raw) > MAX_IMAGES:
        raise ThreadMcpError(f"a message carries at most {MAX_IMAGES} images ({len(raw)} given)")
    out = []
    for p in raw:
        path = Path(p).expanduser()
        try:
            size = path.stat().st_size
            if not path.is_file():
                raise ThreadMcpError(f"{p}: not a file")
            if size > MAX_IMAGE_BYTES:
                raise ThreadMcpError(f"{p}: larger than {MAX_IMAGE_BYTES // (1024 * 1024)} MiB")
            data = path.read_bytes()
        except OSError as exc:
            raise ThreadMcpError(f"{p}: cannot read it ({exc.strerror or exc})") from None
        kind = _image_type(data[:16])
        if not kind:
            raise ThreadMcpError(f"{p}: not a PNG, JPEG, GIF or WebP image")
        out.append((kind, data))
    return out


def _stage_images(c, images: list[tuple[str, bytes]]) -> list[str]:
    """Upload each image (the threads pane's staging route); their ids."""
    return [c.request("POST", "/api/threads/images", data=data, content_type=kind)["id"]
            for kind, data in images]


def _excerpt(text, limit: int = EXCERPT) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "\u2026"


def _brief_thread(t: dict, *, last: bool, excerpt: int = EXCERPT) -> dict:
    """A thread as the read tools return it by default: what names it and
    where it stands, without its read log (``user_reads``) or read cursors.
    ``last`` keeps a short form of its last message (thread_list); a read
    drops it, since the messages it returns hold it."""
    out = {k: t[k] for k in ("id", "session", "title", "status", "agent_unread", "owner_unread", "qa",
                             "quote", "links", "guest", "topic_summary", "topic_by")
           if t.get(k) not in (None, [], {}, "")}
    if t.get("guests"):
        out["guests"] = [g.get("session") if isinstance(g, dict) else g for g in t["guests"]]
    if last and isinstance(t.get("last"), dict):
        m = t["last"]
        out["last"] = {"id": m.get("id"), "author": m.get("author"), "at": m.get("at"),
                       "excerpt": _excerpt(m.get("body"), excerpt)}
    return out


def _brief_list(doc: dict, excerpt: int = EXCERPT) -> dict:
    out = dict(doc)
    for key in ("threads", "guest_threads"):
        if isinstance(doc.get(key), list):
            out[key] = [_brief_thread(t, last=True, excerpt=excerpt) if isinstance(t, dict) else t for t in doc[key]]
    return out


def _brief_read(doc: dict, bodies: str = "preview") -> dict:
    """A read's brief answer: the thread without its read log, and the
    messages without the quoted original the daemon attaches to each reply.

    ``bodies`` says how much of each message's text comes back
    (claunch-trh9f.16). ``preview`` (the default) keeps every other field --
    ``images``, the gate card in ``data``, ``reply_to``, ``files``, ``ref``,
    ``embeds`` -- and cuts ``body`` to :data:`BODY_PREVIEW` characters with
    ``body_chars`` carrying the whole length, because paging to check a
    ``reply_to`` id or to skim a long thread paid for every body in full.
    ``full`` leaves the bodies whole. Either way a ``note`` says a body was
    cut and how to get it back."""
    out = dict(doc)
    if isinstance(doc.get("thread"), dict):
        out["thread"] = _brief_thread(doc["thread"], last=False)
    if isinstance(doc.get("messages"), list):
        # the quoted original rides on each reply (the daemon attaches it);
        # it is a message the reader can page to, and its body would be
        # carried twice when both are in the page
        out["messages"] = [{k: v for k, v in m.items() if k != "reply_to_message"} if isinstance(m, dict) else m
                           for m in doc["messages"]]
        # A work report's rows are in its body as text (claunch-z9bx5); the
        # card's data would carry them a second time.
        out["messages"] = [_without_work_rows(m) for m in out["messages"]]
        if bodies == "preview":
            cut = 0
            previewed = []
            for m in out["messages"]:
                body = m.get("body") if isinstance(m, dict) else None
                if isinstance(body, str):
                    m = {**m, "body_chars": len(body)}
                    if len(body) > BODY_PREVIEW:
                        m["body"] = body[:BODY_PREVIEW] + "…"
                        cut += 1
                previewed.append(m)
            out["messages"] = previewed
            if cut:
                out["note"] = (f"{cut} message body(ies) cut to {BODY_PREVIEW} characters (body_chars is "
                               "the whole length); pass bodies=\"full\" (or full=true) for the whole text")
    return out


def _without_work_rows(m):
    work = m.get("data", {}).get("work_report") if isinstance(m, dict) and isinstance(m.get("data"), dict) else None
    if not isinstance(work, dict):
        return m
    return {**m, "data": {**m["data"], "work_report": {"items": len(work.get("items") or [])}}}


def _brief_write(res: dict) -> dict:
    """A write's answer by default: the ids of what it touched and the routing
    the daemon did, never the body just written, the thread's last message or
    its read log -- an answer whose size does not grow with the thread."""
    if not isinstance(res, dict):
        return res
    out = {}
    t = res.get("thread")
    if isinstance(t, dict):
        out["thread"] = {k: t[k] for k in ("id", "status") if k in t}
        if t.get("guests"):
            out["thread"]["guests"] = [g.get("session") if isinstance(g, dict) else g for g in t["guests"]]
    elif t is not None:
        out["thread"] = t
    m = res.get("message")
    if isinstance(m, dict):
        out["message"] = {k: m[k] for k in ("id", "reply_to") if m.get(k)}
        if m.get("kind") not in (None, "message"):
            out["message"]["kind"] = m["kind"]
    for k, v in res.items():
        if k not in ("thread", "message", "reply_to_message", "messages"):
            out[k] = v
    return out


def _read_recent(c, me: str, tid: str, pol: dict | None = None) -> dict:
    """thread_read with no cursor: the unread messages and the ``READ_CONTEXT``
    before them, marking them read.

    The first fetch names no reader, so it moves no read position; it only
    tells whose thread this is and where its owner stopped reading. A guest
    (claunch-2ybw3.10) then asks for its unread window in one request: the
    daemon reads its ``read_seq``, cuts the window and moves the position in
    one transaction (``ThreadStore.read`` ``unread``), at most
    ``GUEST_UNREAD`` unread with ``READ_CONTEXT`` before them, or the newest
    ``GUEST_TAIL`` when it has read nothing. A thread of another daemon fails
    the first fetch and goes the same way through the reader's relay. A
    daemon without the window answers with no ``window``: that answer is the
    first ``GUEST_UNREAD`` after the start, so it is replaced with the newest
    ``GUEST_TAIL`` -- what every guest read was before."""
    pol = policy() if pol is None else pol
    context = pol["thread_read_context"]
    tail = pol["thread_guest_tail"]
    unread = pol["thread_guest_unread"]
    base = f"/api/threads/{tid}?"
    try:
        peek = c.get(base + urllib.parse.urlencode({"before": "0", "limit": 1}))
    except daemon_client.DaemonClientError:
        peek = {}      # a linked daemon's thread is read through the reader's relay only
    t = peek.get("thread") or {}
    if t.get("session") != me:
        doc = c.get(base + urllib.parse.urlencode({"reader": me, "unread": 1, "context": context,
                                                   "tail": tail, "limit": unread}))
        if isinstance(doc, dict) and "window" in doc:
            return doc
        return c.get(base + urllib.parse.urlencode({"reader": me, "before": "0", "limit": tail}))
    mark = int(t.get("agent_read") or 0)
    doc = c.get(base + urllib.parse.urlencode({"reader": me, "after": mark}))
    if mark:
        older = c.get(base + urllib.parse.urlencode({"before": mark + 1, "limit": context}))
        doc["messages"] = list(older.get("messages") or []) + list(doc.get("messages") or [])
        doc["has_older"] = bool(older.get("has_older"))
    return doc


def call_tool(name: str, args: dict) -> dict:
    me = _session()
    c = _client()
    pol = policy()
    full = _full(args, pol)
    if name == "thread_list":
        q = {"session": me, "closed": "1" if args.get("closed") else "0"}
        doc = _masked(c.get("/api/threads?" + urllib.parse.urlencode(q)))
        return doc if full else _brief_list(doc, pol["thread_list_excerpt"])
    if name == "thread_read":
        tid = _tid(args)
        bodies = str(args.get("bodies") or "preview")
        if bodies not in BODIES:
            raise ThreadMcpError(f"bodies is {' or '.join(BODIES)}")
        if all(args.get(k) is None for k in ("after", "before", "limit")):
            doc = _masked(_read_recent(c, me, tid, pol))
        else:
            q = {"reader": me}
            if args.get("after") is not None:
                after = args["after"]
                q["after"] = after if isinstance(after, str) else int(after)
            if args.get("before") is not None:
                q["before"] = str(args["before"])
            if args.get("limit") is not None:
                q["limit"] = int(args["limit"])
            doc = _masked(c.get(f"/api/threads/{tid}?" + urllib.parse.urlencode(q)))
        return doc if full else _brief_read(doc, bodies)
    res = _write(c, me, name, args)
    return res if full else _brief_write(res)


def _write(c, me: str, name: str, args: dict) -> dict:
    if name == "thread_reply":
        tid = _tid(args)
        images = _read_images(args.get("images"))
        if not (args.get("text") or images):
            raise ThreadMcpError("text or images is required")
        body = {"session": me, "text": args.get("text") or ""}
        if args.get("reply_to"):
            body["reply_to"] = str(args["reply_to"]).strip()
        if args.get("embeds"):
            body["embeds"] = [str(e) for e in args["embeds"]]
        if images:
            body["images"] = _stage_images(c, images)
        res = _masked(c.post(f"/api/threads/{tid}/messages", body))
        # A closed thread is not reopened by a reply (claunch-8aw16.16). The
        # write went through, and silence here would read as "it is open
        # again": say that it stayed closed, and that the person's own reply
        # is what reopens it.
        thread = res.get("thread") if isinstance(res, dict) else None
        if isinstance(thread, dict) and thread.get("status") == "closed":
            res["stayed_closed"] = True
            res["closed_note"] = ("this thread is closed and your message did not reopen it "
                                  "-- only the user's reply reopens a closed thread; "
                                  "its 'new_posts' counts what arrived since it was closed")
        return res
    if name == "thread_ask":
        tid = _tid(args)
        gate = str(args.get("gate") or "").strip()
        if gate:
            # A run gate: the daemon reads it out of the run and draws the card
            # (claunch-1kd6q). cwd is this session's (the MCP server's), the
            # same one its flow_* tools read the run from; a child's gate is
            # read from that child's own directory by the daemon, so the scope
            # is what the parent sends (claunch-sfyz8).
            body = {"session": me, "gate": gate, "cwd": request_context.cwd()}
            scope = str(args.get("scope") or "").strip()
            if scope:
                body["scope"] = scope
            return _masked(c.post(f"/api/threads/{tid}/asks", body))
        body = {"session": me, "text": args.get("text") or "", "type": args.get("type") or "approve"}
        if args.get("choices"):
            body["choices"] = args["choices"]
        return _masked(c.post(f"/api/threads/{tid}/asks", body))
    if name == "thread_ask_withdraw":
        tid = _tid(args)
        mid = str(args.get("message") or "").strip()
        if not mid.startswith("m-"):
            raise ThreadMcpError("message is required: the ask's message id (m-xxxxxxxx)")
        reason = str(args.get("reason") or "").strip()
        if not reason:
            raise ThreadMcpError("reason is required: why the question no longer matters")
        return _masked(c.post(f"/api/threads/{tid}/asks/{urllib.parse.quote(mid, safe='')}/withdraw",
                              {"session": me, "kind": "cancel", "text": reason}))
    if name == "thread_open":
        images = _read_images(args.get("images"))
        body = {"session": me, "title": args.get("title") or ""}
        for k in ("text", "qa"):
            if args.get(k):
                body[k] = args[k]
        if args.get("muted"):
            body["muted"] = True
        if images:
            body["images"] = _stage_images(c, images)
        return _masked(c.post("/api/threads", body))
    if name == "thread_work_report":
        work = {"items": args.get("items")}
        if args.get("heading"):
            work["heading"] = args["heading"]
        tid = str(args.get("thread_id") or "").strip()
        title = str(args.get("thread_title") or "").strip()
        if bool(tid) == bool(title):
            raise ThreadMcpError("give thread_id (an existing thread) or thread_title (a new one), not both")
        # Checked here first, so a report that would be refused does not leave
        # an empty thread behind when it was to open one.
        try:
            thread_store.work_report_body(args.get("text"), thread_store.work_report(work))
        except thread_store.ThreadError as exc:
            raise ThreadMcpError(str(exc)) from None
        opened = None
        if title:
            opened = _masked(c.post("/api/threads", {"session": me, "title": title}))
            tid = str(((opened or {}).get("thread") or {}).get("id") or "")
            if not tid:
                raise ThreadMcpError("the thread was not opened: the daemon's answer names no thread id")
        body = {"session": me, "text": args.get("text") or "", "work": work}
        res = _masked(c.post(f"/api/threads/{tid}/messages", body))
        if opened is not None and isinstance(res, dict):
            res["opened"] = True
        return res
    if name == "thread_link_card":
        link = {k: args[k] for k in thread_store.LINK_FIELDS if args.get(k) not in (None, "")}
        tid = str(args.get("thread_id") or "").strip()
        title = str(args.get("thread_title") or "").strip()
        if bool(tid) == bool(title):
            raise ThreadMcpError("give thread_id (an existing thread) or thread_title (a new one), not both")
        # The form is checked before a thread is opened for it.
        try:
            thread_store.link_card_body(args.get("text"), thread_store.link_card(link))
        except thread_store.ThreadError as exc:
            raise ThreadMcpError(str(exc)) from None
        opened = None
        if title:
            opened = _masked(c.post("/api/threads", {"session": me, "title": title}))
            tid = str(((opened or {}).get("thread") or {}).get("id") or "")
            if not tid:
                raise ThreadMcpError("the thread was not opened: the daemon's answer names no thread id")
        # The daemon may wait for its gds6 server table on the first post
        # after a restart (claunch-5ms4g): the client waits longer than that.
        res = _masked(c.post(f"/api/threads/{urllib.parse.quote(tid, safe='')}/messages",
                             {"session": me, "text": args.get("text") or "", "link": link},
                             timeout=thread_link_cards.POST_CLIENT_TIMEOUT))
        if opened is not None and isinstance(res, dict):
            res["opened"] = True
        return res
    if name == "thread_shell_request":
        tid = str(args.get("thread_id") or "").strip()
        title = str(args.get("thread_title") or "").strip()
        if bool(tid) == bool(title):
            raise ThreadMcpError("give thread_id (an existing thread) or thread_title (a new one), not both")
        sid = str(args.get("suggestion") or "").strip()
        text = str(args.get("text") or "").strip()
        if bool(sid) == bool(text):
            raise ThreadMcpError("give text (to propose it now) or suggestion (a proposal you made), not both")
        if sid and not thread_store.SHELL_REQUEST_ID_RE.fullmatch(sid):
            raise ThreadMcpError("suggestion is a proposal id (sh-xxxxxx), as shell_suggest returned it")
        lead = args.get("lead")
        if lead is not None and not isinstance(lead, str):
            raise ThreadMcpError("lead must be a string")
        shell_base = "/api/sessions/" + urllib.parse.quote(me, safe="") + "/shell"
        proposed = None
        if text:
            # The proposal first: a thread opened for a refused proposal would
            # be an empty thread left behind.
            proposed = c.post(shell_base + "/suggestions",
                              {"session": me, "text": text, "why": str(args.get("why") or "")})
            sid = str(((proposed or {}).get("suggestion") or {}).get("id") or "")
            if not sid:
                raise ThreadMcpError("the proposal was not made: the daemon's answer names no suggestion id")
        opened = None
        if title:
            opened = _masked(c.post("/api/threads", {"session": me, "title": title}))
            tid = str(((opened or {}).get("thread") or {}).get("id") or "")
            if not tid:
                raise ThreadMcpError("the thread was not opened: the daemon's answer names no thread id")
        body = {"session": me, "text": lead or "", "shell": sid}
        res = _masked(c.post(f"/api/threads/{urllib.parse.quote(tid, safe='')}/messages", body))
        if isinstance(res, dict):
            res["suggestion"] = sid
            if proposed is not None:
                res["proposed"] = True
            if opened is not None:
                res["opened"] = True
        return res
    if name == "thread_invite":
        guest = str(args.get("session") or "").strip()
        if not guest:
            raise ThreadMcpError("session is required: the session to invite")
        body = {"session": me, "guest": guest}
        for k in ("brief", "preset", "first_request"):
            if args.get(k):
                body[k] = args[k]
        return c.post(f"/api/threads/{_tid(args)}/guests", body)
    if name == "thread_guest_brief":
        guest = str(args.get("session") or "").strip()
        if not guest:
            raise ThreadMcpError("session is required: the guest whose role to change")
        body = {"session": me}
        for k in ("brief", "preset"):
            if args.get(k):
                body[k] = args[k]
        return c.post(f"/api/threads/{_tid(args)}/guests/{urllib.parse.quote(guest, safe='')}/brief", body)
    if name == "thread_open_child":
        child = str(args.get("child") or "").strip()
        if not child:
            raise ThreadMcpError("child is required: the child session")
        body = {"session": me, "child": child}
        for k in ("title", "text"):
            if args.get(k):
                body[k] = args[k]
        if "muted" in args:
            body["muted"] = bool(args["muted"])
        return _masked(c.post("/api/threads/parent-channel", body))
    if name == "thread_uninvite":
        guest = str(args.get("session") or "").strip() or me
        return c.post(f"/api/threads/{_tid(args)}/guests/{urllib.parse.quote(guest, safe='')}/remove",
                      {"session": me})
    if name == "thread_mute":
        verb = "mute" if args.get("muted", True) else "unmute"
        return c.post(f"/api/threads/{_tid(args)}/{verb}", {"session": me})
    if name == "thread_topic":
        return _masked(c.post(f"/api/threads/{_tid(args)}/topic",
                              {"session": me, "summary": args.get("summary") or ""}))
    if name == "thread_close":
        return c.post(f"/api/threads/{_tid(args)}/close", {"session": me})
    raise ThreadMcpError(f"unknown tool {name!r}")


SERVER = mcp_rpc.Server(
    name="claunch-threads",
    tools=tuple(TOOLS),
    dispatch=call_tool,
    errors=(ThreadMcpError, daemon_client.DaemonClientError),
    instructions=INSTRUCTIONS,
)
