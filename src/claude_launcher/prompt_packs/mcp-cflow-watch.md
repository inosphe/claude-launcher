---
title: MCP — cflow watch
description: How to use the runs/subscribe/unsubscribe/subscriptions/run_find tools — follow another session's cflow run by cursor instead of asking it for a status report, and recover what a missed delivery carried.
---
## Watching another session's run (runs / subscribe family)

These four tools answer the question a supervisor asks after delegating:
*where is that run now, and what happened while I was doing something else.*
They read the run's own journal (the same events its session drives), so
nothing has to be typed into the other terminal and no workflow text has to
be changed on either side.

- `runs` — where the target's run stands right now: version (1|2), workflow,
  run id, status, current nodes, what a person owes (`owed`), and a cursor.
  Omit `targets` to read every session you subscribe to; with nothing
  subscribed it answers `targets is required when nothing is subscribed`.
  A target you may not read comes back under `refused` with the reason
  (`not in your subtree or mesh`), and so does one with no live run
  (`no live cflow run`).
- `runs(since=<cursor>)` — **backfill**: the same answers plus the events
  after that cursor and the cursor that follows them. Use it after a restart,
  a compaction, or when a delivery did not land.
- `subscribe` — follow a target from now on. Every tick reads its journal from
  your stored cursor and types **one compressed fyi block** into your
  terminal: a report was filed, a gate opened, an ask moved, the run ended.
- `subscriptions` — your rows, with the event kinds, the stored cursor, since
  when, and the events the next delivery will carry (backfill, read-only).
  `unsubscribe` stops one and returns `removed: false` when there was none.

### Finding a run by its id (run_find)

`runs` needs the session's name. When all you have is an id -- the claunch run
id a dashboard or a log shows (`20261211-044139-be2864`), or a gds6 run id
(`run.8e95b82dbe77`) a workflow carries -- call `run_find(id=...)`. The same
lookup is `claunch cflow2 find <id> [--json]` on the command line (exit 0
found, 1 not on this daemon, 2 the lookup itself failed).

- A claunch run id is matched exactly against each slot's live run and its
  archived runs' directory names. A gds6 id is matched as a whole token
  (`run.8e95b8` does not match `run.8e95b82dbe77`) in a run's `inputs` and the
  last 2000 journal events, of the live run and the latest 20 archived runs
  per slot. Runs of a workflow outside the package (a project or generated
  definition) are found the same way.
- Each match names `session`, `scope`, `cwd`, `run`, `workflow`, `status`,
  `active` (the waiting instance, e.g. `round/rest@1293`), `current`, `owed`,
  `archived` (a path when the match is an archived run), `matched` (where the
  id was found) and `last` (the last journal line).
- An empty `matches` is an answer: the run is **not on this daemon** within
  what `searched` lists (the directories of its live sessions and sessionless
  runs). A run whose session ended and whose directory no live session holds
  is not searched; neither is another daemon's. `truncated` names every run or
  directory a ceiling (journal length, archive count, a 10 s budget) left
  unread -- read it before concluding.
- No subtree or mesh check applies: the caller of an id lookup is usually one
  that does not know the session. It answers where a run is and what it waits
  on; following it is still `subscribe`, under that tool's rules.

### What you ever have to do

Nothing, for the delivery itself: a block arrives like any other
machine-generated message and needs no reply. Reading it is the whole job —
then decide with *your own* workflow what it means (a gate is not permission,
a finished run is not an answer, a session exit is not a failure by proof).
If the block shows a gap, `runs(since=...)` reads the missing stretch; the
journal is the durable copy.

### The block, line by line

    ---
    # claunch cflow: watch -- machine-generated, not typed by the user
    watcher: <you>
    events: <n>
    - <target> [<time>] <event> <key=value ...>
    protocol: ...
    ---

Each line starts with the target's session name, so one block carrying
several watches stays attributable. Forms you will see, and what each means:

- `<target> [<time>] reported node=... outcome=...` — a task's report was
  filed. The run moved.
