"""``tools/beads_edge_tally.py`` asks about every row (claunch-nw6b1).

The measurement it replaces (``edges=121``) could not be reproduced once
its script was gone, and the most likely mistake in such a script is the
very defect being measured: choosing the rows to ask by
``dependency_count``, which bd fills from ``blocks`` alone. These pin the
part of the tool that decides whom to ask.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "beads_edge_tally.py"


@pytest.fixture(scope="module")
def tally():
    spec = importlib.util.spec_from_file_location("beads_edge_tally", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_every_row_is_scanned_whatever_its_dependency_count(tally):
    rows = [
        {"id": "a", "dependency_count": 0, "status": "closed"},
        {"id": "b", "dependency_count": 3, "status": "open"},
        {"id": "c", "status": "in_progress"},
    ]
    assert tally.scan_ids(rows) == ["a", "b", "c"]


def test_chunks_never_exceed_what_bd_accepts(tally):
    ids = [str(i) for i in range(301)]
    parts = tally.chunks(ids)
    assert [len(p) for p in parts] == [100, 100, 100, 1]
    assert [i for p in parts for i in p] == ids
    assert tally.BATCH == 100


def test_source_edges_read_every_type(tally):
    lines = [
        '{"id": "a", "dependencies": [{"issue_id": "a", "depends_on_id": "b", "type": "parent-child"},'
        ' {"issue_id": "a", "depends_on_id": "c", "type": "related"}]}',
        "",
        '{"id": "b", "dependencies": [{"issue_id": "b", "depends_on_id": "c", "type": "blocks"}]}',
        '{"id": "c"}',
    ]
    edges = tally.source_edges(lines)
    assert tally.by_type(edges) == {"blocks": 1, "parent-child": 1, "related": 1}
