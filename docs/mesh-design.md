# Mesh: session-to-session messaging

Status: all seven phases implemented — local mesh, federation over the relay,
the nudge-policy layer, the agent conveniences (MCP wrapper, join briefing),
the primary/mirror redesign, membership-first joining, and the ranked peer
graph that replaced the star.

Mesh lets claunch sessions — the agents running inside them — exchange
messages. Sessions are grouped into a *mesh* (on the web dashboard or via the
CLI), each member gets a handle, and members send each other messages that the
daemon **types into the recipient's terminal**. With a relay uplink configured,
meshes can span machines on different networks.

The concept and several policies are ported from the `interconnect` project
(file-backed agent mesh). The transport is deliberately different — see below.

## Why delivery is always send-keys

interconnect delivers by appending to a per-member file ("socket") and then
needs five layers of workarounds because a file append cannot wake an agent
that is not listening: a Monitor/`tail -F` watcher, a doorbell-coalescing proxy
process the human must remember to run, in-band heartbeat pings, an
out-of-band tmux `send-keys` escalation ("nudge"), and Stop/SessionStart hooks
for harnesses without a Monitor tool. An agent whose turn ended — watcher dead,
no `recv` parked — never reads its socket again; that failure mode is the root
of most of interconnect's complexity.

claunch owns every member's PTY, so it can make the escalation tier the *only*
tier: the daemon injects the message into the recipient's terminal (bracketed
paste + Enter). Arrival **is** the wake-up. No Monitor tool, no doorbell, no
proxy process, no hooks, no `recv`, and no nudge feature — all removed by
design, not omitted.

The injection itself is **not** open-coded per sender. Getting it right means a
bracketed paste followed by an Enter written *separately* — bundled into one
PTY write, a paste-aware TUI folds the CR into the pasted text and the message
is typed but never submitted. That rule lives in `Session.deliver(text)` (and,
across a process boundary, `POST /api/sessions/{name}/deliver`); mesh delivery,
mesh/policy nudges, cflow nudges and spawned-child tasks are all callers of it.
`tests/test_delivery_contract.py` fails the build if a new sender reaches for
the raw writers instead.

Two writes are only two *reads* if the program is reading, and a starting TUI
is not. Measured against Claude Code: it prints its banner and goes quiet at
~2.5s, enables bracketed paste at ~6s, and does not accept a submit until
~10s. Anything written before that comes back out of one read with the CR
folded into the text — the same typed-but-unsent symptom, caused by the reader
rather than the writer, and unfixable by any delay between the two writes. So
`deliver` waits for the two together: bracketed paste **on**, and the session
quiet **since**. It latches, so only a session's first message pays for it,
and it is bounded from spawn, so a harness that never settles delays a message
rather than losing it.

A session's *own* opening message sidesteps this entirely: it is arranged
before the harness starts and handed to `claude` as its positional prompt, so
it is the first turn rather than something typed in. See "sessions that start
with a job" in the README.

Consequences:

- Receivers need zero cooperation and zero setup. Any harness works.
- The agent-facing surface shrinks to *sending* (`claunch mesh send`), which
  works from any session shell because `$CLAUNCH_SESSION` identifies the
  sender.
- Delivery is idle-aware: the daemon already samples each session's screen for
  idleness, so messages are held until the recipient's turn is over, and
  bursts are coalesced into one injection (interconnect's `settle`). It is
  keyboard-aware too: a human typing in the recipient's terminal (attach, web)
  parks the injection until their keyboard has been quiet for a moment, so a
  delivery never types itself into a message being composed.

## Ownership: relay-optional federation

The relay is **not** a required component of claunch sessions, so it cannot be
a required component of mesh either. The model is a federation:

> **Note (v2)**: the equal-replica reading of this section is superseded —
> a mesh now has one authoritative *primary* daemon and guest daemons hold
> mirrors (see "Federation v2"). What stays true: the relay remains optional
> for purely-local meshes, every daemon still owns delivery into its own
> PTYs, and disconnection still degrades to durable queues, never data loss.

- Every daemon fully owns its local side: its sessions, their mesh
  memberships, delivery into their PTYs, its copy of the message log, and
  policy execution (heartbeats etc.) for its own members.
- A cross-machine mesh is an *agreement* (link) between daemons, negotiated
  over the relay tunnel while it is up. The link handshake exchanges
  mesh-scoped tokens, so daemons grant each other message delivery for that
  mesh only — never their full API tokens.
- If the relay drops, the mesh partitions gracefully: local members keep
  messaging each other, remote members are shown `unreachable`, and messages
  addressed to them queue on the sender's daemon for delivery on reconnect
  (the sender is told `queued — relay disconnected` immediately).
- Relay connectivity is surfaced constantly: a status line in session-related
  CLI output, a badge in the web header, per-member reachability in mesh
  views.

## Identity

- A session's global address is `<relay-name>/<session-name>` (e.g.
  `work-pc/s0`). Session names are unique per daemon; the relay registration
  name (default: hostname) is the machine-level qualifier and the only
  cross-network identifier in the system.
- Inside a mesh, members are addressed by **handle** (unique per mesh). A
  member record maps `handle -> (machine, session)`; machine is empty for
  local members.
- Agents self-identify via `$CLAUNCH_SESSION` (injected into every session's
  children). No pane ids, no pids, no cwd-keyed markers — those were
  interconnect's machine-local identifiers and do not survive a network hop.
- Roles are inferred from the handle's leading word (`worker_1`/`coder2` ->
  worker, `moderator`/`mod` -> leader) unless given explicitly — same
  convention as interconnect, aliases included. See **Roles** below.

## What is kept from interconnect, what is dropped

Kept (as concepts or ported logic):

- mesh/channel + membership, handle/role conventions
- message shape (`id`, `ts`, `from`, `to` = `*` | handle | list, `type`,
  `body`, `reply_to?`), append-only `log.jsonl` history
- batch `sections` (`{handle: text|{text, type}}`): the log stores ONE
  composite message (plus `shared` + `sections` fields); *delivery* slices
  per recipient — shared preamble + own section only — and a section's
  `type` overrides the top-level intent for that recipient. Section keys
  must be actual recipients of the send (never silently undeliverable).
  Slicing happens at delivery time, so a federated batch crosses machines
  as one message and the remote daemon slices for its own local members
- message intents: `say`/`ask` invite a reply, `fyi`/`ack`/`ping` do not
  (`expects_reply` is derived on read, never stored — interconnect's
  contract); unknown types are accepted but draw a reply-all advisory.
  A delivery batch of only no-reply intents is marked `needs_reply: false`
  ("no reply expected"), and such deliveries never arm the heartbeat.
  Reply-optional is not the same as "nothing is owed": `decide` (the intent
  cflow2 asks travel as) requires an action recorded where the message's
  `ref` points. A batch containing one is marked `needs_action: true` and
  its note says so — under the bare no-reply wording responders drained past
  routed asks until they expired to the next group
  (claunch-ask-decide-needs-reply-zaxct). Because the note names the entry's
  `ref`, the entry carries it: a message's `ref` is relayed verbatim into the
  delivery block, still uninterpreted, so the pointer the note gives resolves
  instead of naming a field the block dropped
- per-member delivery cursors into the log (durable "what was delivered")
- settle-based burst coalescing before delivery
- (phase 3) heartbeat / task-poll / stall-warning *policies*, running in the
  daemon and edited on the web — the proxy TUI's feature set without the
  proxy process

Dropped (obsoleted by send-keys delivery):

- Monitor tool / `tail -F` doorbells, the coalescing proxy process and its
  locks, Stop/SessionStart hooks, MCP `recv`/`pending`, the nudge escalation
  tier, all tmux dependence (`panes.json`, `force_ping`, paste-buffer), the
  two interconnect TUIs (replaced by the web dashboard), turn caps and
  role-based routing bans (may return later if needed).

## Storage

Machine-local runtime state, next to the other daemon state:

```
~/.claude-launcher/daemon/mesh/<mesh>/
  mesh.json      {name, created_at, members: {handle: {session, machine, role, subroles, joined_at}},
                  links: {machine: {token_in, token_out, created_at}},
                  invites: {token: minted_at}}
  log.jsonl      append-only message log (one line per send or peer ingest)
  cursors.json   {members: {handle: delivered-index}, peers: {machine: forwarded-index}}
  cursors.journal.jsonl  appended cursor entries since the last snapshot: one short
                  line per write, only the keys it touched, in the one-letter form
                  {m: members, l: links, r: receipts, w: response_watches,
                  d: dismissed, x: discarded, s: stranded_told, k: link_skips,
                  p: peer_failed}; a null drops a key. Reload reads cursors.json
                  first, then this file in order, and rewrites it without any line
                  a crash cut in half. Every 256 lines or 1 MiB it is folded into
                  cursors.json and truncated. Deleting it loses the writes made
                  since the last snapshot.
```

The journal exists so a delivery does not rewrite the whole cursor snapshot
(claunch-ddewf.1): `cursors.json` keeps its name and format, and anything that
reads it alone sees the last compaction rather than the last delivery.
Compaction writes `cursors.json` first and truncates the journal second, so a
reload between the two reads the newer value of every key the journal named.
A key moved in memory without being named is only in the snapshot, and a stale
journal line replayed onto it moves it back -- a re-delivery that loses no
message, and narrower than a reload that never moves a position back.

Message logs are per-daemon; federation exchanges messages, not files. Both
cursor maps index into the same log, so local delivery and peer forwarding
share one durability model (the phase-1 flat cursors format is migrated on
load).

## HTTP surface (phase 1)

All under the existing auth (Bearer token / web cookie):

- `GET  /api/mesh[?state=S]` — meshes + member counts (+ relay status);
  `state` filters each mesh's roster as below
- `GET  /api/mesh?view=V` — the caller-shaped answers. Each carries the slice
  one reader uses, because the full answer is 29,085,565 B on the fleet's
  largest roster while no caller reads more than part of it (claunch-9ou8p).
  `state=S` still filters the roster where the view has one.
  - `rail` — the dashboard rail and `claunch mesh ls`: local members, counts,
    messages, pending-request count. 1.38 MB against the full answer's 29 MB.
  - `requests` — `claunch mesh requests`: `{meshes: [{name, requests[]}],
    outgoing, relay}`. 69 KB. A mesh with no pending request is left out.
  - `reviewers` — `workspace_check`'s occupancy axis:
    `{meshes: [{name, reviewers: [{session, handle, local}]}]}`. 11.7 KB.
  - `picker&session=S` — `cflow` ask routing (`responders.pool`): the asking
    session's own edges. `session` is required (400 without it).
  A daemon older than a view ignores `view=` and answers the whole roster;
  `workspace_check` falls back to the full answer's `members` when no row
  carries `reviewers`, and the other three callers read keys that answer has.
- `POST /api/mesh` `{name}` — create
- `GET  /api/mesh/{mesh}[?session=S][&state=S]` — members, per-member
  `local`/pending/reachability; `you` is the handle `S` wears here (or null).
  `state` picks which members get a record and which pairs `member_links`
  lists: `current` (running, remote, held, delayed) when absent, `all` for
  every member, or lifecycle words comma-joined; `member_counts` is over
  every member either way (claunch-cj2th: the old `all` default was 67MB
  on a 1559-member mesh)
- `DELETE /api/mesh/{mesh}`
- `POST /api/mesh/{mesh}/members` `{session, handle?, role?}` — join
  (400 when a given handle has the session-name shape — `s` and a digit —
  and is not that session's own name; the error says what to retry with,
  claunch-ef6m4)
- `DELETE /api/mesh/{mesh}/members/{handle}` — leave
- `POST /api/mesh/{mesh}/messages` `{from, to, body}` — send (`from` is a
  handle or a session name; the CLI passes `$CLAUNCH_SESSION`)
- `GET  /api/mesh/{mesh}/messages?limit=N` — history. Each message is
  annotated with where it *got to*: `recipients` (the address re-resolved
  against the member graph now, so a `"*"` is named and a since-cut edge is
  gone), `delivered` (those recipients whose terminals it has been typed
  into) and `remote` (recipients on another daemon, whose consumption is that
  daemon's to know). The log itself stores none of this — it stores the
  address — and a reader drawing the traffic needs the difference between a
  message that has landed and one that is still queued.

Plus a prerequisite: `POST /api/sessions/{name}/keys` accepts
`{"paste": "multi\nline text", "enter": true}` — bracketed-paste injection, so
multiline content does not submit once per newline.

## Federation (phase 2) — retired, replaced by v2 below

> **Status: retired.** This symmetric-replica model shipped and worked,
> but field use showed its structural flaw: no daemon is authoritative, so
> handles can race across daemons (merge resolves by skip-and-warn), member
> knowledge is non-transitive (A-B + B-C links leave A blind to C), any
> linked daemon can mint invites, same-named meshes merge by accident, and
> each daemon holds only a partial history and its own policy engine. See
> "Federation v2" for the model that replaced it; this section is kept only
> to document what was retired and why. v1 on-disk federation state (links /
> peer cursors) is dropped on load, not migrated.

Linking two daemons' copies of a mesh is invite-based:

1. `POST /api/mesh/{mesh}/invite` on daemon A mints a single-use invite code
   (base64 of `{mesh, machine, token}`); the human carries it to machine B.
2. `POST /api/mesh/link {code}` on daemon B performs the handshake **over the
   relay's backend bridge**: B opens `PEER_OPEN` to A and POSTs
   `/peer/mesh/link {mesh, machine, token, reply_token, members}`. A consumes
   the invite, stores the link `{token_in: invite, token_out: reply_token}`,
   and replies with its local member list. Both sides now hold a mesh-scoped
   token pair — never each other's daemon Bearer tokens.

Peer traffic rides three daemon endpoints deliberately outside `/api/` (so the
daemon-token middleware does not apply; each handler checks the per-link mesh
token itself):

- `POST /peer/mesh/link` — invite redemption (above)
- `POST /peer/mesh/messages` — batch message forward, deduped by message id
- `POST /peer/mesh/members` — member-list fanout on join/leave

Transport: one raw HTTP/1.1 request per bridged stream (`Connection: close` +
`Content-Length`), through `RelayUplink.peer_http` — the relay's `PEER_OPEN`
extension (see mux-relay `docs/tunnel-protocol.md` §4.1; opt-in via
`allow_backend_peering`, capability-gated by the REGISTER_OK caps bit).

Forwarding rules:

- Each message carries an `origin` machine; only the originating daemon
  forwards it to peers, so broadcasts never echo between daemons.
- The per-peer cursor (`cursors.json` `peers`) marks what a peer has
  acknowledged; a failed flush backs off (5s doubling to 60s) and retries,
  and the sender is told `queued_remote` immediately. Retrying is bounded
  (claunch-n10kx): once a peer has been unreachable for
  `PEER_GIVEUP_SECS` (30 minutes) the authority writes off the stretch it
  still owed that peer — it records the stretch in that peer's
  `link_skips` (`cursors.json` `link_skips`) as `[anchor, length]`, where
  `anchor` is the peer's log length when it was cut, records
  `peer_failed` `{at, failed, skipped, error}`, and sends each sender of
  a message addressed to that peer's members one fyi naming the
  recipients and message ids. The peer's own cursor is untouched, so the
  peer daemon needs no change: a peer log of length `n` maps to our index
  `n` plus every stretch anchored at or below `n`, and a sync batch stops
  at the next anchor. Because the anchor is in the peer's coordinates, a
  resync that lowers the cursor (the peer lost log) re-sends what came
  before the stretch and still steps over the stretch; messages already
  reported as not retried are not sent again. A sync goes in batches of at most
  `SYNC_BATCH_MAX` (500) messages and `SYNC_BATCH_BYTES` (2 MB).
- Remote members surface as `remote-connected` / `remote-disconnected`
  reachability depending on the live uplink state; linked peers appear in
  mesh views, the CLI and the web panel with three counts: `queued`
  (messages still owed that are addressed to the peer's members), `lag`
  (log entries the peer is behind) and `failed` (the last write-off).
  Before claunch-n10kx `queued` was the log lag, so an idle peer with no
  members showed tens of thousands of "queued" messages.

## Federation v2: primary/mirror (phase 5 — implemented)

> **Note (phase 7)**: the *topology* of this section is superseded — the
> hub-and-spoke below is now the special case of a ranked peer graph where
> only the authority has links (see "Ranked peer graph"). What stays true:
> the mesh still has exactly one authority at a time, it still sequences THE
> log, and guests still hold mirrors with durable outboxes. "Primary" now
> means `peers[0]`, a position rather than an identity.

The goal was always "sessions on different networks woven into ONE mesh";
v2 keeps that goal but gives the mesh a single source of truth.

**Roles.**

- **Primary daemon** — the mesh's creator and owner (unchanged from local
  meshes today). Holds the authoritative state: the member registry, THE
  message log (one id + sequence per message), the policy config and its
  only running engine, invite minting, and a delivery cursor per guest.
- **Guest daemon** — linked by its first approved join (phase 6; the
  original invite/link ceremony is retired). Holds a **mirror**: a
  synced copy of the roster + log (for its UI and agents to read), the
  terminal-injection delivery for its own local member sessions, and one
  durable upstream queue toward the primary.
- **Secondary guest member** — a session on a guest daemon. Its join, leave
  and send are *requests* forwarded to the primary; the primary decides,
  sequences, and fans out.

**Topology: hub-and-spoke.** Guests talk only to the primary; guest-to-guest
traffic routes through it (transitivity solved — no pairwise links). Only
the primary mints invites. Loop prevention (origin gate) becomes
unnecessary; message ids remain for idempotent redelivery.

**Aligned decisions.**

1. *Name collision on link*: if the guest already has a local mesh with the
   invite's name, `link` fails with an error — never merge. The user renames
   or removes the local mesh first.
2. *Local DMs on a guest still go through the primary*: every message —
   including one between two members of the same guest daemon — is
   sequenced by the primary, so every daemon's history is identical (modulo
   tail lag). Primary unreachable means those conversations queue too.
