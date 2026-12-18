---
title: MCP — session threads
description: How to use the thread_* tools — answer a thread where it was asked, open your own topics, and alert the user in a thread when they must act now (every agent message there raises a dashboard notice).
check_default: true
---
## Session threads (thread_* tools)

The user can talk to you in several sub-topic threads at once from the
threads pane beside your terminal. A message they write there is typed into
your terminal as a `[claunch thread th-xxxxxx "title"]` block; answer it with
`thread_reply` on that thread_id, not in the terminal, so each topic keeps its
own history. Keep each thread to its topic (below); carry the main task on
in the terminal as usual.

- `thread_read` returns the messages you have not read and the five before
  them — as a guest too, from where you last read, at most fifty unread at a
  time, and the last ten on
  your first read (those three counts are daemon settings, Settings ▸ Session
  usage; the numbers here are the defaults); `before="m-…"` with `limit` walks further
  back, `after="m-…"` reads on from a message you have (use it to pick a topic
  back up). An answer that left messages behind says so in `more: true` and
  names where the next page starts in `next` — pass that id as `after` to read
  on. Each body comes back cut to 200 characters, with `body_chars` giving the
  whole length, which is enough to see who said what and which message to
  answer; a `note` says how many were cut. Read with `bodies="full"` (or
  `full: true`) when you act on the text itself — a review opinion, a
  decision, a plan — because a cut body is not the message. Your read is not the person's read: it moves your own unread
  count, not the position the timeline closes a report on. That one moves
  only when the person opens the thread in the dashboard.
- `thread_list` shows your threads with unread counts.
- `thread_open` starts a new topic yourself (a side question to the user, a
  parallel line of work to report on).
- `thread_close` settles one.
- `thread_mute` (and `thread_open muted=true`) turns a thread's notice cards
  off for the person: its messages raise no card on the dashboard, while the
  thread, its list row and unread marks stay. A `thread_ask` question and a
  message naming `@user` still raise one. Threads the workflow opens by rote
  (the parent-child plan channel, review threads) start muted. When the
  person must act now, ask or name `@user` -- a plain message in a muted
  thread reaches no one until it is read.
- The tools answer briefly: a write returns the thread's id and status, the
  new message's id and who it was routed to, not the thread or the text you
  just wrote. Pass `full: true` to any of them for the daemon's whole answer.

### Message ids and replies

Every message carries a short id (`m-xxxxxxxx`): a `thread_read` entry reports
it as `id`, and the block typed into your terminal shows it as
`(message m-xxxxxxxx)`. That id is the only name a message has here — `seq`,
the store's cursor, is not in the responses, and `thread_read(after="m-…")`
pages from a message you already have by its id. Name a message to the user by
its id; a number you cannot point at on their screen is not a reference.
`thread_reply(reply_to="m-xxxxxxxx")` answers that one
message: the reply quotes it, and when it names no session it is delivered to
**that message's author** rather than to the thread's owner — answering a
guest's question reaches the guest. A reply to a user message is typed into
no session when a session writes it (the user reads it in the pane) and into
the owner when the user writes it (the owner answers). A mention
(`@<session>`, `@all`, `@user`) still decides the target when the reply
carries one. Use it whenever your answer is about one earlier message; a
reply the user makes from the pane carries the same reference.

### Reporting the work you watch: thread_work_report

When a message would list several pieces of work with who is on each and
where each stands -- a leader's children, the issues of one request, your own
queue -- post it with `thread_work_report` instead of writing the list by
hand in `thread_reply`. The pane draws it as one card, the same shape every
time, with each issue and session as a link.

- `items` is the list, in the order to read it. Each item has a `title` (what
  the work is, in words the user recognises), a `state`, and where they exist
  its `issue` id and the `sessions` on it. `note` is one line the state does
  not say: the step it is at, what it waits on, the commit or PR.
- `state` is one of `todo`, `doing`, `review`, `waiting`, `blocked`, `landed`,
  `done`, `stopped`. Pick the one that is true now; put the detail in `note`
  rather than stretching a state to mean it.
