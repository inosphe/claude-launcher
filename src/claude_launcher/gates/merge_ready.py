"""Would the parent accept this branch right now -- and if not, which fix?

The round trip this closes, as it actually runs. A worker rebases onto the
integration target, files ``LANDING REQUEST @ <tip>``, freezes its branch and
sits in ``await-landing`` doing nothing. Meanwhile the leader integrates in
*batches*: ``improv-leader`` opens a window every 300s and merges whatever has
collected in it, then sweeps. So the wait is long by design, and the target
moves during it -- other workers land. The leader's ``preflight`` then measures
the divergence by hand and sends the branch back with ``REBASE REQUESTED``.

Count what that rejection costs: a leader turn spent measuring, a mesh round
trip, a board transition (``in_review`` -> ``in_progress``) and back, and a
worker woken to redo a step it already passed. Now count what the rejection
*is*: two git commands. It is a measurement, not a judgement -- and cflow
already runs measurements without spending anyone's turn. ``verify`` is one
(the machine gate on leaving a step); ``awaits.probe`` is the other (the
daemon re-measures while the run sits still, and speaks only when the answer
changes). This script is the measurement both of them call, and the leader's
``preflight`` calls the same one, so the two sides cannot disagree about the
same branch any more.

Two verdicts, not one
---------------------
``improv-leader`` used to give one answer -- "rebase first" -- for two
different facts, and that conflation is the friction. They come apart:

* **Conflict.** ``git merge-tree`` says the two sides collide. Nothing but a
  rebase (or a merge somebody resolves) gets past that. Exit ``3``.
* **A moved baseline.** The target is ahead of the fork point but the merge is
  clean. The branch *merges*; what is stale is the **evidence**. A worker's
  targeted test numbers were taken on its own base, and if the base moved they
  do not describe the tree that will land. Exit ``1``.

Distance alone is not the first one. With ``behind == 0`` the target is an
ancestor of this branch and a ``--no-ff`` merge cannot collide with anything;
demanding a rebase there is an empty demand. That much is now settled between
worker and leader (board ``claunch-mde``, leader ruling of 2026-08-26).

But a clean ``merge-tree`` is not a pass either, and the measured case is from
this very round: ``s130``'s branch added a test requiring every gate under
``tools/`` to put this checkout's ``src`` first, while master meanwhile landed
a fifth gate (``landed_check.py``) that did not. Different files, so the text
does not collide and ``merge-tree`` reports clean -- and the merged tree is
red. It took a human rebasing to meet it; the fix is ``90a07a9``. A gate that
passed on "no conflict" would have shipped that red. So ``behind > 0`` demands
a re-measurement even when the merge is clean.

Re-measuring without rebasing
-----------------------------
The leader accepts the cheaper remedy: build the merge that will actually
happen, run the targets on *that*, and report the numbers -- the branch itself
never moves, so the tip the reviewer signed off on stays the tip that lands.
This script makes that remedy a **fact it can check** rather than a claim in a
report. The worker leaves the preview merge behind as a ref:

    git worktree add --detach <tmp> <target>
    git -C <tmp> merge --no-ff <branch>
    uv sync --extra test --directory <tmp>
    uv run --directory <tmp> --no-sync python tools/changed_tests.py --repo <tmp> --base <target> --no-defer
    git update-ref refs/claunch/preview/<branch> $(git -C <tmp> rev-parse HEAD)

The two middle lines are the measurement, and both halves of the second one
carry weight (``claunch-873ys``). Without ``--repo <tmp>``,
``changed_tests.py`` asks the daemon where the session stands and measures
*that* tree, so ``cd <tmp>`` followed by a bare run reuses or re-runs the
session's own receipt and reads as a green re-measure of the preview. With
``--repo`` but no ``uv sync``, ``<tmp>`` has no environment of its own and
the gate refuses rather than run another checkout's pytest (``claunch-7sj``).
``--no-defer`` keeps window defer off for this hand-run form: ``<tmp>`` is
deleted by hand after the run, so a runner that outlived the root would have no
tree to run in. The command that can be deferred is ``tools/preview_land.py
--branch <branch> --base <target>`` (claunch-az237.8.4): it does these steps
itself and hands the ref and the removal of its worktree to the gate's own
runner (``changed_tests.py --then-json``), which is why the re-measure the
verdict hint spells out is that command and not the five lines above.

Given that measurement, this asks one question of the ref it leaves behind: are its two parents exactly this tip and the
target's tip? If they are, the numbers were taken on the pair being judged
now. If the target moves again, the second parent stops matching and the
verdict goes back to ``1`` by itself -- which is the property the whole design
turns on, because that is the moment a stale baseline is created and nobody is
looking.

The same answer, already filed
------------------------------
Sometimes the re-measurement being demanded has already run: the leader's
preview sweep subagent swept the merge commit's tree green, the receipt is on
disk, and the branch's targeted question is a subset of that suite. Wide
answers narrow (board ``claunch-ol3b`` -- the reverse direction, a targeted
green standing in for the suite, stays refused; ``sweep.py`` keeps the two
receipt kinds apart and this gate only ever reads the suite side). So before
asking for a re-measurement this asks ``sweep.find_receipt_by_tree`` for the
tree the merge will write -- computed with the same ``merge-tree
--write-tree`` the conflict check already ran -- falling back to
``find_receipt_by_code_tree``, the weaker rung ``sweep.py check`` already
stands on: the trees differ, but only in the board. A green receipt there is
exit ``0`` with the receipt named. Like the preview ref, it goes stale by
itself: the target moving again writes a different landing tree, and the
lookup finds nothing.

Measured before the commit
--------------------------
A worker whose branch is behind measures the landing tree before it commits
(``preview_land.py --worktree``, claunch-ary2g.2), so there is no tip to name
in a preview ref yet. :func:`_landing_measured` accepts that receipt when its
tree is the tree ``merge-tree --write-tree`` computes now and its run was
based on the target's tip. On that hit the gate also **writes the preview
ref** the measurement stands for -- ``commit-tree <landing tree> -p <target
tip> -p <tip>`` at ``refs/claunch/preview/<branch>``, the same pair and the
same tree ``preview_land.py`` would leave. Without it the leader's
``--allow-target-advance`` checks (:func:`_advanced_target_is_covered`,
:func:`_advance_verdict`) have no baseline once the target moves again, and the
branch goes back to a re-measurement there: the double run this was written to
remove, one stage later. The gate writes it, not a worker-only flag, because a
leader's write is the same pair and the same tree, and a flag would depend on a
prompt line nobody may forget. A write that fails because the environment names
no commit identity is **not** absorbed into a ``ready`` answer: the receipt
promised a baseline, the leader's check reads that ref, and the gate answers
``2`` with the reason and the remedy (claunch-hq7aw -- measured as ``Author
identity unknown`` in a daemon that starts without ``GIT_CONFIG_GLOBAL``, where
the ref was silently missing and the verdict still said ``0``). A write that
fails for any other reason keeps the verdict and prints its line, as it always
did. It never replaces a ref for this tip built on a newer target. The ref is
local, like every preview ref: a leader on another machine does not see it.

A merge-train ref (claunch-ary2g.1.1) is accepted the same way:
:func:`_train_covers` looks under ``refs/claunch/train/`` for a commit whose
second parent is this tip, whose tree is the landing tree, and whose first
parent has the target's tree. That is the prefix ``preview_land.py --train``
measured with this candidate on top of the ones queued before it, once those
have landed.

What it does not prove, kept honest in the same spirit as
``landed_check.py``: for a preview ref, that anyone actually ran the tests on
it. It proves the tree existed and which two commits it merged. The numbers
in the report remain the worker's word, judged by the leader, as they always
were. (The receipt path is the stronger one here: it names a run that
happened and its counts.) Nor does it know whether the merged tree runs --
``git`` being quiet means the lines did not collide. The leader's post-merge
sweep is the authority there, and ``mergecheck.py`` covers the one silent
case in between (one side deletes a symbol the other started calling).

Ready on the branch side is not "the merge can run"
---------------------------------------------------
Everything above is about two commits. A merge happens in a **working tree**,
and git refuses to start one whose result would write over a file that tree is
dirty on -- before the merge begins, with no conflict and nothing for the
branch's owner to fix. This repository shares one checkout between many
sessions, so that is a normal state rather than an exception, and it caught
two consecutive integration rounds: the gate answered ``0``, the leader
entered its merge step, and ``git merge`` refused because another session's
uncommitted work sat in four of the files being merged. Both times a human
found it by running ``git status`` on a hunch.

``--checkout`` closes that: give it the tree the merge will run in (or pass it
bare and it finds whichever worktree has the target checked out), and it
intersects "files the merge writes" with "files that tree is dirty on". A
non-empty intersection is exit ``4``. It is **off by default** because this
same script is the worker's alignment gate, run from the worker's own
worktree, and a worker's worktree is dirty because it is working -- on by
default it would answer ``4`` for every worker doing its job.

That intersection is the whole answer for the working tree and only half of
it for the index, which is the gap board ``claunch-tsh7`` measured: the gate
answered ``0`` for ``s390-codex-enter`` and ``git merge`` refused, naming two
files the branch does not touch and another session had **staged**. A
``--no-ff`` merge -- the only kind this repository lands with -- requires the
entire index to match ``HEAD`` before it begins, so a staged entry refuses
whatever path it sits on, while the same edit left unstaged goes through.
Both measured on git 2.48.1; :func:`_dirty` carries the cases. So ``4`` fires
on either, and the report keeps the two apart, because a reader told that a
file blocks the merge will go looking for it in the merge's diff.

The ready (``0``) and re-measure (``1``) verdicts also print one machine-readable
line, ``judged-base: <sha>``: the target commit the verdict was judged against.
It is a **commit, not a tree** -- ``claunch-merge-ready-sha-not-tree-aiot``
tracks the places where a tree comparison would be the right freshness rule,
and if that rule changes this line's meaning has to move with it. Its reader is
``tools/preview_land.py --expect-base``: that flag compares the base it is
about to merge onto with this sha, and when the base moved and the merge now
conflicts it stops before a worktree is built (claunch-az237.32 -- the round-5
preview of 2026-11-28 merged onto a base the gate had not judged).

Exit codes -- ``0`` ready, ``1`` re-measure, ``2`` could not tell, ``3``
rebase, ``4`` dirty checkout, ``5`` landed (only with ``--landed-exit``;
see :data:`LANDED`). ``6`` (blocked by the browser job) is retired: the
browser harnesses are judged after landing (claunch-rq1x6). Separate codes rather than one because
``awaits.probe`` compares **exit codes only** and deliberately ignores output
(``cflow/model.py``, :class:`Awaits`): folded together, a branch that went
from stale to conflicted would flip nothing and the daemon would say nothing.
``2`` keeps the meaning ``landed_check.py`` gave it so the two gates read
alike, and ``4`` is new rather than a reuse so that no existing caller's
reading of ``0``/``1``/``2``/``3`` changes.

``2`` also answers one case the veto-less ready path used to swallow: a
landing-tree receipt was the verdict, the preview ref that receipt stands
for could not be written, **and the reason is that git resolves no commit
identity here** (``Author identity unknown`` under a daemon with no
``GIT_CONFIG_GLOBAL``, claunch-hq7aw). The branch side is fine, and the
answer is still not one a landing can stand on: the leader's advance check
reads that ref, and a ``ready`` that leaves it missing sends a worker to wait
for a baseline that was never left. ``2`` routes to the human the identity
belongs to, in every caller that already reads these codes, so no reader
changes. Every *other* failed write keeps ``0`` and its printed line, as it
always did -- the contract other gates read does not move with this.

The same number is written into the output as its **last line** (``exit: 1``),
because a gate is read through a pipe more often than not and a pipe throws
the exit code away: ``cmd | grep -v "^warning:"; echo $?`` reports
``grep``'s status. Measured three times in one day on the board this change
comes from (``claunch-gate-exit-code-masked-by-pipe-a4ny``), once with the
verdict reversed -- ``0`` read through a pipe where the gate had answered
``1`` and was refusing the landing. ``$?`` is unchanged and remains the
contract; the last line is the second copy, for ``tail -1``. ``2>&1 |
tail -1`` gets it as well, because stdout is block-buffered when piped and
flushed at interpreter exit, after every stderr line the run wrote.

What the output has to carry, per the board's convention on quiet empty
answers (``claunch-peyn``): an empty answer prints its denominator ("0 of 12
files the merge writes"), an input that cannot be read is refused rather than
matched to nothing, entries that did not parse are counted and keep the answer
off green, and a verdict that skipped the tree check says it skipped it.

Output is ASCII only, for the reason ``mergecheck`` gives: it prints into a
Windows console as often as a Unix one, and a character outside the code page
raises rather than garbles.
"""

from __future__ import annotations

import argparse
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import List, Optional, Tuple

# This module is the verdict; ``tools/merge_ready.py`` is the entry point that
# runs it from a checkout (claunch-ll42g). The entry point puts the checkout's
# ``src`` first (tests/test_gates_run_this_checkout.py holds it to that), so
# the ``claude_launcher`` imports below resolve HERE rather than against
# whatever an installed copy holds. This module asks the *package* nothing
# else: the receipt format is borrowed from tools/sweep.py by path, the way
# changed_tests.py borrows it -- a receipt is a format, and a format split
# across files drifts. ``tools/`` is not part of the installed package, so the
# verdict exists only inside a claude-launcher checkout (``cli_gate``
# CHECKOUT_ONLY).

#: The checkout this file lives in (``src/claude_launcher/gates/`` is three
#: levels below it). The dependency set is read relative to it.
GATE_ROOT = Path(__file__).resolve().parents[3]

#: This file and its entry point, as paths relative to :data:`GATE_ROOT`.
GATE_FILE = "src/claude_launcher/gates/merge_ready.py"
ENTRY_POINT = "tools/merge_ready.py"


