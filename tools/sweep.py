"""Run this repository's full sweep somewhere else, and gate on the receipt it leaves.

``improv-leader``'s ``sweep`` step judges the batch's merge result with the
whole suite. That run used to *be* the step's ``verify``, which meant the
cflow engine ran it (``cflow/engine.py`` ``_run_verify``) synchronously while
the leader's ``next`` call blocked on it. Three things were wrong with that:

* The leader's own workflow says it does not run sweeps or merges in its
  turn -- and then a single ``verify:`` line did exactly that, invisibly.
  ``improv-worker``'s review step already warned about this shape: "the step
  payload's ``verify`` field means leaving the step *starts a sweep* ... the
  least visible sweep is the least recorded sweep."
* Six sessions each running ``-n 8`` on leaving a step is 48 processes that
  contaminate each other's timings, and nothing in the journal says a sweep
  was even running.
* A verify's result lives only in the run. When the daemon restarts
  mid-sweep -- four spontaneous restarts were observed in one shift
  (``claunch-3k9``) -- the sweep is gone and so is the verdict.

So the run and the verdict are split, and a file on disk joins them:

    subagent:  python tools/sweep.py run   --branch master   # minutes
    the gate:  python tools/sweep.py check --branch master   # milliseconds

``run`` executes the suite and writes a **receipt** naming the commit it
judged, the command in full, and the counts. ``check`` is what the step arms
as its ``verify``: it looks up the receipt for the branch's *current* tip and
passes only if that sweep was green.

Both halves live in one file on purpose. The receipt is a format shared
between a writer and a reader, and a format split across two files drifts.

A receipt is written by ``run`` and by nothing else -- or, for a sweep run in
shards (``run --shard I/K``, claunch-xavjh.3), by ``assemble`` from the
shard receipts ``run`` filed. The one name it may be
filed under is ``{commit}.json`` -- the full sha the run judged, nothing
added (``claunch-sweep-receipt-single-writer-mxv0`` was filed over a manual
receipt whose name violated exactly that). ``_newest_green`` refuses any
other name before parsing: a hand-written receipt is a verdict nobody
earned, and no matter how well-formed its content it is not this tool's
decision to reuse.

**Keyed by commit, not by clock.** The receipt's name is the sha it judged,
so there is no "is this recent enough" guess: a receipt either belongs to the
tip being gated or it does not. This is also what survives the restarts
above. ``claunch-bg-sweep-lost-on-restart-hq7`` separates two failure axes,
and the receipt covers both -- if the sweep subagent dies, no receipt is
written and the gate is red (producer); if the *leader* dies, the receipt is
still on disk when it comes back (consumer).

**Keyed by repository, not by working directory.** The identity is the git
*common* dir, which every worktree of one repository shares. That is
deliberate: the leader sweeps in a throwaway worktree (a short path, and one
nobody else has uncommitted files in) and the receipt still answers for
master in the main checkout.

**The tree must actually BE the commit the receipt names.** Two ways it can
fail to be, and both were seen for real:

* *Dirty.* A sweep in a checkout holding somebody else's uncommitted work is
  a verdict about that commit plus whatever was lying around. A leader's
  sweep in the shared checkout collected four foreign tests and reported
  1562/1563 where clean master had 1559; six issues were closed citing the
  contaminated number before another session caught it.
* *The wrong commit entirely.* The suite runs in the working tree while the
  receipt is filed under ``--branch``'s sha, so running it from a feature
  branch files a receipt naming a commit nothing tested. That happened on
  the round that wrote this file: a red receipt against ``master``, from a
  tree that was not master, while master was fine. A clean ``git status``
  does not catch it -- the tree was a perfectly clean checkout of something
  else.

So ``run`` refuses both, and checks HEAD first, because standing on the
wrong commit is the worse of the two.

**A commit is the key; a tree is the verdict.** The sweep judges the working
tree, not the history above it, so a green receipt for tree *T* is a verdict
about every commit whose tree is *T*. ``check`` uses that: if the tip has no
receipt of its own it will accept a green one recorded for a different commit
with the same tree, and says so, naming both shas.

That is not a convenience -- it is what makes ``improv-leader``'s five-minute
integration window cost one sweep instead of two. The leader sweeps the
integration *preview* (the batch's candidates merged onto master in a scratch
branch) before committing to the merge, so a broken combination is caught
while master is still clean. Merging those same candidates in the same order
with ``--no-ff`` then produces a different commit with **byte-identical
content**, and without this the batch would pay for the whole suite twice
over one tree.

**And a tree is not quite the verdict either -- the board is not code.** The
same step that arms this gate also commits ``.beads/issues.jsonl``, and the
order it prescribes puts that commit *after* the sweep: sweep the tip, close
the issues with the numbers the sweep produced, commit the board, leave the
step. So master moves to a commit no receipt names, and the step's own
``verify`` goes red **because the step was followed**. That is not a race
somebody lost; it is what obeying the instruction does, every round.

Re-ordering the step does not fix it, and this is the part that took five
rounds to see. Board commits do not all come from here -- a crew on another
mesh integrates into the same master, and one of its board commits (``e6e3ef9``,
12:47:37) landed *inside* a re-sweep that ran 12:46:24-12:49:30. Nothing this
workflow can reorder controls when somebody else commits, so with the gate
keyed on the whole tree there is no serial sweep that reliably satisfies it.
The failure stopped being waste and became non-termination; the roughly
eighteen minutes of re-swept-for-nothing was the cheaper half.

So ``check`` has a third and last rung, ``code_tree``: the tip's tree with
``NON_CODE_ENTRIES`` removed. A green receipt recorded for the same code tree
answers, and it says so, naming both trees. What makes that sound is measured
on both sides -- pytest never collects the board file (it is outside
``testpaths``, and three consecutive board-only commits gave 1759/1/0 to the
digit), and no test reads the repository's own copy. What makes it *safe* is
that it subtracts rather than selects: anything outside those names still
changes the digest, so an unrecognised path costs one sweep, never a verdict.
Keying on the inputs instead (``src/``, ``tests/``, ``pyproject.toml``) folds
harder and fails the other way round, which is the trade this file already
refuses everywhere else.

Safe while nothing in this suite reads the repository's own HEAD or refs --
and that is now watched rather than asserted. ``tests/_repo_history_guard.py``
refuses such a read at the ``subprocess`` call that makes it, and
``tests/test_repo_history_guard.py`` is the broken variant proving the guard
is armed. This paragraph used to claim that every git-touching test digs a
throwaway repository under ``tmp_path``; it was already wrong when it was
written -- ``tests/test_mergecheck.py::test_the_real_commits`` reads this
repository on purpose -- and wrong in a way only a machine was ever going to
keep track of. It is safe there because it names its commits by *hash*, which
is the line the guard actually draws: the object database is shared by every
commit, so two same-tree commits cannot disagree about an object, while they
disagree about HEAD by construction. A suite that asserted on ``git log``
would go red at that guard, which is the point of it.
Only *green* receipts carry over; a red one is a verdict the gate refuses to
launder, and the tip is simply left without a receipt, which is red anyway.

Exit codes match ``tools/deploy_check.py``: 0 = confirmed, 1 = no, 2 = could
not tell.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

# A gate runs the tree it is checking. This checkout's ``src`` goes in front of
# every installed copy, so the ``claude_launcher`` imports below resolve HERE --
# whatever the worktree's .venv holds (``uv run --no-sync`` promises never to
# populate it) and whatever else on the path answers to the same name.
# Pinned by tests/test_gates_run_this_checkout.py.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claude_launcher import pytest_basetemp, test_tiers, test_window

CANNOT_TELL = 2

#: Seconds this runner waits for a window grant (claunch-flg0f.2). The daemon
#: claims a job only after ``sweep_room`` saw lane B free, so a short wait
#: covers the race between that read and this request; waiting the daemon's
#: ceiling (MAX_WAIT, then 1800s; now ``window_max_wait``) spent the job's attempt on a window somebody else took and ended
#: it in a failure that counted toward RETRY_LIMIT.
SWEEP_WAIT = 120.0

#: The sweep's ``-m``. Read through ``getattr``: the delayed-sweep runner
#: loads a snapshot's copy of this file into a daemon whose installed
#: ``test_tiers`` may predate the name, and the value it falls back to is the
#: one ``tests/test_test_tiers.py`` pins the two to.
SWEEP_EXPR = getattr(test_tiers, "SWEEP_EXPR", "not browser")

#: This repository's sweep: the whole suite except the browser harnesses,
#: one marker expression (:data:`SWEEP_EXPR`). The worker's gate is
#: deliberately *not* this (see ``tools/changed_tests.py``) -- only the
#: leader's batch sweep runs the slow tail.
#:
#: ``-m "not browser"`` (claunch-x221m, user decision d-browser): the
#: harnesses are judged once, after landing, by the delayed sweep's
#: ``tools/browser_job.py --post-landing`` run on the same tip. Running them
#: here too cost one shard 287-462 s (claunch-nn4sa) and failed every one of
#: four sweeps on a harness whose verdict flips between runs. The tail's
#: other markers (``worktree``, ``slow_shim``) stay in: this is still the
#: only run that covers them. The receipt says the harnesses were left out
#: (``browser``, :func:`test_tiers.sweep_browser_record`).
#:
#: ``--no-sync``: uv would otherwise re-resolve the venv before running, and
#: the daemon holds ``.venv/Scripts/claunch.exe`` open, so the replace fails
#: with os error 5. Prepare the tree once with ``uv sync --extra test``; that
#: one sync also installs the xdist ``-n`` needs.
#:
#: ``-n 8`` is measured on this machine, not chosen: serial 532s, n=4 230s,
#: n=8 178s, n=auto (32 here) 184s -- and 32 workers starved the PTY timing
#: tests into intermittent failures. The suite is parallel safe (the heavy
#: e2e tests take OS-assigned ports; conftest gives each test its own tmp
#: home and env).
#:
#: The basetemp is short and per-session because both are hard limits, not
#: taste: xdist inserts ``popen-gwN/`` under it and the transcript tests fold
#: an absolute cwd back into a filename, so the path is 2*basetemp+162 and
#: 260 chars (MAX_PATH) is a FileNotFoundError. Measured: 48 chars passes at
#: 258, 49 fails at 260. And pytest empties its basetemp at startup, so two
#: concurrent runs sharing one path delete each other's temp trees mid-run.
#: ``{root}`` is ``C:/t`` on Windows, where both limits apply. On POSIX
#: ``C:/t`` is a relative path that lands inside the checkout, so there the
#: root is the launcher home's ``basetemp`` directory
#: (``src/claude_launcher/pytest_basetemp.py``, claunch-wt12o.5).
#:
#: ``--deselect ...test_mesh_federation_over_real_relay``: the one named node
#: left out, and it stays a single ``--deselect`` rather than a marker for
#: exactly that reason -- a marker is a knob anyone can widen by adding a
#: name to it later, a literal node id is not. (``browser`` is a marker, and
#: its width is pinned by ``tests/test_test_tiers.py``'s
#: ``test_only_the_harness_test_carries_the_browser_marker``: only the
#: harnesses carry it.)
#: ``claunch-rl2x.1``: under ``-n 8`` this test's xdist *worker process*
#: crashes (Windows ``0xc0000374`` heap corruption, cause unknown) at a rate
#: that reached 13/13 across two batches (2026-09-18, sessions s469/s572/
#: s582), reproducing identically on plain master and on every branch tested
#: against it -- it is a property of running this test under parallel
#: workers on this machine, not of any change. A crashed xdist worker does
#: not report "this test failed"; it reports nothing, and whatever *other*
#: test that worker was mid-run on also gets no verdict (the varying second
#: failure in the same batches' receipts). Leaving it in the parallel run
#: therefore does not buy coverage of it -- it spends the batch sweep's one
#: shot on a coin flip that also endangers an unrelated test. The node still
#: runs in every plain ``pytest tests`` (a developer's default, and CI's own
#: suite) and passed 3/3 standalone in the same measurements; only this one
#: parallel gate skips it. See ``tests/test_sweep.py::
#: test_the_sweep_covers_the_whole_suite_but_the_browser_harnesses`` for the
#: test that pins this to exactly one exception and one marker.
DEFAULT_COMMAND = (
    f'uv run --no-sync pytest tests -q -m "{SWEEP_EXPR}" -n 8 '
    '--basetemp="{root}/{session}w" '
    "--deselect tests/test_federation_integration.py::test_mesh_federation_over_real_relay"
)


def browser_record(command: str) -> dict:
    """The receipt's ``browser`` field: whether ``command`` left the harnesses
    out and what judges them instead (claunch-x221m)."""
    record = getattr(test_tiers, "sweep_browser_record", None)
    if record is not None:
        return record(command)
    excluded = f'-m "{SWEEP_EXPR}"' in (command or "")
    return {"excluded": excluded, "expr": SWEEP_EXPR if excluded else None,
            "judged_by": "tools/browser_job.py --post-landing" if excluded else None}


def borrow_args(command: str, split) -> Optional[list]:
    """``split(command)`` (``test_window.pytest_args_of``) with a quoted word
    unquoted, or None when ``command`` runs no pytest.

    On Windows ``pytest_args_of`` splits with ``shlex``'s non-POSIX rules,
    which keep the quotes: ``-m "not browser"`` became the word
    ``"not browser"``, quotes included, and a borrowing machine that runs it
    as an argument hands pytest an expression it cannot parse. POSIX
    splitting has already removed them, so this changes nothing there.
    """
    found = split(command)
    if found is None:
        return None
    return [w[1:-1] if len(w) >= 2 and w[0] == w[-1] and w[0] in "\"'" else w
            for w in found]


#: Launcher variables the suite process does not inherit from the sweep's
#: caller. The delayed-sweep runner exports the live daemon's instance; a
#: snapshot whose conftest predates clearing one of them sent its tests into
#: the real ~/.claude-launcher (claunch-gziru: daemons/a, b, ... from sha
#: 326083f9, re-run 499 times; profiles/play, work).
_SUITE_DROPPED_VARS = (
    "CLAUNCH_INSTANCE", "CLAUNCH_DAEMON", "CLAUNCH_INSTANCE_APPLIED",
    "CLAUNCH_INSTANCE_PREV", "CLAUNCH_DAEMON_PORT",
)


def suite_env(grant, home: Path, result_file: Path) -> dict:
    """The suite's environment: the grant, and ``home`` as every launcher home.

    The suite needs nothing from the caller's launcher home -- the grant
    travels in the environment -- so it gets a throwaway one. Whatever a test
    of any snapshot does with a home it failed to isolate then lands in
    ``home``, never in the operator's. The suite cannot reach the daemon from
    a throwaway home, so its conftest writes the window result to
    ``result_file`` and the caller posts it (:func:`_report_window`).
    """
    env = grant.child_env()
    env[test_window.WINDOW_RESULT_FILE_ENV] = str(result_file)
    for name in _SUITE_DROPPED_VARS:
        env.pop(name, None)
    env["CLAUDE_LAUNCHER_HOME"] = str(home)
    env["CLAUNCH_INSTANCE_BASE"] = str(home)
    # Current code puts the config file at <home>/.claunch.yaml with no
    # override; a snapshot of older code still reads this variable.
    env["CLAUDE_LAUNCHER_SYNC_FILE"] = str(home / ".claunch.yaml")
    return env


def window_result(code: int, output: str, seconds: float) -> dict:
    """The suite's result read back from its output, for a snapshot whose
    conftest predates test_window.WINDOW_RESULT_FILE_ENV and wrote no file.

    A lower bound on ``timeouts`` (what daemon/window.py ``_adapt`` acts on,
    claunch-afmzw): pytest cuts the short-summary line's message to the
    terminal width, and drops it for a long node id.
    """
    counts = parse_counts(output)
    failures = _failure_lines(output, limit=None)
    return {
        "outcome": {0: "passed", 1: "failed", 2: "interrupted", 5: "no_tests"}.get(code, "error"),
        "exit_code": code,
        "passed": counts.get("passed", 0),
        "failed": counts.get("failed", 0),
        "errors": counts.get("error", 0),
        "skipped": counts.get("skipped", 0),
        "collected": sum(counts.values()),
        "duration": round(seconds, 1),
        "timeouts": sum(1 for line in failures if test_window.TIMEOUT_PATTERN.search(line)),
    }


def _report_window(grant, result_file: Path, code: int, output: str, seconds: float) -> None:
    """Attach the suite's result to the grant: the one its conftest wrote to
    ``result_file``, else what its output says."""
    if not test_window.reportable(grant.grant_id):
        return
    try:
        result = json.loads(result_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        result = window_result(code, output, seconds)
    test_window.report_result(grant.grant_id, result)


def default_command(session: str, workers: int = 8) -> str:
    """The repository sweep command at the width granted by the arbiter."""
    command = DEFAULT_COMMAND.format(
        session=session, root=pytest_basetemp.root().as_posix()
    )
    return re.sub(r"(?<!\S)-n\s+8(?=\s|$)", f"-n {max(1, workers)}", command, count=1)

#: ``123 passed``, ``2 failed``, ``1 skipped`` ... from pytest's summary line.
_COUNT_RE = re.compile(r"(\d+)\s+(passed|failed|skipped|error|errors|xfailed|xpassed)")

#: Top-level entries the gate subtracts from a tree before asking whether two
#: commits are the same thing. Exactly one, and adding a second needs the same
#: two-sided measurement this one has:
#:
#: * *not an input*  -- ``.beads/issues.jsonl`` is outside ``testpaths =
#:   ["tests"]``, so pytest does not collect it, and three rounds of the same
#:   board-only commit produced counts that did not differ by one digit
#:   (1759/1/0 three times over trees ``dc534d0``/``cc3dc69``/``9a76122``);
#: * *not consumed* -- no test reads the repository's own copy. Every
#:   ``.beads`` path under ``tests/`` is built under a ``tmp_path`` fixture
#:   and written by the test itself. What to count, if you are checking:
#:   ``.beads`` paths under ``tests/*.py`` that are **not** rooted in a
#:   fixture. What to leave out, because none of it is a path -- ``.js``
#:   property access (``body.beads``), the ``daemon.beads`` module, prose,
#:   and this file's own cases (``tests/test_sweep.py`` commits a board into
#:   a throwaway repository to test exactly this rung).
#:
#:   A bare ``grep -rn '[.]beads' tests/`` is *not* that count, and is worth
#:   one sentence because the difference bit its author: it matches all of
#:   the above, and it also matches ``tests/__pycache__/*.pyc``, so its line
#:   total depends on whether this tree has ever run the suite. Two readers
#:   at the same revision get different numbers from it -- which is the one
#:   failure a revision stamp cannot fix, since what varies is not the
#:   commit but the working tree's history.
#: * *not shipped* -- nothing under it is run or installed by anyone outside
#:   the suite. The board is a record this workflow writes and reads back;
#:   ``stubs/claunch.bat`` is a shim a user's PATH executes, which is why it
#:   fails here *after passing both bullets above* -- nothing under
#:   ``tests/``, ``src/`` or ``tools/`` references it except the example two
#:   lines above, which this bullet needed in order to be legible, so the two
#:   tests that admitted ``.beads`` admit it too. (Grep and you get exactly
#:   one hit -- that example, not this claim. It said "zero" until the
#:   paragraph supplied its own counterexample.) This bullet is the one
#:   doing that work, and it was argued in review before it was written
#:   here, which is the same gap in miniature.
#:
#:   The narrowness of "run or installed" is load-bearing. Shipped code reads
#:   this repository's own ``.beads/`` at runtime -- one constant and four
#:   call sites across ``cli_beads.py`` and ``daemon/beads.py`` -- so a
#:   broader "used by" or "read by" would disqualify the single entry this
#:   list holds. Widen the wording and the rule deletes itself.
#:
#: **This is a deny list, and that is the whole safety argument.** The digest
#: below is the *whole* tree minus these names, so a path that appears
#: anywhere else -- a new root ``conftest.py``, a data directory, ``uv.lock``
#: -- still changes it and the gate still goes red. The tempting shape is the
#: opposite one, keying on the inputs (``src/``, ``tests/``, ``pyproject.toml``):
#: it folds harder, and it fails in the direction that costs a verdict rather
#: than a sweep -- one input path left off the list and the gate is green over
#: a tree nobody judged. This repository has already paid for a green over an
#: unswept tree once (six issues closed citing a contaminated 1562), so the
#: rule is that being wrong here must cost time, never correctness.
#:
#: **The bill for keeping it to one name is measured, not assumed.** Five
#: other top-level entries are non-code in the same way the board is --
#: ``docs/``, ``docs4users/``, ``README.md``, ``AGENTS.md``, ``.gitignore``
#: -- and **as of f76aa08** this history holds 15 commits that touched
#: nothing but those, every one of which moves the digest and costs a sweep
#: it did not need. (Against 21 that touched nothing but ``.beads/``, which
#: is what this rung now reuses a receipt for. Count with ``git rev-list
#: --no-merges``: a merge's combined diff can list only doc files, which
#: inflates the first figure to 16.) Both numbers are derived from history
#: rather than observed once, so they move as master grows -- and they
#: already differ off master: one live branch, four commits behind, read 20
#: for the second -- which four commits is what decides that, so treat this
#: as an instance and not a rule. Recount at your own revision.
#:
#: Those 15 are the price of the paragraph above, paid on
#: purpose, and the number is here so that whoever weighs an extension
#: starts from it instead of from an impression. What argues against
#: extending is not the size of that bill but the paragraph below: each
#: added name widens a surface nothing guards.
#:
#: **What is prose here and what is enforced.** The pin in
#: ``tests/test_sweep.py`` catches a name being *added*, and the cases around
#: it catch the digest ceasing to discriminate. Neither catches the other
#: direction: a test added later that reads the repository's own ``.beads/``
#: would make the second bullet false, and nothing would go red -- the gate
#: would be green over a tree it did not judge, which is the one failure this
#: whole axis is arranged to avoid. That is a rule about what may be written,
#: not a rule the code keeps, and it is written down rather than guarded
#: because guarding it needs the machinery of
#: ``tests/_repo_history_guard.py``. Read this paragraph as the limit it is,
#: not as an assurance.
NON_CODE_ENTRIES = frozenset({".beads"})


def _git(repo: Path, *args: str) -> str:
    """``git -C repo args...``, stripped. Raises LookupError on failure."""
    # ``encoding``/``errors`` rather than a bare ``text=True``: git writes
    # utf-8 (commit subjects, paths, its own messages) and ``text=True``
    # decodes with the process locale, which is cp949 on this machine. The two
    # disagree the moment a non-ASCII byte appears, and the disagreement does
    # not surface as a decode error here -- it kills the reader thread inside
    # subprocess.run, so ``proc.stdout`` arrives as ``None`` and the next line
    # raises about ``NoneType``. See the same pair at the suite call below.
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise LookupError(
            f"git {' '.join(args)} failed in {repo}: "
            f"{proc.stderr.strip() or 'no output'}"
        )
    return proc.stdout.strip()


def repo_key(repo: Path) -> str:
    """Stable id for the *repository*, shared by all of its worktrees.

    ``--git-common-dir`` is the one path every worktree of a repository
    agrees on, which is what lets a sweep run in a scratch worktree answer
    for the branch in the main checkout.
    """
    common = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    resolved = str(Path(common).resolve()).lower().replace("\\", "/")
    return hashlib.sha1(resolved.encode("utf-8")).hexdigest()[:12]


def code_tree(repo: Path, tree: str) -> str:
    """`tree` with :data:`NON_CODE_ENTRIES` removed, as a stable digest.

    The gate's question is "was the whole suite run over this content", and
    ``find_receipt_by_tree`` answers it exactly when two commits share a tree.
    Plenty of things break that: this tree has twelve top-level entries and
    eleven of them move the digest, ``docs/`` and ``README.md`` included,
    which the suite reads no more than it reads the board. The board is not
    singled out for being harmless -- it is singled out because
    ``improv-leader``'s sweep step *prescribes* committing it, and does so
    after the sweep it also prescribes: sweep the tip, close the issues with
    the numbers, ``git add .beads/issues.jsonl`` (that step commits no other
    path -- ``improv-leader.yaml``, the ``sweep`` step), leave the step. So
    master moves to a commit the receipt cannot name, and the step's own
    ``verify`` is red *because* the step was obeyed. That, plus the
    two-sided measurement in ``NON_CODE_ENTRIES``, is the whole case for
    subtracting it; neither half reaches the other eleven, and a change
    to any of them still costs a sweep, on purpose. Five
    rounds ran that way before it was written down, and the wasted re-sweeps
    came to about eighteen minutes; a second integrator committing the same
    file from another mesh made it worse than waste, because master moved
    again while a re-sweep was still running (``e6e3ef9`` landed at 12:47:37
    inside a run spanning 12:46:24-12:49:30). Re-ordering the step cannot fix
    that -- nothing in this workflow controls when somebody else commits --
    which is why the axis moves instead.

    Not a git object: this hashes ``git ls-tree``'s own lines (mode, type,
    sha, name) for the entries that are kept. Building a real tree would mean
    writing objects into the repository a gate is only supposed to read.
    """
    listing = _git(repo, "ls-tree", tree)
    kept = [
        line
        for line in listing.splitlines()
        if line.split("\t", 1)[-1] not in NON_CODE_ENTRIES
    ]
    return hashlib.sha1("\n".join(kept).encode("utf-8")).hexdigest()


def receipts_dir(repo: Path, override: Optional[Path] = None) -> Path:
    """Where this repository's receipts live -- outside the repository.

    Receipts are evidence about a tree, not part of it: keeping them in the
    worktree would put them in front of every ``git status`` the workflow
    reads, and the dirty-tree rule above would then trip over its own output.
    """
    if override is not None:
        return override / repo_key(repo)
    from claude_launcher import config

    return config.launcher_home() / "sweeps" / repo_key(repo)


def receipt_path(repo: Path, commit: str, override: Optional[Path] = None) -> Path:
    return receipts_dir(repo, override) / f"{commit}.json"


def output_path(repo: Path, commit: str, override: Optional[Path] = None) -> Path:
    """Where a *red* run parks the suite output the receipt summarises.

    The extension is load-bearing twice over, and both layers are checked by
    tests below. :func:`_newest_green` scans ``directory.glob("*.json")`` and
    only then refuses names outside :data:`_RECEIPT_NAME_RE`, so
    ``.output.txt`` is dropped at the glob, before the name check could call
    it a hand-written receipt. Filing this under ``.json`` would make every
    red run emit a "not a {sha}.json receipt" warning about a file the run
    itself wrote -- the gate warning about its own evidence.
    """
    return receipts_dir(repo, override) / f"{commit}.output.txt"


#: The one name a receipt may be filed under -- the full sha it judged, plus
#: ``.json``. ``run`` constructs it via :func:`receipt_path`; ``_newest_green``
#: refuses any other name *before* parsing, because a file here that ``run``
#: did not write is a hand-written receipt, a verdict nobody earned. Pinned to
#: SHA-1's 40 hex digits, which is what ``git rev-parse`` emits here; a
#: repository on SHA-256 would cost a sweep, never a verdict -- the denial
#: direction this file refuses to trade (see ``NON_CODE_ENTRIES``).
_RECEIPT_NAME_RE = re.compile(r"^[0-9a-f]{40}\.json$")

#: The one other name ``run`` files under: the record of an attempt that
#: parsed no counts and therefore refused to overwrite the verdict standing at
#: ``{sha}.json`` (``claunch-hnjy``). It is written by ``run``, so
#: :func:`_newest_green` passes over it in silence instead of reporting it as
#: a hand-written receipt, and it can never be reused as one -- a run that
#: produced no counts judged nothing.
_INVALID_NAME_RE = re.compile(r"^[0-9a-f]{40}\.invalid\.json$")


def invalid_run_path(repo: Path, commit: str, override: Optional[Path] = None) -> Path:
    """Where a run that produced no counts is filed when a verdict stands."""
    return receipts_dir(repo, override) / f"{commit}.invalid.json"


def invalid_output_path(
    repo: Path, commit: str, override: Optional[Path] = None
) -> Path:
    """The companion output for :func:`invalid_run_path`, kept out of the
    ``*.json`` glob for the same reason :func:`output_path` is."""
    return receipts_dir(repo, override) / f"{commit}.invalid.output.txt"


def standing_verdict(path: Path) -> Optional[dict]:
    """The receipt already filed at `path`, if it is a judgement to protect.

    Three states are *not*: no file, a file that cannot be parsed (which
    ``_newest_green`` already refuses to treat as a decision), and a receipt
    whose ``counts`` are empty. Those are what a new run may replace.
    """
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(receipt, dict) or not (
        receipt.get("counts") or human_verdict(receipt)
    ):
        return None
    return receipt


#: The receipt field a person's window verdict is written under
#: (claunch-az237.8): ``{"verdict": "skip"|"reject", "by", "at", "reason"}``.
#: ``skip`` counts as a pass and ``reject`` as a failure wherever a receipt is
#: judged; the field stays so a reader can tell a measured green from a
#: skipped one.
HUMAN_VERDICT = "human_verdict"


def human_verdict(receipt: dict) -> Optional[str]:
    """``"skip"``, ``"reject"`` or None: what a person said about this run.

    A ``defer`` (claunch-az237.8.1) is None here: that run went on to the
    end, and its receipt is judged by what it measured like any other; the
    field only says a person let the root go first."""
    record = receipt.get(HUMAN_VERDICT) if isinstance(receipt, dict) else None
    if isinstance(record, dict) and record.get("verdict") in test_window.ENDING_VERDICTS:
        return record["verdict"]
    return None


def known_failures_of(window: Optional[dict]) -> Optional[dict]:
    """The receipt's ``known_failures`` from a pool worker's result
    (claunch-i5bqz.5): the failures that worker's platform already had on its
    baseline run, which the scheduler took out of the run's verdict. None
    when nothing was taken out."""
    baseline = ((((window or {}).get("borrowed") or {}).get("pool") or {}).get("baseline")) or {}
    excluded = baseline.get("excluded")
    if baseline.get("skipped") or not isinstance(excluded, list) or not excluded:
        return None
    return {"excluded": len(excluded), "nodeids": [str(n) for n in excluded],
            "key": baseline.get("key"), "commit": baseline.get("commit")}


def _known_failures(receipt) -> dict:
    """The receipt's pool ``known_failures`` record, or ``{}``.

    A targeted receipt (``tools/changed_tests.py``) has used the same key
    since claunch-wuaup for the path of its ``--known-failures`` file, a
    string. That is not this record and takes nothing out of the verdict;
    reading it as one raised ``AttributeError`` (claunch-i5bqz.13).
    """
    known = receipt.get("known_failures") if isinstance(receipt, dict) else None
    return known if isinstance(known, dict) else {}


def _known_excluded(receipt: dict) -> int:
    try:
        return max(0, int(_known_failures(receipt).get("excluded") or 0))
    except (TypeError, ValueError):
        return 0


def known_failures_note(receipt) -> Optional[str]:
    """What a receipt's summary says about the known failures it took out
    of its verdict (claunch-i5bqz.11), or None when it took none.

    ``counts`` keeps every failure, so a green receipt can read "2 failed";
    this names how many of them were the platform's known failures and on
    which baseline. A worker's receipt has one ``key``, an assembled one the
    ``keys`` of its shards.
    """
    excluded = _known_excluded(receipt)
    if not excluded:
        return None
    known = _known_failures(receipt)
    keys = known.get("keys")
    if not isinstance(keys, list):
        keys = [known["key"]] if known.get("key") else []
    where = ", ".join(str(k) for k in keys) or "?"
    return f"{excluded} known failure(s) excluded (baseline {where})"


#: The one receipt verdict, shared with ``gates/regression_targets.py``
#: (claunch-r0z6w.1.1.2). Loaded by path from this checkout: the delayed-sweep
#: runner loads a snapshot's own ``tools/sweep.py`` while the installed
#: ``claude_launcher`` may be older. When the file is absent (an older tree)
#: ``is_green`` keeps the fallback rule below.
VERDICT_MODULE = (
    Path(__file__).resolve().parents[1] / "src" / "claude_launcher" / "gates" / "sweep_verdict.py"
)
_VERDICT_MODULES: dict = {}


def _verdict_module():
    path = VERDICT_MODULE
    if path not in _VERDICT_MODULES:
        module = None
        try:
            spec = importlib.util.spec_from_file_location(
                "_claude_launcher_sweep_verdict", path)
            if spec is not None and spec.loader is not None:
                candidate = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(candidate)
                if callable(getattr(candidate, "judge", None)):
                    module = candidate
        except Exception:  # noqa: BLE001 -- a missing copy must not hide the rule below
            module = None
        _VERDICT_MODULES[path] = module
    return _VERDICT_MODULES[path]


def is_green(receipt: dict) -> bool:
    """A receipt that judged a clean tree and found nothing wrong.

    The rule is :func:`claude_launcher.gates.sweep_verdict.judge`, loaded by
    path from this checkout, so ``regression_targets`` reads the same verdict.
    A person's ``skip`` is green whatever the counts say (the run was ended
    part way, and whatever had failed by then was waved through); a
    ``reject`` is red. Without the module (a tree that predates it) the rule
    below is used unchanged.
    """
    verdict_module = _verdict_module()
    if verdict_module is not None:
        return bool(verdict_module.judge(receipt).get("green") is True)
    verdict = human_verdict(receipt)
    if verdict is not None:
        return verdict == "skip" and not receipt.get("dirty")
    counts = receipt.get("counts") or {}
    # ``counts`` keeps every failure the run had; ``known_failures`` says how
    # many of them were its platform's known failures, taken out of the
    # verdict (claunch-i5bqz.5). Without it both are zero, as before.
    try:
        bad = int(counts.get("failed") or 0) + int(counts.get("error") or 0)
    except (TypeError, ValueError):
        return False
    return (
        not receipt.get("dirty")
        and receipt.get("exit_code") == 0
        and bad == _known_excluded(receipt)
    )


#: How many shards the delayed-sweep runner splits one commit's sweep into
#: (claunch-xavjh.3, user decision: option A, K=4). Each shard asks the test
#: window for its own grant and files its own receipt, so a targeted run can
#: take the window between two shards, and a failure is reported when its
#: shard fails instead of at the end of the whole suite.
DEFAULT_SHARDS = 4

#: pytest's default ``python_files`` (``test_*.py``, ``*_test.py``); the
#: repository sets no other.
_TEST_FILE_RE = re.compile(r"(?:^|/)(?:test_[^/]*|[^/]*_test)\.py$")

#: The suite target in the sweep command, which a shard replaces with an
#: ``@file`` holding its own test files (pytest >= 8.2 reads arguments from
#: it). A file rather than the paths themselves: 700 paths are longer than
#: cmd.exe's 8191-character line on the Windows machines that run sweeps.
_SUITE_TARGET_RE = re.compile(r"(\bpytest)\s+tests(?=\s|$)")


def test_files(repo: Path) -> list:
    """The tracked test modules ``pytest tests`` collects, sorted."""
    listed = _git(repo, "ls-files", "--", "tests").splitlines()
    return sorted(p for p in listed if _TEST_FILE_RE.search(p))


def shard_plan(repo: Path, count: int) -> list:
    """Split :func:`test_files` into ``count`` lists, deterministically.

    Largest file first onto the lightest shard (LPT on file size). The
    split depends on the checkout alone, so every attempt at one commit
    gets the same shards and a green shard receipt is reused as it stands.
    Simulated on the per-test times of a full sweep (701 files, 6944 s of
    test time): the longest shard is 1.11x the mean, against 1.19x for a
    path hash. Splitting on those times would reach 1.00x, but they change
    from run to run and would move a file between shards of one commit.
    """
    files = test_files(repo)
    count = max(1, min(count, len(files)))
    sizes = {f: (repo / f).stat().st_size if (repo / f).exists() else 0 for f in files}
    shards = [[] for _ in range(count)]
    load = [0] * count
    for name in sorted(files, key=lambda f: (-sizes[f], f)):
        slot = min(range(count), key=lambda i: (load[i], i))
        shards[slot].append(name)
        load[slot] += sizes[name]
    return [sorted(s) for s in shards]


def shard_command(command: str, argsfile: Path) -> str:
    """``command`` with its suite target replaced by ``@argsfile``."""
    quoted = (subprocess.list2cmdline([f"@{argsfile}"]) if os.name == "nt"
              else shlex.quote(f"@{argsfile.as_posix()}"))
    replaced, found = _SUITE_TARGET_RE.subn(lambda m: f"{m.group(1)} {quoted}", command, count=1)
    if not found:
        raise ValueError(f"no 'pytest tests' target to shard in: {command}")
    return replaced


def shards_dir(repo: Path, override: Optional[Path] = None) -> Path:
    """Shard receipts sit one level below the commit receipts, out of the
    ``*.json`` glob :func:`_newest_green` scans: a shard is not a verdict
    about its commit."""
    return receipts_dir(repo, override) / "shards"


def shard_stem(commit: str, index: int, count: int) -> str:
    return f"{commit}.{index}of{count}"


def shard_receipt_path(repo: Path, commit: str, index: int, count: int,
                       override: Optional[Path] = None) -> Path:
    return shards_dir(repo, override) / f"{shard_stem(commit, index, count)}.json"


def _read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def assemble(repo: Path, commit: str, count: int,
             override: Optional[Path] = None) -> "tuple[Path, dict]":
    """File the commit receipt for ``commit`` from its ``count`` shard receipts.

    The commit receipt keeps the format :func:`cmd_run` writes, so every
    reader (``check``, the delayed-sweep queue, the leader's watch) reads it
    unchanged; ``shards`` lists the shard receipts it was made from. Green
    only when every shard is green. A red or missing shard makes it red
    (``exit_code`` 1, ``incomplete`` names the shards that never ran), so a
    failure is filed the moment its shard fails.
    """
    parts, missing = [], []
    for index in range(count):
        data = _read_json(shard_receipt_path(repo, commit, index, count, override))
        if data is None or data.get("commit") != commit or not (
            (data.get("counts") or {}) or human_verdict(data)
        ):
            missing.append(index)
        else:
            parts.append((index, data))
    if not parts:
        raise ValueError(f"no shard receipt of {commit[:12]} to assemble")
    counts: dict = {}
    for _, data in parts:
        for key, value in (data.get("counts") or {}).items():
            counts[key] = counts.get(key, 0) + int(value)
    green = not missing and all(is_green(d) for _, d in parts)
    # A person's verdict on one shard is the verdict on the whole sweep
    # (claunch-az237.8, d3): the delayed-sweep runner stops the other shards,
    # so the ones that never ran are not a reason for red.
    judged = next((d[HUMAN_VERDICT] for _, d in parts if human_verdict(d)), None)
    if judged is not None:
        green = judged["verdict"] == "skip" and not any(d.get("dirty") for _, d in parts)
    first, last = parts[0][1], parts[-1][1]
    skips = [d.get("skips") for _, d in parts]
    receipt = {
        "commit": commit,
        "tree": first.get("tree"),
        "code_tree": first.get("code_tree"),
        "branch": first.get("branch"),
        "repo": first.get("repo"),
        "command": first.get("command"),
        "exit_code": 0 if green else 1,
        "counts": counts,
        "failures": [f for _, d in parts for f in (d.get("failures") or [])],
        "dirty": any(d.get("dirty") for _, d in parts),
        "session": first.get("session"),
        "window": last.get("window"),
        "started_at": min(d.get("started_at", "") for _, d in parts),
        "finished_at": max(d.get("finished_at", "") for _, d in parts),
        # Time the suite ran, summed over shards; the wall time between the
        # first start and the last finish also holds the window waits.
        "seconds": round(sum(float(d.get("seconds") or 0) for _, d in parts), 1),
        "skips": None if any(s is None for s in skips) else [x for s in skips for x in s],
        # CPU seconds summed over shards; ``null`` when any shard has none
        # (not measured, or a shard receipt from before the field).
        "cpu_seconds": (None if any(d.get("cpu_seconds") is None for _, d in parts)
                        else round(sum(float(d["cpu_seconds"]) for _, d in parts), 1)),
        # Every shard runs one command; a shard receipt from before the field
        # has none, and then neither does the commit receipt.
        "browser": first.get("browser"),
        "shards": [{
            "index": index, "count": count,
            "receipt": shard_receipt_path(repo, commit, index, count, override).name,
            "counts": d.get("counts"), "exit_code": d.get("exit_code"),
            "seconds": d.get("seconds"), "cpu_seconds": d.get("cpu_seconds"),
            "started_at": d.get("started_at"),
            "finished_at": d.get("finished_at"), "files": (d.get("shard") or {}).get("files"),
            "window": d.get("window"),
        } for index, d in parts],
    }
    # Each shard's known failures are in the summed counts: so is their
    # number here, or the commit receipt reads red to is_green.
    known = [d["known_failures"] for _, d in parts if _known_excluded(d)]
    if known:
        receipt["known_failures"] = {
            "excluded": sum(_known_excluded({"known_failures": k}) for k in known),
            "nodeids": [n for k in known for n in (k.get("nodeids") or [])],
            # Shards can come from workers of different platforms.
            "keys": sorted({str(k.get("key")) for k in known if k.get("key")}),
        }
    if missing:
        receipt["incomplete"] = missing
    if judged is not None:
        receipt[HUMAN_VERDICT] = judged
    dest = receipt_path(repo, commit, override)
    saved = output_path(repo, commit, override)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if green:
        saved.unlink(missing_ok=True)
    else:
        outputs = []
        for index, data in parts:
            name = data.get("output")
            if name and not is_green(data):
                try:
                    text = (shards_dir(repo, override) / name).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                outputs.append(f"===== shard {index}/{count} =====\n{text}")
        if outputs:
            saved.write_text("\n".join(outputs), encoding="utf-8", errors="replace")
            receipt["output"] = saved.name
    dest.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    return dest, receipt


def _newest_green(repo: Path, override: Optional[Path], matches) -> Optional[tuple]:
    """The newest green receipt `matches` accepts, as ``(path, receipt)``.

    Two kinds of file are refused *loudly* rather than skipped silently, and
    the silence was the bug: a verdict that quietly cannot be reused costs the
    whole sweep a second time, which is the failure
    ``claunch-sweep-receipt-single-writer-mxv0`` filed over.

    * a name outside :data:`_RECEIPT_NAME_RE` was not written by ``run``.
      A hand-written receipt is a verdict nobody earned, and it is refused
      on the name alone, before anything is parsed;
    * a standard-named receipt that cannot be parsed is a filed verdict that
      nobody can read.

    Both are warned to stderr and ignored. A *valid* receipt that simply does
    not match the caller's ``matches`` is neither -- it is a real decision
    about a different tree, and is passed over silently.
    """
    directory = receipts_dir(repo, override)
    if not directory.is_dir():
        return None
    best = None
    for path in sorted(directory.glob("*.json")):
        if _INVALID_NAME_RE.match(path.name) is not None:
            # ``run``'s own file, and never a verdict: it exists precisely
            # because that attempt had none to file. The warning below is
            # about receipts nobody earned, so it must not fire on this one.
            continue
        if _RECEIPT_NAME_RE.match(path.name) is None:
            print(
                f"WARNING: {path} is not a {{sha}}.json receipt, the one name "
                f"'python tools/sweep.py run' files receipts under. A file "
                f"here with any other name was hand-written, not filed -- it "
                f"is not a verdict about any tree. Ignoring it.",
                file=sys.stderr,
            )
            continue
        try:
            receipt = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(
                f"WARNING: {path} cannot be read as a receipt ({exc}); a "
                f"sweep outcome that was filed and then lost is not a "
                f"verdict. Ignoring it.",
                file=sys.stderr,
            )
            continue
        if not is_green(receipt) or not matches(receipt):
            continue
        if best is None or (receipt.get("finished_at") or "") > (
            best[1].get("finished_at") or ""
        ):
            best = (path, receipt)
    return best


def find_receipt_by_tree(
    repo: Path, tree: str, override: Optional[Path] = None
) -> Optional[tuple]:
    """The newest green receipt recorded for `tree`, whatever commit it named.

    The sweep runs against a working tree, so the sha in the receipt's name is
    only an address -- the thing judged is the content. This is what lets one
    sweep of an integration preview answer for the merge commit that lands the
    same candidates: same tree, different sha.
    """
    return _newest_green(repo, override, lambda r: r.get("tree") == tree)


def find_receipt_by_code_tree(
    repo: Path, code: str, override: Optional[Path] = None
) -> Optional[tuple]:
    """The newest green receipt whose tree matched `code` outside the board.

    One rung weaker than :func:`find_receipt_by_tree` and deliberately last:
    the trees really do differ, and what is being claimed is that they differ
    only in :data:`NON_CODE_ENTRIES`. See :func:`code_tree` for why that claim
    is safe to make and where it came from.

    A receipt written before this field existed has no ``code_tree`` and is
    skipped, which leaves the gate red -- the direction this whole axis is
    built to fail in.
    """
    return _newest_green(
        repo, override, lambda r: bool(code) and r.get("code_tree") == code
    )


def parse_counts(output: str) -> dict:
    """Counts from pytest's summary line -- the last one, when xdist repeats it."""
    counts: dict = {}
    for line in output.splitlines():
        found = _COUNT_RE.findall(line)
        if found and ("passed" in line or "failed" in line or "error" in line):
            counts = {kind.rstrip("s"): int(n) for n, kind in found}
    return counts


def _failure_lines(output: str, limit: Optional[int] = 40) -> list:
    """The ``FAILED``/``ERROR`` short-summary lines, so a red gate can name names."""
    lines = [
        ln.strip()
        for ln in output.splitlines()
        if ln.startswith("FAILED ") or ln.startswith("ERROR ")
    ]
    return lines if limit is None else lines[:limit]


#: How a run asks pytest for the report :func:`parse_skips` reads: through
#: the environment, so the receipt's ``command`` stays the command a person
#: would type, and a ``--command`` that is not pytest ignores it. ``xunit1``
#: because it is the family that writes each case's ``file``; the default
#: (``xunit2``) leaves only a dotted ``classname``, which cannot tell a
#: package from a class.
#:
#: The report and not ``-rs``: pytest folds the short summary by location and
#: reason (claunch-1b2d7.1, measured on pytest 9.1.1 without Playwright:
#: ``SKIPPED [51] tests/test_web_topology.py:791: Playwright is not
#: installed``), so the 51 harnesses that did not run are one line with no
#: names.
def junit_env(env: dict, path: Path) -> dict:
    """``env`` with pytest asked to write its junit report to ``path``."""
    out = dict(env)
    own = f'"--junit-xml={path.as_posix()}" -o junit_family=xunit1 --durations=100'
    out["PYTEST_ADDOPTS"] = f"{out.get('PYTEST_ADDOPTS', '')} {own}".strip()
    return out


def parse_skips(path: Path) -> Optional[list]:
    """``[{"nodeid", "reason"}]`` for every test the junit report at ``path``
    marks skipped; ``None`` when there is no readable report, which is not
    the same as nothing skipped.

    An ``xfail`` is reported as skipped too and is left out: it ran.
    """
    import xml.etree.ElementTree as ET

    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None
    skips = []
    for case in root.iter("testcase"):
        mark = case.find("skipped")
        if mark is None or mark.get("type") == "pytest.xfail":
            continue
        # pytest writes the path with the host separator; node ids use "/".
        file = (case.get("file") or "").replace("\\", "/")
        classname = case.get("classname") or ""
        module = file[:-3].replace("/", ".") if file.endswith(".py") else ""
        if not classname:
            # A module skipped at collection: the node is the file.
            nodeid = file or case.get("name", "")
        else:
            inner = classname[len(module) + 1:] if module and classname.startswith(module + ".") else ""
            parts = [file or classname, *(inner.split(".") if inner else []), case.get("name", "")]
            nodeid = "::".join(parts)
        reason = mark.get("message") or ""
        if reason == "collection skipped":
            # The text is the repr of (path, line, "Skipped: <reason>").
            found = re.search(r"'Skipped: (.*)'\)\s*$", mark.text or "")
            reason = found.group(1) if found else reason
        skips.append({"nodeid": nodeid, "reason": reason})
    return sorted(skips, key=lambda s: s["nodeid"])


def parse_module_seconds(path: Path) -> Optional[dict]:
    """``{test module path: seconds}`` from the junit report at ``path``;
    ``None`` when there is no readable report, which is not the same as no
    time spent (claunch-va4j5).

    Each module's value adds its tests' own junit time (setup, call and
    teardown). It is measured under whatever else the machine ran, and with
    ``-n`` workers the values add up to more than the run's wall time.
    """
    import xml.etree.ElementTree as ET

    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None
    modules: dict = {}
    for case in root.iter("testcase"):
        # ``junit_env`` asks for xunit1, which writes ``file``; the classname
        # fallback is :func:`junit_summary`'s, for a report written without it.
        file = (case.get("file") or "").replace("\\", "/") or (
            (case.get("classname") or "").rsplit(".", 1)[0]
        )
        modules[file] = modules.get(file, 0.0) + float(case.get("time") or 0.0)
    return {m: round(t, 3) for m, t in sorted(modules.items())}


def junit_path(repo: Path, commit: str, override: Optional[Path] = None) -> Path:
    """Where a run keeps the junit report that times its tests, gzipped.

    Not ``.json``: :func:`_newest_green` globs ``*.json`` and would warn about
    a file ``run`` itself wrote. ``tools/test_durations.py`` reads it."""
    return receipts_dir(repo, override) / f"{commit}.junit.xml.gz"


def junit_summary(report: bytes, top: int = 10) -> Optional[dict]:
    """``{"tests", "sum_seconds", "top_modules"}`` for the junit report in
    ``report``; ``None`` when it does not parse. ``sum_seconds`` adds every
    test's own time (setup, call and teardown), so with ``-n`` workers it is
    larger than the run's wall time."""
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(report)
    except ET.ParseError:
        return None
    modules: dict = {}
    count = 0
    for case in root.iter("testcase"):
        count += 1
        module = case.get("file") or (case.get("classname") or "").rsplit(".", 1)[0]
        modules[module] = modules.get(module, 0.0) + float(case.get("time") or 0.0)
    ranked = sorted(modules.items(), key=lambda kv: kv[1], reverse=True)[:top]
    return {
        "tests": count,
        "sum_seconds": round(sum(modules.values()), 1),
        "top_modules": [{"module": m, "seconds": round(t, 1)} for m, t in ranked],
    }


#: The cap on the suite output a red run parks beside its receipt, and how
#: much is kept from each end. Both are sized against this repository's last
#: red sweep (``1fdc7a7``: 2 failed, 2319 passed, 2085 warnings), whose
#: captured output measured 36,072 characters in this layout:
#:
#: ===========  =====================================================
#: character    section
#: ===========  =====================================================
#: 0            uv's banner, then xdist's progress dots
#: 3,135        ``=== FAILURES ===`` -- the tracebacks, 9,710 long
#: 12,845       ``=== warnings summary ===`` -- 22,758, 63% of the file
#: 35,603       ``=== short test summary info ===`` + the counts line
#: ===========  =====================================================
#:
#: That is the shape the split exploits: pytest prints the failures *before*
#: the warnings block and the failing names *after* it, so cutting the middle
#: keeps both things a reader needs and drops the part that is 63% of the
#: bytes and none of the diagnosis. The head is 15x the 12,845 characters that
#: run needed to reach the end of its tracebacks and the tail 139x its 469
#: characters of summary, so the whole 36,072 fits seven times over under the
#: cap -- a real sweep here is not truncated at all. The limit bounds the case
#: this repository has not hit yet and has no other bound for: a failing test
#: printing without limit into its own captured output.
_OUTPUT_LIMIT = 256 * 1024
_OUTPUT_HEAD = 192 * 1024


def _truncated(
    output: str, limit: int = _OUTPUT_LIMIT, head: int = _OUTPUT_HEAD
) -> str:
    """`output`, cut in the middle to `limit` characters, saying that it was.

    The note goes in the file rather than the receipt because the file is what
    a reader has open when the question arises. A cut that left no trace would
    be the worse half of the failure this whole change is about: evidence that
    looks complete and is not.
    """
    if len(output) <= limit:
        return output
    tail = limit - head
    dropped = len(output) - limit
    return (
        output[:head]
        + f"\n\n[... tools/sweep.py dropped {dropped} characters here: the "
        f"suite printed {len(output)}, over this file's {limit} cap. The "
        f"{head} characters above and the {tail} below are kept, which is "
        f"where pytest puts the tracebacks and the failing names "
        f"respectively ...]\n\n"
        + output[-tail:]
    )


def _say(text: str, *, file=None) -> None:
    """Print `text` without letting the stream's codec decide the run's fate.

    ``main`` reconfigures the standard streams with ``errors="replace"``, but a
    caller that imports this module and calls ``cmd_run`` itself does not pass
    through ``main``. On such a stream an unencodable character raises
    UnicodeEncodeError; it is re-encoded with replacement instead.
    """
    stream = file or sys.stdout
    try:
        print(text, file=stream, flush=True)
    except UnicodeEncodeError:
        codec = getattr(stream, "encoding", None) or "ascii"
        print(text.encode(codec, errors="replace").decode(codec, errors="replace"),
              file=stream, flush=True)


#: What stands for a shard's file list in the arguments it offers the pool.
SHARD_FILES_WORD = "@shard-files"


def children_cpu() -> Optional[float]:
    """User plus system CPU seconds of this process's waited-for children so
    far (``RUSAGE_CHILDREN``); ``None`` where the platform has no ``resource``
    module (Windows). The count includes grandchildren their own parent waited
    for, so the pytest-xdist workers under ``uv run`` are in it.

    It is process-wide: a child another thread of this process waits for while
    the suite runs is counted too. ``cmd_run`` takes the difference around the
    suite process (claunch-0tm6c.1)."""
    try:
        import resource
    except ImportError:
        return None
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


def cpu_delta(before: Optional[float], after: Optional[float]) -> Optional[float]:
    """``after - before`` in tenths of a second; ``None`` when either is
    unknown. Unknown stays ``None``: a 0 would read as a suite that used no
    CPU."""
    if before is None or after is None:
        return None
    return round(max(after - before, 0.0), 1)


def _takes_shard_files() -> bool:
    """Whether this test_window can hand a shard's files to the pool. Looked
    up: the delayed-sweep runner loads this file into a daemon whose
    test_window may predate it."""
    import inspect

    try:
        return "borrow_files" in inspect.signature(test_window.acquire).parameters
    except (TypeError, ValueError):
        return False


def _remote_run(remote: dict):
    """A sweep another machine ran for this one (claunch-ohsyx), in the shape
    the local run leaves: the command, a finished process, the skips from
    its junit report, when it started and the window part of the receipt.
    The lender's window recorded the run's result when it handed it over."""
    from types import SimpleNamespace

    seconds = float(remote.get("duration") or 0.0)
    started = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    proc = SimpleNamespace(returncode=test_window.RemoteResult(remote).exit_code,
                           stdout=remote.get("output") or "", stderr="")
    skips = None
    # A worker that sent the failed testcases only (``junit_mode`` failed-only,
    # claunch-i5bqz.44) says nothing about what was skipped: None, not [].
    if remote.get("junit") and remote.get("junit_mode") != "failed-only":
        junit_dir = Path(tempfile.mkdtemp(prefix="sweep-borrowed-",
                                          dir=os.environ.get("CLAUNCH_SCRATCH") or None))
        try:
            junit_file = junit_dir / "junit.xml"
            junit_file.write_text(remote["junit"], encoding="utf-8")
            skips = parse_skips(junit_file)
        finally:
            shutil.rmtree(junit_dir, ignore_errors=True)
    machine = remote.get("machine") or "?"
    command = "borrowed by {}: {}".format(machine, " ".join(remote.get("argv") or []))
    _say(f"sweep: borrowed and run on {machine} ({remote.get('platform') or '?'}); "
         f"exit {proc.returncode}")
    window = {
        "class": test_window.SWEEP,
        "holder": f"borrowed by {machine}",
        "source": "borrowed",
        "borrowed": {k: remote.get(k) for k in
                     ("machine", "platform", "python", "recipe", "tree", "output_truncated",
                      "worker", "worker_id", "pool", "junit_mode")},
    }
    return command, proc, skips, started, window


def cmd_run(args) -> int:
    repo = (args.repo or Path(".")).resolve()
    try:
        commit = _git(repo, "rev-parse", args.branch)
        tree = _git(repo, "rev-parse", args.branch + "^{tree}")
        code = code_tree(repo, tree)
        head = _git(repo, "rev-parse", "HEAD")
        dirty = _git(repo, "status", "--porcelain")
    except LookupError as exc:
        print(f"cannot tell: {exc}", file=sys.stderr)
        return CANNOT_TELL

    # The suite runs in this working tree, but the receipt is filed under
    # --branch's sha. If those are different commits the receipt is a lie in
    # the most useful-looking form: it names a commit nobody tested. This
    # happened on the very round that wrote this file -- a run in a feature
    # worktree filed a red receipt against master, and master was fine.
    #
    # A clean tree is not enough to catch it: `git status` was empty, because
    # the tree was a perfectly clean checkout of a *different* commit. So the
    # identity has to be checked directly, and it is checked before the
    # dirty test because standing on the wrong commit is the worse error.
    if head != commit:
        print(
            f"refusing to sweep: {repo} is at {head[:12]}, but this run would "
            f"file its receipt against {args.branch} = {commit[:12]}. The "
            f"suite runs in the working tree, so the receipt would name a "
            f"commit nothing tested. Check out {args.branch} (a scratch "
            f"worktree detached at it is the cheap way) and run this there.",
            file=sys.stderr,
        )
        return CANNOT_TELL

    if dirty and not args.allow_dirty:
        print(
            f"refusing to sweep: {repo} has {len(dirty.splitlines())} uncommitted "
            f"path(s), so a run here judges {args.branch} plus whatever is lying "
            f"around, not {commit[:12]}. Sweep a clean tree -- a scratch worktree "
            f"at the tip is the cheap way -- or pass --allow-dirty to record an "
            f"explicitly untrusted receipt.\n{dirty}",
            file=sys.stderr,
        )
        return CANNOT_TELL

    session = os.environ.get("CLAUNCH_SESSION", "sweep")
    # A shard runs one slice of the suite and files a shard receipt
    # (claunch-xavjh.3); ``assemble`` turns K of them into the commit receipt.
    shard = getattr(args, "shard", None)
    shard_files = None
    if shard is not None:
        try:
            plan = shard_plan(repo, shard[1])
        except LookupError as exc:
            print(f"cannot tell: {exc}", file=sys.stderr)
            return CANNOT_TELL
        if len(plan) != shard[1] or not plan[shard[0]]:
            print(f"cannot shard: {len(test_files(repo))} test file(s) do not fill "
                  f"{shard[1]} shards", file=sys.stderr)
            return CANNOT_TELL
        shard_files = plan[shard[0]]
    # Another machine may run this sweep while it waits (claunch-ohsyx); it
    # rebuilds this tree from the shared remote and runs these arguments.
    # Looked up, not imported: the delayed-sweep runner loads this file into
    # a daemon whose test_window may predate borrowing.
    pytest_args_of = getattr(test_window, "pytest_args_of", None)
    borrow = {}
    if pytest_args_of is not None and not dirty:
        found = borrow_args(args.command or default_command(session), pytest_args_of)
        if found is not None and shard is None:
            borrow = {"borrow_args": found, "borrow_cwd": str(repo)}
        elif found is not None and _takes_shard_files():
            # A borrowing machine runs the whole selection it is handed, which
            # for a shard would be the full suite filed under one shard's
            # name. The pool (claunch-i5bqz.4) runs the shard's files instead;
            # the suite target becomes an @file word, which a peer's borrow
            # refuses (window_borrow.vet_borrow), so only the pool takes it.
            shard_args = [SHARD_FILES_WORD if w == "tests" else w for w in found]
            if SHARD_FILES_WORD in shard_args:
                borrow = {"borrow_args": shard_args, "borrow_cwd": str(repo),
                          "borrow_files": shard_files,
                          "borrow_shard": {"index": shard[0], "total": shard[1]}}
    remote = None
    judged = None
    try:
        grant = test_window.acquire(
            test_window.SWEEP,
            label=f"sweep.py run --branch {args.branch}",
            priority=getattr(args, "priority", 0),
            # The daemon claimed this job only after it saw room for a sweep
            # (daemon/delayed_sweep.sweep_room), so a wait beyond a short
            # race is time spent holding the job instead of running it: the
            # old default waited MAX_WAIT (then 1800s) and then failed, and six of
            # those parked the job as stuck (claunch-flg0f.2).
            wait=SWEEP_WAIT,
            **borrow,
            # This root reads a person's verdict (cmd_run below); a package
            # from before claunch-az237.8 takes no such argument.
            **({"verdict_aware": True} if hasattr(test_window, "HumanVerdict") else {}),
        )
    except getattr(test_window, "HumanVerdict", ()) as exc:
        # A person judged this sweep while it waited (claunch-az237.8): the
        # suite does not run, and the receipt files the verdict.
        judged, grant = exc.verdict, None
        _say(test_window.verdict_line(judged, ran=False))
    except test_window.WindowUnavailable as exc:
        print(f"cannot sweep: {exc}", file=sys.stderr)
        return CANNOT_TELL
    except getattr(test_window, "RemoteResult", ()) as exc:
        remote, grant = exc.remote, None

    if judged is not None:
        command = args.command or default_command(session)
        proc = subprocess.CompletedProcess(
            command, test_window.VERDICT_EXIT[judged["verdict"]], "", "")
        skips, started, window_receipt = None, datetime.now(timezone.utc), None
        home_writes = []
        junit_bytes = None
        cpu_seconds = None  # the suite did not run
    elif remote is None:
        command = args.command or default_command(session, grant.advisory_n)
        shard_list = None
        if shard_files is not None:
            fd, name = tempfile.mkstemp(prefix="sweep-shard-", suffix=".txt",
                                        dir=os.environ.get("CLAUNCH_SCRATCH") or None)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("\n".join(shard_files) + "\n")
            shard_list = Path(name)
            try:
                command = shard_command(command, shard_list)
            except ValueError as exc:
                grant.release()
                shard_list.unlink(missing_ok=True)
                print(f"cannot shard: {exc}", file=sys.stderr)
                return CANNOT_TELL
        if not args.command:
            # pytest creates the basetemp but not the root it sits in.
            pytest_basetemp.ensure(pytest_basetemp.root())

        started = datetime.now(timezone.utc)
        _say(f"sweep: {command}\n  repo={repo}\n  {args.branch}={commit}")
        # The suite's output is read as utf-8 with undecodable bytes replaced,
        # never with the locale ``text=True`` picks. Measured at 5516c651c732 on a
        # cp949 machine: the first Korean byte in a failure dump
        # (``ec 9d bd``, position 3772) raised UnicodeDecodeError inside
        # subprocess.run's reader thread, which left ``proc.stdout`` at ``None``
        # and filed a receipt with ``counts {}``, ``failures []`` and a 0-byte
        # output file. The gate reads that as red -- correctly -- but nothing on
        # disk could say WHAT was red, so a real failure and a broken judge looked
        # identical. ``errors="replace"`` is what keeps the summary line (ASCII)
        # readable even when the bytes around it are not.
        #
        # The child's own encoding is deliberately left alone. Handing the suite
        # ``PYTHONIOENCODING``/``PYTHONUTF8`` would make the sweep judge a process
        # the operator's own ``pytest`` never runs, which is how a sweep goes green
        # over a tip that is red in the default environment.
        suite_home = Path(tempfile.mkdtemp(
            prefix="sweep-home-", dir=os.environ.get("CLAUNCH_SCRATCH") or None))
        result_file = suite_home.with_name(suite_home.name + ".result.json")
        junit_file = suite_home.with_name(suite_home.name + ".junit.xml")
        clock = time.monotonic()
        cpu_before = children_cpu()
        try:
            proc = subprocess.run(
                command,
                shell=True,
                cwd=str(repo),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=junit_env(suite_env(grant, suite_home, result_file), junit_file),
            )
            cpu_seconds = cpu_delta(cpu_before, children_cpu())
            _report_window(grant, result_file, proc.returncode,
                           (proc.stdout or "") + (proc.stderr or ""), time.monotonic() - clock)
            skips = parse_skips(junit_file)
            try:
                junit_bytes = junit_file.read_bytes()
            except OSError:
                junit_bytes = None
            # Read before the release: the verdict lives on the grant.
            judged = grant.verdict() if hasattr(grant, "verdict") else None
        finally:
            grant.release()
            # Anything left here is a test that wrote to the launcher home it was
            # handed instead of its own; the receipt names it.
            home_writes = sorted(p.name for p in suite_home.iterdir())
            shutil.rmtree(suite_home, ignore_errors=True)
            result_file.unlink(missing_ok=True)
            junit_file.unlink(missing_ok=True)
            if shard_list is not None:
                shard_list.unlink(missing_ok=True)
        window_receipt = grant.receipt()
    else:
        command, proc, skips, started, window_receipt = _remote_run(remote)
        home_writes = []
        junit_bytes = None
        # The suite ran on another machine; its CPU time did not reach here.
        cpu_seconds = None
    finished = datetime.now(timezone.utc)
    # A stream that came back as ``None`` is not an empty stream: the reader
    # died and took the output with it. Both states parse to ``counts {}``, and
    # a receipt that cannot tell them apart sends its reader to look for a
    # failing test that was never named. Say which one this was.
    lost = [n for n in ("stdout", "stderr") if getattr(proc, n) is None]
    output = (proc.stdout or "") + (proc.stderr or "")

    counts = parse_counts(output)
    ran = True
    if judged is not None:
        ran = grant is not None
        if ran:
            _say(test_window.verdict_line(judged))
    receipt = {
        "commit": commit,
        "tree": tree,
        "code_tree": code,
        "branch": args.branch,
        "repo": str(repo),
        "command": command,
        "exit_code": proc.returncode,
        "counts": counts,
        "failures": _failure_lines(output),
        "dirty": bool(dirty),
        "session": session,
        "window": window_receipt,
        "started_at": started.isoformat(),
        "finished_at": finished.isoformat(),
        "seconds": round((finished - started).total_seconds(), 1),
        # CPU seconds (user + sys) of the suite process and the descendants
        # their parents waited for (``RUSAGE_CHILDREN``), taken as the
        # difference around the one suite ``subprocess.run`` above, so the
        # git calls elsewhere in this run are not in it; a descendant left
        # running unwaited is not counted. ``null`` where it could not be
        # measured: no ``resource`` module (Windows), a borrowed run, or a
        # person's verdict without a run (claunch-0tm6c.1).
        "cpu_seconds": cpu_seconds,
        # Which tests did not run, and why; ``counts`` only says how many.
        "skips": skips,
        # Whether the browser harnesses were left to the post-landing job
        # (claunch-x221m): a green here is not a verdict on them.
        "browser": browser_record(command),
    }
    if judged is not None:
        receipt["exit_code"] = test_window.VERDICT_EXIT[judged["verdict"]]
        receipt[HUMAN_VERDICT] = judged
        if not ran:
            receipt["ran"] = False
    if shard is not None:
        receipt["shard"] = {"index": shard[0], "count": shard[1], "files": len(shard_files)}
    known = known_failures_of(window_receipt)
    if known is not None:
        receipt["known_failures"] = known
    if home_writes:
        receipt["suite_home_writes"] = home_writes[:40]
        _say(f"WARNING: the suite wrote into the launcher home it was handed "
              f"(a test without an isolated home): {', '.join(home_writes[:40])}",
              file=sys.stderr)
    if lost:
        receipt["stream_error"] = (
            f"{' and '.join(lost)} could not be read back from the suite "
            f"process, so this receipt describes only what survived; empty "
            f"counts here mean the output was lost, not that the suite "
            f"printed no summary"
        )
        print(f"WARNING: {receipt['stream_error']}", file=sys.stderr)
    if shard is None:
        dest = receipt_path(repo, commit, args.receipts)
        saved = output_path(repo, commit, args.receipts)
    else:
        stem = shards_dir(repo, args.receipts) / shard_stem(commit, *shard)
        dest = stem.with_name(stem.name + ".json")
        saved = stem.with_name(stem.name + ".output.txt")

    # A receipt is named after the commit alone, so a second run at the same
    # tip rewrites the first one's file. That is right while both runs judged
    # something -- the newer verdict is the verdict. It is wrong when this run
    # never got a judgement to file, and the difference cost a real one
    # (``claunch-hnjy``, 2026-08-31): a sweep of ``70e9505a`` finished 1 failed
    # / 2963 passed / 1 skipped, a re-run at that same tip died inside pytest's
    # basetemp cleanup with ``PermissionError: [WinError 32]`` before
    # collection, and the ``counts {}`` receipt it filed anyway landed on top
    # of the only full judgement that tree ever had. The output file went with
    # it.
    #
    # What that costs is not the file. ``cmd_check`` stands on the receipt, so
    # an empty one in a verdict's place reads afterwards as "no sweep ran
    # here" -- the green and the red are lost the same way, and the round pays
    # for the suite again to learn what it already knew. It also runs the other
    # direction: ``is_green`` reads ``counts``, so an empty receipt whose
    # process happened to exit 0 would answer as green for every commit
    # sharing the tree.
    #
    # So a run that parsed no counts never overwrites one that has them. It is
    # filed beside instead rather than dropped: "this tree measures X" and
    # "this attempt could not measure it" are two facts, and the second is the
    # one the next person needs in order not to repeat the attempt.
    standing = None if counts or judged is not None else standing_verdict(dest)
    if standing is not None:
        stood = ", ".join(
            f"{v} {k}" for k, v in sorted((standing.get("counts") or {}).items())
        )
        receipt["not_a_verdict"] = (
            f"this run parsed no counts, so the suite produced no judgement to "
            f"file; {dest.name} ({stood}, exit {standing.get('exit_code')}) is "
            f"the verdict that stands at this commit and was left untouched"
        )
        if shard is None:
            dest = invalid_run_path(repo, commit, args.receipts)
            saved = invalid_output_path(repo, commit, args.receipts)
        else:
            dest = dest.with_name(dest.name[:-len(".json")] + ".invalid.json")
            saved = saved.with_name(saved.name[:-len(".output.txt")] + ".invalid.output.txt")
        print(
            f"WARNING: this run produced no counts, so it is not a verdict "
            f"about {commit[:12]}; it is filed as {dest.name} and the receipt "
            f"already there ({stood}) is left as it was.",
            file=sys.stderr,
        )

    dest.parent.mkdir(parents=True, exist_ok=True)

    # The suite output is already in hand and, until now, was dropped at
    # exactly this line: the receipt kept `failures`, a list of node ids.
    # Node ids do not carry a mechanism. Of the six red receipts this
    # repository has filed, the one whose cause could be reconstructed was the
    # one where somebody happened to save the output by hand beside it, and
    # what that output showed was that two failures which read as unrelated (a
    # PermissionError in a store, an HTTP 500 out of a sync server) had one
    # cause, the second having been raised inside the server and come back
    # wrapped. `failures` cannot express that; the output can, so it is kept.
    #
    # Only for red, and red as `not is_green(...)` rather than a test of its
    # own, so that a later widening of green -- errors, skips -- carries here
    # without a second definition to keep in step. A green run's output is
    # ~29,000 characters of warnings summary and no diagnosis, once per sweep,
    # so it is not kept; and a green run *deletes* what an earlier red run at
    # this same sha left, because the pair is rewritten together and a stale
    # red output beside a green receipt reads as this sweep's.
    if is_green(receipt):
        try:
            saved.unlink(missing_ok=True)
        except OSError as exc:
            # ``missing_ok`` covers only FileNotFoundError. Anything else --
            # a lock, a permission, a directory standing in the path -- used
            # to propagate from here, which is *before* the receipt is
            # written: the suite would run to completion and file nothing,
            # and the gate reads that as "no sweep receipt" and charges
            # another full run. Measured, and the exception that did it was
            # ``PermissionError: [WinError 5]`` -- the same failure this
            # change exists to make legible.
            #
            # Recorded as well as survived, for the same reason as the red
            # branch: what is left on disk is a green receipt with a *red*
            # run's output file beside it, and the one way such a file has
            # ever been read here is by eye. Unexplained, it reads as this
            # sweep's own output.
            receipt["output_error"] = (
                f"{saved.name}: a previous red run's output could not be "
                f"removed and does not belong to this green sweep ({exc})"
            )
            print(
                f"WARNING: {saved} is left over from an earlier red run at "
                f"this commit and could not be removed ({exc}); it is not "
                f"this sweep's output. The receipt is filed and says so.",
                file=sys.stderr,
            )
    else:
        try:
            saved.write_text(_truncated(output), encoding="utf-8", errors="replace")
        except OSError as exc:
            # A companion file that cannot be written must not cost the verdict
            # the suite just spent minutes earning -- so the failure is caught
            # and the receipt is still filed.
            #
            # But it is recorded, and that half is not optional. Warning to
            # stderr alone would put the only account of the loss in a terminal,
            # which is the exact failure this whole change exists to remove: the
            # process that knows dies, and what is left on disk is a red receipt
            # with no output -- indistinguishable, byte for byte, from one filed
            # before this field existed. A reader would conclude nothing was
            # ever meant to be there. `output_error` is what makes "there is
            # nothing beside this receipt" and "something should be beside this
            # receipt and here is why it is not" different states on disk.
            receipt["output_error"] = f"{saved.name}: {exc}"
            print(
                f"WARNING: could not save the suite output to {saved} ({exc}); "
                f"the receipt is filed without it, so this red run keeps only "
                f"the failing names.",
                file=sys.stderr,
            )
        else:
            receipt["output"] = saved.name

    # Added field only: readers of the receipt ignore keys they do not know.
    # An attempt that parsed no counts timed nothing worth keeping, and one
    # filed as ``.invalid`` must not replace the report of the standing verdict.
    if junit_bytes and counts and standing is None:
        summary = junit_summary(junit_bytes)
        if summary is not None:
            import gzip

            kept = (junit_path(repo, commit, args.receipts) if shard is None
                    else dest.with_name(dest.name[:-len(".json")] + ".junit.xml.gz"))
            try:
                kept.write_bytes(gzip.compress(junit_bytes))
            except OSError as exc:
                receipt["durations_error"] = f"{kept.name}: {exc}"
            else:
                receipt["durations"] = {"file": kept.name, **summary}

    dest.write_text(json.dumps(receipt, indent=2), encoding="utf-8")

    # Echoed only now that the verdict is on disk (claunch-jcxe). The queued
    # runner (``delayed_sweep.run_one``) loads this file by path and calls
    # ``cmd_run`` directly, so ``main``'s reconfigure never ran there; its
    # stdout is a cp949 log file, and an unencodable character in the suite
    # output used to end the process before the receipt existed.
    _say(output)

    summary = ", ".join(f"{v} {k}" for k, v in sorted(counts.items())) or "no counts"
    # A green receipt may count failures the pool's baseline took out of its
    # verdict; say so beside the counts (claunch-i5bqz.14).
    note = known_failures_note(receipt)
    print(
        f"receipt: {dest}\n  {summary} in {receipt['seconds']}s, "
        f"exit {receipt['exit_code']}" + (f"\n  {note}" if note else "")
    )
    return 0 if receipt["exit_code"] == 0 else 1


_FULL_SHA_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")


def merged_repo(env_name: str, environ=None) -> "tuple[Path, str]":
    """The repository a leader's integrate step merged into, read from the
    run record the step bound (``bind: merged`` in improv-leader-v2, handed to
    verify as JSON in ``CFLOW_DATA_MERGED``).

    There is no fallback to the working directory, and that is the point
    (claunch-6xg). The verify runs in the leader's run directory, and a batch
    may have been merged into another repository entirely -- measured on
    run-945d034a, where the leader sat in claude-launcher and the batch
    landed in gds5. A fallback answers about the leader's repository: a
    receipt for a tree the batch never touched would turn the gate green,
    and a missing one would send the leader to sweep an unrelated suite.
    Without the record the gate cannot tell which repository to judge.
    """
    environ = os.environ if environ is None else environ
    text = environ.get(env_name)
    if text is None or not text.strip():
        raise LookupError(
            f"${env_name} is not set: no record of which repository the "
            f"batch was merged into (the integrate step's 'repo')")
    try:
        record = json.loads(text)
    except ValueError as exc:
        raise LookupError(f"${env_name} is not JSON: {exc}") from None
    repo = record.get("repo") if isinstance(record, dict) else None
    if not isinstance(repo, str) or not repo.strip():
        raise LookupError(
            f"${env_name} carries no 'repo': the integrate step did not "
            f"record which repository it merged into")
    path = Path(repo)
    if not path.is_absolute():
        raise LookupError(f"${env_name}.repo is not an absolute path: {repo!r}")
    master = record.get("master")
    if not isinstance(master, str) or not master.strip():
        raise LookupError(
            f"${env_name} carries no 'master': nothing ties its 'repo' to the "
            f"merge the integrate step made")
    # A full hexadecimal object name only. A ref name ("master", "HEAD") or an
    # expression resolves in ANY repository, so it would tie the record to
    # whatever 'repo' says -- the leader's checkout included (s88, S1b). A
    # short sha is refused for the same reason in a weaker form: it is a
    # prefix that may happen to name something in the wrong repository.
    master = master.strip()
    if not _FULL_SHA_RE.match(master):
        raise LookupError(
            f"${env_name}.master is not a full commit sha (40 or 64 hex "
            f"digits): {master!r}")
    return path, master.lower()


def check_merged_record(repo: Path, master: str, branch: str) -> str:
    """Hold the record's ``repo`` to its own ``master`` before judging it.

    The path is written by the same agent step that misread the working
    directory in run-945d034a, so on its own it only moves the wrong answer
    from a default to a string (s88, review of claunch-6xg: a record naming
    the leader's checkout passed on that checkout's receipt). The record also
    carries the master tip the integrate step left behind; it has to be a
    commit of ``repo`` and be contained in ``branch`` there. Contained rather
    than equal: another session may move master between the merge and this
    gate, and the sweep is due on the tip that will be served -- the record is
    bound once and cannot be rewritten, so equality would leave the step with
    no way forward. Returns the resolved merge commit; raises LookupError.
    """
    try:
        merge = _git(repo, "rev-parse", "--verify", "--quiet", master + "^{commit}")
    except LookupError:
        merge = ""
    if not merge:
        raise LookupError(
            f"the record's master {master!r} is not a commit of {repo} -- the "
            f"record names a repository the integrate step did not merge into")
    proc = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", merge, branch],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise LookupError(
            f"the record's master {merge[:12]} is not contained in {branch} of "
            f"{repo}")
    return merge


