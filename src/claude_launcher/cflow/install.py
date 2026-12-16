"""The ``/cflow`` skill: the execution protocol, and where it is written.

Registering the MCP server that backs it is :mod:`claude_launcher.install`'s
job — the tools ship in one merged server, so there is no cflow-only
registration to do here. This module owns the skill text (what ``/cflow
<workflow> [context]`` primes the agent with) and the copy of the packaged
workflows into the global layer that ``claunch install --global`` (and the
profile install) performs.

The workflows themselves are files under ``claude_launcher/workflows/``, not
strings in here. They were both once: an ``EXAMPLE_WORKFLOW`` literal that
``cflow example`` wrote, and a ``.claunch/workflows/feature-dev.yaml`` in
this checkout — and the two drifted, one teaching the deprecated ``gate:``
the other teaching ``ask:``. One file, read by everything, is the fix.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Dict, List, Tuple

from .. import atomic, fsplan
from . import state

SKILL_MD = """\
---
name: cflow
description: >-
  Run a declared claunch workflow (cflow) step by step via the cflow MCP
  tools, v1 (status/next/report) or v2 (flow_* tools). Use when the user
  types /cflow <workflow> or asks to run/resume a cflow workflow in this
  project, and whenever a user message arrives while a cflow run is waiting
  on something else.
---

# cflow — run a declared workflow step by step

Argument form: `/cflow <workflow-name> [extra context...]`. With no name:
call the `status` tool first — if a run is active, resume it; if `status`
carries a `pending_start` (a human asked from the dashboard/CLI for a
workflow to be started here), that is the answer; otherwise list candidates
(`claunch cflow ls`) and ask which one to run.

## Protocol

1. Call the MCP tool `start` with `{workflow, context}` (context = the extra
   arguments plus anything relevant the user said about the task).
