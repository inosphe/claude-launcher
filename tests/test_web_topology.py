"""The dashboard's client-side logic, run under node.

The dashboard has no build step and no JS test runner, which was fine while
`app.js` was mostly wiring. The clustered diagram is not: it derives a forest
from parent handles, packs it into columns, places boxes on a ring and clips
edges to them, and none of that is checked by anything Python can see. Nor is
the sidebar's own forest, which orders the session list by lineage.

So the harnesses in ``tests/web`` slice the real functions out of the shipped
``app.js`` — not a copy of them — and exercise them: ``layout_check`` on the
maths, ``render_check`` on what the mesh page's Connections and Daemon order
panels build and send against a stub DOM, ``lineage_check`` on the session list's tree ordering,
``railgroupdepth_check`` on what that ordering becomes once the rail is
grouped — grouping cuts the forest up, and a row whose parent went under
another heading must not keep the indent and the `└` tick that claim the
row above it — ``railbadge_check`` on
the cflow line each rail row carries — which run it speaks for, and when it is
flagged as the reader's move rather than a peer's — ``sessmesh_check`` on
the mesh tags beside each row's name, which come from the mesh poll rather
than the session one and must not claim another daemon's rooms —
``raillayout_check`` on what those tags cost: a rail row carries every session
at once, so the vertical room one takes is multiplied by twenty, and the check
holds the name, its role and its rooms to a single shrinking line — pinning
which children are allowed to break the row, and that a tag may be
abbreviated but never shrunk to a capsule with nothing in it — ``bulk_check`` on the
rail's bulk bar — which of stop/resume/archive is offered on a given rail,
and what each claims it would touch — ``headbadgehold_check`` on the session
header's status badge — which says `hold (pinned)` for the one hold no
automatic wake ends, and leaves a plain hold, a delayed record and an unheld
one reading as they always did — ``killstate_check`` on the terminal's
kill action — immediate request feedback, the wind-down escalation action,
the final exit wait, and API error recovery kept identical on desktop and
mobile — ``sessionfilters_check`` on the
current/running/killed/archived partitions and their retained selection — ``owed_check`` on
the Unanswered box and the requests its nudge/dismiss buttons send,
``panel_check`` on where the session detail docks (the rail beside the
terminal, or the page slot on a phone) and what closing it leaves behind,
``sesssend_check`` on the message that panel can put into the mesh — whose
handle it lands on and what it does with a refusal — ``meshjoin_check`` on the
other write that section carries: enrolling the session in a mesh it is not
yet in — which rooms are offered, where the role list comes from, and a
remote mesh's pended request, which is not a membership — ``meshleave_check``
on the Mesh sub-tab that section now lives in: Leave on each membership row
(confirmed, for that row's mesh and handle), this session's join requests still
waiting on a remote owner with their Withdraw — ``sessrun_check`` on the
run it can fold open in place of a trip to the run page, ``wfstart_check`` on
the workflow picker's option line — clipped so a paragraph-length description
cannot drag the native popup past the viewport edge — ``sesslayout_check``
on the per-session layout — the Details/Workflow radio, the run pane halved
into the terminal's column, and the localStorage both are remembered in —
``rolepanel_check`` on the panels a session gets for its ROLE — which roles
claim which panels, the leader's quick-job dispatch (its pickers now seed the
spawn wizard rather than POSTing, and how a refused policy keeps the button
dead) and its reaping nudge, which reports idle children into the leader's own
terminal rather than killing anything — ``sessionmodal_check`` on the one
modal both ways of creating a session now use: the shipped ``#new-session``
form, BORROWED by the modal (the node is moved into the modal body and put
back in ``#new-view`` on close) with a tab strip that sets the single answer
the two paths differ on, whether a parent is named. It holds the borrow's
round trip and the remembered box size, the tab keeping every typed value and
never disagreeing with the parent picker, the three rows that only a child
has (the mesh refusal, the Connect list and the run refusal a cleared
Workflow row travels as) and the quick job's seed surviving the arrival of
the daemon's option sets. It replaces ``spawnmodal_check``, which drove the
second form this change removed — ``queued_check`` on
the queued-deliveries banner — the backlog the daemon is holding for the
attached session, and whose keyboard it blames for the hold —
``window_check`` on the read-only measurement Window page — holders, FIFO
positions, capacity, owner attribution and the two-second poll lifecycle —
``stats_check`` on the Stats page — its routes, the fleet overview's window
switch, the killed/archived box and the provider strip that narrows the
table, the row that opens the detail panel, the per-session reading's unit
switch and poll that speeds up while a transcript is still being read, the
usage columns per bucket and the input shares by origin —
``backpressure_check`` on the one state none of those three can show:
past the mesh's cap the daemon stops ACCEPTING mail for a session, so
the backlog stops growing and every field the page had before reads as
calm. Its checks are about precedence (a shut door outranks the timing
holds in the header chip, but never ``exited``, nor a person's own pin,
which the chip is also the button for) and about drawing with nothing to
list — the panel box has to appear on refusals alone, with an empty
queue — ``seq_check`` on the
message trace's event list — the order a mesh's traffic is read in, and what
the picture is allowed to claim about where each message got to —
``seqrender_check`` on the sequence that list is drawn into, ``zoom_check`` on
the header's text-size knob — which sizes the session's grid and not merely
this tab's view — ``sizeowner_check`` on who sizes a session two viewers
share, so they stop resizing each other — ``reconnect_check`` on the terminal's link, the one thing
here that is not a poll and so has to repair itself deliberately,
``notice_check`` on the corner strip that is the page's only voice — the
daemon restart that used to be repaired in complete silence, told apart
from a link that merely blipped, and kept from stacking a card per flap —
``wheel_check`` on who owns the terminal's wheel — a program that took the
mouse (claude does, and then scrolls its own view far deeper than any
scrollback we could keep) getting its ticks forwarded untouched, the main
buffer scrolling natively out of the scrollback the daemon seeds at attach,
and only the third case — the alternate screen with the mouse left alone —
still becoming ``scroll`` controls answered with repaints over the daemon's
history, with the chip that says so — ``transcript_check`` on the pane that
answers what none of those three can, "what did this session say an hour ago":
claude's own conversation jsonl, served in pages and read in an ordinary
overflow scroller, so the browser owns the wheel. Its checks are mostly about
not disturbing the reader — prepending an older page must leave the text they
are looking at exactly where it was, and the follow-forward must move only
someone already sitting at the bottom — ``termcache_check`` on the
keep-alive that makes switching between sessions cheap — the terminal you
walk away from stays up with its socket shimmed to buffer-only, and
returning to it is a swap of state and a re-fit rather than a new socket
and a full-screen repaint —, ``briefcard_check`` on the rail's briefing
card — the summary an expanded row carries, which of the daemon's answers
(a briefing, unshaped prose, no LLM, no record) it is showing, and that the
rail's copy is the summary ALONE: the goal / now / progress rows and the
chips are the same builder's, kept for the two surfaces that have the room
and dropped on the rail, where the session body and the row itself already
carry them — ``briefingtop_check`` on that card's two other homes, the top
header's toggle (whose pane sits between the header and the terminal) and
the detail panel's section, bound to the same open-set and off-state —
``briefrow_check`` on the row's always-on face —
the one-line job description the /api/sessions poll pours into every row
(the briefing digest — the recorded opening task is detail-panel-only) and
the collapsed ⟳ that refreshes without opening — ``briefmodel_check`` on the
Settings card that chooses the backend those three surfaces draw from: a
profile owns the endpoint/key pair, so picking one disables both fields and
leaves them out of the save, while the model is saved either way —
``railhold_check`` on why those two glyphs used
to swallow a press: changed session data rebuilds the rail, and a rebuild
landing between a pointerdown and its pointerup takes the pressed node out
of the document, leaving the browser no common ancestor to send the click
to. It pins that a poll arriving mid-press leaves the rows as the SAME
objects rather than equal ones, that the data still lands, that the skipped
redraw is paid back after the click and not before it, that the hold expires
on its own so a lost pointerup cannot freeze the rail, and that a failed poll
is not read as "this daemon has no sessions" — ``railscroll_check`` on what
that same rebuild does to the reader's place in the rail: ``#session-list``
is itself the scrolling element, so emptying it drops its content height to
zero and the browser clamps the scroll position to 0 with it, which is how a
rail scrolled halfway down ended up back at the top every time any session
changed state. It pins that a rebuild keeps the position, that a shorter
fleet lands at the new bottom instead of the top, that an unchanged poll and
a held one move nothing, and that a reduced DOM with no scroll geometry
still draws — ``newform_check`` on that same form's reading
order — the arrangement rows (parent, mesh, role, workflow) asked before the
machinery rows, which fold shut under them and must hold exactly what a child
inherits, and the opening task left alone at the bottom, with the summary line
that keeps the folded directory visible — ``spawnform_check`` on the create form
turned into a spawn — what a child may be asked once a parent is named
(the spawn policy's answer, per parent, rather than the form's own), what
its payload therefore carries, the soft child cap offered as a crossing,
and when the parent's conversation is on offer to fork — ``newflow_check``
on the same form's Role and Workflow rows, where picking a role picks the
workflow that volunteers for it and a pick made by hand outlives every
later role change — ``pollselect_check`` on what the two-second session poll
is allowed to do to that form's resume and parent pickers, which it feeds:
rebuilding a ``<select>`` shuts the native popup, so a user two seconds into
reading a list has it vanish under the cursor unless the rebuild is guarded
by a signature — and the signature cannot simply be the poll's answer, since
a session record carries a pid and a clock that move on their own, so each
picker signs the fields its own rebuild reads (the parent one wider than its
label, because its tail greys rows from the picked parent's harness) —
``spawnsize_check`` on how big the spawn DIALOG is
(the modal, not this form): the
grip the stylesheet draws, the size the browser remembers between opens,
and the shared ``.modal-box`` a dragged-wide form must hand back so the
next confirm dialog is not 900px of prose — and the two
``flow*_check`` harnesses on the flow view — one on the track a workflow
becomes, one on the page those tracks are drawn into — and the two context
harnesses: ``ctxsize_check`` on how full a session's conversation is said to
be (a count with no percentage beside it, because no denominator exists to
make one from, and an absence that must never be drawn as a zero) and
``railctx_check`` on where that ends up on a rail row, which is a separate
failure — a note that stops being hung on anything leaves no trace at all —
and ``railmodel_check`` on the facts the same reading carries, which until
now only tooltips ever showed: WHICH MODEL the session is answering on and
at WHICH EFFORT, shortened onto the rail row beside the gauge and spelled out
in full in the detail panel, where a version number torn in half ("haiku 4
5") or a row that quietly stops being appended would both name the wrong
thing in silence, and where an effort the harness did not record must stay
absent rather than be filled from the launcher's configuration —
``railcwd_check`` on the row's directory line, WHERE the session
runs: a worktree of this launcher's own making reads as "repository ›
checkout" rather than the "…/worktrees/<name>" the tail-of-path shortening
would print (one constant word kept, the one that differs dropped), the
whole path stays a hover away, the line is a full-width child of the row
placed under the name and before the gauge, and the detail panel's head
carries the same line under its name in every arrangement (the Details
list's ``directory`` row is seven rows down and absent from the Workflow
tab) — ``railprofile_check`` on the row's meta line, WHO the session runs
as: the profile (harness fallback, ``PROFILE/HARNESS`` canonical form) plus
a borrow's lender when one is borrowed, with the state — "exit N", or
"winding down" — joined to the identity instead of replacing it (an exited
row used to say only its exit code), the stylesheet cap that keeps the
longer line off the name, and the full text recoverable from the element's
title — and ``detailsplit_check`` on the docked detail rail's width: the drag bar
opposite the session list's, which resizes the ``#sess-view`` column once it
docks and is carried with it and hidden on a phone, and ``railhome_check``
on the rail's own wordmark, which doubles as the link back to the root
route ("#/") and so has to look like a title and not like a browser's
default link, and ``gotocard_check`` on the header's ``⇱ card`` — the one
control up there that moves the READER rather than the session, back to the
rail row for the terminal they are sitting in. Both of its failures are
invisible in a screenshot: scrolling to the wrong row (the lit row and the
attached name are different questions) and the mark being wiped half a
second later by the 2s poll that rebuilds the rail whole — which is why the
mark is held outside the DOM and repainted after every rebuild.

``railseen_check`` on the fourth line a rail row spends, and the only one
about the reader rather than the session: WHO HAS BEEN NEAR IT — last looked
at, last typed into, last moved on its own. Three facts that a lazier line
would fold into one "active" word, and folding them is exactly the failure
worth a harness: a session grinding away with nobody watching and a session
watched all afternoon while its agent has not moved since lunch are the two
rows an operator is actually hunting for, and only the GAP between the three
readings tells them from the eighteen that are fine. So the checks pin each
pair to its own field and several pin what a pair must not react to — that a
viewer count does not make the screen look busy, that "typed" does not drift
onto the visit stamp — plus the two shapes that are not durations at all: the
green "now" that means somebody has the terminal open this second (no stamp
taken in the past can say that), and the dash that means no reading, drawn on
every row whether or not it has one so the three columns stay where the eye
left them. It also holds the red stale state on each reading at its own
threshold: one hour for ``seen``, half an hour for ``typed``, five minutes
for ``moved`` — moved is the earliest because it is the reading an operator
most needs to catch, a session that went quiet mid-task. All three are kept
in a ``railStale`` object rather than fixed constants, editable from a
Settings card and remembered per browser, so the same checks parametrize on
whatever thresholds ``railStale`` currently holds instead of a literal hour
or half hour.

``railtimer_check`` on the nudge countdown's shared vocabulary — the clock
for the daemon's automatic nudge, which is the one thing on this dashboard
nobody could see coming: two clocks can produce it (a reminder into a
session that is working, a stall ping into one that stopped), at most one of
them applies at a time, and the check holds the pick to the clock a reader
needs plus the several silences — off, not running, held, gated — that a
lazier chip would collapse into one word. It also guards the monotony that
made the rail's old strip a duplicate: no timer strip ships in the rail —
the countdown lives on the session's own header. ``termtimer_check`` on
that chip, where the clock has a subject: it shows that session's own run
or nothing, with no fallback to whichever run fires soonest — a stranger's
clock would be a lie beside one session's name — its reading is stamped
with the session it was taken for (a terminal switch repaints a second
before the poll comes round), and the three wirings that make it move at
all — the 2s poll, every attach path, and the one interval that ages it —
are held there too.

``wftime_check`` on the run page's second picture: the same journal the
state graph's neighbours print as prose, laid on a time axis. One lane per
step, one bar per visit, and inside each bar the stretches spent at a door
(a choice presented and not confirmed, a gate, a question with a peer, a
paced option held for its window) drawn apart from the stretches spent
working — because a step that took twenty minutes of work and a step that
took twenty minutes because nobody answered its gate are the same two lines
in the fold and must never be the same bar here. It pins the interval model
(delivery closes the standing bar, since `state_forced` and a resumed run
both leave a step without completing it), the right edge (a live run owns
the axis out to now, a finished one stops where its record does), that a
door is counted INTO its step's total and drawn apart from it, that a door
the record never closes ends with its step rather than at the end of the
axis, and that the lanes are the graph's own rows — both pictures call
``wfStepOrder`` so that a step sits on the same line in each. Its two
sharpest fixtures are transcribed out of this repository's own runs, because
the shape a hand-made journal has is not the shape the engine writes: a door
is journalled BETWEEN two steps and names the step being entered, and a step
that is nothing but a choice is never delivered at all — so the door is the
only thing that ever puts the run there, and a model that waits for a
delivery draws twenty real minutes of a leader's `standby` as "never
entered".

``leak_check`` is the odd one out and deliberately so: instead of slicing a
function it boots the WHOLE of ``app.js`` against a stub browser built by
parsing the shipped ``index.html``, then runs the page the way an unattended
tab runs it — four hundred poll ticks, forty terminals walked between, sixty
sessions spawned and killed, a hundred dropped links — and holds the census
afterwards to the census before. Live DOM nodes, live listeners, live
sockets, live xterm objects, live timers and every cache keyed by session
name. Nothing in a single tick is wrong when this class of bug is present;
what is wrong is that the same correct tick leaves something behind, five
thousand times a day, and only a before/after count can see that.

``checklist_check`` and ``meshmessages_check`` are here late and for a
reason worth leaving on the record: both existed, both passed, and neither
was in the list below, so for weeks nothing ran them. ``checklist_check``
holds the checklist gate's card — that `false` and "could not measure" stay
two different facts on the page, and that the card never grows an Approve
button, since that gate is the one stop on the run page no person may
grant. ``meshmessages_check`` holds the mesh log's tabs and pager: an
archived conversation stays off the default view without the operator losing
the route to older records.

This wrapper is what makes them run with everything else — and
``test_every_harness_is_registered`` is what makes the list below match the
directory, so the next harness cannot arrive the way those two did.

``floworphans_check`` holds the Flows page's second reading, the runs whose
driving session has exited. Its checks are about where the judgment comes
from: the daemon marks those runs (one predicate, shared with the clock that
pushes the same fact at the overseeing session), and the tab filters on that
mark rather than inferring it from an empty session list — a run started
outside any session looks identical and is nobody's to resume. The rest is
the summary line, which has to read as a sentence when the run is missing
the fields a healthy one would have.

``lineagecut_check`` holds the rail's chain through a filtered-out middle
session (claunch-s8kwn): a grandchild whose parent the state filter hides is
drawn under its nearest visible ancestor rather than promoted to a root, the
cut chain travels beside the rows so grouping cannot undo the climb, and the
row is marked (`lineage-cut`) so the indent is not read as a direct spawn.
The reported family is used as the case: s7388-b-1 under s7388 through the
hidden s7388-b.

``sessflags_check`` holds the detail panel's Flags box, the three standing
marks a reader sets on a session: keep-alive, observe and the browser's own
pin. Its checks are about where each control's state comes from and where
each press goes -- the state off the record rather than off the button, the
press asking for the opposite of the record, keep-alive's two routes (plain
to set, ``?off=1`` to clear), and the one case where the value is drawn and
the lever withheld (an exited session). It also holds that the facts list
above the box no longer draws keep-alive, because a value that can be
changed in one place and read stale four lines up is read twice and believed
once.

``formusage_check`` holds the create form's usage readout (claunch-yx2bd):
the block under the Profile row that says what the selected credential has
left. It checks that nothing is asked for and nothing is drawn before there
is an answer, the profile's own windows, one row per key of a pool with the
row the NEXT launch takes marked from the server's answer rather than guessed
here, the strategy select offered only for a pool and enabled only when two
or more keys make the choice mean something, the "lowest/highest now" mark a
usage strategy gets instead of a preview (the server will not spend an
account read per key on a pick the launch re-decides), a refused read shown
as the daemon's own sentence, and that a late answer for a profile the
operator has already left never paints over the one they picked next.

``sessstill_check`` holds the same panel still while somebody is using it.
The panel is emptied and rebuilt every five seconds, and three things a
reader puts into it were destroyed on every one of those rebuilds: the scroll
position (``#sess-view`` is the scroll container, so emptying it clamps
scrollTop to 0), a run of selected text (no field has focus when someone
drags across a journal line, so the existing ``formInUse`` guard saw nothing),
and the input journal's fold, which snapped shut and refetched its lines
under the reader once per poll. The harness drives the real ``renderSession``
with its sections stubbed out and checks the scroll at all three of that
function's exits, the selection guard including the text-node case a real drag
produces, and the journal node's reuse, its reread on reopen and its
background refresh while shut.

``sessdetailtabs_check`` holds the Details panel's sub-tabs. The panel's
sections are five groups (Overview, Messages, Mesh, Work, Settings) under a
second radio, and All draws the five in order under their names. The harness drives
the real ``renderSession`` with every section stubbed to a named box and checks
what each sub-tab draws and in which order, that a group off screen is not
built, that the choice is stored per session and junk falls back to All, and
that one card rule in the stylesheet dresses every section box.

``observerpin_check`` holds the sentence that names what pressing the
observe-pin will do, and the rule that all four surfaces drawing that flag
read it from one function. The observer card used to write its own fixed
title, so it said the session would be added while the flag was already on --
the opposite of what the press does. Its checks compare the card's title
against ``observePinTitle`` for both states rather than against the Korean
words, so the wording can be rewritten and one edit still moves every
surface; the rest hold that no second copy of the sentence is left in
``observer.js`` and that the two files still share one document, which is
what lets the card reach that function at all.

``beadsstill_check`` holds the Beads page to the same rule. ``renderBeads``
empties ``#beads-view`` on every poll of all three tabs and had kept only the
board canvas's scroll; the page scroll (``#beads-view`` is the scroll
container), the detail pane's own scroll and the Queues grid's sideways scroll
were rebuilt at 0, and a text selection was dropped with the nodes it was in.
The harness drives the real ``renderBeads`` through each of its exits.

Skipped, not failed, where node is unavailable: node is a convenience for
testing this project, never a requirement for using it.
"""