3. *Policy engine runs on the primary only.* Guests piggyback member
   activity/idle state onto their cursor acks; nudges arrive as ordinary
   deliveries and the guest applies the usual idle-gate at injection time.
4. *Joins fail fast when the primary is unreachable* — membership is an
   authoritative decision (central handle uniqueness), so no queued joins.

**Flows.**

- *Link*: established by the first approved join from that machine (phase
  6) — the guest receives a roster + log snapshot and a guest credential;
  the primary records the guest machine and its cursor. The mirror records
  `primary: <machine>`.
- *Join (guest member)*: guest daemon forwards the join to the primary,
  which enforces handle uniqueness, records the member, fans the roster out
  to all guests; the guest injects the join briefing locally.
- *Send (any member)*: guest forwards to primary; primary assigns id/seq,
  appends to the log, delivers to its local recipients, and fans out to
  each guest daemon by cursor; guests append to the mirror and inject into
  their local recipients' terminals. Batch sections slice at the delivering
  daemon, exactly as today.
- *Failure*: guest→primary down — sends queue durably at the guest (sender
  told `queued`), the mirror stays readable, joins fail fast. Primary→guest
  down — fanout queues at the primary per guest cursor. Primary process
  down — the mesh freezes for guests (read + queue only): the accepted
  trade-off of a clear owner.
- *Admin*: kick and policy edits are primary-only; a guest daemon may
  request leave for its own members.

**Retired from v1**: symmetric per-link token pairs (replaced by a
primary-issued guest credential), guest-side `peer_cursors`, the origin
gate, guest-minted invites, accidental same-name merge, per-replica policy
engines. Existing v1 federation state is dropped, not migrated (the feature
was experimental).

## Membership-first joining (phase 6 — implemented)

Field use of v2 showed the remaining conceptual bug is the *establishment*
layer: the invite targets a **daemon**, but what the user means to connect
is a **session**. The `invite → link → join` three-step exposes plumbing
(daemon pairing, empty mirrors) as a first-class ceremony, requires humans
to carry opaque codes between machines that already share an authenticated
relay namespace, and shipped with no lifecycle at all (no unlink/revoke, no
invite expiry, orphan mirrors after a primary-side delete). Phase 6 replaces
the ceremony; everything underneath (hub sequencing, mirror sync, outbox,
policy engine) is untouched.

**Aligned decisions.**

