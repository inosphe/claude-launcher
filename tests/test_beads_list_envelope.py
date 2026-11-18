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

#: Every bundled workflow that reads a board listing over a pipe.
WORKFLOW_FILES = (
    WORKFLOWS / "improv-worker.yaml",
    WORKFLOWS / "v2" / "improv-worker-v2.yaml",
)

ROWS = [
    {"id": "a", "created_by": "me", "assignee": None, "status": "open", "issue_type": "task"},
    {"id": "b", "created_by": "other", "assignee": None, "status": "closed", "issue_type": "task"},
    {"id": "c", "created_by": "other", "assignee": "me", "status": "open", "issue_type": "doc"},
]

DICT_ENVELOPE = {"issues": ROWS, "total": len(ROWS), "limit": 0, "offset": 0,
                 "has_more": False}
BARE_ARRAY = ROWS


def _inline_scripts(path: Path) -> list[str]:
    """The ``python -c "..."`` bodies the workflow text hands to a shell.

    The commands live in YAML block scalars, and YAML folds a block's line
    breaks into single spaces. The text is folded the same way here before it
    is matched, so what this hands to a shell is what the workflow hands to a
    shell — the newlines in the source are not Python's newlines.
    """
    text = path.read_text(encoding="utf-8")
    scripts = []
    for script in re.findall(r'python -c "(.*?)"', text, re.S):
        folded = " ".join(script.split())
        lines = [ln.strip() for ln in script.splitlines()]
        scripts.append(" ".join(n for n in lines if n) or folded)
    return scripts



def _run(script: str, payload) -> list:
    env = dict(os.environ, CLAUNCH_SESSION="me")
    proc = subprocess.run(
        [sys.executable, "-c", script],
        input=json.dumps(payload), capture_output=True, text=True, env=env,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.parametrize("path", WORKFLOW_FILES, ids=lambda p: p.name)
def test_every_board_listing_reads_both_envelope_shapes(path: Path):
    """A listing script must give the same rows for a dict and for an array."""
    scripts = [s for s in _inline_scripts(path) if "json.load(sys.stdin)" in s]
    assert scripts, f"{path.name}: no board-listing script found — did they move?"

    for script in scripts:
        assert _run(script, DICT_ENVELOPE) == _run(script, BARE_ARRAY), (
            f"{path.name}: this script reads one envelope shape only:\n{script}"
        )


@pytest.mark.parametrize("path", WORKFLOW_FILES, ids=lambda p: p.name)
def test_no_workflow_hard_codes_one_envelope(path: Path):
    """The one-shape spelling is the regression this whole file exists for."""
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


def test_the_prompt_pack_names_both_shapes():
    """The pack is where a session is taught to read the board; it must say so."""
    pack = (Path(__file__).resolve().parents[1] / "src" / "claude_launcher"
            / "prompt_packs" / "beads.md").read_text(encoding="utf-8")
    assert "isinstance(d, dict)" in pack
    assert "맨 배열" in pack
