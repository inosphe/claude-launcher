"""The mesh half of claunch's MCP surface: talk to peers, and build the team.

The wire protocol lives in :mod:`claude_launcher.mcp_rpc`; this module is the
tools and what they do. Normally these are served alongside the cflow tools by
one ``claunch mcp`` process (see :mod:`claude_launcher.mcp_server`); the
standalone ``claunch mesh mcp`` entry point remains for installs written
before the servers were merged.

A convenience wrapper around the daemon's HTTP API for agents that prefer
tools over shell, in two groups:

- **Talking** — ``send``, ``members``, ``history``. Sending only: there is
  deliberately no ``recv``, because incoming messages are typed into the
  member's terminal by the daemon, so receiving needs no tool, no polling and
  no cooperation (the design's core invariant; see ``docs/mesh-design.md``).
- **Building** — ``spawn``, ``children``, ``kill``, ``connect``,
  ``disconnect``. A session can create further sessions, enrol them in its
  mesh, decide who they may talk to and end them when they are done. What it
  may spawn is capped by the ``spawn`` policy (see
  :mod:`claude_launcher.spawn`); which edges it may rewire and which sessions
  it may end are capped by the session tree — an agent touches only what it
  spawned.

The caller is identified by ``$CLAUNCH_SESSION`` — the env var every managed
session's children inherit — exactly like the CLI.
"""

from __future__ import annotations

import time
from urllib.parse import quote

from . import daemon_client, mcp_rpc
from claude_launcher import request_context

#: How often ``await_connect`` asks the daemon again. There is no deadline:
#: the call returns when the peer answers, however long that takes.
CONNECT_POLL_SECONDS = 2.0

