"""The preflight ``which`` check reads a command line (claunch-0vtm9.3).

``_which`` took the first word of the command with a POSIX ``shlex.split``,
which treats ``\\`` as an escape: on Windows ``C:\\t\\repo-test -q`` became
``C:trepo-test`` and every milestone proposal was refused with "not found on
PATH". On Windows the split is the non-POSIX one the rest of claunch uses,
and the quotes that split keeps are dropped; on POSIX nothing changes.
"""
from __future__ import annotations

import os
import sys

import pytest

from claude_launcher import fleet_preflight


def _exe(path):
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.mark.skipif(os.name != "nt", reason="a Windows path needs a Windows os.path")
def test_a_windows_path_keeps_its_backslashes(tmp_path):
    tool = _exe(tmp_path / "repo-test")
    assert "\\" in str(tool)
    ok, detail = fleet_preflight._which(f"{tool} -q", str(tmp_path))
    assert ok, detail
    assert os.path.normcase(detail) == os.path.normcase(str(tool))


@pytest.mark.skipif(os.name != "nt", reason="a Windows path needs a Windows os.path")
def test_a_quoted_windows_path_with_a_space_is_one_word(tmp_path):
    where = tmp_path / "with space"
    where.mkdir()
    tool = _exe(where / "repo-test")
    ok, detail = fleet_preflight._which(f'"{tool}" -q', str(tmp_path))
    assert ok, detail
    assert os.path.normcase(detail) == os.path.normcase(str(tool))
    # Unquoted, the space splits the path and the first word is not a file.
    ok, detail = fleet_preflight._which(f"{tool} -q", str(tmp_path))
    assert not ok and "no executable file there" in detail


def test_the_posix_split_is_unchanged(monkeypatch, tmp_path):
    # Only the split mode depends on the platform seam, so the POSIX branch can
    # be read on any host: quotes are removed and a backslash escapes.
    monkeypatch.setattr(fleet_preflight, "IS_WINDOWS", False)
    seen = []
    monkeypatch.setattr(fleet_preflight.shutil, "which",
                        lambda exe: seen.append(exe) or None)
    ok, detail = fleet_preflight._which("'repo test' -q", str(tmp_path))
    assert (ok, seen) == (False, ["repo test"]), detail
    seen.clear()
    fleet_preflight._which("repo\\-test -q", str(tmp_path))
    assert seen == ["repo-test"]


def test_the_windows_split_keeps_backslashes_and_drops_the_quotes(monkeypatch, tmp_path):
    # The Windows branch is the non-POSIX split: a backslash is not an escape,
    # and the quotes around an executable with a space are removed. Both hold
    # on any host because the seam selects the split, not os.path.
    monkeypatch.setattr(fleet_preflight, "IS_WINDOWS", True)
    ok, detail = fleet_preflight._which(r"C:\t\repo-test -q", str(tmp_path))
    assert not ok and r"C:\t\repo-test" in detail
    ok, detail = fleet_preflight._which(r'"C:\Program Files\repo-test" -q', str(tmp_path))
    assert not ok and r"C:\Program Files\repo-test" in detail and '"' not in detail


def test_the_running_interpreter_passes_and_a_missing_name_does_not(tmp_path):
    ok, detail = fleet_preflight._which(f'"{sys.executable}" -V', str(tmp_path))
    assert ok, detail
    ok, detail = fleet_preflight._which("no-such-tool-0vtm9 -q", str(tmp_path))
    assert not ok and detail == "no-such-tool-0vtm9: not found on PATH"


def test_an_empty_or_unreadable_command_is_refused(tmp_path):
    assert fleet_preflight._which("", str(tmp_path)) == (False, "empty command")
    ok, detail = fleet_preflight._which('"unclosed', str(tmp_path))
    assert not ok and detail.startswith("cannot read the command line"), detail
