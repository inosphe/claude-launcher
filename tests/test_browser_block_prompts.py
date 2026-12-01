"""No workflow waits for the browser job before landing (claunch-rq1x6).

``merge_ready`` used to answer ``6`` (``BROWSER_BLOCKED``) for a branch that
reached the browser harnesses without a passing browser job receipt, and the
workflows carried that block: the worker ran ``tools/browser_job.py`` and took
a skip to a person, the leaders and the merge procedure handed the
``BROWSER SKIPPED @ <tip>:`` marker on as ``--browser-skip``. The user decided
(th-19b1e5) that the job must not hold up a workflow: the delayed sweep runs
it after landing, and a harness that regressed is reported to the leader. While
a harness's verdict still changes from run to run (cause unknown), that report
opens no fix issue (claunch-kyyyf, user decision d-regressed; re-enabling is
claunch-ayxtq). These tests pin that no prompt still describes the old block.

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
from claude_launcher import prompt_packs
from claude_launcher.cflow2 import frontend, layers

WORKFLOWS = Path(claude_launcher.__file__).parent / "workflows"
GATED = [
    "v2/improv-worker-v2.yaml",
    "v2/improv-leader-v2.yaml",
    "improv-leader.yaml",
    "improv-worker.yaml",
    "merge.yaml",
]


def _strings(node) -> Iterator[str]:
    if isinstance(node, str):
        yield re.sub(r"\s+", " ", node)
    elif isinstance(node, dict):
        for value in node.values():
            yield from _strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _strings(value)


def _walk(node) -> Iterator[dict]:
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def _doc(rel: str):
    return yaml.safe_load((WORKFLOWS / rel).read_text(encoding="utf-8"))


@pytest.mark.parametrize("rel", GATED)
def test_no_prompt_carries_the_landing_browser_block(rel):
    text = "\n".join(_strings(_doc(rel)))
    for gone in ("--browser-skip", "BROWSER SKIPPED @", "blocked: browser job",
                 "BROWSER JOB @", "browser_blocked"):
        assert gone not in text, f"{rel} still says {gone!r}"


def test_the_worker_v2_has_no_browser_nodes_or_exit_six_route():
    doc = _doc("v2/improv-worker-v2.yaml")
    assert "browser-job" not in doc["nodes"] and "browser-skipped" not in doc["nodes"]
    raw = (WORKFLOWS / "v2/improv-worker-v2.yaml").read_text(encoding="utf-8")
    assert "browser-skip-gate" not in raw
    # ``6`` comes back as a *retired* code: an old checkout's gate still answers
    # it, and the one route it has is align's rebase (claunch-az237.10,
    # tests/test_merge_ready_stale_gate.py). No other node reads it.
    # align reads the gate through data.merge_gate (claunch-1uvx5.5); the
    # engine's probe in merge-measure passes 6 through as a code, unrouted.
    assert raw.count("merge_gate.code == 6") == 1
    assert "value.code == 6" not in raw
    align = next(n for n in _walk(doc["procedures"]["land"]["body"]) if n.get("id") == "align")
    retired = [b for b in align["loop"]["do"][1]["cond"] if "code == 6" in b.get("if", "")]
    assert [b["then"] for b in retired] == ["rebase"]
    assert "browser_blocked" not in doc["nodes"]["merge-ready"]["returns"]["ok"]


def test_the_worker_v2_says_where_the_harnesses_are_judged(tmp_path):
    """The targeted test step carries the test-policy section on what a targeted
    run does with the harnesses, inlined at compile time (claunch-5flfc); the
    expected text is read from the pack, not restated here."""
    path = WORKFLOWS / "v2/improv-worker-v2.yaml"
    chart = frontend.compile_file(path, resolve_include=lambda n: layers.find(n, str(tmp_path)),
                                  resolve_pack=layers.pack_resolver(str(tmp_path)))
    section = prompt_packs.sections(prompt_packs.shipped("test-policy"))["browser-not-in-targeted"]
    # the step is compiled once per measurement procedure (claunch-dkoie)
    steps = [n for nid, n in chart.nodes.items() if nid.endswith("targeted-test")]
    assert len(steps) == 2, [nid for nid in chart.nodes if nid.endswith("targeted-test")]
    for step in steps:
        assert section.text in step.get("prompt")