def _load_sweep():
    """``tools/sweep.py``, by path -- ``tools`` is not on ``pythonpath``."""
    spec = importlib.util.spec_from_file_location(
        "sweep", GATE_ROOT / "tools" / "sweep.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sweep = _load_sweep()

from claude_launcher import test_tiers  # noqa: E402  (after the sys.path insert)
from claude_launcher.gates import integration_target  # noqa: E402

READY = 0
REMEASURE = 1
CANNOT_TELL = 2
REBASE = 3

#: The branch side is ready and the merge still cannot start, because the
#: working tree it would run in refuses it: dirty on a file the merge writes,
#: or holding any staged entry at all (a ``--no-ff`` merge needs the whole
#: index to match ``HEAD`` -- see :func:`_dirty`). A fifth code rather than
#: folding into ``1`` or ``3`` for the reason the other four are separate:
#: ``awaits.probe`` compares exit codes and ignores output, and the remedy
#: here is neither a rebase nor a re-measurement -- nothing the branch's owner
#: can do fixes it. Only reachable with ``--checkout``.
DIRTY_CHECKOUT = 4

#: The target already contains this tip, brought in by a merge: the work
#: landed. A tip on the target's own first-parent line is contained too, and
#: that is a branch never committed on, not a landing -- it stays ``0``,
#: "nothing to land" (claunch-gzi50; :func:`_on_first_parent`). Without
#: ``--landed-exit`` that is ``0`` like every other ready answer, which is
#: right for a gate (nothing blocks) and wrong for a probe: ``await-landing``
#: runs this under ``awaits``, which speaks only when the exit code changes,
#: and a branch that was ready before the merge and is landed after it
#: answered ``0`` both times -- so the daemon said nothing at the one moment
#: the waiting worker needed to hear. The worker learned of its landing only
#: from the leader's notice, and the notice was addressed by board state:
#: an issue left ``in_progress`` missed it, and one merged a round earlier
#: but not yet closed read the next round's notice as a re-measure request
#: (claunch-dlq0o; s753 re-ran rebase and peer review on landed work).
#: Opt-in, for the reason ``4`` is: callers that ask only "does anything
#: block this merge" -- the leader's preflight, ``merge.yaml`` -- read ``0``
#: as that, and for them a landed branch is that. The worker's rebase gate
#: turns it on as well, because this repository's project layer holds that
#: gate and the await-landing probe to one command; there ``5`` refuses the
#: step, and the step's instructions say where a landed branch goes instead.
LANDED = 5

#: ``6`` was "blocked by the browser job" (claunch-ry8in.3). The landing
#: gate no longer reads a browser receipt (claunch-rq1x6): the delayed sweep
#: runs the harnesses on the landed tip and reports a regression as a fix
#: issue. The code is not reused, so an old caller's reading of ``6`` cannot
#: meet a new meaning.

#: Exit codes this gate once answered and no longer does. A checkout cut
#: before a code was retired still runs the old copy of this file, which
#: answers with the codes *it* knew -- so a retired code at the caller means
#: "the gate in this checkout is older than the target", and the remedy is to
#: rebase onto the target and measure again, not to ask anyone
#: (claunch-az237.10: a branch cut at ``9eb548a63`` kept answering ``6``
#: after it was retired, and a person was asked to skip it three times). The
#: workflow that reads this gate spells the same set in its ``align`` loop;
#: ``tests/test_merge_ready_stale_gate.py`` holds the two equal. Any *other*
#: code this file never declared (a shell's 124/126/127, a signal's 128+n) is
#: not staleness and is not rebased away.
RETIRED = (6,)

#: Every code this file answers today, for the same reader.
DECLARED = (READY, REMEASURE, CANNOT_TELL, REBASE, DIRTY_CHECKOUT, LANDED)

#: Modules the verdict path imports only on some branches of it -- inside a
#: function, so a plain import of this file never loads them. ``--deps`` and
#: the stale-gate check load them on purpose: left out, the measured set was
#: 13 files where the verdict path reads 17, and ``gates/landing_target.py``
#: drifting between ``9eb548a63`` and master went unseen (claunch-az237.10,
#: BRIEF v3).
LATE_IMPORTS = ("claude_launcher.cflow.checkout", "claude_launcher.gates.landed_check")

#: The top-level directories the gate's own code lives in.
GATE_DIRS = ("src", "tools")

#: Marks that leave the dependency set incomplete: the stale-gate check
#: answers ``2`` rather than read an incomplete set as "nothing moved".
INCOMPLETE = ("unavailable", "missing")

#: The target a branch integrates into when nothing says otherwise. A nested
#: worker's target is its parent's branch, not this -- see :func:`_target`.
#: The value is the shared rule's (``gates/integration_target.py``), which
#: ``claunch gate abandoned-pr`` reads too (claunch-05d2q).
DEFAULT_TARGET = integration_target.DEFAULT_TARGET

#: Where a preview merge is left for this gate to find. Under ``refs/claunch``
#: rather than ``refs/heads`` so it is not a branch: it must not show up in
#: ``git branch``, must not be pushed by default, and must never be something
#: the leader could merge by mistake.
PREVIEW_NS = "refs/claunch/preview"
TRAIN_NS = "refs/claunch/train"

#: ``--checkout`` with no path: find the tree from the target instead of being
#: told where it is. Passing a path means the caller remembers where the
#: target lives, and that memory is the thing that goes stale -- an
#: integration branch is often checked out nowhere at all, and master moves
#: between checkouts. git already knows; ask it.
DERIVE_FROM_TARGET = "@target"

#: How many blocking paths are printed before the rest are counted instead.
#: The count is printed either way: a gate that truncates without saying so
#: reads as "that was all of them".
BLOCKED_LISTED = 10


def _cwd_toplevel() -> Optional[Path]:
    """The working tree this command was run in, or ``None`` when it was not
    run in one.

    ``git rev-parse --show-toplevel`` rather than ``cwd``: a gate is often run
    from a subdirectory of the tree it is about, and the subdirectory is not
    an answer any git question accepts.
    """
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
    except Exception:  # noqa: BLE001 - no git on PATH, or it would not start
        return None
    # A path that is not UTF-8 is not read as some other path (claunch-sw8kg,
    # strict decoding): None is the "not a git tree" answer above.
    if proc.returncode != 0 or proc.stdout is None:
        return None
    out = (proc.stdout or "").strip()
    return Path(out) if out else None


def _resolve_repo(explicit: Optional[str], prefer_cwd: bool = False) -> Tuple[Path, str]:
    """Which checkout to ask about, and how we came to think so.

    Same resolution as ``landed_check.py``, and for the same defect: the run's
    directory was assumed to be this session's own tree, and it is not
    whenever the run was keyed at the repository root while the worker stands
    in a worktree. This gate failed that shape in the other direction --
    standing on ``master`` it read ``tip == target_tip`` and answered
    ``ready: nothing to land``, exit 0, about a branch it never looked at.

    ``--repo`` wins outright so tests and hand-runs never depend on a daemon;
    that precedence lives in ``own_checkout`` so all three answers are decided
    in one place. Every failure of the lookup falls back to the working
    directory, the answer this always gave.

    ``prefer_cwd`` is the third answer, for the one subject the daemon cannot
    know about: ``--branch HEAD`` (the default) means "the tree I am standing
    in", and the tree the command was run in is a better reading of that than
    the checkout the daemon registered for the session. Without it a run keyed
    at a workspace root and standing in another repository's worktree measured
    the *session* checkout's HEAD -- a tree holding none of this round's
    commits -- and answered ``ready: nothing to land``, exit 0, about a branch
    it never looked at (gds6-zvwm.3.3, the third sighting of that shape).
    A directory that is not a git working tree keeps the old answer: the
    session checkout, else the run directory.
    """
    if explicit is None and prefer_cwd:
        here = _cwd_toplevel()
        if here is not None:
            return here, "command cwd"
    try:
        from claude_launcher.cflow import checkout

        where, how = checkout.own_checkout(explicit)
        return Path(where), how
    except Exception:
        # No package, no daemon, no managed session: the answer every caller
        # gave before this existed.
        return Path(explicit or ".").resolve(), "named" if explicit else "run cwd"


def _branch_elsewhere(branch: str) -> Tuple[Optional[Path], str]:
    """A known checkout whose repository has ``branch``, or ``(None, why)``.

    The other half of the defect ``_resolve_repo`` documents, and the one
    ``--landing`` hit in ``landed_check.py`` (gds6-zvwm.3.1): a run keyed at a
    workspace root has its branch in *another* repository's worktree, so the
    checkout this session stands in resolves fine and simply does not have the
    branch. Measured that way this gate answered ``cannot tell: no commit
    's6912-...'`` -- true about the tree it looked in, and useless, because the
    branch was one repository away.

    ``--repo`` still wins outright -- a caller that names a checkout is
    answerable to that checkout, and a gate that quietly measured a different
    repository would be worse than one that refuses. This runs only when no
    ``--repo`` was given and the branch is not in the checkout we resolved.
    """
    try:
        from claude_launcher.gates.landed_check import checkout_holding
    except Exception:  # noqa: BLE001 - no package, nothing to ask
        return None, "the claunch gates package is not importable"
    return checkout_holding(branch)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    # UTF-8, not the locale: git writes paths, subjects and diffs as UTF-8,
    # and on a Windows console the locale is cp949. Decoding with it killed
    # the reader thread on the first Korean byte and left stdout empty, with
    # the exit code still 0 (claunch-xuzcw, claunch-gds6-...-ja5ih).
    # Strict UTF-8, no ``errors="replace"`` (claunch-sw8kg): U+FFFD in a ref
    # or a path parses and then names something git never said. Output that
    # cannot be decoded comes back as a failed call (127, the code a missing
    # git gives) with the reason in stderr, so every caller's
    # ``returncode`` check reads it as "could not ask" -- never as an answer.
    argv = ["git", "-C", str(repo), *args]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              encoding="utf-8")
    except UnicodeDecodeError as exc:  # POSIX decodes in communicate()
        return subprocess.CompletedProcess(
            argv, 127, "", f"git output is not utf-8: {exc}")
    if proc.stdout is None or proc.stderr is None:  # Windows: reader died
        tail = (proc.stderr or "").strip().splitlines()[-1:] or [""]
        return subprocess.CompletedProcess(
            argv, 127, "",
            f"git output is not utf-8 (exit {proc.returncode}): {tail[0]}")
    return proc


def _on_first_parent(repo: Path, tip: str, target_tip: str) -> bool:
    """Whether ``tip`` is a commit on ``target_tip``'s own first-parent line.

    Only asked of a tip the target already contains. Walking the target's
    first parents down to the tip ends on a commit whose first parent *is*
    the tip exactly when the tip is on that line; a tip a --no-ff merge
    brought in is that merge's second parent, and the walk passes it by.
    """
    walk = _git(repo, "rev-list", "--first-parent", f"{tip}..{target_tip}")
    if walk.returncode != 0 or not walk.stdout.split():
        return False
    last = walk.stdout.split()[-1]
    first_parent = _git(repo, "rev-parse", f"{last}^1")
    return first_parent.returncode == 0 and first_parent.stdout.strip() == tip


def _target(repo: Path, branch: str) -> Tuple[str, str]:
    """The branch this one integrates into, and how we came to think so.

    A ``verify`` command is a static string in a workflow file, and the target
    is not static: a worker reporting to the leader integrates into master, a
    worker stacked under a middle worker integrates into its parent's branch.
    Git already has a name for "the branch mine is based on", so that is asked
    first -- ``git branch --set-upstream-to=<base>`` costs the worker one
    command and turns the base into a fact the machine can read instead of a
    sentence in a report.

    The rule (upstream, else ``master``) lives in
    :mod:`claude_launcher.gates.integration_target`, shared with
    ``claunch gate abandoned-pr`` so the two gates read one target on one
    branch state (claunch-05d2q).
    """
    return integration_target.integration_target(repo, branch)


def _fetch_target(repo: Path, target: str, *,
                  local_ok: bool = False) -> Tuple[Optional[str], str]:
    """Fetch the remote that ``target`` tracks, so the verdict is current.

    The PR variant of the worker (improv-worker-remote) points its upstream at
    ``<remote>/<base>``, and that ref moves only when something fetches it.
    This gate is also the ``awaits`` probe on the landing wait -- run on a
    clock, in an idle session -- so without a fetch it would report "ready"
    against a base that moved an hour ago. ``target`` may be ``@{upstream}``;
    git expands it, and the remote is the longest remote name that prefixes
    the expansion. Returns ``(remote, expanded)`` or ``(None, why)`` --
    ``landed_check.py`` spells the same helper for the same reason.

    ``local_ok`` (``--fetch-if-remote``) answers ``("", expanded)`` for a
    target that is not a remote-tracking branch instead of a refusal: there
    is nothing to fetch, and a local target is current without one. A fetch
    that fails is still a refusal.
    """
    full = _git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", target)
    name = full.stdout.strip() if full.returncode == 0 and full.stdout.strip() else target
    remotes = _git(repo, "remote")
    if remotes.returncode != 0:
        return None, f"git could not list remotes: {remotes.stderr.strip() or 'unknown error'}"
    names = sorted((r.strip() for r in remotes.stdout.splitlines() if r.strip()), key=len, reverse=True)
    for remote in names:
        if name.startswith(remote + "/"):
            proc = _git(repo, "fetch", "-q", remote)
            if proc.returncode != 0:
                return None, f"git fetch {remote} failed: {proc.stderr.strip() or 'unknown error'}"
            return remote, name
    if local_ok:
        return "", name
    return None, (
        f"{target!r} ({name}) is not a remote-tracking branch of this repository "
        f"(remotes: {', '.join(names) or 'none'}), so --fetch has nothing to fetch"
    )