2. The server feeds ONE step at a time. Execute the returned `instructions`
   completely, then file the step's completion report — `report {summary,
   details}` — and advance with `next {}`. The summary is 2–4 honest
   sentences on what actually happened; put evidence in `details` (commands
   run, test names, failure lines, files touched). Both fields are MARKDOWN
   — see "Reports are markdown" below. Reports are journaled, shown live on
   the daemon web dashboard, and become the PR text. Failures belong in the
   report too. If the payload carries `done_when`, that is the
   step's completion criterion: before calling `next`, check the statement is
   actually TRUE — and if it is not yet, keep working instead of advancing.
   If the payload carries `awaits`, the step declares something it is waiting
   for and the daemon is re-measuring it for you: end your turn rather than
   polling it by hand, and you will be sent a `signal` block the moment it
   changes. Silence there means "nothing new", NOT "still unmet" — and if no
   daemon is running, nothing measures it, so check it yourself before you
   conclude anything from quiet.
3. Act on the returned `status`:
   - `step` — do the work, then `report {summary, details}`, then `next {}`.
   - `report_required` — you called `next` without filing the step's
     report; call `report` first.
   - `verify_failed` — the step's verify command failed; its output is
     included and your report was discarded (the outcome it described did
     not survive). Fix the underlying problem, file a new `report`, and
     call `next` again. Never claim success: the server re-runs the command
     itself.
   - `select` with `chooser: agent` — decide per the prompt's criteria and
     call `select {option, reason}`.
   - `waiting_window` — you chose a PACED option (the workflow gives it an
     `interval`), and the interval since it was last taken has not passed:
     your choice is recorded and held, `opens_at` says until when. STOP your
     turn and do not poll — the daemon releases it at that moment, moves
     the run and nudges you (a "window opened" frame); without a daemon,
     your next `next` after that moment releases it. Until then keep doing
     the step's standing work, and if what the choice rests on changes,
     call `select` again: the same option with an updated reason replaces
     the held reason (the one confirmed at release is the latest), a
     different option cancels the hold. Nobody else is asked anything here.
   - `waiting_timer` — this step is a TIMED WAIT (the workflow's `timer:`):
     the run sits here and the daemon moves it on a schedule; `opens_at`
     says when, `fires`/`max` say how many polls the round's budget holds,
     and `then`/`after` say where it goes. STOP your turn and do not poll —
     the daemon transitions the run itself and nudges you (a "timer fired"
     frame); your next `next` past the moment leaves the step normally if
     there is no daemon. To close the round early, file a one-line `report`
     and call `next`.
   - `waiting_checklist` — this step is a CHECKLIST GATE (the workflow's
     `checklist:`): the payload's `checklist` lists every condition with its
     current state (`ok` is true / false / null for "could not measure", and
     null is never true), and the run leaves for `then` only when all of them
     are true AND this step's `report` has been filed. There is no agent exit
     — `next` here answers with the position, not with a move. So: do the
     step's work, file the `report` (do not save it for later, it is one of
     the two conditions), and STOP your turn. The daemon re-measures every
     `poll` seconds, moves the run itself and nudges you with a "checklist
     passed" frame carrying each item's exit code; without a daemon, a person
     runs `claunch cflow checklist --recheck`. Do not poll the conditions by
     hand, and never try to make an item true in order to open the gate — a
     gate you turned green yourself is the one thing it was built to refuse.
     An item with `by` instead of a command is ticked by whoever `by`
     names; when that is `user`, it is theirs to tick, not yours.
   - A payload carrying `state` — the workflow declares run state that
     stays writable while the run goes (`editable:`): each entry is a path,
     its value, who may write it (`by`) and who wrote it last. Read it as
     part of the step: a `notes` value is the person's instruction for this
     run, and a `steps.<id>.skip` that is true means the run will pass that
     step when it gets there. You write only a path whose `by` includes
     `agent`, with the `set_state` tool; a person's path (every text value,
     anything `by: [user]`) is theirs through `claunch cflow set` or the
     dashboard's run page. A nudge
     saying a person set the run's state means: call `status`, read
     `state`, carry on from where you are.
   - A payload carrying `landing_queue` — your children's landing requests,
     kept for you (the workflow declares `landing_queue:`). Read it instead
     of remembering who asked; record your decision on each with the
     `landing_queue` tool (`waiting`, `deferred`, `rejected`). `landed` is
     the daemon's, measured in git. `landing_reset` says what the last
     round's end dropped and carried over.
   - `select` with `chooser: user`, or `waiting_selection` — call `select`
     once to record your RECOMMENDATION with reasoning, then STOP your turn
     and write the decision brief below. Ask them to confirm with `!
     claunch cflow select <option>` or from the daemon web dashboard, and
     say that any option is theirs to take — your call recorded a proposal,
     it did not take the decision.
   - `waiting_approval` — a human gate (or the loop guard, when `reason` is
     `loop_limit`; or a delegated decision that reached a human, when it is
     `ask`, or that nobody refused but nobody could take, when the payload's
     `ask.skipped` is non-empty). STOP your turn and write the decision
     brief below — approve/hold are its two options. For a loop limit, the
     brief must say why the loop keeps repeating and what another pass
     would do differently; for an `ask`, who was meant to decide and why
     they could not (that is what `ask.skipped` is). Then ask them to
     approve with `! claunch cflow approve` or the web dashboard's Approve
     button. You cannot approve and must not simulate approval.
   - `waiting_answer` — the workflow delegated this decision to another
     session, and `ask.asked` says who. STOP your turn: present what you
     have so far and say who is deciding. You cannot answer it — not with
     `select`, not with `answer`, not by asking them over the mesh and
     acting on the reply. They record it themselves; you will be nudged.
     The user is not shut out of it, though, and the payload's `user_door`
     carries the press that settles it (`claunch cflow select <option>`, or
     `claunch cflow approve` for an approval): add ONE line saying who holds
     it and that they can answer it now if they want it — a person's answer
     lands over a responder's and closes the question. That is a door, not a
     gate: do not write them the decision brief, do not wait for them, do not
     raise it again. The run is not stopped on them.
   - `waiting_goto` — you asked for a position the workflow declares no
     route to (see *When the graph has no route*) and nobody has answered.
     The run does not advance until they do. STOP your turn and write the
     decision brief below; if the reason stopped being true, withdraw the
     request (`request_goto` with `cancel: true`) instead of leaving a
     question no answer helps. When it is answered you are nudged: an
     approval arrives as the new position, a refusal as `goto_request`
     with `decision: denied` on your next `status`/`next` — read the
     refusal's reason, say in your next report that it was refused and by
     whom, and continue on the declared route.
   - `status: step` or `select` where the payload says the decision was
     meant to be somebody else's — the workflow declared `otherwise: self`
     and nobody could be reached, so it is yours by default. Say so plainly
     when you report: nobody approved this, and reporting it as approved
     would be false. (A workflow that declares `otherwise: self:<option>`
     instead never reaches you here — the run takes the named option itself,
     journaled as unanswered, and you resume at the step after it.)
   - `waiting_approval` with `reason: declined` — a responder refused, and
     the workflow declared nowhere for a refusal to go. Relay the refusal
     and its reason (`declined.by`, `declined.reason`) in the responder's
     own words, ahead of any answer of your own, then write the decision
     brief below and stop: a human decides whether to override (`! claunch
     cflow approve`) or send the run elsewhere (`! claunch cflow goto
     <step>`). They are being asked to overrule someone who looked at this,
     so a brief that argues only your side is not enough to decide on.
   - `done` — report the run using the returned journal and finish. If the
     payload carries a `pending_start` filed `by: "recur"`, this workflow is
     a service loop: report this round's journal, then immediately start the
     next round (`start` with exactly the requested workflow and context) —
     UNLESS the request's `auto` is true (`recur: {auto: true}`): then the
     daemon starts the next round itself, and your instruction is to report
     the journal and END your turn; do not call `start` or you will race the
     clock. Never decide to stop the loop yourself — only a human ends it
     (`! claunch cflow request --cancel`, or archiving the run).
4. Resuming after a stop: when nudged (any user message), call `status`
   first to see whether the gate/selection was granted, then continue with
   `next`.
5. A session reminder's Cflow section that names a `step text id` instead of
   restating the step is not asking you to re-read anything. Search this
   conversation for that
   id ATTACHED TO THE STEP TEXT it was printed with; a bare mention (the
   reminder line itself) does not count. Found it: you still have the step —
   keep working, do not spend the turn on `status`. Not there: your context
   no longer holds it — call `recall {id}` and it hands the text back. Never
   reconstruct a step from memory, and never treat the id line as the step.
6. `pending_start` in a `status` payload = a request for a workflow to be
   started in this session — filed by a human (from the dashboard or
   `claunch cflow request`), or `by: "recur"` when a recurring workflow's
   previous round finished. You perform the start: check it makes sense for
   what you are doing, tell the user you are starting it, then call `start
   {workflow, context}` with exactly that workflow (its `context` is the
   requester's own words — carry it through, adding anything relevant from
   the chat). If a human request is clearly wrong, do NOT start it: say why
   and stop. A recur request is never wrong to fulfil — it is the loop the
   workflow declared. The request clears once you start.

7. `triggers` in a `status` payload names daemon side effects this step
   declared — what the daemon does here, not what you do. `{do: briefing}`
   costs you nothing: the daemon recomposes this session's dashboard
   briefing on its own and types nothing, and `{do: enqueue-landing}` files
   your landing request on your parent's queue (when the parent cannot
   merge: the nearest ancestor's that can, else your sibling mesh leader's)
   by itself -- nothing for you to send. `{do: checks}` is the one that
   reaches you: at the moment it declares, the daemon types a
   `[claunch status-check refresh]` block into this terminal, and answering
   it — `status_checks`, then `report_status_checks` with every enabled id
   — is the whole of your part. Do not anticipate it: if no status check is
   configured, no request is sent, and reporting one unasked is reporting
   against a list you have not read. A trigger never blocks `next`, so a
   request that has not arrived is not something to wait for.

## Run details use Markdown

Write the `start` tool's `context` as Markdown for the Run details panel.
Use short paragraphs, headings for distinct topics, and lists for evidence.
Put paths and commands in backticks and multi-line output in fenced blocks.
Do not wrap the whole response in a code fence or emit raw HTML.

## Reports are markdown

`summary` and `details` are rendered as markdown on the daemon web
dashboard, so write them as markdown and not as one wall of prose — a
report is read by a person who did not watch you work, and the shape is
half of what makes it readable.

- Line breaks are kept. A single newline is a line break, so one fact per
  line stays one fact per line; a blank line starts a new paragraph.
- Evidence goes in a `- ` list, not a comma-spliced sentence. Nest with two
  spaces. Numbers, paths and test counts are the point — put them on their
  own lines.
- Commands, file paths, test ids and identifiers go in `backticks`.
  Multi-line output — a failure trace, a diff, a test tail — goes in a
  fenced ```` ``` ```` block, which is the only thing that keeps its exact
  spacing.
