"""The ``/cflow-author`` skill: how to WRITE a workflow, as opposed to run one.

Kept apart from :mod:`claude_launcher.cflow.install` (which owns the execution
protocol) for the reason that module's own docstring gives: a skill's body
loads whole, and the rules for authoring a graph are dead weight in a session
that is executing one — and the reverse. The two also trigger on different
things, which a merged ``description`` could not express.

The text is opinionated on purpose. A workflow's value is entirely in its
control points; a file with none is a checklist that has been spread across
several tool calls, and is worse than the checklist. Most of what is here is
about choosing the weakest control point that still holds, and about the one
question an agent must never be allowed to answer about its own work.
"""

from __future__ import annotations

from pathlib import Path

from .. import fsplan

SKILL_MD = """\
---
name: cflow-author
description: >-
  Write or revise a claunch workflow file (.claunch/workflows/*.yaml) — the
  step graph, its gates, its delegated decisions, its verify commands and its
  done_when completion criteria. Use
  when asked to create a workflow, add or reshape a step, decide who approves
  what, convert a deprecated 'gate:', or review an existing workflow file.
  NOT for running one: that is the 'cflow' skill.
---

# cflow — writing a workflow

A workflow is mechanical logic wrapped around an agent. Its value is in the
**control points**, not in the prose: an agent that is told what to do next
will do something either way. So the whole job of this file is deciding, for
each decision the work contains, *who is allowed to answer it and how it is
enforced*.

If your draft is a chain of `instructions` + `next` with no `verify`, no
`select` and no `ask`, you have written a checklist and split it across
several tool calls. Put it in ONE step's instructions instead — it will be
followed just as well and cost nothing to run.

## Readable run details

Write workflow `description`, step `instructions`, and `select.prompt` as
Markdown: the dashboard renders these fields in Run details. Use headings,
short paragraphs, lists, code spans for commands/paths, and fenced blocks
for multi-line examples. Keep YAML multi-line text in literal (`|`) blocks
so Markdown line breaks survive. Do not wrap the entire field in a code
fence or use raw HTML. Keep titles and executable `verify` commands plain.

## The control points, weakest first

Always take the weakest one that actually holds. Each row costs more than the
one above it, and the bottom two cost a person's attention.

| Control | Who decides | Use it when |
| --- | --- | --- |
| `verify:` | a command | the answer is machine-checkable. Exit 0 or the run does not advance |
| `select` `chooser: agent` | the driving agent | the answer is a *fact about the artifact* it can read off (did the diff touch this surface?) |
| `select` `chooser: {from: [...]}` | another session | it is a judgment, and the driver has a stake in the answer |
| `ask:` | another session, else `otherwise` | entering the step is irreversible or expensive |
| `chooser: user` / `ask:` with no `from` | a person | nobody else can know (product intent, risk appetite, "is this what you meant") |

`verify` is the one to reach for hardest. "The tests pass" is not a question
for anybody — it is `verify: "pytest -q"`, and the server re-runs it, so no
report can talk its way past it.

## `done_when` — the stated completion criterion

Most steps have no command that can check them — "the design note is filed",
"the feedback is turned into follow-ups". For those, write `done_when`: one
or two lines stating what must be TRUE for the step to count as done,
phrased as a state of the world, not as an activity.

```yaml
impl:
  instructions: Implement the design; keep commits small and focused.
  done_when: The design is implemented and committed; the report names the files touched.
  next: test
```

It is not a control point — nothing enforces it, and the driver still
certifies its own way past it. Its value is placement: it rides in the step
payload and in the reminder a stalled run hears, so "may I advance?" gets
judged against a criterion you wrote instead of one the agent improvises
mid-drift. Write both where they split the work: `verify` checks what a
command can, `done_when` states the rest. If a command CAN check it, promote
it to `verify` — a `done_when` saying "the tests pass" is a verify that gave
up its teeth.

A select step takes neither: its completion is the choice. `cflow show`
lists the steps that declare no criterion at all, as advice, not an error —
a cheap step may honestly not need one.

## The rule that matters most

**Never let the agent decide something whose answer lets it skip work.**

Look at every `chooser: agent` and ask what each option costs the chooser. If
one branch skips a verification step, a spec, or a review, then the party
choosing and the party who benefits are the same party — and the option will
get chosen, not because the agent is dishonest but because the case for it is
always available. Delegate that one:

```yaml
netcheck:
  select:
    prompt: |
      Does this change need the full owner/server/non-owner trace?
      If it is ambiguous, it needs it.
    chooser:
      from: [{role: reviewer}]     # the driver must not answer this
      otherwise: human             # ...and if no reviewer is reachable, a person does
      timeout: 1800
    options:
      trace: {description: run the checklist, next: netverify}
      skip:  {description: does not touch the network surface, next: review}
```

`chooser: agent` stays correct when the answer is a fact the next `verify`
would catch anyway — "did this diff touch the TypeScript surface" is fine,
because guessing wrong makes the following `tsc` fail. Getting it wrong is
self-correcting; skipping a review is not.

## Delegated decisions

Two independent axes. `from` is **who is asked** — an ordered list of roles,
tried a group at a time, first valid answer wins. `otherwise` is **what
happens when that list is exhausted**: `human` (default — the run holds for
`claunch cflow approve|select`) or `self` (the driver proceeds alone,
journaled as unanswered and never as an approval).

On a select's chooser there is a third spelling, `otherwise: self:<option>`:
the run takes the named option itself, journaled as unanswered. Write it for
the decision the driver must not be handed back — a delegated review whose
candidates all lapse under bare `self` becomes an ordinary agent-chooses
select, and a step whose instructions say "this is not yours to answer" then
deadlocks against the engine handing it to exactly that agent. The declared
default is the way out that involves nobody: not the responders who never
answered, not the driver who must not choose, not a person who was never
meant to be paged.

- **`role` is required.** A delegation is to a function. "Whoever I happen to
  be wired to" would make the answer depend on topology alone.
- **`scope` names a relation in the spawn tree.** Every other member is the
  asking session's *ancestor* (on its parent chain), *descendant* (below it),
  *sibling* (same parent — parentless roots of one mesh are siblings of each
  other) or *collateral* (none of those: an uncle, a cousin, a sibling's
  child). `scope: ancestor`, `sibling` and `descendant` each admit one
  relation; `scope: root` admits the part of the collateral that stands at the
  top — the sessions with no parent in the mesh; the default `any` admits
  everything but descendants, collateral included. Order the relations with
  groups, nearest-trusted first:
  `from: [{role: reviewer, scope: descendant}, {role: reviewer, scope:
  sibling}, {role: reviewer, scope: ancestor}, {role: leader, scope:
  ancestor}, {role: leader, scope: sibling}]`. Use `ancestor` (and, for a
  mesh's single leader, `sibling`) for authority decisions — shipping,
  spending, releasing. Add `{role: leader, scope: root}` after the sibling
  group when the asking run can sit under a non-leader: the mesh's leader is
  then collateral to it, so `ancestor` and `sibling` both miss it and the
  question falls to a person with a leader in the mesh (claunch-jdre5).
  Prefer named relations over `any` for competence decisions too: `any` hands
  a question to a reviewer some other session spawned for its own work.
- **A human is never an entry in `from`.** Nothing resolves or notifies them.
  An `ask:` with no `from` at all is exactly a human gate — which is what the
  deprecated `gate:` becomes.
- **Nobody can approve their own run**, and a session's own descendants are
  candidates only where a group says `scope: descendant`. Write that only on a
  competence decision the run may staff itself — a review that would pass
  unreviewed without it (`otherwise: self:pass`) — never on one that grants
  authority, where spawning a `reviewer1` to pass your own work is exactly
  what the exclusion stops. `claunch cflow responders <step> [--role R]`
  reads, mid-run, whether a step's groups would reach anybody: a step before
  the question (improv-worker's `reviewer-ensure`) uses its exit code to
  decide whether to spawn that reviewer.
- **Reach is deliberate.** A spawned session is wired to its parent and nobody
  else, so a sibling reviewer is reachable only once somebody connects them
  (`claunch mesh connect dev1 rev1`). Write the workflow for the shape you
  want and let the skip reason name the missing wire — do not weaken the role
  to whatever happens to be reachable today.

## Writing a prompt somebody else will answer

The responder **never receives the asking step's instructions**. It gets the
prompt, the options, and its own investigation — so the prompt has to stand
alone. Three rules:

- **Say what to judge against, and make it the artifact.** "Answer against the
  code, not the description of it" belongs in the prompt of every review
  decision, because the alternative is a reviewer rubber-stamping a summary
  the asking agent wrote.
- **Do not argue for an answer.** "This is a small change, ready to ship?" has
  already answered itself. State the situation and the criteria; let them
  decide.
- **Say which way to err.** "If it is ambiguous, require the trace" turns a
  coin flip into a rule, and is where past regressions get encoded.

Option `description`s are read by whoever chooses, so write them as
consequences ("another implement/test pass"), not as labels ("no").

## Cadence — `interval` on an option

Some options are not wrong to take, only wrong to take *too often*: "merge
what is waiting" chosen the moment each branch is ready gives one merge and
one full sweep per task. Put `interval: <seconds>` on the option and the
driver's take of it is **held** until that long has passed since the option
was last taken — across rounds of a `recur` workflow, since the record
outlives the run. The run reports `waiting_window` with `opens_at`, the
daemon's clock releases it then (moving the run and waking the driver), and
what accumulated during the wait is in the batch, because the driver may
re-select the same option while held to update its reason — the reason
confirmed at release is the latest one. Selecting another option cancels
the hold; the first take ever is immediate (nothing to pace against yet).

```yaml
standby:
  select:
    prompt: is there a branch with its evidence complete? then integrate.
    chooser: agent
    options:
      integrate:
        description: merge what is waiting — at most once per window
        next: merge
        interval: 300        # a 5-minute batch window
      wind-down: {description: the user ended the shift, next: end}
merge:
  instructions: merge every waiting branch with --no-ff; the sweep is the next step's.
  next: sweep
sweep:
  ask:                       # the gate between merge and sweep; who opens it
    prompt: master's tip is this batch's merge — sweep the merged tree?
    otherwise: self          # is this workflow's call: self, a role, or a person
  instructions: run the full suite over the merged tree.
  verify: "pytest -q"
  next: end
```

It is a cadence, not a permission: nobody is asked anything while a choice
is held, and a person confirming the option from the CLI or dashboard takes
it at once (journaled as an override). Put it on the option whose cost is
per-take — a merge, a deploy, a sweep — never on one whose delay loses
information.

## Timed steps — `timer:`

An `interval:` paces an agent's choices; a `timer:` moves the run when
nothing is being chosen at all. It is what a poller is written from — the
daemon wakes an idle session by transitioning the run, instead of a
reminder restating a step it was told to wait on:

```yaml
poll:
  instructions: run the poll; report what changed
  next: wait
wait:
  timer:
    every: 300      # seconds between fires
    max: 4          # fires per round
    then: poll      # each fire MOVES the run here (delivered to the
                    # session, waking it)
    after: end      # budget spent: the run moves here instead
  instructions: wait for the timer
  next: end         # the agent's own early exit
```

While the run sits at the timer step it reports `waiting_timer` — the
agent is told to end its turn, and the ReminderClock stays quiet: a timed
wait is not a stall, and polling it by hand is exactly the noise the watch
exists to remove. Each fire is a real state transition (a paid visit to
`then`, delivered like any arrival), the budget counts *polls per round*
across the round trip, and the fire past the budget closes the inner loop
at `after`. Fires count as visits, so size `max_visits` past `max`.

The tier outside the timer loop is `recur` — one round polls at most `max`
times, and the round keeps repeating. `recur: {auto: true}` (rather than
`recur: true`) hands the next round's `start` to the daemon, which performs
it the moment the round ends — the loop continues without the driver
performing each start, which is the point when the round is a wait. A human
still stops either form (`claunch cflow request --cancel`, abort, archive).

## Checklist gates — `checklist:`

A `verify` refuses a bad exit; a `checklist:` replaces the *decision to
advance* with a list of exit codes, and hands the transition to the daemon:

```yaml
landed:
  checklist:
    prompt: has this branch actually landed?
    then: review        # the step's ONLY exit
    poll: 60            # seconds between the daemon's re-measurements
    timeout: 30         # per-item command timeout
    items:
      - id: merged
        describe: a merge commit on the target lists my tip as a parent
        check: 'claunch gate landed-check'
      - id: frozen
        describe: the working tree is clean
        check: 'git diff --quiet && git diff --cached --quiet'
  instructions: |
    freeze the branch, file the request, and report what you froze
  done_when: |
    the half no command can answer is in the report
```

Write one when the step waits on a fact **somebody else establishes** and a
person needs to see which parts of it are true: did the parent merge this
branch, did the live server pick the merge up. Those decisions were carried
by step prose, and prose put the only readable account of them inside the
driving agent's report. A checklist puts it in `claunch cflow status` and on
the dashboard instead, as `[x] merged` / `[ ] frozen` / `[?] deployed`.

The rules, and the reason for each:

- **Exit 0 is true; anything else is false; unmeasurable is neither.** A
  command that times out or cannot be launched records `null`, and `null`
  never opens a gate. A broken check holds the run rather than releasing it.
- **`then` is the only way out.** `next`, `verify`, `awaits` and `timer` are
  all refused on the same step. An agent exit is a way past a condition that
  is false, and refusing it is the whole point.
- **The move waits for the step's `report` too.** Items are what a command
  can check; the report is the rest of `done_when`. A report does not open
  the gate — with a red item it moves nothing — it only stops being what
  holds it.
- **`poll` has a floor and `timeout` a ceiling**, exactly as `awaits` does:
  an item is a cheap question about state somebody else changed, not a way
  to run a suite on a loop.

A human override is still a human override: `claunch cflow goto <step>`
moves a run past a gate that will never go green, and is journaled as such.

## Landing queue — `landing_queue:`

A parent that integrates its children's branches can keep their landing
requests as run state instead of in its driver's memory:

```
landing_queue: {target: master}   # or `landing_queue: true`
```

Entries (one per issue: branch, tip, who asked, when, status) arrive from a
child's `enqueue-landing` trigger. The driving agent moves them with the
`landing_queue` MCP tool (`waiting`, `deferred`, `rejected`, back to
`requested`); `landed` is the daemon's, set when the tip is an ancestor of
`target` in the run's own checkout. When the run moves to `end` the engine
drops landed and rejected entries and carries the rest (a deferred one back
as requested) into the next run of the same workflow here, which is how a
`recur` workflow's queue outlives its round. The reset is journalled
`queue_reset`, shown in the payload's `landing_reset` and in the daemon's
round-start block, with a warning line where the issue board disagrees.

Two more keys, for a run that does not end between rounds (a session-long
sub run): `target` may use `{session}` for the driving session's name
(`target: '{session}-stack'`), and `reset_at: <step>` runs the same reset
whenever the run leaves that step by its own progress, so settled entries do
not pile up until the session's end.

## Run state — `editable:`, `skip`, ticked checklist items

A run's workflow is fixed when it starts: composed (with any `extends`
overlay), snapshotted, and read from the snapshot from then on. An overlay
can change any property, but only before the run exists. `editable:` is the
one door left open after that, for the paths it names:

At the top of the file, beside `steps:`:

```
editable:
  steps.review.skip:          # bool; the step's `skip` property
    describe: this round goes without peer review
  notes:                      # a free name
    type: text                # text is written by a person only
  fast:
    type: bool
    by: [user, agent]         # default: [user]
```

and in a step, a checklist item a person ticks:

```yaml
landed:
  checklist:
    then: review
    items:
      - id: approved
        describe: the person looked at the result
        by: user              # ticked, not measured: no `check:`
      - id: fast-path
        describe: the flag reaches the command
        check: 'test "$CFLOW_VAR_FAST" = true'
  instructions: wait for the landing
```

- **Who writes.** A person with `claunch cflow set <path> <value>` or the
  run page's state block on the dashboard (`POST /api/cflow/state`, the same
  write; the session is nudged to re-read); the driving agent with the `set_state` MCP
  tool, only on a path whose `by` lists `agent`. A `text` value is `by:
  [user]` and nothing else: the agent's own record goes on the issue board.
- **Paths.** `steps.<id>.skip` (a step with one plain `next` exit, never the
  start step), `steps.<id>.checklist.<item>` (declared by the item's own
  `by:`, never in `editable:`), or a name (`[a-z][a-z0-9_]*`).
- **Never backwards.** A skip is read when the run ENTERS the step: writing
  it while the run stands there, or after the run passed, changes nothing
  already under way. The passage is journalled `step_skipped`; a person's
  `goto` to a skipped step still lands on it.
- **Where values show.** The payload's `state` (and `claunch cflow status`)
  lists each path, its value and who wrote it last; commands (`verify`,
  checklist `check`) read `CFLOW_VAR_<PATH>`, e.g. `CFLOW_VAR_NOTES`,
  `CFLOW_VAR_STEPS_REVIEW_SKIP`. Every write is journalled `state_set`.
- **Per run.** Values do not carry into a `recur` round: the next round
  starts from the declared defaults.

A static `skip: true` on a step is the same property without the runtime
door; an `extends` overlay can set it for one composition.

## `triggers:` — daemon side effects, declared instead of asked for

Two things this daemon can do to a session have no tool a run can call for
itself: re-take its user-configured Y/N **status checks**, and recompose its
LLM **briefing** (the "what is it doing right now" the dashboard rail shows).
Before `triggers:` a workflow that wanted either wrote a paragraph asking its
agent to do it — and an instruction an agent may simply not reach is not a
mechanism.

```yaml
commit:
  instructions: commit the work, then report.
  triggers:
    - do: checks          # the daemon types a status-check refresh request
      at: leave           #   into this session once it advances past here
  next: review

work:
  instructions: implement it.
  triggers: [briefing]    # shorthand for `{do: briefing, at: enter}`
  next: review
```

`do` is one of:

- **`checks`** — the daemon queues the same refresh request the operator's
  button sends (`POST /api/sessions/{name}/status-checks/refresh`), and the
  agent answers it with the `status_checks` and `report_status_checks` MCP
  tools. A held driver is woken first and the request is typed after the
  respawn. It costs the driver a few lines of context, so put it where the
  answers have just changed rather than on every step.
- **`briefing`** — the daemon recomposes the session's LLM briefing. Nothing
  is typed into the terminal and the driver spends nothing; the cost is one
  call to the configured endpoint, so put it at the few positions an overseer
  actually reads the rail at.
- **`enqueue-landing`** — the daemon files this session's landing request on
  its PARENT's landing queue: the issues it holds `in_review` on the board,
  and the branch and tip its checkout has. It needs a parent whose workflow
  declares `landing_queue:`. When the parent cannot merge -- no parent
  session, one that exited, no run it drives, or a run with no
  `landing_queue:` -- the request goes to the nearest direct ancestor that
  can (a session that can merge also holds the `merger` role in the worker's
  mesh; a leader always counts), and with none to the session's mesh `leader`, but only a leader that
  is a direct ancestor or a sibling of the session or of one of its
  ancestors (the same parent; two sessions with no parent are siblings) --
  so a leader beside a free-role root parent takes it -- never a cousin or
  a child. Every target must run in this
  repository; of several queue runs a main run is taken first, then the
  first in order. With no target, or two leaders that could take it, it is
  skipped, journalled with the reason. Put it where the request has just been made, `at: leave` of the
  step that makes it, so a waiting loop does not file it again.

`at` is `enter` (the default — the run arrived here) or `leave` (the run
moved off, whichever edge it took). Spell it **`at`**, never `on`: PyYAML
reads a bare `on:` key as the boolean `true`, and the parser refuses that
with a message saying so.

Three properties to design against:

- **It fires once per visit, not per event inside the step.** Prose could say
  "after every commit"; a trigger fires when the run passes a moment. If you
  need per-event behaviour, the trigger is the wrong tool.
- **It is never a gate.** A trigger cannot hold a step, move a run or fail
  one. Every "could not" — no enabled status check, no `llm:` block, a
  driving session that exited — is journaled as `trigger_skipped` with its
  reason and the run carries on. That is why it is allowed on any step,
  including a `select`, and it is the opposite of `restart:`, which a
  checklist is required to gate on.
- **A missed one is not replayed.** The engine queues the entry as it
  performs the move and the daemon's claim is single-use, so a daemon that
  was down does not type a stale refresh request (or spend a stale LLM call)
  on its next boot. The evidence is in the journal either way: a
  `trigger_queued` with no `trigger_done` or `trigger_skipped` beside it
  names exactly the one that did not happen.

## `awaits:` — what the step is WAITING for

`verify` and `done_when` both answer "may this step be left?". `awaits`
answers "what is it standing still *for*?", and it is the only one of the
three the driving agent never acts on — the daemon does.

Without it a stalled run is on a clock: the reminder repeats the step's
instructions every interval and has no opinion about whether what the step
waits for has arrived. That is how a run ends up quoting a `verify` that went
green ten minutes ago. With `awaits`, the daemon runs the probe every `poll`
seconds and speaks **once, when its exit code changes** — and says nothing at
all while it does not.

```yaml
reflect:
  instructions: restart the live server onto the merge, then confirm it serves it.
  verify: "python tools/deploy_check.py --branch master"
  awaits: verify             # re-measure THIS step's verify; signal on change
```

Three forms, and there is no bare-command shorthand — a command is always
written under `probe`, so the reserved word can never be mistaken for one:

```yaml
plain:
  instructions: wait for the restart
  verify: "python tools/deploy_check.py --branch master"
  awaits: verify                                 # this step's own verify
knobs:
  instructions: wait for the restart
  verify: "python tools/deploy_check.py --branch master"
  awaits: {probe: verify, poll: 30}              # the same, with knobs
elsewhere:
  instructions: wait for the queue to drain
  awaits:
    probe: "python tools/queue_depth.py --zero"  # something else entirely
    poll: 30                                     # seconds; floor 15
    timeout: 10                                  # seconds; hard cap 30
    describe: the review queue has drained
```

The exit code is the fact. Output rides into the signal as evidence and is
**not** compared, so a probe may print a timestamp without "changing" every
sample. The first measurement at a position is a baseline and never fires:
the state a step arrives in is not news about it.

Write the probe as a cheap question about state something *else* changes —
read a file, ask git, poke a status endpoint. The ceilings enforce that
rather than asking for it: `timeout` may not exceed 30s and `poll` may not go
below 15s, both parse errors. "Wait until the suite is green" is the shape
this field invites and the one thing it must not become — a test run hung on
a probe is re-run for as long as the step sits there. Ask a cheap question
*about* the suite (did it run? is the marker newer than the tip?) instead.

`awaits: verify` is per step and never a default, deliberately. A `verify` is
contracted to run once, on the way out; sampling one every minute also demands
it be read-only and idempotent, and that is fair to ask of a command an author
nominated and unfair to impose on every `verify` already written. Nothing is
taken on trust either: the probe runs under `awaits.timeout`, never the
verify's own, so a suite nominated by mistake times out into "cannot measure"
instead of running on a loop.

What happens when it breaks is the safety story. A probe that cannot be
launched, or does not finish in time, is **no answer** — not the answer "not
yet" — so the ordinary clock reminder resumes for that step. Silence is only
ever granted while something is actually watching, and with no daemon running
nothing is: then `awaits` does nothing at all and the run behaves exactly as
it does today. The same is true of a run already in flight when the workflow
gains the field — a run reads the snapshot it started on, and an absent
`awaits` is today's clock.

## Sub runs — `kind: subflow`, `subflows:`, `awaits: {sub}`

A session drives one MAIN run. A **sub run** is a second state machine the
same session drives beside it — its own steps, gates and journal, in its own
slot (`.cflow/runs/<session>/sub/<name>/`) — for a side track the main run
should not have to model inline: an out-of-scope finding to file, a check
that runs while the main work continues, a measurement with its own gates.
Up to three stand at once. The main run never pauses for one unless you say
so; the coupling back is explicit and one-directional (below).

### The definition — a workflow file marked `kind: subflow`

```yml
# .claunch/workflows/found-issue.yaml   (or the global layer, same rules)
name: found-issue
kind: subflow
inputs:
  parent:  {required: true}       # who starts it must give this
  summary: {default: ""}          # optional, with a default
start: triage
steps:
  triage:
    select:
      prompt: in scope or out?  (inputs.summary is the one-line finding)
      chooser: agent
      options:
        out-of-scope: {description: file it, next: file}
        in-scope:     {description: fix it in the main run; no issue}
  file:
    instructions: create the issue with --parent <inputs.parent>; report its id
    done_when: the issue exists and its id is in the report
```

It lives where any workflow lives (project layer, then global, then the
package) and is found by NAME, so one definition serves every workflow that
calls it — and it may be started twice under two slot names. `extends:` and
project-layer `verify` overrides work on it exactly as on a main workflow.

Two things are different, and the parser enforces both:

* **`inputs:`** is only taken by a `kind: subflow` definition. Each input
  is `{required: true}` or `{default: <text>}` (a null value means optional
  with no default). A required one missing refuses the start; an unknown
  name given at start is refused too, never dropped. Values reach the
  sub run's `verify` / `check` commands as environment variables
  `CFLOW_IN_<NAME>` (upper-cased) and reach the agent as `inputs` on every
  payload. They are **never substituted into `instructions`** — a step's
  text id is content-only and must stay stable — so write "inputs.parent"
  in the prose and let the agent read the payload.
* A sub definition **may not** carry anything that is a fact about the
  driving SESSION's lifecycle: `recur`, `filter_roles`, `default_child_cflow`,
  `default_role`, `escalate`, nor `subflows:` / `awaits: {sub}` of its own
  (one level, by design). The main run already answers those; a second
  answer is a conflict, refused at parse.

### Starting one — by declaration, or by hand

A step of the MAIN workflow declares the sub runs the engine starts when the
step is **entered** (every visit that finds the slot empty or finished; a
slot still running is left alone):

```yaml
review:
  subflows:
    - {name: surfaces, workflow: surface-check, with: {base: auto}}
  awaits: {sub: surfaces, describe: the surface check has finished}
  instructions: ...
```

`name` is the slot (a run name: letters, digits, `.` `_` `-`; not `main`),
`workflow` the definition's name, `with` the input values as written — a
value like `auto` is handed through untouched and means whatever the tool
reading `CFLOW_IN_BASE` says (`changed_tests.py --base auto` is the
precedent). A declared start that fails (definition missing, not
`kind: subflow`, a required input absent, the ceiling of three) does **not**
fail the move: the main run has already arrived. It is journaled as
`sub_start_failed` and rides on the position's payload as `sub_errors` until
the next move, so the driver sees it where it reads the step.

The other door is the driving agent itself: the cflow `start` tool with
`sub: <name>` (+ `inputs`), for a side track only the agent knows it needs
— a finding mid-step is the typical case. Write that in the step's
instructions when it is the intended path, as improv-worker's `work` does
for `found-issue`. Either way a sub run needs an active main run: it is a
side track OF one, never a run of its own.

### Waiting on one — `awaits: {sub}` and `sub-done`

Coupling goes one way: the main run may wait for a sub run; a sub run's
gates never hold the main run. Two spellings, same fact:

```yaml
work:
  instructions: do the work; open side tracks as they come up
  awaits: {sub: all}                 # every sub run of this session finished
  next: gate
gate:
  instructions: record what the side tracks found; the gate itself is measured
  checklist:
    prompt: nothing still running on the side?
    then: review
    items:
      - id: subs
        describe: nothing still running on the side
        check: 'claunch cflow sub-done --all'
```

`awaits: {sub: <name>}` (or `all`) is the ordinary `awaits` with its probe
fixed to `claunch cflow sub-done <name>` / `--all`; poll, timeout and
describe apply as usual, and the daemon speaks once when the exit code
changes. `sub-done NAME` exits 0 when that sub run is done, 1 while it runs
or was aborted, 2 when no such sub run stands — the third answer is kept
apart so a gate waiting on a run nobody started does not wait forever.
`--all` exits 0 when nothing is still running (none, or all finished);
`--except NAME` (repeatable) leaves out a sub run the session keeps for its
whole life, which would otherwise hold "every side track finished" false.

### Sync points — `publishes:` and `awaits: {sub, at}` / `awaits: {main}`

When the two runs must meet more than once (a sub run that lives for the
whole session and hands the main run a result every round), wait on a
MILESTONE instead of on the end. A step `publishes: <name>` (or a list) when
the run leaves it by its own progress — a person's `goto` away publishes
nothing. The other run reads it:

```yaml
# the main workflow
request:
  instructions: ask the stack for a cut
  publishes: cut-wanted
  next: land
land:
  instructions: land what the cut holds
  awaits: {sub: stack, at: cut}
  next: review
```

```yml
# the sub definition (kind: subflow, started as sub run `stack`)
standby:
  instructions: keep the stack
  awaits: {main: cut-wanted}
  next: cut
cut:
  instructions: split the table into what lands now and what waits
  publishes: cut
  next: standby
```

A wait is counted, not timed: leaving an awaiting step records how many
publications it has seen, and the wait is over when the count moves past
that record — so a publication made before the reader got there is still
waiting for it. The record starts at zero for a main run, and for a sub run
at the count its main run had published when the sub run started: a sub run
started in round five does not take rounds one to four's `cut-wanted` as
new. One publication is left new: when the main run is waiting on that sub
run by name (`awaits: {sub: <name>}`), what it published on its way into
that step is a request the sub run is there to answer, and a sub run started
then — a stack archived and started again while the main run waits at
`land` — answers it. The record also names the run instance it was counted
against, so the main run reads a sub run started again under the same name
from its first publication. The probe is `claunch cflow published <main|sub> <milestone>
--step <step>`: exit 0 = something new, 1 = not yet, 2 = that run does not
stand; a checklist item can run the same command. A milestone await may
also name its own `probe:` (a repository that pins its gates to checkout
scripts); the probe replaces the command and the milestone still decides
what leaving the step consumes. `awaits: {main}` is only
for a `kind: subflow` definition, and a sub run still never waits on another
sub run. When each side's current step waits on the other and neither has
anything new, the daemon reports a **sync deadlock** once (journal
`sync_deadlock` in both runs) and moves nothing.

The daemon drives a sub run's own position like a main run's: an ask's
expiry, a held window, a timer, a checklist gate, its triggers, and its
`awaits` signal (every notice names the run: `run: <name>`). What it does
not do is restate a sub run's step on the reminder clock — the terminal is
shared, and the main run's reminder is the one it gives. A sub definition
may declare `landing_queue:` (a sub run that manages the session's children
is where their landing requests belong); one run per scope may hold it,
refused at start, and a child's `enqueue-landing` goes to whichever run
holds it.

### What the main run's end does to them

Finishing, aborting or archiving the main run — and a forced restart of it —
ends and archives its sub runs with it (`sub_ended` in the main journal,
`aborted` with reason "main run ended" in each sub journal). Design the sub
definition to finish on its own before the main run's wrap-up, or gate the
wrap-up on `sub-done --all` as above; a sub run is never something the
session has to remember to clean up.

## `ask:` gates ENTRY

An `ask` withholds the step's `instructions` until it is answered, so it goes
on the step that **performs** the irreversible action — not on one after it.
Several small approvals beat one big one: each then means exactly one thing,
and a refusal can route somewhere specific.

```yaml
ship:
  ask:
    prompt: reviewer passed this — approve the commit and push?
    from: [{role: leader, scope: ancestor}]
    otherwise: human
    timeout: 900
    on_decline: impl        # where a refusal goes; without it the run parks
  instructions: Commit and draft the PR from the run journal.
  next: end
```

Approvals are **per visit**: a loop that passes an `ask` twice asks twice, and
the second answer may differ. Do not design around that either — it is the
point.

## Loops

Cycles are legal and are warned about (`cflow show` prints them). Two rules:

- **A loop's exit must be a decision, and usually not the driver's.** A loop
  whose exit the agent chooses is a loop the agent will leave when it is tired
  of it. Make the exit a delegated or human `select`.
- **A loop needs a reachable end.** A start that can never reach a termination
  is a load error, not a warning. `max_visits` (default 25) is a backstop that
  parks the run for a human, not an exit.
- **A service loop is not a cycle.** A session that must run its rounds
  indefinitely (a leader's standing A -> B -> C -> A ...) declares top-level
  `recur: true` instead of a back edge: each round still reaches a real
  `end`, and the finished run files the start request for the next one — so
  the graph stays honest, each round gets its own journal, and `max_visits`
  keeps meaning the rework budget *within* a round. The driver cannot end
  the loop; a human stops it (`claunch cflow request --cancel`, or archive/
  abort mid-round). Use a back-edge cycle for work that must *converge*;
  use `recur` for work that must *keep happening*.

## Escalation — `escalate:` on the step a run ends through

`recur` says "this run happens again". `escalate` says "this run's work
continues under other rules":

    wrapup:
      instructions: ...
      escalate:
        workflow: feature-dev         # or the shorthand: escalate: feature-dev
        context: the follow-up needs a design pass   # optional

Ending the run through that step files an ordinary start request for the
named workflow (`by: escalate`). Nothing else is new — that request is the
same record `claunch cflow request` leaves — and everything follows from it:
a pending start is one of the two conditions that spare a finished run's
session from the daemon's kill-on-end, the done payload names the start its
driver must perform, and the request carries the driving session's beads
issue as an `issue: <id>` line in the context, so one board record spans both
journals.

One thing does stop it: a start request already waiting in the slot. The slot
holds one, and a request a person filed outranks a step's declaration — the
escalation stands down, the run ends the ordinary way, and `escalate_skipped`
in the journal says so with the waiting request's `by`. That is the same rule
`recur` follows, and it is also why one declaration files one hand-off when a
forced `goto` reopens a finished run and ends it at the same step again.

Use it where a round's ending is a change of procedure rather than a stop: a
worker round whose remaining work needs a design pass, an intake run that
turns out to need a review flow. Do not use it as a loop — that is `recur`,
and if two rounds of the same procedure are what you want, the graph should
say so.

### Escalation and `default_child_cflow` are different pairings

Both name another workflow, and they answer different questions. Read them
together when you write either:

    default_child_cflow    what a CHILD this session spawns starts on
    escalate               what THIS session starts next, after this run ends

`improv-worker` declares `default_child_cflow: improv-worker` — a worker's
sub-workers are workers. An `escalate: feature-dev` on that same file would
say something else entirely: this session stops being a worker round and
starts a different procedure. A side track that runs *beside* the round —
the `stack` a worker with children keeps — is neither: that is a sub run
(`start` with `sub:`), and the main run never ends for it.

### The three checks, and what each does NOT cover

An escalation that turns out to be unusable at the moment it fires costs a
whole round: the run has finished, there is no step to go back to. So it is
checked three times, in three different places, and they are not
interchangeable:

    check                     where            answered from      guarantees
    ------------------------  ---------------  -----------------  --------------------
    the declaration is whole  model.py parser  the file alone     required fields, no
                                                                  unknown keys, and the
                                                                  step can actually end
    the target exists         engine's         the workflow       a name that resolves,
    and what it demands       escalation_      files (layers      and the target's own
                              check, at        searched)          filter_roles, quoted
                              start and at
                              request
    this session may          engine's         the daemon (the    that THIS session's
    drive the target          _request_        session's mesh     role passes — or that
                              escalation, at   role)              nothing could ask
                              the ending

What the table is for, read row by row:

- The parser cannot know whether `feature-dev` exists — it has no layer search
  in reach (`model.py` imports nothing from this package). A file that parses
  is not a file whose escalation will work.
- `escalation_check` resolves the target with no daemon in reach, so its
  `resolves` / `filter_roles` fields hold anywhere. Its `role_check` field
  does NOT: that one asks the daemon, and it reads `unchecked: ...` when
  there is no mesh identity to hold against the filter.
- **`role_check` is a preview, not enforcement** — the same property
  `delegation_check`'s docstring states about its own output ("Reported at
  start time and never enforced there"). The escalation may be an hour away,
  and a session's role or mesh can change in between. That is why its refusal
  reads "would be declined" rather than "is declined".
- The run-time check is the only one that decides anything, and it has three
  outcomes, not two: approved (the hand-off is filed), refused (it is NOT —
  the run ends the ordinary way, and `escalate_declined` records why), and
  unenforceable (the hand-off IS filed, with `role_filter` recording that
  nothing could ask). Folding the third into either of the others is how an
  unchecked escalation comes to look checked.

A refused escalation on a `recur` workflow still files that workflow's next
round: a hand-off that could not happen must not also silence a service loop.

One ordering constraint holds all of this up, and it is in the engine rather
than in anything you write: the request is on disk BEFORE the run is saved as
done. `done` with nothing pending is the daemon's kill-on-end condition, its
clock samples that without taking the run's lock, and it does not look a
second time — so a request written even a moment after the save can arrive to
find the session already being ended. `recur` survives the same window only
because the clock carries a separate guard for it.

## Shape

- The file's own header is `name` and `description`. The description is the
  one line a person is given when something offers this workflow beside four
  others — `claunch cflow ls`, the dashboard's start panel, the spawn
  wizard's Workflow row — and every picker clips it to a line, so lead with
  what a round of it DOES and where it ends. Nothing enforces it: a workflow
  without one is offered as a bare name, which is how the wrong one gets
  started.
- Steps are defined **once** and wired by id, so a shared target (`next: impl`
  from three places) needs no duplication.
- Termination is omitting `next`, or `next: end`.
- A `select` routes only through its options — no `next` on the step. An
  option may carry `interval: <seconds>` — see its section above.
- `verify` is a gate to **leave** a step; `ask`/`gate` gate **entering** it.
  A select step takes neither.
- `done_when` states the leave criterion where no command can check it —
  see its section above.
- `awaits` states what a step WAITS for, so the daemon can signal the change
  instead of repeating the step on a clock — see its section above.
- `timer: {every, max, then, after}` declares a timed wait: the daemon moves
  the run on a schedule, ticking at most `max` times per round — see its
  section above.
- Steps should say what **evidence** to file in the report. Reports are
  journaled, shown live on the dashboard, and become the PR text; a step whose
  report is "done" has taught the agent nothing about what to record.

## Where the file goes

Two layers answer a name, nearest first:

| `<cwd>/.claunch/workflows/<name>.yaml` | this project only; **wins** |
| `~/.claude-launcher/workflows/<name>.yaml` | every directory on the machine |

Write to the project layer by default. Reach for the global one only when the
workflow is genuinely project-independent — a workflow that names this repo's
build command, test framework or module layout belongs to this repo, and
putting it where every project sees it is how one copy silently becomes two.

If it IS general, do not copy it by hand: `claunch cflow add <name>` promotes
this project's copy (parsing it first) and tells you if the project copy will
keep shadowing it. Never write the same workflow into both layers "to be
safe": that is two files to keep in step, and nothing warns you when they
diverge except the shadow note in `claunch cflow ls`.

### When only the CHECKS are project-specific — layer, do not copy

The usual reason a general workflow ends up copied into a project is one
field: `verify` (and `awaits`) name commands that exist in this repo and
nowhere else. Copying the file for that is the mistake the paragraph above
warns about, in its most tempting form — so the project file says what it
changes and inherits the rest:

    # .claunch/workflows/ci-flow.yaml -- the whole file
    extends: ci-flow          # the workflow of that name in a lower layer
    steps:
      test:
        verify: 'pytest -q -m "not slow"'
      deploy:
        ask: null             # no deploy gate in THIS repo

`claunch cflow add <name> --project --overlay` writes that stub for you.
Three merge rules, and they are the contract:

* two mappings merge recursively — naming one field of one step leaves every
  other step untouched;
* anything else replaces, lists included (a half-merged list has no reading
  an author could predict);
* an explicit `null` DELETES an inherited property. Omitting is how you
  inherit; `null` is how you say "not here".

The base is a workflow NAME, searched from the layer of the file that names
it downward — so a project file may extend the global copy of the same name,
and a global workflow can never reach up into one project's file — or a
`.yaml` path relative to the extending file. Chains are allowed; a cycle is
reported, not followed. Keep a layer to what it changes: the moment it holds
a copy of a step's prose it is the copy again, drifting with nobody watching.

## Who may drive it

A workflow written for one function in a fleet can say so, instead of hoping
the right session picks it up:

    filter_roles:
      type: whitelist        # whitelist = only these; blacklist = all but these
      roles: [worker]

The filter is about the DRIVER — the session that starts the run — never
about who it delegates to (that stays each decision's `from`). It is enforced
at `start`, against the driver's mesh role: a leader cannot start a
`whitelist [worker]` workflow by accident, and the refusal names the role it
holds. A driver with no resolvable mesh identity (standalone shell, no
membership, daemon down) is admitted with the fact journaled — the filter
guards a fleet's division of labour, and a standalone run has no fleet.
Role names are matched against the mesh's vocabulary at start time, not at
parse time, for the same reason a delegation's `role` is.

A workflow can also volunteer itself for a role, instead of waiting to be
picked:

    default_role: worker     # pickers auto-select this workflow when that role is chosen
    priority: 10             # tie-breaker when several volunteer for the same
                             # role — higher wins, and pickers list candidates
                             # in this order (0 when unstated)

Advisory, not enforcement: `filter_roles` still decides who may drive, a
picker never volunteers a workflow whose filter turns the chosen role away,
and a `default_role` the workflow's own filter refuses is rejected at parse
time as a contradiction.

A workflow can also name the run its *children* get — the two halves of a
delegation declared as a pair, from the parent's side:

    default_child_cflow: worker-flow   # or: default-child-cflow

A session driving this workflow that spawns a child without naming a run
gives it that one; a workflow declaring no pair gives its children no run at
all. Write it on the parent's half only — the child's role does not decide
this, because a role travels across every workflow while the pairing is a
property of the procedure the parent is actually running. A spawn that names
a workflow outright always wins, and `workflow: '-'` refuses the pair for one
child.

## Before you hand it over

- `claunch cflow show <workflow>` — prints the graph, each step's control
  points, cycle/unreachable warnings, any deprecated spellings still in
  the file, and which steps declare no completion criterion (neither
  `verify` nor `done_when`).
- `claunch cflow ls` — confirms the name resolves to the file you just wrote,
  and not to an older copy of it in the other layer. It prints each
  workflow's `description` beside its name, which is the description read the
  way the person picking one reads it: next to its rivals.
- `claunch cflow request <workflow>` — reports `delegation_check`: what each
  delegated step resolves to *right now*, and which would fall to a human. It
  never blocks; a leader that has not spawned yet is legitimate.
- The same command reports `escalation_check` when the file declares any
  `escalate`: which workflow each one resolves to, what that target's
  `filter_roles` demands, and whether this session's role would pass it right
  now. Read the `role_check` line as a preview — see the table under
  "Escalation" for what it does and does not settle.
- Read the file back and ask, for each step: *what stops this being skipped?*
  If the answer is "the agent will not skip it", that step has no control
  point.

## Anti-patterns

- **A checklist as a graph.** Ten linear steps, no gates. One step.
- **The self-serving `chooser: agent`** — see the rule above; this is the one
  that actually causes incidents.
- **A person asked what a command could answer.** If `verify` can decide it,
  a human waiting on it is pure latency.
- **One approval at the end covering everything.** Nobody can meaningfully
  approve "all of it"; approve the irreversible actions individually.
- **A prompt that argues.** See above.
- **Policy restated in a step.** Policy text lives in one prompt pack
  section; a step keeps its commands and gate conditions. In a v2 workflow,
  give the section an id on its heading (`### Title {#some-id}`) and write
  `${pack:<pack>#some-id}` where the text belongs: the compiler copies the
  section in, so every step that needs it gets the same wording
  (`docs/cflow-v2.md` 2.5.1).
- **`gate:`** — deprecated. Write `ask: {prompt: ...}`, which is the same
  human gate and can grow a `from` later. `cflow show` lists where it is
  still used.
- **`otherwise: self` as a default.** It is the one escape hatch, it is
  journaled as unanswered rather than approved, and it belongs only where
  proceeding unreviewed is genuinely better than stopping. Never put it on a
  step that ships, deletes or publishes. On a select, ask who bare `self`
  hands the choice to: if the step's own instructions tell the driver the
  decision is not theirs, bare `self` deadlocks that driver against the
  engine — declare the branch instead (`otherwise: self:<option>`) or hold
  for a person (`otherwise: human`).
"""


def write_skill(skills_dir: Path) -> Path:
    path = skills_dir / "cflow-author" / "SKILL.md"
    fsplan.write_text(path, SKILL_MD)
    return path