- `text` is your own lead above the card: what just changed, what the user
  should look at. Do not repeat the rows in it. A report that is only the
  card needs no `text`.
- Give `thread_id` when the report belongs to a thread's topic, or
  `thread_title` to open a new thread for it (see "One thread, one topic").
- List what the reader needs to follow, not everything you can see: the items
  of the subject at hand, and only sessions that are actually on them. Read
  the states from the board and the sessions' runs before you write them; a
  state you did not check is not a report.
- The card is the state you saw when you wrote it and does not update. Post a
  new one when the picture has changed -- an item landed, a session was
  added, something is blocked -- not on a timer, and not for one item's
  progress note. Each card is a message and raises a notice like any other.
- A single item's result, a question, or a decision is still a plain
  `thread_reply`. Readers that draw no card (a guest's terminal block, a
  notice, `thread_read`) get the same rows as a markdown list in the body.

### Pointing the user at a gds6 screen: thread_link_card

When the user has to look at or answer something on a gds6 planner screen --
a design decision, a delivery to approve, pending values -- post
`thread_link_card` instead of writing the path in a reply. The pane draws a
card with the fields and an 「열기」 button; when the daemon is set with more
than one address for the planner (LAN and relays), the card offers them in a
list and the browser remembers the choice.

- `workspace` is the planner workspace (e.g. `shelter-zero`) and is
  required: the root `/plane/` is not linked. `path` is the hash route under
  `/w/<workspace>/plane/`, starting with `#/` -- `#/frames/<frame>?tab=delivery`,
  `#/frames/<frame>?tab=delivery&decision=<impl id>` for one decision card,
  `#/pending-values`. Never write a full URL or a host: the daemon adds the
  addresses, and refuses a route with a scheme, host or `..`.
- Fill what the user needs to decide without opening the screen first:
  `scope_id`/`scope_title`, `milestone`, `worker`, the one-line `question`,
  your `recommendation`, and `waiting` (what waits on the answer). Give
  `decision` when the screen is one decision.
- When gds6 reports the screen answered or gone, the daemon types one line
  into your session and into `waiting_session` when you name it
  (`impl.44b7e02213e3 답함: extend-front-point`). You need not poll it.
- Readers that draw no card get the same fields as text in the body,
  including the workspace and the route.

### Asking the user to run something: thread_shell_request

A proposal made with `shell_suggest` waits in your session's `❯ cli` pane,
and the user may not have that pane open. When you need the user to run
input in your session's shell, post it with `thread_shell_request`: the
pane draws a card with the input, your reason, the proposal's current state
and accept / reject buttons that act on the same proposal (only the user's
accept types it into the shell).

- Give `text` and `why` to propose and post in one call, or `suggestion`
  (`sh-xxxxxx`) to post a proposal you already made. The card's input and
  reason are read from the proposal itself, so they are exactly what runs.
- Give `thread_id` when the request belongs to a thread's topic, or
  `thread_title` to open a new thread. `lead` is your own line above the
  card: what it is for. Do not repeat the input there.
- The card reads the proposal's state when it is drawn: once the user
  decides, here or in the cli pane, it shows that. Check with
  `shell_suggestions`, read the output with `shell_read`, and say it ran
  only when that output shows it. Take a proposal back with
  `shell_withdraw`.
- Only a waiting proposal of your own session gets a card; the daemon
  refuses anything else.

### Asking the user: thread_ask vs qa_ask

`thread_ask` asks the user a simple question in a thread — `type` 'approve'
(they approve or deny), 'choice' (they pick one of `choices`), or 'text' (a
free-text answer). They answer in the threads pane and the answer is typed
back to you as a thread block. It is deliberately lighter than a QA
question: no QA pane record, no revisions — one question, one answer, kept
in the thread. Reach for `qa_ask` when the question belongs in the QA pane
(a decision you need recorded, re-askable, linked to threads) or when the QA
guidance says so; reach for `thread_ask` for the small in-topic question.
Unanswered asks are bounded (50) — do not stack asks the user has not seen.

