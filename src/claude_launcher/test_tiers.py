"""Which tests the cheaper test tiers leave to the full sweep.

The suite is run at three depths (the policy and the reasons are in
``CLAUDE.md``, section "테스트 계층"):

* **T0** -- the targeted run of ``tools/changed_tests.py`` while working.
* **T1** -- the same targeted run on the merge preview, before landing.
* **T2** -- the full sweep after landing: every collected test, no ``-m``.

T0 and T1 drop the slow tail; T2 never filters. The tail is one marker,
:data:`TAIL_MARKER`, so one expression is the whole difference between the
tiers and a test can only be in the tail or not -- there is no third state in
which a test is excluded from the cheap tiers and also from the sweep.

:data:`TAIL_MARKER` is not written on tests. ``tests/conftest.py`` adds it to
every item that carries one of :data:`SOURCE_MARKERS`, which are the markers a
test author writes for the reason the test is slow. Adding a source marker is
how a test joins the tail; ``tests/test_test_tiers.py`` pins that the two stay
consistent and that tail plus core is the whole collection.
"""

from __future__ import annotations

from typing import Iterable

#: Selects the tail. T2 does not use it.
TAIL_MARKER = "slow_tail"

#: Markers a test author writes; each one makes the test part of the tail.
SOURCE_MARKERS = ("worktree", "slow_shim", "browser")

#: The ``-m`` expression T0 and T1 pass to pytest.
CORE_EXPR = f"not {TAIL_MARKER}"

#: How a promoted run spells itself in the receipt key. A run that lifted the
#: tail and one that left it must never answer for each other, and the file
#: name is the only thing that stops them: the selection is the same.
TAIL_VARIANT = "tail"

#: Changed paths that mean the browser harnesses were touched. A change here
#: may break a harness that ``CORE_EXPR`` removes from the run, so the run
#: promotes its own tail (claunch-swoah).
#:
#: The three entries are the pairing ``changed_tests.EXPLICIT_GUARDS`` already
#: encodes -- the harnesses themselves, the static assets they boot, and the
#: module that runs them -- read from the other side. That table answers
#: "which module covers this file"; this answers "does this change make the
#: tail a part of the answer".
#:
#: Cost: promoting costs what the selection costs, and the condition only
#: decides whether it is paid. The counts are **not** written here because they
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

    Paths are repository-relative and slash-separated, as ``changed_tests``
    gets them from git.
    """
    for path in paths:
        rel = path.strip().replace("\\", "/")
        for prefix in HARNESS_PATHS:
            if rel == prefix or rel.startswith(prefix):
                return True
    return False