- `**bold**` for the verdict of a section, `## ` headings only when
  `details` is long enough to have sections. A short report needs neither.
- A pipe table (`| axis | value |` with a `|---|---|` rule) is right for
  (axis, tree, value) evidence and wrong for anything else.
- Underscores in names are left alone, so `test_web_topology.py` is safe to
  write bare — but backtick it anyway and it reads as what it is.

The one rule that is not about markdown: the summary still has to be true,
and the shape must not be used to make a thin result look thorough.

## Asking a person to decide

Every stop above ends with a person being asked something. What you write
there is the whole basis they have for answering — they did not watch you
work, and the payload's own text is a stub. A one-line "I recommend X,
confirm with `! claunch cflow select X`" is not a request; it asks them to
ratify a decision you already made. Write a brief that could change their
mind, and cover:

- **The decision, in one line.** What is actually being chosen — not the
  step id, not the workflow's phrasing repeated back.
- **What it rests on.** Concrete evidence, checkable: commands run, tests,
  commit hashes, files touched, the failure line. Not adjectives. If a
  number is the reason, give the number.
- **What each answer costs, holding off included.** What taking it does,
  what it forecloses, which options can be undone later, and what piles up
  for as long as the gate goes unanswered. Not deciding is one of the
  answers available to them, and it has a price they cannot see from where
  they stand — you can.
- **Your recommendation, and what would overturn it.** Say which you would
  take and why, then name the evidence that would flip you. A
  recommendation with no such condition is a demand wearing a hedge.
- **The weakest part of your own case.** What you could not check, what you
  are guessing at, where the suite is thin. Hiding it buys a confirmation
  that was never really given, and you are the only one positioned to see
  it.
- **How to answer, and that the answer is theirs.** The exact command or
  button, plus the standing fact that they may take an option you did not
  recommend, or ask you for more before deciding.

A worked example of what this catches: "the live server is serving
pre-merge code — restart now?" is a polite, clear, useless request. What
the reader is weighing is none of it — whether a restart cuts the sessions
attached right now, whether it can be undone, and what keeps accruing if
they leave it. Politeness was never the missing part.

Put it to them as a request, not an instruction. No manufactured deadline,
no re-asking a gate that is already waiting, no "just confirm" — pressure
applied to a decision that is not yours is how a run collects a rubber
stamp instead of a judgment. Length is not the goal either: this is a
brief, not a report. Say the deciding things and stop.

## A new task is a new run