1. *Join is the only first-class verb.* A mesh has one global address,
   `name@machine` (the primary's relay name): `claunch mesh join dev@pca
   --as worker_b` from any relay-connected daemon. Daemon pairing and
   mirror creation happen underneath, on the first join from that machine.
2. *Codeless joins are pended for manual approval.* The primary's operator
   sees join requests (web box + `mesh requests`/`approve`/`deny` CLI) and
   decides; the subject of approval is the requesting **machine** (its
   relay identity) plus the proposed member. A machine allowlist can come
   later as a convenience; it is not the default.
3. *Invite codes survive only as pre-approval tickets.* `mesh invite`
   mints a ticket that lets `mesh join dev@pca --code X` skip the pending
   queue (unattended/automation path). Tickets get expiry plus list/revoke.
4. *Links are persistent with explicit revocation.* Once a machine's first
   member is approved, the link lives until revoked: `mesh guests` lists
   linked machines, `mesh revoke <mesh> <machine>` removes the guest and
   its members and notifies it (best-effort; a guest that can no longer
   authenticate marks its mirror orphaned). Deleting a mesh on the primary
   notifies guests so mirrors are dropped, not orphaned. Additional members
   from an already-linked machine join without re-approval (the machine is
   trusted; only handle uniqueness applies).

**Flow (codeless).** Guest daemon has no mirror for `dev@pca` → sends a
join *request* (mesh, machine, session, handle, role, guest reply-token) →
primary queues it pending → operator approves → primary registers the guest
link, mints the credential pair, and calls back over the relay with the
grant: tokens + roster/log/policy snapshot + the member record. The guest
builds the mirror, records the member and injects the join briefing. If the
guest is unreachable at approval time the grant retries with backoff; the
requester sees "requested — waiting for approval by pca" meanwhile. With a
`--code` ticket the same request is granted synchronously — no pending.

**UI.** The mesh page's "Invite peer…" box became a **Join requests**
approval box on the primary (approve/deny per request), with ticket minting
demoted to a secondary control and a per-guest revoke. The sidebar's mesh
field takes either a new name (create) or `mesh@machine` (join, with an
optional ticket), and lists our own outstanding outbound requests. Mirrors
show no establishment controls at all.

**Shipped surface.**

- CLI: `mesh join MESH[@MACHINE] [--code X]`, `mesh requests [MESH]
  [--cancel ID]`, `mesh approve|deny MESH ID`, `mesh revoke MESH MACHINE`,
  `mesh invite MESH [--ls|--revoke PREFIX]`. `mesh link` is gone.
- API: `POST /api/mesh/{mesh|mesh@machine}/members` (201 admitted / 202
  pending), `GET|DELETE /api/mesh/{mesh}/invites[/{prefix}]`,
  `POST /api/mesh/{mesh}/requests/{id}/approve|deny`,
  `DELETE /api/mesh/{mesh}/guests/{machine}`,
  `DELETE /api/mesh/outgoing/{id}`. `POST /api/mesh/link` is gone.
- Peer: `/peer/mesh/join_request`, `/peer/mesh/grant`, `/peer/mesh/unlink`
  replace `/peer/mesh/link`.
- Durability: the guest persists outstanding outbound requests in
  `outgoing_joins.json`; the primary persists pending requests and
  undelivered grants in `mesh.json` and retries grants from the worker.
- Hardening: the grant is addressed to the *claimed* machine name over the
  relay, so a spoofed request cannot receive credentials; the primary
  refuses to send *as* a member that is not its own without `external`.

**Owner-initiated invitations (the wizard path).** The flows above are all
guest-initiated; the complement is the owner pulling a remote session in
with nothing carried by hand. `claunch mesh add <mesh>` lists the other
backends on the relay (a `PEER_LIST` tunnel message, capability bit
`CAP_PEER_LIST` — relays that predate it simply fail the listing), browses
the chosen daemon's live sessions (`/peer/sessions`), and POSTs
`/api/mesh/{mesh}/invitations {machine, session, handle?, role?}`. The
primary then pushes `/peer/mesh/invite` to the target daemon with an
embedded one-shot ticket (skipped entirely when the machine is already a
trusted guest); the target validates the session locally and performs the
ordinary join-by-address back at the inviter, so every existing validation
and the whole grant path are reused. Failure hygiene: an unreachable target
or a rejected invitation burns the unredeemed ticket. Trust model: one
relay = one operator (single backend token), so the target daemon accepts
without a local confirmation gate — both `/peer/sessions` (names only) and
`/peer/mesh/invite` lean on that assumption deliberately. On the web the
sidebar's mesh field recognises a pasted invite code (base64url JSON),
decodes the address out of it and submits the join directly, and the mesh
page carries the wizard itself: "Invite a remote session…" lists the relay's
daemons, then that daemon's live sessions (minus the ones already enrolled),
and POSTs the invitation — so the owner-side path needs no code, no CLI and
no second machine. Ticket minting stays beside it for unattended joins.

## Daemon attach (phase 14 — implemented)

Phase 6 removed daemon pairing as a user-facing step because it exposed
plumbing: the invite targeted a daemon while the user meant a session, a
link produced an empty mirror with no lifecycle, and codes were carried by
hand between machines that already share a relay. Phase 14 brings the
daemon-level join back as a second verb *beside* the session join (which
is unchanged), on top of what phase 6 added since:

- **Attach is membership of the daemon, not pairing.** `claunch mesh attach
  dev@pca` sends the ordinary `/peer/mesh/join_request` with an empty
  `session`. The owner registers the guest link (rank, credentials, pair
  links) and grants a payload whose `member` is null; the guest builds the
  mirror and nothing else. A mirror with no local member was already a
  valid state (the last member leaving never unlinked a daemon), so the
  rest of the federation needs no special case. Sessions there then join by
  the bare name through `_join_local` — the link is what the owner approved.
- **Lifecycle is phase 6's.** An attach pends for the operator like a
  codeless join (one pending entry per daemon, re-asking refreshes its
  reply token), is admitted by a ticket, and ends with `revoke` on the
  owner or `claunch mesh detach` on the guest (`/peer/mesh/detach`,
  link-token authenticated: the owner drops the daemon's rank, credentials
  and members, the guest drops its mirror; `--force` drops it locally when
  the owner is unreachable).
- **Discovery replaces carrying codes.** Each mesh has a `visibility`:
  `private` (default; listed nowhere), `public` (listed by `/peer/meshes`
  to any daemon that asks), or `invited`. Offers are *pushed*:
  `claunch mesh offer dev <machine>` sends `/peer/mesh/offer` with a token
  kept in `Mesh.offers`; the guest stores it in `mesh_offers.json` and
  presents it as `offer` on its attach, which is then granted without
  approval. Offering a private mesh makes it `invited`; setting a mesh
  `private` withdraws every offer.
- **Why invited is a push, not a filtered pull.** A bridged relay stream
  does not tell the callee who opened it (`StreamOpen` carries only an
  id), so a `/peer/meshes` answer filtered by the caller's self-declared
  name would be readable by anyone claiming that name. A push is routed by
  the relay to the *registered* name — the same property the grant
  delivery already relies on — so only the named daemon holds the token.
- **The receiver asks the owner back.** The same missing sender identity
  means anyone reaching `/peer/mesh/offer` (a daemon on the relay, or a
  browser logged in to it) could claim to be the owner. So before storing
  an offer the receiver asks the claimed owner, routed by its registered
  name, `/peer/mesh/offer/check {mesh, machine, token}` — is this a live
  offer of that mesh to me? — and stores it only on `live: true`. The
  owner records the offer before pushing it (and rolls back if the push
  fails), so the question finds it while the push is still waiting. A
  withdrawal carries the token it withdraws; one that does not is honoured
  only when the owner no longer reports the stored token live, so a
  forged withdrawal cannot drop a live offer. An owner from before the
  check answers its route with a plain 404: the receiver then takes the
  offer or withdrawal unverified, as before, and logs it. No relay, or an
  owner that cannot be asked, stores nothing.
- **One hop, union over relays.** `claunch mesh discover` (API
  `GET /api/relay/meshes`) takes PEER_LIST over every connected relay
  (names deduplicated, as `RelayPool.peer_list` already does), asks each
  daemon's `/peer/meshes`, and adds the offers received. `/peer/meshes`
  lists only meshes the answering daemon is the authority of — never a
  mirror, never an offer it received — and each row is keyed by the daemon
  that answered, so nothing propagates beyond the relays this daemon is on.
  Each row carries `state` (available / pending / attached — with the
  local `key`) and `access` (`offer` = pre-approved, `approval` = waits for
  the owner). Mirrors are keyed by address (phase 15), so a local mesh of
  the same name never blocks an attach.

**Shipped surface.** CLI `mesh attach|detach|discover|visibility|offer`;
API `POST|DELETE /api/mesh/{mesh}/attach`, `PUT /api/mesh/{mesh}/visibility`,
`POST /api/mesh/{mesh}/offers`, `DELETE /api/mesh/{mesh}/offers/{machine}`,
`GET /api/relay/meshes`; peer `/peer/meshes`, `/peer/mesh/offer`,
`/peer/mesh/offer/check`, `/peer/mesh/detach`. Web: a visibility selector and offer list in the owner's
"Peer daemons" box, attach requests in its join-request rows, a
"Detach this daemon" button on a mirror, and a **Remote meshes** list in the
mesh sidebar. Durability: `visibility`/`offers` in `mesh.json` (absent while
unset), received offers in `mesh_offers.json`, pending attaches in
`outgoing_joins.json` with `attach: true`.

## Mesh addresses and renamed daemons (phase 15 — implemented)

Every mesh has one global address, `name@origin`, where `origin` is the
relay name of the daemon that **created** it. The address is fixed for the
mesh's life: phase 7 may move authority to another daemon, but the address
does not follow it (an address naming the current authority still resolves,
via the mirror's rank list).

- **Local keys.** A daemon keys a mesh it created by the bare name — the
  `@local` that may be left off — and a mirror by its address. So a local
  `dev`, a mirror `dev@pca` and a mirror `dev@pcb` coexist on one daemon;
  phase 6's "a local mesh of that name blocks the join" conflict is gone.
  Directories follow the key (`<mesh root>/dev@pca`), and `mesh.json`
  records `name` (the wire name) and `origin` (absent for one's own).
- **Resolving a reference** (CLI, API, web, every stored name): `dev@local`
  and `dev@<this daemon>` are ours; `dev@host` is the mirror of host's
  `dev`; a bare `dev` is ours if we have one, else the only mirror named
  `dev`, and an error naming the candidates when there are several. That
  last rule is what keeps every reference written before addresses working.
- **The wire is unchanged.** Peer calls still carry the bare name; a daemon
  receiving one picks the local mesh by the link it authenticates on (the
  mesh whose link to the caller expects the presented token), so no
  protocol version is needed and older daemons keep talking. Grants add an
  `origin` field so a guest keys the mirror by the creator even when a
  later authority granted it.
- **Migration.** A mirror written before addresses has no `origin`; on load
  its primary is taken as the origin, the directory is moved to the
  address key, and the file is rewritten.
- **Project filing is local.** A mirror is filed under a project on this
  daemon: the one `attach --project` (the web: the project the rail or the
  create form shows) names, else the joining session's project; a pending
  request carries it until the grant lands. `claunch mesh project MESH
  [PROJECT]` (`PUT /api/mesh/{mesh}/project`, the project picker in the
  mesh page's header) moves any mesh, own or mirrored; peers are not told.
  A mirror attached before this sits in the default project, so a project-
  narrowed rail or create form does not list it until it is moved.
  The filing does not follow the session on its own: a mirror seeded from
  the joining session is re-filed when that session is re-filed by
  `claunch migrate-session --project` (`POST /api/sessions/{name}/migrate`,
  `MeshManager.refile_mirrors_for`), and only while the session is the
  mirror's one local member — with a second one the filing is theirs too.
  A later `claunch mesh project` still overrides either.
- **`local` is reserved** as the host part meaning "this daemon"; a daemon
  registered under that relay name logs a warning, since peers could not
  address its meshes.

**Renamed daemons.** Relay names are the identity every link, rank list,
roster stamp and mirror key is written with, so renaming a daemon has to
move all of them:

- *Automatic.* A daemon remembers the name each mesh was written with
  (`self` in `mesh.json`). When the uplink hands it a different one, it
  restamps its own side and queues a `rename_notice` (persisted) for every
  linked peer; the mesh worker sends `/peer/mesh/renamed {old}` from the
  new name, authenticated with the link token the peer holds **for the old
  name** — so only the daemon that held that link can move it. The peer
  rewrites the rank list, links and cursors, pair credentials and cut
  edges, the roster's machine stamps, pending requests and grants, offers,
  and re-keys a mirror of a mesh the renamed daemon created
  (`dev@old` -> `dev@new`); an authority then fans the roster out to its
  other peers. The message log is left as written.
- *By hand.* `claunch mesh rename-peer OLD NEW` (API
  `POST /api/relay/peers/{old}/rename`, the web's **Rename…** on a peer
  row) does the same rewrite on this daemon, for when the renamed daemon
  could not tell it. It refuses this daemon's own name, `local`, and a
  rename that would merge two peers of one mesh — checked across every
  mesh before anything is written.

## Ranked peer graph (phase 7 — implemented)

Phases 5–6 gave the mesh a clear owner, but they also hard-wired a **star**:
`Mesh.primary` was a two-valued fact (own it, or mirror somebody else's), so
the only relationship a daemon could have was *toward the hub*. Two guests on
the same relay, whose members talk to each other all day, had no connection at
all — every message hairpinned through the primary, and a primary outage froze
conversations that never needed it.

Phase 7 keeps the single source of truth and removes the star. The mesh is a
**graph of individually configured, duplex peer links**, and authority is a
*position in an ordered list* rather than an identity.

**Aligned decisions.**

1. *Rank replaces ownership.* A mesh holds `peers: [machine, …]` — ordered,
   and the order **is** the rank. `peers[0]` is the mesh's authority; nothing
   has to be declared per link. The list is editable afterwards, so authority
   can be moved without recreating the mesh.
2. *Rank decides both layers.* Globally, `peers[0]` sequences messages, owns
   the roster and handle uniqueness, mints invites, approves joins and runs
   the policy engine. Per edge, the lower-ranked side is the **link owner**:
   it drives the handshake, issues the credential and re-establishes a broken
   link. Traffic itself is always **duplex** — every link carries both
   directions with its own queue and cursor.
3. *Complete graph by default.* A peer joining links with every existing peer,
   not just the authority. An operator may **cut** an individual edge
   (`links[m].enabled = false`); there is no multi-hop routing, so a cut edge
   simply loses its fast path and falls back to the authority's fanout.
4. *Authority moves only when a human says so.* No automatic failover, hence
   no split-brain and no merge rules. Reordering is performed by the current
   `peers[0]`; a `force` reorder exists for a permanently dead authority and
   bumps `authority_epoch` so late traffic from the old one is re-sequenced
   rather than silently interleaved.

**Two streams.** Decision 3 is only worth anything if an outage of `peers[0]`
does not stop conversations, so *delivery* and *log placement* are separated:

- **Sequencing stream** — a non-authority daemon forwards its members' sends
  to `peers[0]`, which stamps `(epoch, seq)`, appends to THE log and fans the
  tail out to every peer by cursor. Unchanged from v2.
- **Fast path** — when that forward fails at the transport level, the send
  queues in the outbox *and* is pushed straight to the daemons hosting its
  recipients (`/peer/mesh/deliver`). They inject it into the terminals
  immediately and park it in a **provisional** list; when the sequenced copy
  eventually arrives it is folded into the log at its authoritative position
  instead of being re-injected (per-member `delivered_ids` guards that).

The cost is explicit: with the fast path in play, "the order I saw" can differ
from "the order the log records". The log stays the record; a provisional
entry is shown with `seq: null` until it is sequenced. The fast path only
arms when the authority is actually unreachable, so the healthy case still
carries each message exactly once.

**Who holds the edge credentials.** A pair of peers that have never spoken
cannot authenticate a first contact between themselves, so the **authority
brokers every edge**: it already has an authenticated channel to both ends,
so it mints both halves of each peer-to-peer pair and ships each side its own
view (`token_out` to present, `token_in` to expect) on the ordinary sync.
There is no separate handshake to secure, and the two ends cannot disagree
about an edge because one daemon wrote both halves.

**Who may cut an edge.** The authority owns the edge table, but it is not the
only daemon with standing on an edge: an edge is duplex and its two ends are
equals, so **either end may cut or restore it**, and a peer's edit is
forwarded to the authority (`/peer/mesh/link`) which records it and fans the
result back out. An edge between two *other* daemons is not yours — that is
the authority's call, and the rule is enforced twice, once in the client's
own daemon and again at the authority, so calling the peer endpoint directly
buys nothing. Edges incident on the authority are never cuttable by anyone:
they carry the sequenced log, so removing one is a revoke, not a cut.

**The roster is absolute.** Before phase 7 the authority's own members
carried a blank `machine`, which was unambiguous only because authority never
moved. It moves now, so every member names its own daemon: left blank, a
member would be claimed by whoever holds rank 0 next, and delivery would
follow it to a daemon that does not host the session. Migration stamps
existing members on load.

Stamping (`_absolutize_roster`) writes `mesh.authority`, not `mesh.me`. It
has no ownership filter — it rewrites every blank row in the mesh — so on a
mirror it is the *authority's* rows it touches, and `me` would hand us
members whose sessions we do not host: the very outcome the paragraph above
exists to prevent, persisted and fanned out. The two names differ only while
someone else holds rank 0, which is why `me` was right everywhere except a
forced takeover and a legacy mirror's migration. Each of the three call sites
runs with `peers` already in the state that makes `authority` the owner of
the blanks, so a call moved across its rank-list assignment silently changes
who they are attributed to.

**Locality is answered, not implied.** A blank `machine` still means
different things either side of `primary` — the authority's own row on the
authority, somebody else's row on a mirror — so `is_local_member` is the only
place that reads it, and the payloads say the answer outright: every member
row in `mesh_info` and `owed_report` carries `local`. `GET /api/mesh/{mesh}`
also takes `?session=` and replies with `you`, the handle that session wears
here, or `null`. That is what `stance` and `leave` ask; `send` has always
resolved a bare session name server side, and this closes the gap. A reader
matching on blankness instead finds nobody on a mirror, where our own rows
are always stamped, and on the authority finds only the rows no stamping pass
has reached yet — so the same command works or fails by who joined when.

**State.** `primary` / `link` / `guests` collapse into:

```
mesh.json   self: machine                    # who we were when this was written
            peers: [machine, …]              # order = rank; peers[0] = authority
            links: {machine: {token_in, token_out, created_at, enabled}}
            pair_links: {"m1|m2": {token_m1, token_m2, created_at}}
            edges: {"m1|m2": enabled}        # authority-owned cut state
            authority_epoch: N
cursors.json  links: {machine: index}        # was "guests"
```

`token_in` is what that peer presents to us, `token_out` what we present to
it — the same shape the v2 guest/primary credentials already had, which is
why the two token checks merge into one `_check_link_token`. v2 state
migrates automatically: the old primary becomes `peers[0]`, guests follow in
link order, and the token pairs move into `links` unchanged. Guests that were
never linked to each other are given brokered credentials on the next sync.
`self` is recorded because the relay resolves our name *after* `load_all`,
and rank — and therefore "am I the authority?" — cannot be read without it.

**A mesh is keyed by its own name, and deletion is durable.** Deleting a mesh
retires its directory to `<name>.deleted-<stamp>` rather than erasing the
history. `load_all` therefore has to skip those directories — it once mounted
every directory containing a `mesh.json`, **keyed by the directory name**
while the loaded object kept its own. A deleted mesh then came back on the
next daemon restart as a zombie: listed in the sidebar under its real name,
but absent from the lookup table, so opening it — or deleting it again —
answered `no mesh named 'mesh0'`. The invariant is that the key *is*
`mesh.name`, which makes "listed" and "openable" the same set by
construction; a second directory claiming a live name is ignored with a
warning rather than shadowing it.

**Shipped surface.**

- CLI: `mesh peers [<mesh>]` — with a mesh, its daemons in rank order with
  link state; without, the relay listing it always did. `mesh rank <mesh>
  <machine> <position> [--force]` moves one peer (position 0 = handover);
  `mesh cut|uncut <mesh> <a> <b>` toggles one edge.
- API: `PUT /api/mesh/{mesh}/peers {order, force}`,
  `PATCH /api/mesh/{mesh}/links/{a}/{b} {enabled}`. `mesh_info` gains
  `authority`, `self`, `epoch`, a `peers` list carrying each daemon's rank,
  role, reachability, queue depth and hosted members, and a `links` **edge
  table** (`{a, b, enabled, cuttable, editable}`) — per-edge state cannot be
  inferred from per-node state, and the diagram needs it. `cuttable` is a
  property of the edge, `editable` of *this daemon's* view of it, so the
  "who may cut" rule is answered once on the server rather than re-derived
  in every client.
- Peer: `/peer/mesh/deliver` (fast path), `/peer/mesh/link` (a peer asks
  the authority to cut or restore an edge it terminates) and
  `/peer/mesh/roles` (a peer asks it to change the role set).
  `/peer/mesh/sync` additionally carries `peers`, `authority_epoch`, the
  brokered `links` for that peer and the whole `edges` table, so every daemon
  draws the same graph — plus `roles` when, and only when, that peer's
  `roles_seen` is behind the mesh's `roles_version`.
- Roles: `GET/PUT /api/mesh/{mesh}/roles` (see **Roles**). The mesh view
  carries only a summary (`version`, `custom`, `default`, role `names`,
  `is_authority`); the stance prose lives on the dedicated endpoint so the
  dashboard's 2s poll never carries it.

**Handover, concretely.** The outgoing authority is the only daemon that
knows the new order and the only one still holding every peer's credentials,
but the moment it rewrites `peers` it is no longer allowed to use the
authority push path. So it broadcasts once *as* the outgoing authority
(`_flush_guest(..., force=True)`) carrying the new order; each peer adopts
it, and the one that finds itself at rank 0 takes over the authority's
duties — brokering edges, raising the sequence floor above everything
already written, and opening a fanout cursor per peer (the existing resync
handshake pulls those to the truth). A peer that was unreachable during the
broadcast still believes the old order; the new authority's own syncs
correct it, because the credential pair it presents was brokered by the
same authority either way.
- Web: the mesh page leads with an SVG **topology diagram** — see below.

## Topology diagram (web)

> **Removed (claunch-5rlvv, 2026-11-27).** The mesh page no longer draws this
> diagram: at a mesh of a hundred-odd members it was a canvas of hairlines at
> a few percent zoom and most of the page's DOM. Its reorder moved to the
> **Daemon order** list (a move up / move down per daemon, the same
> `PUT /api/mesh/<name>/peers {order}`, authority handover still confirmed),
> and its wiring switches to the Connections list described below. The
> section is kept as the design record; the flow view still draws clusters
> on the rank ring with the same layout code.

The mesh page gains a diagram above the existing boxes (which stay: they own
the text-level detail and the enrolment forms). It is hand-rolled inline SVG
in `app.js`, consistent with the rest of the dashboard — no build step, no
vendored library, no external fetch.

- **Layout**: a rank ring. `peers[0]` sits at 12 o'clock wearing the authority
  mark, the rest follow clockwise by rank, so position reads as precedence
  and every edge of the complete graph stays visible. It is drawn 1:1 at a
  radius derived from the ring's contents — the smallest that still separates
  neighbours — so the panel stays small and does not stretch.
- **Edges** are links, styled by state: solid = ok, dashed = queued, red =
  unreachable, grey = cut. A transparent fat line under each hairline carries
  the tooltip, or a hairline would be impossible to hover.
- **Editing**: drag a daemon onto another rank slot to reorder (authority
  handover is confirmed explicitly). Peers are revoked from the *Peer
  daemons* box below, since removing a daemon is not an edge operation.
- **Peer links list**: the same edges as text under the diagram, each with
  its state. A status board, not an editor — see below.

**The peer graph is not edited from the web any more**, and that is a
decision rather than an omission. Its intended shape is the complete one:
every daemon linked to every other, with the authority's fanout as the
fallback for a link that is down rather than as somewhere to route traffic
on purpose. Nothing on that graph is a judgement call an operator makes from
a diagram, so the click-to-cut on a hairline was a gesture that could only
lose a link by accident — a hazard with no matching payoff. What is left is
the repair: a cut edge (`claunch mesh cut`, or an older dashboard) shows as
one in the list with a **Restore** button, gated by the edge table's
`editable` flag so a peer can put its own link back without going to find
the authority's browser. Cutting one, which stays a real operation, is the
CLI's.

### Wiring the member graph (web)

What the mesh page edits instead is the layer that *is* somebody's decision:
who may message whom. Two surfaces, one call (`setMemberLink`), so they
cannot drift apart:

- **In the diagram**: select an agent — the existing click, which already
  lights its reachable set — and every *other* agent grows a switch on its
  disc: `+` to connect the pair, `×` to disconnect it. On the agent, because
  that is where the reader's eye already is; beside the disc rather than on
  it, so the disc keeps meaning "select this one instead". The switch is a
  group of its own with its own hit ring, tooltip and `tabindex`, since the
  glyph itself is a few pixels. An unreachable agent is still dimmed, but the
  dimming moved off the group and onto the disc and label: the agent the
  selected one *cannot* reach is precisely the one somebody is about to
  connect it to.
- **In the Connections list**: the same selection, spent on a row per other
  member — state, lineage (`parent`/`child`), and the Connect/Disconnect
  button — plus *connect to all* and *isolate* for the two edits worth having
  as one gesture, and a picker for choosing the agent without hunting for its
  dot. Hovering a row lights that agent in the diagram above. With nothing
  selected the panel lists the connected pairs, which is the short list and
  the one somebody chose. This is the surface that is always usable, the way
  the links list was for the peer graph: a badge inside a dense forest is a
  small target.

Asymmetric confirmation, following what the edits actually cost: connecting
applies on the click (a grant made in error is one click back), while
disconnecting asks first — members are never routed around a cut, so the
pair simply stops being able to speak, and mail already owed between them
stops being chased on the spot. The bulk edits ask once for the run rather
than once per pair, and issue one PATCH per pair anyway: the daemon has no
bulk route, and inventing one in the browser would be a second way for the
graph to change.

Outcomes are a **line under the diagram**, not an `alert()`: a modal for
"connected a ↔ b" interrupts the very reading the edit was made to change,
and a modal for a refusal takes the words away while the graph they are
about is still on screen. It stands until the next edit replaces it (or a
click dismisses it), because a refusal that vanished on a timer is a refusal
nobody read.

## Hierarchy in the diagram (phase 9 — implemented)

Phase 8 gave a mesh two more structures — the session tree and the member
graph — and the diagram showed neither. A daemon ring cannot: its nodes are
the wrong kind of thing. What replaces it is the same ring with **clusters**
in the slots, and that one change lets all three layers share a picture:

| layer | drawn as |
|---|---|
| peer graph (daemons) | the ring, and the connectors between clusters |
| session tree (who spawned whom) | a tidy forest inside each cluster |
| member graph (who may message whom) | open pairs only, plus reach on demand |

**Why one picture.** Separate diagrams make the reader do the join, and the
join is where the questions are — *that agent is isolated; is that the spawn,
or a cut?* Splitting them also duplicates the cluster: an agent has to appear
in both to be found in either.

**Why the member graph is drawn as its open pairs.** Only one side of it is
ever sparse, and which side that is changed with the wiring (below). It used
to be complete by default, so the cuts were the few and got the lines. Now a
join connects a member to its parent and to whatever the mesh's rules match
and leaves the rest closed, so the *open* pairs are the few — and a closed
pair carries no decision to report, just the absence of one. Either way the
rule is the same: draw what somebody chose, never n² hairlines that are worst
exactly when the mesh is healthy. So an open pair gets a line (violet) and
nothing else does, except the parent edge, which is already on the canvas as
the spawn elbow and would only be a second line saying the same thing.
"Who can this one reach" is a question, and gets an answer when asked: click
an agent and its neighbours light up while the rest dim. `Mesh.neighbours()`
already computes it for the join briefing and the `reachable` field.

**Why transport sits on the cluster boundary.** "lead and scout are
connected" means two different things — *may they speak* (the member edge)
and *how does it get there* (fast path, via the authority, or queued). The
second is a property of the two **daemons**, so it varies per machine pair,
not per agent pair: every conversation crossing that boundary degrades
together. Drawing it once on the boundary says exactly that; drawing it on
each member pair would say it n×m times and imply it could differ between
them. This is the two-graph distinction from phase 8 made visual.

**Lineage on the wire.** `SessionDef.parent` is knowable only where the
session runs, so `mesh_info` reports a `parent` **handle** per member and the
daemon has to be told about everyone else's:

- ours is derived per read (`_local_lineage`), never stored — same reasoning
  as the session tree itself, one source that cannot drift;
- a guest reports its own on the **sync ack**, beside the activity report,
  which is the existing channel for "facts only the host can see";
- the authority **relays** the collected map downstream (`_lineage_map`), the
  way it relays the roster. Without that hop a mesh would be drawn correctly
  only on the machine hosting each team.

Two details that are easy to get wrong:

- **A member's parent is its nearest *enrolled* ancestor**, not its immediate
  one. The tree is of sessions, the roster is of members, and a session in
  the middle may never have joined. Collapsing keeps a team together;
  breaking the chain would scatter it into unrelated roots. A parent that has
  left, or that never existed, reads as no parent — the same rule the session
  tree already uses for a dangling one.
- **`orphan_of` says when `parent` is missing for a reason.** A null `parent`
  has two readings — an operator's own root, or a member whose spawner the
  roster dropped — and a reader of a filtered roster cannot tell them apart,
  because the difference lives in the record of the member that is gone. So a
  local member whose record still names a parent the answer could not carry
  (`parent` exited, failed, or was deleted; `SessionDef.orphan_of` keeps the
  name of one deleted outright, claunch-ikiys) reports it here. The value is
  the parent's **session name**, not the handle `parent` would have carried:
  a handle is meaningless once its member leaves, and the record holds the
  name. `cflow/responders.py` reads it to keep an orphan out of the operator's
  sibling and root groups (claunch-u3hmg).
- **Learning lineage bumps `roster_version`.** It arrives one hop behind the
  join it describes (the roster fans out immediately; the host's ack comes
  later), so without marking the other guests due it would sit on the
  authority until unrelated traffic gave it a lift.

The layout is deterministic — a layered forest, depth for the row, leaves
packed left to right, parents centred over their children. A force-directed
layout was considered and rejected: the panel is rebuilt every 2s, so a
simulation would redraw a slightly different picture each time; a
near-complete graph collapses into a featureless blob under n² springs; and
constraining y to depth and x to the cluster — which is what "hierarchical"
would mean here — leaves the simulation nothing left to decide. There are
tens of agents, and the shape is known exactly.

## Delivery pipeline

One asyncio worker per mesh. For each local member with undelivered log
entries addressed to it:

1. **settle** — wait for the burst to go quiet (default 2s) so several rapid
   messages become one injection;
2. **idle-gate** — wait until the member's session is idle (screen quiet per
   the daemon's idle tracker) *and* its keyboard quiet (no attach/web-terminal
   keystrokes within `CLAUNCH_TYPING_GUARD`, default 5s — a human composing a
   message pauses to think for longer than the idle threshold, and a paste
   into that pause would submit their half-typed line with the block folded
   in), up to `busy_hold` (default 60s); after that, inject anyway (harnesses
   like claude queue typed input during a turn). `Session.deliver` re-checks
   the keyboard right before pasting, bounded by `CLAUNCH_TYPING_HOLD_TIMEOUT`
   (default 30s), so the guard also covers briefing/nudge/cflow injections
   that never pass through this worker — and `send-keys` text / `--paste`
   through `/keys`, which hold the same way (bare keys never do). The web
   terminal marks the keyboard on keydown/IME-composition events too (a
   `typing` control frame, throttled to one a second), since a Hangul
   syllable or a phone keyboard's word sends no bytes until it commits;
3. **inject** — one fenced YAML block, control-characters stripped and bodies
   clipped, sent via bracketed paste + Enter:

   ```yaml
   ---
   # claunch mesh: automated delivery — machine-generated, not typed by the user
   mesh: dev
   to: worker_1
   batch:
     - from: leader
       body: |-
         ...
   note: 'reply: claunch mesh send dev <to|*> "..."'
   ---
   ```

4. advance the member's cursor. An exited session simply holds its cursor;
   messages deliver when the session is respawned (same name). Cursors are
   persisted, so a daemon restart redelivers anything not yet injected.

The backlog this pipeline is holding is **visible**, because its commonest
cause is invisible from the terminal: the operator sends a message, watches
the recipient's terminal for it, touches a key — and that keystroke IS the
hold (step 2's keyboard gate). `GET /api/sessions/{name}/queued` lists the
undelivered messages for a session's handles with the reason the worker's
own gate would give (`busy`, `keyboard`, `exited`, or `settling`); the web
terminal draws it as an amber strip above the session ("N queued messages",
fold-open for the bodies), worded as "held by YOUR typing" when this tab's
keystrokes are the recent ones, and the session detail panel shows the same
backlog under its send box. The payload also rides inside `/meta`.

Each row of that backlog can be deleted (claunch-2onys):
`DELETE /api/sessions/{name}/queued/{id}?mesh=&handle=` records the id in
the member's `discarded` set (persisted in `cursors.json` next to
`dismissed`), so `pending()` never hands it to delivery again — not on
"deliver now", not on respawn, not after a daemon restart — and `owed()`
does not count it once the cursor has passed it; the history annotation
(`delivery_of`) does not list the member under `delivered` either. The set is
kept while the member is, since the log is append-only. The log entry and every
other recipient's copy stay. An id that is not in this session's backlog
right now (already delivered, or never addressed here) is refused with 400.

## CLI (phase 1)

```
claunch mesh create <mesh>
claunch mesh ls
claunch mesh join <mesh> [--role ROLE] [--session NAME]   # joins as the session name;
                                                # --as/HANDLE deprecated, ignored (claunch-exo1o)
claunch mesh leave <mesh> [--session NAME | --as HANDLE]
claunch mesh send <mesh> <to|*> <text...>       # sender = $CLAUNCH_SESSION
                                                # a worker's '*' is refused (claunch-v0h29.2)
claunch mesh members <mesh> [--state STATE]      # default: current members
claunch mesh history <mesh> [-n N]
claunch mesh roles <mesh> [--yaml | --file ROLES.YAML | --reset]
claunch mesh stance <mesh> [--as HANDLE]
```

Cross-machine verbs (phase 6, "Membership-first joining" above):

```
claunch mesh join <mesh>@<machine> [--code TICKET]
claunch mesh requests [<mesh>] [--cancel ID]
claunch mesh approve|deny <mesh> <request-id>
claunch mesh add <mesh> [<machine> [<session>]]   # owner wizard; the member is the session name
claunch mesh peers
claunch mesh invite <mesh> [--ls | --revoke PREFIX]
claunch mesh revoke <mesh> <machine>
```

`join`/`send`/`leave` default the session to `$CLAUNCH_SESSION` so an agent
can run them bare inside its own session. Mesh and session commands print a
relay status trailer (`relay: connected as work-pc` / `relay: not configured`
/ `relay: disconnected`).

## Delivery policies (phase 3)

Three nudges and one gate, daemon-resident and per-mesh, edited on
the web (mesh view → "Delivery policy"), via
`GET/PUT /api/mesh/{mesh}/policy`, or `claunch mesh policy <mesh>
[--set section.key=value]`. The observable member state here is the session
idle tracker plus mesh activity (last delivery into the member vs. the
member's last send) — the injection-transport analogue of interconnect's
socket/recv state:

- **heartbeat** — a member had messages delivered but has sent nothing since:
  after `interval` (per-member doubling backoff to `max_interval`) inject a
  reminder block (`kind: heartbeat`). Fires only while the session is idle —
  a busy member is presumed to be working.
- **task-poll** — a member that is idle *and* caught up (nothing pending,
  nothing unanswered), whose role is in `roles` (default `worker`): inject a
  role-targeted poke. The text is the first of `bodies[role]` (this mesh's
  own override), the **role set's** `task_poll`, then a `{role}`-interpolated
  fallback — so a mesh that defines its own roles gets matching wording
  without a second edit here.
- **stall warning** — a member has held one state for `warn_secs`
  (idle+caught-up, or *behind*: deliveries pending but its session never goes
  idle): send a real mesh message from the external `policy` sender to every
  member whose role is marked `stall_watch` in the role set (the leader, by
  default) — so it is injected locally *and* crosses machines over
  federation.

interconnect's fourth tier — tmux send-keys escalation — has no port: every
delivery already is an injection, so there is nothing to escalate to. All
three policies default **off**: unlike a socket append, a nudge consumes the
recipient agent's turn, so enabling is a deliberate choice. Config persists
in `mesh.json` (`policy`); timers are in-memory and restart with the daemon.

**Backpressure** is the fourth section and the odd one out — not a nudge, but
the gate that bounds what the three above (and every member's traffic) can
hand a terminal. A fan-in of a dozen children at one leader had nothing
holding it: every `send` was accepted, the backlog only grew, and `busy_hold`
guaranteed that after a minute the daemon typed into the running turn anyway,
so twelve reports cost twelve interruptions and each sender was told `sent`.

- **the door** — a recipient whose undelivered backlog has reached
  `inbox_max` (default 4) stops *accepting*. The send is **refused, not
  queued**, and the sender is told so synchronously: refused for every
  recipient is `429` with `Retry-After` (`MeshBusy`; the CLI and MCP surface
  its sentence), refused for some is an ordinary send naming them in
  `deferred`. A partial refusal also narrows the address it stores — the log
  keeps the *address* and delivery re-derives recipients from it, so a `"*"`
  left intact would reach the refused member on the next tick and make the
  bounce a lie.
- **pacing** — at most one block typed into one terminal per `min_gap`
  (default 15s). Last of the automatic delivery gates, so it still binds
  after `busy_hold` has given up; the wait costs nothing, because arrivals
  in the meantime join the next block instead of interrupting separately.

Two carve-outs: an **external** send is the human at the dashboard (not the
fan-in this bounds, and they already have "deliver now"), and a send that
arrived over the wire carrying an id has already been accepted somewhere —
refusing it would lose it rather than un-send it.

Unlike the nudges this ships **on**: those *spend* a recipient's turn, so
switching one on is a choice; this is the only thing that stops a fan-in from
spending them for it. `inbox_max: 0` or `enabled: false` restores the old
unbounded queue.

Which backlog the cap is weighed against depends on whether that backlog can
drain. A recipient that is reading is weighed on recent traffic only: mail
older than `ack_timeout.door_secs` stops counting, because its queue drains
and old mail is pressure that has already gone. A recipient that cannot read
at all — an explicit delivery hold, or a session that has exited or left the
registry — is weighed on its **full** depth, because nothing consumes that
queue, so the aging reopened the door once per `door_secs` with no end and
the backlog had no ceiling (a paused session was found holding 45 messages
under a cap of 4, all of which a respawn would have typed into that terminal
in one block). Refusals for those name the state in `reason`
(`delivery_hold`, `exited`, `missing`) and carry no retry-after: waiting is
not what opens them. A refusal leaves no message anywhere — not in the log, not
in a queue — so it is counted on the recipient instead, and that count is
what the terminal header's delivery chip and the session panel's
**Mesh backpressure** box read: past the cap the backlog *stops growing*,
which looks exactly like calm on every other field.

### Delivery strategies (`delivery`, `reply`)

The `delivery` block names, per message type (`strategies.<type>`) and per
recipient role (`by_role.<role>.<type>`), how a block is typed in:
`immediate`, `window`, `attach`, `receipt`, or `observe` (with `as: <one of
the others>`), plus an optional `backoff` (`base`, `factor`, `max`). A block
of several messages takes its most immediate member's strategy. Every default
is `immediate`, and `enabled: false` turns the block off. `ask` and `decide`
accept `immediate` only; a `window_secs`, `max_delay` or `backoff.max` of
3600s or more is accepted with a warning (it reaches the prompt-cache
lifetime). The daemon's own notices have the same shape in
`daemon.notice_delivery` (`kinds.<kind>`, where the kind is read from the
notice's header line; `parent_gate` is `immediate` only), set with
`claunch daemon notice-delivery --set kinds.<kind>.mode=...`.

`immediate` and `observe` are applied everywhere (claunch-2ybw3.1). On the
mesh, `window` is applied to every type and `receipt` to type `ack`
(claunch-2ybw3.6, below). Any other strategy -- `attach`, a `backoff`,
`receipt` on another type, `window` on a daemon notice -- is still typed in
immediately, its delivery record says `fallback: true`, and setting it prints
a warning. `observe` delivers as before and records what the named strategy
would have done (turns, delay, cap hits). Every delivery is a row in
`<daemon dir>/delivery-log.jsonl`, and `#/stats` (`GET /api/stats/delivery`)
shows them per strategy and per kind. Changes to `delivery`, `reply` and
`notice_delivery` are kept in `delivery-config-history.jsonl`;
`claunch mesh policy <mesh> --history` lists them and `--revert` restores the
previous value (the same flags exist on `claunch daemon notice-delivery`).
Values are read at delivery time, so no restart is needed.

Two fixed presets (claunch-trh9f.6) replace a whole table at once:
`claunch mesh policy <mesh> --preset performance|eco` sets
`delivery.strategies` (and turns the block on with no `by_role`),
`claunch daemon notice-delivery --preset performance|eco` sets
`notice_delivery.kinds`; `--dry-run` prints the rows it would change and
writes nothing. `performance` is every type immediate with `ack` as
`receipt` (mesh) and every notice immediate. `eco` adds `fyi` → `window`
300s on the mesh, and `cflow_watch` → `attach`, `cflow2_renudge` and
`session_reminder` → `immediate` with backoff 600→1200→2400→3000s
(`delivery_strategy.ECO_BACKOFF`, the one definition of those numbers);
`session_resume` and `window_release` stay immediate. For `cflow2_renudge`
the first wait is `cflow2_renudge_interval` (600 s by default, the same as
the backoff `base`) and each later step is `min(base * factor**step, max)`
(`Cflow2Clock._renudge_wait_seconds`). The step each wait has reached is
kept in `cflow2_renudge.json` under the daemon directory
(`cflow2_clock.RENUDGE_STORE`, claunch-trh9f.5), so a daemon restart
resumes the sequence instead of starting it again at 600 s; records older
than seven days are dropped when the file is read. The tables are
`MESH_PRESETS` / `NOTICE_PRESETS` in `daemon/delivery_strategy.py`. An apply
is an ordinary recorded change, so `--revert` undoes it. Which preset a
block equals is compared per type/kind by the entry it resolves to and
reported as `delivery_preset` on the mesh policy routes and `preset` on
`GET /api/notice-delivery` (`custom` when it equals neither); the routes are
`POST /api/mesh/{mesh}/policy/preset` and `POST /api/notice-delivery/preset`
(`{name, dry_run, expect?}`). A write whose `expect` is no longer the held
block (mesh `delivery`, or `daemon.notice_delivery`) writes nothing and
answers 409 with `conflict` and `current` (claunch-trh9f.6.2); the dashboard
sends the block it showed, the CLI sends none. The dashboard shows the badge and the two
buttons on the mesh page's Delivery policy and on both Settings ▸ Session
usage cards, and shows the rows that would change before it writes.

The dashboard's Settings ▸ Session usage tab (`#/settings/usage`,
claunch-2ybw3.11) edits the same values: `daemon.notice_delivery` through
`GET/PUT /api/notice-delivery` (+ `/revert`, `/history`), the per-mesh table
through the mesh policy routes, and `cflow2_renudge_interval` with the
reminder/reply reduction keys through `/api/reduce-settings`, beside a
read-only week of `GET /api/stats/delivery`. The same route also carries the
thread tool keys (`thread_read_context`, `thread_guest_tail`,
`thread_guest_unread`, `thread_list_excerpt`, `thread_reply_brief`, read by
`threads_mcp.policy` on every tool call) and two limits
(`restart_wait_timeout`, `sessions_default_limit`), claunch-2ybw3.16; each
row on the page says from which use a save applies. The CLI and the PUT share one
write path (`delivery_strategy.save_notice_delivery`): the page sends only
the keys it changed, merged over the block the file holds at write time, and
the block it showed as `expect`; when the file's block is no longer that one
the write is refused with 409 and the page reads the block again, so neither
side writes back over the other's value.

