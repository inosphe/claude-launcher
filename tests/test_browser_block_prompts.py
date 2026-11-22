"""Every reader of ``merge_ready`` knows what exit 6 means (claunch-ry8in.3.1).

``merge_ready`` answers ``6`` (``BROWSER_BLOCKED``) when a branch reaching
the browser harnesses has no passing browser job receipt for its tip tree.
Neither re-measuring nor rebasing clears that, so a prompt that reads 6 as
``1`` sends the candidate round the wrong loop. The leaders and the merge
procedure must hand the issue's ``BROWSER SKIPPED @ <tip>:`` marker on as
``--browser-skip`` (the gate does not read the board); the v1 worker must
run the job and take a skip to a person.

The prompts are read as their instruction strings with whitespace folded:
block scalars wrap mid-phrase, so a raw substring check misses.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterator

import pytest
import yaml

import claude_launcher

WORKFLOWS = Path(claude_launcher.__file__).parent / "workflows"


def _strings(node) -> Iterator[str]:
    if isinstance(node, str):
        yield re.sub(r"\s+", " ", node)
    elif isinstance(node, dict):
        for value in node.values():
            yield from _strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _strings(value)


def _prompt_naming(rel: str, *needles: str) -> str:
    doc = yaml.safe_load((WORKFLOWS / rel).read_text(encoding="utf-8"))
    hits = [s for s in _strings(doc) if all(n in s for n in needles)]
    assert hits, f"{rel}: no prompt names all of {needles}"
    return hits[0]


@pytest.mark.parametrize("rel", [
    "v2/improv-leader-v2.yaml",
    "improv-leader.yaml",
    "merge.yaml",
])
def test_a_merging_prompt_passes_the_skip_marker_on(rel):
    text = _prompt_naming(rel, "tools/merge_ready.py", "BROWSER SKIPPED @")
    assert '--browser-skip "<사유>"' in text
    assert "blocked: browser job" in text
    assert "tools/browser_job.py" in text


@pytest.mark.parametrize("rel", ["v2/improv-leader-v2.yaml", "improv-leader.yaml"])
def test_a_leader_does_not_read_six_as_remeasure(rel):
    text = _prompt_naming(rel, "tools/merge_ready.py", "BROWSER SKIPPED @")
    assert "1로 읽어" in text


def test_the_v1_worker_runs_the_job_and_takes_a_skip_to_a_person():
    text = _prompt_naming("improv-worker.yaml", "tools/merge_ready.py", "browser blocked(6)")
    assert "uv run --no-sync python tools/browser_job.py" in text
    assert "BROWSER SKIPPED @ <tip 전체 해시>:" in text
    # landed(5) in the same step also says request_goto; this one goes on.
    assert "`request_goto`에 `step: reviewer-ensure`" in text
    assert "skip을 스스로 정하지 않는다" in text