def _same_branch(branch: str, target: str) -> bool:
    """Are these two names the same branch?

    ``master`` and ``origin/master`` are one branch under two names, and
    :func:`_target` hands back whichever one git records as the upstream. The
    first version of this check compared the two names for equality and so
    missed exactly the case it was written for: standing on ``master`` with
    the upstream set, the target came back ``origin/master``, the check did
    not fire, and the gate answered ``ready: aligned`` exit 0 about a branch
    it had never looked at.

    The suffix test is not a convenience about remotes. Asking "is X ready to
    merge into X" has no answer whichever spelling each side arrives in, and a
    branch tracking its own remote counterpart is that question too.
    The test is :func:`claude_launcher.gates.integration_target.same_branch`.
    """
    return integration_target.same_branch(branch, target)


def _count(repo: Path, rng: str) -> Optional[int]:
    proc = _git(repo, "rev-list", "--count", rng)
    if proc.returncode != 0:
        return None
    try:
        return int(proc.stdout.strip())
    except ValueError:
        return None


def _resolve(repo: Path, rev: str) -> Optional[str]:
    proc = _git(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _tree(repo: Path, rev: str) -> Optional[str]:
    proc = _git(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{tree}}")
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None


def _conflicts(repo: Path, branch: str, target: str) -> Tuple[Optional[bool], str]:
    """Does merging the two collide? (``None`` = could not ask.)

    ``git merge-tree --write-tree`` (2.38+) answers with its exit code: 0
    clean, 1 conflicted, above that an error. Older git has only the
    three-argument form, which prints conflict hunks and exits 0 either way,
    so there the answer is read out of the output. Both are supported because
    the mesh is not one machine.
    """
    modern = _git(repo, "merge-tree", "--write-tree", branch, target)
    if modern.returncode in (0, 1):
        return bool(modern.returncode), "merge-tree --write-tree"
    base = _git(repo, "merge-base", branch, target)
    if base.returncode != 0:
        return None, "no merge base"
    legacy = _git(repo, "merge-tree", base.stdout.strip(), branch, target)
    if legacy.returncode != 0:
        return None, "merge-tree failed"
    return ("<<<<<<<" in legacy.stdout), "merge-tree (legacy)"


def _preview_covers(repo: Path, ref: str, tip: str, target_tip: str) -> Optional[str]:
    """The preview merge at ``ref`` if it merges exactly this pair, else None.

    Parents are compared as a set of two: which side was merged into which
    does not change what tree was measured, and pinning the order would make
    the gate depend on how the worker happened to spell the merge.
    """
    head = _resolve(repo, ref)
    if head is None:
        return None
    proc = _git(repo, "rev-list", "--parents", "--max-count=1", head)
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    parents = proc.stdout.split()[1:]
    if len(parents) == 2 and set(parents) == {tip, target_tip}:
        return head
    return None


def _train_covers(repo: Path, tip: str, target_tip: str) -> Optional[str]:
    """A merge-train ref that measured exactly the tree this merge lands, if any.

    ``preview_land.py --train`` leaves ``refs/claunch/train/<base>/<n>``: a
    commit whose parents are the prefix below it and the candidate's tip and
    whose tree is the prefix. It counts as this candidate's preview when its
    second parent is ``tip``, its tree is the tree ``merge-tree`` writes for
    ``tip`` onto ``target_tip`` now, and its first parent has the target's
    tree. The first parent is compared by tree, not by hash: for prefix 1 it
    *is* the target, but for a later prefix the target is the leader's merge
    commit of the prefix below -- the measured tree under a hash of its own.
    """
    refs = _git(repo, "for-each-ref", "--format=%(objectname) %(refname)", f"{TRAIN_NS}/")
    if refs.returncode != 0 or not refs.stdout.strip():
        return None
    landing_tree = None
    target_tree = None
    for line in refs.stdout.splitlines():
        head, _, name = line.partition(" ")
        proc = _git(repo, "rev-list", "--parents", "--max-count=1", head)
        parents = proc.stdout.split()[1:] if proc.returncode == 0 else []
        if len(parents) != 2 or parents[1] != tip:
            continue
        if landing_tree is None:
            landing_tree, _ = _landing_tree(repo, tip, target_tip)
            target_tree = _tree(repo, target_tip)
            if landing_tree is None or target_tree is None:
                return None
        if _tree(repo, head) == landing_tree and _tree(repo, parents[0]) == target_tree:
            return name
    return None


def _patch_id(repo: Path, before: str, after: str) -> Optional[str]:
    """Return Git's stable patch id for a tree diff.

    ``patch-id --stable`` deliberately ignores hunk line numbers.  A candidate
    can edit a different part of a file whose line numbers moved in the
    target advance; hashing raw diff text would reject that additive case.

    The diff goes to ``patch-id`` as bytes. Decoding it first -- with the
    locale, as this did, or with a lossy UTF-8 -- either loses the text or
    folds two different byte strings into the same replacement character,
    and then two different diffs hash alike.
    """
    diff = subprocess.run(
        ["git", "-C", str(repo), "diff", "--no-ext-diff", "--binary", before, after],
        capture_output=True,
    )
    if diff.returncode:
        return None
    proc = subprocess.run(
        ["git", "patch-id", "--stable"], input=diff.stdout, capture_output=True
    )
    fields = proc.stdout.split()
    if proc.returncode or not fields:
        return None
    return fields[0].decode("ascii", "replace")


def _advanced_target_is_covered(
    repo: Path, ref: str, tip: str, target_tip: str
) -> Optional[str]:
    """Accept a target advance only when its diff is additive to a preview.

    The preview must merge this exact branch tip with its then-target.  A
    later target is acceptable when adding the branch to it changes the old
    preview by exactly the target's own intervening diff.  Both the changed
    paths and stable patch ids must agree; a preview that is absent or was
    built for another branch never grants this exception.
    """
    preview = _resolve(repo, ref)
    if preview is None:
        return None
    proc = _git(repo, "rev-list", "--parents", "--max-count=1", preview)
    parents = proc.stdout.split()[1:] if proc.returncode == 0 else []
    if len(parents) != 2 or tip not in parents:
        return None
    old_target = next(parent for parent in parents if parent != tip)
    if old_target == target_tip:
        return None
    preview_tree = _tree(repo, preview)
    old_target_tree = _tree(repo, old_target)
    target_tree = _tree(repo, target_tip)
    landing_tree, _ = _landing_tree(repo, tip, target_tip)
    if None in (preview_tree, old_target_tree, target_tree, landing_tree):
        return None
    paths_a = _git(repo, "diff", "--name-status", preview_tree, landing_tree)
    paths_b = _git(repo, "diff", "--name-status", old_target_tree, target_tree)
    if paths_a.returncode or paths_b.returncode or paths_a.stdout != paths_b.stdout:
        return None
    # Two ids that could not be computed are not two equal ids: an empty
    # diff and a failed read both come back None, and None == None passed
    # an advance nobody had compared (claunch-xuzcw).
    ours = _patch_id(repo, preview_tree, landing_tree)
    theirs = _patch_id(repo, old_target_tree, target_tree)
    if ours is None or theirs is None or ours != theirs:
        return None
    return preview


#: Paths whose change reaches tests that no import, name or guard table points
#: at: the environment every test runs in, and the helpers beside them. An
#: advance touching one of these is never judged disjoint from anything.
SUITE_WIDE = frozenset(
    {"pyproject.toml", "uv.lock", "setup.cfg", "setup.py", "pytest.ini", "tox.ini",
     ".python-version"}
)

#: The three answers of :func:`_disjoint_advance`. Only ``SKIP`` changes the
#: verdict; the other two keep the re-measurement and say why.
SKIP, OVERLAP, UNSURE = "skip", "overlap", "unsure"

#: The fourth answer (claunch-hu29j). The advance reaches the candidate only
#: through test modules it rewrote that the candidate's selection runs; no
#: source the selection reads, no import hop from one. The re-measurement is
#: still required, but only for those modules and the selected modules that
#: import them (:func:`_advance_verdict` returns them). Everything else the
#: selection runs read the same files when it was green.
NARROW = "narrow"


def _suite_wide(path: str) -> bool:
    p = Path(path)
    if path in SUITE_WIDE or p.name == "conftest.py":
        return True
    return p.parts[:1] == ("tests",) and p.suffix == ".py" and not p.name.startswith("test_")


def _load_changed_tests():
    """``tools/changed_tests.py``, by path, for its selection rules.

    Loaded on demand rather than at import: it is only asked by
    ``--allow-target-advance``, and a module that fails to load must turn
    into "could not tell" for that one question, not break the gate.
    """
    spec = importlib.util.spec_from_file_location(
        "changed_tests", GATE_ROOT / "tools" / "changed_tests.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _module_path(name: str) -> Path:
    """Where module ``name`` lives in this checkout, imported or not."""
    base = GATE_ROOT / "src" / Path(*name.split("."))
    package = base / "__init__.py"
    return package if package.exists() else base.with_suffix(".py")


def _rel(path: Path) -> Optional[str]:
    try:
        return path.resolve().relative_to(GATE_ROOT).as_posix()
    except ValueError:
        return None


def _static_imports(path: Path, seen: set) -> set:
    """This checkout's files ``path`` imports, followed by reading, not running.

    For a module whose import failed because a package from outside the
    repository is missing: running it is impossible, and leaving it at its
    own file would drop everything it pulls in (``cflow/checkout.py`` ->
    ``cflow/model.py``, ``cflow/state.py``; claunch-az237.10, BRIEF v3's 13
    against 17). Only ``claude_launcher`` imports are followed -- absolute and
    relative -- and a name that resolves to no file here is skipped.
    """
    import ast

    out: set = set()
    if path in seen or not path.exists():
        return out
    seen.add(path)
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError, ValueError):
        return out
    rel = _rel(path)
    package = ""
    if rel and rel.startswith("src/"):
        # ``a/b/__init__.py`` and ``a/b/c.py`` both sit in package ``a.b``.
        package = ".".join(Path(rel[len("src/"):]).with_suffix("").parts[:-1])
    def at_import(nodes):
        # What runs when the module is imported: the module body, and the
        # bodies of if/try/with/class at that level -- not function bodies,
        # whose imports run only when called (the same split as runtime).
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            yield node
            yield from at_import(ast.iter_child_nodes(node))

    names = []
    for node in at_import(tree.body):
        if isinstance(node, ast.Import):
            names += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                up = package.split(".") if package else []
                up = up[: len(up) - (node.level - 1)] if node.level > 1 else up
                base = ".".join([*up, base] if base else up)
            names.append(base)
            names += [f"{base}.{alias.name}" for alias in node.names]
    for name in names:
        if not (name == "claude_launcher" or name.startswith("claude_launcher.")):
            continue
        # Every package on the way in is imported too: its __init__ runs.
        parts = name.split(".")
        for i in range(1, len(parts) + 1):
            target = _module_path(".".join(parts[:i]))
            if target.exists():
                found = _rel(target)
                if found:
                    out.add(found)
                out |= _static_imports(target.resolve(), seen)
    return out


def _loaded_files() -> Tuple[set, List[Tuple[str, str]]]:
    """Files of this checkout that are imported now, and claunch modules from elsewhere.

    The second list is ``(module, file)`` for a ``claude_launcher`` module
    whose file is *not* in this checkout -- an installed copy. It is reported
    and left out of the comparison: its staleness is that copy's, not this
    branch's.
    """
    inside, outside = set(), []
    for name, module in list(sys.modules.items()):
        where = getattr(module, "__file__", None)
        if not where:
            continue
        rel = _rel(Path(where))
        if rel is not None:
            # The gate's code is under these two; anything else in the tree
            # (a ``.venv``, a scratch file) is not this branch's to compare.
            if rel.split("/", 1)[0] in GATE_DIRS:
                inside.add(rel)
        elif name == "claude_launcher" or name.startswith("claude_launcher."):
            outside.append((name, where))
    return inside, sorted(outside)


def gate_deps() -> List[Tuple[str, str, str]]:
    """The files of this checkout the verdict path reads, as ``(mark, role, path)``.

    The list is the gate's own: what it actually imported, read back out of
    ``sys.modules``, rather than a list someone keeps by hand -- a hand list
    goes stale the same way the gate does (claunch-az237.10, BRIEF v2). The
    late imports (:data:`LATE_IMPORTS`) and the test selector
    (``tools/changed_tests.py``, loaded by path) are loaded first so the set
    covers every branch of the verdict, not only the ones this run took.

    ``role`` is ``gate`` (decides the verdict) or ``selector`` (decides which
    tests the verdict is about: ``changed_tests.py`` and what only it pulls
    in). ``mark`` is one of:

    - ``""`` -- the file is here and imported;
    - ``unavailable`` -- the file is here and importing it failed. The path
      stays in the set, but what it would have imported is unknown, so the set
      is incomplete;
    - ``unavailable (no <package>)`` / ``unavailable (not loaded)`` -- the
      import failed on a package from outside this repository, or the
      selector did not load. The verdict path catches both and does not run
      the module, so its file and its import-time ``claude_launcher`` imports
      (read with :mod:`ast`, :func:`_static_imports`) are compared and the set
      is complete;
    - ``missing`` -- the path was computed and no file is there;
    - ``external`` -- a ``claude_launcher`` module imported from outside this
      checkout (``path`` is ``<module> (<file>)``); left out of the comparison.

    Never raises: a failure is a mark, and the caller decides what an
    incomplete set means.
    """
    out: List[Tuple[str, str, str]] = []
    trouble: List[Tuple[str, str, str]] = []
    static: set = set()
    for name in LATE_IMPORTS:
        try:
            importlib.import_module(name)
        except ModuleNotFoundError as exc:
            path = _module_path(name)
            missing_dep = exc.name or ""
            if path.exists() and not (
                missing_dep == "claude_launcher" or missing_dep.startswith("claude_launcher.")
            ):
                # A package from outside this repository is not installed
                # (a bare ``.venv``: ``uv run --no-sync`` never syncs). The
                # verdict path catches that import and falls back, so this run
                # does not execute the module: its file is compared, and the
                # set is complete for what this run reads.
                trouble.append((f"unavailable (no {missing_dep})", "gate", _rel(path) or str(path)))
                static |= _static_imports(path.resolve(), set())
            else:
                mark = "unavailable" if path.exists() else "missing"
                trouble.append((mark, "gate", _rel(path) or str(path)))
        except Exception:  # noqa: BLE001 - a failure is reported, not raised
            path = _module_path(name)
            mark = "unavailable" if path.exists() else "missing"
            trouble.append((mark, "gate", _rel(path) or str(path)))
    gate, outside = _loaded_files()
    # Loaded by path, so never in ``sys.modules``: named here instead.
    gate.add(_rel(Path(__file__)) or GATE_FILE)
    # The entry point never imports itself, so it is named here as well: a
    # change to how the gate is started moves the stale-gate set too.
    gate.add(ENTRY_POINT)
    gate.add(_rel(Path(sweep.__file__)) or "tools/sweep.py")
    gate |= static
    selector: set = set()
    selector_file = GATE_ROOT / "tools" / "changed_tests.py"
    try:
        module = _load_changed_tests()
        after, more = _loaded_files()
        selector = (after - gate) | {_rel(Path(module.__file__)) or "tools/changed_tests.py"}
        outside = sorted(set(outside) | set(more))
    except Exception:  # noqa: BLE001
        # The verdict path loads the selector on demand and, when it fails,
        # re-measures instead of asking it anything (``_advance_verdict``;
        # tests/test_merge_ready.py pins that answer as ``1``). This run does
        # not execute it, so its file and what it imports are compared and the
        # set stays complete -- the same reading as a missing outside package.
        if selector_file.exists():
            trouble.append(("unavailable (not loaded)", "selector",
                            _rel(selector_file) or str(selector_file)))
            selector = _static_imports(selector_file.resolve(), set()) - gate
        else:
            trouble.append(("missing", "selector", str(selector_file)))
    # A failed import is reported as failed even when an earlier import left
    # the module in ``sys.modules``: the mark is what decides completeness.
    marked = {path for _, _, path in trouble}
    for role, paths in (("gate", gate), ("selector", selector)):
        for path in sorted(paths - marked):
            mark = "" if (GATE_ROOT / path).exists() else "missing"
            out.append((mark, role, path))
    out.extend(trouble)
    out.extend(("external", "gate", f"{name} ({where})") for name, where in outside)
    return out


def _print_deps(deps: List[Tuple[str, str, str]]) -> int:
    """``--deps``: one line per file; ``2`` when the set is incomplete."""
    incomplete = False
    for mark, role, path in deps:
        if mark in INCOMPLETE:
            incomplete = True
        print(f"{role} {mark + ': ' if mark else ''}{path}")
    return CANNOT_TELL if incomplete else READY


def _stale_gate(
    repo: Path, tip: str, target_tip: str, deps: List[Tuple[str, str, str]]
) -> Tuple[Optional[List[Tuple[str, str]]], str]:
    """Gate files the target changed and this branch did not, or ``(None, why)``.

    ``moved`` is what the target changed since the fork point, ``mine`` what
    this branch changed: a file in ``moved - mine`` means the copy of the gate
    running here is older than the target's, and its verdict is about rules
    the target may no longer have. A diff straight against the target would
    count this branch's own edits to the gate too (claunch-az237.10, BRIEF v2).
    """
    base = _git(repo, "merge-base", tip, target_tip)
    if base.returncode != 0 or not base.stdout.strip():
        return None, f"git found no merge base of {tip[:12]} and {target_tip[:12]}"
    fork = base.stdout.strip()

    def changed(rev: str) -> Optional[set]:
        proc = _git(repo, "diff", "--no-renames", "--name-only", fork, rev)
        return None if proc.returncode else set(proc.stdout.split())

    moved, mine = changed(target_tip), changed(tip)
    if moved is None or mine is None:
        return None, f"git could not diff {fork[:12]} against the tips"
    roles = {path: role for mark, role, path in deps if mark != "external"}
    return sorted((roles[p], p) for p in (moved - mine) if p in roles), fork


def _code_paths(repo: Path, before: str, after: str) -> Optional[List[Tuple[str, List[str]]]]:
    """``(status letter, paths)`` per entry of ``before..after``, board removed."""
    proc = _git(repo, "diff", "--no-ext-diff", "--name-status", "-M", before, after)
    if proc.returncode:
        return None
    out = []
    for line in proc.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) < 2 or not fields[0]:
            return None
        paths = [p for p in fields[1:] if p.split("/", 1)[0] not in sweep.NON_CODE_ENTRIES]
        if paths:
            out.append((fields[0][0], paths))
    return out