def cmd_check(args) -> int:
    if args.merged_env:
        if args.repo is not None:
            print("cannot tell: --repo and --merged-env name the repository "
                  "twice; pass one", file=sys.stderr)
            return CANNOT_TELL
        try:
            path, master = merged_repo(args.merged_env)
            repo = path.resolve()
            merge = check_merged_record(repo, master, args.branch)
        except LookupError as exc:
            print(f"cannot tell: {exc}", file=sys.stderr)
            return CANNOT_TELL
        print(f"judging the merged repository {repo} (${args.merged_env}; "
              f"its merge {merge[:12]} is in {args.branch})")
    else:
        repo = (args.repo or Path(".")).resolve()
    try:
        commit = _git(repo, "rev-parse", args.branch)
        tree = _git(repo, "rev-parse", args.branch + "^{tree}")
        code = code_tree(repo, tree)
        path = receipt_path(repo, commit, args.receipts)
    except LookupError as exc:
        print(f"cannot tell: {exc}", file=sys.stderr)
        return CANNOT_TELL

    stood_in_for = None
    if path.is_file():
        try:
            receipt = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"cannot tell: {path} is unreadable: {exc}", file=sys.stderr)
            return CANNOT_TELL
    else:
        # No receipt under this sha. The sweep judges content, not history, so
        # a green receipt for the same tree is a verdict about this commit --
        # the integration preview's sweep answering for the merge that lands
        # the same candidates is exactly that case, and it is what keeps a
        # batch to one sweep. Nothing is inferred: the sha it was recorded
        # under is printed alongside.
        found = find_receipt_by_tree(repo, tree, args.receipts)
        matched = "tree"
        if found is None:
            # Last rung, and the weakest: the trees really do differ, and the
            # claim is that they differ only in NON_CODE_ENTRIES. This is the
            # rung that stops the sweep step from breaking its own verify by
            # obeying itself -- the board commit it is told to make lands
            # after the sweep it is told to run, every round, by construction.
            found = find_receipt_by_code_tree(repo, code, args.receipts)
            matched = "code"
        if found is None:
            print(
                f"no sweep receipt for {args.branch} tip {commit[:12]} at {path}, "
                f"none green for its tree {tree[:12]}, and none green for its "
                f"code tree {code[:12]} (that tree without "
                f"{', '.join(sorted(NON_CODE_ENTRIES))}) -- spawn a subagent to "
                f"run 'python tools/sweep.py run --branch {args.branch}' in a "
                f"clean tree at that commit, then leave this step again. Do not "
                f"run the suite in this turn.",
                file=sys.stderr,
            )
            return 1
        path, receipt = found
        stood_in_for = (receipt.get("commit") or "?", matched)

    if receipt.get("dirty"):
        print(
            f"receipt {path} was recorded with --allow-dirty: it judged "
            f"{commit[:12]} plus uncommitted files, which is not a verdict about "
            f"the commit. Re-sweep a clean tree.",
            file=sys.stderr,
        )
        return 1

    counts = receipt.get("counts") or {}
    summary = ", ".join(f"{v} {k}" for k, v in sorted(counts.items())) or "no counts"
    via = ""
    if stood_in_for is not None:
        sha, matched = stood_in_for
        via = (
            f"\nvia the receipt for {sha[:12]}: a different commit, the "
            f"same tree {tree[:12]}"
            if matched == "tree"
            else (
                f"\nvia the receipt for {sha[:12]}: a different tree "
                f"({(receipt.get('tree') or '?')[:12]}), identical outside "
                f"{', '.join(sorted(NON_CODE_ENTRIES))} -- code tree {code[:12]}"
            )
        )
    human = receipt.get(HUMAN_VERDICT) if human_verdict(receipt) else None
    if human:
        print(test_window.verdict_line(human, ran=receipt.get("ran", True)))
    if not is_green(receipt):
        failures = "\n  ".join(receipt.get("failures") or []) or "(none recorded)"
        # Naming the file is the half that makes writing it worth anything: it
        # sits in a directory nobody browses, and the one time such a file was
        # read, it was found by eye. A reader of this message should not have
        # to guess that something is lying next to the receipt.
        parked = receipt.get("output")
        if parked and not (path.parent / parked).is_file():
            # The receipt names a file that is not there. Saying the path
            # plainly would be this line telling a lie it invented: measured on
            # a receipt left standing by a later run that deleted the file and
            # then failed to file its own verdict (claunch-r103), where the
            # gate named a path nothing was at. A pointer that cannot be
            # followed is also the loudest evidence that this receipt is not
            # what it looks like, so it is said rather than hidden.
            where = (
                f"\nfull output: {path.parent / parked} -- MISSING. This "
                f"receipt names an output file that is not on disk, so it may "
                f"not describe the last run of this commit."
            )
        elif parked:
            where = f"\nfull output: {path.parent / parked}"
        elif receipt.get("output_error"):
            # Say that the output is missing rather than absent. Otherwise this
            # message reads exactly like a receipt from before the field
            # existed, and the reader spends the search this line exists to
            # save them.
            where = (
                f"\nfull output: NOT SAVED -- {receipt['output_error']}"
                f"\n  (the mechanism behind these failures was not recorded; "
                f"re-running the sweep is the only way to get it back)"
            )
        else:
            where = ""
        # A receipt whose streams were lost says "no counts" for a reason that
        # has nothing to do with the suite, and the reader of a red gate is
        # about to go looking for a failing test it does not name. Put the
        # reason next to the emptiness it explains rather than leaving it in
        # the json for somebody who already stopped reading.
        blind = (
            f"\nstreams: {receipt['stream_error']}"
            if receipt.get("stream_error")
            else ""
        )
        print(
            f"sweep of {commit[:12]} was red: {summary}, exit "
            f"{receipt.get('exit_code')}\n  {failures}\n"
            f"command: {receipt.get('command')}{blind}{where}",
            file=sys.stderr,
        )
        return 1

    # A green verdict still passes -- the sweep judged the tree and found
    # nothing wrong, and a bookkeeping failure beside it does not change that.
    # But it is said out loud rather than swallowed: the file it is about is
    # sitting in the receipts directory looking like this sweep's output.
    if receipt.get("output_error"):
        print(f"WARNING: {receipt['output_error']}", file=sys.stderr)
    if receipt.get("stream_error"):
        print(f"WARNING: {receipt['stream_error']}", file=sys.stderr)
    note = known_failures_note(receipt)
    print(
        f"sweep of {args.branch} tip {commit[:12]} green: {summary} "
        f"in {receipt.get('seconds')}s"
        + (f"\n  {note}" if note else "")
        + f"\ncommand: {receipt.get('command')}\n"
        f"swept by {receipt.get('session')} at {receipt.get('finished_at')}"
        f"{via}"
    )
    return 0