TOOLS = [
    {
        "name": "urgent_send",
        "description": (
            "EXCEPTION path: send ONE message to ONE member you are not "
            "connected to (a handle in `mesh`, or a session name in any mesh "
            "on this daemon). Only a leader may call it; anyone else is "
            "refused. A reason (12+ characters) is required and is written "
            "into the audit record of both meshes, along with who sent it. "
            "It opens no connection, files no wire request, and takes no "
            "'*', selector or list; 3 per hour per sender, 1 per target per "
            "10 minutes. Use it only when the normal rules cannot serve and "
            "waiting would cost more than the exception: for a normal need, "
            "ask for a connection ('connect', 'wire_requests') instead."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mesh": {"type": "string", "description": "your own mesh"},
                "to": {
                    "type": "string",
                    "description": "ONE member handle, or a session name",
                },
                "body": {"type": "string", "description": "message text"},
                "reason": {
                    "type": "string",
                    "description": "why the normal connection rules cannot serve",
                },
                "target_mesh": {
                    "type": "string",
                    "description": "only if the target session is in several meshes",
                },
            },
            "required": ["mesh", "to", "body", "reason"],
        },
    },
    {
        "name": "send",
        "description": (
            "Send a message to mesh members. '*' broadcasts to every other "
            "connected member (and the result carries a BROADCAST advisory: "
            "each recipient spends a turn on it) — a worker's '*' is refused "
            "with the reason, so a worker names the handles it is for; "
            "'@in_review' addresses the "
            "members whose issue is in_review on your board. Delivery types "
            "the message into each recipient's "
            "terminal (remote members receive it over the relay). The result's "
            "`ack` field says how this mesh treats an ack: 'receipt' records it "
            "without typing it in, so a body sent as --type ack would never "
            "arrive (the send is refused; use --type say or fyi). The sender "
            "is this session ($CLAUNCH_SESSION) — join the mesh first with "
            "'claunch mesh join <mesh>'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mesh": {"type": "string", "description": "mesh name"},
                "to": {
                    "type": "string",
                    "description": (
                        "'*', an audience selector ('@in_review'), a member "
                        "handle, or comma-separated handles"
                    ),
                },
                "body": {"type": "string", "description": "message text"},
                "type": {
                    "type": "string",
                    "description": (
                        "message INTENT (not your role or a label): 'say' "
                        "(default) or 'ask' invite a reply; 'fyi' and 'ack' "
                        "do not — use them for status/acknowledgements so "
                        "peers don't reply-all"
                    ),
                },
                "reply_to": {
                    "type": "string",
                    "description": (
                        "id of the message this answers (ids appear in "
                        "delivery blocks and history)"
                    ),
                },
                "sections": {
                    "type": "object",
                    "description": (
                        "BATCH send: {handle: text} or {handle: {text, type}} "
                        "per-recipient addenda. 'body' becomes the shared "
                        "preamble; each recipient is delivered only body + "
                        "its own section (never another's instructions), and "
                        "the log keeps one composite message. Every section "
                        "key must be in 'to' (or covered by '*'), but not "
                        "every recipient needs a section: one without gets "
                        "the preamble ALONE as its whole message, so either "
                        "the preamble stands on its own or those handles do "
                        "not belong in 'to'. A section "
                        "'type' overrides the top-level intent for that "
                        "recipient — e.g. fyi for the peer who only needs to "
                        "know, ask for the one who must act."
                    ),
                },
            },
            "required": ["mesh", "to", "body"],
        },
    },
    {
        "name": "members",
        "description": (
            "List a mesh's members: handle, role, machine/session, "
            "reachability, pending message count — plus linked peer daemons "
            "and the relay connection state. Current members only unless "
            "'state' asks for others."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mesh": {"type": "string", "description": "mesh name"},
                "state": {
                    "type": "string",
                    "description": (
                        "which members to list (default 'current': running, "
                        "remote, held, delayed). 'all' adds the ended ones; "
                        "or one of running, remote, hold, delayed, failed, "
                        "killed, paused, archived, missing, comma-joined for "
                        "several"
                    ),
                },
            },
            "required": ["mesh"],
        },
    },
    {
        "name": "history",
        "description": "Recent messages in a mesh (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mesh": {"type": "string", "description": "mesh name"},
                "limit": {"type": "number", "description": "max messages (default 50)"},
            },
            "required": ["mesh"],
        },
    },
    {
        "name": "peer_file",
        "description": (
            "Read one file from another member's working directory — on this "
            "machine or, over the relay, on theirs. The path is confined to "
            "that session's checkout; the reply carries the content (cut at "
            "max_bytes, default 64K), its size, whether it was truncated, and "
            "the sha256 of the WHOLE file, and the member/session/machine it "
            "resolved to. To get a file larger than the inline cap, give "
            "save_to: the whole file (up to 1 GiB) is fetched in pieces and "
            "written to that path on YOUR machine (under your working "
            "directory or $CLAUNCH_SCRATCH), and the reply carries only "
            "saved_to, size and sha256 — no content. "
            "Name the member by handle OR by session name — "
            "the daemon to route to comes from the member row. Read-only. "
            "You must be connected to that member in the mesh (see "
            "'members' -> reachable)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mesh": {"type": "string", "description": "mesh name"},
                "member": {
                    "type": "string",
                    "description": (
                        "whose checkout to read — a handle, a member's "
                        "session name, or <machine>/<session> when two "
                        "daemons run a session of that name"
                    ),
                },
                "path": {
                    "type": "string",
                    "description": "file path, relative to that session's working directory",
                },
                "max_bytes": {
                    "type": "number",
                    "description": "cut the content after this many bytes (default 65536, max 1048576)",
                },
                "save_to": {
                    "type": "string",
                    "description": (
                        "write the whole file to this path on your machine "
                        "instead of returning its content (relative to your "
                        "working directory; must stay under it or "
                        "$CLAUNCH_SCRATCH)"
                    ),
                },
            },
            "required": ["mesh", "member", "path"],
        },
    },
    {
        "name": "peer_git",
        "description": (
            "One read-only git query in another member's checkout — on this "
            "machine or over the relay. op is one of status (porcelain, with "
            "branch line), diff (args: base, head, paths, stat, cached), log "
            "(args: n, range, paths — one line per commit: hash, author, "
            "date, subject), show (args: ref, stat), branch (list with HEAD "
            "marker and tip hash). Arguments are typed fields; there is no "
            "free option string and nothing that writes. A non-zero rc "
            "returns git's own message in output rather than failing."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mesh": {"type": "string", "description": "mesh name"},
                "member": {
                    "type": "string",
                    "description": (
                        "whose checkout to query — a handle, a member's "
                        "session name, or <machine>/<session> when two "
                        "daemons run a session of that name"
                    ),
                },
                "op": {
                    "type": "string",
                    "description": "status | diff | log | show | branch",
                },
                "args": {
                    "type": "object",
                    "description": (
                        "typed arguments for op: diff {base, head, paths[], stat, "
                        "cached}; log {n, range, paths[]}; show {ref, stat}; "
                        "status {paths[]}; branch takes none"
                    ),
                },
            },
            "required": ["mesh", "member", "op"],
        },
    },
    {
        "name": "lease",
        "description": (
            "A lock (잠금) shared with the mesh's members, also on other "
            "machines: acquire a named key for a TTL, renew it while you "
            "work, release it when done, list who holds what. The mesh's "
            "authority daemon is the single grantor, so two members cannot "
            "both hold a key. Every reply carries 'state' (held | queued | "
            "stalled | free | stale ...) and 'next': ONE sentence saying "
            "what to do now -- follow it. acquire on a key somebody else "
            "holds is NOT an error: without wait the reply has ok:false and "
            "held_by; with wait=true you join the key's FIFO queue "
            "(state 'queued', 'position') and a '[claunch lock]' notice is "
            "typed into your terminal when the key is yours -- do not poll. "
            "Every grant carries a 'token' that only grows; pass it to "
            "renew/release, and op=check tells whether it is still the "
            "current grant (fencing). A lock expires on its own (default 15 "
            "min, max 1 h; a 10-minute warning is typed first); renew "
            "before it does. on_expire: 'release' hands an expired key on, "
            "'stall' (default for ue-heavy@* keys) keeps it while the bound "
            "process (bind_pid) or window grant (bind_window_grant) still "
            "runs and asks the holder's parent to settle it; the parent "
            "settles with op=force_release. Keys are plain strings: "
            "'path:<file>', 'issue:<id>', 'integration:<branch>', "
            "'<resource>@<machine>' (the machine is recorded as the key's "
            "owner). The holder is always you (your handle in the mesh). "
            "Locks are per mesh: the same key in two meshes does not "
            "exclude each other."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mesh": {"type": "string", "description": "mesh name"},
                "op": {
                    "type": "string",
                    "description": (
                        "acquire (default) | renew | release | list | check | "
                        "force_release (the holder's parent only)"
                    ),
                },
                "key": {
                    "type": "string",
                    "description": "the lock key (for list: optional holder filter)",
                },
                "ttl": {
                    "type": "number",
                    "description": "seconds until the lock expires unless renewed (default 900, max 3600)",
                },
                "note": {
                    "type": "string",
                    "description": "what you are doing under it (shown to whoever is refused)",
                },
                "wait": {
                    "type": "boolean",
                    "description": "acquire: join the queue if the key is held (you are told when it is yours)",
                },
                "wait_ttl": {
                    "type": "number",
                    "description": "acquire with wait: seconds to stay in the queue (default and max 3600)",
                },
                "on_expire": {
                    "type": "string",
                    "description": "release | stall (default: stall for ue-heavy@*, else release)",
                },
                "bind_pid": {
                    "type": "integer",
                    "description": "the process doing the work under the lock (on this machine); a stall key waits for it",
                },
                "bind_window_grant": {
                    "type": "string",
                    "description": "a window grant id doing the work under the lock; a stall key waits for it",
                },
                "token": {
                    "type": "integer",
                    "description": "renew/release: the grant's token (a stale one is refused); check: the token to verify",
                },
                "reason": {
                    "type": "string",
                    "description": "force_release: why (shown to the holder)",
                },
            },
            "required": ["mesh"],
        },
    },
    {
        "name": "spawn",
        "description": (
            "Create a CHILD agent session on this daemon. THE way to make a "
            "session from inside one — 'claunch new-session' is the human's "
            "command and is refused here. The child inherits your harness, "
            "profile and working directory — you choose who it is, not what "
            "it runs — is recorded as yours, and lands in your mesh with you "
            "unless you say otherwise. It starts connected to YOU only: use "
            "'connect' to let it reach other members. Check what you may spawn "
            "with 'children' first (it also lists the workspaces you may send a "
            "child to, if any); limits come from the 'spawn' block in "
            "~/.claude-launcher/.claunch.yaml. There is no limit on how many "
            "children you may have. The depth limit is hard and does refuse. "
            "APPROVAL: a spawn waits for the person (claunch-iw5i8.16) -- the "
            "call returns at once with 'pending' and a request id, the person "
            "sees a card and approves, rejects, extends it or makes the session "
            "by hand in a form, and the outcome (with the created session's "
            "name) is typed into your terminal as a [claunch spawn-request] "
            "block. Made by hand, it may come back TOP-LEVEL instead of as "
            "your child (or the reverse): the block says which, and a "
            "top-level one is not in your 'children'. "
            "MEMORY: a create refused because the machine's memory is over "
            "its limit is not an error -- the same 'pending' reply comes back "
            "with 'memory_wait': true and a 'note'. It is created on its own "
            "when memory frees (the [claunch spawn-request] block says so), "
            "and the person can approve it at once, so do not spawn again for "
            "it and do not read the absence of a name as a failure. "
            "STARTING: a created child is answered at once ('launch': "
            "{'state': 'pending'}) -- its issue link, mesh join and run are "
            "arranged while it starts, so treat it as made and carry on. If "
            "that fails, the child is kept as a failed session and a "
            "[claunch spawn] block saying why is typed into your terminal. "
            "MODEL -- NAME ONE: pass 'model': 'large' (code changes, multi-step "
            "work), 'medium' (somewhat hard tasks) or 'small' (lookups, light "
            "chores) on every spawn when "
            "'children' lists 'model' under may_choose. A request with NO model "
            "(it means 'default'), 'default', 'xlarge' or an unverified model "
            "name needs the person's explicit approval: with no answer in 5 "
            "minutes it is CANCELLED and nothing is created. "
            "small/medium/large requests "
            "are created as asked even unanswered. If a [claunch spawn-request] "
            "block says your request was cancelled for its model, do not stop "
            "there: follow the block -- when models are open, call spawn again "
            "at once with the same fields plus 'model': 'large', 'medium' or "
            "'small' (the "
            "expected fix, not a duplicate); when they are shut "
            "(spawn.allow_args false), ask the person to approve. Otherwise do "
            "not spawn again for the same work while it waits; after a person's "
            "rejection, agree with them before retrying. A reviewer with "
            "small/medium/large is created at once. 'root' asks "
            "for a TOP-LEVEL session instead of a child (your profile and "
            "project, the project's default workspace, a fresh worktree); "
            "unanswered and permitted, it is created as your child. "
            "WHERE IT RUNS: 'workspace' names a registered DIRECTORY; a "
            "'worktree' is a git CHECKOUT of the repository in that directory, "
            "on a branch of its own. They are different answers and can be "
            "asked together — the checkout is cut inside the workspace, so "
            "moving a child to another repository AND giving it its own branch "
            "is 'workspace' plus 'worktree', never one in place of the other. "
            "WHICH BOARD: the child's board is the one in the directory it "
            "runs in, so 'issue' is looked up THERE — the id you wrote on "
            "your own board is not on the board of the workspace you are "
            "sending the child to, and the request is refused rather than "
            "started without its issue. A child sent to another project's "
            "directory is still FILED under your project unless you name its "
            "'project' too: name both, or the roster says one project while "
            "the checkout belongs to another. "
            "WHAT YOU CANNOT CHOOSE: 'profile', 'borrow', 'cwd', 'args' and "
            "'env' are honoured but not offered — the spawn block in "
            "~/.claude-launcher/.claunch.yaml is closed on them by default "
            "(spawn.allow_profile, allow_cwd, allow_args, allow_env), and a "
            "request that names one is refused, not quietly ignored. With no "
            "'profile' the child runs on YOURS (its harness too); for the model "
            "see MODEL above."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "session name (auto-generated if omitted)",
                },
                "root": {
                    "type": "boolean",
                    "description": (
                        "ask for a top-level session (no parent) instead of a "
                        "child; the person approves it, and with no answer it "
                        "is created as your child. A root ask runs on YOUR "
                        "profile (its harness and model): it does not carry "
                        "'harness', 'model', 'effort' or 'args', and its "
                        "worktree is always a fresh one, not a name you pick. "
                        "It cannot carry 'meshes' either — a root session "
                        "joins one mesh — and asking for both is refused "
                        "rather than silently dropping the list"
                    ),
                },
                "reason": {
                    "type": "string",
                    "description": (
                        "why this session: the person reads it on the approval "
                        "card (default: the first line of 'task')"
                    ),
                },
                "mesh": {
                    "type": "string",
                    "description": (
                        "mesh to enrol the child in. OMIT IT for the normal "
                        "case: the child joins the mesh you are in, and one "
                        "is opened for the two of you if you are in none, so "
                        "you can always reach each other. Only name a mesh to "
                        "put the child somewhere other than your own; '-' "
                        "skips a team mesh; the parent/child channel is still created. "
                        "Two facts about the normal case: in several meshes "
                        "the child joins the one you joined FIRST (your main "
                        "mesh), and when no mesh exists to join, one is opened "
                        "for the pair and the child lands in it as 'free-role' "
                        "whatever role you named — there is no team there to "
                        "hold a place in, and you are warned when it happens"
                    ),
                },
                "role": {
                    "type": "string",
                    "description": (
                        "the child's mesh role, which sets its stance — see "
                        "'claunch mesh roles MESH' for this mesh's vocabulary. "
                        "The child's mesh handle is always its session name "
                        "(a handle can no longer be chosen), so an omitted "
                        "role has nothing to be inferred from and falls back "
                        "to 'free-role'. Name it"
                    ),
                },
                "subroles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "further roles the child also answers for besides "
                        "'role' — a workflow's delegated decision, a "
                        "filter_roles check and the policy engine find it "
                        "under any of them, and each subrole's stance is "
                        "briefed after the primary's"
                    ),
                },
                "connect": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "extra member handles the child may message, besides "
                        "you. Everyone else in the mesh is cut off from it"
                    ),
                },
                "workflow": {
                    "type": "string",
                    "description": (
                        "a cflow workflow to start for the child, scoped to "
                        "its own session so the run is its work, not yours. "
                        "OMIT IT for the normal case: the child starts on the "
                        "workflow YOUR OWN run pairs children with "
                        "('default_child_cflow'; 'children' reports it as "
                        "child_cflow), and on none when your workflow pairs "
                        "with nothing or you are driving no run. Name one to "
                        "override that pairing; '-' gives the child no run "
                        "where the pair would have given it one — which is "
                        "what a 'reviewer' child usually needs: a run's "
                        "filter_roles admits only the roles it names "
                        "(improv-worker-v2 takes [worker]), so a pairing that "
                        "does not list the reviewer refuses to start on it. A cflow v2 workflow "
                        "is named the same way (or as v2:<name> when a v1 one "
                        "shares the name, or a .cflow2/generated/*.yaml path)"
                    ),
                },
                "context": {
                    "type": "string",
                    "description": "context string for that workflow run",
                },
                "cflow_inputs": {
                    "type": "object",
                    "description": (
                        "start inputs of a cflow v2 workflow that declares "
                        "'inputs:' (name -> value; e.g. {\"goal\": \"...\", "
                        "\"invariants\": [{\"text\": \"...\", \"probe\": \"cmd\"}]}). "
                        "Read the declaration with 'claunch cflow2 show <name>'. "
                        "A missing required input or an unknown name refuses the spawn"
                    ),
                },
                "task": {
                    "type": "string",
                    "description": (
                        "opening instruction typed into the child once it "
                        "has booted — what it is for, in its own words"
                    ),
                },
                "opening_contexts": {
                    "type": "array",
                    "description": (
                        "separate context items for the child, kept apart "
                        "from its task: an error log, a spec excerpt, notes. "
                        "Each is stored as its own file in the child's state "
                        "directory, and its opening lists them with how to "
                        "read them (MCP context_read / context_list). At most "
                        "20 items, 256 KiB each and 384 KiB together — attach "
                        "anything larger by path in the task instead"
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string", "description": "a short name, e.g. 'pytest failure log'"},
                            "text": {"type": "string", "description": "the item's content"},
                        },
                        "required": ["text"],
                    },
                },
                "issue": {
                    "type": "string",
                    "description": (
                        "an EXISTING board issue for the child, instead of "
                        "the fresh one its task would otherwise mint — read "
                        "off the board of the directory the child runs in, "
                        "which is YOURS unless 'workspace' moves it. What "
                        "that means is the daemon's call, not yours: an issue "
                        "nobody holds is assigned to the child, and one a "
                        "RUNNING session holds is only joined — the "
                        "assignment stays where it is, both sessions are told "
                        "about each other, and they settle ownership between "
                        "them. Hand a worker the issue you wrote for it "
                        "rather than letting it mint a duplicate"
                    ),
                },
                "prompt_packs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "prompt pack ids to put into the child's opening: "
                        "the copy installed in the workspace it will run in "
                        "(Settings > Install), else claunch's own. Packs its "
                        "role or subroles require, and the workspace's own "
                        "prompt (its packs headed 'delivery: always', unless "
                        "no_workspace_prompt), are added whether listed or not; a listed pack that exists in neither place "
                        "refuses the spawn, and so does an on-demand pack "
                        "(retrospective), which is sent later with "
                        "'claunch retro', never in an opening"
                    ),
                },
                "no_daemon_prompt": {
                    "type": "boolean",
                    "description": (
                        "leave this daemon's own prompt (see 'daemon_prompt') "
                        "out of the child's opening. Without it every child "
                        "gets that prompt, whatever its role"
                    ),
                },
                "no_workspace_prompt": {
                    "type": "boolean",
                    "description": (
                        "leave the workspace's own prompt (its packs headed "
                        "'delivery: always') out of the child's opening. "
                        "Without it every child created in that workspace "
                        "gets it"
                    ),
                },
                "issue_text": {
                    "type": "string",
                    "description": (
                        "what the child's NEW issue says, written here "
                        "instead of being read off its task. First line "
                        "becomes the title, the whole of it the goal — so "
                        "the board holds the specification while 'task' "
                        "holds only the first instruction, and the child is "
                        "told to go read the record. Cannot be combined with "
                        "'issue' or 'no_issue': those are the other two "
                        "answers to the same question and the request is "
                        "refused rather than one of them quietly dropped"
                    ),
                },
                "no_issue": {
                    "type": "boolean",
                    "description": (
                        "give the child no board issue at all — neither "
                        "minted nor adopted — AND tell it not to go looking "
                        "for one: its goal is the task you give it, and with "
                        "no task it waits for its user. Without this a child "
                        "with a task gets one minted for it"
                    ),
                },
                "no_issue_auto": {
                    "type": "boolean",
                    "description": (
                        "the other half of 'no_issue': mint and adopt "
                        "nothing, but tell the child to go to the board, "
                        "pick the open issue that fits and assign itself. "
                        "Use it for a child you are sending to work a queue "
                        "rather than a task you wrote. One switch used to "
                        "mean both of these and the child had to guess which "
                        "you meant"
                    ),
                },
                "issue_pending": {
                    "type": "boolean",
                    "description": (
                        "the child works an EXISTING issue you have not "
                        "named yet: nothing is minted or assigned, and it "
                        "waits until you send it the id, then records it "
                        "(a v2 run's start input 'issue') and takes it. "
                        "Without this a child with a task gets one minted "
                        "for it"
                    ),
                },
                "window_keepwarm": {
                    "type": ["boolean", "string"],
                    "description": (
                        "keep the child's prompt cache warm while it waits "
                        "on a windowed test: true/'on' or false/'off'. "
                        "Leave it out to take the child's template/profile "
                        "default. The daemon refuses any other value"
                    ),
                },
                "auto_key_switch": {
                    "type": "boolean",
                    "description": (
                        "when the key the child launched on hits a usage "
                        "limit, let the daemon restart it on another usable "
                        "key of the same profile pool and type 'continue'. "
                        "Leave it out to take the default"
                    ),
                },
                "notify_parent": {
                    "type": ["boolean", "string"],
                    "description": (
                        "whether this child's parent is told of the child's "
                        "stalled, error, gone, restarted and other declared "
                        "signals: true/'on' (the default) or false/'off'. "
                        "Off keeps the child's to_parent declaration but "
                        "sends none of its notices. The daemon refuses any "
                        "other value"
                    ),
                },
                "fork": {
                    "type": "boolean",
                    "description": (
                        "hand the child a COPY of YOUR OWN conversation, so "
                        "it starts knowing everything you know instead of "
                        "from the task line alone — useful when the context "
                        "is long and re-explaining it would lose detail. "
                        "Yours is untouched; the copy diverges from the "
                        "child's first word. Needs the Claude or Codex harness and a "
                        "conversation of your own ('children' lists 'fork' "
                        "in may_choose when you have one), and cannot be "
                        "combined with 'workspace', 'cwd' or 'worktree': "
                        "claude keeps transcripts per directory, so a child "
                        "started elsewhere would boot empty"
                    ),
                },
                "project": {
                    "type": "string",
                    "description": (
                        "file the child under a project other than yours "
                        "('children' lists them; default: yours). With no "
                        "'workspace' or 'worktree' beside it, the child "
                        "starts in that project's default workspace when it "
                        "has one. The label does NOT follow the directory: "
                        "sending a child to another project's 'workspace' "
                        "files it under YOUR project unless you name that "
                        "one here too, so name both"
                    ),
                },
                "workspace": {
                    "type": "string",
                    "description": (
                        "the DIRECTORY the child runs in: one of the "
                        "registered workspaces 'children' lists. A name, not "
                        "a path — an unregistered directory is refused, and "
                        "if nothing is registered there is nowhere to send it "
                        "and yours is inherited. This moves the child; it "
                        "does not give it a branch of its own — that is "
                        "'worktree'. It also moves the BOARD the child's "
                        "'issue' is looked up on, so an issue of your own "
                        "board is not found from a directory of another "
                        "project: pair the move with that project's name in "
                        "'project' and with an issue of that board"
                    ),
                },
                "worktree": {
                    "type": "string",
                    "description": (
                        "the git CHECKOUT the child works in: a second "
                        "checkout of the repository in its directory (its "
                        "'workspace', or your own when that is not moved), on "
                        "a branch of its own. Three kinds of value: 'auto' — "
                        "a NEW checkout of its own, named "
                        "<parent>-<child>-<stamp> by the daemon (what you "
                        "want when you do not need a particular name); "
                        "'none' — no checkout of its own, the child runs in "
                        "your directory (the same as leaving the field out); "
                        "any other word — the worktree of that name: one that "
                        "already exists is re-entered with its branch and "
                        "work intact, a name the repository does not have is "
                        "cut new. Use 'auto' (or a distinct name per child) "
                        "whenever you spawn more than one child that will "
                        "edit code — two agents in one checkout overwrite "
                        "each other's edits mid-edit, and children given the "
                        "SAME name share one checkout. Refused: '' and "
                        "true/false (as a string or a boolean, any case); "
                        "auto, none, true and false cannot name a worktree"
                    ),
                },
                "rebase_onto": {
                    "type": "string",
                    "description": (
                        "put the child's 'worktree' ON this branch — usually "
                        "the branch you are on. A NEW worktree is cut from it "
                        "instead of from the trunk (a nested worker's branch "
                        "then begins on yours, like a stacked pull request); "
                        "a REUSED one is rebased onto it before the child "
                        "starts. If that rebase cannot be done cleanly the "
                        "spawn is refused and nothing is created, so the child "
                        "never wakes up in a conflicted checkout. Omitted, a "
                        "child whose 'cflow_inputs' says 'relation: stacked' "
                        "is cut from the branch your own checkout is on when "
                        "you work in a linked worktree off the trunk, and the "
                        "tree record names it as the base. A child with no "
                        "'relation' or an empty one is cut from the trunk -- "
                        "only an explicit 'stacked' derives the parent branch "
                        "(claunch-7l7z7)"
                    ),
                },
                "branch_from": {
                    "type": "string",
                    "description": (
                        "start a NEW 'worktree' at this branch, commit or "
                        "other worktree's name (that worktree's checked-out "
                        "branch, committed work only) instead of the trunk. "
                        "Refused when the named worktree already exists and "
                        "together with rebase_onto, which is the field that "
                        "updates a REUSED one"
                    ),
                },
                "model": {
                    "type": "string",
                    "description": (
                        "the child's model -- name it: 'large' for code "
                        "changes and multi-step work, 'medium' for somewhat "
                        "hard tasks, 'small' for lookups and light chores. "
                        "Those three are "
                        "created even if the person does "
                        "not answer. Omitted, 'default', 'xlarge' or a model "
                        "name whose tier cannot be verified waits for the "
                        "person's approval and is CANCELLED unanswered after 5 "
                        "minutes. Presets resolve against the child's profile "
                        "and harness ('subagent' is also accepted). Gated by "
                        "spawn.allow_args"
                    ),
                },
                "effort": {
                    "type": "string",
                    "description": "the child's reasoning effort. Gated by spawn.allow_args",
                },
                "mcp_servers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "the MCP servers the child attaches (claude harness), "
                        "by name from the profile's mcpServers. Omitted "
                        "inherits the parent's selection or the profile's "
                        "default; [] means no MCP servers at all. Gated by "
                        "spawn.allow_args"
                    ),
                },
                "meshes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "further meshes to enrol the child in BESIDE 'mesh' "
                        "(claunch-lrdva): 'mesh' is still the child's main "
                        "team — it decides the handle, the role and the "
                        "briefing — and each name here adds a second "
                        "membership under the SAME handle and role. The rail "
                        "shows the extras as badges. 0..n names; leave the "
                        "key out for one team. Naming the mesh that 'mesh' "
                        "already holds is REFUSED rather than dropped "
                        "(claunch-lrdva.1): the daemon removes a repeat "
                        "silently, so the create would succeed and answer as "
                        "if both had landed. A name this daemon does "
                        "not know is refused before anything is created; a "
                        "join that fails for another reason (a taken handle, "
                        "a remote grant still pending) does NOT fail the "
                        "spawn — the child is created in its main mesh and "
                        "the answer carries a 'warnings' entry naming the "
                        "mesh that did not land. Naming 'meshes' without "
                        "'mesh' is refused: there would be no main team to "
                        "take the handle from. It cannot travel with 'root', "
                        "which is refused: a top-level session's spec carries "
                        "no secondary teams, so an approved root ask would "
                        "drop the list"
                    ),
                },
                "validate": {
                    "type": "boolean",
                    "description": (
                        "STEP 1 of the two-step spawn (claunch-lrdva): check "
                        "the request and create NOTHING. The answer carries "
                        "'warnings' and 'errors' instead of a session. Do "
                        "this first whenever you are unsure of the "
                        "arrangement — it is the same check the person's form "
                        "runs before it offers Create, and it costs nothing. "
                        "If both lists are empty, go straight to the normal "
                        "call (step 2 needs nothing special). If there are "
                        "warnings and you mean to proceed anyway, call again "
                        "without 'validate' and add 'ignore_warnings: true'. "
                        "If there are errors you cannot proceed at all — fix "
                        "what they name and check again"
                    ),
                },
                "ignore_warnings": {
                    "type": "boolean",
                    "description": (
                        "STEP 2 with the warnings acknowledged: create the "
                        "child even though 'validate' said something about "
                        "it. This is what makes a warning dismissible and an "
                        "error not — it exempts WARNINGS ONLY. An error (the "
                        "landing receiver could not be checked at all) is "
                        "still refused with this set, because 'nobody could "
                        "determine where this work lands' is not a fact to "
                        "push past. The answer echoes the warnings you "
                        "dismissed in a 'warnings_ignored' field, so the "
                        "record says the warning was seen and overridden"
                    ),
                },
            },
            "required": [],
        },
    },
    {
        "name": "children",
        "description": (
            "The sessions you spawned (and theirs), plus how many more you "
            "may spawn, which fields you are allowed to choose, the "
            "registered workspaces (directories) you may send a child to — a "
            "worktree is a checkout inside one, not another name for it, and "
            "spawn asks for it separately — "
            "'child_cflow' — the workflow your next child starts on if you "
            "spawn without naming one ('' = none) — and the meshes this "
            "daemon could put a child in BESIDE its main one, as 'meshes' "
            "({name, project, member_count, joined, handle}), the exact "
            "names 'spawn''s 'meshes' accepts. 'parent_meshes' is where YOU "
            "are a member: an extra is usually a team you already work in, "
            "and 'joined' repeats that per row. Call this before spawning "
            "rather than provoking a refusal. 'blocked_by' is what actually "
            "refuses. The answer leaves out the "
            "long catalogues -- 'meshes', 'profile_options', "
            "'profile_selectors' -- and names them in 'omitted': pass "
            "full=true for them (before naming 'meshes' or a profile "
            "selector on spawn). It also lists every live or held child but "
            "only the newest few exited ones ('exited_total' counts all, "
            "'exited_omitted' the ones left out), and 'descendants_total' "
            "counts the whole subtree instead of repeating its names; an "
            "exited child's own children come as 'children_count', and "
            "'live_descendants' names the running ones below your direct "
            "children. A name missing from the list may be an exited child "
            "left out: pass child=<name> for that one row's state, or "
            "full=true for every row and the 'descendants' list. A held "
            "child reads status 'held' with asleep=true: it is asleep, not "
            "ended -- its program was stopped, its conversation, run and "
            "worktree are kept, and 'wakes_on' says what brings it back (a "
            "mesh message, unless the hold is pinned). Do not re-assign its "
            "work or spawn a replacement for it."
        ),
        "inputSchema": {"type": "object", "properties": {
            "child": {"type": "string",
                      "description": "one direct child's name: answer with just that "
                                     "child's row (found or not), even when the brief "
                                     "answer left it out"},
            "full": {"type": "boolean",
                     "description": "the unabridged answer: the catalogues the brief one leaves out "
                                    "(meshes, profile_options, profile_selectors), every exited "
                                    "child and the descendants list (default false)"},
        }, "required": []},
    },
    {
        "name": "daemon_prompt",
        "description": (
            "This daemon's own prompt: one text the daemon instance you run "
            "under gives EVERY session it starts, whatever the role, as the "
            "first prompt pack of the opening (a session's creator can untick "
            "it). It is daemon configuration, not source code: a file in this "
            "daemon's state directory that no other daemon reads. 'get' (the "
            "default) returns its path, text and size; 'set' with 'text' "
            "replaces it -- an empty text turns it off. Every set keeps the "
            "text it replaced beside the file and logs who wrote it, and it "
            "reaches only sessions created after it, so change it for a rule "
            "every future session should follow, not for this session's task"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["get", "set"]},
                "text": {
                    "type": "string",
                    "description": "the whole new prompt, for 'set'",
                },
            },
            "required": [],
        },
    },
    {
        "name": "rebrief",
        "description": (
            "Re-read this session's own briefing, composed fresh from the "
            "daemon: mesh memberships and current roster, replies you owe, "
            "the cflow run you drive, your parent and children, and your "
            "recorded opening task. Call it whenever your context was "
            "compacted or cleared and the state of your session is no longer "
            "in it — the result is the current truth, not a summary of what "
            "you used to know. Pass 'id' to pull back ONE block by the content "
            "id it was given with (your opening task, your binding stance): a "
            "session reminders name those ids, and an id you cannot find attached "
            "to its text anywhere in this conversation is the signal that your "
            "context no longer holds it. Pass 'pack' to load the guidance of a "
            "claunch tool family (an mcp-* prompt pack: mcp-threads, mcp-qa, "
            "mcp-sim) before you first use it, when your opening does not "
            "carry it -- whether or not it was ticked at creation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {
                    "type": "string",
                    "description": (
                        "content id of one block to recall, as printed next "
                        "to the text when you were given it. Omit for the "
                        "whole briefing."
                    ),
                },
                "pack": {
                    "type": "string",
                    "description": (
                        "an mcp-* prompt pack id to load, e.g. mcp-qa. "
                        "Returns its text with the text id it is known by"
                    ),
                },
            },
            "required": [],
        },
    },
    {
        "name": "kill",
        "description": (
            "Ask to end a session you spawned (or one of its descendants) "
            "and give its slot back — the counterpart of 'spawn'. Nothing is "
            "ended by this call: it files a request the user answers on the "
            "web UI's notification card (claunch-5aysr), with no deadline. "
            "The reply says pending with the request id; do not wait in a "
            "loop or call it again — when the user answers, a '[claunch "
            "kill-request <id>]' block is typed into your terminal. 'reason' "
            "is what the user decides on: say why the child is finished. A "
            "quick-fork (opened by the user from a session) is refused: it "
            "is the user's and ends when they merge it. Reviewers a workflow "
            "spawned are ended by the workflow itself; ask here only for one "
            "the workflow left alive (improv-worker-v2's auto-release names "
            "it). A "
            "peer is refused "
            "and so are you: authority runs down the tree only. Use it when "
            "a child's work is done, not to silence one you have stopped "
            "reading — a child you never message is cost either way, but "
            "ending one mid-task loses whatever it had not reported. Its "
            "mesh row stays, reading 'exited', and it can be respawned by an "
            "operator until somebody clears it. Calling it again on a child "
            "that has already exited changes nothing and says so, so a retry "
            "is safe; dropping the record is the operator's. A child holding "
            "active beads issues is not cut off at once: the daemon first "
            "types a wind-down block into it (settle the board — in_review "
            "with evidence, or a HANDOFF comment), waits for that turn (a "
            "bounded grace), then terminates; the reply says winding_down. "
            "Once it has exited, its in_progress issues go back to open with "
            "a SESSION ENDED comment, ready to reassign. A child whose cflow "
            "run already stands on its end decision (an ask or user choice "
            "with an 'end' option, e.g. improv-worker-v2's end-decision) is "
            "not filed as a kill: the user is asked on the dashboard to "
            "answer 'end', which ends it through its workflow; the reply "
            "says end_requested (claunch-g08xz.1). 'skip_end_decision: "
            "true' files the plain kill request instead, and so does "
            "'force: true'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {
                    "type": "string",
                    "description": (
                        "the child's session name, as 'children' lists it "
                        "(the session name, not its mesh handle)"
                    ),
                },
                "force": {
                    "type": "boolean",
                    "description": (
                        "skip the graceful terminate. Default false, which "
                        "lets the harness shut itself down; force only after "
                        "a graceful end has visibly failed to take. A forced "
                        "kill also skips the end decision and the wind-down"
                    ),
                },
                "reason": {
                    "type": "string",
                    "description": (
                        "why the child should end (its work is reported, "
                        "where), shown to the user on the approval card"
                    ),
                },
                "skip_end_decision": {
                    "type": "boolean",
                    "description": (
                        "file a kill request even when the child's run "
                        "stands on its end decision (default false: the user "
                        "is asked to answer 'end' there instead)"
                    ),
                },
            },
            "required": ["session"],
        },
    },
    {
        "name": "resume_session",
        "description": (
            "Ask the user to bring an EXITED session back (claunch-yjhgx): "
            "the session is relaunched on its own conversation, as the "
            "operator's Respawn button does. Nothing is relaunched by this "
            "call. It files a request that the user answers on the web UI's "
            "notification card, the same kind of approval a daemon restart "
            "waits for, and there is no deadline: it waits until a person "
            "approves or rejects it. Do not wait in a loop or call it again "
            "to check. When the user answers, a '[claunch resume-request "
            "<id>]' block is typed into your terminal. 'reason' is the whole "
            "basis the user decides on: say what you need that session for "
            "and why a running session cannot do it. Any exited session may "
            "be named. A running or held session is refused (message it "
            "instead), and so is a target that already has a pending "
            "request. With 'request' alone it reads one of your requests; "
            "add 'withdraw: true' to take it back."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {
                    "type": "string",
                    "description": (
                        "the exited session to resume, by session name "
                        "(not mesh handle)"
                    ),
                },
                "reason": {
                    "type": "string",
                    "description": (
                        "why it should come back, shown to the user on the "
                        "approval card; required when filing"
                    ),
                },
                "request": {
                    "type": "string",
                    "description": (
                        "an existing request id: read it (or withdraw it "
                        "with 'withdraw') instead of filing a new one"
                    ),
                },
                "withdraw": {
                    "type": "boolean",
                    "description": "with 'request': take your pending request back",
                },
            },
            "required": [],
        },
    },
    {
        "name": "fleet_propose",
        "description": (
            "Propose a Fleet launch to the user (claunch-9t953). You cannot "
            "launch a fleet yourself (fleet.launch is the person's); this "
            "files a proposal that reaches the user as a notification card "
            "and a thread message with the same id. Opening either shows the "
            "#/fleet launch form as a popup, prefilled with your values; the "
            "user edits and launches it, or declines it. Nothing is created "
            "by this call and there is no deadline: it waits until the user "
            "answers. Do not poll or call it again to check. The outcome is "
            "typed into your terminal as a '[claunch fleet-proposal <id>]' "
            "block (launched with the session names, or declined). 'preset' "
            "is a saved or built-in preset name; 'launch' is the launch body "
            "the Fleet launch tab sends (task, workspace, project, mesh, "
            "name, prefix, params {<param>: count}, profiles {<group or "
            "handle>: profile}, models {...}, default_profile, and inputs "
            "{<name>: value} for the inputs the preset declares). Every one "
            "of those fields, inputs included, prefills the form the user "
            "opens. The body is checked now as the start button would check "
            "it (claunch-ijzb9): a missing required input, an input the "
            "preset does not declare, a choice input whose value is not a "
            "candidate on the workspace's board, and a failed preflight "
            "check are refused (400) with the field or check named; a choice "
            "input given a candidate's issue id (a milestone epic id for "
            "'epic') is replaced by that candidate's value and reported in "
            "'resolved'. The milestone preset takes only 'epic': its test "
            "command and branches are the epic's (claunch-dwwyx). Read the preset's inputs and their candidates first "
            "(GET /api/fleet/presets, POST /api/fleet/inputs). A new proposal for the same preset replaces your pending one. "
            "With 'proposal' alone it reads one of your proposals."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "preset": {"type": "string",
                           "description": "the preset to launch, by name"},
                "launch": {
                    "type": "object",
                    "description": (
                        "the launch values to prefill the form with: task "
                        "(required unless the preset declares inputs), "
                        "inputs {<name>: value} for a preset's declared "
                        "inputs (prefilled like the rest; a choice input "
                        "takes a candidate's value, e.g. the milestone spec name for 'epic'), "
                        "workspace, project, mesh, name, prefix, params, "
                        "profiles, models, default_profile"
                    ),
                },
                "reason": {
                    "type": "string",
                    "description": (
                        "why this fleet, shown to the user on the card and "
                        "in the thread; required when filing"
                    ),
                },
                "proposal": {
                    "type": "string",
                    "description": "an existing proposal id: read it instead of filing",
                },
            },
            "required": [],
        },
    },
    {
        "name": "human_steps",
        "description": (
            "Read a Fleet launch's human steps (claunch-f92qg) -- today the "
            "milestone's 「한 판 확인」 play check -- as the one record the "
            "dashboard's Fleet card draws: integration branch and HEAD, master "
            "HEAD, closed and split scopes, the check items, the build state "
            "('not-run' is never a pass), the landing mode, the approval and "
            "the result (landed sha, or LAND FAILED and why). No arguments: "
            "every launch's steps. 'launch': that launch's. 'launch' + "
            "'check': one step. Add 'post': true to post the step as an "
            "approval card into your session's thread (once per step and "
            "HEADs; refused when nothing awaits a person). There is no way "
            "to approve or report a problem here: approval is a person's, "
            "pressed on the dashboard's Fleet card behind the login; this "
            "tool, the shell CLI and any token-authenticated call are "
            "refused there. Closing the check chore approves nothing."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "launch": {"type": "string", "description": "a fleet launch id (fl-...)"},
                "check": {"type": "string", "description": "the check chore's issue id"},
                "post": {"type": "boolean",
                         "description": "with launch + check: post the approval card"},
            },
            "required": [],
        },
    },
    {
        "name": "fleet_proposal_withdraw",
        "description": (
            "Take back one of your pending Fleet launch proposals "
            "(fleet_propose): its card and thread message close and nothing "
            "is launched. A proposal the user already launched or declined "
            "is refused (409)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "proposal": {"type": "string",
                             "description": "the id fleet_propose returned (fp-...)"},
            },
            "required": ["proposal"],
        },
    },
    {
        "name": "handoff",
        "description": (
            "Hand what THIS session did to another session, then end this "
            "session — the way back from a quick-fork, and the way out of "
            "any session whose work someone else should carry on. 'text' is "
            "the report, in your words: what changed, files and commits, "
            "decisions taken, what is still open, and (for a handoff) where "
            "it all is and how to pick it up. The daemon types it into the "
            "target as a fenced block and only THEN ends this session, so a "
            "delivery that fails keeps you alive and says so — call again "
            "or pick another target. A quick-fork (your opening carries a "
            "'--- forked from here ---' marker naming the origin) needs no "
            "'to': the wrap-up goes back to the origin, or to the nearest "
            "live session above it when the origin has ended. With none "
            "live the reply has 'undelivered': true -- the text was saved "
            "(its 'note' says where), this session was NOT ended, and you "
            "tell the user. A quick-fork calls this only after a 'MERGE "
            "requested' block from the operator arrives (unless its marker "
            "says it may merge on its own); before that the daemon refuses "
            "it. Any other session "
            "names its target with 'to'. Do not call this before the work is "
            "done: the text is the only thing of this session that survives."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "the wrap-up or handoff, as markdown",
                },
                "to": {
                    "type": "string",
                    "description": (
                        "the session to hand off to (its session name). "
                        "Omit in a quick-fork: the merge goes to the origin "
                        "(or the nearest live session above it)"
                    ),
                },
            },
            "required": ["text"],
        },
    },
    {
        "name": "deep_think",
        "description": (
            "Ask YOURSELF a question and have a copy of you answer it, so the "
            "exploration costs the copy's context instead of yours. 'ask' "
            "quick-forks this session (the copy holds your whole conversation "
            "up to now, so the question may lean on it), puts the question on "
            "top, and RETURNS AT ONCE with an id: the answer is NOT in the "
            "reply. It arrives LATER, typed into your terminal as a fenced "
            "'claunch deep-think: ANSWER from <id>' block that starts a new "
            "turn. So do not wait, sleep or poll for it, and do not redo the "
            "same exploration meanwhile: carry on with other work, or end "
            "your turn. Good for code exploration and deep reasoning whose "
            "path you do not need to read, only its conclusion. The copy "
            "stands in YOUR checkout and may edit; it tells you what it "
            "changes with notes (op 'notify', typed into your terminal) "
            "before the answer. Optional 'model'/'effort' run the copy "
            "differently (the spawn policy decides whether you may). Past "
            "its deadline you are asked to 'extend' or 'cancel'; say "
            "neither and it is asked for what it has, then ended. 'status' "
            "lists your running questions; 'cancel' ends one unanswered. "
            "Inside a copy, 'notify' is how you tell the asker, and the "
            "answer goes in with the 'handoff' tool, not here."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {
                    "type": "string",
                    "enum": ["ask", "status", "cancel", "extend", "notify"],
                    "description": "what to do; default 'ask'",
                },
                "question": {
                    "type": "string",
                    "description": (
                        "ask: the question, stated so it can be answered "
                        "without asking you back -- what you want to know, "
                        "where to look, and what shape the answer should take"
                    ),
                },
                "model": {
                    "type": "string",
                    "description": "ask: the model the copy runs on (default: yours)",
                },
                "effort": {
                    "type": "string",
                    "description": "ask: the reasoning effort the copy runs at (default: yours)",
                },
                "minutes": {
                    "type": "number",
                    "description": (
                        "ask: how long before you are asked to extend or "
                        "cancel (default daemon.deep_think_timeout, 30 min); "
                        "extend: how much more time from now"
                    ),
                },
                "id": {
                    "type": "string",
                    "description": "cancel/extend: the question's id, as 'ask' or 'status' gave it",
                },
                "text": {
                    "type": "string",
                    "description": "notify (inside a copy): the note for the asker -- which files and why",
                },
            },
            "required": [],
        },
    },
    {
        "name": "detach",
        "description": (
            "End the parent/child relation between a session you spawned (or "
            "a descendant of one) and its parent: it becomes a root. A direct "
            "parent and child may message each other whatever mesh or project "
            "they are in; after a detach they are an ordinary pair, so the "
            "private channel the daemon opened for them is cut. Its own "
            "children stay under it. There is no re-attach tool."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {
                    "type": "string",
                    "description": (
                        "the session to detach, as 'children' lists it (the "
                        "session name, not its mesh handle)"
                    ),
                },
            },
            "required": ["session"],
        },
    },
    {
        "name": "reparent",
        "description": (
            "Move a session you spawned (or a descendant of one) — with its "
            "whole subtree — under another session you command, or under "
            "yourself. This is how a lead hands the workers of one crowded "
            "domain to a nested worker it spawned for that domain: that worker "
            "then collects their branches and requests integration once. The "
            "moved session keeps its terminal, conversation, mesh handle and "
            "cflow run; what changes is who it reports to — so TELL IT, its "
            "own briefing still names you. Its edge to the new parent is "
            "opened in every mesh the two share; its edge to you is left for "
            "you to cut (disconnect) or keep. Refused when it would make a "
            "cycle, hang a subtree from an exited session, or push any moved "
            "session past spawn.max_depth."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {
                    "type": "string",
                    "description": (
                        "the session to move, as 'children' lists it (the "
                        "session name, not its mesh handle)"
                    ),
                },
                "parent": {
                    "type": "string",
                    "description": (
                        "its new parent's session name — yourself, or a "
                        "session you spawned (or a descendant of one)"
                    ),
                },
            },
            "required": ["session", "parent"],
        },
    },
    {
        "name": "adopt",
        "description": (
            "Ask for a session OUTSIDE your own subtree — under another "
            "parent, under an exited one, or top-level — to become your child, "
            "with its whole subtree (claunch-v5cav.2). Nothing moves on this "
            "call: it files a request the user answers on the web UI's "
            "notification card, and the request waits with no deadline. The "
            "reply says pending with the request id; do not wait in a loop "
            "or call it again — when the user answers, a '[claunch "
            "adopt-request <id>]' block is typed into your terminal. On "
            "approval the move is the operator's reparent (refused if it "
            "would make a cycle, or push a session past spawn.max_depth) and "
            "your edge to it is opened in every mesh you share; the moved "
            "session and its former parent are told. Its cflow run is not "
            "changed — relation and landing target included — so tell it "
            "what you want from it. 'reason' is what the user decides on: "
            "say why it should report to you. Refused for yourself, for a "
            "session already under you (use 'reparent', which needs no "
            "approval), for one above you, an exited one, or a quick-fork. "
            "Asking again for the same target returns the same request. "
            "A session on ANOTHER host (a remote member of a mesh you are in, "
            "claunch-oyrb6.2): the request is relayed to its daemon and the "
            "user on THAT host answers on its card; approved, it records you "
            "as its remote parent, but its parent gates still go to a person "
            "there and its run events are not relayed to you yet (epic "
            "claunch-oyrb6). Give 'mesh' when it is a remote member of more "
            "than one of your meshes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {
                    "type": "string",
                    "description": (
                        "the session to adopt (its session name, not its mesh "
                        "handle)"
                    ),
                },
                "reason": {
                    "type": "string",
                    "description": "why it should become your child — the user reads this on the card",
                },
                "mesh": {
                    "type": "string",
                    "description": (
                        "only for a session on another host that is a remote "
                        "member of several of your meshes: the mesh to relay "
                        "the request through"
                    ),
                },
            },
            "required": ["session"],
        },
    },
    {
        "name": "connect",
        "description": (
            "Let two members of a mesh message each other. At least one of "
            "them must be a session you spawned (or a descendant of one) — "
            "you wire up your own team, not somebody else's. This is also "
            "how a wire request is GRANTED: if either member was refused a "
            "send to the other, connecting them answers that and tells the "
            "requester ('wire_requests' lists what is waiting)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mesh": {"type": "string", "description": "mesh name"},
                "a": {"type": "string", "description": "one member handle"},
                "b": {"type": "string", "description": "the other member handle"},
            },
            "required": ["mesh", "a", "b"],
        },
    },
    {
        "name": "disconnect",
        "description": (
            "Stop two members of a mesh from messaging each other. Same "
            "restriction as 'connect'. Sends across a cut pair are refused — "
            "there is no routing around it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mesh": {"type": "string", "description": "mesh name"},
                "a": {"type": "string", "description": "one member handle"},
                "b": {"type": "string", "description": "the other member handle"},
            },
            "required": ["mesh", "a", "b"],
        },
    },
    {
        "name": "wire_requests",
        "description": (
            "Members that tried to message a peer they are not connected to "
            "and are waiting on your decision. Each row says who asked, for "
            "whom, and how many times. GRANT one with 'connect' — that is "
            "the whole answer, and the requester is told. Say no with "
            "'decline' here plus a 'reason': a decline is final and is "
            "carried into the refusal the requester gets if it asks again, "
            "so it costs no further messages. Leaving one open is the answer "
            "that costs you every later round, because the pair then has "
            "nowhere to settle their disagreement except through you."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mesh": {"type": "string", "description": "mesh name"},
                "state": {
                    "type": "string",
                    "description": "filter: open (default view), granted, declined",
                },
                "decline": {
                    "type": "string",
                    "description": (
                        "answer this pair with no: two handles, "
                        "comma-separated (e.g. 'w1,w2')"
                    ),
                },
                "reason": {
                    "type": "string",
                    "description": (
                        "why you declined — the requester is shown it, so "
                        "say what to do instead of asking again"
                    ),
                },
            },
            "required": ["mesh"],
        },
    },
    {
        "name": "join",
        "description": (
            "Join this session to a mesh as a member. A session on this "
            "daemon joins at once, under its session name as its handle (a "
            "handle can no longer be chosen); name the 'role', or it is "
            "'free-role'. Joining a mesh that "
            "lives on another machine (a 'name@machine' address) without a "
            "'code' waits for that mesh's owner to approve — the answer then "
            "says so and carries the request id. Join first: 'connect_request' "
            "and 'await_connect' need you to be a member."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mesh": {"type": "string", "description": "mesh name"},
                "role": {"type": "string", "description": "optional role"},
                "code": {
                    "type": "string",
                    "description": "invite ticket for a mesh on another machine",
                },
            },
            "required": ["mesh"],
        },
    },
    {
        "name": "connect_request",
        "description": (
            "Ask to message a member you are not connected to, before you have "
            "anything to send. Files the same request a refused send files; the "
            "mesh's approver is told and answers by connecting you (granted) or "
            "declining with a reason. Returns the pair's standing at once. Both "
            "of you must be members. Follow it with 'await_connect'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mesh": {"type": "string", "description": "mesh name"},
                "peer": {"type": "string", "description": "the member's handle"},
            },
            "required": ["mesh", "peer"],
        },
    },
    {
        "name": "await_connect",
        "description": (
            "Wait for the answer to a 'connect_request' to the member 'peer'. "
            "Blocks until the approver connects you ('connected'), declines "
            "('declined', with the reason) or cuts an edge that was granted "
            "('cut'). There is no deadline: a decision that takes a day keeps "
            "this call open for a day. Needs a request filed first."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mesh": {"type": "string", "description": "mesh name"},
                "peer": {"type": "string", "description": "the member's handle"},
            },
            "required": ["mesh", "peer"],
        },
    },
    {
        "name": "loops",
        "description": (
            "What this session is waiting on -- its open loops. Stored "
            "entries (yours, and the mesh's own for a send it refused for a "
            "full inbox) plus the replies you are owed on messages you sent. "
            "A re-briefing after /compact or /clear carries the same list, "
            "so a wait recorded here survives your context; one that lives "
            "only in your conversation does not. STALE marks a loop past its "
            "horizon: renew it with loop_add or end it with loop_close."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "all": {
                    "type": "boolean",
                    "description": "include closed entries",
                },
            },
        },
    },
    {
        "name": "loop_add",
        "description": (
            "Record something you are waiting on, so it is handed back to "
            "you after a context loss: 'what' you wait for, 'resume_when' "
            "the condition that ends the wait, 'then' what you will do. Use "
            "it the moment a wait begins that a later turn must pick up -- "
            "a peer's answer, a window that must open, a re-send a refusal "
            "made you postpone. Same 'key' while open updates that entry "
            "instead of adding a second."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "what": {"type": "string", "description": "what is waited on"},
                "resume_when": {
                    "type": "string",
                    "description": "the condition that ends the wait",
                },
                "then": {
                    "type": "string",
                    "description": "what to do once it ends",
                },
                "refs": {
                    "type": "object",
                    "description": (
                        "ids the wait is about: issue, message, session, mesh"
                    ),
                },
                "key": {
                    "type": "string",
                    "description": "dedupe key: re-adding while open updates in place",
                },
                "expires_in": {
                    "type": "number",
                    "description": (
                        "seconds until the loop counts as stale (default 6h)"
                    ),
                },
            },
            "required": ["what"],
        },
    },
    {
        "name": "loop_close",
        "description": (
            "End one open loop by id, with an optional 'note' on how it "
            "resolved. The 'loops' tool prints every id this accepts, "
            "including the reply: waits read off the mesh's response "
            "watches -- closing one of those deletes the watch, which stops "
            "the response nudge and drops the line from the re-briefing. "
            "Close a loop when its wait ends; a loop nobody closes turns "
            "STALE and keeps asking to be judged."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "the loop id"},
                "note": {"type": "string", "description": "how it resolved"},
            },
            "required": ["id"],
        },
    },
]


