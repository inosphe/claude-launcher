"""Which tests the cheaper test tiers leave to the full sweep.

The suite is run at three depths (the policy and the reasons are in
``CLAUDE.md``, section "테스트 계층"):

* **T0** -- the targeted run of ``tools/changed_tests.py`` while working.
* **T1** -- the same targeted run on the merge preview, before landing.
* **T2** -- the full sweep after landing: every collected test except the
  browser harnesses, ``-m`` :data:`SWEEP_EXPR`.

T0 and T1 drop the slow tail; T2 keeps it and drops only ``browser``, whose
harnesses the delayed sweep judges after landing with
``tools/browser_job.py --post-landing`` (claunch-x221m, user decision
d-browser). The tail is one marker, :data:`TAIL_MARKER`, so one expression is
the whole difference between T0/T1 and T2, and a test can only be in the tail
or not. The one test set left out of both is ``browser``, and the
post-landing job is the run that covers it.

:data:`TAIL_MARKER` is not written on tests. ``tests/conftest.py`` adds it to
every item that carries one of :data:`SOURCE_MARKERS`, which are the markers a
test author writes for the reason the test is slow. Adding a source marker is
how a test joins the tail; ``tests/test_test_tiers.py`` pins that the two stay
consistent and that tail plus core is the whole collection.
"""

from __future__ import annotations

import re
from typing import Iterable

#: Selects the tail. T2 does not use it.
TAIL_MARKER = "slow_tail"

#: Markers a test author writes; each one makes the test part of the tail.
SOURCE_MARKERS = ("worktree", "slow_shim", "browser")

#: The ``-m`` expression T0 and T1 pass to pytest.
CORE_EXPR = f"not {TAIL_MARKER}"

#: The source marker of the browser harnesses. Their verdict flips between
#: runs on this machine (a 15s ``waitForFunction`` budget, cause unknown), so
#: no landing run judges with them: they are judged by
#: ``tools/browser_job.py`` over repeats instead (claunch-ry8in).
BROWSER_MARKER = "browser"

#: The ``-m`` expression of a run that lifts the tail (``--with-tail``, a
#: harness promotion, ``full``). Every landing run of ``changed_tests`` passes
#: either this or :data:`CORE_EXPR` -- never no ``-m`` at all -- so a lifted
#: tail brings ``worktree`` and ``slow_shim`` back and leaves ``browser`` to
#: the separate job. T2 (the sweep) passes :data:`SWEEP_EXPR`, which has the
#: same value and its own name: the two answer different questions.
LIFTED_EXPR = f"not {BROWSER_MARKER}"

#: Every ``-m`` expression a landing run may carry.
LANDING_EXPRS = (CORE_EXPR, LIFTED_EXPR)

#: The tail a promoted sampling run adds to its sample in full: what
#: :data:`LIFTED_EXPR` brings back over :data:`CORE_EXPR`. Used for
#: collection only (``changed_tests.collect_nodeids``), never as a run's
#: ``-m`` -- the run itself passes :data:`LIFTED_EXPR` (claunch-3j2lj.1).
PROMOTED_TAIL_EXPR = f"{TAIL_MARKER} and not {BROWSER_MARKER}"

#: What a landing receipt says about the browser tier. ``required`` is filled
#: per change by :func:`browser_record`.
BROWSER_NOT_RUN_REASON = "separate job"
BROWSER_JOB = "tools/browser_job.py"
#: The command that runs the job by hand (a development check). Landing no
#: longer waits for it: the delayed sweep runs ``--post-landing`` on the landed
#: tip (claunch-rq1x6).
BROWSER_JOB_COMMAND = f"uv run --no-sync python {BROWSER_JOB}"

#: The ``-m`` expression of T2, ``tools/sweep.py``'s batch sweep
#: (claunch-x221m). It keeps the tail and drops ``browser``: the sweep ran
#: every harness with a 15 s budget and up to three retries, and the delayed
#: sweep then ran the same harnesses again on the same tip with
#: ``tools/browser_job.py --post-landing`` (claunch-nn4sa measured 287-462 s
#: of one shard spent on them, and every one of four sweeps failed on a
#: harness). The post-landing job is now the only run that judges them.
SWEEP_EXPR = f"not {BROWSER_MARKER}"

#: The command that judges the harnesses a sweep leaves out.
BROWSER_POST_LANDING = f"{BROWSER_JOB} --post-landing"


