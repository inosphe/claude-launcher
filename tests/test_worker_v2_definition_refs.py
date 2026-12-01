"""The definition-reference check in ``improv-worker-v2`` (claunch-kl3pv).

The post-merge sweep 0be10e30 failed five tests; four of them were tests or
harnesses that held a *definition* by name or string -- a removed prompt
phrase, a step id that moved under a new loop, two JS functions a harness
had no stub for -- while the merge that changed the definition fixed some
of its readers and not those (claunch-kfjq4.1.1). The related-surfaces
sentence and the targeted selection both connect by *file* name, so neither
reached them.

The user chose a self-check by the worker (th-dd14ab m-2cc1157a) done by a
command procedure, with the files found added to the targeted run and the
count reported (m-60b66b0d, approved in m-a522bfad). These tests pin the
``refs`` field the ``review`` step returns that count in, in the source
definition and in the compiled task.
"""

from __future__ import annotations

from pathlib import Path

import yaml

import claude_launcher
from claude_launcher.cflow2 import frontend, layers

V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-worker-v2.yaml"


def _doc() -> dict:
    return yaml.load(V2.read_text(encoding="utf-8"), Loader=frontend._Loader)


def test_the_review_step_declares_the_optional_refs_field():
    node = _doc()["nodes"]["review"]
    # optional, so a report written before this field still validates
    assert node["returns"]["ok"]["refs"] == "str?"


def test_the_compiled_review_task_carries_the_field():
    chart = layers.load("improv-worker-v2")
    # the review task is compiled once per measurement procedure
    # (tests-preview, tests-direct -- claunch-dkoie)
    reviews = [n for n in chart.nodes.values() if n.label == "review" and n.type == "task"]
    assert len(reviews) == 2, [n.id for n in reviews]
    for review in reviews:
        assert "refs" in review.get("returns")["ok"]