class MeshMcpError(Exception):
    pass


def _client():
    client, why = daemon_client.connect_with_diagnosis()
    if client is None:
        reason = daemon_client.unreachable_reason(why)
        if not daemon_client.is_absent(why):
            # The agent reading this is the caller that matters most: told
            # "not running", it starts a daemon, and told nothing it retries
            # blind. A send that silently needed a retry once let a window
            # declaration land 22s late. So say which of the two it is, and
            # what the right next move actually is.
            raise MeshMcpError(
                f"the claunch {reason} -- this is NOT a report that the "
                f"daemon is gone, so do not start one; call again and act "
                f"only on what the retry returns"
            )
        raise MeshMcpError(
            f"the claunch {reason}. A session does not start the daemon "
            f"(claunch-19liw.2.1): ask the user to run 'claunch daemon start'"
        )
    return client


def _session() -> str:
    """The calling session's name — the identity every write-side tool needs."""
    sender = request_context.getenv("CLAUNCH_SESSION")
    if not sender:
        raise MeshMcpError(
            "no $CLAUNCH_SESSION — this tool only works inside a managed "
            "claunch session"
        )
    return sender


#: What ``children`` leaves out unless asked (claunch-2ybw3.5): catalogues
#: of every mesh on the daemon and every profile choice, which together were
#: most of a 23K-character answer and are needed only to name an extra mesh or
#: a profile on a spawn.
CHILDREN_CATALOGUES = ("meshes", "profile_options", "profile_selectors")