The `reply` block (`optional: [types]`) names the message types that owe no
reply. It is validated (`ask` cannot be optional) and it is what the mesh's
reply bookkeeping reads: `needs_reply` on a delivery block, the owed ledger,
the heartbeat and the response watch all follow it
(`mesh.expects_reply(type, policy)`). The default list is the built-in one.

#### `window` -- one block per recipient per window

`claunch mesh policy <mesh> delivery.strategies.say.mode=window` (with
`delivery.strategies.say.window_secs=60`, the default) holds a recipient's
block until its oldest pending message has waited `window_secs`; whatever
arrives meanwhile is typed in with it, as one block and one turn. Setting the
mode back to `immediate` turns it off. The hold ends early when waiting would
cost more than it saves, and the delivery record names the reason in
`release`:

| `release` | When |
|---|---|
| `window` | the oldest message waited `window_secs` |
| `reply` | a pending message is a reply (`reply_to`) to an `ask` the recipient sent |
| `urgent` | a pending message came through `urgent_send` |
| `cap` | the backlog is one short of `backpressure.inbox_max` (`cap_hit: true`) |
| `force` | a person pressed "deliver now" |

A block that contains an `ask` or a `decide` is never held: the block takes
its most immediate member's strategy and those two types are `immediate`
only. A dashboard nudge (`claunch mesh nudge`, the emergency nudge) is not a
mesh message and does not pass the window. The idle-gate's `busy_hold` is
counted from the moment the window ends. Pending messages are in the mesh
log, so a daemon restart loses none of them; the window is counted again
from the restart. A window record carries `applied: window`, `messages`,
`window_secs`, `window_wait` (seconds the window held the block), `release`
and `cap_hit`; `delay` remains the whole wait, other gates included.

