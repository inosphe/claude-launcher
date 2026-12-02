"""AGENTS.md is the source of the agent rules; CLAUDE.md is its generation.

``tools/sync_claude_md.py`` writes CLAUDE.md from AGENTS.md: the same text,
with a note under the title that says so. The two files used to be edited by
hand in different rounds and drifted apart (each grew sections the other
lacked). The graft is pinned here on small synthetic texts, and the real files
are checked against their own generation — the read-only ``--check`` call is
the drift test that runs before every merge.

These tests never write the repository's CLAUDE.md: they build copies under
``tmp_path``. The only contact with the real pair is ``--check``, which reads.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "sync_claude_md.py"

AGENTS = """# AGENTS.md — rules

## one

body text
"""


@pytest.fixture(scope="module")
def sync():
    spec = importlib.util.spec_from_file_location("sync_claude_md", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _pair(tmp_path: Path, text: str = AGENTS):
    agents = tmp_path / "AGENTS.md"
    claude = tmp_path / "CLAUDE.md"
    agents.write_text(text, encoding="utf-8", newline="\n")
    return agents, claude


def test_generate_keeps_the_title_first_and_the_note_under_it(sync):
    out = sync.generate(AGENTS)
    lines = out.split("\n")
    assert lines[0] == "# AGENTS.md — rules", "Claude Code reads the first line as the title"
    assert lines[1] == ""
    assert lines[2] == sync.GENERATED_NOTE
    assert "AGENTS.md" in sync.GENERATED_NOTE
    assert "sync_claude_md.py" in sync.GENERATED_NOTE
    assert "직접 고치지 않는다" in sync.GENERATED_NOTE
    assert lines[3] == ""
    assert out.endswith("body text\n")


def test_generate_normalises_crlf_and_leaves_one_trailing_newline(sync):
    out = sync.generate(AGENTS.replace("\n", "\r\n"))
    assert "\r" not in out
    assert out.endswith("\n") and not out.endswith("\n\n")


def test_regeneration_is_byte_identical_on_a_second_run(sync, tmp_path):
    agents, claude = _pair(tmp_path)
    sync.regenerate(agents, claude)
    first = claude.read_bytes()
    sync.regenerate(agents, claude)
    assert claude.read_bytes() == first
    assert b"\r" not in first


def test_check_passes_on_the_generation_of_its_source(sync, tmp_path):
    agents, claude = _pair(tmp_path)
    sync.regenerate(agents, claude)
    assert sync.check(agents, claude) is True


def test_check_fails_on_a_hand_edit_to_the_generated_file(sync, tmp_path):
    agents, claude = _pair(tmp_path)
    sync.regenerate(agents, claude)
    edited = claude.read_bytes().replace(b"body text", b"stale text nobody should keep")
    claude.write_bytes(edited)
    assert sync.check(agents, claude) is False


def test_check_fails_when_the_source_changes_without_regeneration(sync, tmp_path):
    agents, claude = _pair(tmp_path)
    sync.regenerate(agents, claude)
    agents.write_text(AGENTS + "\n## two\n\nnew rule\n", encoding="utf-8", newline="\n")
    assert sync.check(agents, claude) is False


def test_check_fails_when_the_generated_file_is_missing(sync, tmp_path):
    agents, _ = _pair(tmp_path)
    assert sync.check(agents, tmp_path / "CLAUDE.md") is False


def test_a_source_without_a_title_is_an_error_not_a_mangled_copy(sync):
    with pytest.raises(ValueError, match="title"):
        sync.generate("no title line\n")


def test_the_repositorys_claude_md_is_the_generation_of_agents_md():
    """Read-only: the real pair, checked exactly as the merge gate runs it."""
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--check"],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
