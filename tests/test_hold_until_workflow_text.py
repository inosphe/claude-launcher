"""The workflow canon tells a session how to read ``HOLD-UNTIL`` (claunch-wq4z6).

Pinned: check 4 lists the marker as a kind of hold, accepts the daemon-signed
``CLEARED: hold @ <tip>`` for it only, says which author field makes a line the
daemon's, and treats an unmerged-prerequisite note as no release. The code
reading lives in ``hold_until.py``; these tests keep the prose pointing at it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import claude_launcher

ROOT = Path(claude_launcher.__file__).parent / "workflows"
FILES = [ROOT / "v2" / "improv-worker-v2.yaml", ROOT / "improv-worker.yaml"]


def _text(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_check_4_reads_hold_until_with_its_release_rules(path: Path):
    yaml.safe_load(path.read_text(encoding="utf-8"))
    t = _text(path)
    assert "`HOLD-UNTIL: <선행 이슈> merged @ <tip> — <이유>`" in t
    assert "`CLEARED: hold @ <tip> — <선행 이슈> merged <hash> (daemon)`" in t
    assert "`claunch-daemon`" in t
    assert "일반 `HOLD:`는 데몬이 풀지 않고" in t
    assert "`PREREQ CLOSED UNMERGED @ <tip>`" in t
    assert "src/claude_launcher/hold_until.py" in t


def test_integration_request_names_the_daemon_release():
    t = _text(FILES[0])
    assert "`HOLD-UNTIL: <선행 이슈> merged @ <tip> — <이유>`도 `HOLD`의 한 꼴이다" in t