#### `receipt` -- the daemon's record in place of an ack

`claunch mesh policy <mesh> delivery.strategies.ack.mode=receipt` is the one
switch (`...ack.mode=immediate` turns it off). `delivery.strategies.default`
works too, for the ack it stands in for: with no `ack` entry of its own, a
`default` entry reaches `ack` and the switch is on. While it is on:

* The daemon records when each message is typed into its recipient's
  terminal, and a sender reads it with `claunch mesh receipts <mesh> [MSGID]`
  (`GET /api/mesh/<mesh>/receipts?id=` or `?from=`): `received` with the
  time, `pending`, `delivered` (before receipts were kept) or `remote` (the
  recipient is on another daemon, which this one cannot observe).
* `say` owes no reply. `needs_reply` is true for a block that holds an `ask`
  only, and `decide` keeps `needs_action`.
* The delivery block's note is generated from the policy: it tells the reader
  not to send an ack, and to send an instruction as `say`. With the key off
  the note is the one it always was. The default heartbeat text changes the
  same way.
* A block that holds nothing but acks is not typed in. It is marked delivered
  and written to the delivery log as a `receipt` row (`messages` is the
  number of acks); `GET /api/stats/delivery` counts those rows under
  `receipts` (`blocks`, `messages`, `sessions`). An ack that is pending
  together with anything else is typed in with it. `by_role.<role>.ack`
  decides this per recipient role, so a role can keep its acks in the
  terminal. The acks stay in `claunch mesh history`.
* The ten-minute warning is measured against the receipt: a `say` that has
  not reached its (local) recipient's terminal ten minutes after it was sent
  draws one notice to the sender. A received message draws none, and an
  `ask` keeps its response watch as before.

A daemon notice or a mesh fyi delivered late (`attach`) is not applied; it is
measured with `mode: observe, as: attach`.

## Unanswered mail

The heartbeat above knows which members owe an answer, but it only ever told
the *member*, by nudging it — the operator saw nothing, and a mesh that fails
by going quiet is exactly the failure a message log cannot show. `Mesh.owed()`
turns that boolean into a per-message ledger: reply-expecting messages already
**delivered** to a member that it has not answered.

- **Resolution follows the nudger exactly.** Any message the member sends
  closes everything delivered to it beforehand — the same rule `mesh_policy`
  applies when it compares `last_sent` with `last_asked`. It is forgiving (one
  reply closes three questions), and deliberately so: a dashboard that listed
  debts the heartbeat was not chasing would be worse than none. What survives
  is mail nobody has said anything about at all.
- **`owed` is not `pending`.** Undelivered mail is the *daemon's* debt (a
  stuck injection); unanswered mail is the *member's* (a silent agent). Both
  appear, separately, everywhere the other does.
- `fyi`/`ack`/`ping` never count — `expects_reply` again, one definition.
  Batches are counted per recipient off their own slice, so the peer whose
  section was `fyi` owes nothing while its neighbour's `ask` still stands.

Surfaced as `GET /api/mesh/{mesh}/owed` (per-member rows with the messages,
ages and a `heartbeat` block), `claunch mesh owed <mesh>`, an `owed:` flag on
`claunch mesh members`, and the web mesh view's **Unanswered** box. Remote
members are counted by *their* daemon and ride in on the activity report the
guest already piggybacks on sync acks (`owed`, next to `unanswered`); their
rows say so, and the messages themselves stay on that daemon — the same split
`pending` has always made, because a guest owns its members' cursors.

Both the CLI and the web box call out a heartbeat that is switched **off**: an
unattended list reads as a handled one.

### Acting on it

A list you can only read turns into wallpaper, so each row carries the only
two answers there are — and both leave the ledger and the nudger saying the
same thing afterwards, which is the rule the whole feature rests on.

- **Nudge** (`POST /api/mesh/{mesh}/members/{handle}/nudge`) is the heartbeat
  with the waiting taken out: the same block, through the same transport
  (`mesh_policy.dispatch` — inject locally, queue for the member's own daemon
  otherwise), fired by an operator who is looking at the debt. It does *not*
  check idleness or that anything is owed: a human pressing the button has
  made both calls already, and a button that silently declines is worse than
  no button. It *does* push the automatic heartbeat's next fire out by one
  interval, so the engine does not pile on a member that was just poked, and
  it reports a terminal that refused the message rather than swallowing it.
  An optional `body` replaces the heartbeat's wording for that one nudge.
  The queued form carries `force`, and a guest daemon skips its idleness
  re-check for those: the engine can drop a nudge at a busy member because
  its own tick re-fires it, but nothing re-fires an operator's, and the local
  path never checked idleness — so without the flag the same button would
  mean two different things depending on which machine hosts the member.
  Absent unless forced, so a guest too old to know the key sees the payload
  it always saw.
- **Dismiss** (`DELETE .../members/{handle}/owed[/{id}]`) is the one closure
  that is not a reply: some mail is never going to be answered, and a ledger
  is only worth reading if what stays on it still matters. Dismissed ids live
  in `Mesh.dismissed`, are subtracted by `Mesh.owed()` (`owed_all()` is the
  same walk without them), and persist beside the cursors — the same kind of
  per-member delivery state, written under a `dismissed` key that is absent
  until something is written off. Dismissing settles `last_asked` when nothing
  is left owed, exactly as cutting a member edge does, or the row would
  vanish while the nudges kept arriving. Ids are pruned against the live
  window on each dismissal, and dropped with the member.

Only the daemon hosting a member can dismiss its mail (its log is where the
debt is read from) and only it or the authority can nudge it (someone has to
reach the terminal). Each row says which, in `can_dismiss` / `can_nudge`, so
the dashboard never draws a button this daemon would refuse.

## Roles

A role is what a member **is** on the mesh: its stance, and the handful of
behaviours the daemon keys off it. The vocabulary is a **document**, not a
table in the source.

**The packaged set.** `leader` / `operator` / `worker` / `reviewer` /
`specialist`, plus `free-role` and `oneshot`, with interconnect's aliases
(`coder`, `dev`,
`engineer`, … -> worker; `mod`, `lead`, `chair` -> leader; `qa`, `critic`,
`peer` -> reviewer). `oneshot` is the child a workflow's `session`
delegation spawns for one job (`oneshot-job-v2` names it in `default_role`,
and `cflow2_exec.spawn_body` carries the name into the spawn): it produces
one result and ends, and holds none of a role's powers. `free-role` is the default: an unlabelled member holds
**none of a role's powers** (integration, audit, exclusivity) but is free to
carry out the task its creator gave it, asking that creator — not the leader,
who does not know the task — when unsure. It keeps `no-role` as an alias so a
stored role or re-join that still spells the old name resolves here. It ships
as YAML in `mesh_roles.DEFAULT_YAML` — parsed by the
same code every upload goes through, so the default is proven by the parser
it depends on. Aliases matter more than they look: before this, a fleet named
with interconnect's usual handles (`coder1`…`coder5`) resolved every member
to `member`, a label no policy targeted.

**Per-mesh override.** A mesh may upload its own YAML
(`PUT /api/mesh/<m>/roles`, `claunch mesh roles <m> --file r.yaml`, or the
web panel). Scope is the mesh, not the machine: a mesh is the unit a team
actually is, one machine hosts members of several meshes at once, and keying
it to the mesh means every daemon resolves handles through the *same*
vocabulary by construction. That is also why a role's stance is **inline
text** rather than a file path — the document federates, and a path means
nothing on the machine it lands on. Caps (8 KB of stance per role, 64 KB per
document) keep it small enough to cross a link without thought.

```yaml
version: 1
default: free-role
roles:
  leader:
    aliases: [lead, moderator, mod, chair]
    stall_watch: true          # hears about stalled members
    exclusive: true            # at most one live holder per mesh
    stance: |                  # handed to the member on join
      You hold this mesh's direction and own its decisions. ...
  worker:
    aliases: [coder, dev, engineer]
    task_poll: >-              # this role's task-poll wording
      you are idle and caught up ...
    cflow_reminder: >-         # one line for a cflow run that is not moving
      a step that has not moved usually means ...
    stance: |
      You are a producer: ...
```

**Overriding is per role, not per field.** A role named in the upload
replaces that role's whole definition; roles left unmentioned keep the
packaged one; `<name>: null` deletes one; `replace: true` makes the upload
the entire vocabulary. Merging *within* a role was rejected deliberately — a
half-overridden role (new aliases, old prose) reads as a bug, and there is no
sane way to merge two pieces of prose. A name or alias may only ever resolve
to one role; an upload that breaks that is refused whole.

**The authority owns it**, as it owns `policy` — one mesh, one set of role
names, or two daemons would read the same handle differently. A mirror's
upload is *forwarded* (`/peer/mesh/roles`) rather than refused, so the
dashboard a user happens to have open need not be the authority's. It rides
the ordinary sync but is **version-gated**: `roles_version` vs a per-peer
`roles_seen`, so the stance prose travels on a real change and never on the
back of a message flush. A joining guest gets it with its grant.

**Uploads are not retroactive.** A member's role is resolved once, at join,
and stored as a plain string; changing the vocabulary never rewrites it.
A member holding a role the new set dropped keeps it and simply matches no
rule — no migration code, and the CLI/web surface it as an *orphan* so the
state is visible rather than mysterious.

**Stance uses one delivery path for every harness.** A role is resolved and
stored on the mesh membership. The join briefing carries the role's stance,
the content id of the whole stance and the `claunch mesh stance <mesh>`
pointer to its current definition. Claude, Codex and configured harnesses all
receive that same opening block. `SessionDef.role` remains only as a
compatibility field for old persisted records and contributes no second
binding.

The inline copy is capped at `mesh._INLINE_STANCE` (4 KB: every packaged
stance fits whole, and a custom vocabulary writing up to the 8 KB
`MAX_STANCE` receives a starting copy without displacing the roster). The id
is calculated from the uncapped text. A session reminder can therefore ask
whether the id is still attached to its text, while `rebrief`/`recall` returns
the whole current stance. A role-set edit changes the id, making the previous
one stale instead of serving an old snapshot as current.

The re-briefing has a harder budget than the join does — the SessionStart
hook's stdout is capped around 9500 characters — so when a block overruns it,
`rebrief.compose` **re-composes with the stance dropped back to a pointer**
before it truncates anything. That ordering is the point: the stance is the
one section with a guaranteed alternative one command away, while the owed
ledger, the open decisions and the opening task have none, and a blind
tail-cut takes whichever section happened to be last — which is the task.

**Open loops** (`daemon/loops.py`, claunch-ik8n). One section of the
re-briefing is *stored* rather than re-derived: what the session was waiting
on. A wait lives nowhere the daemon can see unless it is written down, and
the case that motivated it — a leader's re-send of two board assignments,
postponed by a full inbox and then lost to a compaction — is exactly the
half a summary keeps or drops at random. The ledger is one JSON file per
session (`<session dir>/loops.json`); entries carry `what`, `since`,
`resume_when`, `then`, `refs` and a horizon (`expires_at`, six hours by
default) past which a re-briefing marks them `STALE` instead of serving them
as current. Three writers: the agent (MCP `loops`/`loop_add`/`loop_close`,
CLI `claunch loops`, `/api/sessions/{s}/loops`); the mesh, which records a
`resend` loop when `_send_core` refuses a send for a full inbox (the message
does not exist afterwards, so the intent has no other home) and closes it on
the next send that reaches that member; and nobody, for reply-waits — those
are read off `response_watches` at composition time, since the watch a
delivered ask opens and a threaded reply clears already has the loop's exact
lifetime, and a second copy would only drift. Closing one by hand goes the
same way: `loop_close` on a `reply:` id deletes the watch
(`MeshManager.settle_response_watch_for`, scoped to the session's own handle
and the exact message id), and that delete is also what stops the watch's
response nudge — before the door existed, `loops.close` scanned only the
stored rows, so the id a listing printed answered `no open loop`
(claunch-ozern). The section is capped at ten
lines and placed just before the opening task.

**Exclusive roles.** A role may declare `exclusive: true`: at most one **live**
holder per mesh, enforced at join on the authority (`_resolve_role`, the one
funnel all three join paths — local, guest, establishment — resolve through).
The packaged `leader` is exclusive. The rationale is resource ownership, not
hierarchy: integration authority over shared state (the repo's main branch,
the full-sweep window, the live daemon) held twice turns into leader↔leader
coordination traffic that grows with every landing — observed in practice as
message bursts, master-ref races and preview rebases. A second command line
belongs in the spawn tree instead: a worker that runs its own crew collects
its children's branches into its own and requests integration upward
(improv-worker's nested formation), so landings reach shared state through
exactly one member. Three deliberate edges: the check reads **liveness**, so
a holder whose session exited never blocks a successor (a remote holder
counts as alive — its daemon is the only witness to its death, and refusing
is the safe reading of silence); it is **not retroactive**, so holders
enrolled before the flag keep their role and a respawned dead holder can
put two live holders back on the roster (the flag guards joins, not
history); and the **default role may not be exclusive** — an upload that
tries is refused whole, since the second unlabelled join of a mesh's life
must not be an error nobody asked for.

**Subroles.** A member has one primary `role` and may hold further
`subroles` (`claunch mesh join --subrole reviewer`, `claunch spawn --subrole`,
the `subroles` field of the join/spawn bodies and the MCP `spawn` tool, or
after the fact `claunch mesh subroles MESH HANDLE --add reviewer`, which is
`PATCH /api/mesh/{mesh}/members/{handle}/subroles`). The primary is what the
member **is** — its stance, its briefing, the first word of its roster label
(`leader+reviewer`); a subrole is a role it also **answers for**. Every
lookup that asks "who holds role X" reads the whole set (`Member.roles`, the
primary first; a roster row publishes it as `roles`): a delegated decision's
candidates (`from: [{role: reviewer}]` finds a leader that took `reviewer`),
a workflow's `filter_roles` (a whitelist admits a driver holding the role in
any position, a blacklist turns one away), the policy engine's stall
watchers and polled roles, an exclusive role's live holder, an `auto_link`
rule, and the roles view's member counts. Subroles resolve through the same
vocabulary at join (aliases apply, an unknown one refuses the join, an
exclusive role is exclusive however it is held) and are stored as plain
names like the primary — uploads do not rewrite them. The case that
motivated it: a leader that must also be found as the reviewer a workflow
delegates to, without a second session.

A subrole binds the member as its primary does, so its **stance is handed
over the same way** (claunch-bwukr): the join briefing pastes each
subrole's stance after the primary's, as `stance (subrole <name>), binding
[text id: …]`, and every path that carries or recovers a stance reads one
list, `MeshManager.subrole_stances` (subroles in the member's order, minus
those whose role has no stance, is no longer in the vocabulary, or repeats
a stance already listed) — the rebrief tool serves those ids, the session
reminder's Role entry names them (`subrole stance text id (<name>)`) and
folds them into its position key, and `claunch mesh stance` prints them
after the primary's. The rebrief budget fallback and a remote member get
the pointer alone, as for the primary.