def sweep_browser_record(command: str) -> dict:
    """The sweep receipt's ``browser`` field for a run of ``command``.

    ``excluded`` is true when the command carries ``-m "<SWEEP_EXPR>"``. A
    receipt that says so must not be read as "every test ran": the browser
    harnesses are judged by :data:`BROWSER_POST_LANDING` on the landed tip.
    A command without the expression (``--command`` given by hand) records
    ``excluded: false`` and no judge.
    """
    excluded = bool(re.search(
        rf"(?<!\S)-m\s+([\"']){re.escape(SWEEP_EXPR)}\1(?=\s|$)", command or ""))
    return {
        "excluded": excluded,
        "expr": SWEEP_EXPR if excluded else None,
        "judged_by": BROWSER_POST_LANDING if excluded else None,
    }


#: How a promoted run spells itself in the receipt key. A run that lifted the
#: tail and one that left it must never answer for each other, and the file
#: name is the only thing that stops them: the selection is the same.
TAIL_VARIANT = "tail"

#: Changed paths that mean the browser harnesses were touched. A change here
#: may break a harness that ``CORE_EXPR`` removes from the run, so the run
#: promotes its own tail (claunch-swoah) -- minus ``browser``, which the run
#: leaves to ``tools/browser_job.py`` (claunch-ry8in), run after landing
#: (claunch-rq1x6).
#:
#: The three entries are the pairing ``changed_tests.EXPLICIT_GUARDS`` already
#: encodes -- the harnesses themselves, the static assets they boot, and the
#: module that runs them -- read from the other side. That table answers
#: "which module covers this file"; this answers "does this change make the
#: tail a part of the answer".
#:
#: Cost: a promoted ``sampling`` run keeps sampling (claunch-3j2lj.1): it
#: runs the sample of the selection's core tests plus every tail test of the
#: selection, then the second pass if the first is red. A promoted
#: ``partial`` run, and ``--with-tail`` in any mode, run the whole selection
#: with its tail, and the condition only decides whether that is paid. The counts are **not** written here because they
#: follow ``BROWSER_CHECKS`` -- a round that adds a harness moves them, and a
#: number parked in a comment goes stale silently. Within this one round master
#: added two harnesses (86 -> 89), and a receipt's ``tail_counts`` is the place
#: that measures the run instead of this prose. What holds regardless: the
#: topology module alone holds one tail test per harness (all
#: ``test_browser_harness``), and the widest selection (``app.js``, 30 modules)
#: is that plus 5 slow tests in other modules that the global ``-m`` drags in.
HARNESS_PATHS = (
    "tests/web/",
    "src/claude_launcher/web/static/",
    "tests/test_web_topology.py",
)


def landing_expr(with_tail: bool) -> str:
    """The ``-m`` a landing run passes: the core, or the tail minus browser."""
    return LIFTED_EXPR if with_tail else CORE_EXPR


def browser_record(paths: Iterable[str] | None) -> dict:
    """The receipt's ``browser`` field: never run here, and whether it was owed.

    ``required`` is :func:`promotes_tail` of the change -- the change reaches
    the harnesses, and the delayed sweep's post-landing run of
    ``tools/browser_job.py`` judges them on the landed tip (claunch-rq1x6);
    nothing waits for it before landing. ``None`` when the caller does not
    know the change (not ``False``: that would say "no harness was touched").
    """
    return {
        "run": False,
        "reason": BROWSER_NOT_RUN_REASON,
        "required": None if paths is None else promotes_tail(paths),
        "job": BROWSER_JOB,
        "command": BROWSER_JOB_COMMAND,
    }


def is_tail(marker_names: Iterable[str]) -> bool:
    """True when a test with these marker names belongs to the tail."""
    names = set(marker_names)
    return TAIL_MARKER in names or any(m in names for m in SOURCE_MARKERS)


def promotes_tail(paths: Iterable[str]) -> bool:
    """True when this change reaches the browser harnesses.

    A promotion is a property of the *change*, not of the markers: the marker
    still says the test is slow, and the tail is still what T0 and T1 leave to
    the sweep. What changes is that a round which edited a harness cannot
    answer "the harnesses were not run" with a green -- the green would be
    about the 296 tests that were left after the 86 that matter were removed
    (claunch-swoah, measured on claunch-q72iy's round: T0 green, harness red).

    Since claunch-ry8in the promoted run passes :data:`LIFTED_EXPR`, so it
    lifts ``worktree`` and ``slow_shim`` and still leaves ``browser`` out: the
    harnesses' verdict flips between runs here, and one run deciding a landing
    gate let a flake block (or pass) a merge. The same answer now sets the
    receipt's ``browser.required`` (:func:`browser_record`), which says the
    change owes a ``tools/browser_job.py`` run instead.

    Paths are repository-relative and slash-separated, as ``changed_tests``
    gets them from git.
    """
    for path in paths:
        rel = path.strip().replace("\\", "/")
        for prefix in HARNESS_PATHS:
            if rel == prefix or rel.startswith(prefix):
                return True
    return False