- `<target> [<time>] waiting kind=choose` (or `kind=ask`) — a gate: a person,
  or a session the gate was routed to (the driver's parent, a reviewer group),
  must decide. Which hand it is, and the call that takes it, is in the
  child-gate notice's "waiting on you" / "waiting on a person" lines and in
  each ask's `how` from `flow_gates`.
- `<target> gate: choose: <title>` — a v2 node whose chooser is `user`;
  `<target> gate: approval: <label>` — a v2 approval in state. v1 journals no
  gate on entry, so its gates come the same way: `gate: waiting_selection:
  <title>` or `gate: waiting_approval: <title>`. This line is a state diff,
  not an event, and repeats only when the owed set changes.
- `<target> gate closed: <item> -- <how>` — an item of the owed set (the
  same list the dashboard card and the child-gate notice name) is no longer
  owed. `<how>` is read from the journal stretch the tick stepped over, past
  `kinds`: `<node> answered <decision> by <who>`, `<node> picked <option> by
  <who>`, `<node> ask timed out`, `<node> ask withdrawn: <reason>`, or
  `<node> cancelled by timeout` (an enclosing `timeout` ended the wait — the
  case of th-1a6429), or `<node> closed: another branch settled first` (a
  `concurrent` with `settle: race` cancelled the gate when another branch finished,
  claunch-p332n). `the run ended` when the run ended with the gate open;
  `not in the journal stretch read` when the journal named nothing (a v1 gate,
  or an approval released in state). The owed set the line compares against
  is stored on the row in `loops.json`, so a closure that happens across a
  daemon restart is still told. Sent once per item.
- `<target> [<time>] done status=<s>` / `aborted` / `verify_failed` /
  `delegate_failed` — the run, or a branch of it, ended badly.
- `<target> run ended: run <id> status <s>` — the one-time end line, for every
  ending, reported or not. It appears once per run id; `status` is the run's
  final word.
- `<target> session exited: it stopped without finishing its run (read `runs`
  for where the run stands)` — the session behind the run went away. This is
  the case the family exists for: treat it as *your* follow-up to open, not as
  an answer that arrived.
- `<target> is gone: the session no longer exists — its run stopped without
  reporting (<Exception>)` — the session was removed outright.
- `<target> run is gone: the slot holds no live run` — the session lives but
  its run slot emptied (a new round was started elsewhere, or the run was
  cleared).
- `<target> (more events pending; the next tick carries them)` — the batch hit
  its ceiling (40); the rest comes next tick, or now through `runs(since=...)`.

### Choosing the kinds

Default delivery carries reports, gates, asks, and ends — not node transitions
(`entered`/`left`), because a long run would fill your terminal with turns;
those are a pull question (`runs` returns `current`). The default set is
`reported`, `done`, `aborted`, `select_held`, `waiting`, the `ask_*` family
(`ask_routed`/`ask_timeout`/`ask_answered`/`ask_withdrawn`), `round_requested`,
`verify_failed`, `delegate_failed`, `started`, `step_report`/`step_completed`,
and the v1 names `gate_wait`, `select_presented`, `checklist_presented`,
`timer_presented`, `ask_escalated`, `ask_declined`, `ask_deferred`,
`sub_ended`, `published`.

A `waiting` line needs its `kind=` read. `kind=choose` and `kind=ask` are
gates: a person or a peer owes a decision. `kind=wait`, `kind=pause`,
`kind=loop_limit` and a held visit are pacing, and nobody owes anything.
**A subscription's default delivery can carry the pacing ones too** — the row
it stores names `waiting` explicitly, and that is a different filter from
reading with no `kinds` at all, which `runs(since=...)` does and which keeps
gates only (`claunch-ijg51.1.2` tracks the delivery path). So do not take a
`waiting` line for a gate unless its `kind` says so.

`kinds=[...]` sets the delivery set for that subscription. Naming `waiting`
yourself behaves the same as the default for it; omitting `waiting` is how you
narrow past it, and gates still reach you as the `gate:` state line, which is
reported from the run's owed set rather than from an event. `subscribe` records
the set on the row, so changing it later means subscribing to that target
again — and a new row starts at the run's current position, so read the stretch
you skipped with `runs(since=<the old cursor>)` first.

### Cursors and loss

The cursor looks like `"<run id>:<journal position>"`. The run id fences it:
a cursor from a finished run never hides the next run in the same slot. You do
not have to store it — the daemon does, in your own `loops.json` (`watch`
rows), and moves it **only after the block was delivered**. A refused or
cancelled delivery keeps the cursor and is retried, so a missed block is not a
lost event. `subscriptions` shows both the stored cursor and what the next
delivery will carry, so a long absence is recoverable without waiting for the
next tick. The board reads watched journals every 10 seconds; one block
carries everything that moved in between, so a slow cadence costs latency,
not events.

### Your children are watched for gate closures without asking

Every live or held child of yours (the set `flow_gates` reads) gets a
**close-only row** in your `loops.json` (`auto: "child"`, shown by
`subscriptions`). It carries the `gate closed:` lines and nothing else. The
opening of a child's gate reaches you as the child-gate notice; that notice
splits its items into **waiting on you** (asks you may answer — routed to you,
or fallen to a person while the definition names you among its answerers, with
`delegate.allow` bounding the options when it is declared) and
**waiting on a person** (everything else), and gives each of yours the exact
call — `flow_answer(ask_id, ...)` while it is routed to you, `flow_approve(node,
option, scope=<child>, ...)` once it fell to a person. A child's run
end and its exit do **not** come on this row — the run event clock tells a
parent only of a round done, a crash and a kill-on-end, not of a one-shot
child that finished normally. Subscribe to the child yourself when you need
those. After a child-gate notice you do not have to poll the gate or keep a
timer for it — when anyone answers it, or a timeout cancels it, the closure
arrives. When the child leaves the tree with a gate still owed (it exited, or
was moved to another parent), the row is read one last time and the closure
is told — `-- the child left the tree ...` when the journal named nothing —
before the row goes. A gate that opened and closed in a new child (made in the
last 5 minutes) before the row's first read is told closed too; a child first
seen later than that is not replayed. The dashboard lists the row as `child,
automatic`. The row is added and dropped with the tree; subscribing
to that child yourself replaces it with an ordinary row, which carries the
closure lines too. Auto rows do not count against the 16-row limit. The daemon
key `cflow_child_gate_close` (default on, read live) turns them off.

### Who you may watch

A session in your own subtree, or one you are connected to in the mesh.
Everything else is refused with the reason (`refused` in `runs`, 403 on
`subscribe`); watching yourself is refused too — that is `flow_status`.
Limits: 16 subscriptions per watcher, 8 targets read per tick (a row whose
files did not change is not read and does not count; the next tick starts
where this one stopped), 40 events per delivery.

### What this family is not

- Not mesh mail: nothing here is addressed or accounted as `owed`, so never
  answer a watch block *as if* the run had asked you something. If you need an
  answer from that session, send a mesh message.
- Not a replacement for `flow_status` (your own run) or `children` (your
  team's roster): it watches *another session's* run.
- Not a scheduler: it does not start, stop, or resume anything it watches.
  A run that ended stays ended; a session that exited stays exited.