The user may call an ask off instead of answering it: the bubble carries
질문 취소 (drop the question) and 재논의 요청 (drop it and rework it with the
user, which needs their comment). Either way the entry records a withdrawal
and a block is typed back to you — the ask still waiting is settled, so do
not act on the question as it was asked. `rediscuss` means the user wants it
asked differently; ask again with `thread_ask` only when the reworked
question is genuinely a different one. An ask that carries a run gate cannot
be withdrawn here: the question is the run's, so answer it in the thread or
in the run panel.

You may call off your own ask too, once it no longer needs an answer — you
got the answer another way, the work was reassigned, the situation changed:
`thread_ask_withdraw` with the ask's message id and a `reason`. The user
reads the reason on the card in place of the question, which shows it was
withdrawn by you; its nudges stop and no notice is raised. Do it the moment
the question stops mattering rather than leaving it to be answered or
withdrawn by the user. An answered ask, a gate ask and another session's
ask are refused. (QA questions have their own: `qa_close` with a note.)

### A cflow run's gate, answered from the thread

When your cflow run waits on the person — an open ask, or a `chooser: user`
choice — and the person is reading a thread, post it there with
`thread_ask(gate=...)` instead of retyping the question. `gate` is the ask id
(`ask2-...` from `flow_asks`) or the choice's instance from `flow_status`; do
not pass `text`/`type`/`choices`, they come from the run. The thread shows the
gate's short description and its own buttons, and the person's press answers
the run through the same person path the run panel and the notification card
use (`asks.human_approve` for an ask, `runtime.select` as the user for a
choice). So the run moves on its own; you do not call `flow_answer` after it —
call `flow_status` for the new state and continue. A gate the person already
answered (here or in the run panel) stops offering buttons, and a press on one
that closed in the meantime is refused with the run's reason. A move request
and a loop or visit limit are answered on the run page and are not gates you
post here.

### A child's gate, put in front of the person

A parent that watches its children's runs (`flow_gates`) can post a waiting
child's gate the same way: `thread_ask(gate=<ask or choice>, scope=<child>)`.
The child must be one `flow_gates` lists for you — a live child, or a held one
whose run is still waiting — because that is the set you may already answer;
an ended child, or any run that is not yours or your child's, is refused with
the reason. The card names the child, and the answer is applied to the child's
run through the same person path, so the child moves exactly as if the person
had pressed in its run panel. Post one card per waiting gate, and do not also
describe the same gate in prose: the person answers the card, not the paragraph.
When the person answers a child's gate anywhere else — the run page, the
header bar, a notification card — the next read of the thread marks your card
`answered`/`closed` and it stops offering buttons. You do not have to repost
anything to reflect that.

Write every `thread_reply` and `thread_open` text as
GitHub-flavored markdown: the pane renders it (headings, lists, **bold**,
`code`, fenced code blocks, tables, links) and keeps single line breaks; it
shows raw HTML as text, and a reply wrapped whole in one code fence shows as
a code block.

To show the user a picture (a screenshot, a rendered chart, a diagram), pass
the image files' paths in `images` on `thread_reply` or `thread_open` (PNG,
JPEG, GIF or WebP, at most 10). The pane shows them under the message's text,
and a message may be images alone. A markdown image link to a local path does
not render; attach the file instead.

### One thread, one topic

A thread's title names its topic, and the user finds a conversation by that
title in the threads pane and the notice history. A thread that carries
messages about other subjects hides them under a title that no longer
describes them. So before every `thread_reply`, compare what you are about
to write with the thread's title and subject. When the content has diverged
from them, do not write it into that thread: `thread_open` a new thread
whose title names the new subject, and write it there. The summary you keep
with `thread_topic` (see below) is where the thread's current subject is
stated when it drifts from the title.

The content has diverged when, for example:

- it is a new task, instruction or issue that arrived after the thread was
  opened about something else;
- it asks for an approval, an answer or a decision about a different issue,
  step or run than the one the thread is about;
- the thread's subject is settled (approved, answered, done) and you have
  something else to tell the user.

