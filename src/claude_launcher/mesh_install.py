"""The ``/mesh`` skill: the member protocol, and where it is written.

Registering the MCP server that backs it is :mod:`claude_launcher.install`'s
job — the tools ship in one merged server, so there is no mesh-only
registration to do here. This module owns the skill text that
``/mesh <mesh> [handle]`` primes the agent with; the join briefing the daemon
types into a new member's terminal points at it.

Two things keep it shorter than interconnect's equivalent: everything about
receiving (recv loops, socket watches, doorbell recovery, parking) has no
claunch counterpart, since delivery is a terminal injection — so only the
*sending* discipline, the team-building tools and the compaction-recovery
procedure need teaching.
"""

from __future__ import annotations

from pathlib import Path

from . import fsplan

SKILL_MD = """\
---
name: mesh
description: >-
  Join a claunch mesh and message other agent sessions; incoming messages are
  typed into your terminal by the daemon. ALSO the only correct way to CREATE
  a session from inside one — read it before running any 'claunch
  new-session', which is the user's command and is refused here — including
  how to spawn a child, enrol it in the mesh, set who may talk to whom, and
  end it when it is done.
  Usage: /mesh MESH [HANDLE] — join (or resume membership in) MESH as HANDLE
  (its leading word picks your role; omit to use your session name). Also use
  when a mesh delivery or briefing block tells you to activate the mesh skill,
  after a compaction/restart to recover your membership, or when you need
  another agent to help with the work.
---

# Procedure: mesh member

A claunch mesh is a group of agent sessions that message each other. The
daemon owns delivery: incoming messages are TYPED INTO YOUR TERMINAL as
fenced YAML blocks marked `machine-generated, not typed by the user`. You
never poll, never watch files, never park waiting for mail — arrival is the
wake-up. Your verbs are *sending* and *reading history*; receiving needs
nothing from you.

## Step 1 — identify yourself

SESSION = the `CLAUNCH_SESSION` environment variable (set inside every
managed session). If it is unset you are not in a managed session — tell the
user and stop.

## Step 2 — join (idempotent)

Run `claunch mesh members MESH`.

- If a listed member's session is SESSION, you are already a member — note
  your HANDLE and role from that row and go to Step 3.
- Otherwise join: `claunch mesh join MESH --role NAME`. Your handle is your
  session name — a handle can no longer be chosen (claunch-exo1o; `--as` is
  ignored) — so name your role with `--role` (see *Your role* below).
- If MESH is not on this daemon it lives on another machine: join it by
  address, `claunch mesh join MESH@MACHINE` (add `--code TICKET` if the user
  gave you one). Without a ticket the mesh's owner must approve you — the
  command says "waiting for approval" and you are NOT a member yet. Do not
  retry it; check `claunch mesh requests`, and tell the user you are waiting.

Then catch up: `claunch mesh history MESH -n 20`.

## Step 3 — conduct

Reading a delivery block:

- `needs_action: true` — the batch asks you to **decide**. There is nothing
  to send back in this thread: the decision is recorded where the message
  points — the `ref:` lines under that entry name it (for a cflow2 ask,
  `kind: cflow2.ask` and the ask `id` you answer with `flow_answer` on the
  run). Decide before you continue. Draining past it is how a routed ask
  expired unanswered and fell to the next responder.
- `needs_reply: false` — nothing in the batch owes a reply: do NOT reply.
  Usually it is fyi/ack only — absorb it and continue your work. On a mesh
  that keeps receipts instead of acks (see below) a plain message arrives
  this way too: act on what it asks and send the outcome when it is done.
- otherwise — act on it and/or answer the sender. Each entry shows `from`,
  its message `id`, a `type` when not `say`, `reply_to` when threaded, and
  `ref` when the sender attached a pointer to whatever the message is about.
- **Never leave a reply-expecting message unanswered.** If you can answer
  now, answer. If it instead puts work on you that will take a while, answer
  NOW with a brief `--type ack` ("taking it") and send the real outcome as an
  ordinary message when it is done. This holds for every role, not just the
  ones that produce: to the sender and to the daemon, silence is
  indistinguishable from "never received", and the daemon will start nudging
  you for it.
- **The block's `note` is the ack rule for that mesh, and it wins over the
  line above.** A mesh may replace acks with the daemon's own receipt record
  (policy `delivery.strategies.ack.mode=receipt`); its note then says "do not
  send an ack" and names the mesh it is about. There you send no `--type ack`
  at all: the daemon has recorded that the message reached you, and the sender
  reads it with `claunch mesh receipts MESH <msgid>`. Answer a question, do the
  work a message asks for, send the outcome — and put an instruction for another
  member in `--type say`, never inside an ack: on such a mesh an ack is not
  typed into its recipient's terminal, and a send that would carry a body as one
  is refused, so the text is not lost in silence. The send result's `ack` field
  says which rule the mesh you addressed keeps (`receipt` or `immediate`), so
  you do not have to remember the note you read last.
- Blocks with `kind: heartbeat` or `kind: task-poll` come from the daemon's
  policy engine, not a member: follow their note, never reply to them.

Sending — `claunch mesh send MESH <handle|*> "..."` (the sender is resolved
from your session automatically):

- **Intent, not label**: `--type say` (default) or `ask` invite an answer;
  `--type fyi` / `ack` explicitly do not; `--type decide` (what cflow2 asks
  are sent as) owes the recipient an action recorded somewhere other than
  the thread, which delivery marks `needs_action: true`. Never put your role or a topic in
  `--type` — an unknown type reads as reply-expected and invites reply-all.
  Never dress an INSTRUCTION as `fyi`/`ack` either: it tells the recipient it
  owes you nothing, and the daemon will not chase a member who owes nothing.
- **Direct over broadcast**: address the peer(s) concerned; `'*'` is for
  genuinely shared announcements only. `'*'` reaches every connected member,
  finished sessions waiting to be ended included, and each spends a turn on
  it — so every `'*'` send comes back with a `BROADCAST` advisory. When the
  audience is a board state, name it: `@in_review` resolves to the members
  whose issue is `in_review` on your board (the landing queue). **A worker
  may not send to `'*'` at all**: the daemon refuses it with the reason
  (one worker's `'*'` reached 844 members and drew 76 response nudges,
  claunch-v0h29). Name your parent, your reviewer or the peer instead; an
  announcement for the whole mesh goes through the leader.
- **Fan-out with per-peer instructions = ONE batch send**: shared preamble
  as the body plus `--section w1="..."` `--section w2="..."` — each peer is
  delivered only its own slice. A recipient you give no section still
  receives the send -- the shared body alone -- so write that body as a
  message that stands on its own, or address only the members who have a
  section. Via MCP, `sections={handle: {text, type}}`;
  a section `type` overrides the intent per recipient (fyi for the peer who
  only needs to know, ask for the one who must act).
- **Thread answers**: `--reply-to <msgid>` (ids appear in delivery blocks
  and history).

### What belongs in a message, and what does not

Delivery is an injection: your body is TYPED INTO each recipient's terminal
and spent out of their context, multiplied by how many you addressed. That
makes a message the wrong home for anything that gets read back later.

- **Records go to the board, not the wire.** Evidence bundles (branch, tip,
  hashes, test counts with the axis and tree they were taken on, both-way
  diffs, what a branch carries, review limits), decisions, adopted rules,
  findings and hand-offs belong where they persist and can be pulled — this
  repository's issue board, reached with `claunch beads` from any worktree.
  `claunch beads comments add <id> -f <file>` takes a long bundle from a file.
  A shared convention that is not itself a work item still belongs there: put
  it in a `doc`-type issue and append its revisions as comments.
- **Never write to `.beads/issues.jsonl` yourself.** The board's real store is a
  database — an embedded board keeps it in `.beads/embeddeddolt/`, a
  shared-server board on the machine's server — and that file is an export of
  it, with `claunch beads` the only way in. A line you write by hand never
  reaches the database, and the next `bd export -o .beads/issues.jsonl` any
  session runs overwrites the file from the database — your record is gone with
  no error and no warning. This covers every tool that writes a file: Edit,
  Write, `sed -i`, a shell redirection. Seeing that file modified in `git
  status` is normal — the daemon and other sessions write the board — so
  leave it alone rather than reverting or tidying it.
- **Then send the nudge.** Four lines: the issue id and its state, the comment
  marker you just wrote, the ONE value that changes what the reader does (a
  delta, whether an unresolved limit exists), and what you want from them. The
  reader pulls the rest — `claunch beads show <id> --json`,
  `claunch beads comments <id>`, or a whole queue in one
  `claunch beads list --status in_review --json`.
- **Keep that value line.** A nudge carrying no value makes the reader either
  pull everything (you saved nobody anything) or judge without pulling, which
  is worse.
- **Events stay on the wire.** A base that moved, a window that opened, a
  correction, an answer to a question asked — these mean something only now
  and are never read back. Send them, and keep them short.
- **The split needs a shared board.** A member on another machine (`members`
  shows `machine/session`) cannot reach yours. Send that peer the bundle
  itself — but not the files: what it needs to *see* it can read for
  itself with `peer_file` / `peer_git` (below), so a bundle names paths and
  hashes, not contents.

### Reading a peer's checkout, and not colliding in it

Three read-side tools reach a member's working directory wherever its
daemon is — on this machine or over the relay — and they go through the
same member graph as a message: you can read from a member you are
connected to, and only from those.

- `peer_file {mesh, member, path}` — one file from that session's checkout
  (path confined to it; content cut at `max_bytes`, with `truncated` and
  the whole file's `sha256` so "same file" and "same prefix" stay apart).
- `peer_git {mesh, member, op, args}` — `status`, `diff`, `log`, `show` or
  `branch` there, read-only, with typed arguments (`diff {base, head,
  paths, stat}`, `log {n, range}`, `show {ref}`); a bad ref comes back as
  git's own message with a non-zero `rc`, not as an error.
- `lease {mesh, op, key, ttl, note}` — the coordination primitive for two
  members that would otherwise edit the same thing on two machines. The
  mesh's authority daemon grants a `key` to one holder at a time; `acquire`
  on a held key answers `ok: false` with `held_by`, their `note` and the
  deadline, which is your cue to wait, message them, or pick another key.
  Keys are plain strings by convention — `path:<repo-relative file>`,
  `issue:<id>`, `branch:<name>`. A lease expires on its own (15 min by
  default, 4 h at most): `renew` while you work, `release` when done, and
  never rely on one you have not renewed. `list` shows who holds what.

`member` takes three forms: a handle, a member's session name, or
`<machine>/<session>` when two daemons each run a session of that name.
The session name is there because a session name is usually what you were
told — a spawn, the board and a terminal all name sessions — and the
daemon to route to is then read off the member row instead of being typed
by you. The reply names the `member`, `session` and `machine` it resolved
to, so an address that hit the wrong peer is visible in the answer.

Whether you need these tools at all is answered before you ask. Every
delivered message carries a `machine:` line for its sender: `local` when
that member's session runs on this daemon, and the daemon's name followed
by `(remote)` when it does not. Local means you already share the
filesystem, the git objects and the board with them, so read the path
yourself and cite it; remote means the relay is the only way in and these
tools are it.

CLI equivalents: `claunch mesh ops file|git MESH MEMBER ...` and
`claunch mesh lease MESH acquire|renew|release|ls KEY`. None of these write
anything on the other machine — a change there is still a message to the
member who sits there.

Never write a record to the board and then send the same content as prose:
you have paid for it twice and only one copy survives the round. In one
measured hour of a six-worker mesh, 54% of everything typed into terminals
was `fyi`/`ack` — records that by their own intent asked nobody for anything.

## Step 4 — creating sessions

**`spawn` is how a session creates a session.** Not `claunch new-session` —
that is the user's command, and it is refused from in here because a session
made with it would have no parent, no mesh, and no way to report back to you.
This holds whenever you are asked to create one, including when the user asks
directly ("make a coder session in the other repo"): the request is still
yours to carry out, with `spawn`.

- `children` (MCP) or `claunch spawn --help` — what you may spawn *before*
  you try: how many are left, how deep you are, which fields you may choose,
  and the **workspaces** you may send a child to.
- **Spawn**: MCP `spawn` with `role` and a `task`, or
  `claunch spawn --role ROLE --task "..."`. The child's handle is its
  session name (no handle can be chosen). The child inherits
  your harness, profile and working directory — you choose WHO it is, not
  what it runs. Give it a `role` from this mesh's vocabulary (`claunch mesh
  roles MESH`) and a `task` that says what it is for; a child that has to ask
  what it exists for has already cost you a turn.
- **A task longer than one plain sentence does not go in `--task "..."`.**
  Inside double quotes the shell runs every backtick span and `$(...)` as a
  command *before* `claunch` starts, so a task that quotes a command runs
  it. A task that listed the daemon stop command as something the child must
  not run stopped the daemon and every session on it (claunch-5hjjt). Pass
  such a task through the MCP `spawn` tool (its `task` field never reaches a
  shell), or write it to a file under `$CLAUNCH_SCRATCH` with your file tool
  and pass `claunch spawn --role ROLE --task-file PATH` (`-` reads stdin, for
  a heredoc whose delimiter is quoted: `<<'EOF'`). The same holds for
  `--issue-text`, `--context` and `claunch mesh send`: text with backticks
  goes through a file, stdin or an MCP tool, not a double-quoted argument.
- **Name the child's `model`: `large`, `medium` or `small`.** `large` for code
  changes and multi-step work, `medium` for somewhat hard tasks, `small` for
  lookups and light chores. A spawn with no
  model (that is `default`), `default`, `xlarge` or a model name whose tier
  cannot be verified needs the person's explicit approval, and unanswered for
  5 minutes it is cancelled with nothing created; `small`/`medium`/`large` is
  created
  even unanswered. `children` reports the rule in force as `model_rule`
  (naming a model needs `model` under `may_choose`, i.e. `spawn.allow_args`).
- **Spawning more than one child that edits code? Give each a `worktree`.**
  Two agents in one checkout overwrite each other's edits mid-edit; a named
  `worktree` gives the child a second checkout of your repository on its own
  branch. **Always prefix the worktree name with a session name** — the
  branch the checkout sits on shares the name: the child's session when you
  set one (`worktree: s54-detail-split`), otherwise your own ($CLAUNCH_SESSION,
  e.g. `s45-detail-split`). A bare word like `helper-auth` says nothing about
  whose checkout it is and can collide with another session's branch.
  `worktree: auto` lets the daemon name a new one `<you>-<child>-<stamp>`;
  `worktree: none` keeps the child in your directory. `true`, `false` and
  `""` are refused, and children given the same name share one checkout. A new
  worktree is cut from the trunk unless you add `rebase_onto` with a branch
  — then it begins there, which is how a child's branch is stacked on yours.
  Naming one that already exists returns to that checkout — `rebase_onto`
  then rebases it onto your branch first; if the rebase cannot apply
  cleanly the spawn is refused with nothing created, so say so instead of
  retrying.
- **A different directory is a `workspace`, not a path**: `workspace: NAME`
  (`-w NAME`), one of the names `children` lists. A bare path is refused by
  policy, and reaching for `new-session -c DIR` because of that is exactly the
  mistake this step prevents. If the directory you need is not registered, say
  so — `claunch workspace add DIR` is the user's call, not yours.
- **Leave `mesh` out.** The child joins the mesh you are in, connected to you
  and to nobody else; if you are in none, one is opened for the two of you.
  Name a `mesh` only to put a child somewhere other than your own. (`'-'`
  skips a team mesh; its parent/child channel is still created.) A child in a
  different mesh receives a private parent/child channel too. The spawn
  response's `parent_channel` names the mesh and both handles; use that route
  to exchange messages. These auxiliary channels do not become the default
  team mesh for later children.
- **Leave `workflow` out too.** The child starts on the run your OWN workflow
  pairs children with (`default_child_cflow`; `children` reports it as
  `child_cflow`), and on none when your workflow pairs with nothing or you are
  driving no run — so the pair is declared once, in the workflow file, instead
  of retyped at every spawn. `workflow: NAME` overrides it and starts that run
  scoped to the child's own session; `workflow: '-'` gives a child no run
  where the pair would have given it one.
- **A spawn waits for the person's approval** unless its `role` is
  `reviewer`: the answer is `pending` with a request id, not a session. The
  outcome is typed into your terminal as a `[claunch spawn-request <id>]`
  block, which names the session created (approved, unanswered after 5
  minutes, or made by hand -- then the name may differ from your `name`).
  Until that block arrives, do not message, connect or kill the child or
  write its name anywhere, and do not spawn again for the same work. A
  rejection means nothing was created: carry on without the child.
- **A block that says `cancelled` for the model is not the end.** Do what the
  block says, in the same turn: when models are open it tells you to spawn
  again with the same fields plus `model: large` (or `small`) -- that retry is
  the fix, not a duplicate; when they are shut it tells you to ask the person
  to approve. Sitting on the cancellation leaves the work with nobody.
- A refusal that mentions `spawn.<something>` is policy, not a bug: the limit
  is in the user's `~/.claude-launcher/.claunch.yaml`. Do not retry it — tell the user which
  key would allow it, and carry on without the child.

Spawn when the work genuinely splits — parallel tracks, or a second pair of
eyes you will actually talk to. Every child is a real terminal burning real
tokens, and one you never message is pure cost.

**`kill` ends one and gives the slot back.** MCP `kill` with the child's
`session` name — the same authority as `connect`: your own subtree, never a
peer and never yourself. Use it when a child's work is done and you have its
report, not to quiet one you stopped reading: ending a session mid-task loses
whatever it had not sent you, and if you are unsure whether it is still
working, ask it first. Its mesh row stays, reading `exited`, so the roster
still shows who did the work. Calling `kill` again on a child that has
already exited changes nothing and tells you so — if the slot did not come
back, a second `kill` is not the fix, `children` is where to look. Killing is
yours to do, but clearing and respawning are the user's (`claunch
clear-sessions`, `claunch respawn`), and a session your mesh still lists
cannot be cleared until it leaves the roster.

**A `held` (or `delayed`) member is asleep, not ended.** Its process is not
running — a hold stopped it, or a daemon restart has not relaunched it yet
(`delayed`) — but its conversation, run and worktree are kept.
A message you send it wakes it and is delivered once it is back up — so
keep addressing it as you would a busy peer, and do not give up on it,
re-assign its work or report it gone. The other stopped states (`exited`,
`failed`, `missing`) do not wake on a message: nobody reads them until a
person revives the session.

**`handoff` ends YOURSELF, after handing the work on.** The one way a
session may end itself: MCP `handoff` with `text` (your wrap-up — what
changed, files and commits, decisions, what is open) and, unless you are a
quick-fork, `to` (the session that carries on). The daemon types the text
into that session as a fenced block and only then ends yours, so a delivery
that fails keeps you alive and says so. A quick-fork (your opening carries a
`--- forked from here ---` marker naming its origin) leaves `to` out: the
wrap-up goes back to the origin, or to the nearest live session above it
when the origin has ended (a copy can itself be quick-forked). With none
live the reply says `undelivered`: the text was saved, you were not ended,
and telling the user is yours. An operator can ask for it from the
dashboard (the copy's **merge** button, or the detail panel's **Hand off**
box) — the request is typed into your terminal, and answering it is this
same call. Do not call it before the work is done: the text is the only
thing of the session that survives.

**Your children start connected to YOU and to nobody else** (unless the mesh
declares extra wiring — some meshes connect, say, every worker to a reviewer).
That is the point: you decide who they may talk to. Each is told that you are
its parent and given the exact `mesh send` that reaches you, so expect reports
— and when one goes quiet, ask it rather than assuming it is still working.

- `members` shows `reachable` — who *you* can message — and `member_links`,
  the whole graph. `claunch mesh members MESH` lists the connected pairs.
- MCP `connect` / `disconnect` (or `claunch mesh connect|disconnect MESH A
  B`) rewires a pair. You may only edit an edge touching a session you
  spawned, or one of its descendants — you wire your own team, not somebody
  else's, and you cannot connect yourself to anyone.
- Connect two workers when they need to coordinate directly and you would
  only be relaying. Leave them apart when you want their work independent —
  two reviewers who cannot compare notes give you two opinions instead of
  one.
- A send to a member you are not connected to is **refused**, and `'*'`
  silently skips them. There is no routing. But the refusal **files a wire
  request** for you: it names the peer you tried to reach and tells the one
  session that can open that edge. So do not then message anybody about it,
  and above all do not send that session the content you meant for the peer —
  that is the relay this replaces, and it costs four injections and two of
  their turns where the channel costs one. Carry on with what you can do
  without the answer; you are told when it is granted or declined.
- Your side of a request you are given: `wire_requests` (MCP) or `claunch
  mesh wire-requests MESH` lists what is waiting on you. **Grant** with
  `connect` — that is the whole answer. **Decline** with a reason when you
  meant those two independent, or when what is really needed is your ruling
  rather than a conversation; a decline is final, is carried into the
  refusal the requester gets if it asks again, and therefore costs nothing
  further. Leaving one open is the only answer that keeps costing you.

Children come back when the daemon restarts, on their parent's terms — same
conversation, same handle, same role. What does not come back is the drive:
a restored session is resumed but sitting idle, so re-brief the ones you are
waiting on rather than assuming they carried on where they stopped.

## Your role

Your role is the `role` you joined or were spawned with. Your handle is your
session name and picks no role, so a join or spawn that names none lands in
free-role, a member with no role's powers but free to carry out the task
its creator gave it — asking that creator, not the leader, when unsure.
(Members that joined before handles were fixed to session names keep the
handle they had, and its leading word may have picked their role.)
The join briefing names your role and points you at your
**stance** — run `claunch mesh stance MESH`, and treat what it prints as
binding.

A member may also hold **subroles** — further roles it answers for besides
its primary one (`claunch mesh join --subrole reviewer`, `spawn` with
`subroles`, or later `claunch mesh subroles MESH HANDLE --add reviewer`).
A subrole is where a workflow's delegated decision (`from: [{role:
reviewer}]`), a `filter_roles` check or the policy engine also finds it, and
its stance binds you too: the join briefing carries each subrole's stance
after the primary's, each with its own text id, and `claunch mesh stance
MESH` prints them in the same order. The roster spells the set as
`leader+reviewer`, and the join briefing lists yours on a `subroles:` line.
Roles are not fixed at the join: `claunch mesh subroles MESH HANDLE
--primary ROLE` (or the Roles editor in the dashboard's session panel)
changes the primary too. When yours change, a `role change` block is typed
into your terminal — for a new primary it carries the new stance with its
text id, and that stance replaces the one you joined with; an added
subrole's stance rides the same block.

A mesh may define its own vocabulary, so do not assume the names above:
`claunch mesh roles MESH` lists the roles this mesh actually has, and
`claunch mesh stance MESH` re-prints yours. Roles set stance, not
permissions. A `stall:` message from the `policy` sender tells the watching
roles that a member looks stuck — check on that member; never reply to the
notice itself. `claunch mesh owed MESH` is how you check: it lists who was
asked something and has answered nothing, and it will list YOU if you have
left mail hanging.

## Recovery (after compaction or restart)

Membership lives in the daemon and survives; your context may not. The whole
of it comes back in one call: the `rebrief` tool (or `claunch rebrief`)
re-derives your memberships and roster, the replies you owe, your cflow run,
your parent and children and your recorded opening task from the daemon's
current state. Managed claude sessions also run it automatically — a
SessionStart hook fires it on /compact and /clear — so if a rebrief block is
already on screen, act on that instead of asking again.

Blocks that never change carry a `text id:` printed next to them — your
opening task, your stance, the cflow step you are on. A session reminder's
Role, Context and Cflow sections name those ids without repeating the text.
Use them as a check you can actually
perform: search this conversation for the id ATTACHED TO ITS TEXT. A bare
mention (the reminder's own line) does not count. If it is not there, that
block is gone from your context — `rebrief` with `id` hands it back
(`claunch rebrief --id ID`), and the cflow `recall` tool does the same for a
step. Do not reconstruct any of them from memory, and do not spend a turn
re-reading one you can see you still have.

The pieces, if you need one alone:

1. SESSION = `CLAUNCH_SESSION` env var.
2. `claunch mesh ls` — the meshes on this daemon.
3. `claunch mesh members <mesh>` — the row whose session is SESSION is you
   (handle + role). Its "connected pairs" section is the topology you set up
   and forgot.
4. `claunch mesh stance <mesh>` — re-read your role's stance, which the
   compaction dropped along with the join briefing.
5. `claunch mesh history <mesh> -n 30` — re-read the recent conversation.
6. If you were coordinating others: the `children` tool lists the sessions
   you spawned. They are still running and still waiting on you — a
   compaction is invisible to them, so a child you forget is a child that
   sits idle holding a finished result.

Undelivered messages are redelivered by the daemon automatically — never ask
peers to retransmit.

## Cross-machine notes

Members may live on other machines (`members` shows `machine/session` and
reachability). Address them by handle exactly like local peers. Every mesh
has one primary daemon that owns membership: joining from elsewhere is
`claunch mesh join MESH@MACHINE` and may wait for that owner's approval.
If your daemon is a mirror and the primary is unreachable, `send` reports
`queued` (delivered on reconnect, in order) and `join` fails until it
returns. When remote members show `remote-disconnected`, mention the delay
if coordination depends on it, but do not retry-spam.
"""


def write_skill(skills_dir: Path) -> Path:
    path = skills_dir / "mesh" / "SKILL.md"
    fsplan.write_text(path, SKILL_MD)
    return path
