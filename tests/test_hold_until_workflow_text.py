"""The workflow canon names what the code reads for ``HOLD-UNTIL`` (claunch-wq4z6).

The canon is prose, so these checks take the values from the code
(``hold_until`` and ``hold_until_clock``) and look for them in the definition:
a constant changed in code without the definition following goes red, and a
rewording of the prose that keeps the values stays green. Also pinned: the
definition files parse, and the project layer carries the same text.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import claude_launcher
from claude_launcher import hold_until as hu
from claude_launcher.daemon import hold_until_clock as hc

ROOT = Path(claude_launcher.__file__).parent / "workflows"
FILES = [ROOT / "v2" / "improv-worker-v2.yaml", ROOT / "improv-worker.yaml"]


def _text(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


def _fragments() -> list:
    """What a session must be able to find in the definition, from the code."""
    hold = hu.Hold(hu.UNTIL, "w", "t", 0, tip="<tip>", prereq="<선행 이슈>")
    release = hu.daemon_release_text(hold, "<hash>")
    marker = "HOLD-UNTIL: <선행 이슈> merged @ <tip>"
    assert hu.parse_hold_until("HOLD-UNTIL: p-1 merged @ abc — why") == {
        "prereq": "p-1", "tip": "abc", "reason": "why"}
    return [marker, release, hu.DAEMON_AUTHOR, f"{hc.UNMERGED} @ <tip>",
            "src/claude_launcher/hold_until.py"]


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_definition_parses_and_carries_the_values_the_code_reads(path: Path):
    yaml.safe_load(path.read_text(encoding="utf-8"))
    t = _text(path)
    for fragment in _fragments():
        assert fragment in t, fragment


def test_the_daemon_release_is_accepted_for_hold_until_only():
    """The rule the definition describes, run on the code: the daemon's CLEARED
    releases a ``HOLD-UNTIL`` and never a plain ``HOLD:``."""
    until = hu.Hold(hu.UNTIL, "w", "t", 0, tip="abc", prereq="p-1")
    cleared = {"author": hu.DAEMON_AUTHOR,
               "text": hu.daemon_release_text(until, "deadbeef")}
    marker = {"author": "w", "text": "HOLD-UNTIL: p-1 merged @ abc"}
    assert hu.releases(hu.holds([marker, cleared])[0], [marker, cleared]) is cleared
    plain = [{"author": "w", "text": "HOLD @ abc: wait"}, cleared]
    assert len(hu.unresolved(plain)) == 1


def test_integration_request_names_hold_until():
    assert "HOLD-UNTIL: <선행 이슈> merged @ <tip>" in _text(FILES[0])