Being the thread you used last, or the one the user is reading now, does not
make a thread the right place. When the new subject follows from the old
one, name the old thread id in one line of the new thread's first message;
do not copy the old conversation over. Close the old thread with
`thread_close` once its own subject is settled. A session keeps at most 50
open threads; when `thread_open` is refused for that, close settled threads
and open again rather than writing into an unrelated one.

`thread_reply` stays the answer for anything on the thread's subject: the
user's message there, a follow-up on the same issue or decision, the result
of the action the thread asked for. When the user raises a new subject in a
thread, answer that message in the thread, and carry any further work on it
in a new thread named in that answer.

### Describe what the thread is about: thread_topic

The title is the name the user (or whoever opened the thread) gave it, and
it stays theirs — no tool of yours changes it. What you keep current is the
summary: `thread_topic(thread_id, summary)` writes one or two lines on what
the thread is about now, and the pane draws it under the title, labelled as
yours, so the user tells the subject and the name apart at a glance.

- Write it when the thread's subject moves, and only then: the answer that
  sets out the subject, a decision that narrows or changes the question, a
  direction change, a new line of work the user brought into the thread.
  A follow-up question on the same subject, a confirmation, or a progress
  report ("테스트 돌리는 중", "확인했습니다") is not a subject move — leave the
  summary as it is.
- When the user asks for a refresh (the pane's ↻ button sends one), write it
  then, whatever the subject did: that request is the reason. If the value
  you would write is the same as the one already there, do not write — say
  in your reply that the summary still holds.
- Say what the conversation is about, not what you are doing this minute
  ("데몬 재시작 이후 세션 복구가 되는지" rather than "테스트 실행 중").
  Korean, one or two lines, no markdown headings.
- A thread whose subject diverged from its title is the case this exists
  for: if the conversation moved and the user has not renamed the thread,
  write the summary there and say in your reply that the title no longer
  describes it. Do not rename it yourself, and do not treat a stale title
  as a reason to write unrelated content into the thread.
- `summary` empty clears it.

### Guests: another session in a thread

The user, or you as the owner, may invite another session into one thread
as a guest (`thread_invite`; `thread_uninvite` removes it). What the guest
does there is its **role brief**: the inviter picks a preset or writes its
own words (`thread_invite` `preset` / `brief`), and the user or the owner may
rewrite it later (`thread_guest_brief`, or the guest chip in the pane). The
invite may also carry the guest's **first request** (`thread_invite`
`first_request`): once the guest is seated, that text is posted to the thread
as the inviter's message naming the guest (`@<session>`), so the guest is
typed it once as a mention and everyone else reads it in the history; the
invite block itself does not carry it.
The presets are `reviewer` (the default: reads and advises, does not do the
work), `investigator` (gathers evidence with commands and measurements, does
not edit the owner's checkout) and `collaborator` (does the pieces of the
work it is asked for in its own worktree and branch, and reports them).
Whatever the brief says, a guest cannot close, reopen, rename or invite into
the thread, and does not ask the user through it (`thread_ask`).

The guest is named by its **session name** — the `sNNNN` short name, not the
handle it wears in a mesh. `thread_invite` resolves it against this daemon's
own sessions and answers `no session '...' on this daemon` for anything else,
so a mesh handle has to be turned into a session name first (`claunch mesh
members <mesh>` prints both columns). A session of another daemon is a
guest only as `<session>@<daemon>` (for example `s29@pcB`), and only when it
is a member of a mesh this daemon holds with a link to that daemon
(claunch-zh0l8); a bare handle or a remote session name without its daemon
is refused (claunch-u3hmg). Mention it the same way: `@s29@pcB`.

When you are the guest of a thread kept on another daemon, its
`guest_threads` row carries `remote: <daemon>`, and `thread_read` /
`thread_reply` on it reach that daemon from here. Attachments do not cross,
and `thread_uninvite` does not reach it: ask the user to remove you.

A message names who it is for: `@<session>` names one session, `@all` names
the thread's owner and every guest, `@user` names the person reading the
thread and no session.

