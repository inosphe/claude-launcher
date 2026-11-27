"""The board's ``list --json`` has no single envelope, so nothing may assume one.

``claunch beads list --json`` is a passthrough of whatever the board binary
prints. ``br`` wraps the rows in ``{"issues": [...]}``; ``bd`` prints a bare
array. A workflow that hard-codes either shape works on one backend and dies
on the other — and the failure is a ``TypeError`` in the middle of a piped
one-liner, not a refused command, so it is found by whoever happens to run it.

The workflows therefore read the payload through one shape-agnostic form, and
this test pins both halves: that the form yields the same rows for both
envelopes, and that the one-shape spelling does not come back into the
bundled workflow text.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

WORKFLOWS = Path(__file__).resolve().parents[1] / "src" / "claude_launcher" / "workflows"

#: Every bundled workflow. The read side is checked across all of them, not only
#: the two that carry the scripts today: a new one added tomorrow with the same
#: one-shape spelling must turn this red, not slip in because nobody listed it.
WORKFLOW_FILES = tuple(sorted(WORKFLOWS.rglob("*.yaml")))

ROWS = [
    {"id": "a", "created_by": "me", "assignee": None, "status": "open", "issue_type": "task"},
    {"id": "b", "created_by": "other", "assignee": None, "status": "closed", "issue_type": "task"},
    {"id": "c", "created_by": "other", "assignee": "me", "status": "open", "issue_type": "doc"},
]

DICT_ENVELOPE = {"issues": ROWS, "total": len(ROWS), "limit": 0, "offset": 0,
                 "has_more": False}
BARE_ARRAY = ROWS


def _listing_scripts(path: Path) -> list[str]:
    """The ``python -c`` bodies this file feeds from ``beads list --json``.

    Only a *listing* has the ambiguous envelope. ``show --json`` and
    ``ready --json`` are bare arrays on both backends, so a script reading one
    of those is correct as it stands and must not be forced into the
    shape-agnostic form — widening the check to "any script that reads stdin"
    would turn a correct file red and teach the next reader to ignore this test.

    The feeding command is read from the 400 characters before the script, with
    the block scalar's line breaks folded into single spaces the way YAML folds
    them — the shell never sees the source newlines.

    The 400-character window is a judgement with two known edges, neither of
    which the bundled workflows currently hit:

    * ``beads list --json | jq … | python -c`` — a second pipe between the
      listing and the script — is *not* recognised, so that script goes
      unchecked and the test is silently narrower than it looks.
    * A ``beads list … --json |`` belonging to an *earlier* command can still
      sit inside the window, so a script reading a different input would be
      judged a listing script and turned red.

    The two edges do not fail the same way. The second turns red. The first
    does *not* signal on its own: the count floor below catches it only when an
    intermediate pipe replaces one of the four sites this test was written for.
    A *new* script that pipes through an intermediate command leaves the count
    at four and is skipped without a word — so if a workflow starts piping
    through one, this window has to be widened by hand.
    """
    text = path.read_text(encoding="utf-8")
    scripts = []
    for match in re.finditer(r'python -c "(.*?)"', text, re.S):
        # The command that feeds this script: the text between the previous
        # backtick/newline-delimited command boundary and the pipe.
        back = " ".join(text[max(0, match.start() - 400):match.start()].split())
        if not re.search(r"beads\s+list\b[^|]*--json\s*\|\s*[^|]*$", back):
            continue
        script = match.group(1)
        lines = [ln.strip() for ln in script.splitlines()]
        scripts.append(" ".join(n for n in lines if n))
    return scripts


def _run(script: str, payload) -> list:
    env = dict(os.environ, CLAUNCH_SESSION="me")
    proc = subprocess.run(
        [sys.executable, "-c", script],
        input=json.dumps(payload), capture_output=True, text=True, env=env,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_every_board_listing_reads_both_envelope_shapes():
    """A listing script must give the same rows for a dict and for an array."""
    found = {path: _listing_scripts(path) for path in WORKFLOW_FILES}
    found = {path: scripts for path, scripts in found.items() if scripts}

    # The four sites this test was written for. If the way the workflows reach
    # the board changes, this is what says so instead of the test going quietly
    # vacuous.
    assert sum(len(s) for s in found.values()) >= 4, (
        "no board-listing script found in any workflow — did they move?"
    )

    for path, scripts in found.items():
        for script in scripts:
            assert _run(script, DICT_ENVELOPE) == _run(script, BARE_ARRAY), (
                f"{path.name}: this script reads one envelope shape only:\n{script}"
            )


def test_no_workflow_hard_codes_one_envelope():
    """The one-shape spelling is the regression this whole file exists for.

    Every case runs in one loop and every failing case is reported
    (claunch-ucp1l: the cases take the same branch and differ only in input)."""
    cases = list(WORKFLOW_FILES)
    assert cases, "no cases collected -- did the source move?"
    failures = []
    for path in cases:
        try:
            _check_no_workflow_hard_codes_one_envelope(path)
        except AssertionError as exc:
            failures.append(f"{path!r}: {exc}")
    assert not failures, "\n\n".join(failures)


def _check_no_workflow_hard_codes_one_envelope(path: Path):
    text = path.read_text(encoding="utf-8")
    offenders = [
        line for line in text.splitlines()
        if re.search(r"json\.load\(sys\.stdin\)\s*\[\s*['\"]issues['\"]\s*\]", line)
    ]
    assert not offenders, (
        f"{path.name}: read the listing through the shape-agnostic form "
        f"(d = d.get('issues', []) if isinstance(d, dict) else d):\n"
        + "\n".join(offenders)
    )