#: How many exited children the brief ``children`` answer still lists
#: (claunch-trh9f.14): the newest, because a parent looks for the child it
#: just ended. The rest are counted in ``exited_omitted``; ``full=true``
#: returns every row.
CHILDREN_EXITED_KEEP = 5

#: The most running descendants (below the direct children) the brief answer
#: names; past it the names stop and ``live_descendants_total`` gives the count.
CHILDREN_LIVE_NAMES_MAX = 20


#: The note a children answer carries when one of its rows is held
#: (claunch-8f6s2).
CHILDREN_HELD_NOTE = (
    "a child with status 'held' is asleep, not ended: its program was "
    "stopped and its conversation, run and worktree are kept. 'wakes_on' "
    "says what brings it back -- for an idle or delayed hold a mesh message "
    "(send) wakes it and is delivered once it is up. Keep its work with it."
)


def _held_row(row):
    """A held child's row as the MCP answer shows it (claunch-8f6s2).

    The daemon's ``status`` is the process's word, ``exited``, which a parent
    read as "ended" (th-16de28: a scheduler offered to replace an idle-held
    worker). Here the row says ``held`` and ``asleep``, keeps the process's
    word as ``process`` and lifts ``wakes_on`` from the daemon's ``hold``
    object. Any other row is returned as it is."""
    if not isinstance(row, dict) or not row.get("held"):
        return row
    hold = row.get("hold") if isinstance(row.get("hold"), dict) else {}
    out = dict(row)
    out["process"] = row.get("status")
    out["status"] = "held"
    out["asleep"] = True
    out["wakes_on"] = hold.get("wakes_on") or (
        "a mesh message (send) wakes it; it is delivered once the session is up")
    return out


