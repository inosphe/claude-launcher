"""``claunch fastsh install|uninstall|status`` -- fastsh in a Claude profile."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_launcher import cli, fastsh, profile


def _binary(tmp_path: Path, name: str = "fastsh.exe") -> Path:
    path = tmp_path / name
    path.write_bytes(b"MZ")
    return path


def _profile(name: str = "work") -> profile.Profile:
    p = profile.create(name)
    (p.config_dir / ".claude.json").write_text(json.dumps({
        "oauthAccount": "keep-me",
        "mcpServers": {"claunch": {"command": "claunch", "args": ["mcp"]}},
    }, indent=2) + "\n", encoding="utf-8")
    (p.config_dir / "settings.json").write_text(json.dumps({
        "permissions": {
            "allow": ["mcp__claunch"],
            "deny": ["Edit(//**/.beads/issues.jsonl)"],
        },
        "hooks": {
            "PreToolUse": [{
                "matcher": "Bash",
                "hooks": [{"type": "command", "command": "claunch window guard"}],
            }],
        },
    }, indent=2) + "\n", encoding="utf-8")
    return p


def _read(p: profile.Profile, name: str) -> dict:
    return json.loads((p.config_dir / name).read_text(encoding="utf-8"))


def test_install_writes_mcp_hook_allow_and_rule_keeping_everything_else(tmp_path):
    p = _profile()
    binary = _binary(tmp_path)
    fastsh.install(p, binary)

    claude = _read(p, ".claude.json")
    assert claude["oauthAccount"] == "keep-me"
    assert claude["mcpServers"]["claunch"] == {"command": "claunch", "args": ["mcp"]}
    assert claude["mcpServers"]["fastsh"] == {
        "command": str(binary), "args": ["mcp"],
    }

    sd = _read(p, "settings.json")
    assert sd["permissions"]["allow"] == ["mcp__claunch", "mcp__fastsh"]
    assert sd["permissions"]["deny"] == ["Edit(//**/.beads/issues.jsonl)"]
    pre = sd["hooks"]["PreToolUse"]
    assert pre[0]["hooks"] == [{"type": "command", "command": "claunch window guard"}]
    assert pre[1]["matcher"] == "Bash|PowerShell"
    assert pre[1]["hooks"][0]["command"].endswith('" hook claude-code')
    assert pre[1]["hooks"][0]["timeout"] == 5

    rule = p.config_dir / "rules" / "fastsh.md"
    assert rule.read_text(encoding="utf-8") == fastsh.RULE_CONTENT
    assert rule.read_text(encoding="utf-8").startswith("# fastsh Usage (Windows)")


def test_install_is_idempotent_and_replaces_a_moved_binary(tmp_path):
    p = _profile()
    first = _binary(tmp_path, "fastsh-one.exe")
    fastsh.install(p, first)
    fastsh.install(p, first)

    sd = _read(p, "settings.json")
    fastsh_hooks = [h for e in sd["hooks"]["PreToolUse"] for h in e["hooks"]
                    if fastsh.is_fastsh_hook(h)]
    assert len(fastsh_hooks) == 1
    assert sd["permissions"]["allow"].count("mcp__fastsh") == 1

    second = _binary(tmp_path, "fastsh-two.exe")
    fastsh.install(p, second)
    sd = _read(p, "settings.json")
    fastsh_hooks = [h for e in sd["hooks"]["PreToolUse"] for h in e["hooks"]
                    if fastsh.is_fastsh_hook(h)]
    assert len(fastsh_hooks) == 1
    assert str(second).replace("\\", "/") in fastsh_hooks[0]["command"]
    assert _read(p, ".claude.json")["mcpServers"]["fastsh"]["command"] == str(second)


def test_no_hooks_skips_the_hook_but_still_registers_mcp_and_rule(tmp_path):
    p = _profile()
    binary = _binary(tmp_path)
    fastsh.install(p, binary, hooks=False)
    sd = _read(p, "settings.json")
    assert len(sd["hooks"]["PreToolUse"]) == 1
    assert sd["hooks"]["PreToolUse"][0]["hooks"] == [
        {"type": "command", "command": "claunch window guard"}
    ]
    assert _read(p, ".claude.json")["mcpServers"]["fastsh"]["command"] == str(binary)
    assert (p.config_dir / "rules" / "fastsh.md").is_file()


def test_uninstall_removes_only_fastsh_pieces(tmp_path):
    p = _profile()
    binary = _binary(tmp_path)
    fastsh.install(p, binary)
    fastsh.uninstall(p)

    claude = _read(p, ".claude.json")
    assert claude["oauthAccount"] == "keep-me"
    assert claude["mcpServers"] == {"claunch": {"command": "claunch", "args": ["mcp"]}}
    sd = _read(p, "settings.json")
    assert sd["permissions"]["allow"] == ["mcp__claunch"]
    assert sd["permissions"]["deny"] == ["Edit(//**/.beads/issues.jsonl)"]
    assert sd["hooks"]["PreToolUse"] == [{
        "matcher": "Bash",
        "hooks": [{"type": "command", "command": "claunch window guard"}],
    }]
    assert not (p.config_dir / "rules" / "fastsh.md").exists()


def test_uninstall_drops_a_fastsh_only_hook_group_and_leaves_a_foreign_rule(tmp_path):
    p = _profile()
    binary = _binary(tmp_path)
    # A profile with no hooks at all: the PreToolUse list is created by install
    # and must disappear whole when uninstall empties it.
    (p.config_dir / "settings.json").write_text(json.dumps({}), encoding="utf-8")
    fastsh.install(p, binary)
    custom = p.config_dir / "rules" / "fastsh.md"
    custom.write_text("# my own rules\n", encoding="utf-8")
    lines = fastsh.uninstall(p)

    sd = _read(p, "settings.json")
    assert "hooks" not in sd
    assert "mcp__fastsh" not in sd.get("permissions", {}).get("allow", [])
    assert custom.is_file()  # not fastsh's file any more, left alone
    assert any("kept" in line for line in lines)


def test_uninstall_on_a_clean_profile_changes_nothing(tmp_path):
    p = _profile()
    before_claude = (p.config_dir / ".claude.json").read_text(encoding="utf-8")
    before_settings = (p.config_dir / "settings.json").read_text(encoding="utf-8")
    assert fastsh.uninstall(p) == []
    assert (p.config_dir / ".claude.json").read_text(encoding="utf-8") == before_claude
    assert (p.config_dir / "settings.json").read_text(encoding="utf-8") == before_settings


def test_install_refuses_corrupt_config_without_overwriting_it(tmp_path):
    p = _profile()
    path = p.config_dir / ".claude.json"
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(fastsh.FastshError, match="not valid JSON"):
        fastsh.install(p, _binary(tmp_path))
    assert path.read_text(encoding="utf-8") == "{broken"


def test_status_reports_installed_only_with_an_mcp_entry(tmp_path):
    p = _profile()
    assert fastsh.status(p)["installed"] is False
    fastsh.install(p, _binary(tmp_path))
    assert fastsh.status(p)["installed"] is True
    fastsh.uninstall(p)
    assert fastsh.status(p)["installed"] is False


def test_hook_command_uses_forward_slashes_and_escapes_shell_metachars():
    p = Path("C:/Tools/$bin/`x`/fastsh.exe")
    assert fastsh.hook_command(p) == (
        '"C:/Tools/\\$bin/\\`x\\`/fastsh.exe" hook claude-code'
    )


@pytest.mark.parametrize("command,expected", [
    ('"C:/Tools/fastsh.exe" hook claude-code', True),
    ('"C:/Tools/fastsh-windows-x86_64.exe" hook claude-code', True),
    ("fastsh hook claude-code", True),
    ('"C:/Tools/fastsh.exe" hook claude-code --extra', False),
    ('"C:/Tools/myhook.exe" hook claude-code', False),
    ("claunch window guard", False),
])
def test_is_fastsh_hook_recognizes_the_installed_command(command, expected):
    assert fastsh.is_fastsh_hook({"type": "command", "command": command}) is expected


def test_resolve_binary_prefers_explicit_then_env_then_default(tmp_path, monkeypatch):
    explicit = _binary(tmp_path, "fastsh-explicit.exe")
    env_bin = _binary(tmp_path, "fastsh-env.exe")
    monkeypatch.setenv("FASTSH_EXE", str(env_bin))
    assert fastsh.resolve_binary(str(explicit)) == explicit.resolve()
    assert fastsh.resolve_binary() == env_bin.resolve()

    monkeypatch.delenv("FASTSH_EXE")
    monkeypatch.setenv("PATH", "")
    default = tmp_path / "localappdata" / "fastsh" / "fastsh.exe"
    default.parent.mkdir(parents=True)
    default.write_bytes(b"MZ")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    assert fastsh.resolve_binary() == default.resolve()


def test_resolve_binary_errors_when_nothing_is_found(tmp_path, monkeypatch):
    monkeypatch.delenv("FASTSH_EXE", raising=False)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty"))
    with pytest.raises(fastsh.FastshError, match="no fastsh executable found"):
        fastsh.resolve_binary()
    with pytest.raises(fastsh.FastshError, match="not found"):
        fastsh.resolve_binary(str(tmp_path / "missing.exe"))


def test_resolve_profile_uses_the_active_profile_from_claude_config_dir(tmp_path, monkeypatch):
    p = _profile("active")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(p.config_dir))
    assert fastsh.resolve_profile().name == "active"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "not-a-profile"))
    with pytest.raises(fastsh.FastshError, match="no profile selected"):
        fastsh.resolve_profile()


def test_dry_run_reports_changes_and_writes_nothing(tmp_path):
    p = _profile()
    binary = _binary(tmp_path)
    before_claude = (p.config_dir / ".claude.json").read_text(encoding="utf-8")
    before_settings = (p.config_dir / "settings.json").read_text(encoding="utf-8")

    assert cli.main([
        "fastsh", "install", "--profile", p.name,
        "--binary", str(binary), "--dry-run",
    ]) == 0
    assert (p.config_dir / ".claude.json").read_text(encoding="utf-8") == before_claude
    assert (p.config_dir / "settings.json").read_text(encoding="utf-8") == before_settings
    assert not (p.config_dir / "rules" / "fastsh.md").exists()


def test_cli_install_status_uninstall_round_trip(tmp_path, capsys):
    p = _profile("demo")
    binary = _binary(tmp_path)
    assert cli.main(["fastsh", "install", "--profile", "demo", "--binary", str(binary)]) == 0
    out = capsys.readouterr().out
    assert "installed: mcp server 'fastsh'" in out
    assert "restart active agent sessions" in out

    assert cli.main(["fastsh", "status", "--profile", "demo"]) == 0
    out = capsys.readouterr().out
    assert "mcp server:" in out and "hook:" in out
    assert "missing" not in out

    assert cli.main(["fastsh", "uninstall", "--profile", "demo"]) == 0
    out = capsys.readouterr().out
    assert "removed: mcp server 'fastsh'" in out
    assert cli.main(["fastsh", "status", "--profile", "demo"]) == 1
