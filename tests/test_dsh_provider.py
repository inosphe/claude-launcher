"""dsh harness declarations, provider overlay projection and install rows."""

from __future__ import annotations

import json
import sys

import pytest
import yaml

from claude_launcher import (
    credentials,
    dsh_provider,
    harnesses,
    install,
    lineage,
    profile,
    store,
)
from claude_launcher.daemon import harness
from claude_launcher.daemon.harness import HarnessError, SessionDef
from claude_launcher.harnesses import HarnessConfigError


def _declare_harness(name: str, **extra) -> None:
    entry = {"command": sys.executable, **extra}
    store.update(lambda doc: doc.setdefault("harnesses", {}).update({name: entry}))


def _profile_for(name: str, harness_name: str):
    p = profile.create(name)
    lineage.set_harness(p, harness_name)
    return p


def test_packaged_declares_two_dsh_harnesses(home):
    reg = harnesses.registry()
    acp = reg["dsh-acp"]
    tui = reg["dsh-tui"]
    assert acp.command == ["dsh", "--profile", "acp"]
    assert tui.command == ["dsh-tui"]
    for entry in (acp, tui):
        assert entry.home_env == "DSH_HOME"
        assert entry.auth == "api-key"
        assert entry.token_env == "DEEPSEEK_API_KEY"
        assert entry.provider_adapter == "dsh"
        assert entry.efforts == ["low", "medium", "high"]
        assert entry.borrowable is True
        assert entry.borrow_mode == "token"
        assert harnesses.supports_conversation_fork(entry.name) is False


def test_provider_adapter_dsh_requires_api_key_auth(home):
    with pytest.raises(HarnessConfigError, match="requires api-key auth"):
        harnesses.parse(
            {"harnesses": {"x": {"command": "x", "provider_adapter": "dsh"}}}
        )


def test_provider_overlay_is_written_and_passed_as_patch(home, tmp_path):
    _declare_harness(
        "dshx",
        auth="api-key",
        token_env="DEEPSEEK_API_KEY",
        home_env="DSH_HOME",
        provider_adapter="dsh",
        efforts=["low", "medium", "high"],
    )
    runtime = _profile_for("work", "dshx")
    credentials.save_token(runtime, "provider-secret")
    store.update(
        lambda doc: doc.setdefault("providers", {}).update(
            {
                "fireworks": {
                    "endpoints": {"openai": "https://api.fireworks.ai/inference/v1"},
                    "models": {
                        "default": "accounts/fireworks/models/deepseek-v4p1-flash-1214"
                    },
                    "context_window": 131072,
                    "reasoning_effort": "high",
                    "openai_reasoning_format": "deepseek",
                }
            }
        )
    )
    store.set_profile_field(runtime.name, "provider", "fireworks")
    sdef = harness.normalize(
        SessionDef(name="x", profile="work:dshx", cwd=str(tmp_path))
    )

    argv, env, _ = harness.build_command(sdef)

    home_dir = runtime.config_dir / "dshx"
    overlay = home_dir / dsh_provider.PROVIDER_PATCH_FILE
    assert overlay.is_file()
    assert argv[:3] == [sys.executable, "--patch", str(overlay)]
    assert env["DSH_HOME"] == str(home_dir)
    assert env["DEEPSEEK_API_KEY"] == "provider-secret"
    assert env["DEEPSEEK_API_KEY"] != str(home_dir)

    doc = yaml.safe_load(overlay.read_text(encoding="utf-8"))
    row = doc[0]["insert"][0]
    assert row["id"] == dsh_provider.ROUTE_ROW_ID
    assert row["name"] == "@deepseek-ai/dsh-llm-pi-ai/provider"
    config = row["config"]
    assert config["provider"] == dsh_provider.ROUTE_PROVIDER
    assert config["apiKeyEnv"] == "DEEPSEEK_API_KEY"
    assert config["api"] == "openai-completions"
    assert config["baseURL"] == "https://api.fireworks.ai/inference/v1"
    assert config["models"][0]["id"] == (
        "accounts/fireworks/models/deepseek-v4p1-flash-1214"
    )
    assert config["models"][0]["contextWindow"] == 131072
    assert set(config["models"][0]["reasoningEfforts"]) == {
        "low",
        "medium",
        "high",
    }
    assert config["compat"] == {"thinkingFormat": "deepseek"}
    default = doc[1]
    assert default["id"] == "agent-default-model"
    assert default["config"]["provider"] == dsh_provider.ROUTE_PROVIDER
    assert default["config"]["model"] == (
        "accounts/fireworks/models/deepseek-v4p1-flash-1214"
    )
    assert default["config"]["reasoningEffort"] == "high"