def _mark_held(res):
    """``res`` with every held child row shown by :func:`_held_row`, and the
    note that says what ``held`` means when one is there."""
    if not isinstance(res, dict) or not isinstance(res.get("children"), list):
        return res
    rows = [_held_row(r) for r in res["children"]]
    out = dict(res, children=rows)
    if any(isinstance(r, dict) and r.get("asleep") for r in rows):
        out["held_note"] = CHILDREN_HELD_NOTE
    return out


def _one_child(res, child):
    """One named child's row, whether or not the brief answer lists it."""
    if not isinstance(res, dict):
        return res
    for row in res.get("children") or []:
        if isinstance(row, dict) and row.get("name") == child:
            row = _held_row(row)
            out = {"session": res.get("session"), "child": row}
            if row.get("asleep"):
                out["held_note"] = CHILDREN_HELD_NOTE
            return out
    below = child in (res.get("descendants") or [])
    return {"session": res.get("session"), "child": None, "name": child,
            "found": False,
            "note": ("a deeper descendant, not your direct child: read it with "
                     "'sessions' or ask its parent" if below
                     else "not in your subtree")}


def _brief_children(res):
    if not isinstance(res, dict):
        return res
    omitted = [k for k in CHILDREN_CATALOGUES if k in res]
    out = {k: v for k, v in res.items() if k not in CHILDREN_CATALOGUES}
    rows = out.get("children")
    if isinstance(rows, list):
        # A held child has no process but its run is live: it stays with the
        # live ones. Rows come oldest first, so the newest are the last.
        def ended(row):
            return (
                isinstance(row, dict)
                and row.get("status") == "exited"
                and not row.get("held")
            )

        exited = [r for r in rows if ended(r)]
        cut = max(0, len(exited) - CHILDREN_EXITED_KEEP)
        dropped = {id(r) for r in exited[:cut]}
        kept = []
        for row in rows:
            if id(row) in dropped:
                continue
            if ended(row) and isinstance(row.get("children"), list):
                # An ended child's own children are counted in
                # descendants_total; their names are not repeated per row.
                grand = len(row["children"])
                row = {k: v for k, v in row.items() if k != "children"}
                if grand:
                    row["children_count"] = grand
            kept.append(row)
        out["children"] = kept
        if cut:
            # Only when rows were left out: otherwise the rows are the count.
            out["exited_total"] = len(exited)
            out["exited_omitted"] = cut
            out["note"] = (
                f"{cut} older exited children are not listed: a name missing "
                "here may be one of them -- check it with child=<name> or "
                "full=true"
            )
            omitted.append("exited_children")
    if isinstance(out.get("descendants"), list) and isinstance(
        out.get("live_descendants"), list
    ):
        # The names repeat the rows above and the rows' own children; the
        # count says how large the tree is, and the live ones stay named.
        # Without 'live_descendants' (a daemon from before this answer) the
        # list is the only place a live grandchild is named: it stays.
        names = out.pop("descendants")
        if len(names) > len(rows or []):  # deeper sessions exist
            out["descendants_total"] = len(names)
            omitted.append("descendants")
        live = out.pop("live_descendants")
        direct = {r.get("name") for r in out.get("children") or []
                  if isinstance(r, dict)}
        live = [d for d in live if d not in direct]
        if live:
            out["live_descendants"] = live[:CHILDREN_LIVE_NAMES_MAX]
            if len(live) > CHILDREN_LIVE_NAMES_MAX:
                out["live_descendants_total"] = len(live)
    if omitted:
        out["omitted"] = omitted
    return out