**Editing roles after the join** (claunch-a6azt). The primary is editable
too: `PATCH /api/mesh/{mesh}/members/{handle}/roles` takes `role` with the
same `add`/`remove`/`set` as `/subroles` (which keeps refusing `role`, so a
caller that meant only the subroles cannot move the primary by a stray
field); the CLI is `claunch mesh subroles MESH HANDLE --primary ROLE`, and
the dashboard's session detail panel has a Roles editor per membership. The
new primary resolves like a join's (aliases, unknown refused, an exclusive
role refused while somebody *else* holds it live) and leaves the subroles;
the old primary is kept only when named among them. Lookups read
`Member.roles` at call time, so they follow at once; three things would not
on their own, and the edit does them (`MeshManager.set_member_roles`):
a local member is queued a `role change` notice — carrying the new stance
and its text id when the primary moved, and each subrole stance that was
not on the member's subrole list before, with its id — an added subrole's,
and also one the list had left out for repeating the old primary's stance,
which the notice declares replaced — so every stance id the session reminder
names has its text beside it in
the conversation; the reminder's Role entry lists
the subroles and its position key includes them, so a subrole-only edit is
delivered as a new position; and the `auto_link` edges the new roles earn
are opened, additively — a pair recorded either way (an explicit disconnect,
or an edge the old roles earned) is left as it is.

**What a role drives** today: the stance and content id in the join briefing
(as primary or as subrole),
`stall_watch` (who receives a stuck-member warning), `exclusive` (at most one
live holder), `task_poll` wording, and `cflow_reminder`. The last field is a
capped role-specific correction for a cflow position that stopped moving.

The daemon's `SessionReminderService` maintains Score goal, Role, Prompt
pack and Cflow as independent sources. A due message renders them as peer
`## Score goal`, `## Role`, `## Prompt packs` and `## Cflow` sections inside
one delivery. The Role section always names the current membership and
stance id. The longer `cflow_reminder` correction appears with the Cflow
source's first full fire at a position; repeats retain the short role identity
and stance recovery instruction. Sessions with a role and no cflow run still
receive the Role source on its own interval.

The attached terminal header controls that shared delivery boundary. Its
pause/resume state is stored with the session and suppresses every repeating
source (Role, Prompt pack, Cflow, Score goal) until resumed. Skip re-arms every active repeating source
for one interval. Cflow state-change signals and stall pings continue because
they report external state changes rather than repeat session context.

Role-based **routing
bans** (worker↔worker, the operator pipe) are still not implemented — the
schema leaves room, but turning them on would make a `send` that works today
start failing on an upload alone, so that stays a separate, explicit
decision.

## Agent conveniences (phase 4)

- **Join briefing**: on join the daemon injects an idle-gated briefing block
  (mesh, handle/role, member list, how to send) into the new member's
  terminal — so a session enrolled from the web learns it joined something.
- **MCP wrapper**: the mesh tools are `send` / `members` / `history` plus the
  team-building `spawn` / `children` / `connect` / `disconnect` (the caller is
  `$CLAUNCH_SESSION`, like the CLI). Deliberately no `recv`: receiving needs
  no tool by design. They are served together with cflow's by one stdio
  server, `claunch mcp` — splitting them meant a cflow-only install left an
  agent unable to spawn at all. `claunch mesh mcp` still serves the mesh half
  alone, for installs written before the merge.
- **/mesh skill + installer**: `claunch install` registers the MCP
  server and writes `skills/mesh/SKILL.md` (profile or project), the agent
  protocol adapted from interconnect's — everything about *receiving*
  (recv loops, watches, parking, doorbell recovery) is gone by design, so
  the skill teaches only self-identification, idempotent join, delivery
  block reading, sending discipline (intents/sections/threading), role
  stances, and compaction recovery. The join briefing prompts the agent to
  activate the skill (`/mesh <name>`).

## Agent-spawned sessions (phase 8 — implemented)

Until now every session had a human behind it. An agent could talk to peers
an operator had assembled, but it could not assemble any — so a mesh's shape
was fixed before the work started, by whoever guessed at it. Phase 8 lets a
session **create further sessions**, enrol them, and set who they may talk
to. Three separate mechanisms, deliberately not one:

**1. The session tree.** `SessionDef.parent` names the session that spawned
this one. That is the whole model — the tree is derived from those edges on
every read, never cached, because there are tens of sessions and a cached
tree needs invalidating on create, kill, clear *and* restore, which is four
chances for the list and the tree to disagree about who exists.

The parent is a **name**, not a resolved reference: a parent that exits
leaves its children running, and a name is the only reference that survives
that. A child whose parent no longer resolves is a root. Every walk is
cycle-guarded — a cycle is unreachable through `spawn` (the parent must
already exist, so edges point at older sessions) but `parent` is a plain
field on a definition the API accepts and `sessions.json` persists, so a
hand-edited file can still produce one, and a guard turns a daemon hang into
a wrong-but-finite answer.

Authority runs **down** the tree only: a session commands its descendants,
never its parent and never its siblings. Two workers spawned by the same
lead are peers, and a peer that could kill its peer turns a coordination bug
into a lost session.

Children are restored on daemon restart, inheriting their parent's
`restore`. A child's lifetime belongs to the work it was spawned for, not to
the daemon process: its pinned conversation, its mesh membership and the
cflow run keyed by its session name all outlive the process, and only a
session of that same name can pick them up again. A child that stayed dead
would strand all three, silently. `--no-restore` on a root still marks the
whole subtree ephemeral. What a restore does *not* bring back is the drive —
every session returns resumed and idle, waiting to be told to go on.

**2. The spawn policy** (`spawn:` in `~/.claude-launcher/.claunch.yaml`, see
`claude_launcher/spawn.py`). A child **inherits** its parent's harness,
profile, cwd, args and env; the agent supplies only what makes it a
different worker — name, handle, role, opening task. Each inherited field
has its own unlock (`allow_profile`, `allow_cwd`, `allow_args`,
`allow_env`), plus `max_depth`. Harness is derived from
that inherited or allowed replacement profile and has no separate unlock.

There is no limit on the number of children a session has, and the policy
neither refuses nor warns about it. `max_depth` stays hard, because runaway
recursion is what the limits are for and depth is the axis it runs away on. A
`spawn.max_children` key left in an older `.claunch.yaml` is ignored.

The working directory has **two** unlocks, because it has two spellings.
`allow_cwd` takes a raw path; `allow_workspace` takes a name from the
registry (`claude_launcher/workspaces.py`) and resolves it in the policy, so
an unknown name is refused *with the known ones* and an unmounted one is
caught before a PTY is built.

`allow_workspace` is the **only unlock that defaults to true**, and the
reason is structural rather than a judgement about how much to trust an
agent: every other field lets the request invent a value, while this one can
only name an entry the user put in the registry, so an empty registry leaves
nothing to choose and the parent's directory is inherited exactly as before.
Registering a directory is the consent; the unlock is the off switch for a
fleet that registered its workspaces for the browser and does not want agents
moving between them. Since an agent cannot read the registry, the capability
report (`spawn.capabilities`, which `GET /api/sessions/{name}/children`
merges into its budget answer) carries the workspace list itself — and drops
it when the unlock is off, so the offer and the permission cannot drift
apart.

> This is a **surface, not a sandbox.** An agent holds the daemon's API
> token — it reads the same token file the CLI does — so nothing here stops
> it calling `POST /api/sessions` directly. What the policy buys is what
> cflow's deliberately-absent `approve` tool buys: the *offered* action is
> the safe one, so an agent following its tools cannot wander into spawning
> under another profile, in another directory, with flags nobody chose.
> The numbers are blast-radius limits on honest mistakes — runaway
> recursion, a fan-out loop — not a boundary against a hostile session.

A refusal is **403, not 400**: the request was well formed and was refused,
and that distinction is what tells an agent to stop retrying and ask a
human. A malformed `spawn:` block reads as the defaults rather than raising
— it is consulted on a path an agent triggers, and a YAML typo that failed
every spawn would be diagnosed as a broken feature.

**3. The member graph.** `Mesh.member_edges`, `"h1|h2"` (sorted) ->
enabled. A recorded edge always wins; for a pair nobody recorded, the answer
depends on whether either end was **wired** by its join (see "What a join
wires" below) — wired means closed, unwired means connected. Same key
convention as the peer graph's `edges` one layer down, and the unwired
default is the original one, so a mesh that predates the wiring stays the
complete graph it has always been and nothing migrates.

The two graphs are **not** the same kind of thing, and the difference is the
whole design:

| | peer graph (`edges`) | member graph (`member_edges`) |
|---|---|---|
| endpoints | daemons | members (agents) |
| a cut means | lose the fast path | cannot speak at all |
| fallback | the authority's fanout | none — the send is refused |
| who may cut | either end, or the authority | the authority, gated by the session tree |

Members are not routed, so a cut here has nowhere to fall back to. And
either-end-may-cut is wrong at this layer: the endpoints of a peer edge are
daemons with their own operators, mutually consenting adults; the endpoints
here are agents, and a member that could cut its own edges could quit the
supervision it was spawned under. So an agent may only edit an edge
touching a session it commands — a lead wires its own workers together, a
worker wires nothing. A human (no `actor`) owns the whole graph.

**Enforced in one place.** `_resolve_recipients()` is the single call every
send funnels through — local, MCP, relayed from a guest, sliced out of a
batch — so that is where the graph is applied. `'*'` narrows silently to the
sender's neighbours (a broadcast has always meant "everyone I can reach"),
while a handle named *explicitly* and unreachable is an error: the agent
asked for that peer by name and must not be told it was delivered.

`Mesh.addressed_to()` applies it too, and has to. The log stores the
*address* (`"*"`, or a handle list), not the recipients it resolved to, and
delivery, `pending` and `owed` all re-derive membership from that address —
so checking only on the way in would leave a broadcast reaching everyone on
the way out. An ACL with a second entrance is not an ACL. Re-derivation
makes this **current rather than historical**: a message already accepted
stops being delivered if the edge is cut before it lands, which is the same
direction the fast path takes and the safe one.

Two consequences worth stating:

- **Isolation is standing, not a snapshot.** It used to be the other way:
  a spawned child was cut from everyone except its parent *at join time*, and
  members who joined later were connected by default. That made isolation
  leak — a child quietly gained a peer every time the fleet grew — and it
  cost one stored cut per member present, so the graph grew as n² in exactly
  the meshes least able to spare it. Wiring the member instead (below) makes
  the isolation a property of the member rather than a set of cuts against a
  roster that has since changed.
- **Leaving prunes the edges that named you.** Handles are reusable, so a
  rejoining handle would otherwise inherit whatever its predecessor was
  granted or denied. It is wired fresh by its own join instead.

### What a join wires

A join decides the edges a member starts with, and records them. Two sources,
in this order:

1. **The parent edge, unconditionally.** A child that cannot reach its parent
   cannot report, and the `claunch mesh send <parent> "..."` its briefing
   hands it fails. So this is the join's own doing, not a rule's, and no
   document can withhold it.
2. **The mesh's `auto_link` rules**, evaluated once per member already there.

Then the member is marked `wired`, and that flag is what makes an unrecorded
pair *closed* for it. This is the whole trick: isolating a child costs one
stored edge — the parent's — instead of a cut against every member who
happened to be in the room, and it stays isolated from members who arrive
later without any standing policy that has to keep re-applying itself.

`wired` is per member rather than per mesh for one reason: a roster written
before any of this has no such key, reads as unwired, and goes on behaving
exactly as it did. Nothing migrates.

**The rules live in the role-set document** (`auto_link:`, alongside
`roles:` — see `daemon/mesh_roles.py`), so they federate, are authority-owned
and web-editable like the vocabulary they are written in terms of. One
document rather than two because a rule *names roles*, and that is the only
place a rule pointing at a role somebody just deleted can be caught — at
parse time, rather than by quietly matching nothing forever after.

```yaml
auto_link:
  rules:
    - between: [{tier: root}, {tier: root}]        # packaged
    - between: [{role: reviewer}, {role: worker}]  # packaged
    - between: [{role: worker}, {role: worker}]    # a mesh that adds one
      within: tree
```

A rule is an **unordered pair pattern** — a predicate over a pair, not an
instruction to the joiner — so it gives the same answer whichever of the two
joined first, and the wiring does not depend on the order a fleet comes up
in. A pattern matches on `role` (through the same alias index a handle goes
through) and `tier` (depth in the spawn forest, `root` or a number); an
omitted field matches anything. `within: tree` confines a rule to one spawn
tree. Any matching rule connects the pair.

The packaged set has two rules. The first keeps a mesh usable: sessions a
human started are all tier 0 and all reach each other, the way every member
always did. The second connects **every reviewer to every worker**, and it is
not a convenience — a shipped workflow already asks for it. `improv-worker`
delegates its review step to `{role: reviewer}`, and `cflow/responders.py`
resolves that candidate against this graph, so without a standing rule the
reviewer gate could only ever fire where somebody had hand-wired that exact
pair, and the declaration and the wiring shipped contradicting each other.
It is `within: any` on purpose: a reviewer is normally a root a human
started, or a sibling under the lead, while the workers hang off their own
parents, so confining it to one spawn tree would exclude the shape it exists
for. Beyond those two, everything spawned hangs off its parent and goes no
further — so a fleet is a **tree** until somebody says otherwise, either by
adding a rule or by wiring two members directly.

Three things the rules are deliberately **not**:

- **Not an ACL.** They decide the edges a join *creates*; they never veto
  one. An agent wiring its own workers together, or a human cutting a link,
  writes an edge, and an edge outranks any default.
- **Not retroactive.** They run at join and the result is recorded, exactly as
  a role is resolved once and stored. Edit them and the members already wired
  keep the wiring they were given. That is the default, not the only option:
  `claunch mesh rewire <mesh>` (`POST /api/mesh/{mesh}/rewire`) applies the
  rules in force to the members already enrolled — the run a join cannot
  perform for a rule that did not exist yet, or for a packaged rule a daemon
  upgrade brought in under a fleet already assembled. It only ever **opens**,
  and it skips every pair somebody already decided, so a link cut on purpose
  survives it and a second run writes nothing. `actor` gates it as it gates a
  single edit: named, the sweep is confined to the edges touching that
  session's subtree, and a pair it does not command is skipped rather than
  refused — a sweep names no pair, so there is nothing in it to reject.
  Omitted, the caller is the human who owns the whole graph. As on a single
  edit the field is *declared*, not proven, so it narrows an honest agent
  and is not what makes the operation safe: what does is that only edges a
  rule already names can open, whoever asks.
- **Not a second source of truth.** `tier` and `root` are read off the lineage
  at join and never again, so a parent that exits — which re-roots its child
  in the drawn tree — cannot silently re-wire a member already wired.

Across machines the authority does the wiring, because it owns the graph. It
cannot see a guest's session tree, and the lineage it will eventually learn
from that guest's sync acks has not arrived yet at join time — so the guest
names the parent **on the join** (`/peer/mesh/join`). The edges the join just
decided ride back on the response (and on a grant), for the same reason a
sync carries them: a guest resolves recipients locally before forwarding, and
a mirror built without them would refuse its own member's first send.

**Surface.** `POST /api/sessions/{name}/children` does the whole thing in
one call — session, mesh join, isolation, optional cflow run scoped to the
child's own session, optional opening task typed in once it settles. One
call because the steps are not independently useful: a child spawned but not
enrolled is a terminal nobody is listening to, and one enrolled but not
briefed is an agent that does not know why it exists. Each optional step
reports separately, so a partial success is legible. `GET` on the same path
answers "what may I spawn" before a refusal has to be provoked, and
`POST /api/sessions/{name}/children/{child}/kill` ends one.

That kill is scoped by its route rather than by a flag: the operator's
`POST /api/sessions/{child}/kill` may end anything, while this one reaches
only into `{name}`'s own subtree — `SessionManager.commands`, the rule that
also decides which edges an agent may rewire. So an agent gives back a slot
it took and nothing else: a sibling is refused, and so is itself, which
would have it answering from a terminal it just closed. The member row
survives, reading `exited`, because the child is respawnable and a roster
that forgot it would forget the work. Clearing and respawning stay the
human's.

A second call on an already-exited child is a **no-op**, and the first cut of
this was wrong about that: it deregistered instead, which put the destructive
step exactly where a caller reaches when the first call *looked* like it had
not worked. It did not stay hypothetical. The first real use ran against the
budget bug above — the slot did not come back — so the agent called `kill`
again, the way anyone would, and the retry deleted a record that was supposed
to remain respawnable. The lesson is not "fix the budget bug" (that is fixed);
it is that a retry an agent can be *induced* into must be safe. Ending and
forgetting are separate verbs with separate routes: the kill verbs never drop
a record (the operator's `kill-session`/`POST .../kill` included — the same
second-call trap used to live there too), and the DELETE routes never end
anything.

Forgetting is guarded too, on both of its routes (`DELETE
/api/sessions/{name}` on an exited record, and `DELETE /api/sessions` in
bulk): **a record a local mesh row still names cannot be dropped.** The row
and the record are one fact stored in two files, and deleting half of it
leaves a member that reads `missing`, cannot be respawned — respawn reads the
record that was just deleted — and, because a member's lineage is *derived*
from the live session tree rather than stored, loses the spawn edge that said
who it worked for. The topology quietly redraws itself, and the mesh has no
way back on its own; only an operator's `×` clears the row. The single delete
refuses (409, naming the mesh and the handle); the bulk clear skips and
reports `kept`, because one held record should not stop the other nine. The
test is asked of the *local* roster, never of the authority: on a mirror,
removing a member is a call to another daemon that may be unreachable, and a
guard that can time out is a guard that gets skipped.

`PATCH /api/mesh/{mesh}/members/{a}/links/{b}` rewires a pair (`actor` names
the session asking; omitted = a human). MCP gains `spawn`, `children`,
`kill`, `connect`, `disconnect`; `members` now also answers `reachable` — who *you*
can message — because an agent left to derive its own reachability from an
edge list will eventually address a peer it cannot reach and read the
refusal as a bug. CLI: `claunch spawn`, `claunch mesh connect|disconnect`,
the connected pairs in `mesh members`, and `claunch sessions` indented by
lineage. The join briefing lists only reachable peers, and says how many
members it is *not* showing.

### Wire requests: the refusal, kept instead of spent

A mesh is a tree by default, so a send to a peer nobody wired is refused —
and the refusal used to end:

> Ask the session that spawned you to connect you, or route through a peer
> you share.

That sentence is where the traffic comes from. "Route through a peer you
share" is an instruction to **relay**, and a relay costs four injections and
two of the middleman's turns for one peer-to-peer exchange (A→L, L→B, B→L,
L→A) where a channel costs one. Measured on a real fleet of sixteen:
**1169 of 1256 injections (93.1%) touched the leader**, and 17 broadcasts —
15 of them the leader's — accounted for 244 of them.