def _shard_arg(text: str) -> "tuple[int, int]":
    match = re.fullmatch(r"(\d+)/(\d+)", text.strip())
    if not match or not 0 <= int(match.group(1)) < int(match.group(2)):
        raise argparse.ArgumentTypeError("expected I/K with 0 <= I < K, e.g. 0/4")
    return int(match.group(1)), int(match.group(2))


def cmd_assemble(args) -> int:
    repo = (args.repo or Path(".")).resolve()
    try:
        commit = _git(repo, "rev-parse", args.branch)
        dest, receipt = assemble(repo, commit, args.shards, args.receipts)
    except (LookupError, ValueError) as exc:
        print(f"cannot tell: {exc}", file=sys.stderr)
        return CANNOT_TELL
    summary = ", ".join(f"{v} {k}" for k, v in sorted(receipt["counts"].items())) or "no counts"
    missing = receipt.get("incomplete")
    note = known_failures_note(receipt)
    print(f"receipt: {dest}\n  {summary} from {args.shards} shard(s)"
          + (f"; shards never run: {missing}" if missing else "")
          + (f"\n  {note}" if note else ""))
    return 0 if is_green(receipt) else 1


def main(argv: Optional[list] = None) -> int:
    # This process's own stdout/stderr keep whatever codec the console gave
    # them (cp949 on this machine); only the error handler changes, so a
    # replacement character the suite's output already carries (from the
    # child's errors="replace" decode above) gets re-encoded as '?' instead
    # of raising and killing the run before the receipt is written. The
    # child subprocess's environment (grant.child_env()) is untouched --
    # this reconfigure never reaches it.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(prog="sweep", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="mode", required=True)

    for name, help_text in (
        ("run", "run the full suite and write a receipt (for a subagent)"),
        (
            "check",
            "pass only if a green receipt exists for the branch tip (for a gate)",
        ),
    ):
        p = sub.add_parser(name, help=help_text)
        # The working directory, and deliberately NOT the session's checkout.
        # Three gates under tools/ resolve this through
        # ``cflow.checkout.own_checkout`` instead (changed_tests, landed_check,
        # merge_ready), and the hole here looks like the fourth. It is not
        # (claunch-7sj.1).
        #
        # ``run`` sweeps the tree it is standing in -- ``cmd_run`` says so and
        # refuses when HEAD is not --branch -- and the whole point of the
        # design is that the tree is a scratch worktree detached at the tip,
        # which is neither the session's checkout nor the run's. Measured
        # 2026-09-22: the leader's sweep ran in C:/cl-sweep-93 (detached at
        # d5461356) while its session's recorded cwd was the main checkout,
        # which held an uncommitted path at that moment. ``own_checkout``
        # prefers the session over the working directory, so it would have
        # aimed the sweep at the main checkout -- the "master plus whatever is
        # lying around" receipt that ``cmd_run``'s refusal exists to stop.
        #
        # ``check`` reads a receipt keyed by ``repo_key`` (--git-common-dir)
        # and resolves --branch through shared refs, so every worktree of this
        # repository answers identically and there is nothing for the lookup
        # to correct.
        p.add_argument(
            "--repo",
            type=Path,
            default=None,
            help=(
                "the checkout to work in (default: the working directory). "
                "For 'run' this is the tree the suite executes in, so point "
                "it at a clean checkout of --branch."
            ),
        )
        p.add_argument("--branch", default="master")
        p.add_argument(
            "--receipts",
            type=Path,
            default=None,
            help="override the receipt root (tests)",
        )
        if name == "check":
            p.add_argument(
                "--merged-env",
                default=None,
                metavar="NAME",
                help=(
                    "read the repository from the JSON record in environment "
                    "variable NAME (its 'repo' field, an absolute path) "
                    "instead of --repo; exit 2 when the record is missing. "
                    "improv-leader-v2's sweep verify passes CFLOW_DATA_MERGED"
                ),
            )
        if name == "run":
            p.add_argument("--priority", type=int, default=0,
                           help="test window priority (negative: background, default: 0)")
            p.add_argument(
                "--command", default=None, help="sweep command (default: this repo's)"
            )
            p.add_argument(
                "--allow-dirty",
                action="store_true",
                help="sweep anyway, and mark the receipt untrusted",
            )
            p.add_argument(
                "--shard", type=_shard_arg, default=None, metavar="I/K",
                help="run only shard I of K (0-based) and file a shard receipt "
                     "instead of the commit receipt; 'assemble' joins them",
            )
    p = sub.add_parser("assemble", help="file the commit receipt from its K shard receipts")
    p.add_argument("--repo", type=Path, default=None)
    p.add_argument("--branch", default="master")
    p.add_argument("--receipts", type=Path, default=None, help="override the receipt root (tests)")
    p.add_argument("--shards", type=int, default=DEFAULT_SHARDS)

    args = ap.parse_args(argv)
    if args.mode == "assemble":
        return cmd_assemble(args)
    return cmd_run(args) if args.mode == "run" else cmd_check(args)


if __name__ == "__main__":
    raise SystemExit(main())