def call_tool(name: str, args: dict) -> dict:
    # The team-building tools are not scoped to a mesh (a child can be
    # spawned without one), so they are dispatched before the mesh check the
    # messaging tools share.
    if name == "children":
        res = _client().get(f"/api/sessions/{_session()}/children")
        child = str(args.get("child") or "").strip()
        if child:
            return _one_child(res, child)
        # The held rows are judged on the daemon's own words (``exited`` +
        # ``held``) first, then shown as ``held`` (claunch-8f6s2).
        return _mark_held(res if args.get("full") else _brief_children(res))
    if name == "daemon_prompt":
        op = str(args.get("op") or "get").strip()
        if op == "get":
            return _client().get("/api/daemon-prompt")
        if op != "set":
            raise MeshMcpError("'op' is 'get' or 'set'")
        if not isinstance(args.get("text"), str):
            raise MeshMcpError("'set' needs 'text': the whole new prompt (empty turns it off)")
        return _client().put(
            "/api/daemon-prompt", {"text": args["text"], "by": _session()}
        )
    if name == "rebrief":
        ident = str(args.get("id") or "").strip()
        pack = str(args.get("pack") or "").strip()
        path = f"/api/sessions/{_session()}/rebrief"
        if pack:
            path += f"?pack={quote(pack, safe='')}"
        elif ident:
            path += f"?id={quote(ident, safe='')}"
        return _client().get(path)
    if name == "spawn":
        return _spawn(args)
    if name == "loops":
        q = "?all=1" if args.get("all") else ""
        return _client().get(f"/api/sessions/{_session()}/loops{q}")
    if name == "loop_add":
        payload = {
            k: args[k]
            for k in ("what", "resume_when", "then", "refs", "key", "expires_in")
            if args.get(k) not in (None, "")
        }
        return _client().post(f"/api/sessions/{_session()}/loops", payload)
    if name == "loop_close":
        ident = str(args.get("id") or "").strip()
        if not ident:
            raise MeshMcpError("'id' is required")
        return _client().post(
            f"/api/sessions/{_session()}/loops/{quote(ident, safe='')}/close",
            {"note": str(args.get("note") or "")},
        )
    if name == "kill":
        child = str(args.get("session") or "")
        if not child:
            raise MeshMcpError("'session' is required")
        q = "?force=1" if args.get("force") else ""
        return _client().post(
            f"/api/sessions/{_session()}/children/{child}/kill{q}",
            {"reason": str(args.get("reason") or ""),
             "skip_end_decision": bool(args.get("skip_end_decision"))},
        )
    if name == "resume_session":
        return _resume_session(args)
    if name == "fleet_propose":
        return _fleet_propose(args)
    if name == "human_steps":
        return _human_steps(args)
    if name == "fleet_proposal_withdraw":
        rid = str(args.get("proposal") or "").strip()
        if not rid:
            raise MeshMcpError("'proposal' is required: the id fleet_propose returned")
        return _client().post(f"/api/fleet/proposals/{quote(rid, safe='')}/withdraw",
                              {"session": _session()})
    if name == "handoff":
        text = str(args.get("text") or "")
        if not text.strip():
            raise MeshMcpError("'text' is required: the wrap-up or handoff to deliver")
        body = {"text": text}
        if args.get("to"):
            body["to"] = str(args["to"])
        return _client().post(f"/api/sessions/{_session()}/handoff", body)
    if name == "deep_think":
        return _deep_think(args)
    if name == "detach":
        child = str(args.get("session") or "")
        if not child:
            raise MeshMcpError("'session' is required")
        return _client().post(
            f"/api/sessions/{child}/detach", {"actor": _session()},
        )
    if name == "reparent":
        child = str(args.get("session") or "")
        parent = str(args.get("parent") or "")
        if not child or not parent:
            raise MeshMcpError("'session' and 'parent' are both required")
        return _client().post(
            f"/api/sessions/{child}/parent",
            {"parent": parent, "actor": _session()},
        )
    if name == "adopt":
        target = str(args.get("session") or "").strip()
        if not target:
            raise MeshMcpError("'session' is required")
        body = {"session": _session(), "reason": str(args.get("reason") or "")}
        if str(args.get("mesh") or "").strip():
            body["mesh"] = str(args["mesh"]).strip()
        return _client().post(f"/api/sessions/{target}/adopt", body)

    mesh = str(args.get("mesh") or "")
    if not mesh:
        raise MeshMcpError("'mesh' is required")
    if name in ("connect", "disconnect"):
        a, b = str(args.get("a") or ""), str(args.get("b") or "")
        if not a or not b:
            raise MeshMcpError("'a' and 'b' are both required")
        return _client().patch(
            f"/api/mesh/{mesh}/members/{a}/links/{b}",
            {"enabled": name == "connect", "actor": _session()},
        )
    if name == "join":
        return _client().post(
            f"/api/mesh/{mesh}/members",
            {
                "session": _session(),
                # DEPRECATED ``handle`` (claunch-exo1o): no longer offered; one
                # an old caller still sends is forwarded only so the daemon can
                # read it as a role hint -- the member is the session name.
                "handle": str(args.get("handle") or ""),
                "role": str(args.get("role") or ""),
                "code": str(args.get("code") or ""),
            },
        )
    if name in ("connect_request", "await_connect"):
        peer = str(args.get("peer") or "").strip()
        if not peer:
            raise MeshMcpError("'peer' is required")
        me = _my_handle(_client().get(f"/api/mesh/{mesh}").get("members") or [])
        if not me:
            raise MeshMcpError(
                f"this session is not a member of mesh {mesh!r} — join it first"
            )
        if name == "connect_request":
            return _client().post(
                f"/api/mesh/{mesh}/wire-requests",
                {"requester": me, "target": peer},
            )
        return _await_connect(mesh, me, peer)
    if name == "wire_requests":
        decline = str(args.get("decline") or "").strip()
        if decline:
            pair = [p.strip() for p in decline.split(",") if p.strip()]
            if len(pair) != 2:
                raise MeshMcpError(
                    "'decline' takes exactly two handles, comma-separated"
                )
            return _client().post(
                f"/api/mesh/{mesh}/wire-requests/decline",
                {
                    "a": pair[0], "b": pair[1],
                    "reason": str(args.get("reason") or ""),
                    "actor": _session(),
                },
            )
        state = str(args.get("state") or "").strip()
        return _client().get(
            f"/api/mesh/{mesh}/wire-requests" + (f"?state={state}" if state else "")
        )
    if name == "urgent_send":
        result = _client().post(
            f"/api/mesh/{mesh}/urgent",
            {
                "from": _session(),
                "to": str(args.get("to") or ""),
                "body": str(args.get("body") or ""),
                "reason": str(args.get("reason") or ""),
                "target_mesh": str(args.get("target_mesh") or ""),
            },
        )
        relay = result.pop("relay", None)
        result["relay"] = _relay_summary(relay)
        return result
    if name == "send":
        sender = _session()
        to_raw = str(args.get("to") or "")
        to = to_raw if to_raw == "*" or "," not in to_raw else [
            t.strip() for t in to_raw.split(",") if t.strip()
        ]
        payload = {
            "from": sender,
            "to": to,
            "body": str(args.get("body") or ""),
            "type": str(args.get("type") or "say"),
        }
        if args.get("reply_to"):
            payload["reply_to"] = str(args["reply_to"])
        if isinstance(args.get("sections"), dict):
            payload["sections"] = args["sections"]
        try:
            result = _client().post(f"/api/mesh/{mesh}/messages", payload)
        except daemon_client.DaemonSpooled as exc:
            # Queued, not failed (claunch-19liw.2.1): an error result reads
            # as "send again", and a resend is a second message.
            return {"queued": exc.request_id, "resend": False, "note": str(exc)}
        relay = result.pop("relay", None)
        result["relay"] = _relay_summary(relay)
        return result
    if name == "members":
        state = str(args.get("state") or "").strip()
        query = f"?state={quote(state)}" if state else ""
        info = _client().get(f"/api/mesh/{mesh}{query}")
        # Who *you* can actually message, resolved here rather than left for
        # the agent to derive from the edge list — an agent that has to
        # compute its own reachability will sooner or later address a peer it
        # cannot reach and read the refusal as a bug.
        links = info.get("member_links") or []
        me = _my_handle(info.get("members") or [])
        reachable = sorted(
            (edge["b"] if edge["a"] == me else edge["a"])
            for edge in links
            if edge.get("enabled") and me in (edge.get("a"), edge.get("b"))
        )
        return {
            "you": me,
            "reachable": reachable if me else None,
            "members": info.get("members", []),
            "peers": info.get("peers", []),
            "relay": _relay_summary(info.get("relay")),
        }
    if name == "history":
        limit = int(args.get("limit") or 50)
        return _client().get(f"/api/mesh/{mesh}/messages?limit={limit}")
    if name == "peer_file":
        member = str(args.get("member") or "")
        path = str(args.get("path") or "")
        if not member or not path:
            raise MeshMcpError("'member' and 'path' are both required")
        payload = {"actor": _session(), "member": member, "path": path}
        if args.get("max_bytes"):
            payload["max_bytes"] = int(args["max_bytes"])
        if args.get("save_to"):
            payload["save_to"] = str(args["save_to"])
        return _client().post(f"/api/mesh/{mesh}/ops/file", payload)
    if name == "peer_git":
        member = str(args.get("member") or "")
        op = str(args.get("op") or "")
        if not member or not op:
            raise MeshMcpError("'member' and 'op' are both required")
        gargs = args.get("args")
        return _client().post(
            f"/api/mesh/{mesh}/ops/git",
            {"actor": _session(), "member": member, "op": op,
             "args": gargs if isinstance(gargs, dict) else {}},
        )
    if name == "lease":
        op = str(args.get("op") or "acquire")
        key = str(args.get("key") or "")
        if op != "list" and not key:
            raise MeshMcpError("'key' is required")
        payload = {"actor": _session(), "op": op, "key": key}
        if args.get("ttl"):
            payload["ttl"] = float(args["ttl"])
        if args.get("note"):
            payload["note"] = str(args["note"])
        if args.get("wait"):
            payload["wait"] = True
        for field in ("wait_ttl", "on_expire", "token", "reason"):
            if args.get(field) not in (None, ""):
                payload[field] = args[field]
        if args.get("bind_window_grant"):
            payload["bind"] = {"window_grant": str(args["bind_window_grant"])}
        elif args.get("bind_pid") not in (None, ""):
            pid = int(args["bind_pid"])
            bind: dict = {"pid": pid}
            try:
                from .daemon import window as window_mod

                start = window_mod.pid_start(pid)
            except Exception:  # noqa: BLE001 -- no procfs: no reuse guard
                start = None
            if start is not None:
                bind["pid_start"] = str(start)
            payload["bind"] = bind
        return _client().post(f"/api/mesh/{mesh}/leases", payload)
    raise MeshMcpError(f"unknown tool {name!r}")