from __future__ import annotations

import functools
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parent / "web"


def _run_node(argv, **kwargs):
    """``subprocess.run``, retried when Windows refuses to start the process.

    Under a loaded sweep ``CreateProcess`` answers ``[WinError 5]`` for a
    moment (a scanner holds the executable), and the same call succeeds a
    fraction of a second later. Any other error is raised at once.
    """
    for delay in (0.05, 0.1, 0.2, 0.4, 0.8):
        try:
            return subprocess.run(argv, **kwargs)
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32):
                raise
            time.sleep(delay)
    return subprocess.run(argv, **kwargs)


#: Seconds a timed-out harness gets after SIGTERM to close its browsers itself
#: (Playwright's handler does that) before the tree is killed.
HARNESS_TERM_GRACE = 5
#: Seconds to collect what a killed harness had printed. A grandchild that
#: kept the pipe open would otherwise hold ``communicate`` forever.
HARNESS_DRAIN_SECONDS = 5
#: Fixed words in the failure a killed harness is reported with, so the
#: outcome (``harness_outcome``) and a reader can tell it from a harness that
#: failed by itself.
HARNESS_KILLED_MARK = "process tree killed"


def _proc_stat(pid):
    """``(ppid, starttime)`` from ``/proc/<pid>/stat``, or None (gone, or no
    ``/proc``). The command name (field 2) may hold spaces and parentheses, so
    the fields are counted from the last ``)``."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
            rest = fh.read().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return None
    # rest[0] is field 3 (state); ppid is field 4, starttime field 22
    try:
        return int(rest[1]), int(rest[19])
    except (IndexError, ValueError):
        return None


def _process_table():
    """``{pid: (ppid, starttime)}`` for every process.

    Linux reads ``/proc`` (starttime lets a later kill tell a reused pid from
    the one collected). A POSIX system without ``/proc`` (macOS, not a test
    platform of this repository) falls back to ``ps -A -o pid=,ppid=`` with no
    starttime: such a pid is then killed without the reuse check. If neither
    answers, the table is empty and only the harness's own group is killed.
    """
    table = {}
    proc_dir = Path("/proc")
    if proc_dir.is_dir():
        for entry in proc_dir.iterdir():
            if entry.name.isdigit():
                stat = _proc_stat(int(entry.name))
                if stat is not None:
                    table[int(entry.name)] = stat
        return table
    try:
        out = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return table
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), None)
    return table


def _descendants(roots):
    """``{pid: starttime}`` for every live descendant of the ``roots`` pids.

    Taken before anything is signalled: once the harness dies its children are
    re-parented and the link to it is gone. Playwright starts Chromium with
    ``detached: true`` (its own process group), so killing the harness's group
    alone leaves the browser running; the pids found here are killed one by
    one, and so are their groups.
    """
    table = _process_table()
    children = {}
    for pid, (ppid, _start) in table.items():
        children.setdefault(ppid, []).append(pid)
    found, stack = {}, list(roots)
    while stack:
        for child in children.get(stack.pop(), ()):
            if child not in found:
                found[child] = table[child][1]
                stack.append(child)
    return found


def _same_process(pid, start):
    """False when ``pid`` now names another process than the one collected
    (its starttime changed). Without a recorded starttime it is taken as the
    same process."""
    if start is None:
        return True
    stat = _proc_stat(pid)
    return stat is not None and stat[1] == start


def _signal_quietly(kill, *args):
    try:
        kill(*args)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _kill_tree(proc, *, term_grace=None):
    """End a harness and everything it started.

    Windows: ``taskkill /F /T`` walks the parent-pid tree (Playwright does not
    detach there). POSIX, in this order: (1) collect the descendants; (2)
    SIGTERM to the harness's group, so Playwright closes its browsers and their
    profile directories; (3) wait :data:`HARNESS_TERM_GRACE` seconds; (4)
    collect again, from the harness and from every pid of (1), since a process
    may have started children in the meantime; (5) SIGKILL every collected pid
    whose starttime is unchanged (a pid reused during the grace is left
    alone), the groups those pids lead, and the harness's group.
    """
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        _signal_quietly(proc.kill)
        return
    tree = _descendants([proc.pid])
    _signal_quietly(os.killpg, proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=HARNESS_TERM_GRACE if term_grace is None else term_grace)
    except subprocess.TimeoutExpired:
        pass
    later = _descendants([proc.pid, *tree])
    tree = {**later, **tree}
    live = {pid: start for pid, start in tree.items() if _same_process(pid, start)}
    own = os.getpgrp()
    groups = {proc.pid}
    for pid in live:
        try:
            groups.add(os.getpgid(pid))
        except OSError:
            pass
    for group in groups - {own}:
        _signal_quietly(os.killpg, group, signal.SIGKILL)
    for pid, start in live.items():
        if _same_process(pid, start):
            _signal_quietly(os.kill, pid, signal.SIGKILL)
    _signal_quietly(proc.kill)


def run_harness_process(argv, timeout, env=None, total=None, term_grace=None):
    """Run one harness with a hard limit of ``timeout`` seconds.

    ``subprocess.run(timeout=)`` kills only the direct child: the browser a
    harness launched kept running (and on Windows ``communicate`` can then
    wait on the pipe it inherited). Here the harness gets its own process
    group, and past the limit :func:`_kill_tree` ends the whole tree. The
    result is then exit 1 with a stderr that keeps the ``Timeout <n>ms
    exceeded`` words (so :func:`timed_out_only` reads it as a timeout) and says
    :data:`HARNESS_KILLED_MARK`.

    ``total`` (seconds) says the limit was what was left of the harness's total
    (:data:`HARNESS_TOTAL_TIMEOUT`), not its process limit. That kill is
    reported without the ``Timeout <n>ms exceeded`` words: nothing is left for
    a re-run, so :func:`timed_out_only` must not ask for one. Both notes carry
    :data:`HARNESS_KILLED_MARK`, so :func:`timeout_skip` skips either one.
    """
    if os.name == "nt":
        group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    else:
        group = {"start_new_session": True}
    for delay in (0.05, 0.1, 0.2, 0.4, 0.8, None):
        try:
            proc = subprocess.Popen(
                argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", env=env, **group,
            )
            break
        except PermissionError as exc:
            if delay is None or getattr(exc, "winerror", None) not in (5, 32):
                raise
            time.sleep(delay)
    try:
        out, err = proc.communicate(timeout=timeout)
        return subprocess.CompletedProcess(argv, proc.returncode, out, err)
    except subprocess.TimeoutExpired:
        _kill_tree(proc, term_grace=term_grace)
        try:
            out, err = proc.communicate(timeout=HARNESS_DRAIN_SECONDS)
        except subprocess.TimeoutExpired:
            for pipe in (proc.stdout, proc.stderr):
                try:
                    pipe.close()
                except OSError:
                    pass
            out, err = "", ""
        if total is None:
            note = (
                f"Timeout {int(timeout * 1000)}ms exceeded (harness process ran past "
                f"{timeout:.0f}s; {HARNESS_KILLED_MARK})"
            )
        else:
            note = (
                f"harness total budget {total:.0f}s exhausted: timed out with the "
                f"{timeout:.0f}s left; {HARNESS_KILLED_MARK}"
            )
        return subprocess.CompletedProcess(
            argv, 1, out or "", ((err or "") + "\n" + note).lstrip("\n"),
        )


def harness_outcome(proc):
    """``passed``, ``failed``, or ``timeout`` (the process limit ended it)."""
    if proc.returncode == 0:
        return "passed"
    if HARNESS_KILLED_MARK in (proc.stderr or ""):
        return "timeout"
    return "failed"


def _node_failure(script, proc, started):
    """The assert message for a harness that exited non-zero.

    A sweep once failed specpage_tools_check.js with exit 1 and nothing to
    read in the message; so say what ran, for how long, how much it printed,
    and the output itself.
    """
    return (
        f"{script}: node exit {proc.returncode} after {time.monotonic() - started:.1f}s, "
        f"stdout {len(proc.stdout or '')} chars, stderr {len(proc.stderr or '')} chars, "
        f"argv {proc.args}\n--- stdout\n{proc.stdout}\n--- stderr\n{proc.stderr}"
    )


# Every harness in tests/web is named here, and `test_every_harness_is_registered`
# below holds that list to the directory: a file nobody listed is a file nobody
# runs, and it stays green in the only way that means nothing. Two files sat that
# way for weeks, both passing when run by hand (claunch-som9.1).
CHECKS = [
        "layout_check.js",
        "boarddump_check.js",
        "bootreads_check.js",
        "vmnotice_check.js",
        "termremote_check.js",
        "terminalspage_check.js",
        "vmlineage_check.js",
        "batchpoll_check.js",
        "controlsocket_check.js",
        "heapretain_check.js",
        "railscope_check.js",
        "railorphan_check.js",
        "p2p_check.js",
        "latency_check.js",
        "channels_check.js",
        "render_check.js",
        "lineage_check.js",
        "lineagecut_check.js",
        "railgroupdepth_check.js",
        "raillineagekin_check.js",
        "railancestors_check.js",
        "sessionfilters_check.js",
        "restorequeue_check.js",
        "endedpage_check.js",
        "sessionscache_check.js",
        "restartboot_check.js",
        "sessiongrouptabs_check.js",
        "projectsearchline_check.js",
        "railbadge_check.js",
        "sessionprs_check.js",
        "watchrow_check.js",
        "railstorage_check.js",
        "railcflow2_check.js",
        "raildetail_check.js",
        "railexitedconsumers_check.js",
        "raildefupdate_check.js",
        "sessmesh_check.js",
        "sesshandle_check.js",
        "raillayout_check.js",
        "railsplit_check.js",
        "railkeypool_check.js",
        "railwindow_check.js",
        "railwindow_regress_check.js",
        "railcardmode_check.js",
        "railactive_check.js",
        "railtabmark_check.js",
        "detailsplit_check.js",
        "bulk_check.js",
        "cleanup_check.js",
        "killstate_check.js",
        "headbadgehold_check.js",
        "handoff_check.js",
        "owed_check.js",
        "meshmessages_check.js",
        "meshsender_check.js",
        "meshmembers_check.js",
        "meshrail_check.js",
        "panel_check.js",
        "sesssend_check.js",
        "meshjoin_check.js",
        "meshleave_check.js",
        "createonboard_check.js",
        "formusage_check.js",
        "openingimages_check.js",
        "openingcontexts_check.js",
        "meshattach_check.js",
        "reborrow_check.js",
        "reborrowprofiles_check.js",
        "sessionkey_check.js",
        "sessmigrate_check.js",
        "borrowform_check.js",
        "sessrun_check.js",
        "wfstart_check.js",
        "startinputs_check.js",
        "wfrecent_check.js",
        "wheel_check.js",
        "transcript_check.js",
        "chatmode_check.js",
        "sesslayout_check.js",
        "sessview_check.js",
        "sessfold_check.js",
        "sesshead_static_check.js",
        "sessionresources_check.js",
        "railtalk_check.js",
        "railsince_check.js",
        "shellnews_check.js",
        "rolepanel_check.js",
        "sessionmodal_check.js",
        "newformdraft_check.js",
        "spawnseed_check.js",
        "spawnprofile_check.js",
        "spawnsame_check.js",
        "queued_check.js",
        "termcflow_check.js",
        "cf2landing_check.js",
        "moveplan_check.js",
        "termwindow_check.js",
        "termfx_check.js",
        "keepwarm_check.js",
        "termtimers_check.js",
        "termprocs_check.js",
        "termlandingq_check.js",
        "toolbarreach_check.js",
        "window_check.js",
        "stats_check.js",
        "sendinput_check.js",
        "localstamp_check.js",
        "linesync_check.js",
        "terminputended_check.js",
        "clipboard_check.js",
        "commandcopy_check.js",
        "termtitlecopy_check.js",
        "osc52_check.js",
        "hostcopy_check.js",
        "termselect_check.js",
        "promptpresets_check.js",
        "prompter_check.js",
        "holdchip_check.js",
        "backpressure_check.js",
        "seq_check.js",
        "seqrender_check.js",
        "morph_check.js",
        "inplacefields_check.js",
        # a signed component declares what its builder reads (claunch-t3v77.3)
        "inplacesig_check.js",
        "zoom_check.js",
        "sizeowner_check.js",
        "reconnect_check.js",
        "linkwatch_check.js",
        "snapshot_check.js",
        "notice_check.js",
        "planwaitcard_check.js",
        "optionalgate_check.js",
        "leaderfault_check.js",
        "faultreset_check.js",
        # the session header's review request button (claunch-72cmk.1)
        "reviewreq_check.js",
        "restartgate_check.js",
        "restartprofile_check.js",
        "workspacegate_check.js",
        "ptyhostbadge_check.js",
        "statusline_check.js",
        "rendermeter_check.js",
        "ptyhostsetting_check.js",
        "testoutputdir_check.js",
        "looplagsetting_check.js",
        "slowrequestsetting_check.js",
        "bgrendersetting_check.js",
        "holduntilsetting_check.js",
        "sessionmemorysetting_check.js",
        "llmretrysetting_check.js",
        "windowsetupsetting_check.js",
        # the reminder/reply reduction and compaction card (claunch-2ybw3.9)
        "reducesettings_check.js",
        # the mesh delivery strategies editor (claunch-2ybw3.12)
        "meshstrategies_check.js",
        "routingslots_check.js",
        "loginlifetime_check.js",
        "sweepbatchsetting_check.js",
        "webdebugsetting_check.js",
        "noticehistory_check.js",
        "noticepaint_check.js",
        "noticebell_check.js",
        "termcache_check.js",
        "gpurender_check.js",
        "theme_check.js",
        "hiddenpoll_check.js",
        "runbatch_check.js",
        "briefcard_check.js",
        "briefingtop_check.js",
        "briefmodel_check.js",
        "model_settings_check.js",
        "modeltiers_check.js",
        "modeltierscard_check.js",
        "modeltiersmanage_check.js",
        "settingscards_check.js",
        "modelprice_check.js",
        "faqsettings_check.js",
        "briefrow_check.js",
        "observerrecord_check.js",
        "observercompact_check.js",
        "observerstatus_check.js",
        "observerpriority_check.js",
        "observerended_check.js",
        "observerselection_check.js",
        "railhold_check.js",
        "railtyping_check.js",
        "railrowdelta_check.js",
        "railfilterdraw_check.js",
        "railslice_check.js",
        "railsort_check.js",
        "railcontain_check.js",
        "railscroll_check.js",
        "railquiet_check.js",
        "spawnform_check.js",
        "mcpselect_check.js",
        "autocompact_check.js",
        "toolsearch_check.js",
        "sandboxpanel_check.js",
        "worktreepicker_check.js",
        "newflow_check.js",
        "cflow2inputs_check.js",
        "spawnsize_check.js",
        "selectpopup_check.js",
        "flowtrack_check.js",
        "flowrender_check.js",
        "ctxsize_check.js",
        "tps_check.js",
        "termusage_check.js",
        "termseries_check.js",
        "termseriesmath_check.js",
        "meshtraceevents_check.js",
        "decisiontext_check.js",
        "seqhelpers_check.js",
        "pricemath_check.js",
        "sweepwarn_check.js",
        "usage_check.js",
        "railctx_check.js",
        "ctxpoll_check.js",
        "pollstamp_check.js",
        "railmodel_check.js",
        "railcwd_check.js",
        "wfscroll_check.js",
        "wfhead_check.js",
        "railhome_check.js",
        "gotocard_check.js",
        "headerverbs_check.js",
        "tiletranscript_check.js",
        "connsource_check.js",
        "gotogate_check.js",
        "wfgoto_check.js",
        "typing_check.js",
        "composition_check.js",
        "leak_check.js",
        "pingbox_check.js",
        "newform_check.js",
        "secondarymesh_check.js",
        "provider_warning_check.js",
        "decisionstack_check.js",
        "pollselect_check.js",
        "beads_check.js",
        "beadsstream_check.js",
        "beadsdetailroot_check.js",
        "beadsdetailfirst_check.js",
        "beadstree_check.js",
        "ragsearch_check.js",
        "ragpreset_check.js",
        "beadssearch_check.js",
        "relaysettings_check.js",
        "profilesettings_check.js",
        "providerinstall_check.js",
        "settingsworkspaces_check.js",
        "i18n_check.js",
        "beadsconnection_check.js",
        "beadscomputing_check.js",
        "simdefaults_check.js",
        "rolewf_settings_check.js",
        "workspacesync_check.js",
        "workspaceboardinit_check.js",
        "workspaceremote_check.js",
        "workspacebadges_check.js",
        "wsrefreshall_check.js",
        "wsusage_check.js",
        "beadsboardsetup_check.js",
        "beadsbackup_check.js",
        "installsettings_check.js",
        "prompt_packs_check.js",
        "beadskanban_check.js",
        "beadsgroups_check.js",
        "beadsworkspace_check.js",
        "beadsnew_check.js",
        "queues_check.js",
        "railbeads_check.js",
        "railbeadskanban_check.js",
        "wfdpace_check.js",
        "wfdtimer_check.js",
        "wfdarrow_check.js",
        "wftime_check.js",
        "wfsplit_check.js",
        "askdoor_check.js",
        "checklist_check.js",
        "wfstate_check.js",
        "railtimer_check.js",
        "termtimer_check.js",
        "mdrender_check.js",
        "noticeaskmd_check.js",
        "railseen_check.js",
        "raillife_check.js",
        "dotgrade_check.js",
        "meshdot_check.js",
        "railnote_check.js",
        "reports_check.js",
        "beadslayout_check.js",
        "sesscommits_check.js",
        "vscode_check.js",
        "sesstask_check.js",
        "openinginject_check.js",
        "sessprompts_check.js",
        "railprofile_check.js",
        "railactors_check.js",
        "railprogress_check.js",
        "railcompacting_check.js",
        "railkeys_check.js",
        "sessionpins_check.js",
        "sessiontabs_check.js",
        "sessiongrid_check.js",
        "sesstabbrief_check.js",
        "prwizard_check.js",
        "railmeshgroup_check.js",
        "projects_check.js",
        "tabtitle_check.js",
        "searchclear_check.js",
        "modalgitwait_check.js",
        "floworphans_check.js",
        "sessflags_check.js",
        "sessstill_check.js",
        "sessdetailtabs_check.js",
        "beadsstill_check.js",
        "observerpin_check.js",
        "operator_check.js",
        "chat_check.js",
        "worktreespage_check.js",
        "artifacts_check.js",
        "workboard_check.js",
        "commitpage_check.js",
        "chartpage_check.js",
        "hivepage_check.js",
        "prpage_check.js",
        "mergestatus_check.js",
        "profileusage_check.js",
        "glossarypage_check.js",
        "glossarycomposer_check.js",
        "knowledgepage_check.js",
        "retrospectionpage_check.js",
        "categorypage_check.js",
        "packspane_check.js",
        "threadreporting_check.js",
        "subprocs_check.js",
        "subprocrow_check.js",
        "landingwait_check.js",
        "statusrow_check.js",
        "statusframes_check.js",
        "landingstrip_check.js",
        "simpage_check.js",
        "durableflow_check.js",
        "qapane_check.js",
        "threadspane_check.js",
        "threadshistory_check.js",
        "threadsuserread_check.js",
        "threadsfavorite_check.js",
        "threadslink_check.js",
        "threadslistcache_check.js",
        "threadsinstant_check.js",
        "threadspush_check.js",
        "threadswrite_check.js",
        "threadsembed_check.js",
        "threadswork_check.js",
        "threadsshell_check.js",
        "threadslinkcard_check.js",
        "megathread_check.js",
        "talkpane_check.js",
        "wrapuppane_check.js",
        "planpane_check.js",
        "planinv_check.js",
        "planmd_check.js",
        "planpage_check.js",
        "globalscope_check.js",
        "splitframe_check.js",
        "floatpane_check.js",
        "termview_check.js",
        "canvaspage_check.js",
        "canvaspanel_check.js",
        "sessioncli_check.js",
        "specpage_check.js",
        "specpage_tools_check.js",
        "fleetpage_check.js",
        "fleetepics_check.js",
        "fleetworkers_check.js",
        "shadowcard_check.js",
        "railshadowmix_check.js",
        "cflow2view_check.js",
        "cflow2collections_check.js",
        "cflow2question_check.js",
        "cflow2graph_check.js",
        "cflow2graphlayout_check.js",
        "safe_listen_check.js",
        "pollstuck_check.js",
        "skipconfirm_check.js",
        "emptytask_check.js",
        "roleretry_check.js",
        # a restarting session is not an ended one (claunch-fa83c.3)
        "restartcopy_check.js",
        # a roster answer that is not the whole fleet yet (claunch-fa83c.2)
        "partialpoll_check.js",
        # the seven-word lifecycle partition, in all four browser copies
        # (claunch-fa83c.3)
        "categorycopies_check.js",
]


# The same registry for the harnesses that need a real browser. They are a
# separate list because they run behind a different gate -- Playwright has to be
# resolvable -- and folding them into CHECKS would make every harness wait on
# that. `test_every_harness_is_registered` holds this list to the directory the
# same way, which is what was missing: four of the seven browser harnesses ran
# nowhere. `observer_browser.cjs` and `search_anything_browser.cjs` sat in
# tests/ rather than tests/web, and `sessiontabs_browser.cjs` and
# `toolbar_browser.cjs` sat in tests/web unlisted (claunch-6jerx).
BROWSER_CHECKS = [
        "landingwait_browser.cjs",
        "pool_browser.cjs",
    "chart_browser.cjs",
    "pageassets_browser.cjs",
    "chartdetail_browser.cjs",
    "railchart_browser.cjs",
    "reparent_browser.cjs",
    "artifactscleanup_browser.cjs",
    "artifactsmeasure_browser.cjs",
    "hive_browser.cjs",
    "megathread_browser.cjs",
    "resendactions_browser.cjs",
    "planinv_browser.cjs",
    "threadsreplyactions_browser.cjs",
    "threadclosed_browser.cjs",
    "threadshead_browser.cjs",
    "threadsgds6_browser.cjs",
    "threadscursor_browser.cjs",
    "threadsfocus_browser.cjs",
    "sessionprs_browser.cjs",
    "forkmergecheck_browser.cjs",
    "commandcopy_browser.cjs",
    "termcflow_browser.cjs",
    "termwindowverdict_browser.cjs",
    "cflow2layout_browser.cjs",
    "cflow2inputs_browser.cjs",
    "cflow2history_browser.cjs",
    "cflow2gentle_browser.cjs",
    "cflow2runinputs_browser.cjs",
    "cflow2throughput_browser.cjs",
    "cflow2gates_browser.cjs",
    "cflow2def_browser.cjs",
    "glossary_browser.cjs",
    "retrospection_browser.cjs",
    "flows_browser.cjs",
    "flowdefinitions_browser.cjs",
        "diagramviewport_browser.cjs",
        "sessionform_browser.cjs",
        "newformwidth_browser.cjs",
        "scoregoal_browser.cjs",
        "sessiontabs_browser.cjs",
        "desktoptabs_browser.cjs",
        "desktoptabs_leave_browser.cjs",
        "toolbar_browser.cjs",
        "sessionheader_browser.cjs",
        "headerbindings_browser.cjs",
        "tileheader_browser.cjs",
        "canvastile_browser.cjs",
        "canvaspanel_browser.cjs",
        "canvasstack_browser.cjs",
        "toolbaroverflow_browser.cjs",
        "toolbarrefit_browser.cjs",
        "observer_browser.cjs",
        "observer_operator_browser.cjs",
        "operator_fab_browser.cjs",
        "search_anything_browser.cjs",
        "detailroute_browser.cjs",
        "sessiongridtip_browser.cjs",
        "railcards_browser.cjs",
        "railtabmark_browser.cjs",
        "railmeta_browser.cjs",
        "raildefupdwidth_browser.cjs",
        "sessiongridlineage_browser.cjs",
        "railchildline_browser.cjs",
        "termfit_browser.cjs",
        "clipanescroll_browser.cjs",
        "sessionclilayout_browser.cjs",
        "floatrefit_browser.cjs",
        "floatscale_browser.cjs",
        "renderbudget_browser.cjs",
        "detailfloat_browser.cjs",
        "railreveal_browser.cjs",
        "railorphan_browser.cjs",
    "quietpoll_browser.cjs",
    "inplacepoll_browser.cjs",
    "inplacepoll2_browser.cjs",
    "reportsfilter_browser.cjs",
        "chat_browser.cjs",
        "promptpacks_browser.cjs",
        "installsettings_browser.cjs",
        "reposyncagent_browser.cjs",
        "tabdragscroll_browser.cjs",
        "theme_browser.cjs",
        "railnav_browser.cjs",
        "vmtab_browser.cjs",
        "vmsession_browser.cjs",
        "vmoff_browser.cjs",
        "terminputlayout_browser.cjs",
        "composerphone_browser.cjs",
        "mobiletop_browser.cjs",
        "mobileheadermenu_browser.cjs",
        "mobiletabs_browser.cjs",
        "mobiletokens_browser.cjs",
        "chipoverflow_browser.cjs",
        "viewportdebug_browser.cjs",
        # the phone layout follows visualViewport.offsetTop (claunch-q9e00)
        "viewportoffset_browser.cjs",
        "mobiledetail_browser.cjs",
        "mobilefab_browser.cjs",
        "phonetabs_browser.cjs",
        "paneoverlay_browser.cjs",
        "mobilepanerow_browser.cjs",
        "framegroup_browser.cjs",
        "panesmenu_browser.cjs",
        "railroleline_browser.cjs",
        "sessionresources_browser.cjs",
        "sessview_browser.cjs",
        "sessfold_browser.cjs",
        "modalonce_browser.cjs",
        "meshfold_browser.cjs",
        "meshstrategies_browser.cjs",
        # Settings ▸ Session usage: notice_delivery save, 409 and re-read (claunch-2ybw3.11)
        "sessionusage_browser.cjs",
        # performance / eco delivery presets on Settings and the mesh page (claunch-trh9f.6)
        "deliverypreset_browser.cjs",
        "settingsi18n_browser.cjs",
        "sysperf_browser.cjs",
        "ptyhostsetting_browser.cjs",
        "modelpricesinput_browser.cjs",
        "spawngate_browser.cjs",
        "spawnfailed_browser.cjs",
        "fleetproposal_browser.cjs",
        "fleetpreflight_browser.cjs",
        "fleetstatus_browser.cjs",
        "fleetpane_browser.cjs",
        "fleethumanstep_browser.cjs",
        "fleetprogress_browser.cjs",
        "spawnmanualfirst_browser.cjs",
        "gateaside_browser.cjs",
        "permissions_browser.cjs",
        "milestonesettings_browser.cjs",
        "filldefault_browser.cjs",
        "seedmesh_browser.cjs",
        "stats_browser.cjs",
        "linkpanel_browser.cjs",
        "termseries_browser.cjs",
        "sessionkey_browser.cjs",
        "noticeplace_browser.cjs",
        "noticecost_browser.cjs",
        "noticewrap_browser.cjs",
        "noticefold_browser.cjs",
        "noticeload_browser.cjs",
        "noticerestore_browser.cjs",
        "noticestack_browser.cjs",
        "noticehead_browser.cjs",
        "meshcard_browser.cjs",
        "homewait_browser.cjs",
        "noticephonefold_browser.cjs",
        "askprime_browser.cjs",
        "gatepartial_browser.cjs",
        "faultfirst_browser.cjs",
        "sessiontooltip_browser.cjs",
        "skipconfirm_browser.cjs",
        "meshpayload_browser.cjs",
        "bootroute_browser.cjs",
        "workboard_browser.cjs",
        "forkmerge_browser.cjs",
        "specpreview_browser.cjs",
]


#: Seconds a harness may run, in the shared runner as in its own process.
CHECK_TIMEOUT = 60
#: Seconds past CHECK_TIMEOUT to wait for the runner's answer before it is
#: taken as broken (it terminates a harness at CHECK_TIMEOUT itself).
CHECK_RUNNER_GRACE = 30


class CheckRunner:
    """tests/web/check_runner.cjs: one node process per pytest process that
    runs each ``*_check.js`` in a fresh worker thread (claunch-kj7f1).

    A harness the runner ran is judged by the runner's answer, pass or fail.
    Only a runner that cannot answer -- it did not start, died, wrote
    something that is not an answer, or gave none in time -- sends that one
    harness to its own node process (``run`` returns ``None``), and the runner
    is restarted for the next one. So a failing harness is never run twice,
    and a fallback can only follow a runner fault.
    """

    def __init__(self, node, argv=None):
        self.node = node
        self.argv = argv or [node, str(WEB / "check_runner.cjs")]
        self.proc = None
        self.lines = None

    def _start(self):
        import queue
        import threading

        self.proc = subprocess.Popen(
            self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
        )
        lines = self.lines = queue.Queue()
        out = self.proc.stdout

        def read():
            for line in out:
                lines.put(line)
            lines.put(None)

        threading.Thread(target=read, daemon=True).start()

    def close(self):
        proc, self.proc = self.proc, None
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.stdin.close()
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()

    def run(self, path, timeout=CHECK_TIMEOUT):
        """``CompletedProcess`` for the harness at ``path``, or ``None`` when the
        runner could not answer. A harness past ``timeout`` raises
        ``subprocess.TimeoutExpired``, as ``subprocess.run`` does."""
        import queue

        argv = [self.node, str(path)]
        try:
            if self.proc is None or self.proc.poll() is not None:
                self._start()
            self.proc.stdin.write(json.dumps(
                {"file": str(path), "timeout_ms": int(timeout * 1000)}) + "\n")
            self.proc.stdin.flush()
            line = self.lines.get(timeout=timeout + CHECK_RUNNER_GRACE)
            answer = json.loads(line) if line else None
        except (OSError, ValueError, queue.Empty):
            answer = None
        if not isinstance(answer, dict) or "code" not in answer:
            self.close()
            return None
        if answer.get("timed_out"):
            raise subprocess.TimeoutExpired(argv, timeout, answer.get("stdout"), answer.get("stderr"))
        return subprocess.CompletedProcess(
            argv, answer["code"], answer.get("stdout", ""), answer.get("stderr", ""))


_CHECK_RUNNER = {}


def _check_runner(node):
    runner = _CHECK_RUNNER.get(node)
    if runner is None:
        import atexit

        runner = _CHECK_RUNNER[node] = CheckRunner(node)
        atexit.register(runner.close)
    return runner


#: An assignment to process.env.TZ (``process.env.TZ = ...`` or
#: ``process.env["TZ"] = ...``, not a comparison).
_SETS_TZ = re.compile(r"""process\.env(?:\.TZ|\[\s*["']TZ["']\s*\])\s*=(?!=)""")


def _sets_time_zone(path):
    """True when the harness sets its own time zone. In a worker thread
    `process.env` is the thread's own copy, and assigning TZ there does not
    change the time zone the thread's Date uses: with the host at TZ=UTC a
    harness that sets Asia/Seoul sees offset 0 in the runner and -540 in its
    own process (claunch-kj7f1 review). Such a harness runs in its own process."""
    return bool(_SETS_TZ.search(Path(path).read_text(encoding="utf-8")))


def _run_check(node, path, runner):
    """(CompletedProcess, start time) for one ``*_check.js``: in ``runner``,
    or in its own node process when it sets its time zone or the runner could
    not answer."""
    started = time.monotonic()
    proc = None if _sets_time_zone(path) else runner.run(path)
    if proc is None:
        started = time.monotonic()
        proc = _run_node(
            [node, str(path)],
            capture_output=True, text=True, encoding="utf-8", timeout=CHECK_TIMEOUT,
        )
    return proc, started


@pytest.mark.parametrize("script", CHECKS)
def test_topology_diagram_logic(script):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    proc, started = _run_check(node, WEB / script, _check_runner(node))
    assert proc.returncode == 0, _node_failure(script, proc, started)


def _runner_or_skip():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    return CheckRunner(node)


def test_the_check_runner_reports_each_harness_by_itself(tmp_path):
    """One failing harness among passing ones is the one failure, and what a
    harness leaves on its globals is not there for the next: each runs in its
    own worker (claunch-kj7f1)."""
    scripts = {
        "a_check.js": "globalThis.leaked = 1; console.log('a ran');",
        "b_check.js": "if (globalThis.leaked !== undefined) process.exit(9);"
                      " require('assert').equal(1, 2);",
        "c_check.js": "if (globalThis.leaked !== undefined) process.exit(9); console.log('c ran');",
        "d_check.js": "process.exitCode = 3;",
        "e_check.js": "setTimeout(() => { throw new Error('late'); }, 5);",
    }
    for name, body in scripts.items():
        (tmp_path / name).write_text(body, encoding="utf-8")
    runner = _runner_or_skip()
    try:
        got = {name: runner.run(tmp_path / name) for name in scripts}
    finally:
        runner.close()
    assert all(p is not None for p in got.values()), "the runner answered every harness"
    assert {n: p.returncode for n, p in got.items()} == {
        "a_check.js": 0, "b_check.js": 1, "c_check.js": 0, "d_check.js": 3, "e_check.js": 1}
    assert "a ran" in got["a_check.js"].stdout and "c ran" in got["c_check.js"].stdout
    assert "AssertionError" in got["b_check.js"].stderr
    assert "late" in got["e_check.js"].stderr


def test_the_check_runner_reads_utf8_as_node_does(tmp_path):
    """check_runner.cjs decodes `readFileSync(p, "utf8")` itself; the string is
    the one node's own decoder gives, a BOM, a broken sequence and all, and
    every other kind of read is node's untouched."""
    data = tmp_path / "data.txt"
    data.write_bytes(b"\xef\xbb\xbfa\xc3\xa9 \xe2\x86\x92 \xff\xfe end\n")
    (tmp_path / "read_check.js").write_text(f"""
const assert = require("assert");
const fs = require("fs");
const f = {json.dumps(str(data))};
const want = new TextDecoder("utf-8", {{ ignoreBOM: true }}).decode(fs.readFileSync(f));
assert.equal(fs.readFileSync(f, "utf8"), want);
assert.equal(fs.readFileSync(f, "UTF-8"), want);
assert.equal(fs.readFileSync(f, {{ encoding: "utf8", flag: "r" }}), want);
assert.ok(Buffer.isBuffer(fs.readFileSync(f)));
assert.equal(fs.readFileSync(f, "latin1"), fs.readFileSync(f).toString("latin1"));
assert.throws(() => fs.readFileSync(f + ".missing", "utf8"), {{ code: "ENOENT" }});
""", encoding="utf-8")
    runner = _runner_or_skip()
    try:
        proc = runner.run(tmp_path / "read_check.js")
    finally:
        runner.close()
    assert proc is not None and proc.returncode == 0, proc and proc.stderr


def test_the_check_runner_ends_a_harness_at_its_timeout(tmp_path):
    (tmp_path / "slow_check.js").write_text("setInterval(() => {}, 1000);", encoding="utf-8")
    (tmp_path / "ok_check.js").write_text("", encoding="utf-8")
    runner = _runner_or_skip()
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            runner.run(tmp_path / "slow_check.js", timeout=0.5)
        assert runner.run(tmp_path / "ok_check.js").returncode == 0, "the runner goes on after a timeout"
    finally:
        runner.close()


def test_a_harness_that_sets_its_time_zone_keeps_it(tmp_path, monkeypatch):
    """A harness that sets process.env.TZ sees that zone whatever the host's:
    it runs in its own process, and the runner is not asked. The same script
    in the runner sees the host's zone, which is why (claunch-kj7f1 review)."""
    script = tmp_path / "tz_check.js"
    script.write_text(
        'process.env.TZ = "Asia/Seoul";\n'
        "const off = new Date(Date.UTC(2026, 0, 1)).getTimezoneOffset();\n"
        "console.log(off);\n"
        "if (off !== -540) process.exit(7);\n", encoding="utf-8")
    monkeypatch.setenv("TZ", "UTC")
    runner = _runner_or_skip()
    try:
        proc, _ = _run_check(runner.node, script, runner)
        assert runner.proc is None, "a harness that sets TZ is not sent to the runner"
        assert proc.returncode == 0 and proc.stdout.strip() == "-540", proc.stdout + proc.stderr
        in_worker = runner.run(script)
    finally:
        runner.close()
    assert in_worker is not None and in_worker.returncode == 7 and in_worker.stdout.strip() == "0", (
        "in a worker the TZ assignment does not move the zone")
    to_runner_naming_tz = [
        s for s in CHECKS
        if not _sets_time_zone(WEB / s) and re.search(r"\bTZ\b", (WEB / s).read_text(encoding="utf-8"))]
    assert to_runner_naming_tz == [], "a harness sent to the runner names TZ; it would see the host's zone there"
    cmp = tmp_path / "cmp_check.js"
    cmp.write_text('if (process.env.TZ === "UTC") {}\n', encoding="utf-8")
    assert not _sets_time_zone(cmp), "a comparison is not an assignment"


def test_a_runner_that_cannot_answer_hands_the_harness_back(tmp_path):
    """``None`` is only for a broken runner: one that exits without an answer,
    or answers with something that is not one. The test then runs the harness
    in its own process."""
    node = _runner_or_skip().node
    script = tmp_path / "x_check.js"
    script.write_text("console.log('ran alone'); process.exitCode = 4;", encoding="utf-8")
    for body in ("process.exit(0);", "process.stdin.once('data', () => console.log('not json'));"):
        broken = tmp_path / "broken.cjs"
        broken.write_text(body, encoding="utf-8")
        runner = CheckRunner(node, argv=[node, str(broken)])
        try:
            assert runner.run(script) is None, body
            proc, _ = _run_check(node, script, runner)
        finally:
            runner.close()
        # the harness ran in its own process and its own verdict came back
        assert proc.returncode == 4 and "ran alone" in proc.stdout, body


def test_every_harness_is_registered():
    """Every harness file in tests/web is named in its registry, and every name
    in a registry is a file that exists: `*_check.js` against CHECKS,
    `*_browser.cjs` against BROWSER_CHECKS.

    CHECKS is what the suite runs; the directory is what the repository has.
    Nothing kept the two in step, so a harness added without touching this file
    simply never ran -- not skipped, not reported, absent, with the suite green
    because nothing asked for it. Two files sat that way, `checklist_check.js`
    and `meshmessages_check.js`; both passed when run by hand, which is what
    makes the gap expensive rather than obvious.

    The reverse direction costs one more line and is worth it: a name left in
    a registry after its file is renamed or deleted fails as `cannot locate
    ...`, and reading that as "the harness broke" sends the next person the
    wrong way.

    BROWSER_CHECKS was added to this check after the same gap opened there:
    four of the seven browser harnesses ran nowhere, two because they sat
    outside tests/web and two because nobody listed them (claunch-6jerx).
    """
    for name, names, pattern in (("CHECKS", CHECKS, "*_check.js"),
                                 ("BROWSER_CHECKS", BROWSER_CHECKS, "*_browser.cjs")):
        assert len(set(names)) == len(names), f"a harness is listed twice in {name}"
        listed = set(names)
        present = {path.name for path in WEB.glob(pattern)}
        assert not present - listed, (
            f"harness files that nothing runs -- add them to {name}: "
            + ", ".join(sorted(present - listed))
        )
        assert not listed - present, (
            f"{name} names a file that is not in tests/web: "
            + ", ".join(sorted(listed - present))
        )


#: Harnesses the browser job does not judge (claunch-s2vtp). Read by
#: ``tools/browser_job.py`` from each side's commit; this suite only pins its
#: shape. ``test_browser_harness`` still runs every harness in BROWSER_CHECKS.
QUARANTINE = WEB / "browser_quarantine.json"
QUARANTINE_ISSUE = re.compile(r"^[a-z][a-z0-9-]*-[a-z0-9]+(\.[0-9]+)*$")


def test_quarantine_list_names_registered_harnesses_with_an_issue():
    """Every quarantined harness is in BROWSER_CHECKS and names its issue.

    A name outside BROWSER_CHECKS would quarantine nothing and read as if it
    did. An entry without an investigation issue is a harness taken out of the
    landing judgement with nobody owning its return (the issue's step 3).
    """
    body = json.loads(QUARANTINE.read_text(encoding="utf-8"))
    assert set(body) <= {"doc", "harnesses"}, sorted(body)
    entries = body["harnesses"]
    assert isinstance(entries, dict)
    stray = sorted(set(entries) - set(BROWSER_CHECKS))
    assert not stray, f"quarantined but not in BROWSER_CHECKS: {', '.join(stray)}"
    for name, entry in entries.items():
        assert isinstance(entry, dict), name
        assert QUARANTINE_ISSUE.match(str(entry.get("issue", ""))), (
            f"{name}: 'issue' must be a board id, got {entry.get('issue')!r}"
        )
        assert str(entry.get("evidence", "")).strip(), (
            f"{name}: 'evidence' (receipt path, base/tip pass counts) is empty"
        )


#: The harnesses' wait budget when nothing sets it, in milliseconds; the same
#: default as ``tests/web/harness_timeout.cjs``.
HARNESS_TIMEOUT_DEFAULT_MS = 15000
#: The process timeout that went with that budget before claunch-ry8in.
HARNESS_PROCESS_TIMEOUT_DEFAULT = 60


def harness_process_timeout(environ=os.environ) -> float:
    """Seconds one browser harness process may run, scaled with its wait budget.

    ``tools/browser_job.py`` raises ``CLAUNCH_HARNESS_TIMEOUT_MS`` to 120000;
    a harness with several waits then legitimately runs past the 60 s that
    fitted the 15 s budget, and a fixed process timeout would turn the longer
    budget into a ``TimeoutExpired`` instead of a pass. The ratio is kept;
    an unset or invalid value means the default, as in ``harness_timeout.cjs``.
    """
    try:
        budget = float(environ.get("CLAUNCH_HARNESS_TIMEOUT_MS", ""))
    except ValueError:
        budget = 0.0
    if not budget > 0:
        budget = HARNESS_TIMEOUT_DEFAULT_MS
    scale = max(1.0, budget / HARNESS_TIMEOUT_DEFAULT_MS)
    return HARNESS_PROCESS_TIMEOUT_DEFAULT * scale


def find_playwright_dir(node_path, npm_root, npx_dirs):
    """The first ``node_modules`` directory that holds ``playwright``, or None.

    Looked for in this order: the entries of ``NODE_PATH`` (a person who set
    it meant it), the global ``npm root -g``, then npx's caches
    (``~/.npm/_npx/<hash>/node_modules``) newest first. The npx hash changes
    when npx recomputes it, so a ``NODE_PATH`` copied from an old note stops
    resolving; searching the cache keeps the harnesses running without one
    (claunch-pti7f). No ``package.json`` is added to the repository for this
    (AGENTS.md, browser harness section).
    """
    candidates = [entry for entry in (node_path or "").split(os.pathsep) if entry]
    if npm_root:
        candidates.append(npm_root)
    candidates.extend(npx_dirs)
    for entry in candidates:
        if (Path(entry) / "playwright" / "package.json").is_file():
            return str(Path(entry))
    return None


def _npm_root_global():
    npm = shutil.which("npm")
    if npm is None:
        return None
    try:
        proc = subprocess.run(
            [npm, "root", "-g"], capture_output=True, text=True, timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _npx_cache_dirs(home=None):
    root = Path(home or Path.home()) / ".npm" / "_npx"
    try:
        dirs = [d / "node_modules" for d in root.iterdir() if d.is_dir()]
    except OSError:
        return []
    return [str(d) for d in sorted(dirs, key=_mtime, reverse=True)]


def _mtime(path):
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


@functools.lru_cache(maxsize=1)
def _playwright_dir():
    return find_playwright_dir(
        os.environ.get("NODE_PATH"), _npm_root_global(), _npx_cache_dirs(),
    )


def harness_env(environ=None, found=None):
    """The env a browser harness runs with: this process's, plus the
    playwright directory on ``NODE_PATH`` when one was found. Copied from the
    current environment so the isolation variables reach the child
    (test-isolation rule 3)."""
    env = dict(os.environ if environ is None else environ)
    if found:
        parts = [p for p in env.get("NODE_PATH", "").split(os.pathsep) if p]
        if found not in parts:
            env["NODE_PATH"] = os.pathsep.join([found, *parts])
    return env


#: How long the warm-up waits for a blank page's first animation frame. On
#: this WSL2 host a first frame comes either in under 3 ms or after 51-102 s
#: (claunch-0uwor.1.2: 9 of 10 under 3 ms, one at 51.4 s; claunch-0azlx: 3 of
#: 5 fresh browsers at 94-102 s). Any bound between the two groups separates
#: them; 15 s is the harnesses' own wait budget, and a longer wait only buys
#: the slow group a run whose result is not trusted anyway (operator decision
#: 2026-11-30: a timeout is "cannot tell").
WARMUP_FRAME_MS = HARNESS_TIMEOUT_DEFAULT_MS
#: The skip reason when no frame came within the warm-up: fixed per version,
#: so receipts can count it.
NO_FRAMES_REASON = (
    f"browser frames unavailable within {WARMUP_FRAME_MS // 1000}s (host rAF starvation)"
)
#: The wait budget of a re-run, and the default re-run count. The default is
#: no re-run (operator decision 2026-11-30): the same tree passed in 4 s in one
#: run and timed out at 30 s in another, in Chromium and Firefox alike, cause
#: unknown, so a timed-out harness is skipped after its first run.
#: ``CLAUNCH_HARNESS_RETRIES`` still asks for re-runs at this budget.
RETRY_BUDGET_MS = 120000
RETRY_LIMIT = 0
#: Seconds one harness may take in all, its first run and every re-run
#: (claunch-pti7f.3). Only reached when ``CLAUNCH_HARNESS_RETRIES`` asks for
#: re-runs: one run ends at its process limit (60 s at the 15 s budget). A
#: re-run gets what is left, and none starts with less than
#: :data:`HARNESS_PROCESS_TIMEOUT_DEFAULT` seconds left.
HARNESS_TOTAL_TIMEOUT = 600
#: Sets the re-run count. tools/browser_job.py sets it to 0: that job repeats
#: every harness N times and judges the green rate, and a re-run inside one
#: repetition would report a timed-out attempt as green there.
RETRIES_ENV = "CLAUNCH_HARNESS_RETRIES"

_TIMEOUT_RE = re.compile(r"Timeout \d+(?:\.\d+)?ms exceeded")
#: What tests/web/harness_timeout.cjs prints (its ``NO_FRAMES``) when a page
#: it opened drew no frame within the budget (claunch-0azlx): the harness never
#: got to test anything. Such a run is skipped with :data:`NO_FRAMES_REASON`.
NO_FRAMES_MARK = "host rAF starvation"
#: The junit ``browser_outcome`` of a harness skipped because it only timed
#: out; ``tools/browser_job.py`` reads it (``TIMEOUT_SKIPPED``).
TIMEOUT_SKIPPED = "timeout_skipped"


def timed_out_only(output):
    """True when a failed harness's output is a Playwright wait timeout and
    nothing else: the failure a re-run at a longer budget is asked for, when
    ``CLAUNCH_HARNESS_RETRIES`` asks for re-runs. An assertion failure is a
    real result and is never re-run. A page that drew no frame
    (:func:`no_frames`) counts too."""
    if "AssertionError" in output:
        return False
    return bool(_TIMEOUT_RE.search(output)) or no_frames(output)


def no_frames(output):
    """True when the harness stopped because its page drew no frame
    (harness_timeout.cjs ``awaitFrames``), before any assertion ran."""
    return NO_FRAMES_MARK in output and "AssertionError" not in output


def timeout_skip(proc):
    """The ``browser_outcome`` of a harness run that is skipped, or None.

    ``no_frames`` when its page drew no frame, ``timeout_skipped`` when it
    failed by a wait timeout only: a Playwright ``Timeout <n>ms exceeded``
    (:func:`timed_out_only`) or the process limit (:data:`HARNESS_KILLED_MARK`,
    the per-run limit and the harness total alike). None when it passed or
    failed any other way. On this host a timeout says nothing about the code
    (operator decision 2026-11-30), so it is "cannot tell" and never a
    failure; an ``AssertionError`` anywhere in the output is still a failure.
    """
    if proc.returncode == 0:
        return None
    output = (proc.stdout or "") + (proc.stderr or "")
    if "AssertionError" in output:
        return None
    if no_frames(output):
        return "no_frames"
    if timed_out_only(output) or HARNESS_KILLED_MARK in output:
        return TIMEOUT_SKIPPED
    return None


def parse_warmup(stdout):
    """``(ok, detail)`` from the browser server's first line
    (tests/web/browser_server.cjs): frames flow (``True``, the line is
    ``WS <endpoint> <ms>``), no frame within the limit (``False``), or the
    server itself failed (``None`` -- each harness then launches its own
    browser and reports for itself)."""
    line = (stdout or "").strip().splitlines()[-1:] or [""]
    line = line[0]
    if line.startswith("WS "):
        return True, line
    if line == "NOFRAME":
        return False, line
    return None, line or "no output"


#: The browser server of this pytest process (claunch-0azlx): ``(ok, detail,
#: endpoint)``, started once by :func:`_browser_server`.
_SERVER = {}


def _close_server():
    proc = _SERVER.get("proc")
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.stdin.close()  # browser_server.cjs closes its browser and exits
        proc.wait(timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        proc.kill()


def _browser_server(node, found):
    """One browser per pytest process, already drawing frames.

    Starts tests/web/browser_server.cjs, which launches a browser server and
    waits up to :data:`WARMUP_FRAME_MS` for a blank page's first frame. On
    this host a fresh browser drew its first frame after 94-102 s in 3 of 5
    launches and at once in 2; once it draws, new pages draw within 10 ms
    (claunch-0azlx). The harnesses connect to it (``CLAUNCH_BROWSER_WS``,
    harness_timeout.cjs), so the wait is paid once here instead of once per
    harness. The old warm-up launched a browser of its own and closed it,
    which said nothing about the browser each harness then launched.

    Returns ``(ok, detail, endpoint)``; ``endpoint`` is ``None`` unless ok.
    """
    if "result" in _SERVER:
        return _SERVER["result"]
    import atexit
    import queue
    import threading

    try:
        proc = subprocess.Popen(
            [node, str(WEB / "browser_server.cjs"), str(WARMUP_FRAME_MS)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", env=harness_env(found=found),
        )
    except OSError as error:
        _SERVER["result"] = (None, f"browser server did not start: {error}", None)
        return _SERVER["result"]
    _SERVER["proc"] = proc
    atexit.register(_close_server)
    lines = queue.Queue()
    threading.Thread(target=lambda: lines.put(proc.stdout.readline()), daemon=True).start()
    try:
        first = lines.get(timeout=WARMUP_FRAME_MS / 1000 + 60)
    except queue.Empty:
        first = ""
        _close_server()
        _SERVER["result"] = (False, "browser server gave no answer", None)
        return _SERVER["result"]
    ok, detail = parse_warmup(first)
    endpoint = detail.split()[1] if ok else None
    if not ok:
        _close_server()
    _SERVER["result"] = (ok, detail, endpoint)
    return _SERVER["result"]


def retry_limit(environ=None):
    """The re-run count: ``CLAUNCH_HARNESS_RETRIES`` when it is a whole number
    (negative counts as 0), else :data:`RETRY_LIMIT`."""
    raw = (os.environ if environ is None else environ).get(RETRIES_ENV, "")
    try:
        return max(0, int(raw))
    except ValueError:
        return RETRY_LIMIT


#: What harness_timeout.cjs prints on stderr when ``chromium.connect`` to the
#: shared browser (CLAUNCH_BROWSER_WS) failed and the harness launched its own.
CONNECT_FALLBACK_MARK = "harness_timeout: connect to the shared browser failed"


def connect_fallbacks(output):
    """How many launches in one harness run fell back from the shared browser
    to a browser of their own (claunch-0azlx.3)."""
    return output.count(CONNECT_FALLBACK_MARK)


def run_with_retries(run, limit=None, total=None, clock=time.monotonic):
    """Run a harness; while it fails by timing out only, run it again with the
    longer budget, at most ``limit`` times (default: :func:`retry_limit`, so the
    env decides; unset means no re-run) and only while at least :data:`HARNESS_PROCESS_TIMEOUT_DEFAULT`
    seconds of ``total`` (default :data:`HARNESS_TOTAL_TIMEOUT`) remain.

    ``run(budget_ms, left)`` gets the seconds left of ``total``; it must not run
    longer. Returns ``(proc, retries)``: ``retries`` is how many re-runs it took
    (0 = the first run decided)."""
    if limit is None:
        limit = retry_limit()
    if total is None:
        total = HARNESS_TOTAL_TIMEOUT
    start = clock()

    def left():
        return total - (clock() - start)

    proc = run(None, left())
    retries = 0
    while (
        proc.returncode != 0 and retries < limit
        and left() >= HARNESS_PROCESS_TIMEOUT_DEFAULT
        and timed_out_only((proc.stdout or "") + (proc.stderr or ""))
    ):
        retries += 1
        proc = run(RETRY_BUDGET_MS, left())
    return proc, retries


@pytest.mark.browser
@pytest.mark.parametrize("script", BROWSER_CHECKS)
def test_browser_harness(script, record_property):
    """Real scroll geometry and native touch input need a browser.

    Optional locally: install Playwright externally (``npm i -g playwright``,
    or let ``npx playwright`` cache it) with Chromium. ``NODE_PATH`` is no
    longer required: ``find_playwright_dir`` also looks at ``npm root -g`` and
    the npx cache, and the harness runs with that directory on ``NODE_PATH``.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    env = harness_env(found=_playwright_dir())
    available = _run_node(
        [node, "-e", "require.resolve('playwright')"], capture_output=True, timeout=10,
        env=env,
    )
    if available.returncode:
        pytest.skip(
            "Playwright is not installed (not on NODE_PATH, npm root -g or ~/.npm/_npx)"
        )
    frames, detail, endpoint = _browser_server(node, _playwright_dir())
    if frames is False:
        pytest.skip(f"{NO_FRAMES_REASON}: {detail}")
    if endpoint:
        env["CLAUNCH_BROWSER_WS"] = endpoint

    fallbacks = []
    budgets = []

    def run(budget_ms, left):
        run_env = dict(env)
        if budget_ms:
            run_env["CLAUNCH_HARNESS_TIMEOUT_MS"] = str(budget_ms)
        # the process limit scales with the run's budget (claunch-ry8in) and
        # never passes what is left of the harness's total (claunch-pti7f.3)
        limit = harness_process_timeout(run_env)
        budgets.append(run_env.get("CLAUNCH_HARNESS_TIMEOUT_MS") or str(HARNESS_TIMEOUT_DEFAULT_MS))
        argv = [node, str(WEB / script)]
        if left < limit:
            done = run_harness_process(argv, left, env=run_env, total=HARNESS_TOTAL_TIMEOUT)
        else:
            done = run_harness_process(argv, limit, env=run_env)
        fallbacks.append(connect_fallbacks((done.stdout or "") + (done.stderr or "")))
        return done

    proc, retries = run_with_retries(run)
    # claunch-0azlx.3: launches that could not reach the shared browser and
    # started their own, over every run of this harness (re-runs included).
    # A pass with a count above 0 came from a browser the harness launched.
    record_property("browser_connect_fallback", sum(fallbacks))
    # In the junit report a run writes (tools/sweep.py junit_env), so the
    # retry distribution can be counted per harness.
    record_property("browser_retries", retries)
    skipped = timeout_skip(proc)
    if skipped == "no_frames":
        record_property("browser_outcome", skipped)
        pytest.skip(f"{NO_FRAMES_REASON}: the harness's own page, after {retries} re-run(s)")
    if skipped == TIMEOUT_SKIPPED:
        # A wait timeout on this host is "cannot tell" (operator decision
        # 2026-11-30); an assertion failure never reaches this branch.
        record_property("browser_outcome", skipped)
        pytest.skip(
            f"{script}: timed out at the {budgets[-1]} ms wait budget after {retries} "
            "re-run(s); a timeout is not a verdict on this host (cause unknown)"
        )
    record_property("browser_outcome", harness_outcome(proc))
    if retries and proc.returncode == 0:
        record_property(
            "browser_retry_note",
            f"passed on retry #{retries} ({RETRY_BUDGET_MS // 1000}s budget)",
        )
    assert proc.returncode == 0, (
        f"[after {retries} re-run(s) at {RETRY_BUDGET_MS // 1000}s budget] " if retries else ""
    ) + proc.stdout + proc.stderr


def _fake_playwright(root):
    (root / "playwright").mkdir(parents=True)
    (root / "playwright" / "package.json").write_text("{}", encoding="utf-8")
    return root


def test_find_playwright_dir_prefers_node_path_then_npm_root_then_npx(tmp_path):
    """The search order of the browser gate (claunch-pti7f): a ``NODE_PATH``
    entry that holds playwright wins, then ``npm root -g``, then the npx cache
    in the order given; a directory without ``playwright/package.json`` is
    passed over, and nothing found is ``None`` (the gate then skips)."""
    empty = tmp_path / "empty"
    empty.mkdir()
    node_path = _fake_playwright(tmp_path / "np")
    npm_root = _fake_playwright(tmp_path / "global")
    npx_old = _fake_playwright(tmp_path / "npx-old")
    npx_new = _fake_playwright(tmp_path / "npx-new")
    joined = os.pathsep.join([str(empty), str(node_path)])

    assert find_playwright_dir(joined, str(npm_root), [str(npx_new)]) == str(node_path)
    assert find_playwright_dir(str(empty), str(npm_root), [str(npx_new)]) == str(npm_root)
    assert find_playwright_dir(None, None, [str(empty), str(npx_new), str(npx_old)]) == str(npx_new)
    assert find_playwright_dir("", str(empty), [str(empty)]) is None


def test_npx_cache_dirs_lists_newest_first(tmp_path):
    root = tmp_path / ".npm" / "_npx"
    old, new = root / "aaa", root / "bbb"
    for d in (old, new):
        (d / "node_modules").mkdir(parents=True)
    os.utime(old / "node_modules", (1_000, 1_000))
    os.utime(new / "node_modules", (2_000, 2_000))
    assert _npx_cache_dirs(tmp_path) == [str(new / "node_modules"), str(old / "node_modules")]
    assert _npx_cache_dirs(tmp_path / "nowhere") == []


def test_harness_env_puts_the_found_dir_first_and_keeps_the_rest():
    """The harness env is a copy of the caller's, so the isolation variables
    reach node (test-isolation rule 3); the found directory goes in front of
    an existing ``NODE_PATH`` once, and nothing found leaves it untouched."""
    base = {"CLAUDE_LAUNCHER_HOME": "/iso", "NODE_PATH": "/a"}
    env = harness_env(base, "/pw")
    assert env["NODE_PATH"] == os.pathsep.join(["/pw", "/a"])
    assert env["CLAUDE_LAUNCHER_HOME"] == "/iso"
    assert base["NODE_PATH"] == "/a"
    assert harness_env(env, "/pw")["NODE_PATH"] == env["NODE_PATH"]
    assert harness_env(base, None) == base
    assert harness_env({}, "/pw")["NODE_PATH"] == "/pw"


@pytest.mark.parametrize("line", [
    "page.waitForFunction: Timeout 15000ms exceeded.",
    "page.click: Timeout 30000ms exceeded.",
    "page.check: Timeout 30000ms exceeded.",
    "page.uncheck: Timeout 30000ms exceeded.",
    "locator.hover: Timeout 120000ms exceeded.",
    # a screenshot reports what was left of its budget, with a fraction
    "locator.screenshot: Timeout 29991.112999999998ms exceeded.",
    "Timeout 60000ms exceeded (harness process)",
])
def test_every_playwright_wait_timeout_counts_as_timed_out(line):
    """The timeout rule matches the timeout of any Playwright call, not one
    method: all four of these were measured on this host (s7395)."""
    assert timed_out_only(f"TimeoutError: {line}\n    at main (x_browser.cjs:220:14)\n")


@pytest.mark.parametrize("output", [
    "AssertionError [ERR_ASSERTION]: Expected values to be strictly equal",
    "AssertionError: rows\nTimeoutError: page.click: Timeout 30000ms exceeded.",
    "Error: boot() threw",
    "",
])
def test_a_real_failure_is_not_timed_out(output):
    assert not timed_out_only(output)


def test_a_page_without_frames_is_skipped():
    """harness_timeout.cjs ends a harness whose page drew no frame with its
    NO_FRAMES words (claunch-0azlx). The gate treats that like a wait timeout
    and skips instead of failing; an assertion in the same output is a real
    result and is neither."""
    js = (WEB / "harness_timeout.cjs").read_text(encoding="utf-8")
    assert f'const NO_FRAMES = "{NO_FRAMES_MARK}";' in js
    line = ("Error: browser frames unavailable within 15000ms (host rAF starvation)\n"
            "    at awaitFrames (harness_timeout.cjs:70:11)\n")
    assert no_frames(line)
    assert timed_out_only(line)
    assert not no_frames("AssertionError [ERR_ASSERTION]: x\n" + line)
    assert not timed_out_only("AssertionError [ERR_ASSERTION]: x\n" + line)
    assert not no_frames("TimeoutError: page.click: Timeout 30000ms exceeded.")


@pytest.mark.parametrize("stdout, expected", [
    ("WS ws://127.0.0.1:4242/abc 2\n", (True, "WS ws://127.0.0.1:4242/abc 2")),
    ("noise\nWS ws://127.0.0.1:4242/abc 51435\n", (True, "WS ws://127.0.0.1:4242/abc 51435")),
    ("NOFRAME\n", (False, "NOFRAME")),
    ("ERROR browserType.launch: Executable doesn't exist\n", (None, "ERROR browserType.launch: Executable doesn't exist")),
    ("", (None, "no output")),
])
def test_parse_warmup(stdout, expected):
    """Only a clear NOFRAME skips the harnesses; a probe that could not run
    leaves the decision to the harness itself."""
    assert parse_warmup(stdout) == expected


def _proc(code, out=""):
    return subprocess.CompletedProcess([], code, out, "")


@pytest.mark.parametrize("environ, expected", [
    ({}, RETRY_LIMIT),
    ({RETRIES_ENV: "0"}, 0),
    ({RETRIES_ENV: "5"}, 5),
    ({RETRIES_ENV: "-2"}, 0),
    ({RETRIES_ENV: "many"}, RETRY_LIMIT),
])
def test_retry_limit_reads_the_env(environ, expected):
    assert retry_limit(environ) == expected


def test_a_zero_retry_limit_reports_the_first_timeout():
    calls = []

    def run(budget, left=None):
        calls.append(budget)
        return _proc(1, "page.click: Timeout 30000ms exceeded.")

    proc, retries = run_with_retries(run, retry_limit({RETRIES_ENV: "0"}))
    assert (proc.returncode, retries, calls) == (1, 0, [None])


def test_run_with_retries_reads_the_env_when_no_limit_is_given(monkeypatch):
    monkeypatch.setenv(RETRIES_ENV, "1")
    calls = []

    def run(budget, left=None):
        calls.append(budget)
        return _proc(1, "page.click: Timeout 30000ms exceeded.")

    proc, retries = run_with_retries(run)
    assert (retries, calls) == (1, [None, RETRY_BUDGET_MS])


def test_by_default_a_timed_out_harness_runs_once(monkeypatch):
    """Operator decision 2026-11-30: no re-run at the longer budget unless
    ``CLAUNCH_HARNESS_RETRIES`` asks for one."""
    monkeypatch.delenv(RETRIES_ENV, raising=False)
    calls = []

    def run(budget, left=None):
        calls.append(budget)
        return _proc(1, "page.click: Timeout 15000ms exceeded.")

    proc, retries = run_with_retries(run)
    assert (proc.returncode, retries, calls) == (1, 0, [None])


@pytest.mark.parametrize("proc, expected", [
    (_proc(0), None),
    # a wait timeout only: skipped, never a failure
    (_proc(1, "TimeoutError: page.click: Timeout 15000ms exceeded.\n    at main (x_browser.cjs:9:1)"),
     TIMEOUT_SKIPPED),
    (subprocess.CompletedProcess(
        [], 1, "", f"Timeout 60000ms exceeded (harness process ran past 60s; {HARNESS_KILLED_MARK})",
    ), TIMEOUT_SKIPPED),
    (subprocess.CompletedProcess(
        [], 1, "", f"harness total budget 600s exhausted: timed out with the 60s left; {HARNESS_KILLED_MARK}",
    ), TIMEOUT_SKIPPED),
    (_proc(1, "Error: browser frames unavailable within 15000ms (host rAF starvation)"), "no_frames"),
    # an assertion: a failure
    (_proc(1, "AssertionError [ERR_ASSERTION]: Expected values to be strictly equal"), None),
    # an assertion and a timeout in one output: a failure
    (_proc(1, "AssertionError: rows\nTimeoutError: page.click: Timeout 15000ms exceeded."), None),
    (subprocess.CompletedProcess(
        [], 1, "AssertionError: x\n", f"Timeout 60000ms exceeded (harness process ran past 60s; {HARNESS_KILLED_MARK})",
    ), None),
    # any other failure: a failure
    (_proc(1, "Error: boot() threw"), None),
])
def test_only_a_timeout_only_run_is_skipped(proc, expected):
    assert timeout_skip(proc) == expected


def test_run_with_retries_reruns_only_timeouts_at_the_longer_budget(monkeypatch):
    # the count a person may set by hand; unset is 0 (the test above)
    monkeypatch.setenv(RETRIES_ENV, "3")
    timeout = "page.check: Timeout 15000ms exceeded."
    calls = []

    def scripted(results):
        def run(budget, left=None):
            calls.append(budget)
            return results[len(calls) - 1]
        return run

    proc, retries = run_with_retries(scripted([_proc(0)]))
    assert (proc.returncode, retries, calls) == (0, 0, [None])

    calls.clear()
    proc, retries = run_with_retries(scripted([_proc(1, timeout), _proc(1, timeout), _proc(0)]))
    assert (proc.returncode, retries) == (0, 2)
    assert calls == [None, RETRY_BUDGET_MS, RETRY_BUDGET_MS]

    calls.clear()
    proc, retries = run_with_retries(scripted([_proc(1, timeout)] * 5))
    assert (proc.returncode, retries, len(calls)) == (1, 3, 4)

    calls.clear()
    proc, retries = run_with_retries(scripted([_proc(1, "AssertionError: x")]))
    assert (proc.returncode, retries, calls) == (1, 0, [None])

    calls.clear()
    proc, retries = run_with_retries(scripted([_proc(1, timeout), _proc(1, "AssertionError: x")]))
    assert (proc.returncode, retries, len(calls)) == (1, 1, 2)



class _Clock:
    """A clock each ``run`` advances by the seconds it was allowed."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_the_total_limit_gives_a_re_run_only_what_is_left(monkeypatch):
    # a harness that hangs every time: each run spends its whole allowance
    monkeypatch.setenv(RETRIES_ENV, "3")
    clock, allowed = _Clock(), []
    timeout = "Timeout 60000ms exceeded (harness process ran past 60s; process tree killed)"
    exhausted = "harness total budget 600s exhausted: timed out with the 60s left; process tree killed"

    def run(budget, left):
        env = {"CLAUNCH_HARNESS_TIMEOUT_MS": str(budget)} if budget else {}
        limit = harness_process_timeout(env)
        allowed.append(min(limit, left))
        clock.now += allowed[-1]
        return _proc(1, timeout if left >= limit else exhausted)

    proc, retries = run_with_retries(run, clock=clock)
    # 60 + 480 = 540, 60 left: one more run gets exactly that, then 0 left
    assert allowed == [60, 480, 60]
    assert (proc.returncode, retries) == (1, 2)
    assert clock.now == HARNESS_TOTAL_TIMEOUT


def test_no_re_run_starts_with_less_than_the_default_process_time_left():
    clock = _Clock()
    calls = []

    def run(budget, left):
        calls.append(left)
        clock.now += HARNESS_TOTAL_TIMEOUT - HARNESS_PROCESS_TIMEOUT_DEFAULT + 1
        return _proc(1, "page.click: Timeout 15000ms exceeded.")

    proc, retries = run_with_retries(run, limit=3, clock=clock)
    assert (retries, calls) == (0, [HARNESS_TOTAL_TIMEOUT])


@pytest.mark.parametrize("proc, expected", [
    (subprocess.CompletedProcess([], 0, "", ""), "passed"),
    (subprocess.CompletedProcess([], 1, "", "AssertionError: x"), "failed"),
    (subprocess.CompletedProcess([], 1, "", "page.click: Timeout 15000ms exceeded."), "failed"),
    (subprocess.CompletedProcess(
        [], 1, "", f"Timeout 60000ms exceeded (harness process ran past 60s; {HARNESS_KILLED_MARK})",
    ), "timeout"),
    (subprocess.CompletedProcess(
        [], 1, "", f"harness total budget 600s exhausted: timed out with the 60s left; {HARNESS_KILLED_MARK}",
    ), "timeout"),
])
def test_harness_outcome_names_only_a_killed_process_timeout(proc, expected):
    assert harness_outcome(proc) == expected


# Stands in for a harness that launched Chromium: Playwright starts the browser
# with ``detached: true`` on POSIX (its own process group), so the child here is
# detached too, and prints its pid for the test to look for afterwards.
_SPAWNER_JS = """
const { spawn } = require('child_process');
const child = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], {
  detached: process.platform !== 'win32', stdio: 'ignore',
});
console.log('CHILD ' + child.pid);
setInterval(() => {}, 1000);
"""


def _alive(pid):
    if os.name == "nt":
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True,
        ).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # a zombie answers the probe; it has ended
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            return fh.read().split(") ")[-1][:1] != "Z"
    except FileNotFoundError:
        # The zombie was reaped between the probe above and this read
        # (claunch-niq69): with /proc mounted, a missing entry is a process
        # that has ended. Without /proc (macOS) the probe is the only answer.
        return not Path("/proc").is_dir()
    except OSError:
        return True


#: How long the two kill-budget tests let a harness run before the tree kill,
#: and the term grace they allow it. Measured on this machine over 20 runs:
#: node boot to "CHILD <pid>" on stdout is 0.08 s median, 0.19 s max, and the
#: tree is gone 0.08-0.14 s after SIGKILL (claunch-cc1j6). One second is more
#: than five times the slowest boot, which is the margin a timing bound needs
#: on a machine whose run-to-run noise is about 12%.
KILL_TEST_SECONDS = 1.0


def test_a_harness_past_its_limit_is_killed_with_what_it_started(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = tmp_path / "spawner.cjs"
    script.write_text(_SPAWNER_JS, encoding="utf-8")
    started = time.monotonic()
    proc = run_harness_process(
        [node, str(script)], KILL_TEST_SECONDS, term_grace=KILL_TEST_SECONDS)
    elapsed = time.monotonic() - started
    match = re.search(r"CHILD (\d+)", proc.stdout)
    assert match, proc.stdout + proc.stderr
    child = int(match.group(1))
    deadline = time.monotonic() + 5
    while _alive(child) and time.monotonic() < deadline:
        time.sleep(0.1)
    alive = _alive(child)
    if alive:
        _signal_quietly(os.kill, child, signal.SIGKILL)
    assert not alive, f"the detached child {child} outlived the killed harness"
    assert harness_outcome(proc) == "timeout"
    assert timed_out_only(proc.stdout + proc.stderr)
    assert f"Timeout {int(KILL_TEST_SECONDS * 1000)}ms exceeded" in proc.stderr
    assert elapsed < (KILL_TEST_SECONDS + KILL_TEST_SECONDS
                      + HARNESS_DRAIN_SECONDS + 5)


# A detached child that, on SIGTERM, starts one more detached process and
# writes its pid to argv[2]: a descendant born after the first collection.
_LATE_SPAWNER_JS = """
const { spawn } = require('child_process');
const fs = require('fs');
const out = process.argv[2];
const child = spawn(process.execPath, ['-e', `
  const { spawn } = require('child_process');
  process.on('SIGTERM', () => {
    const late = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], {
      detached: true, stdio: 'ignore',
    });
    require('fs').writeFileSync(${JSON.stringify(out)}, String(late.pid));
  });
  setInterval(() => {}, 1000);
`], { detached: true, stdio: 'ignore' });
console.log('CHILD ' + child.pid);
// relay the group SIGTERM to the detached child, as Playwright closes its browser
process.on('SIGTERM', () => { process.kill(child.pid, 'SIGTERM'); });
setInterval(() => {}, 1000);
"""


@pytest.mark.skipif(os.name == "nt" or not Path("/proc").is_dir(), reason="POSIX /proc walk")
def test_a_descendant_started_during_the_grace_is_killed_too(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = tmp_path / "late.cjs"
    script.write_text(_LATE_SPAWNER_JS, encoding="utf-8")
    late_file = tmp_path / "late.pid"
    proc = run_harness_process(
        [node, str(script), str(late_file)], KILL_TEST_SECONDS,
        term_grace=KILL_TEST_SECONDS)
    child = int(re.search(r"CHILD (\d+)", proc.stdout).group(1))
    assert late_file.exists(), "the child never saw SIGTERM: " + proc.stderr
    late = int(late_file.read_text())
    deadline = time.monotonic() + 5
    while (_alive(child) or _alive(late)) and time.monotonic() < deadline:
        time.sleep(0.1)
    left = [pid for pid in (child, late) if _alive(pid)]
    for pid in left:
        _signal_quietly(os.kill, pid, signal.SIGKILL)
    assert not left, f"outlived the killed harness: {left}"


@pytest.mark.skipif(os.name == "nt" or not Path("/proc").is_dir(), reason="POSIX /proc read")
def test_alive_says_no_for_a_zombie_reaped_between_its_two_probes(monkeypatch):
    # claunch-niq69: the test above once failed in 8.05 s, as fast as a pass,
    # so its wait loop had seen both pids dead; the next _alive call then said
    # one was alive. A zombie reaped after kill(0) succeeds and before
    # /proc/<pid>/stat is opened did that: the open fails and the old
    # `except OSError: return True` answered "alive" for a pid that is gone.
    proc = subprocess.Popen(["true"])
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        stat = Path(f"/proc/{proc.pid}/stat")
        if stat.exists() and stat.read_text().split(") ")[-1][:1] == "Z":
            break
        time.sleep(0.01)
    else:
        proc.kill()
        proc.wait()
        pytest.fail(f"{proc.pid} never became a zombie")
    real_kill = os.kill

    def probe_then_reap(pid, sig):
        real_kill(pid, sig)
        if pid == proc.pid and sig == 0 and proc.returncode is None:
            proc.wait()

    monkeypatch.setattr(os, "kill", probe_then_reap)
    assert not _alive(proc.pid)
    assert proc.returncode == 0, "the reap was not injected between the probes"


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="reads /proc")
def test_proc_stat_reads_ppid_and_a_starttime_that_tells_a_reused_pid():
    ppid, start = _proc_stat(os.getpid())
    assert ppid == os.getppid()
    assert _same_process(os.getpid(), start)
    assert not _same_process(os.getpid(), start + 1)
    assert _proc_stat(2 ** 22 + 7) is None


def test_a_harness_killed_at_the_total_limit_is_not_re_run(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = tmp_path / "hang.cjs"
    script.write_text("setInterval(() => {}, 1000);", encoding="utf-8")
    proc = run_harness_process([node, str(script)], 1, total=HARNESS_TOTAL_TIMEOUT)
    assert harness_outcome(proc) == "timeout"
    assert "exhausted" in proc.stderr
    assert not timed_out_only(proc.stdout + proc.stderr)
    # tools/browser_job.py's receipt still files it under timeout
    assert "timed out" in proc.stderr


def test_a_harness_within_its_limit_returns_its_own_result(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = tmp_path / "quick.cjs"
    script.write_text("console.log('ok'); console.error('note'); process.exit(3);", encoding="utf-8")
    proc = run_harness_process([node, str(script)], 30)
    assert (proc.returncode, proc.stdout.strip(), proc.stderr.strip()) == (3, "ok", "note")
    assert harness_outcome(proc) == "failed"

# The browser harnesses that load the real app.js drop its trailing `boot();`
# call so the page runs only on their fixtures. They do it with one regex, and
# when ab19cbf31 put code after that call the old `/boot\(\);\s*$/` stopped
# matching: the real boot() ran, routed home and hid the elements under test.
# Four harnesses went red and nothing reported it, because test_browser_harness
# skips without Playwright (claunch-1bhp2.1). This check needs neither node nor
# a browser, so it runs in every gate.
BOOT_STRIP = "replace(/^boot\\(\\);$/m, '')"


def test_browser_harnesses_strip_the_real_boot_call():
    app = (WEB.parents[1] / "src" / "claude_launcher" / "web" / "static" / "app.js")
    calls = re.findall(r"^boot\(\);$", app.read_text(encoding="utf-8"), re.M)
    assert len(calls) == 1, (
        f"app.js has {len(calls)} top-level `boot();` lines; the browser "
        "harnesses strip exactly one"
    )
    for harness in sorted(WEB.glob("*_browser.cjs")):
        text = harness.read_text(encoding="utf-8")
        strips = [line for line in text.splitlines()
                  if "app.js" in line and "boot" in line and "replace(" in line]
        for line in strips:
            assert BOOT_STRIP in line, (
                f"{harness.name} strips boot() with a pattern other than "
                f"{BOOT_STRIP}: {line.strip()}"
            )


HARNESS_NODE = "test_browser_harness"
BOOT_STRIP_NODE = "test_browser_harnesses_strip_the_real_boot_call"


def _harness_node_diff(lines, scripts):
    """Sort a ``--collect-only -q`` listing into the counts the guard explains.

    Returns ``(missing, extra, boot_copies, duplicates)``. The listing is read
    by node id, not by a substring of the line: ``-k browser_harness`` is a
    substring match, so the ids it collects are the parametrized harnesses,
    the boot-strip check (whose name starts with those same words), and any
    test added later whose name happens to do the same. Only the first group
    is one node per script, so only it may be compared against the list.
    """
    nodes = [line.split("::", 1)[1].strip() for line in lines if "::" in line]
    expected = [f"{HARNESS_NODE}[{script}]" for script in scripts]
    boot_copies = sum(1 for node in nodes if node == BOOT_STRIP_NODE)
    collected = [node for node in nodes
                 if node.startswith(HARNESS_NODE) and node != BOOT_STRIP_NODE]
    missing = sorted(set(expected) - set(collected))
    extra = sorted(set(collected) - set(expected))
    duplicates = sorted({node for node in collected if collected.count(node) > 1})
    return missing, extra, boot_copies, duplicates


def test_the_harness_node_diff_separates_the_three_kinds_of_id():
    """The guard below reads a listing it did not write.

    Sorted by substring, a test whose name merely starts the same way is
    counted as a harness and slips past the tally; sorted by id it is named in
    the failure instead. The four kinds are fed in one listing here so that
    each explanation the guard prints stays tied to the input that produces it.
    """
    lines = [
        "tests/test_web_topology.py::test_browser_harness[a_browser.cjs]",
        "tests/test_web_topology.py::test_browser_harness[b_browser.cjs]",
        "tests/test_web_topology.py::test_browser_harness_extra",
        "tests/test_web_topology.py::test_browser_harness[a_browser.cjs]",
        f"tests/test_web_topology.py::{BOOT_STRIP_NODE}",
        "73/360 tests collected (287 deselected)",
    ]
    missing, extra, boot_copies, duplicates = _harness_node_diff(
        lines, ["a_browser.cjs", "b_browser.cjs", "c_browser.cjs"]
    )
    assert missing == [f"{HARNESS_NODE}[c_browser.cjs]"], (
        f"a script the listing never mentions is not reported missing: {missing}"
    )
    assert duplicates == [f"{HARNESS_NODE}[a_browser.cjs]"], (
        f"an id collected twice is not reported: {duplicates}"
    )
    assert boot_copies == 1, (
        f"the boot-strip check, whose name starts with the same words, was "
        f"counted {boot_copies} times"
    )
    assert extra == ["test_browser_harness_extra"], (
        "a test whose name only starts the same way is counted as a harness: "
        f"{extra}"
    )


_WAIT_LITERAL = re.compile(r"\btimeout:\s*\d")
_DEFAULT_LITERAL = re.compile(r"\.setDefault(?:Navigation)?Timeout\(\s*\d")
_PROBE_MARK = "/* probe */"
_FIXTURE_MARK = "// not a wait budget: fixture data"


def _harness_source(name):
    return (WEB / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("name", BROWSER_CHECKS)
def test_every_harness_opens_its_browser_on_the_budget(name):
    """Every page a harness opens takes the wait budget as its default (claunch-pti7f.2).

    A wait that names no timeout uses Playwright's own 30000 ms, so
    ``tools/browser_job.py``'s ``CLAUNCH_HARNESS_TIMEOUT_MS=120000`` never
    reached it. ``harness_timeout.cjs``'s ``budgeted`` sets the budget as the
    default of every page and context the browser opens; a harness that
    launches without it is back on 30000 ms.
    """
    text = _harness_source(name)
    launches = text.count("chromium.launch(")
    assert launches, f"{name} launches no browser"
    assert text.count("budgeted(await chromium.launch(") == launches, (
        f"{name}: wrap every launch as budgeted(await chromium.launch(...))")
    assert re.search(
        r"""const \{ HARNESS_TIMEOUT, (?:atLeast, )?budgeted \} = require\(["']\./harness_timeout\.cjs["']\);""",
        text), f"{name} does not import budgeted from harness_timeout.cjs"
    assert not _DEFAULT_LITERAL.search(text), (
        f"{name} sets a literal default timeout; use HARNESS_TIMEOUT")


@pytest.mark.parametrize("name", BROWSER_CHECKS)
def test_no_harness_wait_names_a_literal_timeout(name):
    """A wait's ``timeout:`` is ``HARNESS_TIMEOUT``, or it says why it is not (claunch-pti7f.2).

    Two exceptions carry a mark on the same line. ``/* probe */``: a wait for
    an optional dialog whose failure is a valid answer
    (``if (await x.waitFor({ timeout: 1500 /* probe */ }).then(() => true,
    () => false))``) -- on the budget it would hold every run for the whole
    budget when the dialog does not come. The fixture mark: a ``timeout``
    field of a JSON body the harness serves, which no wait reads.
    """
    left = []
    for n, line in enumerate(_harness_source(name).splitlines(), 1):
        for m in _WAIT_LITERAL.finditer(line):
            tail = line[m.end():]
            if tail.lstrip("0123456789").startswith(" " + _PROBE_MARK):
                continue
            if _FIXTURE_MARK in line:
                continue
            left.append(f"{name}:{n}: {line.strip()}")
    assert not left, "\n".join(left)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("budget, at_least_20000, default", [
    (None, 20000, 30000), ("120000", 120000, 120000), ("25000", 25000, 30000),
])
def test_no_wait_is_shorter_than_it_was(budget, at_least_20000, default):
    """``atLeast`` and ``budgeted`` never cut a wait below what it had (claunch-pti7f.2).

    Measured with ``tools/browser_job.py --timeout-ms 15000`` (3 runs a side):
    ``paneoverlay_browser.cjs``'s 20000 ms wait cut to the 15000 budget went
    from base 2/3 to tip 0/3. So a wait that named more than the budget keeps
    it (``atLeast(20000)``), and the default of a budgeted page stays at
    Playwright's own 30000 ms unless the budget is larger.
    """
    env = {k: v for k, v in os.environ.items() if k != "CLAUNCH_HARNESS_TIMEOUT_MS"}
    if budget is not None:
        env["CLAUNCH_HARNESS_TIMEOUT_MS"] = budget
    script = (
        f"const m = require({str(WEB / 'harness_timeout.cjs')!r});"
        "const seen = {};"
        # a page that has already drawn: awaitFrames reads one frame from it
        "const drawn = { evaluate: async () => 1 };"
        "const fake = { newContext: async () => ({ setDefaultTimeout: (v) => { seen.context = v; },"
        "    newPage: async () => drawn }),"
        "  newPage: async () => ({ ...drawn, setDefaultTimeout: (v) => { seen.page = v; } }) };"
        "const b = m.budgeted(fake);"
        "Promise.all([b.newContext(), b.newPage()]).then(() =>"
        "  console.log(JSON.stringify([m.atLeast(20000), seen.context, seen.page])));"
    )
    done = subprocess.run([shutil.which("node"), "-e", script], env=env,
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [at_least_20000, default, default]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("endpoint, options, expected", [
    ("ws://127.0.0.1:1/x", "{ headless: true }", ["connect", "ws://127.0.0.1:1/x"]),
    # an unset environment value reaches launch as undefined: still connects
    ("ws://127.0.0.1:1/x", "{ headless: true, executablePath: undefined }",
     ["connect", "ws://127.0.0.1:1/x"]),
    # a launch that names another browser gets that browser, not the server's
    ("ws://127.0.0.1:1/x", "{ executablePath: '/opt/chrome' }", ["launch", "/opt/chrome"]),
    ("ws://127.0.0.1:1/x", "{ channel: 'chrome' }", ["launch", "chrome"]),
    # the server is gone: the harness launches its own and says so
    ("ws://127.0.0.1:1/dead", "{ headless: true }", ["launch", None]),
    (None, "{ headless: true }", ["launch", None]),
])
def test_launch_connects_to_the_shared_browser(tmp_path, endpoint, options, expected):
    """With ``CLAUNCH_BROWSER_WS`` set, a harness's ``chromium.launch(...)``
    connects to the gate's browser server instead of starting a browser
    (claunch-0azlx): the first-frame wait of a fresh browser is paid once per
    pytest process, not once per harness. A launch that names another browser
    (``executablePath``/``channel``) launches as asked, and a failed connect
    falls back to launching. Unset, launch is left alone."""
    fake = tmp_path / "node_modules" / "playwright"
    fake.mkdir(parents=True)
    (fake / "index.js").write_text(
        "module.exports = { chromium: {"
        " launch: async (o) => ['launch', (o && (o.executablePath || o.channel)) || null],"
        " connect: async (ws) => { if (ws.endsWith('/dead')) throw new Error('ECONNREFUSED');"
        "   return ['connect', ws]; } } };",
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items()
           if k not in ("CLAUNCH_BROWSER_WS", "CLAUNCH_PLAYWRIGHT")}
    env["NODE_PATH"] = str(tmp_path / "node_modules")
    if endpoint:
        env["CLAUNCH_BROWSER_WS"] = endpoint
    script = (
        "const { chromium } = require('playwright');"
        f"require({str(WEB / 'harness_timeout.cjs')!r});"
        f"chromium.launch({options}).then((b) => console.log(JSON.stringify(b)));"
    )
    done = subprocess.run([shutil.which("node"), "-e", script], env=env,
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == expected
    assert connect_fallbacks(done.stderr) == (1 if endpoint and endpoint.endswith("/dead") else 0)


def test_connect_fallbacks_count_every_launch_that_fell_back():
    """claunch-0azlx.3: the gate records how many launches of a harness run
    fell back from the shared browser; a harness may launch more than once."""
    line = CONNECT_FALLBACK_MARK + " (ECONNREFUSED); launching its own\n"
    assert connect_fallbacks("") == 0
    assert connect_fallbacks("ok\n" + line + "x\n" + line) == 2


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_a_page_that_draws_no_frame_ends_the_harness_with_the_mark():
    """``awaitFrames`` throws with :data:`NO_FRAMES_MARK` when the page drew no
    frame within the budget, so the gate can tell it from a real failure."""
    env = dict(os.environ, CLAUNCH_HARNESS_TIMEOUT_MS="50")
    script = (
        f"const m = require({str(WEB / 'harness_timeout.cjs')!r});"
        "m.awaitFrames({ evaluate: async () => -1 })"
        ".then(() => console.log('drew'), (e) => console.log(e.message));"
    )
    done = subprocess.run([shutil.which("node"), "-e", script], env=env,
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert no_frames(done.stdout), done.stdout
    assert "within 50ms" in done.stdout


def test_the_budget_checks_bite():
    """The two checks above fail on the forms they exist to catch."""
    assert _WAIT_LITERAL.search("await x.waitFor({ timeout: 5000 });")
    assert _WAIT_LITERAL.search("{timeout:3000}")
    assert not _WAIT_LITERAL.search("llm_timeout: 180,")
    assert not _WAIT_LITERAL.search("{ timeout: HARNESS_TIMEOUT }")
    assert _DEFAULT_LITERAL.search("page.setDefaultTimeout(10000);")
    assert not _DEFAULT_LITERAL.search("page.setDefaultTimeout(HARNESS_TIMEOUT);")


def test_the_browser_harness_keyword_selects_every_harness():
    """``-k browser_harness`` selects one node per harness, and no harness twice.

    ``-k`` is a substring match, so the selection is not the same thing as
    ``BROWSER_CHECKS``. Rename the parametrized ``test_browser_harness`` and
    the keyword still reaches ``test_browser_harnesses_strip_the_real_boot_call``
    — whose name starts with the same words — so it collects one node, runs
    no harness, and reports pass. Browser harnesses skip by default in this
    repository, so no other gate sees that: a whole suite can stop running
    silently. That happened (claunch-1bhp2.1): four harnesses were red while
    every gate stayed green.

    A second way has no source-level tell at all (claunch-qx1rp): the list the
    parametrize receives can be cut down — ``BROWSER_CHECKS[:3]`` reads as
    ``BROWSER_CHECKS`` to a source check, and leaves ``len(BROWSER_CHECKS)`` at
    its full value — while the keyword collects four nodes instead of
    eighty-seven.

    So this test does not read the source: it runs the selection and counts
    what it collects. It reads no document either. An earlier revision of this
    test asserted that ``CLAUDE.md`` spelled the harness count correctly; that
    went away (claunch-fy8ju, user decision) because a string match goes red
    when the prose is rewritten, not when the behaviour changes, and the count
    appears nowhere in the command the section prints.
    """
    assert len(BROWSER_CHECKS) > 1, f"only {len(BROWSER_CHECKS)} browser harness(es)"
    # `--collect-only` executes no test body, so this cannot recurse into
    # itself; the child inherits this run's window grant rather than
    # acquiring a second one (tests/conftest.py's `inherited_grant`).
    here = Path(__file__).resolve()
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", str(here), "--collect-only", "-q",
         "-k", "browser_harness", "-p", "no:cacheprovider"],
        capture_output=True, text=True, encoding="utf-8", timeout=180,
        cwd=str(here.parents[1]),
    )
    assert proc.returncode == 0, (
        "`-k browser_harness` does not run cleanly against this module:\n"
        f"{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}"
    )
    nodes = proc.stdout.splitlines()
    missing, extra, boot_copies, duplicates = _harness_node_diff(nodes, BROWSER_CHECKS)
    assert not (missing or extra or duplicates), (
        f"`-k browser_harness` does not collect exactly one harness node per "
        f"BROWSER_CHECKS entry ({len(BROWSER_CHECKS)}).\n"
        f"  expected but not collected: {missing or 'none'}\n"
        f"  collected more than once: {duplicates or 'none'}\n"
        f"  collected but not expected: {extra or 'none'}\n"
        "A sliced or filtered parametrize list drops entries; a test whose "
        "name starts with the same words is run by that selection "
        "without being one of the harnesses."
    )
    assert boot_copies == 1, (
        f"`-k browser_harness` collects {boot_copies} copies of "
        f"{BOOT_STRIP_NODE}; it should be collected exactly once"
    )


#: A parameter named ``tr`` in search-anything.js: a function declaration's or
#: an arrow function's. The module's translation function is ``tr`` (line 3).
SHADOWED_TR = re.compile(
    r"function\s*\w*\s*\(([^)]*,\s*)?tr\s*[,)]"
    r"|\(([^()]*,\s*)?tr\s*[,)][^=]*=>|\btr\s*=>")


def test_no_search_anything_function_takes_a_parameter_named_tr():
    """search-anything.js names its translation function ``tr``; a parameter
    of the same name hides it inside that function. claunch-0azlx.2:
    ``renameDbRow(tr, g)`` took the table row as ``tr``, so its
    ``tr("settings.search.db-rename-hint", ...)`` threw TypeError before
    ``tr.after(row)``; the rename row never reached the page, and
    search_anything_browser.cjs:386 waited 120 s for its input. The harness
    is a browser test (not in T0/T1), so this static check is what a
    targeted run sees."""
    static = Path(__file__).resolve().parents[1] / "src" / "claude_launcher" / "web" / "static"
    text = (static / "search-anything.js").read_text(encoding="utf-8")
    assert "const tr = (key, fallback, vars)" in text  # the function this guards
    hits = [f"{n}: {line.strip()}" for n, line in enumerate(text.splitlines(), 1)
            if SHADOWED_TR.search(line)]
    assert not hits, "a parameter named tr hides the translation function:\n" + "\n".join(hits)


def test_work_board_page_is_registered():
    """claunch-29dda: #/work is the work board (workboard-page.js over
    GET /api/workboard). It replaced #/timeline and #/context: both nav
    entries, their pages and their scripts are gone, and the two old
    addresses open the work board."""
    static = Path(__file__).resolve().parents[1] / "src" / "claude_launcher" / "web" / "static"
    for gone in ("ctxsum", "timeline"):
        assert not (static / gone).exists(), gone
    for gone in ("attention.js", "attnpanel.js"):
        assert not (static / gone).exists(), gone
    html = (static / "index.html").read_text(encoding="utf-8")
    nav = re.findall(r'<a href="(#/[^"]*)" data-page="([^"]+)"', html)
    assert ("#/work", "work") in nav
    assert not [n for n in nav if n[1] in ("context", "timeline")]
    assert 'id="work-view"' in html and 'id="timeline-view"' not in html
    scripts = re.findall(r'<script src="([^"]+)"></script>', html)
    assert "static/workboard-page.js" in scripts
    assert not [s for s in scripts if "ctxsum" in s or "attn" in s or "attention" in s]
    js = (static / "app.js").read_text(encoding="utf-8")
    assert 'case "work": showView("work"); globalThis.WorkboardPage.open(); break;' in js
    assert 'work: "work-view",' in js
    assert 'globalThis.WorkboardPage?.stop();' in js
    for gone in ("openTimelinePage", "openContextPage", "AttnPanel", "ClaunchAttention", "attnNote"):
        assert gone not in js, gone


def test_both_thread_pages_mark_a_jump_with_a_rule():
    """claunch-8a47v.1.1: a thread-ask jump marks the row it landed on with
    `.th-jump-hit` — the session panel's bubble (`threads-pane.js`) and the
    All-threads page's row (`threads-history.js`, `settlePin`). A mark is only
    visible when a rule matches *that page's* row class: the panel's rows are
    `.th-msg`, the All-threads rows are `.thh-msg`. `style.css` carried only
    the first, so the second set the class and nothing showed. This pins a
    rule for both, carrying the same values, and pins that both pages still
    add the class — a rule nobody matches is as invisible as no rule at all."""
    static = Path(__file__).resolve().parents[1] / "src" / "claude_launcher" / "web" / "static"
    for name in ("threads-pane.js", "threads-history.js"):
        js = (static / name).read_text(encoding="utf-8")
        assert 'classList.add("th-jump-hit")' in js, name
    css = (static / "style.css").read_text(encoding="utf-8")
    rules = {}
    for selector in (".th-msg.th-jump-hit", ".thh-msg.th-jump-hit"):
        found = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
        assert found, selector
        rules[selector] = " ".join(found.group(1).split())
    assert "outline: 2px solid" in rules[".th-msg.th-jump-hit"]
    # the All-threads rule mirrors the panel's, so the two pages mark alike
    assert rules[".thh-msg.th-jump-hit"] == rules[".th-msg.th-jump-hit"]


def _static_text(name):
    static = Path(__file__).resolve().parents[1] / "src" / "claude_launcher" / "web" / "static"
    return (static / name).read_text(encoding="utf-8")


def test_reparent_entry_points_are_wired():
    """claunch-v5cav.1: a session moves under another parent from the rail
    card's ↳ and the header's ↳ move. What they do is measured by
    reparent_browser.cjs, which no landing gate runs (claunch-ry8in); this
    pins the wiring in every targeted run."""
    html = _static_text("index.html")
    assert re.search(r'<button id="term-reparent" class="term-btn"', html), \
        "the header template has no term-reparent button"

    toolbar = _static_text("toolbar.js")
    order = re.search(r"const MINIMIZE_ORDER = \[(.*?)\];", toolbar, re.S)
    assert order, "toolbar.js lost MINIMIZE_ORDER"
    names = re.findall(r'"([\w-]+)"', order.group(1))
    # it narrows to a glyph and then into the ⋯ menu beside fork and merge
    assert "term-reparent" in names
    assert names.index("term-reparent") == names.index("term-merge") + 1
    assert '"term-reparent": "↳"' in toolbar, "term-reparent has no glyph in the icon map"

    app = _static_text("app.js")
    start = app.index("async function openReparentModal(name)")
    body = app[start:app.index("\n}\n", start)]
    post = re.search(r"api\(`/api/sessions/\$\{encodeURIComponent\(name\)\}/parent`,"
                     r"\s*\{(.*?)\}\);", body, re.S)
    assert post, "openReparentModal does not POST to /api/sessions/{name}/parent"
    # an operator move: the body names the new parent and nothing else (no actor)
    assert re.search(r"body: JSON\.stringify\(\{ parent \}\)", post.group(1))
    assert "actor" not in body
    assert "refreshSessions()" in body
    # the root row (claunch-v5cav.4) detaches instead: the existing operator
    # detach, an empty body, no new endpoint — offered only to a session with
    # a parent (or an orphan's lost one)
    detach = re.search(r"if \(parent === REPARENT_ROOT\) \{\s*"
                       r"const resp = await api\(`/api/sessions/\$\{encodeURIComponent\(name\)\}/detach`,"
                       r"\s*\{(.*?)\}\);", body, re.S)
    assert detach, "openReparentModal's root pick does not POST /api/sessions/{name}/detach"
    assert re.search(r'body: "\{\}"', detach.group(1))
    assert "const rootOk = !!(self && (self.parent || self.orphan_of));" in body
    assert "reparentCombo(reparentCandidates(cache, name), rootOk)" in body
    assert 'const REPARENT_ROOT_LABEL = "(root — no parent)";' in app

    # the rail card: ↳ sits directly left of +, so + keeps its place against 📌
    # (claunch-g6ecv)
    assert 'move.className = "sess-move";' in app
    assert re.search(r"actions\.append\(\.\.\.\(move \? \[move\] : \[\]\),\s*"
                     r"\.\.\.\(plus \? \[plus\] : \[\]\),\s*"
                     r"\.\.\.\(pin \? \[pin\] : \[\]\)", app), \
        "rail actions are not ordered sess-move, sess-plus, pin"
    # the header button opens the same dialog for the open session, through
    # the header's verb table (claunch-1ltfz.4: a canvas tile's copy runs the
    # same entry on the tile's session; runHeaderVerb ignores a press with no
    # session, as the old `if (currentName)` did)
    assert re.search(r'\$\("term-reparent"\)\.addEventListener\("click", \(\) => '
                     r'runHeaderVerb\("term-reparent", currentName\)\);', app)
    assert '"term-reparent": (name) => openReparentModal(name),' in app