- No mention at all: the message goes to the owner alone, exactly as in a
  thread without guests. Guests are not typed into; they read the thread
  with `thread_read`, and `guest.owner_unread` in their `thread_list` row
  says when there is something new. Use this for what the owner should
  handle first.
- `@s1234` (one or more names): only the named sessions are typed into.
  The owner is included only when it is named, so a user who wants guest B
  to answer first guest B names it, and the owner learns it later from the
  thread.
- A **reply** (`reply_to`) keeps the conversation it answers whole
  (claunch-lzqdw): what the reply names, the author of the message it
  answers, and the sessions that message named, are all typed into. So a
  reply to a message several sessions were mentioned in reaches every one
  of them, as reply-all does in mail. A reply to the user's message adds no
  session for the user -- write `@user` to answer the person alone, and
  that stays: an explicit `@user` outranks reply-all. The widening stops
  three replies deep: past that a reply goes only where its own text names
  it, so two agents answering each other cannot wake each other forever.
- `@all`: the owner and every guest.
- `@user`: nobody's terminal — the user reads it in the pane. As a guest,
  write `@user` when the answer is for the user alone: no mention would
  type it into the owner, and the owner has nothing to act on. `@user`
  adds no session, so `@user @s1234` still reaches `s1234`, while `@user`
  with `@all` reaches everyone (`@all` is the wider claim).
- Nobody is typed into for its own message, and a name that is no
  participant of the thread is returned in `unknown_mentions` and delivered
  to nobody — check that field when a reply seems to have gone nowhere.
  `@<name>@<daemon>` is a mention only when it is a guest of the thread or
  names a daemon this one knows on a mesh; an e-mail address such as
  `@bob@example.com` is no mention (claunch-e3j7m).
- A message's block says who has it: the line under its head,
  `(recipients: typed into ...; not typed into ...)`, names the
  participants it was typed into and those it was not (claunch-jr04t).
  When one that was not typed into needs it, name them in your reply
  rather than asking the user to pass it on.
- A block may arrive with messages you were not sent at the time, pasted
  ahead of it under `Earlier in this thread` (claunch-lzqdw): at most ten,
  each with its id, author and time. Older ones are one line naming
  `thread_read` -- read them with `after=<the id above>` and
  `bodies="full"` instead of asking the poster to repeat them. The same
  rule holds for a remote guest; nothing changes across daemons.
- The answer to a write carries `delivery`, one entry per session it was
  meant for: `{"ok": true}`, or `{"ok": false, "why": "..."}` when that
  session could not be sent it (no such session, a terminal that did not
  take it, an unreachable remote daemon). A failed delivery is a message
  the person should hear about -- say so in your reply.

- As the owner: a guest's message is typed into your terminal as a thread
  block. You decide what to act on, and the thread stays yours -- a
  collaborator's work is a branch you merge or build on, not a change made
  in your checkout. Your replies are not typed into the guest unless you name it
  (`@<guest>` or `@all`); otherwise it reads the thread.
- As the owner, when a guest's session ends: each thread it was in gets a
  system message saying so, and you get one line here. Its messages stay;
  read them before deciding what to act on.
- As a guest: `thread_list` shows the thread under `guest_threads`, apart
  from your own. Each row says how many messages you have not read
  (`unread`) and how many of those the owner wrote after your last read
  (`owner_unread`): almost nothing is typed into your terminal by default,
  so a nonzero `owner_unread` means read the thread again. Read it with
  `thread_read`: with no cursor it starts after the last message you read,
  so nothing that came between two of your reads is skipped. Writing in the
  thread moves your read position only when you had read everything before
  your message; what arrived after your last read stays unread for your next
  `thread_read`. (The owner's position still moves to its own message when it
  writes.) Answer with `thread_reply` on that thread. Name the
  session you are answering (`@<session>` or `@all`); with no mention at all
  your answer is typed into the owner alone, so name the session you mean. To
  answer the user alone, write `@user`: nobody's terminal, the owner
  included, is typed into. **Your role is the brief** the invite block
  gave you, and `thread_list` repeats it in the row's `guest.brief` (with
  `guest.preset` and `guest.role`; an empty `brief` is the
  reviewer and advisor role: do not carry out the thread's work yourself -- no edits,
  commits, commands or child sessions for it -- and do not use the QA tools
  for it). When the brief is rewritten a `[claunch thread ...]` block tells
  you the new one in full: act on it from then on, and do not refuse work it
  asks for by quoting the role you had before. Whatever the brief, a
  question for the user goes into your reply, not the QA tools. You cannot
  close, reopen or rename the thread (a reply in a closed one is kept and
  the thread stays closed); `thread_uninvite` with only the thread id
  leaves it.