def _my_handle(members: list) -> str:
    """This session's handle in a mesh, from the roster it just fetched."""
    session = request_context.getenv("CLAUNCH_SESSION") or ""
    for member in members:
        if isinstance(member, dict) and member.get("session") == session:
            return str(member.get("handle") or "")
    return ""


def _await_connect(mesh: str, me: str, peer: str) -> dict:
    """Poll the pair's standing until the approver answers, with no deadline.

    Refuses to wait on a pair nobody asked about: with no request filed the
    answer can never come, and a wait that never ends is worse than an error.
    """
    path = f"/api/mesh/{mesh}/connect-status?" + "&".join(
        (f"a={quote(me)}", f"b={quote(peer)}")
    )
    while True:
        status = _client().get(path)
        request = status.get("request")
        if request is None and not status.get("connected"):
            raise MeshMcpError(
                f"no connect request between {me!r} and {peer!r} in mesh "
                f"{mesh!r} — file one with 'connect_request' first"
            )
        if status.get("connected"):
            return {**status, "outcome": "connected"}
        state = (request or {}).get("state")
        if state == "declined":
            return {**status, "outcome": "declined"}
        if state == "granted":
            return {**status, "outcome": "cut"}
        time.sleep(CONNECT_POLL_SECONDS)


#: Keys passed straight through to the spawn endpoint. Listed rather than
#: forwarded wholesale so a mistyped argument is dropped here instead of
#: reaching the daemon as a field it silently ignores.
#:
#: A few of these are deliberately *not* in the tool schema: ``cwd``,
#: ``profile``, ``borrow``, ``null_token``, ``args`` and ``env`` are honoured
#: if a caller supplies them (the CLI does), but they are not offered,
#: because the offered way to move a child is ``workspace`` — a pick from
#: the registry rather than a path spelled from memory — and the auth
#: fields are the policy's to unlock, not the schema's to advertise.
#: ``tools`` (a harness's builtin-tool choice, e.g. Pi's ``full_read``) is
#: in the same honoured-not-offered group: it rides the ``args`` gate.
#: ``handle`` is DEPRECATED (claunch-exo1o): not offered any more, forwarded
#: when an old caller sends it so the daemon reads it as a role hint -- the
#: child's mesh handle is its session name either way.
_SPAWN_KEYS = (
    "name", "mesh", "handle", "role", "subroles", "connect", "workflow", "context",
    "task", "opening_contexts", "issue", "issue_text", "harness", "workspace", "worktree",
    "rebase_onto", "branch_from", "profile", "borrow", "null_token", "cwd", "args", "env",
    # model/effort ride the allow_args gate (spawn._GATED_FIELDS); a workflow
    # delegating to a cheaper model preset names one (claunch-yl0to)
    "model", "effort",
    "fork", "tools", "mcp_servers", "project", "prompt_packs", "workflow_version", "workflow_params",
    "cflow_inputs", "root", "reason", "meshes", "notify_parent",
    # keep-warm and key switching (claunch-uz50d.3): spawn.py reads both;
    # False must reach it too, which the None/"" filter below lets through
    "window_keepwarm", "auto_key_switch",
)


#: Offered fields the TOOL consumes and never forwards (claunch-lrdva). They
#: shape *how* the call is made, not what the child is: ``validate`` asks for
#: step 1 instead of a create, and ``ignore_warnings`` is the acknowledgement
#: that lets step 2 through. They are deliberately absent from
#: :data:`_SPAWN_KEYS`, which is what keeps them off the wire — sending either
#: to the daemon would be a body key the create ignores, the silent no-op
#: ``tests/test_mesh.py``'s forwarded-field test exists to catch. The tuple is
#: how that test tells a deliberate switch from an undeclared drop.
_SPAWN_SWITCHES = ("validate", "ignore_warnings")


#: Forwarded spawn keys that are deliberately NOT offered in the tool schema
#: (the group described above ``_SPAWN_KEYS``: honoured when a caller supplies
#: them, never advertised). Named here so the test that checks the
#: forwarding -> schema direction (every other ``_SPAWN_KEYS`` entry must be
#: an offered property) pins the exact exception set instead of skipping the
#: direction (s1433-bl review on e449b89e5: notify_parent was forwarded and
#: not offered).
_SPAWN_HONOURED_NOT_OFFERED = (
    "cwd", "profile", "borrow", "null_token", "args", "env", "tools", "handle",
    "harness", "workflow_version", "workflow_params",
)


