"""A round issue's close refused by bd's open-child guard (claunch-ary2g.4).

bd refuses ``close`` on an issue with any non-closed child (``cannot close
<id>: N open child issue(s); close children first or use --force to
override``). Every follow-up a round files -- work's found issues, wrapup's
handoffs, design-record's implementation issues, answer-record's follow-ups
-- hangs under the round issue with ``--parent``, so the wrapup close of a
round that left follow-ups was refused every time. The user's plan decision
d-approach (b) keeps the parent link and settles it in one rule,
``close-open-children``: on that refusal only, the open children are split
by ``created_by`` with one fixed command; all of them this session's -> close
again with ``--force``; any other session's -> no ``--force``, a ``HOLD:``.

The tests read the canon and run the rule's own command (copied out of the
rule text, not retyped) on both output shapes ``claunch beads list --json``
has had: a bare list and ``{"issues": [...]}``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import claude_launcher
from claude_launcher.cflow2 import frontend, layers

WORKER = (Path(claude_launcher.__file__).parent / "workflows" / "v2"
          / "improv-worker-v2.yaml")
RULE = "close-open-children"


def _doc() -> dict:
    return yaml.load(WORKER.read_text(encoding="utf-8"), Loader=frontend._Loader)


def _rule() -> dict:
    return _doc()["rules"][RULE]


def _partition_code() -> str:
    """The python the rule pipes ``claunch beads list --parent`` into, with
    the YAML line wraps joined back (they fall on spaces)."""
    text = " ".join(line.strip() for line in _rule()["text"].splitlines())
    m = re.search(r'claunch beads list --parent <회차 이슈> --limit 0 --json \| '
                  r'uv run --no-sync python -c "(.+?)"`', text)
    assert m, "the rule must carry the one partition command"
    return m.group(1)


def _partition(rows, session: str) -> dict:
    env = dict(os.environ)
    env["CLAUNCH_SESSION"] = session
    out = subprocess.run(
        [sys.executable, "-c", _partition_code()], input=json.dumps(rows),
        capture_output=True, text=True, env=env, check=True).stdout
    return json.loads(out)


def test_the_rule_reaches_wrapup_in_every_round_kind():
    rule = _rule()
    assert rule["deliver"] == ["wrapup"]
    # coding, design and investigation rounds all close at wrapup
    assert "when" not in rule
    chart = layers.load("improv-worker-v2")
    wrapup = [n for n in chart.nodes.values() if n.label == "wrapup"]
    assert wrapup
    assert all(RULE in n.get("rules") for n in wrapup)


def test_every_close_site_names_the_rule():
    doc = _doc()
    assert RULE in doc["rules"]["investigation-round"]["text"]
    assert RULE in doc["rules"]["design-round"]["text"]
    text = WORKER.read_text(encoding="utf-8")
    landed = text.index('`claunch beads close <id> --reason "merged <머지 해시>"`')
    assert RULE in text[landed:landed + 800]


def test_the_rule_quotes_the_guard_and_forces_only_after_it():
    text = _rule()["text"]
    assert "open child issue(s)" in text
    assert "close는 먼저 `--force` 없이 실행한다" in text
    assert "거절 문구가 다르면" in text
    # labels are not the test: another session's issue can carry them
    assert "created_by" in text
    assert "라벨은 다른 세션이 만든 이슈에도 붙으므로 쓰지 않는다" in text


@pytest.mark.parametrize("wrap", [lambda r: r, lambda r: {"issues": r}],
                         ids=["list", "dict"])
def test_all_children_of_this_session_go_to_force(wrap):
    rows = [{"id": "X.1", "created_by": "s1", "status": "open"},
            # delegated to another session, still this session's follow-up
            {"id": "X.2", "created_by": "s1", "status": "in_progress",
             "assignee": "s1-h"}]
    assert _partition(wrap(rows), "s1") == {"mine": ["X.1", "X.2"], "other": []}
    text = _rule()["text"]
    assert "`other`가 `[]`이면" in text
    assert "`--force`를 붙여 다시 닫고" in text
    assert "; open children:" in text


@pytest.mark.parametrize("wrap", [lambda r: r, lambda r: {"issues": r}],
                         ids=["list", "dict"])
def test_a_child_of_another_session_holds_instead_of_forcing(wrap):
    rows = [{"id": "X.1", "created_by": "s1"},
            {"id": "X.3", "created_by": "s9"},
            {"id": "X.4"}]  # no creator recorded: not provably this session's
    assert _partition(wrap(rows), "s1") == {"mine": ["X.1"], "other": ["X.3", "X.4"]}
    text = _rule()["text"]
    assert "`other`가 비어 있지 않으면 `--force`를 쓰지 않는다" in text
    assert "HOLD: open child <other의" in text
    assert "not created by this session" in text


def test_no_open_children_partitions_to_nothing():
    assert _partition([], "s1") == {"mine": [], "other": []}
    assert _partition({"issues": []}, "s1") == {"mine": [], "other": []}
