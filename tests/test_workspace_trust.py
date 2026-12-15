"""Workspace trust injection at claude session launch (claunch-22t8w).

A claude process started in a directory its profile has not trusted shows the
workspace trust dialog and exits code 1 before the opening arrives. The daemon
checks the profile's answer before spawning and writes
``projects[<dir>].hasTrustDialogAccepted = true`` when it is missing.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_launcher import profile as profile_mod
from claude_launcher import workspace_trust
from claude_launcher.daemon import harness as harness_mod
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager


def _config(name="work"):
    return workspace_trust.config_path(profile_mod.require(name))


def _write(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_is_trusted_reads_the_profiles_project_entry(home, tmp_path):
    profile_mod.create("work")
    sub = tmp_path / "repo"
    sub.mkdir()
    key = workspace_trust.normalize_dir(sub)
    _write(_config(), {"projects": {key: {"hasTrustDialogAccepted": True}}})
    assert workspace_trust.is_trusted(profile_mod.require("work"), sub) is True

    _write(_config(), {"projects": {key: {"hasTrustDialogAccepted": False}}})
    assert workspace_trust.is_trusted(profile_mod.require("work"), sub) is False

    _write(_config(), {"projects": {}})
    assert workspace_trust.is_trusted(profile_mod.require("work"), sub) is False


def test_ensure_injects_trust_and_keeps_every_other_key(home, tmp_path):
    profile_mod.create("work")
    sub = tmp_path / "repo"
    sub.mkdir()
    key = workspace_trust.normalize_dir(sub)
    other = workspace_trust.normalize_dir(tmp_path / "other")
    path = _write(
        _config(),
        {
            "theme": "dark",
            "projects": {
                other: {"hasTrustDialogAccepted": True, "allowedTools": ["x"]},
                key: {"allowedTools": ["y"], "mcpServers": {}},
            },
        },
    )
    os.chmod(path, 0o644)
    before = json.loads(path.read_text(encoding="utf-8"))
    assert workspace_trust.ensure(profile_mod.require("work"), sub) is True
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["theme"] == "dark"
    assert data["projects"][other] == before["projects"][other]
    assert data["projects"][key]["hasTrustDialogAccepted"] is True
    assert data["projects"][key]["allowedTools"] == ["y"]
    assert data["projects"][key]["mcpServers"] == {}
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o644
    assert [f.name for f in path.parent.glob(".claude.json.*")] == []


def test_ensure_adds_a_project_key_for_an_untrusted_directory(home, tmp_path):
    profile_mod.create("work")
    sub = tmp_path / "new-checkout"
    sub.mkdir()
    _write(_config(), {"projects": {}})
    assert workspace_trust.ensure(profile_mod.require("work"), sub) is True
    data = json.loads(_config().read_text(encoding="utf-8"))
    key = Path(str(sub)).resolve().as_posix()
    assert data["projects"] == {key: {"hasTrustDialogAccepted": True}}


def test_ensure_matches_an_existing_key_written_with_other_separators(home, tmp_path):
    profile_mod.create("work")
    sub = tmp_path / "repo"
    sub.mkdir()
    written = str(sub).replace("/", "\\")
    _write(_config(), {"projects": {written: {"hasTrustDialogAccepted": False}}})
    assert workspace_trust.ensure(profile_mod.require("work"), sub) is True
    data = json.loads(_config().read_text(encoding="utf-8"))
    assert list(data["projects"]) == [written]
    assert data["projects"][written]["hasTrustDialogAccepted"] is True


@pytest.mark.skipif(os.name != "nt", reason="case-insensitive directory keys are Windows-only")
def test_ensure_matches_a_differently_cased_key_on_windows(home, tmp_path):
    profile_mod.create("work")
    sub = tmp_path / "Repo"
    sub.mkdir()
    written = workspace_trust.normalize_dir(sub).swapcase()
    _write(_config(), {"projects": {written: {}}})
    assert workspace_trust.ensure(profile_mod.require("work"), sub) is True
    data = json.loads(_config().read_text(encoding="utf-8"))
    assert list(data["projects"]) == [written]
    assert data["projects"][written]["hasTrustDialogAccepted"] is True


def test_ensure_is_a_no_op_when_already_trusted(home, tmp_path):
    profile_mod.create("work")
    sub = tmp_path / "repo"
    sub.mkdir()
    key = workspace_trust.normalize_dir(sub)
    path = _write(_config(), {"projects": {key: {"hasTrustDialogAccepted": True}}})
    before = path.read_text(encoding="utf-8")
    assert workspace_trust.ensure(profile_mod.require("work"), sub) is False
    assert path.read_text(encoding="utf-8") == before


def test_ensure_creates_the_config_when_absent(home, tmp_path):
    profile_mod.create("work")
    sub = tmp_path / "repo"
    sub.mkdir()
    _config().unlink(missing_ok=True)
    assert workspace_trust.ensure(profile_mod.require("work"), sub) is True
    data = json.loads(_config().read_text(encoding="utf-8"))
    assert data == {
        "projects": {
            workspace_trust.normalize_dir(sub): {"hasTrustDialogAccepted": True}
        }
    }


def test_ensure_refuses_a_broken_file_and_leaves_it(home, tmp_path):
    profile_mod.create("work")
    sub = tmp_path / "repo"
    sub.mkdir()
    path = _config()
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(workspace_trust.WorkspaceTrustError):
        workspace_trust.ensure(profile_mod.require("work"), sub)
    assert path.read_text(encoding="utf-8") == "{not json"

    _write(path, {"projects": "not-an-object"})
    before = path.read_text(encoding="utf-8")
    with pytest.raises(workspace_trust.WorkspaceTrustError):
        workspace_trust.ensure(profile_mod.require("work"), sub)
    assert path.read_text(encoding="utf-8") == before


def _session(cwd: str, profile: str = "work"):
    sdef = SessionDef(name="s1", harness="claude", profile=profile, cwd=cwd)
    return SimpleNamespace(sdef=sdef)


def test_prepare_launch_injects_workspace_trust_for_a_claude_session(
    home, tmp_path, monkeypatch
):
    profile_mod.create("work")
    sub = tmp_path / "worktree"
    sub.mkdir()
    seen = {}

    def fake_build(sdef, *, restoring=False, opening=""):
        seen["trust"] = workspace_trust.is_trusted(
            profile_mod.require("work"), sub)
        return ["claude"], {}, str(sub)

    monkeypatch.setattr(harness_mod, "build_command", fake_build)
    monkeypatch.setattr(harness_mod, "launch_key", lambda sdef, env: None)
    session = _session(str(sub))
    _, _, cwd, _, _ = SessionManager._prepare_launch(
        SimpleNamespace(), session, restoring=False, opening="")
    assert cwd == str(sub)
    assert seen["trust"] is True
    assert workspace_trust.is_trusted(profile_mod.require("work"), sub) is True


def test_prepare_launch_survives_an_unreadable_trust_config(
    home, tmp_path, monkeypatch
):
    profile_mod.create("work")
    sub = tmp_path / "worktree"
    sub.mkdir()
    _config().write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(
        harness_mod, "build_command", lambda sdef, **kw: (["claude"], {}, str(sub))
    )
    monkeypatch.setattr(harness_mod, "launch_key", lambda sdef, env: None)
    session = _session(str(sub))
    argv, _, _, _, _ = SessionManager._prepare_launch(
        SimpleNamespace(), session, restoring=False, opening="")
    assert argv == ["claude"]
    assert _config().read_text(encoding="utf-8") == "{broken"
