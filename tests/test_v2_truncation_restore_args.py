"""claunch-trh9f.17: a v2 prompt that reads a shortened MCP answer names the
argument that restores it.

claunch-trh9f.13/.15 cut the default answers (knowledge_search bodies to 300
characters, category_items to 20 items, artifact_cleanup lists to a count,
flow_* result values to ``<elided: N chars>``). Each answer carries a note,
but a session that reads only the workflow prompt never sees that note, so the
sentence that sends it to the tool has to name the way back. These tests pin
the argument to the site: the tool's name and the argument that undoes its
cut are within one sentence-sized window of the same prompt.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import claude_launcher

V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2"

#: How far after the tool's name its restore argument may sit. The added clause
#: is one sentence, so this window fails only if the guidance moved away from
#: the site it is meant to serve.
WINDOW = 400


def _definition(name: str) -> dict:
    return yaml.safe_load((V2 / f"{name}.yaml").read_text(encoding="utf-8"))


def _prompt(name: str, node: str) -> str:
    return _definition(name)["nodes"][node]["prompt"]


def _fragment(name: str, fragment: str) -> str:
    value = _definition(name)["fragments"][fragment]
    return value["text"] if isinstance(value, dict) else value


def _windows(text: str, tool: str):
    """Every occurrence's window: a prompt names a tool several times and only
    the site that reads a shortened answer needs the argument."""
    start = 0
    while True:
        index = text.find(tool, start)
        if index < 0:
            return
        yield text[index:index + WINDOW]
        start = index + 1


def _assert_near(text: str, tool: str, argument: str) -> None:
    assert tool in text, f"{tool} is not named"
    assert any(argument in window for window in _windows(text, tool)), (
        f"no mention of {tool} names {argument!r} within {WINDOW} characters")


@pytest.mark.parametrize("definition, node, tool, argument", [
    # the search call itself: whole bodies and the page size
    ("improv-knowledge-recall-v2", "recall", "knowledge_search", "full=true"),
    # the caller reading one record's body directly
    ("improv-worker-v2", "knowledge-recall", "knowledge_search", "full=true"),
    # the cleanup plan whose long lists arrive as <name>_count
    ("improv-worker-v2", "wrapup", "artifact_cleanup", "full=true"),
    # the work-failure fallback reading a value the default reply elides
    ("improv-worker-v2", "work-salvage", "flow_status", "results="),
])
def test_the_reading_site_names_the_restore_argument(definition, node, tool, argument):
    _assert_near(_prompt(definition, node), tool, argument)


def test_the_knowledge_search_site_names_the_body_cut_and_the_limit_cap():
    prompt = _prompt("improv-knowledge-recall-v2", "recall")
    window = prompt[prompt.index("knowledge_search"):][:WINDOW]
    assert "300" in window, "the site must say how much of a body arrives"
    assert "body_chars" in window, "the whole length is named by body_chars"
    assert "최대 100" in window, "limit is capped at 100; a bigger value errors"


def test_the_category_items_count_site_reads_total_not_the_items_array():
    text = _fragment("improv-bookkeeping-common", "category-tag")
    # The counting call is the one that names node_id and descendants.
    site = text[text.index("category_items {node_id"):][:WINDOW]
    assert "total" in site
    assert "full=true" in site
    # The 20-item page makes "not in the answer" different from "not placed".
    assert "20건" in site
    assert "미배치로 단정하지 않는다" in site
