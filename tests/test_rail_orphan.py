"""The rail marks a top-level row whose parent is gone (claunch-ikiys).

``railOrphanOf`` in app.js draws it off the daemon's marks: ``orphan_of`` (the
parent's record was removed) or ``parent_not_listed`` with ``parent_state``
(the parent is outside the poll's scope and why, claunch-pxir7.2). The page
no longer judges a parent against the rows it happens to hold. The function
is lifted out of app.js and run under node.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1] / "src/claude_launcher/web/static/app.js"


def _source() -> str:
    text = APP.read_text(encoding="utf-8")
    match = re.search(r"^function railOrphanOf\(.*?^}\n", text, re.S | re.M)
    assert match, "railOrphanOf is missing from app.js"
    return match.group(0)


def _run(cases):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    script = _source() + (
        "const cases = " + json.dumps(cases) + ";\n"
        "console.log(JSON.stringify(cases.map((s) => railOrphanOf(s))));\n"
    )
    out = subprocess.run([node, "-e", script], capture_output=True, text=True,
                         check=True)
    return json.loads(out.stdout)


def test_orphan_rows_name_the_parent_they_lost():
    removed, archived, exited, other, filtered, root, unmarked = _run([
        {"name": "kid", "parent": None, "orphan_of": "gone"},
        {"name": "kid", "parent": "old", "parent_not_listed": "old",
         "parent_state": "archived"},
        {"name": "kid", "parent": "done", "parent_not_listed": "done",
         "parent_state": "exited"},
        {"name": "kid", "parent": "far", "parent_not_listed": "far",
         "parent_state": "other-project"},
        {"name": "kid", "parent": "hid", "parent_not_listed": "hid",
         "parent_state": "filtered"},
        {"name": "solo", "parent": None},
        # a parent named by the record but not marked is in scope: the page
        # does not judge it against the rows it holds
        {"name": "kid", "parent": "lead"},
    ])
    assert removed == {"parent": "gone", "title": "orphan: parent gone was removed"}
    assert archived == {"parent": "old", "title":
                        "orphan: parent old is archived (not among the current sessions)"}
    assert exited == {"parent": "done", "title":
                      "orphan: parent done has exited (not among the listed sessions)"}
    assert other == {"parent": "far", "title": "orphan: parent far is in another project"}
    # left out only by a mesh/name filter: the parent exists
    assert filtered is None
    assert root is None
    assert unmarked is None


def test_the_row_builder_draws_the_tag_only_at_the_top_level():
    text = APP.read_text(encoding="utf-8")
    assert "const orphan = !depth && typeof railOrphanOf === \"function\"" in text
    # the daemon's marks decide it; the page keeps no name set of its own
    assert "railOrphanOf(s)" in text
    assert "railKnownNames" not in text
    assert "head.append(label, ...(orphanTag ? [orphanTag] : []), keys," in text


def test_the_rail_poll_carries_the_orphan_mark():
    """A field left out of RAIL_FIELDS never reaches the dashboard."""
    from claude_launcher.daemon import api

    assert "orphan_of" in api.RAIL_FIELDS
    for key in ("parent_not_listed", "parent_state", "parent_off_page"):
        assert key in api.RAIL_FIELDS