def test_session_effort_overrides_profile_effort_in_overlay(home, tmp_path):
    _declare_harness(
        "dshx",
        auth="api-key",
        token_env="DEEPSEEK_API_KEY",
        home_env="DSH_HOME",
        provider_adapter="dsh",
        efforts=["low", "medium", "high"],
    )
    runtime = _profile_for("work", "dshx")
    credentials.save_token(runtime, "token")
    store.update(
        lambda doc: doc.setdefault("providers", {}).update(
            {
                "backend": {
                    "endpoints": {"openai": "https://example.test/v1"},
                    "models": {"default": "m-default"},
                    "reasoning_effort": "high",
                    "openai_reasoning_format": "openai",
                }
            }
        )
    )
    store.set_profile_field(runtime.name, "provider", "backend")
    sdef = harness.normalize(
        SessionDef(
            name="x", profile="work:dshx", cwd=str(tmp_path), effort="medium"
        )
    )

    _, _, _ = harness.build_command(sdef)

    overlay = runtime.config_dir / "dshx" / dsh_provider.PROVIDER_PATCH_FILE
    doc = yaml.safe_load(overlay.read_text(encoding="utf-8"))
    assert doc[1]["config"]["reasoningEffort"] == "medium"


def test_borrowing_session_uses_lenders_token_and_model_table(home, tmp_path):
    _declare_harness(
        "dshx",
        auth="api-key",
        token_env="DEEPSEEK_API_KEY",
        home_env="DSH_HOME",
        provider_adapter="dsh",
    )
    runtime = _profile_for("work", "dshx")
    lender = profile.create("lender")
    credentials.save_token(runtime, "own-secret")
    credentials.save_token(lender, "lender-secret")
    store.update(
        lambda doc: doc.setdefault("providers", {}).update(
            {
                "shared": {
                    "endpoints": {"openai": "https://shared.example/v1"},
                    "models": {"default": "shared-default"},
                }
            }
        )
    )
    store.set_profile_field("work", "provider", "shared")
    store.set_profile_field("work", "models", {"default": "seat-default"})
    store.set_profile_field("lender", "provider", "shared")
    store.set_profile_field("lender", "models", {"default": "lender-default"})

    sdef = harness.normalize(
        SessionDef(name="x", profile="work:dshx", cwd=str(tmp_path), borrow="lender")
    )
    _, env, _ = harness.build_command(sdef)

    assert env["DEEPSEEK_API_KEY"] == "lender-secret"
    overlay = runtime.config_dir / "dshx" / dsh_provider.PROVIDER_PATCH_FILE
    doc = yaml.safe_load(overlay.read_text(encoding="utf-8"))
    assert doc[1]["config"]["model"] == "lender-default"
    assert doc[0]["insert"][0]["config"]["models"][0]["id"] == "lender-default"


def test_provider_without_openai_endpoint_is_refused(home, tmp_path):
    _declare_harness(
        "dshx",
        auth="api-key",
        token_env="DEEPSEEK_API_KEY",
        home_env="DSH_HOME",
        provider_adapter="dsh",
    )
    runtime = _profile_for("work", "dshx")
    credentials.save_token(runtime, "token")
    store.update(
        lambda doc: doc.setdefault("providers", {}).update(
            {"only-anthropic": {"endpoints": {"anthropic": "https://x.test"}}}
        )
    )
    store.set_profile_field(runtime.name, "provider", "only-anthropic")
    sdef = harness.normalize(
        SessionDef(name="x", profile="work:dshx", cwd=str(tmp_path))
    )

    with pytest.raises(HarnessError, match="endpoints.openai is not declared"):
        harness.build_command(sdef)


def test_profile_effort_without_reasoning_format_is_dropped(home):
    runtime = _profile_for("work", "dsh-acp")
    p = runtime
    store.save(
        {
            **store.load(),
            "providers": {
                "plain": {
                    "endpoints": {"openai": "https://plain.example/v1"},
                    "models": {"default": "plain-model"},
                    "reasoning_effort": "high",
                }
            },
            "profiles": {p.name: {"harness": "dsh-acp", "provider": "plain"}},
        }
    )
    projection = dsh_provider.resolve(
        p, harnesses.get("dsh-acp"), effort=None
    )
    assert projection is not None
    assert projection.reasoning_effort is None
    assert projection.warning and "openai_reasoning_format" in projection.warning


def test_install_writes_mcp_client_overlay_and_skills(home):
    p = _profile_for("work", "dsh-acp")
    store.update(
        lambda doc: doc.setdefault("providers", {}).update(
            {
                "shared": {
                    "endpoints": {"openai": "https://shared.example/v1"},
                    "models": {"default": "shared-default"},
                }
            }
        )
    )
    store.set_profile_field(p.name, "provider", "shared")
    lines = install._profile_lines(p)
    home_dir = p.config_dir / "dsh-acp"
    patch = home_dir / dsh_provider.INSTALL_PATCH_FILE
    assert patch.is_file()
    assert any(f"mcp server 'claunch' -> {patch}" == line for line in lines)

    text = patch.read_text(encoding="utf-8")
    assert "- insert:" in text
    assert "name: \"@deepseek-ai/dsh-mcp-client\"" in text
    assert "serverName: claunch" in text
    assert "transport: stdio" in text
    assert "command:" in text
    assert "args:" in text
    assert "CLAUNCH_SESSION: !!js process.env.CLAUNCH_SESSION || ''" in text
    assert "CLAUNCH_MCP_URL: !!js process.env.CLAUNCH_MCP_URL || ''" in text
    assert (home_dir / "skills").is_dir()

    # The install overlay is passed on launch beside the provider overlay.
    launch = dsh_provider.launch_args(
        p, harnesses.get("dsh-acp"), ["plain-arg"], effort=None
    )
    assert "--patch" in launch
    assert str(patch) in launch