#: Offered fields that reach the API under another name. The case they share:
#: the API's board switch is one key, ``beads``, and the two "no issue"
#: answers are two values of it — ``False`` cannot ride in the comprehension
#: below at all (a falsey value is dropped as if the caller had never said
#: it), and both read better to an agent as switches of their own. Applied in
#: order, so a caller that sets both gets the auto answer: it is the one that
#: says what the child should DO, and the one it would have had to ask about.
_SPAWN_RENAMED = {
    "issue_pending": ("beads", "existing-pending"),
    "no_issue": ("beads", False),
    "no_issue_auto": ("beads", "none-auto"),
    "no_daemon_prompt": ("daemon_prompt", False),
    "no_workspace_prompt": ("workspace_prompt", False),
}


def _resume_session(args: dict) -> dict:
    """File, read or withdraw a request to resume an exited session. Filing
    returns at once: the user's answer arrives in the terminal, so the tool
    never holds a call open on a person (the request has no deadline)."""
    rid = str(args.get("request") or "").strip()
    if rid:
        path = f"/api/resume-requests/{quote(rid, safe='')}"
        if args.get("withdraw"):
            return _client().post(f"{path}/withdraw", {"session": _session()})
        return _client().get(path)
    if args.get("withdraw"):
        raise MeshMcpError("'withdraw' needs 'request': the id of your pending request")
    target = str(args.get("session") or "").strip()
    if not target:
        raise MeshMcpError("'session' is required: the exited session to resume")
    reason = str(args.get("reason") or "").strip()
    if not reason:
        raise MeshMcpError(
            "'reason' is required: the user decides on it alone -- say what you "
            "need that session for"
        )
    reply = _client().post(
        "/api/resume-requests",
        {"session": _session(), "target": target, "reason": reason},
    )
    reply["next"] = (
        "filed and waiting on the user, with no deadline. End your turn or "
        "carry on with other work; the answer is typed into this terminal as "
        "a '[claunch resume-request <id>]' block."
    )
    return reply


def _human_steps(args: dict) -> dict:
    """Read the human steps, or post one as a card. Never approves: the
    approve route answers 403 to every token caller (claunch-f92qg)."""
    lid = str(args.get("launch") or "").strip()
    check = str(args.get("check") or "").strip()
    if args.get("post"):
        if not (lid and check):
            raise MeshMcpError("'post' needs 'launch' and 'check'")
        return _client().post(f"/api/fleet/launches/{quote(lid, safe='')}/human-steps/"
                              f"{quote(check, safe='')}/card", {"session": _session()})
    if check and not lid:
        raise MeshMcpError("'check' needs 'launch'")
    if not lid:
        return _client().get("/api/fleet/human-steps")
    base = f"/api/fleet/launches/{quote(lid, safe='')}/human-steps"
    return _client().get(base + (f"/{quote(check, safe='')}" if check else ""))


def _fleet_propose(args: dict) -> dict:
    """File or read a Fleet launch proposal. Filing returns at once: the
    user's answer is typed into the terminal (no deadline, no auto-launch)."""
    rid = str(args.get("proposal") or "").strip()
    if rid:
        return _client().get(f"/api/fleet/proposals/{quote(rid, safe='')}")
    preset = str(args.get("preset") or "").strip()
    if not preset:
        raise MeshMcpError("'preset' is required: the saved or built-in preset to launch")
    launch = args.get("launch")
    launch = {} if launch is None else launch
    if not isinstance(launch, dict):
        raise MeshMcpError("'launch' must be an object (the launch tab's values)")
    reason = str(args.get("reason") or "").strip()
    if not reason:
        raise MeshMcpError(
            "'reason' is required: the user decides on it -- say why this fleet")
    reply = _client().post("/api/fleet/proposals", {
        "session": _session(), "preset": preset, "launch": launch, "reason": reason})
    reply["next"] = (
        "filed and waiting on the user, with no deadline; nothing is launched "
        "until a person launches it. End your turn or carry on with other "
        "work; the outcome is typed into this terminal as a "
        "'[claunch fleet-proposal <id>]' block.")
    return reply


def _spawn(args: dict) -> dict:
    """The two-step spawn (claunch-lrdva).

    ``validate`` is step 1: POST the same body to the check route and return
    its ``{warnings, errors}`` without creating anything. Every other call is
    step 2 — the real create — and it carries an extra obligation that the
    route alone cannot enforce, because the route has no notion of an agent
    having *seen* a warning: a caller that asked us to ignore warnings must
    have been shown them first. So step 2 runs the check itself, refuses on an
    error, records the warnings it is about to override, and only then posts
    the create.

    That ordering is what makes the two grades mean what they say. Without
    it, ``ignore_warnings: true`` would be indistinguishable from never
    checking at all, and the warnings would be decoration.
    """
    payload = {k: args[k] for k in _SPAWN_KEYS if args.get(k) not in (None, "")}
    if args.get("worktree") == "":
        # Refused by the daemon with the right spelling (claunch-ouvjx: auto |
        # none | a name); dropped here it would leave the child in your
        # directory without a word.
        payload["worktree"] = ""
    for offered, (key, value) in _SPAWN_RENAMED.items():
        if args.get(offered):
            payload[key] = value
    child = f"/api/sessions/{_session()}/children"
    # A `root` ask cannot carry `meshes`, and saying so is the tool's job
    # (claunch-lrdva review). The daemon builds a root session's spec from
    # ROOT_SPEC_KEYS, which has no `meshes`: an approved root ask would drop
    # the list without a word, and the person who picked "root" on the card
    # would get a one-team session out of a two-team request. Refusing here is
    # the alternative to a silent no-op -- the same class of defect
    # `tests/test_mesh.py::test_every_offered_spawn_field_is_forwarded` exists
    # to catch, caught one layer earlier where the caller can still act.
    if args.get("root") and args.get("meshes"):
        raise MeshMcpError(
            "'meshes' cannot travel with 'root': a root ask is a top-level "
            "session, and its spec carries no secondary teams — an approved "
            "root would drop the list and create a session in one mesh only. "
            "Ask for a child (drop 'root') or leave 'meshes' out and join the "
            "others after the session starts."
        )
    # 'meshes' naming the main mesh is refused for the same reason, one layer
    # down (claunch-lrdva.1). The daemon drops a repeat rather than refusing
    # the whole create (`onboard._extra_meshes`: "the main mesh itself … is
    # joined already"), so the call would SUCCEED and yet not do what the
    # caller wrote — a two-team request answered with a one-team session and
    # no word about it. The refusal names the rule so the caller can fix the
    # list instead of reading the answer as "both joined". The web form does
    # not need this: its main mesh stands in the list as a disabled box, and
    # the submit skips disabled boxes.
    _main_mesh = str(args.get("mesh") or "").strip()
    if _main_mesh:
        _dupes = [str(m).strip() for m in (args.get("meshes") or ())
                  if str(m).strip() == _main_mesh]
        if _dupes:
            raise MeshMcpError(
                f"'meshes' cannot name the main mesh {_main_mesh!r} — 'mesh' "
                "is joined already, and a session joins a mesh once. Drop it "
                "from 'meshes' (a duplicate there is dropped without a word, "
                "so the create would answer as if both had landed) or name a "
                "different main mesh."
            )
    # 'meshes' naming the main mesh is refused for the same reason, one layer
    # down (claunch-lrdva.1). The daemon drops a repeat rather than refusing
    # the whole create (`onboard._extra_meshes`: "the main mesh itself … is
    # joined already"), so the call would SUCCEED and yet not do what the
    # caller wrote — a two-team request answered with a one-team session and
    # no word about it. The refusal names the rule so the caller can fix the
    # list instead of reading the answer as "both joined". The web form does
    # not need this: its main mesh stands in the list as a disabled box, and
    # the submit skips disabled boxes.
    # The check route answers a create's own body. A `root` ask is a TOP-LEVEL
    # create (it runs on the asker's profile, in a fresh worktree), so it is
    # checked as one: no parent, and none of the fields only a child body
    # carries.
    ask = dict(payload)
    if not args.get("root"):
        ask["parent"] = _session()
    if args.get("validate"):
        # Step 1: the same body the create would carry, checked and answered,
        # with nothing created.
        result = _client().post("/api/sessions/check", ask)
        result["step"] = "validate"
        result["next"] = (
            "create it: call spawn again without 'validate' (add "
            "'ignore_warnings: true' only if you read the warnings above and "
            "mean to proceed)"
            if not result.get("errors") else
            "fix what 'errors' names, then call spawn with 'validate' again "
            "— an error cannot be overridden"
        )
        return result
    checked = _client().post("/api/sessions/check", ask)
    errors = list(checked.get("errors") or ())
    if errors:
        # A caller that jumped straight to step 2 gets the same refusal it
        # would have got from step 1, with the fix in the same place.
        raise MeshMcpError(
            "the spawn was not made — 'validate' found errors that cannot be "
            "overridden: " + "; ".join(errors)
        )
    warnings = list(checked.get("warnings") or ())
    if warnings and not args.get("ignore_warnings"):
        # Step 2 was asked for without the acknowledgement: say what step 1
        # would have said and let the agent decide, rather than creating a
        # session over a warning the caller never saw.
        return {
            "step": "validate",
            "created": False,
            "name": checked.get("name") or "",
            "warnings": warnings,
            "errors": [],
            "landing": checked.get("landing"),
            "meshes": checked.get("meshes") or [],
            "next": ("call spawn again with 'ignore_warnings: true' to create "
                     "it anyway, or change the request first"),
        }
    created = _client().post(child, payload)
    if warnings:
        created = dict(created)
        created["warnings_ignored"] = warnings
    return created


def _deep_think(args: dict) -> dict:
    op = str(args.get("op") or "ask").strip()
    me = quote(_session(), safe="")
    base = f"/api/sessions/{me}/deep-think"
    minutes = args.get("minutes")
    seconds = None
    if minutes not in (None, ""):
        try:
            seconds = float(minutes) * 60.0
        except (TypeError, ValueError):
            raise MeshMcpError(f"'minutes' must be a number, not {minutes!r}") from None
    if op == "ask":
        question = str(args.get("question") or "").strip()
        if not question:
            raise MeshMcpError("'question' is required for op 'ask'")
        body = {"question": question}
        for key in ("model", "effort"):
            if args.get(key):
                body[key] = str(args[key])
        if seconds is not None:
            body["timeout"] = seconds
        return _client().post(base, body)
    if op == "status":
        return _client().get(base)
    if op == "notify":
        text = str(args.get("text") or "").strip()
        if not text:
            raise MeshMcpError("'text' is required for op 'notify'")
        return _client().post(f"{base}/notify", {"text": text})
    if op in ("cancel", "extend"):
        ident = str(args.get("id") or "").strip()
        if not ident:
            raise MeshMcpError(f"'id' is required for op {op!r}")
        body = {"timeout": seconds} if op == "extend" and seconds is not None else {}
        return _client().post(f"{base}/{quote(ident, safe='')}/{op}", body)
    raise MeshMcpError(
        f"unknown op {op!r}: one of ask, status, cancel, extend, notify"
    )


def _relay_summary(relay) -> str:
    from .cli_mesh import relay_line

    return relay_line(relay if isinstance(relay, dict) else None)


SERVER = mcp_rpc.Server(
    name="claunch-mesh",
    tools=tuple(TOOLS),
    dispatch=call_tool,
    errors=(MeshMcpError, daemon_client.DaemonClientError),
)


def _handle(msg: dict):
    return SERVER.handle(msg)


def serve() -> int:
    return SERVER.serve()