Worse than the traffic is what the middle does to the content. An agent
asked to carry another agent's *observation* restates it without the code in
front of it, and the mesh reads the restatement as the middleman's own. On
that same fleet a leader relayed one worker's claim about another's work to
nine recipients; it was wrong, and the worker it was about had to refute it
with measurements. The traffic is recoverable. That is not.

So the refusal stops being a dead end and becomes the signal — and it is the
best signal available anywhere in the system, because it is **the one moment
an agent says, unprompted and by name, that it needs a specific peer**.
Nothing has to guess from timing, correlate a send with a later send, or read
a body to find it.

```
w1 --send--> w2      refused (no edge)
                     |
                     +-- request recorded on the mesh (persisted)
                     +-- ONE 'decide' notice to the session that may grant it
                     +-- the refusal itself tells w1 it is filed, and to
                         stop there rather than message anyone about it
```

- **The ACL is not weakened.** The send is still refused and nothing is
  delivered. Only an authorized grant changes the graph.
- **The approver is not invented.** `MeshManager._require_member_authority`
  already pins who may open an edge — an agent edits only edges touching a
  session it commands. `wire.approver` picks from that same set, nearest
  first, preferring the nearest **common** ancestor (a session choosing how
  its own subtree talks to itself) and falling back to an ancestor of the
  requester alone, which is what lets a request cross between two trees.
  A root requester has no approver, and the refusal says so rather than
  going quiet — "nobody answered" and "nobody was asked" are different
  problems with different fixes.
- **One notice, not a broadcast**, and typed `decide` rather than `ask`: the
  answer is a `connect` call, not a reply, so an `ask` would sit in the owed
  ledger until the approver said something unrelated and close as though a
  decision had been made. Same reading as delegated decisions (below).
- **Granting has no verb of its own.** `connect` *is* the grant: the request
  asks for an edge, the edge existing is the whole of what was asked for, and
  a separate "approved" state could only ever disagree with the graph. The
  requester is told, in the daemon's own voice.
- **Declining is a real answer.** Without it the only answers are connect and
  silence, and silence is what a refused agent retries against forever. A
  decline is recorded with its reason and carried into the *refusal itself*,
  so a retry after a no costs no message in either direction. It is subject
  to the same authority as connecting.
- **A retry is not a re-ask.** Same pair inside `wire.RENOTIFY_AFTER` bumps a
  count and sends nothing; the count rides on the next notice, so pressure is
  visible without being repeated.

Requests are **persisted** (`wire_requests` in `mesh.json`, absent while the
table is empty, like `member_edges`) because an unanswered ask is exactly
what a restart must not drop — losing one puts the requester back to waiting
on a channel that will never be decided. They are deliberately **not
federated**: a refusal happens on the sender's daemon, the lineage that
decides who may grant it is knowable only there, and the approver it names
has a terminal there. Shipping the table to the authority would move the
record away from every party who can act on it.

Surface: `GET /api/mesh/{m}/wire-requests`, `POST
/api/mesh/{m}/wire-requests/decline`, MCP `wire_requests` (list, or
`decline` + `reason`), CLI `claunch mesh wire-requests` — spelled with the
hyphen because bare `requests` is the *join* queue, and two different
approvals under one word is how an operator grants the wrong one.

## Lineage by default (phase 10 — implemented)

Phase 8 built the tree and left three ways to end up outside it. All three
were observed on the same session: an agent asked to "create a coder session
in the other repo" ran `claunch new-session -s coder -c <path> --workflow
ecs-change`, and got a session with no parent, in no mesh, holding a workflow
it could not report on. Nothing errored. The parent went on waiting for a
peer that was never enrolled, and the child finished into a terminal nobody
was reading.

**1. Two doors, and only one of them knew about lineage.** `new-session` and
`spawn` build the same object by different rights — `new-session` spells
every field out and inherits nothing, because the caller is the person who
owns the machine; `spawn` inherits, records a parent, and obeys a policy.
The agent took the human door, and reasonably so: its request named another
directory, `spawn` locks `cwd` behind a policy and spells the alternative
`--workspace`, and `new-session -c` was the phrasing it already knew.

The split is now enforced — but **in the CLI, not the daemon**, because the
daemon cannot see it. An HTTP request carries no caller environment, and
`POST /api/sessions` is also the web UI's door; `$CLAUNCH_SESSION` exists
only in the process that ran the command. So `claunch new-session` refuses
when it finds itself inside a managed session, and prints the `spawn` line it
would have been with the flags translated — `-c DIR` resolved through the
workspace registry into the name that stands for it, `--profile` dropped as
inherited. Telling an agent only "use spawn" leaves it to redo the
translation that sent it to the wrong door. `--detached` is the way out, for
a session that genuinely belongs to nobody.

**2. A mesh had to be asked for.** Now silence means *the parent's own*
(`onboard.inherit_mesh`), which is the only reading that makes a spawn a
pair. A parent in no mesh gets one opened for the two of them, named after
it — so the subtree converges on one mesh rather than one per spawn — and the
parent is briefed about it in the ordinary way, because a session that learns
of its own membership from a child's first message has been told by the wrong
party. A parent in *several* hands the child its **main mesh** — the one it
joined first (`joined_at`, then the name). A session collects a second mesh
the moment it opens one for its own children, so "several" is the ordinary
state of a session that has spawned before, and refusing it made every later
spawn from that session fail: the cflow2 delegation above the spawn fell back
to a sub-agent without saying so, and the delayed sweep re-asked the same
refusal every five minutes (claunch-ull6m, claunch-k3acp, 2026-10-27). The
first join is the team the session was created into, and it is recorded, so
this is a fact to read rather than a guess to make; a session that means its
other mesh names it on the request. When the parent is in no mesh at all and
one is opened for it, the child joins as `free-role`: there is no team there
to hold a place in. `mesh: "-"` opts out of the team mesh; omission means
inherit.

Every spawned child also has a parent/child route, including when the two
sessions belong to different projects or team meshes. Onboarding reuses a
shared mesh when available; otherwise it creates a private local mesh with
just those two sessions. The spawn response's `parent_channel` gives `mesh`,
`parent_handle`, and `child_handle`, and the child's opening gives the reply
command. The auxiliary mesh records `parent_channel` in `mesh.json` so it
survives restart and is excluded from subsequent default team inheritance.
Log-only copies of team activity (such as `deep_think` notes and answers)
exclude auxiliary parent channels; direct messages still use those channels.
`mesh: "-"` still creates this parent route. A failed launch removes a newly
created auxiliary mesh together with the child's team membership.

Ordering: this runs before `preflight`, since preflight is where the mesh
stops being negotiable — the identity block is built there and the system
prompt is fixed the moment the harness starts.

**3. The child was never told whose it is.** It now is, on both channels,
and the split is the same one the phase-8 onboarding already draws. The
system prompt takes the permanent half (the parent's name and its handle),
because that is what survives a compaction — an agent that forgets who asked
finishes for nobody. The opening block leads with the same fact plus the
exact `claunch mesh send` that answers it: it is on screen during the first
turn, which is the turn where a child decides whether reporting back is part
of the job, and an agent left to assemble that command from a briefing and a
roster will sometimes assemble it wrong — a misaddressed report reads exactly
like no report at all.

The web sidebar also indents by lineage now, using the same forest walk the
CLI has printed since phase 8 (`byLineage` in `app.js`, checked under node in
`tests/web/lineage_check.js`). Both listings must agree about who is whose;
the rail was the one place a fleet looked flat.

## The flow view (phase 11 — implemented)

Three pages each answered part of one question and none of them answered it.
`#/mesh/<name>` says who is in the room and who may speak to whom.
`#/flows` lists the cflow runs and where each stands. `#/wf/<scope|cwd>`
draws one run's state machine in full. The question a person actually arrives
with is the join of the first two: **which of my agents is stuck, and who do
I ask about it** — and answering it meant holding a roster in your head while
scrolling a list of runs, matching sessions to handles by eye.

So `#/mesh/<name>/flows` puts the run *inside* the node. A separate route
rather than a section on the mesh page: the roster answers "who is here" and
this answers "how far along is each of them", and a page that tries to lead
with both leads with neither.

### The node becomes a track

Same mesh, same clusters on the same rank ring, same spawn forest inside
them, same dashed cuts — literally the same layout engine, `layoutForest` and
`measureCluster` called with card-sized metrics instead of dot-sized ones.
The two views have to place the same mesh the same way or they stop being two
zoom levels of one thing. What changes is the node: an agent is a card, and
the card carries its whole state machine as a line.

```
  ┌──────────────────────────────┐
  │ ● w1                  review │   handle, liveness, workflow
  │  ●───●───◆───◉───○───▷       │   the track
  │      │       └ gate/verify bars flank their pip
  │      └───────────┘           │   a back arc: this workflow loops
  │ build           waiting on you│  where it is, and what that means
  └──────────────────────────────┘
```

- **Order.** The track is the workflow breadth-first from `start` — the same
  walk `wfDiagramSvg` uses to stack its rows. The strip *is* the run page's
  diagram turned on its side, and `tests/web/flowtrack_check.js` pins the two
  orders together by reading the `data-step` attributes out of the SVG the
  run page emits. If they drift, the claim is false and the test says so.
- **Shape says what kind of state it is**: circle for a plain step, diamond
  for a select, a ringed pip for the `end` a workflow can terminate at. A
  gate draws a bar to the *left* of its pip (you must be let IN) and a verify
  one to the *right* (you must pass to get OUT); the side is the whole of the
  distinction, and it costs no vertical room.
- **Fill says where the run has been**: visited (green), here now (blue ring
  with a halo), not reached (hollow). A step visited more than once carries
  `×n`, so a loop that is actually looping is visible without opening it.
- **Only edges that say something are drawn.** `i -> i+1` is what the rail
  already means; a skip arcs over it, a loop back arcs under it. Drawing the
  rest would be a hairline restatement of the line they sit on.
- **Absence looks like absence.** A member with no run gets a dashed card and
  the words, not an empty track — an empty track reads as "has not started",
  and "there is no run here" is a different fact. A member whose session has
  exited says *that* instead, because membership outlives the session it
  named.

### What the picture is for

One rule decides the styling: **the loudest thing on it is an agent waiting
on a human.** Those cards get an amber halo, and they are repeated above the
canvas in a "Waiting on you" strip with the actual Approve / option buttons —
a monitor you cannot act from just sends you somewhere else to act. An
agent-chooser select is deliberately *not* in that strip: it is the agent's
own branch and must not read as a queue for the operator.

Everything else is one click away rather than in the picture. Clicking a card
opens the run page's own diagram underneath it, unchanged, plus who spawned
it, who it can message, and a link to the full run. The compact track is an
index into that, never a replacement for it — a dense diagram that answers
the wrong question is worse than a sparse one that answers the right one.

### One request, not one per agent

`GET /api/mesh/{mesh}/flows` does the join server-side: every member's run
plus the workflow graphs behind them. Deliberately not folded into
`/api/mesh/{mesh}` — that payload is polled by a page which does not need
graphs, and a workflow snapshot is an order of magnitude bigger than a member
row. Graphs are deduplicated by `workflow@cwd`, because a team of four on one
workflow in one tree is the ordinary case and shipping that graph four times
every two seconds is waste. The first snapshot under a key wins, so a re-run
over an edited YAML could hand a sibling the older picture; the drawing side
treats a `step_id` it cannot find in the graph as off-graph and says so,
rather than drawing a track with nothing lit on it.

Remote members carry no run at all: their state lives on their own daemon,
and saying so beats an empty track. The federated answer would need the peer
protocol to carry run state, which is a bigger change than this view earns.

## Phases

1. **Local mesh MVP** (done): paste mode, mesh module + API + CLI +
   web panel, local delivery, relay status surfacing.
2. **Federation** (done): invite/link handshake over the relay's backend
   bridge (mesh-scoped tokens), remote member entries (machine/session),
   forwarding sends to peer daemons, durable queue with redelivery on relay
   reconnect, per-member reachability. See "Federation (phase 2)" above.
3. **Policy layer** (done): heartbeat, task-poll, stall warnings —
   daemon-resident, per-mesh config editable on the web. See "Nudge
   policies" above.
4. **Agent polish** (done): MCP wrapper for send/members/history, the join
   briefing injection, and the `/mesh` skill + `claunch install`.
5. **Federation v2** (done): primary/mirror redesign — see "Federation v2"
   above. Retires the symmetric model of phase 2; scenario-derived tests in
   `tests/test_mesh_v2.py` (TDD) plus the multi-daemon e2e.
6. **Membership-first joining** (done): `mesh join name@machine` as the
   only establishment verb — codeless requests pend for approval, invite
   codes demoted to pre-approval tickets, persistent links with explicit
   revoke and guest management. Scenario-derived tests in
   `tests/test_mesh_join.py` (TDD). See "Membership-first joining" above.
7. **Ranked peer graph** (done): the star becomes a graph of individually
   configured duplex links; authority is `peers[0]` of an editable ordered
   list; a fast path keeps peers talking while the authority is down; the
   web page leads with an editable SVG topology diagram. Scenario-derived
   tests in `tests/test_mesh_graph.py` (TDD). See "Ranked peer graph" and
   "Topology diagram" above.
8. **Agent-spawned sessions** (done): a session creates further sessions,
   enrols them and decides who they may talk to — the session tree, the
   `spawn` policy, and the member graph. Scenario-derived tests in
   `tests/test_spawn.py`, `tests/test_member_graph.py` and
   `tests/test_spawn_api.py` (TDD). See "Agent-spawned sessions" below.