def _extract(repo: Path, tree: str, dest: Path) -> bool:
    """Write ``tree``'s ``tests/test_*.py`` and ``src/**.py`` under ``dest``.

    Everything the selection rules read, and nothing else: the gate runs in
    whatever checkout the leader stands in, so the files of the tree being
    judged have to come from the object database, not the working tree.
    """
    archive = subprocess.run(
        ["git", "-C", str(repo), "archive", "--format=tar", tree, "--",
         ":(glob)tests/test_*.py", ":(glob)src/**/*.py"],
        capture_output=True,
    )
    if archive.returncode:
        return False
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(dest, filter="data")
    return (dest / "tests").is_dir()


def _tree_of(repo: Path, rev: str) -> Optional[str]:
    proc = _git(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{tree}}")
    return proc.stdout.strip() or None if proc.returncode == 0 else None


def human_verdict_note(receipt) -> Optional[str]:
    """The line a person's window verdict adds to the evidence, or None.

    ``receipt`` is a receipt dict or the path of one. A ``skip`` stands as a
    pass (claunch-az237.8); the line keeps it from reading as a measurement.
    """
    if isinstance(receipt, Path):
        try:
            receipt = json.loads(receipt.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    if not isinstance(receipt, dict) or not sweep.human_verdict(receipt):
        return None
    record = receipt[sweep.HUMAN_VERDICT]
    ran = "" if receipt.get("ran", True) else " (the tests did not run)"
    reason = f": {record['reason']}" if record.get("reason") else ""
    return (
        f"HUMAN VERDICT {record['verdict']} by {record.get('by') or 'a person'} "
        f"at {record.get('at') or '?'}{ran}{reason}"
    )


def tree_verdict_note(repo: Path, tree: Optional[str]) -> Optional[str]:
    """:func:`human_verdict_note` of the newest targeted receipt for ``tree``
    that carries a person's verdict, or None.

    A preview or train ref is a commit, with no room for the verdict; the
    receipt its measurement filed under the landing tree holds it. Best
    effort: any failure is None (the ref still stands as it did).
    """
    if not tree:
        return None
    try:
        directory = _load_changed_tests().receipts_dir(repo)
        best = None
        for path in directory.glob(f"{tree}-*.json"):
            receipt = json.loads(path.read_text(encoding="utf-8"))
            if receipt.get("tree") != tree or not sweep.human_verdict(receipt):
                continue
            if best is None or (receipt.get("finished_at") or "") > (best.get("finished_at") or ""):
                best = receipt
        return human_verdict_note(best) if best is not None else None
    except Exception:  # noqa: BLE001 - a note, never a reason to fail the gate
        return None


def budget_note(receipt) -> Optional[str]:
    """The line the targeted run's time budget adds to the evidence, or None.

    ``receipt`` is a receipt dict or the path of one. A run the budget cut off
    before any failure is not green and does not hold the landing back
    (``changed_tests.receipt_settles``, claunch-hnv43); modules the budget
    left out were not run. Either way the post-landing sweep judges them, and
    this line keeps that from reading as a full measurement.
    """
    if isinstance(receipt, Path):
        try:
            receipt = json.loads(receipt.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    try:
        return _load_changed_tests().budget_note(receipt)
    except Exception:  # noqa: BLE001 - a note, never a reason to fail the gate
        return None


def tree_budget_note(repo: Path, tree: Optional[str]) -> Optional[str]:
    """:func:`budget_note` of the newest targeted receipt for ``tree``, or None.

    A preview or train ref is a commit; the receipt its measurement filed
    under the landing tree says what the budget did to that measurement.
    """
    if not tree:
        return None
    try:
        best = _load_changed_tests().newest_receipt(repo, tree)
    except Exception:  # noqa: BLE001 - a note, never a reason to fail the gate
        return None
    return budget_note(best) if best is not None else None


def remote_note(receipt) -> Optional[str]:
    """Where a targeted run another machine or a pool worker ran, and how many
    of its failures were that platform's known ones, or None for a local run
    (claunch-i5bqz.9). ``receipt`` is a receipt dict or the path of one.

    The verdict stands on a different platform's measurement; this line says
    so beside the evidence it is part of.
    """
    if isinstance(receipt, Path):
        try:
            receipt = json.loads(receipt.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    try:
        where = _load_changed_tests().remote_note(receipt)
        if where is None:
            return None
        known = sweep.known_failures_note(receipt)
        return f"{where}; {known}" if known else where
    except Exception:  # noqa: BLE001 - a note, never a reason to fail the gate
        return None


def tree_remote_note(repo: Path, tree: Optional[str]) -> Optional[str]:
    """:func:`remote_note` of the newest targeted receipt for ``tree``, or None."""
    if not tree:
        return None
    try:
        best = _load_changed_tests().newest_receipt(repo, tree)
    except Exception:  # noqa: BLE001 - a note, never a reason to fail the gate
        return None
    return remote_note(best) if best is not None else None


def _candidate_receipt(ct, repo: Path, tree: str, needed: set) -> Optional[Path]:
    """A passing targeted receipt for ``tree`` that ran at least ``needed``.

    The worker's own measurement of its tip. Exact tree, nothing deselected,
    and a selection that covers what the rules select on the landing tree --
    a smaller run is not the measurement being carried over (claunch-p5n).
    """
    directory = ct.receipts_dir(repo)
    for path in sorted(directory.glob(f"{tree}-*.json")):
        try:
            receipt = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if receipt.get("tree") != tree or receipt.get("deselected"):
            continue
        if not needed <= set(receipt.get("selection") or ()):
            continue
        if ct.receipt_settles(receipt):
            return path
    return None


def _disjoint_advance(
    repo: Path, ref: str, tip: str, target_tip: str
) -> Tuple[str, List[str]]:
    """:func:`_advance_verdict` without the narrowed module list."""
    verdict, lines, _ = _advance_verdict(repo, ref, tip, target_tip)
    return verdict, lines


def narrow_modules(
    repo: Path, ref: Optional[str], tip: str, target_tip: str
) -> Optional[List[str]]:
    """The modules a re-measurement of ``tip`` on ``target_tip`` must run, or None.

    ``None`` means the advance check could not narrow the run (it would skip,
    overlap, or is unsure): the caller measures the whole selection, as before.
    """
    verdict, _, rerun = _advance_verdict(repo, ref or "", tip, target_tip)
    return rerun if verdict == NARROW else None


def _advance_verdict(
    repo: Path, ref: str, tip: str, target_tip: str
) -> Tuple[str, List[str], Optional[List[str]]]:
    """Does the target's advance reach nothing this candidate's tests read?

    The re-measurement this gate asks for re-runs the candidate's own
    selection on the landing tree. When the commits the target gained since
    that selection was measured change no path the candidate changed, no
    module the selection runs, and no file any of those modules reads by the
    rules ``changed_tests.py`` selects with (rules 1-3, plus one import hop),
    the run would read the same files it read when it was green, and the
    re-measurement is skipped.

    The measurement it stands on is one of two, both of exactly this tip: the
    preview at ``ref`` (merged onto an older target), or else the worker's
    own passing receipt for the tip's tree, measured on its merge base.

    Conservative by construction -- every answer that is not proved is
    ``UNSURE``, which keeps the re-measurement:

    * an advance that adds, deletes, renames or retypes a path. A test that
      lists a directory reads such a file by no name; that is the ``s130``
      case in this file's docstring, a new gate under ``tools/`` breaking a
      test that walked them all.
    * an advance touching :data:`SUITE_WIDE` paths or test helpers.
    * an advance path no rule maps to a test. Selecting nothing is the
      ``changed_tests.py`` lesson: an empty answer must be able to say "I
      could not tell" (``daemon/cflow_clock.py``, selected by nothing, read by
      ten modules).
    * an empty candidate selection: there is no measurement to carry over.

    A fourth answer, ``NARROW`` (claunch-hu29j), is an overlap whose only
    cause is the first rule below: the advance rewrote test modules the
    candidate's selection runs and touched nothing else the selection reads.
    The measurement still stands for every selected module except those test
    modules and the selected modules that import them, so only those need to
    run again. The third element is that module list (None for the others).

    Returns ``(SKIP | NARROW | OVERLAP | UNSURE, lines, modules)``; the lines
    are the evidence -- advance paths, candidate paths, the rule that decided
    -- and are printed either way.
    """
    preview = _resolve(repo, ref)
    parents: List[str] = []
    if preview is not None:
        proc = _git(repo, "rev-list", "--parents", "--max-count=1", preview)
        parents = proc.stdout.split()[1:] if proc.returncode == 0 else []
    if len(parents) == 2 and tip in parents:
        base = next(p for p in parents if p != tip)
        measured = _tree(repo, preview)
        anchor = f"preview {ref} ({preview[:12]}) on {base[:12]}"
    else:
        proc = _git(repo, "merge-base", tip, target_tip)
        base = proc.stdout.strip() if proc.returncode == 0 else ""
        measured = _tree(repo, tip)
        anchor = None
    if not base or measured is None:
        return UNSURE, ["advance check: cannot find what the candidate was measured on"], None
    landing, _ = _landing_tree(repo, tip, target_tip)
    return _advance_from(repo, base, measured, landing, target_tip, anchor, ref)


def train_advance(
    repo: Path, base: str, measured: str, landing: Optional[str], target_tip: str, anchor: str
) -> Tuple[str, List[str], Optional[List[str]]]:
    """:func:`_advance_verdict` for a merge train (claunch-ary2g.1.5).

    A train measured on ``base`` stands for the tree ``measured`` (its last
    prefix); ``landing`` is the same tips merged in the same order onto
    ``target_tip``. The question is the one a preview answers: does the
    target's advance ``base..target_tip`` reach nothing the train's selection
    reads? ``anchor`` names the train's measurement, so no receipt is looked
    up for it."""
    return _advance_from(repo, base, measured, landing, target_tip, anchor, "")


def _advance_from(
    repo: Path, base: str, measured: str, landing: Optional[str], target_tip: str,
    anchor: Optional[str], ref: str,
) -> Tuple[str, List[str], Optional[List[str]]]:
    """The advance rules on explicit trees: what was measured on ``base`` and
    what lands on ``target_tip``. :func:`_advance_verdict` documents them."""
    if _git(repo, "merge-base", "--is-ancestor", base, target_tip).returncode != 0:
        return UNSURE, [
            f"advance check: {base[:12]} is not an ancestor of the target "
            f"{target_tip[:12]}, so there is no advance to read"
        ], None
    advance = _code_paths(repo, base, target_tip)
    candidate = _code_paths(repo, base, measured)
    if advance is None or candidate is None or landing is None:
        return UNSURE, ["advance check: git could not list the two diffs"], None
    adv = sorted({p for _, paths in advance for p in paths})
    cand = sorted({p for _, paths in candidate for p in paths})
    lines = [
        f"advance {base[:12]}..{target_tip[:12]}: {len(adv)} code path(s): "
        f"{', '.join(adv) or '-'}",
        f"candidate: {len(cand)} code path(s): {', '.join(cand) or '-'}",
    ]

    def unsure(why: str) -> Tuple[str, List[str], Optional[List[str]]]:
        return UNSURE, lines + [f"advance check: unsure, re-measuring -- {why}"], None

    def overlap(why: str) -> Tuple[str, List[str], Optional[List[str]]]:
        return OVERLAP, lines + [f"advance check: overlap -- {why}"], None

    structural = sorted(p for status, paths in advance if status != "M" for p in paths)
    if structural:
        return unsure(
            f"the advance adds, deletes or renames {', '.join(structural)}; a "
            f"test that lists a directory reads such a path by no name"
        )
    wide = [p for p in adv if _suite_wide(p)]
    if wide:
        return unsure(f"{', '.join(wide)} reach(es) tests no rule names")
    shared = sorted(set(adv) & set(cand))
    if shared:
        return overlap(f"both sides change {', '.join(shared)}")

    try:
        ct = _load_changed_tests()
        tmp_parent = os.environ.get("CLAUNCH_SCRATCH") or None
        with tempfile.TemporaryDirectory(prefix="advance-", dir=tmp_parent) as tmp:
            root = Path(tmp)
            if not _extract(repo, landing, root):
                return unsure(f"could not read the landing tree {landing[:12]}")
            cand_sel = set(ct.select(root, cand))
            adv_map = {p: set(ct.map_one(root, p)) for p in adv}
            # The advance's test modules and the rest are asked apart: a
            # rewritten test module is read by itself and by what imports
            # it, while a source path is read by every module the rules map
            # it to (claunch-hu29j).
            adv_tests = [p for p in adv if _is_test_module(p)]
            adv_src = [p for p in adv if p not in adv_tests]
            src_sel = set().union(*(adv_map[p] for p in adv_src)) if adv_src else set()
            hop_src = (
                {name for name, _, _ in ct.reached_indirectly(root, adv_src, src_sel)}
                if adv_src else set()
            )
            hit_tests = set(adv_tests) & cand_sel
            # The hop starts from every advanced test module, selected or
            # not: a selected module that imports a rewritten helper module
            # outside the selection is read by the advance (review of
            # 719e729f8; the base ruled it overlap, never skip).
            tests_sel = set().union(*(adv_map[p] for p in adv_tests)) if adv_tests else set()
            hop_tests = (
                {name for name, _, _ in ct.reached_indirectly(root, adv_tests, tests_sel)}
                if adv_tests else set()
            )
    except Exception as exc:  # the rules are a bonus answer; never break the gate
        return unsure(f"the selection rules could not run ({exc})")
    lines.append(
        f"candidate selection on the landing tree {landing[:12]}: "
        f"{len(cand_sel)} module(s)"
    )
    if not cand_sel:
        return unsure("the candidate selects no test module, so there is no measurement to carry over")
    unmapped = sorted(p for p, picked in adv_map.items() if not picked)
    if unmapped:
        return unsure(f"no rule maps {', '.join(unmapped)} to a test, so who reads it is unknown")
    for label, names in (
        ("advanced paths are read by selected module(s)", src_sel & cand_sel),
        ("advanced paths are one import hop from selected module(s)", hop_src & cand_sel),
    ):
        if names:
            return overlap(f"{label}: {', '.join(sorted(names))}")
    rerun = sorted(hit_tests | (hop_tests & cand_sel))
    if anchor is None:
        receipt = _candidate_receipt(ct, repo, measured, cand_sel)
        if receipt is None:
            return unsure(
                f"no preview at {ref} and no passing receipt for the tip's tree "
                f"{measured[:12]} that ran these {len(cand_sel)} module(s)"
            )
        anchor = f"receipt {receipt.name} for the tip's tree, measured on {base[:12]}"
        judged = human_verdict_note(receipt)
        if judged:
            anchor += f" -- {judged}"
        spent = budget_note(receipt)
        if spent:
            anchor += f" -- {spent}"
        ran_on = remote_note(receipt)
        if ran_on:
            anchor += f" -- {ran_on}"
    lines.append(f"measured: {anchor}")
    if rerun:
        parts = []
        if hit_tests:
            parts.append(
                f"the candidate's selection includes advanced test module(s): "
                f"{', '.join(sorted(hit_tests))}"
            )
        hop_hit = sorted(hop_tests & cand_sel - hit_tests)
        if hop_hit:
            parts.append(
                f"selected module(s) import an advanced test module: {', '.join(hop_hit)}"
            )
        why = "; ".join(parts)
        if len(rerun) >= len(cand_sel):
            return overlap(why)
        return NARROW, lines + [
            f"advance check: overlap -- {why}",
            f"advance check: narrow -- only {len(rerun)} of {len(cand_sel)} selected "
            f"module(s) need the re-measurement; the other {len(cand_sel) - len(rerun)} "
            f"read nothing the advance changed",
            "narrow-modules: " + " ".join(rerun),
        ], rerun
    lines.append(
        f"rule: no advanced path is a candidate path, a selected module, read by "
        f"one ({len(src_sel)} module(s) read the advance), or one import hop "
        f"from one ({len(hop_src)})"
    )
    return SKIP, lines, None


def _is_test_module(path: str) -> bool:
    p = Path(path)
    return p.parts[:1] == ("tests",) and p.suffix == ".py" and p.name.startswith("test_")


def _landing_tree(repo: Path, tip: str, target_tip: str) -> Tuple[Optional[str], str]:
    """The tree the merge would write, when this git can compute it.

    Only called after the merge is known clean, so a nonzero exit here means
    the tool is missing (old git), not that the trees collide.
    """
    proc = _git(repo, "merge-tree", "--write-tree", tip, target_tip)
    if proc.returncode != 0:
        return None, "this git cannot compute the merge tree"
    lines = proc.stdout.strip().splitlines()
    if not lines:
        return None, "merge-tree --write-tree returned no tree"
    return lines[0].strip(), "merge-tree --write-tree"


def _landing_measured(repo: Path, tip: str, target_tip: str):
    """A passing targeted receipt for exactly the tree this merge lands, if filed.

    The measurement a preview ref stands for, filed before the commit
    (claunch-ary2g.2): ``preview_land.py --worktree`` merges the worker's
    uncommitted working tree onto the target and runs ``changed_tests.py``
    there, so when the commit holds exactly that snapshot the receipt's tree
    is the tree ``merge-tree --write-tree`` computes now. It answers only when
    every part of what the preview would have run is the same:

    * ``tree`` is the landing tree (exact hash, not the code tree);
    * the run's merge base (``reuse.base_commit``) is the target's tip, so the
      selection was derived from, and failures compared against, the commit
      this lands on;
    * nothing was deselected;
    * its selection covers what the rules select for the candidate's paths on
      the landing tree (:func:`_candidate_receipt`, claunch-p5n);
    * it passes, or the time budget cut it off before any failure
      (``changed_tests.receipt_settles``, claunch-hnv43; :func:`budget_note`
      says so on the ready line).

    Like the preview ref it goes stale by itself: the target moving writes a
    different landing tree and a different base, and nothing matches.
    Returns ``((tree, path), "")`` on a hit, ``(None, why)`` otherwise.
    """
    tree, how = _landing_tree(repo, tip, target_tip)
    if tree is None:
        return None, f"landing receipt lookup not run: {how}"
    try:
        ct = _load_changed_tests()
        candidate = _code_paths(repo, target_tip, tree)
        if candidate is None:
            return None, "landing receipt lookup not run: git could not list the candidate's paths"
        cand = sorted({p for _, paths in candidate for p in paths})
        tmp_parent = os.environ.get("CLAUNCH_SCRATCH") or None
        with tempfile.TemporaryDirectory(prefix="landing-", dir=tmp_parent) as tmp:
            root = Path(tmp)
            if not _extract(repo, tree, root):
                return None, f"landing receipt lookup not run: could not read the landing tree {tree[:12]}"
            needed = set(ct.select(root, cand))
        if not needed:
            return None, f"no targeted receipt stands for the landing tree {tree[:12]}: the candidate selects no module"
        directory = ct.receipts_dir(repo)
        for path in sorted(directory.glob(f"{tree}-*.json")):
            try:
                receipt = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            reuse = receipt.get(ct.REUSE_FIELD)
            base = reuse.get("base_commit") if isinstance(reuse, dict) else None
            if receipt.get("tree") != tree or receipt.get("deselected") or base != target_tip:
                continue
            if not needed <= set(receipt.get("selection") or ()):
                continue
            if ct.receipt_settles(receipt):
                return (tree, path), ""
    except Exception as exc:  # a bonus answer; a broken lookup must not break the gate
        return None, f"landing receipt lookup failed ({exc})"
    return None, (
        f"and no passing targeted receipt for the landing tree {tree[:12]} "
        f"measured on {target_tip[:12]}"
    )


def _identity_present(repo: Path) -> bool:
    """Whether git can name an author here -- the exact question the write asks.

    ``git var GIT_AUTHOR_IDENT`` is git's own check, so a failed name write can
    be attributed to a missing identity rather than guessed at from the error
    text. Only that cause raises the verdict (:func:`_record_landing_preview`);
    every other reason a ref could not be left keeps ``0``, the contract the
    other gates read (claunch-hq7aw review: the visibility is scoped to the
    identity, not to the write).
    """
    return _git(repo, "var", "GIT_AUTHOR_IDENT").returncode == 0


def _record_landing_preview(
    repo: Path, ref: str, tree: str, tip: str, target_tip: str
) -> Tuple[str, bool]:
    """Leave the preview ref a landing-tree receipt stands for (claunch-ary2g.2).

    Writes ``commit-tree <tree> -p <target_tip> -p <tip>`` at ``ref`` -- the
    parents in the order ``preview_land.py`` gives them -- so the leader's
    target-advance checks find the baseline a preview would have left. Keeps
    an existing ref built for this tip on a newer target (one whose other
    parent descends from ``target_tip``).

    Returns ``(line to print, whether the ref is now there)``. The write is
    still never allowed to raise -- a verdict already reached must not die
    on it -- and every other failure keeps the caller's ``ready`` exactly as
    it was. The one case that does not is a missing git identity: until
    claunch-hq7aw that returned the same-shaped line as a kept ref while the
    caller answered ``ready``, so the leader's advance check looked for a
    baseline the worker believed it had left. The caller asks
    :func:`_identity_present` and turns that cause into ``CANNOT_TELL``.
    """
    try:
        existing = _resolve(repo, ref)
        if existing is not None:
            proc = _git(repo, "rev-list", "--parents", "--max-count=1", existing)
            parents = proc.stdout.split()[1:] if proc.returncode == 0 else []
            if len(parents) == 2 and tip in parents:
                other = next(p for p in parents if p != tip)
                if other != target_tip and _git(
                    repo, "merge-base", "--is-ancestor", target_tip, other
                ).returncode == 0:
                    return (f"  preview ref {ref} kept: it merges this tip with a newer "
                            f"target {other[:12]}"), True
        made = _git(repo, "commit-tree", tree, "-p", target_tip, "-p", tip,
                    "-m", f"preview of {tip[:12]} on {target_tip[:12]} (landing receipt)")
        if made.returncode != 0 or not made.stdout.strip():
            return (f"  preview ref {ref} not written: commit-tree: "
                    f"{made.stderr.strip()}"), False
        commit = made.stdout.strip()
        updated = _git(repo, "update-ref", ref, commit)
        if updated.returncode != 0:
            return (f"  preview ref {ref} not written: update-ref: "
                    f"{updated.stderr.strip()}"), False
        return (f"  preview ref {ref} -> {commit[:12]} (the landing tree, for the "
                f"advance check)"), True
    except Exception as exc:  # a verdict already reached must not die on this write
        return f"  preview ref {ref} not written: {exc}", False


def _swept_green(repo: Path, tip: str, target_tip: str):
    """A green full-suite receipt for the tree this merge lands, if filed.

    The re-measurement this gate demands is already answered when the exact
    tree that lands was swept green -- the preview sweep answering for the
    merge that lands the same candidates is the case
    ``sweep.find_receipt_by_tree`` was written for, and the targeted selection
    is a subset of that suite (board ``claunch-ol3b``: wide answers narrow;
    the reverse stays refused, and this only reads the suite side).

    Returns ``(tree, matched, path, receipt)`` on a hit -- ``matched`` is
    ``"tree"`` or ``"code"``, the same two rungs ``sweep.py check`` climbs,
    in the same order -- and ``None`` otherwise, with the second return
    saying what was looked for, so the re-measure verdict carries its
    denominator (board ``claunch-peyn``: an empty answer says how much it
    could not find, and a check that did not run says it did not run).
    """
    tree, how = _landing_tree(repo, tip, target_tip)
    if tree is None:
        return None, f"receipt lookup not run: {how}"
    try:
        found = sweep.find_receipt_by_tree(repo, tree)
        matched = "tree"
        code = None
        if found is None:
            code = sweep.code_tree(repo, tree)
            found = sweep.find_receipt_by_code_tree(repo, code)
            matched = "code"
    except Exception as exc:
        # This path is a bonus answer to a question the old verdict already
        # asks correctly; a broken lookup must not break the gate.
        return None, f"receipt lookup failed ({exc}) -- asking for the re-measurement instead"
    if found is None:
        return None, (
            f"and no green sweep receipt for the landing tree {tree[:12]} "
            f"(or its code tree {(code or '?')[:12]})"
        )
    path, receipt = found
    return (tree, matched, path, receipt), ""


def _worktrees(repo: Path) -> Optional[List[Tuple[Path, Optional[str], str]]]:
    """Every checkout of this repository: ``(path, branch, HEAD)``.

    ``branch`` is ``None`` for a detached worktree, and that is not a gap to
    paper over: a detached checkout holds no branch, so no named target can be
    found in it and it can never be the tree a named merge runs in.
    """
    proc = _git(repo, "worktree", "list", "--porcelain")
    if proc.returncode != 0:
        return None
    found: List[Tuple[Path, Optional[str], str]] = []
    path: Optional[str] = None
    head = ""
    branch: Optional[str] = None

    def flush() -> None:
        if path is not None:
            found.append((Path(path), branch, head))

    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            flush()
            path, head, branch = line[len("worktree ") :].strip(), "", None
        elif line.startswith("HEAD "):
            head = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            ref = line[len("branch ") :].strip()
            branch = ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ref
    flush()
    return found


#: Index-column codes in ``git status --porcelain`` that mean "this path is
#: not what ``HEAD`` says it is". Everything else in that column is ``' '``
#: (index matches HEAD), ``'?'`` (untracked) or ``'!'`` (ignored). ``U`` is in
#: here too: an unmerged entry is an index git will not begin a merge on
#: either, it just refuses with a different sentence.
STAGED_CODES = "MADRCTU"


def _dirty(checkout: Path) -> Tuple[Optional[set], Optional[set], int]:
    """Paths this checkout is not clean on, which of them are staged, and how
    many entries went unread.

    ``-z`` rather than plain ``--porcelain``: porcelain v1 quotes and escapes
    any path it cannot print raw, so the plain form hands back a spelling that
    does not match what ``git diff --name-only`` returns for the same file --
    an intersection computed across the two would silently miss it.

    **The staged set is separate because git treats it differently.** The
    first set answers a per-path question -- is this file, the one the merge
    writes, dirty. The index does not work that way: a ``--no-ff`` merge
    requires the *whole* index to match ``HEAD`` before it will start, so a
    staged entry blocks whatever path it is on. Measured on git 2.48.1 in a
    scratch repository, one file the merge never writes:

    * modified in the working tree only -> the merge runs
    * the same modification staged -> ``error: Your local changes to the
      following files would be overwritten by merge``, exit 2, naming that
      file
    * staged and then the working tree put back to ``HEAD`` (status ``MM``
      turned to ``M``+clean content) -> still refused; git compares the
      index, not the content, which is the same reason
      :func:`_merge_updates` compares path sets

    The exception, and it does not apply here: a *fast-forward* merge checks
    only the paths it updates, so the staged unrelated file goes through. This
    repository lands with ``--no-ff`` every time (``improv-leader`` and the
    ``stack`` sub run both require it), so the strict rule is the one that holds.

    The last number is the board's output convention (``claunch-peyn``, rule
    4): a gate says how much it could not read. An unparsed status entry is a
    file this check is blind to, and dropping it quietly is how a check ends
    up green about a tree it did not finish reading.
    """
    proc = _git(checkout, "status", "--porcelain", "-z")
    if proc.returncode != 0:
        return None, None, 0
    fields = proc.stdout.split("\0")
    paths: set = set()
    staged: set = set()
    unread = 0
    i = 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if not entry:
            continue
        if len(entry) < 4 or entry[2] != " ":
            unread += 1
            continue
        path = entry[3:]
        paths.add(path)
        if entry[0] in STAGED_CODES:
            staged.add(path)
        if entry[0] in "RC" or entry[1] in "RC":
            # A rename or copy carries its source as the next NUL-separated
            # field. Both ends matter: the merge can be blocked by either.
            if i < len(fields) and fields[i]:
                paths.add(fields[i])
                if entry[0] in STAGED_CODES:
                    # A staged rename holds both ends in the index -- the old
                    # name deleted, the new one added -- so both refuse.
                    staged.add(fields[i])
                i += 1
            else:
                unread += 1
    return paths, staged, unread


def _merge_updates(repo: Path, base: str, tip: str) -> Tuple[Optional[set], str]:
    """Paths that differ between ``base`` and the tree that merges ``tip`` in.

    This is the set git actually checks before it will begin a merge, and it
    is **not** "the files the branch changed". What stops a merge is a path
    whose content the merge would write, which is a property of the *result*
    tree measured against the tree the checkout is sitting on.

    Measured here on git 2.48.1, three cases:

    * the merge updates ``a.py`` and ``a.py`` is locally modified -> refused,
      ``error: Your local changes to the following files would be overwritten
      by merge``
    * an untouched ``b.py`` is locally modified -> the merge runs
    * ``a.py`` is locally modified to byte-for-byte what the merge would
      write -> still refused; git compares the index, not the content

    The third case is why this compares path sets and never contents: there
    is no local edit to a written path that git lets through, so reading the
    files could only produce a false green.

    Old git without ``merge-tree --write-tree`` falls back to the fork-point
    diff, which is the branch-side path set -- close, and not the same
    measurement. The caller prints which of the two answered.
    """
    merged = _git(repo, "merge-tree", "--write-tree", base, tip)
    if merged.returncode == 0:
        lines = merged.stdout.strip().splitlines()
        tree = lines[0].strip() if lines else ""
        if not tree:
            return None, "merge-tree --write-tree returned no tree"
        diff = _git(repo, "diff", "--name-only", "-z", base, tree)
        if diff.returncode != 0:
            return None, "git could not diff the merge result"
        return {p for p in diff.stdout.split("\0") if p}, "merge-tree --write-tree"
    if merged.returncode == 1:
        return None, "merge-tree --write-tree reports the merge conflicts"
    fork = _git(repo, "merge-base", base, tip)
    if fork.returncode != 0 or not fork.stdout.strip():
        return None, "no merge base"
    diff = _git(repo, "diff", "--name-only", "-z", fork.stdout.strip(), tip)
    if diff.returncode != 0:
        return None, "git could not diff the fork point"
    return (
        {p for p in diff.stdout.split("\0") if p},
        "fork-point diff (git too old for merge-tree --write-tree)",
    )


def _checkout_check(
    repo: Path,
    checkout: str,
    branch: str,
    target: str,
    tip: str,
) -> Tuple[int, List[str], List[str]]:
    """Would the tree the merge runs in refuse to start it?

    Returns the verdict and the lines that justify it, rather than printing:
    the same measurement is reported two ways -- as the gate's own answer when
    the branch side is ready, and as a note beside a verdict it does not get
    to change when it is not.
    """
    out: List[str] = []
    err: List[str] = []

    if checkout == DERIVE_FROM_TARGET:
        trees = _worktrees(repo)
        if trees is None:
            err.append(
                f"cannot tell: git could not list the checkouts of {repo}, so "
                f"there is no way to find where {target} lives -- name the "
                f"tree with --checkout <path>"
            )
            return CANNOT_TELL, out, err
        holding = [t for t in trees if t[1] and _same_branch(t[1], target)]
        if not holding:
            # No checkout holds the target, so this gate has not found the
            # tree the merge will run in. The first version of this answered
            # READY with "no working tree can refuse this merge", and that
            # sentence claims more than was measured: a tree that does not
            # hold the target *now* can be switched onto it later and still
            # refuse. Rule 3 of ``claunch-peyn`` settles it -- a check that
            # did not run does not count towards a green.
            #
            # One case is a real pass rather than a shrug, and it is worth
            # separating because it is common: if the merge writes no files
            # at all (an already-landed branch, a branch with nothing on it),
            # then no tree anywhere can refuse it and the missing checkout
            # costs nothing.
            target_tip = _resolve(repo, target)
            if target_tip is None:
                err.append(
                    f"cannot tell: none of {len(trees)} worktree(s) has "
                    f"{target} checked out, and {target} does not resolve to "
                    f"a commit either"
                )
                return CANNOT_TELL, out, err
            updates, how = _merge_updates(repo, target_tip, tip)
            if updates is not None and not updates:
                # Measured: with the branch already an ancestor, git answers
                # "Already up to date." and exits 0 without reading the index
                # at all, so even a staged entry does not make a tree refuse
                # this one. Said as "this merge does not run" rather than "no
                # tree can refuse it", because the second sentence is the one
                # that stops being true the moment the merge is a real merge.
                out.append(
                    f"checkout: this merge writes 0 files, so it does not run "
                    f"in any working tree -- and none of {len(trees)} "
                    f"worktree(s) has {target} checked out [{how}]"
                )
                return READY, out, err
            writes = "an unknown number of" if updates is None else str(len(updates))
            err.append(
                f"cannot tell: none of {len(trees)} worktree(s) has {target} "
                f"checked out, so there is no tree to measure the {writes} "
                f"file(s) this merge writes against. Name the tree the merge "
                f"will run in with --checkout <path>, or check {target} out "
                f"first [{how}]"
            )
            return CANNOT_TELL, out, err
        where = holding[0][0]
    else:
        where = Path(checkout)

    head = _git(where, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    if head.returncode != 0 or not head.stdout.strip():
        err.append(
            f"cannot tell: --checkout {where} is not a git checkout with a "
            f"commit on HEAD. It wants the working tree the merge will run "
            f"in; pass --checkout with no value (or {DERIVE_FROM_TARGET!r}) "
            f"to find that tree from {target} instead"
        )
        return CANNOT_TELL, out, err
    head_sha = head.stdout.strip()
    on = _head_name(where) or "detached"

    updates, how = _merge_updates(repo, head_sha, tip)
    if updates is None:
        err.append(
            f"cannot tell: could not work out which files the merge writes in "
            f"{where} ({how})"
        )
        return CANNOT_TELL, out, err
    dirty, staged, unread = _dirty(where)
    if dirty is None:
        err.append(f"cannot tell: git status failed in {where}")
        return CANNOT_TELL, out, err

    stamp = (
        f"{where} (on {on}, {head_sha[:12]}) -- {len(updates)} file(s) the "
        f"merge writes, {len(dirty)} dirty entry(ies) in that tree "
        f"({len(staged)} staged) [{how}]"
    )
    if not _same_branch(on, target):
        # Answered anyway, because the intersection below IS the true answer
        # for that tree -- but said out loud, so this verdict cannot later be
        # quoted as an answer about the target.
        stamp += f"; note: that tree is on {on}, not the target {target}"

    # Two blockers with the same remedy and different reasons, kept apart in
    # the report. ``blocked`` is a per-path fact -- this file is dirty AND the
    # merge writes it. ``elsewhere`` is not per-path at all: those entries are
    # in the index, and the index has to match HEAD everywhere before a
    # ``--no-ff`` merge will start, so they refuse regardless of what the
    # merge touches. Folding them into one list would tell the reader that a
    # file the merge never writes is one the merge writes -- and that is the
    # first thing they would go and check.
    blocked = sorted(updates & dirty)
    elsewhere = sorted(staged - updates)
    if blocked or elsewhere:
        if blocked:
            out.append(f"dirty checkout: {len(blocked)} of {len(updates)} -- {stamp}")
            for path in blocked[:BLOCKED_LISTED]:
                out.append(f"    {path}")
            if len(blocked) > BLOCKED_LISTED:
                out.append(
                    f"    ... and {len(blocked) - BLOCKED_LISTED} more, not listed"
                )
        else:
            out.append(f"dirty checkout: 0 of {len(updates)} -- {stamp}")
        if elsewhere:
            out.append(
                f"  and {len(elsewhere)} staged entry(ies) the merge does not "
                f"write, which refuse it all the same -- a --no-ff merge "
                f"needs the whole index to match HEAD:"
            )
            for path in elsewhere[:BLOCKED_LISTED]:
                out.append(f"    {path} (staged)")
            if len(elsewhere) > BLOCKED_LISTED:
                out.append(
                    f"    ... and {len(elsewhere) - BLOCKED_LISTED} more, "
                    f"not listed"
                )
        out.append(
            f"  git merge {branch} is refused there before it starts: "
            f'"Your local changes to the following files would be '
            f'overwritten by merge"'
        )
        out.append(
            "  a rebase does not fix this and neither does a re-measurement "
            "-- either that tree gets clean, or the merge runs somewhere that "
            "is"
        )
        return DIRTY_CHECKOUT, out, err

    if unread:
        # Rule 3 of claunch-peyn: what was not read does not count as green.
        # An unparsed status entry could be the one file that blocks.
        err.append(
            f"cannot tell: {unread} status entry(ies) in {where} did not "
            f"parse, so 0 blocked files is not an answer -- {stamp}"
        )
        return CANNOT_TELL, out, err

    out.append(f"checkout: 0 of {len(updates)} blocked -- {stamp}")
    return READY, out, err


def browser_line(repo: Path, tip: str, target: str) -> Optional[str]:
    """The ``browser:`` line of a verdict, when this branch touches the harnesses.

    No landing run executes the browser harnesses (claunch-ry8in), and since
    claunch-rq1x6 no landing gate waits for them either: the delayed sweep
    runs ``tools/browser_job.py --post-landing`` on the landed tip, each
    harness once, and a harness that passed on the previous landed tip and
    fails now is reported to the leader as a fix issue. This gate reads no
    receipt; it asks :func:`test_tiers.promotes_tail` of
    ``merge-base(target, tip)..tip`` and prints the answer beside its verdict,
    so a reviewer reading a green sees that it does not cover the harnesses.
    The line never changes the exit code.

    ``None`` when the change does not reach the harnesses. When the diff
    cannot be read the line says it could not tell rather than staying silent.
    """
    fork = _git(repo, "merge-base", target, tip)
    if fork.returncode != 0 or not fork.stdout.strip():
        return "browser: cannot tell whether this branch touches the harnesses (no merge-base)"
    names = _git(repo, "diff", "--no-ext-diff", "--name-only", fork.stdout.strip(), tip)
    if names.returncode != 0:
        return "browser: cannot tell whether this branch touches the harnesses (git diff failed)"
    if not test_tiers.promotes_tail(names.stdout.splitlines()):
        return None
    return (
        f"browser: not run here: {test_tiers.BROWSER_NOT_RUN_REASON} "
        f"-- this branch touches {', '.join(test_tiers.HARNESS_PATHS)}; "
        f"the delayed sweep runs {test_tiers.BROWSER_JOB} --post-landing on the "
        f"landed tip (claunch-rq1x6)"
    )


def _print_browser_line(repo: Path, tip: str, target: str) -> None:
    line = browser_line(repo, tip, target)
    if line is not None:
        print(f"  {line}")


def _judged_base_line(target_tip: str) -> str:
    """The machine-readable base this verdict was judged against.

    One line, one sha: the target commit the answer above looked at. It is a
    commit, not a tree. ``claunch-merge-ready-sha-not-tree-aiot`` is where a
    tree comparison would change the freshness rule; if that rule changes, this
    line's meaning moves with it. ``preview_land.py --expect-base`` reads it.
    """
    return f"judged-base: {target_tip}"


def _ready(
    repo: Path,
    checkout: Optional[str],
    branch: str,
    target: str,
    tip: str,
    head: Optional[List[str]] = None,
    judged_base: Optional[str] = None,
) -> int:
    """``READY``, unless the tree the merge lands in would refuse to start it.

    The gap this closes was measured in two consecutive rounds, both times
    found by a human after the gate had already answered ``0``: the branch was
    ready, the checkout holding the target had another session's uncommitted
    work in files the merge writes, and ``git merge`` refused before it began.
    The gate had never looked at a working tree -- it asked only about the
    relationship between two commits, and that relationship was genuinely
    fine. Board ``claunch-merge-ready-dirty-checkout-7w7g``.

    **Off unless ``--checkout`` is given**, and the default is the design
    rather than caution. This same script is the *worker's* alignment gate,
    run from the worker's own worktree, and a worker's worktree is dirty
    because it is working. On by default it would answer ``4`` for every
    worker doing its job and wall off the step it exists to open. Only the
    side about to run the merge knows where the merge runs, so only that side
    asks.

    **This answer perishes in a way the others do not.** Every other verdict
    here is a function of commits, so quoting one later is quoting something
    that either still holds or is visibly stale from the hashes. This one is
    a function of live working trees -- who is standing where, and what they
    have not committed yet. Measured: the same code and the same two commits
    answered ``4``, then ``0``, because a worktree was removed in between.
    So a ``checkout:`` line is only true of the moment it was printed, and
    citing one as evidence means citing its timestamp with it.

    ``head`` is the ready verdict the caller reached; the ``browser:`` line
    (:func:`browser_line`) follows it when the change touches the harnesses.
    It never changes the answer (claunch-rq1x6).
    """
    for line in head or []:
        print(line)
    if judged_base:
        print(_judged_base_line(judged_base))
    _print_browser_line(repo, tip, target)
    if checkout is None:
        return READY
    code, out, err = _checkout_check(repo, checkout, branch, target, tip)
    for line in out:
        print(f"  {line}")
    for line in err:
        print(line, file=sys.stderr)
    return code


def _checkout_note(
    repo: Path,
    checkout: Optional[str],
    branch: str,
    target: str,
    tip: str,
) -> None:
    """Report the tree check beside a verdict it does not get to change.

    A conflict (``3``) and a moved baseline (``1``) have to be dealt with
    whatever the tree looks like, so they keep the exit code. The dirty tree
    is a different problem with a different owner -- the session whose
    uncommitted work is in the way -- and clearing it needs a human, so it is
    the slowest thing in the loop. Both times this gap bit, what it cost was
    the delay between the gate answering and somebody happening to run ``git
    status``; holding the finding back until the branch side is ready would
    rebuild exactly that delay one step further along.

    Silence would be the other error. A ``--checkout`` run that printed
    nothing about any tree reads as a tree that was looked at and found
    clean, which is rule 3 of ``claunch-peyn`` -- so this prints on every
    path, including the ones where it found nothing.

    All of it goes to **stdout**, including the lines saying the tree could
    not be read, and that is rule 7 of the same document: a warning written
    only to stderr is not a record, because the thing reading a gate does not
    read stderr. Here it would be worse than not recorded -- the header
    below is on stdout, so a reader who gets the header and nothing under it
    sees a tree that was examined and found clean. The gate's own verdict
    keeps stderr, because there the exit code is what distinguishes it.
    """
    if checkout is None:
        return
    code, out, err = _checkout_check(repo, checkout, branch, target, tip)
    print("  also, the working tree this merge would run in:")
    for line in out + err:
        print(f"    {line}")
    if code == DIRTY_CHECKOUT:
        print(
            "    that is a second, independent problem -- this branch cannot "
            "clear it, and the verdict above stays the exit code"
        )


def _narrow_recipe(branch: str, target: str, modules: List[str]) -> str:
    """The cheaper re-measurement an overlap on advanced test modules allows."""
    return (
        "  the advance overlaps only through rewritten test modules, so the "
        "re-measurement may run just these (claunch-hu29j):\n"
        f"    uv run --no-sync python tools/preview_land.py --branch {branch} "
        f"--base {target} --only {','.join(modules)}\n"
        "  several candidates at once: repeat --branch; one measurement covers "
        "the bundle and each candidate keeps its own preview ref"
    )


def _recipe(branch: str, target: str, ref: str) -> str:
    """The cheaper remedy, spelled out where the verdict is read.

    One command (``tools/preview_land.py``): it merges in a scratch worktree,
    measures that tree with ``--repo`` and a ``uv sync`` of its own (the details
    claunch-873ys and claunch-7sj are about), leaves ``ref`` on a green run and
    removes the worktree. A person may defer the measurement from the header
    bar: its runner then finishes all of that (claunch-az237.8.4).
    """
    return (
        "  re-measure on the merge that will actually happen (the branch does "
        "not move):\n"
        f"    uv run --no-sync python tools/preview_land.py --branch {branch} "
        f"--base {target}\n"
        f"    (it leaves {ref} on a green run and removes its scratch worktree; "
        "report the numbers it prints)\n"
        f"  or rebase: git rebase {target}"
    )


def main(argv: Optional[List[str]] = None) -> int:
    """``_answer``'s verdict, with its own number repeated as the last line.

    The exit code is the contract and stays it; this line is a second copy for
    the readers a pipe hands the wrong ``$?`` to (the module docstring's
    paragraph on ``exit:`` says which and why). A caller that reads the return
    value is unaffected -- the print is a side effect of ``main`` only, so
    every test that already asserted the code and the output keeps both.

    The ``--help`` and usage-error paths exit through argparse's ``SystemExit``
    rather than returning, and they get the line too: a reader that pipes the
    gate's output must find a number on every path, or it learns to treat the
    absence as a verdict.
    """
    try:
        code = _answer(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
        print(f"exit: {code}")
        raise
    print(f"exit: {code}")
    return code


def _answer(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Is this branch ready to be merged, or does it need a rebase "
            "(conflict) or a re-measurement (moved baseline) first?"
        )
    )
    parser.add_argument(
        "--repo",
        default=None,
        help=(
            "repository to ask about. Omitted: the working tree the command "
            "was run in when --branch is HEAD (that is what HEAD names), else "
            "this session's own checkout as the daemon records it, falling "
            "back to the working directory"
        ),
    )
    parser.add_argument(
        "--branch", default="HEAD", help="the branch asking to land (default: HEAD)"
    )
    parser.add_argument(
        "--target",
        default=None,
        help=(
            "the branch it integrates into. Default: this branch's git "
            f"upstream if one is set, else {DEFAULT_TARGET!r}. A worker "
            "stacked under a middle worker must name its parent's branch "
            "(or set it as the upstream), not master."
        ),
    )
    parser.add_argument(
        "--preview-ref",
        default=None,
        help=(
            f"where a preview merge is left for this gate to find (default: "
            f"{PREVIEW_NS}/<branch>). A merge commit whose two parents are "
            f"this tip and the target's tip answers the moved baseline."
        ),
    )
    parser.add_argument(
        "--allow-target-advance",
        action="store_true",
        help=(
            "accept a moved target when --preview-ref is a preview of this "
            "tip and the new landing has the same paths and stable patch id "
            "as the target's intervening diff; or when the target's advance "
            "since this tip was measured (that preview, or the tip's own "
            "passing changed_tests receipt) only modifies paths that no "
            "candidate path, selected test module, or module they read is "
            "-- anything the rules cannot judge keeps the re-measurement"
        ),
    )
    parser.add_argument(
        "--checkout",
        nargs="?",
        const=DERIVE_FROM_TARGET,
        default=None,
        metavar="PATH",
        help=(
            "also ask whether the merge could start in the working tree it "
            "will run in. Give a path, or pass it bare (same as "
            f"{DERIVE_FROM_TARGET!r}) to use whichever worktree has the "
            "target checked out. A non-empty intersection of 'files the merge "
            f"writes' and 'files that tree is dirty on' answers "
            f"{DIRTY_CHECKOUT}, a code no other verdict uses. OFF BY DEFAULT: "
            "this same gate is the worker's alignment gate, and a worker's "
            "own worktree is dirty because it is working"
        ),
    )
    parser.add_argument(
        "--landed-exit",
        action="store_true",
        help=(
            f"answer {LANDED} instead of {READY} when the target already "
            "contains this tip (the work landed). For the await-landing "
            "probe, which is only heard when its exit code changes; off by "
            "default because a gate reads a landed branch as ready"
        ),
    )
    parser.add_argument(
        "--browser-skip",
        default=None,
        metavar="REASON",
        help=(
            "ignored: the landing gate no longer waits for the browser job "
            "(claunch-rq1x6). Accepted so that a workflow copy that still "
            "passes it keeps working until it is updated"
        ),
    )
    parser.add_argument(
        "--max-behind",
        type=int,
        default=None,
        metavar="N",
        help=(
            "escalate a moved baseline to a rebase once the target is more "
            "than N commits ahead of the fork point, clean merge or not. Off "
            "by default: distance alone does not force a rebase."
        ),
    )
    parser.add_argument(
        "--fetch",
        action="store_true",
        help=(
            "fetch the remote the target tracks before measuring. For a "
            "branch whose upstream is a remote base (improv-worker-remote): "
            "the target moves on the remote, and a probe that never fetches "
            "keeps answering 'ready' against a base that moved. The target "
            "must be a remote-tracking branch; anything else cannot tell."
        ),
    )
    parser.add_argument(
        "--fetch-if-remote",
        action="store_true",
        help=(
            "--fetch when the target is a remote-tracking branch, and no fetch "
            "(no refusal) when it is a local one. For a caller that cannot "
            "know which the upstream is -- improv-worker-v2's merge-measure "
            "probe runs one command for every landing medium "
            "(claunch-1uvx5.5). A fetch that fails still cannot tell."
        ),
    )
    parser.add_argument(
        "--deps",
        action="store_true",
        help=(
            "print the files of this checkout the verdict path reads, one per "
            "line as '<gate|selector> [unavailable:|missing:] <path>' or "
            "'gate external: <module> (<file>)', and exit: 0 when the set is "
            f"complete, {CANNOT_TELL} when a file could not be imported or is "
            "not there. The stale-gate check compares this set"
        ),
    )
    args = parser.parse_args(argv)
    if args.deps:
        return _print_deps(gate_deps())
    # ``HEAD`` is the one subject that names a tree rather than a branch, so
    # the tree the command was run in answers it (gds6-zvwm.3.3). Any named
    # branch keeps the session's checkout: that checkout is where the daemon
    # knows the branch to be, and ``_branch_elsewhere`` below still covers the
    # case where it lives in another repository.
    repo, repo_how = _resolve_repo(args.repo, prefer_cwd=args.branch == "HEAD")
    # Ask about the branch where it lives. A branch that is not in the
    # checkout this session stands in is not a branch that does not exist --
    # it is a branch of another repository, and the checkout we resolved
    # cannot answer for it (gds6-zvwm.3.1). Explicit ``--repo`` is not
    # overridden: see :func:`_branch_elsewhere`.
    branch_elsewhere = ""
    if (not args.repo and args.branch and args.branch != "HEAD"
            and _resolve(repo, args.branch) is None):
        other, why = _branch_elsewhere(args.branch)
        branch_elsewhere = why
        if other is not None:
            repo, repo_how = other, why
            branch_elsewhere = ""

    if args.fetch or args.fetch_if_remote:
        try:
            target_name = args.target or _target(repo, args.branch)[0]
        except integration_target.UnreadableUpstream as exc:
            print(f"cannot tell: {exc}", file=sys.stderr)
            return CANNOT_TELL
        remote, why = _fetch_target(repo, target_name,
                                    local_ok=args.fetch_if_remote and not args.fetch)
        if remote is None:
            print(f"cannot tell: {why}", file=sys.stderr)
            return CANNOT_TELL

    tip = _resolve(repo, args.branch)
    if tip is None:
        # The lookup above may have looked for this branch elsewhere and come
        # back unable to choose; its reason is the useful half of this answer.
        print(
            f"cannot tell: no commit {args.branch!r} in {repo} "
            f"(not a repository?)"
            + (f"; {branch_elsewhere}" if branch_elsewhere else ""),
            file=sys.stderr,
        )
        return CANNOT_TELL

    try:
        target, how = (args.target, "named") if args.target else _target(repo, args.branch)
    except integration_target.UnreadableUpstream as exc:
        print(f"cannot tell: {exc}", file=sys.stderr)
        return CANNOT_TELL
    target_tip = _resolve(repo, target)
    if target_tip is None:
        print(
            f"cannot tell: no branch {target!r} in {repo} ({how}) -- name the "
            f"integration target with --target, or set it as this branch's "
            f"upstream",
            file=sys.stderr,
        )
        return CANNOT_TELL

    branch_name = args.branch if args.branch != "HEAD" else _head_name(repo) or "HEAD"

    # Standing on the integration target is not a landing candidate, and the
    # ancestry shortcut below cannot tell that apart from "branch cut, nothing
    # committed yet": both reach tip == target_tip. The shortcut's own comment
    # says calling that "landed" would be a gate telling a lie, and it is the
    # same lie here with none of the same excuse -- this checkout holds no
    # branch that is asking to land. Measured at run cwd = repository root,
    # HEAD = master, with the worker's actual branch unexamined in its own
    # worktree: exit 0 either way, by two different routes -- "ready: nothing
    # to land" when the target resolved to `master`, and "ready: aligned --
    # target origin/master (upstream) +0 / branch +660" when it resolved
    # through the upstream. Hence _same_branch rather than ==.
    if (_same_branch(branch_name, target) and how == "upstream"
            and target != branch_name and branch_name != DEFAULT_TARGET):
        # The branch is not standing on the target -- its upstream was set to
        # its own remote copy, which is what ``git push -u`` (or
        # ``--set-upstream``) does, and every gate that reads
        # ``@{upstream}`` as the integration target then asks "is X ready
        # to merge into X" (claunch-az237.10, th-35d04f). Say so, and how to
        # put the upstream back, instead of the standing-on-the-target text.
        # ``master`` tracking ``origin/master`` is standing on the target and
        # keeps that text.
        print(
            f"cannot tell: {branch_name}'s upstream is {target}, its own remote "
            f"copy, so the integration target read through the upstream is "
            f"the branch itself. A `git push -u` (or `--set-upstream`) sets "
            f"this. Put the base back: `git branch --set-upstream-to="
            f"<remote>/<base> {branch_name}` (e.g. origin/{DEFAULT_TARGET}), "
            f"or name the target with --target.",
            file=sys.stderr,
        )
        return CANNOT_TELL
    if _same_branch(branch_name, target):
        print(
            f"cannot tell: this checkout ({repo}, {repo_how}) is on "
            f"{branch_name}, which is the integration target itself "
            f"({target}, {how}) -- it is not a landing candidate, so there is "
            f"no readiness to report here. Ask about the candidate branch: "
            f"run this in that branch's worktree, or pass --repo <that "
            f"worktree> / --branch <it>.",
            file=sys.stderr,
        )
        return CANNOT_TELL

    # Ancestry first: after a --no-ff landing the target IS ahead of this tip,
    # and reading that as a moved baseline would wake a worker whose work
    # succeeded and send it to rebase onto a target that already contains it.
    if _git(repo, "merge-base", "--is-ancestor", tip, target_tip).returncode == 0:
        if tip == target_tip:
            # A branch cut and not yet committed on passes ancestry too, and
            # calling that "landed" would be a gate telling a lie -- the thing
            # these scripts exist not to do.
            head = [f"ready: nothing to land -- {args.branch} is {target} ({tip[:12]})"]
        elif _on_first_parent(repo, tip, target_tip):
            # The same branch after the target moved on: still no commit of
            # its own, and the tip is now a commit the target made itself.
            # A --no-ff landing puts the tip on the merge's second-parent
            # side, never on the target's first-parent line, so this is the
            # line between "nothing was ever here" and "it landed"
            # (claunch-gzi50). A fast-forward landing also sits on that line
            # and reads as this; that is the tip == target_tip case above,
            # one merge later.
            head = [
                f"ready: nothing to land -- {tip[:12]} is on {target}'s own "
                f"first-parent line, so {args.branch} holds no commit that "
                f"{target} did not make itself"
            ]
        else:
            head = [f"ready: landed -- {target} already contains {tip[:12]}"]
            if args.landed_exit:
                print(head[0])
                # Nothing is merged, so the working-tree question has no
                # write set to ask about; the answer is the landing itself.
                return LANDED
        # Both of these merge nothing, so the tree check runs against an
        # empty write set and says so with the denominator rather than being
        # special-cased out. "0 of 0" is a value.
        return _ready(repo, args.checkout, branch_name, target, tip, head,
                      judged_base=target_tip)

    behind = _count(repo, f"{tip}..{target_tip}")
    ahead = _count(repo, f"{target_tip}..{tip}")
    if behind is None or ahead is None:
        print(
            f"cannot tell: git could not walk {args.branch}..{target}",
            file=sys.stderr,
        )
        return CANNOT_TELL

    where = f"target {target} ({how}) +{behind} / branch +{ahead}"
    if behind == 0:
        head = [f"ready: aligned -- {where}"]
        return _ready(repo, args.checkout, branch_name, target, tip, head,
                      judged_base=target_tip)

    # The gate running here is this checkout's copy. If the target changed a
    # file that copy reads and this branch did not, the verdict below would
    # be about rules the target may no longer have -- so align first
    # (claunch-az237.10). An incomplete set cannot clear that, so it is not
    # read as "nothing moved".
    deps = gate_deps()
    incomplete = [d for d in deps if d[0] in INCOMPLETE]
    if incomplete:
        print(
            f"cannot tell: this gate could not read its own dependency set, so "
            f"it cannot say whether it is older than {target} -- {where}",
            file=sys.stderr,
        )
        for mark, role, path in incomplete:
            print(f"  {role} {mark}: {path}", file=sys.stderr)
        return CANNOT_TELL
    stale, fork = _stale_gate(repo, tip, target_tip, deps)
    if stale is None:
        print(f"cannot tell: {fork} -- {where}", file=sys.stderr)
        return CANNOT_TELL
    if stale:
        print(
            f"rebase: stale gate -- {target} changed {len(stale)} file(s) this "
            f"gate reads since {fork[:12]} and {branch_name} did not; this "
            f"checkout's verdict is not the target's -- {where}"
        )
        for role, path in stale:
            print(f"  stale {role}: {path}")
        print(f"  git rebase {target}")
        _checkout_note(repo, args.checkout, branch_name, target, tip)
        return REBASE

    conflicted, asked_by = _conflicts(repo, tip, target_tip)
    if conflicted is None:
        print(f"cannot tell: {asked_by} -- {where}", file=sys.stderr)
        return CANNOT_TELL

    ref = args.preview_ref or f"{PREVIEW_NS}/{branch_name}"

    if conflicted:
        print(f"rebase: pre-merge conflicts -- {where} [{asked_by}]")
        print(f"  git rebase {target}")
        _checkout_note(repo, args.checkout, branch_name, target, tip)
        return REBASE
    if args.max_behind is not None and behind > args.max_behind:
        print(
            f"rebase: {behind} behind, over --max-behind {args.max_behind} -- "
            f"{where} (the merge itself is clean)"
        )
        print(f"  git rebase {target}")
        _checkout_note(repo, args.checkout, branch_name, target, tip)
        return REBASE

    preview = _preview_covers(repo, ref, tip, target_tip)
    if preview:
        head = [
            f"ready: re-measured on {preview[:12]} -- {where} [{asked_by}, "
            f"preview {ref}]"
        ]
        judged = tree_verdict_note(repo, _tree_of(repo, preview))
        if judged:
            head.append(f"  {judged}")
        spent = tree_budget_note(repo, _tree_of(repo, preview))
        if spent:
            head.append(f"  {spent}")
        ran_on = tree_remote_note(repo, _tree_of(repo, preview))
        if ran_on:
            head.append(f"  {ran_on}")
        return _ready(repo, args.checkout, branch_name, target, tip, head,
                      judged_base=target_tip)

    train = _train_covers(repo, tip, target_tip)
    if train:
        head = [
            f"ready: the landing tree was measured in a merge train -- {where} "
            f"[{asked_by}, train {train}]"
        ]
        judged = tree_verdict_note(repo, _tree_of(repo, train))
        if judged:
            head.append(f"  {judged}")
        spent = tree_budget_note(repo, _tree_of(repo, train))
        if spent:
            head.append(f"  {spent}")
        ran_on = tree_remote_note(repo, _tree_of(repo, train))
        if ran_on:
            head.append(f"  {ran_on}")
        return _ready(repo, args.checkout, branch_name, target, tip, head,
                      judged_base=target_tip)

    measured, landing_note = _landing_measured(repo, tip, target_tip)
    if measured is not None:
        tree, path = measured
        head = [
            f"ready: the landing tree {tree[:12]} was measured before the commit "
            f"-- {where} [{asked_by}, receipt {path.name}]"
        ]
        judged = human_verdict_note(path)
        if judged:
            head.append(f"  {judged}")
        spent = budget_note(path)
        if spent:
            head.append(f"  {spent}")
        ran_on = remote_note(path)
        if ran_on:
            head.append(f"  {ran_on}")
        if branch_name != "HEAD":
            preview_line, written = _record_landing_preview(repo, ref, tree, tip, target_tip)
            if not written and not _identity_present(repo):
                # The receipt answered, but the baseline the leader's advance
                # check reads is not there, and the reason is a missing git
                # identity -- the daemon starts without GIT_CONFIG_GLOBAL, and
                # ``commit-tree`` answered "Author identity unknown"
                # (claunch-hq7aw). ``ready`` here would hand the worker a
                # verdict its landing evidence does not stand behind. Any
                # other reason for the failed write keeps the old contract.
                print(preview_line, file=sys.stderr)
                print(
                    f"cannot tell: the landing tree {tree[:12]} was measured, but the "
                    f"preview ref {ref} it stands for was not written -- {where}; git "
                    f"resolves no commit identity here. Give the gate one "
                    f"(GIT_AUTHOR_NAME/GIT_AUTHOR_EMAIL, or user.name/user.email in its "
                    f"config) and measure again",
                    file=sys.stderr,
                )
                return CANNOT_TELL
            head.append(preview_line)
        return _ready(repo, args.checkout, branch_name, target, tip, head,
                      judged_base=target_tip)

    if args.allow_target_advance:
        covered = _advanced_target_is_covered(repo, ref, tip, target_tip)
        if covered:
            head = [
                f"ready: target advance is additive to green preview {covered[:12]} "
                f"-- {where} [{asked_by}]"
            ]
            return _ready(repo, args.checkout, branch_name, target, tip, head,
                          judged_base=target_tip)
        verdict, advance_lines, narrow = _advance_verdict(repo, ref, tip, target_tip)
        if verdict == SKIP:
            head = [
                f"ready: target advance does not reach this candidate's tests "
                f"-- {where} [{asked_by}]"
            ] + [f"  {line}" for line in advance_lines]
            return _ready(repo, args.checkout, branch_name, target, tip, head,
                          judged_base=target_tip)
    else:
        advance_lines, narrow = [], None

    swept, note = _swept_green(repo, tip, target_tip)
    if swept is not None:
        tree, matched, path, receipt = swept
        sha = receipt.get("commit") or path.stem
        counts = receipt.get("counts") or {}
        summary = ", ".join(f"{v} {k}" for k, v in sorted(counts.items())) or "no counts"
        if matched == "tree":
            via = (
                f"via the receipt for {sha[:12]}: a different commit, the "
                f"same tree {tree[:12]}"
            )
        else:
            via = (
                f"via the receipt for {sha[:12]}: a different tree "
                f"({(receipt.get('tree') or '?')[:12]}), identical outside "
                f"{', '.join(sorted(sweep.NON_CODE_ENTRIES))}"
            )
        head = [
            f"ready: the landing tree was swept green -- {where} [{asked_by}]",
            f"  {via}",
            f"  {summary} -- swept by {receipt.get('session', '?')} "
            f"at {receipt.get('finished_at', '?')}",
        ]
        known = sweep.known_failures_note(receipt)
        if known:
            head.append(f"  {known}")
        judged = human_verdict_note(receipt)
        if judged:
            head.append(f"  {judged}")
        return _ready(repo, args.checkout, branch_name, target, tip, head,
                      judged_base=target_tip)

    print(f"re-measure: baseline moved, merge is clean -- {where} [{asked_by}]")
    print(_judged_base_line(target_tip))
    print(
        f"  the targeted numbers were taken on a base {behind} commit(s) "
        f"behind {target}, so they do not describe the tree that will land"
    )
    if note:
        print(f"  {note}")
    if landing_note:
        print(f"  {landing_note}")
    for line in advance_lines:
        print(f"  {line}")
    print(_recipe(branch_name, target, ref))
    if narrow:
        print(_narrow_recipe(branch_name, target, narrow))
    _print_browser_line(repo, tip, target)
    _checkout_note(repo, args.checkout, branch_name, target, tip)
    return REMEASURE


def _head_name(repo: Path) -> Optional[str]:
    proc = _git(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


if __name__ == "__main__":
    raise SystemExit(main())
