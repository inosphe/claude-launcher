"""claunch-trh9f.17: the arguments a shortened MCP answer is restored with.

The v2 prompts now name these arguments where a whole body or a whole list is
needed (knowledge_search ``full=true``/``limit``, category_items
``full=true``/``limit``, artifact_cleanup ``full=true``, flow_status
``results=[...]``). A prompt sentence is prose and is not asserted here
(test-policy, claunch-3rngj): what can go wrong underneath it is that the
argument it sends a reader to stops existing, or keeps a cap the prompt names
wrongly. So each test reads the tool's own schema and the cut constants the
prompt cites.

claunch-trh9f.15 cut the answers (``knowledge_mcp.BODY_BRIEF``,
``category_mcp.ITEMS_DEFAULT``/``REASON_BRIEF``, ``artifact_cleanup_mcp.LIST_BRIEF``);
removing the way back, or moving a cap without the prompt, is what these pin.
"""
from __future__ import annotations

import pytest

from claude_launcher import artifact_cleanup_mcp, category_mcp, knowledge_mcp
from claude_launcher.cflow2 import mcp as cflow_mcp


def _schema(module, name: str) -> dict:
    for tool in module.TOOLS:
        if tool["name"] == name:
            return tool["inputSchema"]
    raise AssertionError(f"{name} is not declared in {module.__name__}")


@pytest.mark.parametrize("module, name", [
    (knowledge_mcp, "knowledge_search"),
    (category_mcp, "category_items"),
    (artifact_cleanup_mcp, "artifact_cleanup"),
    (cflow_mcp, "flow_status"),
])
def test_the_tool_takes_full(module, name):
    """Every shortened answer's way back is ``full``; the prompt names it."""
    assert "full" in _schema(module, name)["properties"]


def test_knowledge_search_limit_is_capped_at_100():
    """The knowledge_search site tells the reader ``limit`` is at most 100."""
    limit = _schema(knowledge_mcp, "knowledge_search")["properties"]["limit"]
    assert limit["maximum"] == 100
    assert limit["minimum"] == 1


def test_category_items_limit_has_no_upper_bound():
    """The category_items site says "limit raises the page" and names no cap:
    the schema must not grow one, which would reject a larger page it promises."""
    limit = _schema(category_mcp, "category_items")["properties"]["limit"]
    assert limit["minimum"] == 1
    assert "maximum" not in limit


def test_flow_status_takes_results_for_an_elided_value():
    """The work-failure fallback reads one result whole with results=[key]."""
    assert "results" in _schema(cflow_mcp, "flow_status")["properties"]


def test_the_cut_constants_are_the_ones_the_prompts_name():
    """The prompts cite 300 characters, 20 items/120-character reasons and a
    10-entry list; these are the constants those sentences are about."""
    assert knowledge_mcp.BODY_BRIEF == 300
    assert (category_mcp.ITEMS_DEFAULT, category_mcp.REASON_BRIEF) == (20, 120)
    assert artifact_cleanup_mcp.LIST_BRIEF == 10