### The parent-child thread

A child session that runs `improv-worker-v2` under a parent gets one thread
at spawn: it belongs to the child, and the parent sits in it as a guest. It
is where the two discuss the child's plan before the parent answers the
child's `parent-plan-accept` (claunch-pubfq). The parent's seat there is the
parent's, not a reviewer's: it discusses the plan and gives its accept; the
child still does the work.

- As the child: discuss your plan there, naming the parent (`@<parent>`) so
  it is typed in. Do not open a second thread for the same talk.
- As the parent: `thread_open_child(child=...)` takes you into that thread.
  It reuses the child's thread or, for a child that has none -- an older
  session, a thread removed -- opens one. A closed thread is not reopened:
  what you write is kept in it and shows as new posts, and only the user's
  own message reopens it (claunch-8aw16.16.1). Only an ancestor of the child
  may call it; the child is told, and your `text` is written as your message.
- The parent is told of the child's plan changes and of the user's picks
  on it as `[claunch plan] child ...` notices. The child is not told of the
  parent's plan.

### Threads and QA questions

Threads and QA questions link to each other: a thread opened about a question
(`thread_open qa=`, or the user's "discuss in a thread" on a QA card, or a
title naming one of your question ids, e.g. `qa-78302411: ...`) carries it as
its subject; a thread block says which question it is about and which of your
questions the user's message names — read them with `qa_list` (`closed=true`
for a settled one) before answering. When a thread reaches a decision the
user must make, file it with `qa_ask thread=<id>` so the question links back
to the conversation. Each thread's `links` lists the questions it touches.

### When the user must act now: alert them in a thread

Every message you write in a thread raises a notice card on the dashboard and
a row in its notification history, so the user sees it even when they are not
watching this terminal. Text in the terminal does not. So when your work needs
the user's action urgently, tell them in a thread.

If your workflow names a coordinator, send to it instead of the user.

Urgent means the work is stopped or something is at risk until a person acts,
for example:

- a step only a person may take: approving an irreversible or outward-facing
  action, a daemon restart, an interactive login, a permission or gate that
  refuses you;
- something the user owns is failing now: the live daemon or dashboard, a
  shared branch, data that may be lost;
- a decision whose delay costs more than the interruption (other sessions are
  waiting on it, a time window closes).

How:

1. Use an existing thread only when it is about this subject.
   `thread_list` (add `closed=true` when an older topic may match); if a
   thread's title and subject are this same matter (the same issue, the
   same decision), `thread_reply` there. A reply does not reopen a closed
   thread (claunch-8aw16.16): the message is kept, the thread stays closed
   and the answer says `stayed_closed` — only the user's own reply reopens
   it. That is not a reason to open a second thread for the same subject:
   the person reads it where the conversation is. A thread about another
   matter is not reused for the alert (see "One thread, one topic").
2. Otherwise `thread_open` with a title you choose: one line naming the
   subject (e.g. `Daemon restart needed to apply claunch-xxxx`), and the
   message as `text`.
3. The message states what is blocked or at risk, the exact action you need
   from the user, the evidence (command output, file path, issue id), and what
   you do meanwhile.
4. When the action is a choice, also file it with `qa_ask thread=<id>` so the
   answer is recorded against the question; the thread message is the alert.

Send one alert and then wait; the user's reply is typed into your terminal as
a thread block. Do not repeat it on a loop. Routine progress and questions
that can wait stay in the terminal or the QA pane: a thread message for every
step makes the notices unreadable.