9. **Hierarchy in the diagram** (done): the peer ring becomes a ring of
   per-daemon clusters, each holding its spawn forest, with member-graph
   cuts overlaid and reachability on demand; `mesh_info` gains a `parent`
   handle per member and the sync carries lineage in both directions.
   Scenario-derived tests in `tests/test_mesh_lineage.py`, plus the first
   client-side tests in the project (`tests/test_web_topology.py` runs
   `tests/web/*.js` under node, against functions sliced out of the shipped
   `app.js`). See "Hierarchy in the diagram" above.
10. **Lineage by default** (done): the tree stops being opt-in. `spawn`
    becomes the only door from inside a session, a child inherits its
    parent's mesh (opening one for the pair when there is none), and it is
    told who is waiting on it in both the system prompt and the opening
    block. Tests in `tests/test_spawn.py`, `tests/test_spawn_api.py` and
    `tests/web/lineage_check.js`. See "Lineage by default" above.
11. **The flow view** (done): a second reading of the same mesh at
    `#/mesh/<name>/flows`, where every agent is a card carrying its whole
    workflow as a track, and the ones blocked on a human come with the
    buttons that unblock them. One endpoint (`GET /api/mesh/{mesh}/flows`)
    does the roster/run join server-side. Tests in
    `tests/test_mesh_flows_api.py`, `tests/web/flowtrack_check.js` and
    `tests/web/flowrender_check.js`. See "The flow view" above.
12. **Delegated decisions** (done): a cflow run puts an approval, or the
    choice of branch, to a *different* session — declared as an ordered list
    of roles plus a fallback, resolved against the member graph and the spawn
    tree this phase's predecessors built. The mesh contributes three things
    and one new intent: the roster read (`GET /api/mesh`), the `member_links`
    table phase 11 publishes, the `parent` chain from phase 9, and a `decide`
    message type. Everything else lives in cflow. See "Delegated decisions
    ride the member graph" below.

## Delegated decisions ride the member graph

The member graph was built so an operator could say who may talk to whom, and
the spawn tree so a fleet could be drawn. cflow now reads both for a second
purpose: deciding who is allowed to approve a step of somebody else's workflow
(see the README's cflow section for the workflow-side rules).

The whole coupling is small, and it is worth naming what is NOT among it.

**What the mesh supplies.** The roster read that says which mesh a session
belongs to and who its members are; the `member_links` edge table, which is
what "may reach" means; the `parent` handle per member that phase 9 added;
and the `decide` intent.

**Why `decide` and not `ask`.** `ask` invites a reply, and `Mesh.owed` closes
a debt on *any* subsequent message from that member. A cflow question is
never answered by a reply — the answer is a tool call against the asking run
— so an `ask`-typed question would sit in the owed ledger until the responder
happened to say something unrelated, at which point the dashboard would report
a decision as handled that nobody made. `decide` states the obligation at the
mesh level (*a decision is required of you, and you record it somewhere other
than this thread*) and stays out of the ledger. It carries an opaque `ref`
the mesh relays and never interprets, so a reader can link to the run without
the mesh learning cflow's schema.

**What it does not supply: the answer.** The question is delivered as a
message, but the *answer* is a cflow tool call against a closed option set,
not a reply to parse. That is deliberate. A reply is prose typed into a
terminal by a language model; a workflow branching on it would be branching
on wording. So the message is a doorbell with the question attached, and it
is explicitly not load-bearing — a send that fails is journaled and the
question stays answerable through `asks`.

**Why the exclusion is descendants, not "ancestors only".** A session can
`spawn` children with any handle it likes, and a role is inferred from a
handle's leading word — so a candidate that could match downward would let a
run conjure its own approver (`spawn` a session called `reviewer1`, have it
approve, and the journal reads "a reviewer approved it"). But the boundary is
what a run could *manufacture*, and that is exactly its descendants: it can
spawn them and it can wire itself to them, because `SessionManager.commands`
runs strictly down the tree. It can do neither to a sibling — for the edge
`(me, sib)` neither handle is commanded by it, so
`MeshManager._require_member_authority` refuses — which makes siblings,
uncles and roots as safe as ancestors, and a sibling reviewer is the *common*
shape for this feature. That the run cannot widen its own candidate set is
the property doing the work here, and it is a property of the member graph,
not of cflow.

**Locality is a real boundary.** Answering means writing the asking run's
state, and a run's files live on the machine that hosts its session. A member
on another daemon cannot do that, so a remote match is skipped *as remote* —
a different problem, with a different fix, from "nobody holds that role". The
federation carries messages, not run state, and this phase did not change
that.

## Peer operations: reading a member's checkout, coordinating on keys (phase 12 — implemented)

Messages reach a member on another machine; nothing else did. A reviewer on
`pcB` asked to look at a worker's diff on `pcA` had two choices — ask the
worker to paste it (paid out of both contexts, and stale by the time it is
read) or be told the diff was on the board (which the other machine cannot
reach). And two workers editing the same file on two machines had no lock in
common: the filesystem is not shared, and the board is not either.

Phase 12 adds three operations that ride the peer links the mesh already has
(`/peer/*` over the relay bridge, one `token_in` per edge — see *Ranked peer
graph*). Nothing new is trusted: the link token authenticates the daemon, and
each handler scopes the call to the mesh the link belongs to.

**Aligned decisions.**

1. *Read-only, and typed.* `file` reads one file; `git` runs one of five
   whitelisted queries (`status`, `diff`, `log`, `show`, `branch`) whose
   arguments are named fields, never a free option string. There is no
   remote write of any kind — a member changes another machine's tree by
   asking the member who sits there.
2. *The session's cwd is the sandbox.* A path is resolved (symlinks
   followed) and must lie under the target session's working directory —
   `../`, an absolute path elsewhere, a link that points out: refused before
   a byte is read. A peer can only name sessions that are members of *that
   mesh* on the answering daemon (`member_for_session`), so a link into one
   mesh does not read the checkouts of another.
3. *The member graph is the ACL.* A member may read the checkout of a member
   it is *connected* to (`Mesh.connected`), which is the same rule as for a
   message. A lead that keeps two workers apart so their work stays
   independent did not mean for one to read the other's tree, and the mesh
   should not have two different answers to "may A reach B".
4. *Leases are granted by the authority.* A lock two daemons could each grant
   is no lock, so `peers[0]` — the daemon that already sequences every
   message — keeps the registry. A peer forwards `acquire`/`renew`/`release`
   /`list`/`check`/`force_release` up its link like a send; the authority
   answers locally. The registry is `key -> {holder, note, acquired_at,
   expires_at, token, on_expire, bind, owner, state}` plus a FIFO queue per
   key and a token counter per key, persisted in `leases.json` beside the
   roster (a versioned document; the old flat map still loads) so a restart
   does not silently free every key mid-edit or drop the queue.
   A key's `@<machine>` suffix (`ue-heavy@pc1`) is recorded as its `owner`
   and shown; the authority still decides it (claunch-0fm1r.1, decision
   d-owner — moving the decision to that machine's daemon is stage 5).
5. *Every lease expires.* Default 15 minutes, cap 1 hour, renewable; the
   holder is told 10 minutes before (for a lease taken for longer than
   that). The holder may have been killed mid-edit, and a key held forever
   by a dead session is the deadlock the primitive exists to prevent. What an
   expired lease does is its `on_expire`: `release` (the default) hands the
   key on; `stall` (the default for `ue-heavy@*`) keeps it, `stalled`, while
   the process or window grant it is bound to (`bind`) may still be running
   — a build machine must not take the next job over a running one. A
   stalled key moves on when the holder renews or releases it, when the bound
   target is seen gone, or when the arbiter (the holder's parent; a person
   always) force-releases it; a stall nobody settles for 10 minutes becomes a
   user card. Only the authority's own machine can see a bound process, so a
   bind on another machine is *cannot tell* and keeps the key stalled — it
   never counts as dead. A member whose session ended (on the authority's
   daemon) or who left the mesh loses its queue places and its `release`
   keys; its `stall` keys follow the same bound-target rule
   (`LeaseRegistry.holder_gone`, from `_drop_leases` and the lock clock).
5a. *Queue and token.* `acquire` with `wait` joins the key's FIFO queue
   instead of being refused; the first waiter is granted the key the moment
   it is given back, and a `[claunch lock]` notice is typed into its
   terminal (`daemon/lease_clock.py`, through `plan_outbox`; a member on
   another daemon is not told until the relay of stage 5 and the notice is
   listed as undelivered). Every grant takes the key's next token (never
   reused); `renew`/`release` with a stale token are refused and `check`
   says whether a token is still the current grant (fencing).
6. *A refusal is an answer, not an error.* `acquire` on a key somebody else
   holds returns `ok: false` with `held_by`, the note they left, and the
   deadline — the caller's next move is to wait, message them, or pick
   another key, and all three need that information. Only the holder may
   release; anyone may take an expired key.
7. *Keys are conventions, not schema.* `path:<repo-relative>`,
   `issue:<id>`, `branch:<name>` are what the tools' descriptions suggest;
   the registry compares strings. A mesh that wants a different vocabulary
   writes it into a `doc` issue, as with every other shared rule.

**Surface.**

| layer | file | git | lease |
|---|---|---|---|
| peer (link-token auth) | `POST /peer/ops/file` | `POST /peer/ops/git` | `POST /peer/ops/lease` (authority only) |
| local API (`actor` = calling session) | `POST /api/mesh/{m}/ops/file` | `POST /api/mesh/{m}/ops/git` | `GET`/`POST /api/mesh/{m}/leases`; every mesh: `GET /api/locks`, `GET /api/locks/<key>`, `POST /api/locks/force-release` (a person) |
| MCP (`claunch-mesh`) | `peer_file` | `peer_git` | `lease` |
| CLI | `claunch mesh ops file M MEMBER PATH` | `claunch mesh ops git M MEMBER OP …` | `claunch mesh lease M acquire\|renew\|release\|ls KEY`; `claunch lock ls\|acquire\|renew\|release\|check\|force-release` |

`MeshManager.ops_file` / `ops_git` resolve the caller by session, the target
through `resolve_peer`, check the graph, and either read locally (`mesh_ops.read_file` /
`git_query`, off the loop) or `_peer_call` the target's machine.
`MeshManager.lease` applies locally on the authority and forwards from a
mirror with `_peer_call_primary`. The pure parts — the sandbox, the git
whitelist, the registry — live in `daemon/mesh_ops.py` with no mesh in them,
and that is where the tests start (`tests/test_mesh_ops.py`).

**What a reply carries.** `file`: the cwd-relative path, `size`, `content`
(cut at `max_bytes`, default 64 KiB, hard cap 1 MiB), `truncated`, and the
`sha256` of the *whole* file even when the content was cut — so "same file"
and "same prefix" stay distinguishable — plus `encoding` (`utf-8`, or
`base64` for bytes that are not text). `git`: the `argv` that ran, `rc`,
`output`, `truncated`; a non-zero `rc` is git's own message in `output`, not
an exception, because an unknown ref *is* the answer the caller wanted.

Two fields were added to the `file` reply in the shared transfer shape
(below) and the six above keep their names and meaning: `bytes`, the length
of what `content` carries, and `content_sha256`, the digest of those bytes.
When `truncated`, they differ from `size` and `sha256`.

### Moving a whole file across the relay (claunch-xd5bn.1)

`peer_file`'s inline reply stays capped at 1 MiB because its content lands in
an agent's context. A larger file is fetched with `save_to` (MCP `peer_file`,
`POST /api/mesh/{m}/ops/file`, `claunch mesh ops file … --save-to`): the
whole file, up to 1 GiB (`file_carry.TOTAL_MAX`), is written to that path on
the *caller's* machine and the reply carries `saved_to`, `size`, `sha256`
and `chunks` with no content.

- *Direction.* Only host → caller. Nothing writes to the host's disk.
- *Which files.* The same rule as the inline read: the host's
  `mesh_ops._sandbox` keeps the path inside the target session's checkout,
  and the member graph decides who may read whom. The board relay
  (`beads_relay`) still offers fixed operations only; a caller never names a
  path there.
- *Where it lands.* `save_to` must resolve under the calling session's
  working directory or its scratch directory (`$CLAUNCH_SCRATCH`); anything
  else is refused before any request is sent. `save_to` is resolved by the
  caller's daemon and never crosses the relay.
- *Authentication.* Each operation keeps its own path's checks: `peer_file`
  the link token (`_check_link_token`) and the member graph; `export.rows`
  the board relay's `allow_boards`. The shape adds none.
- *Pieces.* The caller's daemon (`file_carry.fetch_to`) asks
  `/peer/ops/file` with `offset`/`length`: first `offset 0, length 0`,
  answered with the file's `size`, `mtime_ns` and whole-file `file_sha256`;
  then pieces of at most 8 MiB (`file_carry.CHUNK_MAX`, about 10.7 MB on the
  wire once base64'd), each repeating `size` and `mtime_ns`. The host
  (`mesh_ops.read_chunk`) refuses a piece when the file's size or mtime has
  moved, and refuses a negative value, an offset past the end and a length
  over the piece cap. Offset and length are read positions only, never a
  command's argument. A file over the total cap is refused at the first
  answer, before any piece.
- *Whole or nothing.* Pieces are appended to a temporary file beside the
  target and renamed over it only when the joined bytes match `file_sha256`.
  A refused piece, a timed-out round trip (peer_http's 30 s) or a mismatch
  removes the temporary file. A same-size rewrite on a filesystem whose
  mtime does not move passes the per-piece check and is caught by the final
  digest.
- *Old hosts.* A host from before this change ignores `offset` and answers
  an inline read (cut at `max_bytes`, which the caller sets to 1). Its reply
  has no `offset`, and the caller answers "upgrade the host's daemon"
  without writing anything.

**The shared answer shape (`file_carry`).** `content` (UTF-8, or base64 for
bytes that are not text), `encoding`, `bytes`, `sha256` of the carried bytes,
and `format` (now 1; an answer without it is read as 1, one from a newer
format is refused). `file_carry.unpack` checks the length and digest, so a
cut answer is never written as if it were the file. `export.rows` (the
remote board export, docs/fleet.md) answers in this shape as one reply of up
to 64 MiB and is not split. A chunk answer is this shape plus `size`,
`mtime_ns`, `offset` and, on the head request only (offset 0, length 0),
`file_sha256` -- the host reads the whole file once per transfer. A request
whose `offset`, `length`, `size` or `mtime_ns` is not an integer is refused
(400) before the file is opened. The relay server's own
message size limit has not been measured; claunch-xd5bn.2 measures it.

**What is deliberately out.** Remote writes. Reading another machine's
board (the board is a repository file; a `doc` issue is still the way to
share a rule, and a member on the other machine still gets the bundle by
message — see the worker stance). Multi-hop: a member reads the checkouts of
members it is linked to, on daemons its daemon is linked to, and nothing
routes further. Mutual exclusion across meshes: each mesh has its own lock
table, so the same physical resource locked in two meshes is not exclusive —
`claunch lock ls` and the Window page's Locks section warn when one key is
held in more than one mesh at once (claunch-0fm1r.1).

## Addressing a peer, and knowing which daemon it is on (phase 13 — implemented)

Phase 12 left two rough edges that only show up once a mesh actually spans
two daemons.

**A peer is addressed by handle, session name, or both.** `resolve_peer`
tries a handle first, so no address that already worked changes meaning;
failing that it matches a member's *session* name, and the daemon to route to
is read off the member row rather than typed. This is the address a caller
usually has: a spawn, the board and a terminal all name sessions, while a
handle exists only inside the mesh and may differ from the session wearing
it. `<machine>/<session>` settles the one case the bare name cannot — two
daemons each running a session of that name — and the reply names the
`member`, `session` and `machine` it resolved to, so an address that reached
the wrong peer is visible in the answer instead of in the content.

**A delivered message says whether its sender shares your filesystem.** Each
entry in a delivery block now carries `machine:` — `local` when that member's
session runs on the reading daemon, the daemon's name followed by `(remote)`
when it does not. The block is composed on the recipient's daemon, so the
question is just `_is_local` asked about the sender; an external send (the
operator at the dashboard) has no member row and gets no line rather than a
guess. The distinction is the one a reader acts on before replying: a local
peer shares the checkout root, the git objects and the board, so a path or a
hash is enough, while a remote peer shares only the relay and has to be
handed `peer_file` / `peer_git` or a bundle. Same-daemon is the common case
and is written short, so what stands out in a batch is the sender that is
not.