A run is one task — the context it started with. When a user message is a
genuinely NEW requirement (a different feature, an unrelated fix, "actually
do X instead") rather than feedback on the current work, do not fold it into
the run: reports filed while moonlighting describe work the workflow never
asked for, and the journal stops being a true account. Refuse explicitly —
say the new task is outside this run and why — then get the old run retired
and a fresh one started:

- Run still ACTIVE: present the choice; the user makes it. Either finish
  the current run first and bring the new task after, or retire the run
  now — the user archives it (`! claunch cflow archive`, or the
  dashboard's Archive button) and you `start` fresh with the new task as
  context, or the user gives the explicit go-ahead for `start` with
  `force: true` (aborts + archives; state and journal are kept). Never
  absorb the task silently, never force on your own initiative.
- Run FINISHED (done/aborted): it is closed — do not stretch it to cover
  new work, and do not do the task bare when it is the kind of work the
  declared workflows exist for. Report the finished run's journal if you
  have not yet, then guide the start: propose the workflow and context
  (`/cflow <name> <context>`), and call `start` once the user confirms.
  `start` archives the finished run automatically; nothing is lost.
- NOT new tasks: clarifications, corrections to the current step's work,
  answers to questions you raised, scope the user adjusts within the same
  goal. Those stay in the run. A `pending_start` is also not this
  section's case — it is already an explicit request; follow the protocol
  above.

## Sub runs — a side track beside the main run

The run you drive by default is the session's MAIN run: every tool call
with no `run` argument is about it, exactly as before sub runs existed. A
**sub run** is a second run the same session drives beside it, in its own
slot, from a definition marked `kind: subflow` — a step of the main
workflow may declare them (they then start by themselves when the step is
entered; see `subs` on the main run's `status`), or the step's instructions
tell you to open one yourself: `start` with `workflow: <definition>`,
`sub: <name>` and `inputs: {...}` (its declared inputs; a required one
missing refuses the start). A sub run needs an active main run and at most
three stand at once.

Driving one is the same protocol with one extra argument: `status`,
`report`, `next`, `select`, `recall` and `request_goto` take `run: <name>`
to act on that sub run instead of the main one. Every payload of a sub run
says so (`sub`, `parent_run`, `inputs`) — read it, because step ids and
text ids overlap between definitions. Omit `run` and you are back on the
main run; do not carry a sub run's step into the main run's report.

The main run waits on a sub run only where its workflow says so (`awaits:
{sub: ...}` or a checklist item running `claunch cflow sub-done`): then
the daemon tells you when the side track finished — do not poll it. When
the main run finishes, is aborted or is archived, its sub runs are ended
and archived with it; `sub_ended` in the main run's journal says which.
A position payload carrying `sub_errors` means a declared sub run could
not be started — the main run moved anyway; start it by hand or report
the definition problem.

Some steps meet the other run halfway: an `awaits` payload carrying
`milestone` and `from` is waiting for that run to publish the milestone
again (a step's `publishes:`, recorded when that step is left). The
daemon signals you when it arrives — do not poll it. A notice with a
`run: <name>` line is about that sub run: act on it with `run: <name>`.
A `sync deadlock` notice means your main run and a sub run wait on each
other; nothing was moved — decide which side acts first.

## When the graph has no route

Sometimes the run has to go somewhere the workflow declares no transition
to: a merge turns up work that belongs to a step already passed, a finding
invalidates the outcome a step was reported on. The position is a human
control (`claunch cflow goto`), and your shell is denied it by the harness —
so attempting it yourself produces a permission failure, records nothing and
asks nobody. `request_goto` is the door that exists instead.

- Call it with the `step` you need and a `reason`. It files a REQUEST and
  moves nothing; the run stops advancing until a person answers.
- Then STOP your turn and write the decision brief below. What it must
  carry, on top of the usual: what you found, why the declared route cannot
  carry it, what redoing that step costs (work thrown away, time), and what
  continuing without the move costs. Say plainly if you are not certain the
  step needs redoing — that is the part they cannot see.
- They answer with `! claunch cflow goto --approve` or `--deny`, or from the
  dashboard's workflow panel. They may also send the run to a THIRD step
  (`! claunch cflow goto <step>`), which answers your request too. Any of
  the three is theirs to take.
- You cannot approve it, and a refusal is an answer, not an obstacle: it
  means continue on the declared route, and your next report says so.
- Not for a route the workflow DOES declare — that is `next`/`select`. Not
  for a step you are already on. Not a way around a gate: a gate you jump
  is a gate nobody approved, and the journal records who asked for the jump.

## Moving a child's run (leaders)

A run you have verified as parked somewhere wrong — a gate defect, work that
landed under a step the graph will not leave — and that belongs to a session
in YOUR subtree is `request_child_goto`, never your own `request_goto` and
never the human's `claunch cflow goto -t <session>` retyped by you.

- Call it with `session` (the child), `step`, and a `reason` that carries
  your verification: the git command and its output, the journal line. The
  reason is the whole basis the person answering has — they did not watch
  the child's run.
- It files a request on the CHILD's run (which then holds at
  `waiting_goto`) and opens an approval card in the web UI. The person
  approves or denies there; an unanswered card counts as approved after its
  deadline (5 minutes by default) and the move is applied.
- You are told the outcome in your terminal; the child is nudged. Do not
  poll — carry on with other work, and take the request back with
  `withdraw: <request id>` if the reason stops being true.
- The daemon checks the authority: the target must be a session you spawned
  or one of its descendants. A peer's run, your parent's, and your own are
  all refused — the first two are nobody's to move but a person's, the last
  is plain `request_goto`'s job.

## Answering for someone else

Other sessions' runs may delegate a decision to your role — a run asks the
relatives its workflow names in the spawn tree: its ancestors, its siblings,
the mesh's roots (the sessions no one spawned) where the workflow says so,
and its own descendants only where it says so too (a worker's review goes
first to a reviewer the worker spawned for it). If you were spawned as
somebody's reviewer, their questions are yours. That is independent of
whether you are running a workflow yourself. A `decide` message on the mesh
is the doorbell; `asks` is where the question actually lives.

1. Call `asks {}` when a mesh message says a run needs a decision, whenever
   you are nudged, and before going idle. It lists what is waiting on you:
   the question, the options you may answer with, and the deadline.
2. Investigate before deciding. You were asked *because the run does not get
   to decide this one* — so check the actual code, tests and diff, not the
   asking agent's account of them. An approval you granted on the strength
   of the request text is worth nothing.
3. Call `answer {ask, decision, reason}`. The decision must be one of that
   request's options, or `abstain`. Put what you actually checked in
   `reason`; it is journaled and a human reads it.
4. `abstain` when you have no basis to decide — it passes the question to
   whoever is next, which is strictly better than a guess. Do not abstain
   to avoid the work of looking.
5. You never receive the asking step's instructions, and must not do its
   work, take over its run, or tell it what you would have implemented.
   Decide, say why, and stop.

You cannot answer a request that was not put to you, nor one from your own
run. Both are refused; neither is a thing to work around.

## cflow v2 runs (flow_* tools)

A v2 run (its opening says `cflow v2`, or `flow_status` answers with a
`workflow` while `status` is idle) is driven with the `flow_*` tools, not
`status`/`next`/`report`. Everything above about honest reports, asking a
person well, and never granting yourself what a person grants holds for it
unchanged; these are the parts that differ.

1. **Every user message: `flow_status` first.** It is the current truth.
   Read what the run is waiting on — `tasks` (yours to do), `choices`
   (yours, or the user's when `chooser: user`), `asks` (a question put to a
   person or a responder), `waits` (the daemon's clock), `move_request`
   (your own pending request) — before acting on the message.
2. **A new task is a new run here too.** The run is one task. When a user
   message is a genuinely NEW requirement and the run is not on a step that
   covers it — most often because it is waiting on a person (an end
   decision, a `chooser: user` choice, an ask) — do NOT do the work outside
   the run: no edits, no commits, no board issue moved to in_progress for
   it. A run left waiting while the session works elsewhere is the failure
   this rule exists for (claunch-kgfr5). Instead, in this order:
   - If the open question itself offers a way to take the work (an end
     decision with a `new-task` option), tell the user that the answer to
     that question is how the work gets in, raise the question on their
     dashboard with `flow_nudge {message}`, and stop. You cannot answer a
     user's question for them.
   - Otherwise, if the definition marks a node `force_target` that starts
     the work over (a worker's `round` — a new round from intake), file
     `flow_request_move {node, reason}` naming the new task in `reason`,
     then stop your turn and write the person a brief: where the run must
     go, what it cancels, and what staying costs. They answer from the run
     page (Move / Refuse), the terminal strip, or
     `claunch cflow2 move --approve|--deny`. Then `flow_nudge {message}` so
     the request reaches them even when they are not watching this terminal.
   - Otherwise the run must be retired first: the user aborts it
     (`claunch cflow2 abort`) and you `flow_start` fresh with the new task,
     or the user gives the explicit go-ahead for `flow_start` with
     `force: true`. Never force on your own initiative.
   Clarifications and corrections to the current task are not new tasks;
   they stay in the run.
3. **A pending move request holds you.** Until a person answers it,
   `flow_report`, `flow_select`, `flow_fork` and `flow_approve` are refused.
   Do not work around it; withdraw it (`flow_request_move {cancel: true}`)
   if its reason stopped being true. A refusal stays on `move_request` with
   `decision: denied` and the person's reason: continue on the declared
   route and say in your next report that the move was refused and by whom.
4. **Waiting on a person means stopping.** A `chooser: user` choice, an ask
   that reached a human, a loop or visit limit, a halt — all are answered
   outside your tools (`claunch cflow2 select|approve|extend|resume`, or
   the web dashboard). Present the question and your recommendation, call
   `flow_nudge {message}` once (it raises a card, a notification-history row
   and the bell's count on the dashboard, v1 runs included; it is refused
   when nothing waits on a person, and one card per run settles by itself
   once they act), then end your turn; you are nudged when it is answered.
   Waits fire on the daemon's clock; do not poll them.
5. **A task you cannot report the normal way is a request too.** When
   only a person may report a task's result (a forced report: your own
   report is refused, or the result is theirs to decide), do NOT write
   the user a `claunch cflow2 report ...` line to type. File
   `flow_request_move {node: <the task's instance>, outcome, value, reason}`
   with the evidence in `reason` (the verify's `last_verify` tail, the
   command you ran and its exit code), then stop and write the brief. The
   person answers from the run page (Report / Refuse), the terminal strip
   or `claunch cflow2 move --approve|--deny`. The task's `verify` still
   runs on their grant: a verify that fails on the work itself is fixed,
   not asked past.
6. **A person may move the run while you are stopped** (`claunch cflow2
   move <node>`, which also supersedes a pending request of yours). After
   any nudge, `flow_status` is the current truth, even if it puts you back
   on a task you already finished.
7. **A task may call a procedure it lists in `calls`.** `flow_call
   {procedure, node, with}` starts it as a nested run; drive that run with
   the flow_* tools under the scope in `called.scope` (`flow_status`
   `calls`). The calling task waits until the callee ends, then is back in
   `tasks` with `call_result` — report it as usual. A procedure not in the
   task's `calls` is refused: do not run its steps by hand instead.
8. **A task's prompt may come as its `text_id` only.** Every task and
   choice that carries a prompt carries its `text_id`. A whole reply after
   the MCP process restarted (`reply.why: first`) or the periodic one
   (`full_every`) leaves out the prompts this session was already sent in
   full (`prompt_omitted: true`, listed in `reply.prompt_omitted`): use
   that text from your conversation. If your context was compacted and it
   is not there, call `flow_status {recall: [<text_id>]}` — it answers the
   current full text, or `stale_id` with the ids open now. Do not work
   from a prompt you do not have.
9. **Results you already hold go in one call.** When the work for the
   next nodes is already done (a report whose choice you can already
   answer from what you read, a chain of agent choices, tasks whose
   results you already have), give them to one `flow_report`: `select
   {node, option, reason}` picks the choice the report opens, and `steps`
   adds more in order (`{node, outcome, value, text, select}` or `{node,
   option, reason}`; name later nodes by label). Each step is checked and
   journaled as its own call; the batch stops at the first refused step and
   after a verify, ask, wait or person's choice opens, and `batch` in the
   reply says how many applied and why it stopped. A later report applies
   only to a task you were given before (an earlier visit); a task on its
   first visit stops the batch and comes in the reply. Do not batch a step
   whose task you have not done yet, or a pick that needs the reply first.
10. **Response schema v3 (when the daemon sets `flow_reply_schema: v3`).**
   Every flow_* reply carries `schema: "cflow2.mcp.v3"`, `run`, `scope`,
   `status` and a schema-validated `next`; `tasks[].returns` and
   `next.returns` are JSON Schema. The default is a summary (current task or
   choice prompt, open ids, waits/asks, terminal state); `flow_report`,
   `flow_select` and `flow_call` answer with a receipt (`recorded`, `open`,
   `next`). Read the run state back with `sections=[...]` (e.g. `tasks`,
   `choices`, `data`, `result`, `collections`), `results=[keys]` or
   `full=true`; these always read the current run state, not a stored
   snapshot. Every reply carries `as_of` (`observed_at`, `state_revision`,
   `run_seq`) and `changed_since_reference` (`true`/`false`/`unknown`) with
   its comparison target in `reference` (`reference` when you passed
   `observed_at`/`state_revision`, `session_last` for this session's last
   reply, `unavailable` when there is nothing to compare). `unknown` does
   not mean unchanged: re-read with `sections` before acting on an old view.
   The v2 rules above (text ids, recall, delta) still hold.

## Rules

- One step at a time. Do not skip ahead, merge steps, or invent steps
  (a v2 batch of results you already hold, item 9 above, is still one
  step per node).
- Workflows may loop (a `visit` counter > 1 means you are on another pass).
  Gates and selects apply on EVERY visit — a previous approval does not
  carry over.
- Reports must reflect reality, including what failed or was skipped. They
  are watched live by humans — write them as status updates for a reviewer,
  not as praise for yourself.
- Approvals and user selections happen OUTSIDE your tools (CLI / `!`
  commands / the web dashboard); nothing you can call grants them. So does
  granting a `request_goto`: the tool files the request, and no arrangement
  of tool calls answers it. The same
  holds for a delegated decision: `answer` acts on OTHER sessions' runs and
  refuses your own, so there is no arrangement of tool calls that unblocks
  a gate on you.
- The human's `claunch cflow ...` commands find the run from wherever their
  shell stands: the CLI walks up from the shell's directory (a chat
  session's `!` shell is often pinned inside a git worktree under the
  project root, while the run is keyed to the root) and, when a session is
  named (`-t` or the session env), falls back to the machine's run
  registry. If the user still gets "no active cflow run", the fix is
  `-t <session-name>` (this session's name — see the payload or
  `$CLAUNCH_SESSION`), or running the command from the run's own directory.
  Relay exactly that; do not invent flags or have them hunt for
  directories.
- Gates and selects apply on every visit, and so do delegated decisions: a
  loop that passes an `ask` twice asks twice, and the second answer may
  differ from the first.
- A human may force the run's position while you are stopped
  (`claunch cflow goto <step>`), including in answer to a `request_goto` of
  yours, and including to a step you did not ask for. Whatever `status`
  serves after a nudge IS the current truth — even if it revisits a step you
  already finished.
- If a tool returns an error about no active run, `start` one. If `start`
  errors because a run is ALREADY ACTIVE, do not retry and do not force:
  call `status` and resume that run — unless the user explicitly asked for
  a new/different workflow. In that case the active run must be retired
  first: ask the user to archive it (`! claunch cflow archive`, or the
  Archive button on the daemon web dashboard), or — only with the user's
  explicit go-ahead — call `start` with `force: true`, which aborts the
  active run and archives it (state + journal are kept, not lost). Never
  pass `force` on your own initiative.
- Finished (done/aborted) runs never block: `start` archives them
  automatically and begins the new run. That is the mechanics only —
  whether to start one for a task the user just handed you is decided
  per "A new task is a new run" above: close out the old run, confirm
  the workflow with the user, then start.
- A run can be replaced under you (someone archived it and started another,
  or started one from the dashboard). Then a tool answers that the run you
  were driving *is not the run here any more* — nothing was applied. Do not
  retry: call `status`, tell the user the run changed, and continue from
  whatever position `status` reports.
"""


def write_skill(skills_dir: Path) -> Path:
    path = skills_dir / "cflow" / "SKILL.md"
    fsplan.write_text(path, SKILL_MD)
    return path


#: Outcomes of seeding one packaged workflow into the global layer.
SEEDED = "seeded"  #: nothing was there; the packaged copy is now
UNCHANGED = "unchanged"  #: what is there is byte-for-byte the packaged copy
KEPT = "kept"  #: something different is there, and it was left alone

#: What ``claunch cflow update`` distinguishes beyond the seed itself. Two of
#: them are not contradictory to ``KEPT`` — KEPT is what seeding *did* (left it
#: alone), these are why, so KEPT is refined into one of them before a human
#: sees it.
STALE = "stale"  #: exactly the bytes we seeded; the packaged copy has moved on
EDITED = "edited"  #: differs from both the packaged copy and what we seeded
UNKNOWN = "unknown"  #: no seed record, so stale and edited are indistinguishable
RETIRED = "retired"  #: we seeded it, and the package no longer ships it

#: The sidecar that remembers, per global workflow file, the sha256 of the
#: packaged bytes it was seeded from. File *names*, not workflow names — a
#: sidecar of stems would collide the moment two workflows share a stem.
SEED_RECORD_NAME = ".seeded.json"


def _sha256(path: Path) -> str:
    # Through the plan, so a dry run hashes the bytes it would have left.
    return hashlib.sha256(fsplan.read_bytes(path) or b"").hexdigest()


def _same_bytes(src: Path, dest: Path) -> bool:
    """Whether ``dest`` holds exactly ``src``'s bytes (False when absent)."""
    theirs = fsplan.read_bytes(dest)
    return theirs is not None and theirs == fsplan.read_bytes(src)


def seed_record(workflows_dir: Path) -> Dict[str, str]:
    """The file-name -> sha256 map recording what was last seeded.

    Absent or unreadable means there is no record, not that there is nothing
    to remember: a layer seeded before the sidecar existed comes back empty,
    and every file in it is then ``UNKNOWN`` — the honest answer, because
    nothing can tell stale from edited without the memory.
    """
    path = workflows_dir / SEED_RECORD_NAME
    try:
        text = fsplan.read_text(path)
        if text is None:
            return {}
        data = json.loads(text)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_seed_record(workflows_dir: Path, record: Dict[str, str]) -> None:
    """Write the sidecar atomically — a torn half-JSON is a trashed memory
    that turns every future file ``UNKNOWN`` for no good reason."""
    path = workflows_dir / SEED_RECORD_NAME
    text = json.dumps(record, indent=2, sort_keys=True) + "\n"
    if fsplan.active() is not None:
        fsplan.write_text(path, text)
        return
    with atomic.scratch(path) as tmp:
        tmp.write_text(text, encoding="utf-8")
        atomic.replace(tmp, path)


def worktree_state(src: Path, dest: Path, record: Dict[str, str]) -> str:
    """How a file in a layer relates to the packaged copy, given the record.

    ``STALE`` is the case ``cflow update`` exists for: the layer copy is
    exactly what we seeded (it equals the recorded hash) and the packaged
    copy has since moved — replacing it loses nothing a human wrote. ``EDITED``
    is the dangerous one: it matches neither the package nor the record, so a
    person changed it since seeding, and a refresh must not be silent about
    it. ``UNKNOWN`` is EDITED's twin without proof — no record at all.
    """
    if _same_bytes(src, dest):
        return UNCHANGED
    recorded = record.get(dest.name)
    if recorded is None:
        return UNKNOWN
    return STALE if _sha256(dest) == recorded else EDITED


def example_workflow() -> Path:
    """The packaged workflow ``claunch cflow example`` scaffolds from."""
    return state.bundled_workflows_dir() / "feature-dev.yaml"


def install_workflow(src: Path, dest: Path, force: bool = False) -> str:
    """Copy one workflow file into a layer; report what became of it.

    Bytes, not text: a workflow that arrives with different line endings than
    it left with is a workflow that will look modified forever after.
    """
    if fsplan.is_file(dest) and not force:
        return UNCHANGED if _same_bytes(src, dest) else KEPT
    fsplan.copyfile(src, dest)
    return SEEDED


def seed_global_workflows(force: bool = False) -> List[Tuple[str, Path, str]]:
    """Copy the packaged workflows into the global layer, for ``install``.

    A seeded file is an ordinary file from that moment on — a human edits it,
    a project overrides it, ``claunch cflow add`` joins more to it. So a
    re-install must not undo an edit: a destination that differs from the
    package is reported and left alone unless ``force``. That is the whole
    price of copying rather than reading the package at resolve time, and it
    is the deliberate one: the global layer is meant to be yours.

    Each seed also writes the sha256 of the *packaged* bytes into
    `.seeded.json` — the memory ``cflow update`` needs to tell a stale copy
    (still byte-for-byte what we seeded, package moved on) from an edited one
    (a person changed it since). A file left alone gets no record entry: an
    edit is not a seed.
    """
    dest_dir = state.global_workflows_dir()
    sources = list(state.bundled_workflows())
    # Sidecar assets (verify scripts) ride along under the same edit-respecting
    # rules — a workflow whose verify command looks them up in this layer is
    # broken without them.
    sources += [(src.stem, src) for src in state.bundled_workflow_assets()]

    record = seed_record(dest_dir)
    outcomes = []
    for name, src in sources:
        dest = dest_dir / src.name
        outcome = install_workflow(src, dest, force)
        # A seed (or an identical re-seed) is the moment the record is made:
        # the packaged bytes are what the layer is now seeded from. An edit is
        # deliberately not recorded, so it stays "edited" to update.
        if outcome in (SEEDED, UNCHANGED):
            record[dest.name] = _sha256(src)
        outcomes.append((name, dest, outcome))
    write_seed_record(dest_dir, record)
    return outcomes


def update_global_workflows(
    names: List[str],
    force: bool = False,
    can_ask: bool = False,
) -> List[Tuple[str, str, bool, str]]:
    """Bring stale global workflows up to the packaged copy — ``cflow update``.

    Returns ``(name, outcome, applied, detail)`` per bundled workflow (or only
    the requested ``names``). The states are the seed outcomes plus
    ``worktree_state``: an ``UNCHANGED`` file is left alone, a ``STALE`` one is
    overwritten (it is still the bytes we seeded, so nothing a human wrote is
    lost), and an ``EDITED`` or ``UNKNOWN`` one is copied aside to a single
    ``.bak`` slot and then overwritten — but only with ``--force``, or after a
    live person accepted the prompt. ``applied`` records which actually
    happened, so the caller reports the real outcome rather than assuming.

    ``can_ask`` is the isatty guard, not a silent yes: when a real person is
    at a terminal, the overwrite of an edited file is offered as a question
    and only proceeds on an explicit answer. A script or an agent session
    (which sets ``$CLAUNCH_SESSION``) cannot be asked, and must pass
    ``--force`` explicitly. That is the whole distinction — an agent's "yes"
    is not the operator's.

    A copy the record says we seeded but the package no longer ships comes
    back ``RETIRED`` and is removed under the same rule
    (:func:`_retire_unpackaged`).
    """
    dest_dir = state.global_workflows_dir()
    sources = list(state.bundled_workflows()) + [
        (src.stem, src) for src in state.bundled_workflow_assets()
    ]

    record = seed_record(dest_dir)
    outcomes = []
    for name, src in sources:
        if names and name not in names:
            continue
        dest = dest_dir / src.name

        if not fsplan.is_file(dest):
            outcome = SEEDED
            detail = "installed from the packaged copy"
        elif _same_bytes(src, dest):
            outcome = UNCHANGED
            detail = "already current"
        else:
            recorded = record.get(dest.name)
            if recorded is None:
                outcome = UNKNOWN
                detail = "no seed record — cannot prove stale from edited"
            elif _sha256(dest) == recorded:
                outcome = STALE
                detail = "replacing the previously seeded copy"
            else:
                outcome = EDITED
                detail = "differs from both the package and the seed record"

        applied = False
        if outcome in (STALE, SEEDED):
            install_workflow(src, dest, force=True)
            record[dest.name] = _sha256(src)
            applied = True
        elif outcome in (EDITED, UNKNOWN):
            if force or (can_ask and _confirm_replace(name)):
                _backup_one(dest)
                install_workflow(src, dest, force=True)
                record[dest.name] = _sha256(src)
                detail = "replaced from the package (previous kept as .bak)"
                applied = True
            elif not force:
                detail = f"{detail}; pass --force to replace (kept as .bak)"
        outcomes.append((name, outcome, applied, detail))

    outcomes += _retire_unpackaged(
        dest_dir, record, {src.name for _, src in sources}, names, force, can_ask
    )
    write_seed_record(dest_dir, record)
    return outcomes


def _retire_unpackaged(
    dest_dir: Path,
    record: Dict[str, str],
    packaged: set,
    names: List[str],
    force: bool,
    can_ask: bool,
) -> List[Tuple[str, str, bool, str]]:
    """Remove global copies the package no longer ships — ``RETIRED``.

    Only a file the seed record names is a candidate: the record is the proof
    that the package put it there, so a workflow a person wrote into the
    layer (no record entry) is never touched. The same stale/edited rule as a
    refresh applies — an unedited copy is removed outright (nothing a human
    wrote is lost), an edited one only with ``--force`` or a live yes, after
    the one ``.bak`` copy. Without this a workflow deleted from the package
    stays resolvable forever through the global layer.
    """
    outcomes = []
    for file_name in sorted(record):
        if file_name in packaged:
            continue
        name = Path(file_name).stem
        if names and name not in names:
            continue
        dest = dest_dir / file_name
        if not fsplan.is_file(dest):
            # Gone already (removed by hand): the memory of it goes too.
            del record[file_name]
            continue
        applied = False
        if _sha256(dest) == record[file_name]:
            detail = "no longer packaged; removed the unedited seeded copy"
            applied = True
        elif force or (can_ask and _confirm_remove(name)):
            _backup_one(dest)
            detail = "no longer packaged; removed (edited copy kept as .bak)"
            applied = True
        else:
            detail = (
                "no longer packaged, but edited since seeding; "
                "pass --force to remove it (kept as .bak)"
            )
        if applied:
            fsplan.remove(dest)
            del record[file_name]
        outcomes.append((name, RETIRED, applied, detail))
    return outcomes


def _confirm_remove(name: str) -> bool:
    """Ask the person at the terminal whether an edited, unpackaged copy may
    go. Same contract as :func:`_confirm_replace`: only an explicit yes."""
    try:
        answer = input(
            f"remove edited workflow {name!r} (no longer packaged)? [y/N]: "
        ).strip().lower()
    except EOFError:
        return False
    return answer in ("y", "yes")


def _confirm_replace(name: str) -> bool:
    """Ask the person at the terminal whether an edited copy may be replaced.

    ``can_ask`` only means a person might be reached; this is where they are
    actually reached. A refused answer (or EOF) is a refusal — never a
    default-yes.
    """
    try:
        answer = input(f"overwrite edited workflow {name!r}? [y/N]: ").strip().lower()
    except EOFError:
        return False
    return answer in ("y", "yes")


def _backup_one(dest: Path) -> Path:
    """Copy ``dest`` to a single ``.bak`` slot, replacing any earlier one.

    One slot, not a numbered sequence: the previous backup is a stale snapshot
    of an already-replaced file, and keeping it would make a pile of versions
    nobody can tell apart. The one before the current overwrite is the one
    that matters.
    """
    bak = dest.with_name(dest.name + ".bak")
    fsplan.copyfile(dest, bak)
    return bak


