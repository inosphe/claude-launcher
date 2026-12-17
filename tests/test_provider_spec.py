"""The harness-neutral provider spec, its per-harness translators, and the
config migration from the Claude-vocabulary ``env`` form."""

from __future__ import annotations

import json

import pytest

from claude_launcher import (
    credentials,
    harnesses,
    lineage,
    migrate_config,
    pi_provider,
    profile,
    provider_spec,
    providers,
    runner,
    settings,
    store,
    translators,
)
from claude_launcher import cli
from claude_launcher.cli import main as cli_main

DEEPSEEK = {
    "api_key": "sk-deepseek",
    "endpoints": {
        "anthropic": "https://api.example.com/anthropic",
        "openai": "https://api.example.com",
    },
    "models": {"default": "flash", "small": "flash", "large": "pro"},
    "context_window": 1_000_000,
    "auto_compact_at": 900_000,
}

EXPLICIT_REASONING = {
    "reasoning_effort": "high",
    "openai_reasoning_format": "deepseek",
}

LEGACY_ENV = {
    "ANTHROPIC_API_KEY": "",
    "ANTHROPIC_AUTH_TOKEN": "sk-legacy",
    "ANTHROPIC_BASE_URL": "https://api.example.com/anthropic",
    "ANTHROPIC_MODEL": "flash[1m]",
    "ANTHROPIC_DEFAULT_SONNET_MODEL": "flash[1m]",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "flash[1m]",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "pro[1m]",
    "CLAUDE_CODE_SUBAGENT_MODEL": "flash[1m]",
    "CLAUDE_CODE_OAUTH_TOKEN": "",
}


@pytest.fixture(autouse=True)
def _scrub_ambient(monkeypatch):
    for key in (
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
        "CLAUDE_CODE_EFFORT_LEVEL",
    ):
        monkeypatch.delenv(key, raising=False)


def _provider(name: str, entry: dict) -> None:
    store.update(lambda doc: doc.setdefault("providers", {}).update({name: entry}))


def _profile_on(name: str, provider: str, *, harness: str | None = None):
    p = profile.create(name)
    store.set_profile_field(p.name, "provider", provider)
    if harness:
        lineage.set_harness(p, harness)
    return p


# --- spec parsing ------------------------------------------------------------


def test_spec_reads_schema_fields_and_role_fallbacks(home):
    _provider("ds", DEEPSEEK)
    spec = providers.spec("ds")
    assert spec.api_key == "sk-deepseek"
    assert spec.endpoint("openai") == "https://api.example.com"
    assert spec.model("subagent") == "flash"  # falls back to small
    assert spec.model_list() == ("flash", "pro")
    assert spec.legacy_env is None


def test_spec_rejects_unknown_role_channel_and_bad_numbers(home):
    _provider("bad-role", {"models": {"tiny": "x"}})
    with pytest.raises(providers.ProviderError, match="models.tiny"):
        providers.spec("bad-role")
    _provider("bad-channel", {"harness_options": {"claude": {"config": {}}}})
    with pytest.raises(providers.ProviderError, match="claude.config"):
        providers.spec("bad-channel")
    _provider("bad-window", {"context_window": "lots"})
    with pytest.raises(providers.ProviderError, match="context_window"):
        providers.spec("bad-window")
    _provider("inverted", {"context_window": 100, "auto_compact_at": 200})
    with pytest.raises(providers.ProviderError, match="exceeds"):
        providers.spec("inverted")
    _provider("bad-effort", {"reasoning_effort": "maximum"})
    with pytest.raises(providers.ProviderError, match="reasoning_effort"):
        providers.spec("bad-effort")
    _provider("bad-format", {"openai_reasoning_format": "guessed"})
    with pytest.raises(providers.ProviderError, match="openai_reasoning_format"):
        providers.spec("bad-format")


def test_profile_overlay_covers_models_window_and_options_not_endpoints(home):
    _provider("ds", DEEPSEEK)
    p = _profile_on("work", "ds")
    store.set_profile_field(p.name, "models", {"default": "flash-pinned"})
    store.set_profile_field(p.name, "auto_compact_at", 600_000)
    store.set_profile_field(p.name, "reasoning_effort", "high")
    store.set_profile_field(
        p.name, "harness_options", {"claude": {"env": {"EXTRA": "1"}}}
    )
    spec = providers.spec_for(p)
    assert spec.model("default") == "flash-pinned"
    assert spec.model("large") == "pro"
    assert spec.auto_compact_at == 600_000
    assert spec.context_window == 1_000_000
    assert spec.reasoning_effort == "high"
    assert spec.option_env("claude") == {"EXTRA": "1"}
    store.set_profile_field(p.name, "endpoints", {"openai": "https://elsewhere"})
    with pytest.raises(providers.ProviderError, match="belongs on the provider"):
        providers.spec_for(p)
    store.set_profile_field(p.name, "endpoints", None)
    store.set_profile_field(p.name, "openai_reasoning_format", "deepseek")
    with pytest.raises(providers.ProviderError, match="belongs on the provider"):
        providers.spec_for(p)


# --- legacy env ---------------------------------------------------------------


def test_legacy_env_is_reverse_translated_and_kept_verbatim_for_claude(home):
    _provider("old", {"env": LEGACY_ENV})
    spec = providers.spec("old")
    assert spec.api_key == "sk-legacy"
    assert spec.endpoint("anthropic") == "https://api.example.com/anthropic"
    assert spec.endpoint("openai") is None  # path present: not assumed
    assert spec.models == {"default": "flash", "small": "flash", "large": "pro"}
    assert spec.harness_options["claude"]["model_tag"] == "[1m]"
    assert providers.provider_env("old") == LEGACY_ENV


def test_legacy_env_with_mixed_tags_keeps_bare_ids_and_pins_the_tagged_vars(home):
    env = {**LEGACY_ENV, "ANTHROPIC_DEFAULT_HAIKU_MODEL": "tiny"}  # untagged
    _provider("old", {"env": env})
    spec = providers.spec("old")
    assert spec.models == {"default": "flash", "small": "tiny", "large": "pro", "subagent": "flash"}
    assert "model_tag" not in spec.options("claude")
    doc, _ = migrate_config.convert(store.load())
    after = translators.claude(provider_spec.from_entry(doc["providers"]["old"], "t")).env
    for key, value in env.items():
        if value != "":
            assert after[key] == value, key


def test_legacy_env_without_a_path_fills_the_openai_endpoint(home):
    env = {**LEGACY_ENV, "ANTHROPIC_BASE_URL": "https://host.example/"}
    _provider("old", {"env": env})
    assert providers.spec("old").endpoint("openai") == "https://host.example/"


# --- claude translation ---------------------------------------------------------


def test_claude_translation_emits_roles_tag_and_compaction():
    spec = provider_spec.from_entry(DEEPSEEK, "t")
    env = translators.claude(spec).env
    assert env["ANTHROPIC_BASE_URL"] == "https://api.example.com/anthropic"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "sk-deepseek"
    assert env["ANTHROPIC_MODEL"] == "flash[1m]"
    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "flash[1m]"
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "flash[1m]"
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "pro[1m]"
    assert env["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "pro[1m]"
    assert env["CLAUDE_CODE_SUBAGENT_MODEL"] == "flash[1m]"
    assert env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "900000"
    assert "ANTHROPIC_API_KEY" not in env


def test_claude_translation_emits_explicit_reasoning_effort(home):
    _provider("ds", {**DEEPSEEK, **EXPLICIT_REASONING})
    p = _profile_on("work", "ds")
    env = runner.child_env(p, with_token=True, base_env={})
    assert env[provider_spec.CLAUDE_REASONING_EFFORT] == "high"

    store.set_profile_field(p.name, "reasoning_effort", "low")
    env = runner.child_env(p, with_token=True, base_env={})
    assert env[provider_spec.CLAUDE_REASONING_EFFORT] == "low"


def test_claude_model_tag_declared_beats_window_and_empty_disables():
    base = provider_spec.from_entry(DEEPSEEK, "t")
    tagged = provider_spec.from_entry(
        {**DEEPSEEK, "harness_options": {"claude": {"model_tag": "[x]"}}}, "t"
    )
    assert translators.claude(tagged).env["ANTHROPIC_MODEL"] == "flash[x]"
    off = provider_spec.from_entry(
        {**DEEPSEEK, "harness_options": {"claude": {"model_tag": ""}}}, "t"
    )
    assert translators.claude(off).env["ANTHROPIC_MODEL"] == "flash"
    small = provider_spec.from_entry({**DEEPSEEK, "context_window": 128_000, "auto_compact_at": None}, "t")
    assert translators.claude(small).env["ANTHROPIC_MODEL"] == "flash"
    assert translators.claude(base).env["ANTHROPIC_MODEL"] == "flash[1m]"


def test_claude_runner_uses_translation_and_profile_option_env(home):
    _provider("ds", DEEPSEEK)
    p = _profile_on("work", "ds")
    store.set_profile_field(
        p.name, "harness_options", {"claude": {"env": {"CLAUDE_CODE_FLAG": "1"}}}
    )
    settings.set_env(p, {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "500000"})
    env = runner.child_env(p, with_token=True, base_env={})
    assert env["ANTHROPIC_MODEL"] == "flash[1m]"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "sk-deepseek"
    assert env["CLAUDE_CODE_FLAG"] == "1"
    # The legacy profile env is still the raw override channel and wins.
    assert env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "500000"
    assert env["ANTHROPIC_API_KEY"] == ""
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env


# --- codex translation ------------------------------------------------------------


def test_codex_translation_emits_window_limit_and_config_overrides():
    spec = provider_spec.from_entry(
        {
            "context_window": 1_000_000,
            "auto_compact_at": 900_000,
            "harness_options": {
                "codex": {
                    "env": {"OPENAI_LOG": "debug"},
                    "config": {"model_reasoning_effort": "xhigh", "flag": True, "n": 3},
                }
            },
        },
        "t",
    )
    out = translators.codex(spec)
    assert out.args == [
        "-c", "model_context_window=1000000",
        "-c", "model_auto_compact_token_limit=900000",
        "-c", 'model_reasoning_effort="xhigh"',
        "-c", "flag=true",
        "-c", "n=3",
    ]
    assert out.env == {"OPENAI_LOG": "debug"}
    assert out.notes == []


def test_codex_translation_emits_explicit_reasoning_effort():
    spec = provider_spec.from_entry({"reasoning_effort": "high"}, "t")
    assert translators.codex(spec).args == [
        "-c",
        'model_reasoning_effort="high"',
    ]


def test_codex_launch_args_precede_session_args(home):
    p = profile.create("cx")
    lineage.set_harness(p, "codex")
    store.set_profile_field(p.name, "context_window", 1_000_000)
    store.set_profile_field(p.name, "auto_compact_at", 900_000)
    entry = harnesses.get("codex")
    cmd = runner.harness_launch_args(p, entry, ["-c", "model=gpt-x"])
    assert cmd[:4] == ["-c", "model_context_window=1000000", "-c", "model_auto_compact_token_limit=900000"]
    assert cmd[-2:] == ["-c", "model=gpt-x"]


# --- pi translation -----------------------------------------------------------------


def test_pi_registration_reads_openai_endpoint_models_and_window(home):
    _provider("ds", DEEPSEEK)
    p = _profile_on("work", "ds", harness="pi")
    credentials.save_token(p, "stored")
    env = runner.harness_child_env(p, harnesses.get("pi"), base_env={})
    assert env[pi_provider.ENV_BASE_URL] == "https://api.example.com"
    assert json.loads(env[pi_provider.ENV_MODELS]) == ["flash", "pro"]
    assert env[pi_provider.ENV_CONTEXT_WINDOW] == "1000000"
    assert env["ANTHROPIC_API_KEY"] == "stored"
    assert "ANTHROPIC_BASE_URL" not in env
    cmd = runner.harness_launch_args(p, harnesses.get("pi"), [])
    assert cmd[cmd.index("--model") + 1] == "flash"
    # settings.json got the compaction reserve: window - compact_at
    written = json.loads((p.config_dir / "pi" / "settings.json").read_text())
    assert written["compaction"]["reserveTokens"] == 100_000


def test_pi_reasoning_is_explicit_in_env_args_settings_and_model(home):
    _provider("ds", {**DEEPSEEK, **EXPLICIT_REASONING})
    p = _profile_on("work", "ds", harness="pi")
    env = runner.harness_child_env(p, harnesses.get("pi"), base_env={})
    assert env[pi_provider.ENV_REASONING_EFFORT] == "high"
    assert env[pi_provider.ENV_REASONING_FORMAT] == "deepseek"

    cmd = runner.harness_launch_args(p, harnesses.get("pi"), ["--continue"])
    assert cmd[cmd.index("--thinking") + 1] == "high"
    assert cmd.index("--thinking") < cmd.index("--continue")

    written = json.loads((p.config_dir / "pi" / "settings.json").read_text())
    assert written["defaultThinkingLevel"] == "high"


def test_pi_rejects_a_format_without_an_effort(home):
    _provider("ds", {**DEEPSEEK, "openai_reasoning_format": "deepseek"})
    p = _profile_on("work", "ds", harness="pi")
    with pytest.raises(runner.RunnerError, match="reasoning_effort"):
        runner.harness_child_env(p, harnesses.get("pi"), base_env={})


def test_pi_profile_effort_without_a_format_launches_without_reasoning(
    home, caplog
):
    # A provider that cannot encode the profile's effort must not take the
    # session down with it (gds6, 2026-10-22: fireworks + reasoning_effort).
    _provider("ds", {**DEEPSEEK, "reasoning_effort": "low"})
    p = _profile_on("work", "ds", harness="pi")
    with caplog.at_level("WARNING", logger="claude_launcher.pi_provider"):
        env = runner.harness_child_env(p, harnesses.get("pi"), base_env={})
    assert pi_provider.ENV_REASONING_EFFORT not in env
    assert pi_provider.ENV_REASONING_FORMAT not in env

    cmd = runner.harness_launch_args(p, harnesses.get("pi"), ["--continue"])
    assert "--thinking" not in cmd
    written = json.loads((p.config_dir / "pi" / "settings.json").read_text())
    assert "defaultThinkingLevel" not in written
    assert any(
        "openai_reasoning_format" in record.getMessage()
        for record in caplog.records
    )


def test_pi_caller_effort_beats_the_profile(home):
    _provider("ds", {**DEEPSEEK, **EXPLICIT_REASONING})
    p = _profile_on("work", "ds", harness="pi")
    env = runner.harness_child_env(
        p, harnesses.get("pi"), base_env={}, effort="low"
    )
    assert env[pi_provider.ENV_REASONING_EFFORT] == "low"
    assert env[pi_provider.ENV_REASONING_FORMAT] == "deepseek"

    cmd = runner.harness_launch_args(
        p, harnesses.get("pi"), [], effort="low"
    )
    assert cmd[cmd.index("--thinking") + 1] == "low"
    written = json.loads((p.config_dir / "pi" / "settings.json").read_text())
    assert written["defaultThinkingLevel"] == "low"


def test_pi_caller_effort_the_provider_cannot_encode_is_refused(home):
    # Only an explicit request is a requirement we may fail; a profile
    # default is dropped instead (the test above).
    _provider("ds", DEEPSEEK)
    p = _profile_on("work", "ds", harness="pi")
    with pytest.raises(runner.RunnerError, match="openai_reasoning_format"):
        runner.harness_child_env(
            p, harnesses.get("pi"), base_env={}, effort="high"
        )


def test_pi_off_leaves_reasoning_to_the_caller(home):
    _provider("ds", {**DEEPSEEK, **EXPLICIT_REASONING})
    p = _profile_on("work", "ds", harness="pi")
    settings = p.config_dir / "pi" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"defaultThinkingLevel": "high"}))

    env = runner.harness_child_env(
        p, harnesses.get("pi"), base_env={}, effort="off"
    )
    assert pi_provider.ENV_REASONING_EFFORT not in env
    assert pi_provider.ENV_REASONING_FORMAT not in env

    cmd = runner.harness_launch_args(
        p, harnesses.get("pi"), [], effort="off"
    )
    assert "--thinking" not in cmd
    # The level an earlier launch wrote is not left behind for this session.
    written = json.loads(settings.read_text())
    assert "defaultThinkingLevel" not in written


def test_pi_declares_off_so_a_session_can_take_reasoning_over():
    assert "off" in harnesses.get("pi").efforts


def test_pi_carries_the_openai_reasoning_format(home):
    _provider(
        "ds",
        {
            **DEEPSEEK,
            "reasoning_effort": "medium",
            "openai_reasoning_format": "openai",
        },
    )
    p = _profile_on("work", "ds", harness="pi")
    env = runner.harness_child_env(p, harnesses.get("pi"), base_env={})
    assert env[pi_provider.ENV_REASONING_EFFORT] == "medium"
    assert env[pi_provider.ENV_REASONING_FORMAT] == "openai"


def test_harness_without_reasoning_translation_rejects_the_field(home):
    p = profile.create("km")
    lineage.set_harness(p, "kimi")
    store.set_profile_field(p.name, "reasoning_effort", "high")
    with pytest.raises(runner.RunnerError, match="cannot translate.*reasoning_effort"):
        runner.harness_child_env(p, harnesses.get("kimi"), base_env={})


def test_pi_refuses_a_provider_without_an_openai_endpoint(home):
    _provider("old", {"env": LEGACY_ENV})  # /anthropic path: openai unknown
    p = _profile_on("work", "old", harness="pi")
    with pytest.raises(runner.RunnerError, match="endpoints.openai"):
        runner.harness_child_env(p, harnesses.get("pi"), base_env={})


def test_pi_falls_back_to_provider_api_key_without_stored_token(home):
    _provider("ds", DEEPSEEK)
    p = _profile_on("work", "ds", harness="pi")
    env = runner.harness_child_env(p, harnesses.get("pi"), base_env={})
    assert env["ANTHROPIC_API_KEY"] == "sk-deepseek"


@pytest.mark.parametrize("harness", ["claude", "pi"])
@pytest.mark.parametrize("key_field", ["api_key", "api-key"])
@pytest.mark.parametrize("profile_key", [None, "", "   ", "sk-profile"])
@pytest.mark.parametrize("stored", [None, "", "  \n", "sk-stored"])
def test_yaml_key_fallback_and_stored_token_precedence(
    home, harness, key_field, profile_key, stored
):
    _provider("ds", {**{k: v for k, v in DEEPSEEK.items() if k != "api_key"},
                     key_field: "sk-provider"})
    p = _profile_on("work", "ds", harness=harness)
    store.update(lambda doc: doc["profiles"][p.name].update({key_field: profile_key}))
    if stored is not None:
        (p.config_dir / credentials.TOKEN_FILENAME).write_text(stored, encoding="utf-8")
    if harness == "claude":
        env = runner.child_env(p, with_token=True, base_env={})
        token_env = "ANTHROPIC_AUTH_TOKEN"
    else:
        env = runner.harness_child_env(p, harnesses.get(harness), base_env={})
        token_env = "ANTHROPIC_API_KEY"
    expected = (stored or "").strip() or (profile_key or "").strip() or "sk-provider"
    assert env[token_env] == expected


@pytest.mark.parametrize("harness", ["claude", "pi"])
def test_clear_token_restores_yaml_profile_key_after_inherited_token(home, harness):
    _provider("ds", DEEPSEEK)
    parent = _profile_on("parent", "ds")
    child = _profile_on("child", "ds", harness=harness)
    lineage.set_parent(child, parent.name)
    store.set_profile_field(child.name, "api_key", "sk-profile")
    credentials.save_token(parent, "sk-parent")
    credentials.save_token(child, "sk-child")

    def key():
        if harness == "claude":
            return runner.child_env(child, with_token=True, base_env={})["ANTHROPIC_AUTH_TOKEN"]
        return runner.harness_child_env(child, harnesses.get(harness), base_env={})["ANTHROPIC_API_KEY"]

    assert key() == "sk-child"
    assert cli_main(["set-token", "child", "--clear"]) == 0
    assert key() == "sk-parent"
    assert cli_main(["set-token", "parent", "--clear"]) == 0
    assert key() == "sk-profile"
    store.set_profile_field(child.name, "api_key", None)
    assert key() == "sk-deepseek"


def test_migration_preserves_declared_profile_api_key(home):
    _provider("ds", DEEPSEEK)
    p = _profile_on("work", "ds")
    store.set_profile_field(p.name, "api_key", "sk-profile")
    store.set_profile_field(p.name, "env", {"ANTHROPIC_MODEL": "pinned"})
    before = runner.child_env(p, with_token=True, base_env={})["ANTHROPIC_AUTH_TOKEN"]
    assert cli_main(["migrate-config"]) == 0
    assert store.profile_entry(p.name)["api_key"] == "sk-profile"
    assert runner._api_key_for(p) == "sk-profile"
    assert runner.child_env(p, with_token=True, base_env={})["ANTHROPIC_AUTH_TOKEN"] == before


@pytest.mark.parametrize("harness", ["claude", "pi"])
@pytest.mark.parametrize("key_field", ["api_key", "api-key"])
def test_migration_preserves_profile_key_null_clear(home, harness, key_field):
    _provider("ds", DEEPSEEK)
    parent = _profile_on("parent", "ds")
    child = _profile_on("child", "ds", harness=harness)
    lineage.set_parent(child, parent.name)
    store.set_profile_field(parent.name, "api_key", "sk-parent")
    store.update(lambda doc: doc["profiles"][child.name].update({
        key_field: None, "env": {"ANTHROPIC_MODEL": "pinned"}
    }))

    def key():
        if harness == "claude":
            return runner.child_env(child, with_token=True, base_env={})["ANTHROPIC_AUTH_TOKEN"]
        return runner.harness_child_env(child, harnesses.get(harness), base_env={})["ANTHROPIC_API_KEY"]

    assert key() == "sk-deepseek"
    assert cli_main(["migrate-config"]) == 0
    assert store.profile_entry(child.name)["api_key"] is None
    assert key() == "sk-deepseek"


@pytest.mark.parametrize("key_field", ["api_key", "api-key"])
@pytest.mark.parametrize("key", ["sk-template", None])
def test_migration_preserves_declared_template_api_key(key_field, key):
    doc = {"template": {key_field: key, "env": {"ANTHROPIC_MODEL": "pinned"}}}
    converted, _ = migrate_config.convert(doc)
    assert converted["template"]["api_key"] == key
    assert provider_spec.from_entry(converted["template"], "template", profile=True).api_key == key
    assert migrate_config.convert(converted)[0] == converted


@pytest.mark.parametrize("parent_field", ["api_key", "api-key"])
@pytest.mark.parametrize("child_field", ["api_key", "api-key"])
def test_yaml_key_inheritance_and_null_clear(home, parent_field, child_field):
    _provider("ds", DEEPSEEK)
    parent = _profile_on("parent", "ds")
    child = _profile_on("child", "ds")
    lineage.set_parent(child, parent.name)
    store.set_profile_field(parent.name, parent_field, "sk-parent-yaml")
    assert runner._api_key_for(child) == "sk-parent-yaml"
    store.set_profile_field(child.name, child_field, "sk-child-yaml")
    assert runner._api_key_for(child) == "sk-child-yaml"
    store.update(lambda doc: doc["profiles"][child.name].update({child_field: None}))
    assert runner._api_key_for(child) == "sk-deepseek"


def test_pi_option_env_and_settings_channel(home):
    _provider("ds", DEEPSEEK)
    p = _profile_on("work", "ds", harness="pi")
    store.set_profile_field(
        p.name,
        "harness_options",
        {"pi": {"env": {"PI_FLAG": "1"}, "settings": {"hideThinkingBlock": True}}},
    )
    home_dir = p.config_dir / "pi"
    home_dir.mkdir(parents=True)
    (home_dir / "settings.json").write_text(json.dumps({"keep": "me"}))
    env = runner.harness_child_env(p, harnesses.get("pi"), base_env={})
    assert env["PI_FLAG"] == "1"
    written = json.loads((home_dir / "settings.json").read_text())
    assert written == {
        "keep": "me",
        "hideThinkingBlock": True,
        "compaction": {"reserveTokens": 100_000},
    }


def test_pi_extension_reads_the_context_window_variable():
    text = pi_provider.extension_path().read_text(encoding="utf-8")
    # The default export reads CLAUNCH_PI_* from the process environment;
    # registerFromEnv takes the prefix so the simulation runner can register
    # a second provider from CLAUNCH_SIMJ_*.
    assert 'registerFromEnv(pi, process.env, "CLAUNCH_PI_")' in text
    assert "env[`${prefix}CONTEXT_WINDOW`]" in text
    assert "contextWindow: 128000" not in text


def test_pi_output_budget_is_profile_scoped_and_clears_inherited_values(home):
    _provider("ds", DEEPSEEK)
    p = _profile_on("work", "ds", harness="pi")
    store.set_profile_field(p.name, "harness_options", {"pi": {"env": {"CLAUNCH_PI_MAX_TOKENS": "384000"}}})
    env = runner.harness_child_env(p, harnesses.get("pi"), base_env={pi_provider.ENV_MAX_TOKENS: "123"})
    assert env[pi_provider.ENV_MAX_TOKENS] == "384000"
    assert env[pi_provider.ENV_CONTEXT_WINDOW] == "1000000"
    other = _profile_on("other", "ds", harness="pi")
    other_env = runner.harness_child_env(other, harnesses.get("pi"), base_env=env)
    assert pi_provider.ENV_MAX_TOKENS not in other_env


@pytest.mark.parametrize("value", ["0", "-1", "1.5", "384000garbage", "1000001"])
def test_pi_rejects_invalid_output_budget(home, value):
    _provider("ds", DEEPSEEK)
    p = _profile_on("work", "ds", harness="pi")
    store.set_profile_field(p.name, "harness_options", {"pi": {"env": {"CLAUNCH_PI_MAX_TOKENS": value}}})
    with pytest.raises(runner.RunnerError, match="CLAUNCH_PI_MAX_TOKENS"):
        runner.harness_child_env(p, harnesses.get("pi"), base_env={})


@pytest.mark.parametrize("contract", [
    pytest.param("pi_output_tokens.test.mjs", id="pi_output_budget_extension_contract"),
    pytest.param("pi_reasoning.test.mjs", id="pi_reasoning_extension_contract"),
    pytest.param("pi_api_key.test.mjs", id="pi_api_key_reference_extension_contract"),
])
def test_the_pi_extension_contract_holds(contract):
    """One rule -- node's own runner exits 0 on the contract file -- over the
    three contract files that were once asked one function each. Each case is
    a separate oracle, and the case id is the name of the function it came
    from."""
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the Pi extension contract")
    result = subprocess.run(
        [node, "--test", str(Path(__file__).with_name(contract))],
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


# --- migration -----------------------------------------------------------------------


def test_migrate_provider_env_reproduces_the_claude_env(home):
    _provider("old", {"env": LEGACY_ENV, "allowed_harnesses": ["claude", "pi"]})
    doc, report = migrate_config.convert(store.load())
    entry = doc["providers"]["old"]
    assert "env" not in entry
    assert entry["allowed_harnesses"] == ["claude", "pi"]
    assert entry["api_key"] == "sk-legacy"
    assert entry["endpoints"] == {"anthropic": "https://api.example.com/anthropic"}
    assert entry["models"] == {"default": "flash", "small": "flash", "large": "pro"}
    assert entry["harness_options"] == {"claude": {"model_tag": "[1m]"}}
    assert doc["version"] == 2
    assert any("endpoints.openai left empty" in w for w in report.warnings)
    # Same variables reach Claude, minus the dropped empty pins, plus FABLE.
    after = translators.claude(provider_spec.from_entry(entry, "t")).env
    expected = {k: v for k, v in LEGACY_ENV.items() if v != ""}
    expected["ANTHROPIC_DEFAULT_FABLE_MODEL"] = "pro[1m]"
    assert after == expected


def test_migrate_keeps_unreproducible_keys_under_claude_options(home):
    env = {**LEGACY_ENV, "ANTHROPIC_DEFAULT_SONNET_MODEL": "other[1m]", "CLAUDE_CODE_X": "1"}
    _provider("old", {"env": env})
    doc, _ = migrate_config.convert(store.load())
    kept = doc["providers"]["old"]["harness_options"]["claude"]["env"]
    # Sonnet's variable is the ``medium`` role's now (claunch-h6qjq): an id of
    # its own is reproduced as models.medium, not kept as a raw pin.
    assert kept == {"CLAUDE_CODE_X": "1"}
    assert doc["providers"]["old"]["models"]["medium"] == "other"
    after = translators.claude(provider_spec.from_entry(doc["providers"]["old"], "t")).env
    for key, value in env.items():
        if value != "":
            assert after[key] == value


def test_migrate_lifts_claude_reasoning_effort_and_keeps_backend_format(home):
    _provider(
        "old",
        {
            "env": {**LEGACY_ENV, "CLAUDE_CODE_EFFORT_LEVEL": "high"},
            "openai_reasoning_format": "deepseek",
        },
    )
    doc, _ = migrate_config.convert(store.load())
    entry = doc["providers"]["old"]
    assert entry["reasoning_effort"] == "high"
    assert entry["openai_reasoning_format"] == "deepseek"
    assert "CLAUDE_CODE_EFFORT_LEVEL" not in (
        entry.get("harness_options", {}).get("claude", {}).get("env", {})
    )
    assert translators.claude(provider_spec.from_entry(entry, "t")).env[
        "CLAUDE_CODE_EFFORT_LEVEL"
    ] == "high"


def test_migrate_absorbs_round1_pi_block_and_profile_env(home):
    _provider(
        "old",
        {
            "env": LEGACY_ENV,
            "harnesses": {"pi": {"base_url": "https://api.example.com", "models": ["flash", "pro"], "default_model": "flash"}},
        },
    )
    p = _profile_on("work", "old")
    settings.set_env(
        p,
        {
            "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "600000",
            "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1",
            "ANTHROPIC_MODEL": "flash-pinned[1m]",
        },
    )
    doc, _ = migrate_config.convert(store.load())
    prov = doc["providers"]["old"]
    assert "harnesses" not in prov
    assert prov["endpoints"]["openai"] == "https://api.example.com"
    prof = doc["profiles"]["work"]
    assert "env" not in prof
    assert prof["auto_compact_at"] == 600_000
    assert prof["models"] == {"default": "flash-pinned"}
    # The profile pinned ANTHROPIC_MODEL alone; the role would also move
    # SONNET, so the old SONNET value is pinned back to keep the outcome.
    assert prof["harness_options"]["claude"] == {
        "model_tag": "[1m]",
        "env": {
            "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1",
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "flash[1m]",
        },
    }
    before = {**LEGACY_ENV, **settings.get_env(p)}
    after = providers.claude_env(p, "old", doc)
    for key, value in before.items():
        if value != "":
            assert after[key] == value, key
    # Idempotent.
    again, report = migrate_config.convert(doc)
    assert again == doc and not report.changed


def test_migrate_command_writes_backup_and_is_repeatable(home, capsys):
    _provider("old", {"env": LEGACY_ENV})
    assert cli_main(["migrate-config", "--dry-run"]) == 0
    assert "env" in store.load()["providers"]["old"]
    assert cli_main(["migrate-config"]) == 0
    doc = store.load()
    assert "env" not in doc["providers"]["old"] and doc["version"] == 2
    backup = store.path().with_name(store.path().name + migrate_config.BACKUP_SUFFIX)
    assert backup.is_file() and "sk-legacy" in backup.read_text(encoding="utf-8")
    capsys.readouterr()
    assert cli_main(["migrate-config"]) == 0
    assert "already at the current schema" in capsys.readouterr().out


def test_store_refuses_a_newer_schema(home):
    store.path().write_text("version: 99\n", encoding="utf-8")
    with pytest.raises(store.StoreError, match="upgrade claunch"):
        store.load()


def test_compact_window_for_another_harness_comes_from_the_spec_only(home, monkeypatch):
    from claude_launcher.daemon import ctxsize
    from claude_launcher.daemon.session import SessionDef

    p = profile.create("cx")
    lineage.set_harness(p, "codex")
    monkeypatch.setenv(ctxsize.COMPACT_WINDOW_ENV, "111000")
    settings.set_env(p, {ctxsize.COMPACT_WINDOW_ENV: "222000"})
    ctxsize.forget()
    assert ctxsize.compact_window_of(SessionDef(name="s", harness="codex", profile="cx")) is None
    store.set_profile_field(p.name, "auto_compact_at", 900_000)
    ctxsize.forget()
    assert ctxsize.compact_window_of(SessionDef(name="s", harness="codex", profile="cx")) == 900_000


def test_providers_listing_shows_the_spec(home, capsys):
    _provider("ds", {**DEEPSEEK, **EXPLICIT_REASONING})
    _provider("old", {"env": LEGACY_ENV})
    assert cli_main(["providers"]) == 0
    out = capsys.readouterr().out
    assert "openai: https://api.example.com" in out
    assert "models: default=flash, small=flash, large=pro" in out
    assert "context_window=1000000  auto_compact_at=900000" in out
    assert (
        "reasoning_effort=high  openai_reasoning_format=deepseek" in out
    )
    assert "legacy env (run `claunch migrate-config`)" in out


# --- template ----------------------------------------------------------------------


def test_template_layer_applies_under_every_profile_without_copying(home, capsys):
    store.update(lambda doc: doc.update({"template": {
        "auto_compact_at": 400_000,
        "harness_options": {"claude": {"env": {"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "0"}}},
    }}))
    assert cli_main(["create", "fresh", "--no-seed"]) == 0
    assert "applied template" not in capsys.readouterr().out
    # The new entry stays clean; the template is read at launch instead.
    entry = store.profile_entry("fresh")
    assert "auto_compact_at" not in entry and "harness_options" not in entry
    p = profile.require("fresh")
    env = runner.child_env(p, with_token=True, base_env={})
    assert env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "400000"
    assert env["CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"] == "0"
    # A field the profile sets wins; option maps merge key by key.
    store.set_profile_field("fresh", "auto_compact_at", 100_000)
    store.set_profile_field("fresh", "harness_options", {"claude": {"env": {"MINE": "1"}}})
    env = runner.child_env(p, with_token=True, base_env={})
    assert env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "100000"
    assert env["CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"] == "0"
    assert env["MINE"] == "1"


def test_a_key_with_no_value_clears_the_template_and_parent(home):
    store.update(lambda doc: doc.update({"template": {
        "auto_compact_at": 400_000,
        "harness_options": {"claude": {"env": {"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "0"}}},
        "env": {"GIT_CONFIG_GLOBAL": "/x/tpl", "KEEP": "1"},
    }}))
    root = profile.create("root")
    kid = profile.create("kid")
    lineage.set_parent(kid, "root")
    store.set_profile_field("root", "env", {"PARENT_ONLY": "p"})
    # As written by hand in the YAML (``auto_compact_at:``); the field setter
    # treats None as "remove the key".
    store.update(lambda doc: doc["profiles"]["kid"].update({"auto_compact_at": None}))
    store.set_profile_field("kid", "harness_options", {"claude": {"env": {
        "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": None,
    }}})
    store.set_profile_field("kid", "env", {"GIT_CONFIG_GLOBAL": None, "PARENT_ONLY": None})
    env = runner.child_env(kid, with_token=True, base_env={})
    assert "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in env
    assert "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS" not in env
    assert "GIT_CONFIG_GLOBAL" not in env and "PARENT_ONLY" not in env
    assert env["KEEP"] == "1"
    # The parent itself still gets both.
    env = runner.child_env(root, with_token=True, base_env={})
    assert env["GIT_CONFIG_GLOBAL"] == "/x/tpl" and env["PARENT_ONLY"] == "p"
    assert env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "400000"


def test_env_clear_cli_writes_a_key_with_no_value(home, capsys):
    store.update(lambda doc: doc.update({"template": {"env": {"G": "t"}}}))
    profile.create("w")
    assert cli_main(["env", "w", "OTHER=1"]) == 0
    assert cli_main(["env", "w", "--clear", "G"]) == 0
    assert store.profile_entry("w")["env"] == {"OTHER": "1", "G": None}
    assert "G  (cleared" in capsys.readouterr().out
    # A later set keeps the clear of another key.
    assert cli_main(["env", "w", "MORE=2"]) == 0
    assert store.profile_entry("w")["env"]["G"] is None
    capsys.readouterr()
    assert cli_main(["env", "w", "--effective"]) == 0
    out = capsys.readouterr().out
    assert "G=" not in out and "OTHER=1" in out


def test_the_provider_wins_over_the_template(home):
    # Order, lowest first: template < provider < profile chain.
    _provider("ds", {**DEEPSEEK, "harness_options": {"claude": {"env": {"SHARED": "provider"}}}})
    store.update(lambda doc: doc.update({"template": {
        "auto_compact_at": 400_000,
        "reasoning_effort": "low",
        "harness_options": {"claude": {"env": {"SHARED": "template", "TPL_ONLY": "t"}}},
        "env": {"COMMON": "template"},
    }}))
    p = _profile_on("work", "ds")
    spec = providers.spec_for(p)
    assert spec.auto_compact_at == 900_000          # the provider's
    assert spec.reasoning_effort == "low"           # the provider leaves it unset
    env = runner.child_env(p, with_token=True, base_env={})
    assert env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "900000"
    assert env["SHARED"] == "provider" and env["TPL_ONLY"] == "t"
    assert env["COMMON"] == "template"
    # The profile chain is over both.
    store.set_profile_field("work", "auto_compact_at", 800_000)
    store.set_profile_field("work", "harness_options", {"claude": {"env": {"SHARED": "own"}}})
    env = runner.child_env(p, with_token=True, base_env={})
    assert env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "800000"
    assert env["SHARED"] == "own"


def test_the_provider_env_wins_over_the_template_env(home):
    _provider("old", {"env": {"ANTHROPIC_BASE_URL": "https://x", "PICK": "provider"}})
    store.update(lambda doc: doc.update({"template": {"env": {"PICK": "template"}}}))
    p = _profile_on("work", "old")
    env = runner.child_env(p, with_token=True, base_env={})
    assert env["PICK"] == "provider"
    store.set_profile_field("work", "env", {"PICK": "own"})
    assert runner.child_env(p, with_token=True, base_env={})["PICK"] == "own"


def test_compact_problem_names_both_values_and_their_layers(home):
    _provider("small", {"context_window": 128_000})
    store.update(lambda doc: doc.update({"template": {"auto_compact_at": 400_000}}))
    p = _profile_on("work", "small")
    problem = providers.compact_problem(p)
    assert "auto_compact_at 400000 (from the template)" in problem
    assert "context_window 128000 (from provider 'small')" in problem
    assert providers.compact_problems() == {"work": problem}
    # `claunch run` refuses before launching anything.
    with pytest.raises(runner.RunnerError, match="exceeds context_window"):
        runner.run(p, [])
    # A key with no value on the profile drops the template's threshold.
    store.update(lambda doc: doc["profiles"]["work"].update({"auto_compact_at": None}))
    assert providers.compact_problem(p) is None
    # A threshold that fits is fine.
    store.set_profile_field("work", "auto_compact_at", 100_000)
    assert providers.compact_problem(p) is None
    assert providers.compact_problems() == {}


def test_daemon_start_prints_the_problems(home, capsys, monkeypatch):
    from claude_launcher import cli_sessions, daemon_client

    _provider("small", {"context_window": 128_000})
    store.update(lambda doc: doc.update({"template": {"auto_compact_at": 400_000}}))
    _profile_on("work", "small")
    monkeypatch.setattr(daemon_client, "connect", lambda *a, **k: object())
    # a managed session's shell is refused 'daemon start' (claunch-5hjjt)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    assert cli_main(["daemon", "start"]) == 0
    err = capsys.readouterr().err
    assert "error: profile 'work': auto_compact_at 400000" in err
    assert "sessions on work will be refused" in err


def test_profiles_api_lists_the_problems(home):
    from claude_launcher.daemon import api

    _provider("small", {"context_window": 128_000})
    store.update(lambda doc: doc.update({"template": {"auto_compact_at": 400_000}}))
    _profile_on("work", "small")
    problems = api._compact_problems(store.load())
    assert list(problems) == ["work"] and "exceeds context_window" in problems["work"]


def test_session_on_a_mismatched_profile_is_refused(home):
    from claude_launcher.daemon import harness as harness_mod

    _provider("small", {"context_window": 128_000})
    store.update(lambda doc: doc.update({"template": {"auto_compact_at": 400_000}}))
    _profile_on("work", "small")
    sdef = harness_mod.SessionDef(name="s", harness="claude", profile="work", cwd=str(home))
    with pytest.raises(harness_mod.HarnessError, match="exceeds context_window"):
        harness_mod.normalize(sdef)


def test_migrate_converts_the_template_env_block(home):
    store.update(lambda doc: doc.update({"template": {"env": {
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "400000",
        "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "0",
    }}}))
    doc, report = migrate_config.convert(store.load())
    assert doc["template"] == {
        "auto_compact_at": 400_000,
        "harness_options": {"claude": {"env": {"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "0"}}},
    }
    again, rep2 = migrate_config.convert(doc)
    assert again == doc and not rep2.changed


def test_migrate_keeps_a_common_template_env(home):
    # No backend key: the block is the common env and stays where every
    # harness reads it, like a profile's env does.
    store.update(lambda doc: doc.update({"version": 2, "template": {
        "auto_compact_at": 400_000,
        "env": {"GIT_CONFIG_GLOBAL": "/x/gitconfig"},
    }}))
    doc, report = migrate_config.convert(store.load())
    assert doc["template"]["env"] == {"GIT_CONFIG_GLOBAL": "/x/gitconfig"}
    assert "harness_options" not in doc["template"]
    assert not report.changed


def test_common_env_reaches_every_harness_along_the_parent_chain(home):
    store.update(lambda doc: doc.update({"template": {"env": {"GIT_CONFIG_GLOBAL": "/x/root"}}}))
    root = profile.create("root")
    assert settings.get_env(root) == {}
    child = profile.create("kid")
    lineage.set_parent(child, "root")
    for name in ("claude", "pi"):
        env = runner.harness_child_env(child, harnesses.get(name), base_env={})
        assert env["GIT_CONFIG_GLOBAL"] == "/x/root", name
    store.set_profile_field("root", "env", {"GIT_CONFIG_GLOBAL": "/x/parent"})
    env = runner.harness_child_env(child, harnesses.get("pi"), base_env={})
    assert env["GIT_CONFIG_GLOBAL"] == "/x/parent"
    store.set_profile_field("kid", "env", {"GIT_CONFIG_GLOBAL": "/x/kid"})
    env = runner.harness_child_env(child, harnesses.get("pi"), base_env={})
    assert env["GIT_CONFIG_GLOBAL"] == "/x/kid"


# --- pi builtin tools --------------------------------------------------------------


def test_pi_launch_loads_the_tools_extension_on_every_provider(home):
    _provider("ds", DEEPSEEK)
    custom = _profile_on("work", "ds", harness="pi")
    plain = profile.create("plain")
    lineage.set_harness(plain, "pi")
    entry = harnesses.get("pi")
    tools = str(pi_provider.tools_extension_path())
    activity = str(pi_provider.activity_extension_path())
    cmd = runner.harness_launch_args(custom, entry, [])
    assert cmd[:4] == ["--extension", activity, "--extension", tools]
    assert cmd[4:6] == ["--extension", str(pi_provider.extension_path())]
    cmd = runner.harness_launch_args(plain, entry, ["-p", "hi"])
    assert cmd == ["--extension", activity, "--extension", tools, "-p", "hi"]
    env = runner.harness_child_env(custom, entry, base_env={pi_provider.ENV_TOOLS: "stale"})
    assert pi_provider.ENV_TOOLS not in env  # all tools: nothing to narrow


def test_pi_tools_can_be_switched_off_per_profile(home):
    _provider("ds", DEEPSEEK)
    p = _profile_on("work", "ds", harness="pi")
    entry = harnesses.get("pi")
    # full_read off: the extension still loads for the cflow tools
    # (flow_status, flow_select, flow_report -- claunch-cb3kh, claunch-pb1jz)
    # and the env names them
    store.set_profile_field(p.name, "harness_options", {"pi": {"tools": {"full_read": False}}})
    cmd = runner.harness_launch_args(p, entry, [])
    assert str(pi_provider.tools_extension_path()) in cmd
    env = runner.harness_child_env(p, entry, base_env={})
    assert env[pi_provider.ENV_TOOLS] == "flow_status,flow_select,flow_report"
    # every builtin off: no extension, an empty set
    store.set_profile_field(p.name, "harness_options", {"pi": {"tools": {
        name: False for name in pi_provider.BUILTIN_TOOLS}}})
    cmd = runner.harness_launch_args(p, entry, [])
    assert str(pi_provider.tools_extension_path()) not in cmd
    assert str(pi_provider.activity_extension_path()) in cmd
    env = runner.harness_child_env(p, entry, base_env={})
    assert env[pi_provider.ENV_TOOLS] == ""
    store.set_profile_field(p.name, "harness_options", {"pi": {"tools": {"full_read": "no"}}})
    with pytest.raises(runner.RunnerError, match="true/false"):
        runner.harness_launch_args(p, entry, [])


def test_pi_tools_extension_registers_full_read():
    text = pi_provider.tools_extension_path().read_text(encoding="utf-8")
    assert 'name: "full_read"' in text
    assert "CLAUNCH_PI_TOOLS" in text
    assert "registerTool" in text


def test_pi_harness_declares_exactly_the_builtin_tools(home):
    # Session tools are validated against the harness declaration while the
    # extension registers BUILTIN_TOOLS; a name in one and not the other is
    # either refused though it exists or accepted though nothing registers it
    # (claunch-rjkez: flow_* were refused with "known: full_read").
    assert tuple(harnesses.get("pi").tools) == pi_provider.BUILTIN_TOOLS
    text = pi_provider.tools_extension_path().read_text(encoding="utf-8")
    for name in pi_provider.BUILTIN_TOOLS:
        assert f'name: "{name}"' in text


# --- per-session tools (SessionDef, spawn policy, run --tools, `claunch tools`) ---


def test_sessiondef_tools_round_trip_and_validation(home):
    from claude_launcher.daemon import harness as dh

    sdef = dh.SessionDef.from_dict({"name": "s", "harness": "pi", "tools": "full_read, full_read"})
    assert sdef.tools == ("full_read",)
    assert dh.SessionDef.from_dict(sdef.to_dict()).tools == ("full_read",)
    assert dh.SessionDef.from_dict({"name": "s", "harness": "pi", "tools": []}).tools == ()
    assert "tools" not in dh.SessionDef.from_dict({"name": "s"}).to_dict()
    assert dh.SessionDef.from_dict({"name": "s"}).tools is None
    _provider("ds", DEEPSEEK)
    _profile_on("work", "ds", harness="pi")
    with pytest.raises(dh.HarnessError, match="unknown tool 'nope'"):
        dh.normalize(dh.SessionDef.from_dict({"name": "s", "profile": "work", "tools": ["nope"]}))
    with pytest.raises(dh.HarnessError, match="no builtin tools"):
        dh.normalize(dh.SessionDef.from_dict({"name": "s", "profile": "work:claude", "tools": ["full_read"]}))


@pytest.mark.parametrize("chosen", [
    ["full_read", "flow_status", "flow_select"],
    ["full_read", "flow_status", "flow_select", "flow_report"],
])
def test_session_may_name_the_flow_tools(home, chosen):
    from claude_launcher.daemon import harness as dh

    _provider("ds", DEEPSEEK)
    p = _profile_on("work", "ds", harness="pi")
    sdef = dh.normalize(dh.SessionDef.from_dict({"name": "s", "profile": "work", "tools": chosen}))
    assert sdef.tools == tuple(chosen)
    entry = harnesses.get("pi")
    assert cli.parse_tools_flag(",".join(chosen), entry) == chosen
    env = runner.harness_child_env(p, entry, base_env={}, tools=list(sdef.tools))
    if tuple(chosen) == pi_provider.BUILTIN_TOOLS:
        assert pi_provider.ENV_TOOLS not in env  # the full set: nothing to narrow
    else:
        assert env[pi_provider.ENV_TOOLS] == ",".join(chosen)


def test_session_tools_override_the_profile_default(home):
    _provider("ds", DEEPSEEK)
    p = _profile_on("work", "ds", harness="pi")
    store.set_profile_field(p.name, "harness_options", {"pi": {"tools": {
        name: False for name in pi_provider.BUILTIN_TOOLS}}})
    entry = harnesses.get("pi")
    tools_ext = str(pi_provider.tools_extension_path())
    # Profile default: off.
    assert tools_ext not in runner.harness_launch_args(p, entry, [])
    # Session says on: the extension loads and the env names the set.
    cmd = runner.harness_launch_args(p, entry, [], tools=["full_read"])
    assert tools_ext in cmd
    env = runner.harness_child_env(p, entry, base_env={}, tools=["full_read"])
    assert env[pi_provider.ENV_TOOLS] == "full_read"
    env = runner.harness_child_env(p, entry, base_env={}, tools=list(pi_provider.BUILTIN_TOOLS))
    assert pi_provider.ENV_TOOLS not in env  # the full set: nothing to narrow
    # Session says none while the profile default is on.
    store.set_profile_field(p.name, "harness_options", {})
    env = runner.harness_child_env(p, entry, base_env={}, tools=[])
    assert env[pi_provider.ENV_TOOLS] == ""
    assert tools_ext not in runner.harness_launch_args(p, entry, [], tools=[])


def test_spawn_inherits_gates_and_resets_tools(home):
    from claude_launcher import spawn as spawn_mod

    _provider("ds", DEEPSEEK)
    _profile_on("work", "ds", harness="pi")
    parent = {"name": "p", "harness": "pi", "profile": "work", "cwd": str(home), "tools": ["full_read"]}
    policy = spawn_mod.SpawnPolicy(allow_args=False)
    child = spawn_mod.check(policy, {"name": "c"}, parent=parent, depth=0)
    assert child["tools"] == ["full_read"]
    with pytest.raises(spawn_mod.SpawnDenied):
        spawn_mod.check(policy, {"name": "c", "tools": []}, parent=parent, depth=0)
    policy = spawn_mod.SpawnPolicy(allow_args=True, allow_profile=True)
    child = spawn_mod.check(policy, {"name": "c", "tools": "none"}, parent=parent, depth=0)
    assert child["tools"] == []
    child = spawn_mod.check(policy, {"name": "c", "tools": ["full_read"]}, parent=parent, depth=0)
    assert child["tools"] == ["full_read"]
    # A harness flip drops the inherited choice unless the request set one.
    profile.create("cl")
    child = spawn_mod.check(policy, {"name": "c", "profile": "cl"}, parent=parent, depth=0)
    assert "tools" not in child


def test_run_tools_flag_and_profile_default_command(home, monkeypatch, capsys):
    _provider("ds", DEEPSEEK)
    _profile_on("work", "ds", harness="pi")
    reached = {}

    def fake_plain_spawn(prof, entry, args, *, cwd=None, borrow=None, tools=None):
        reached["cmd"] = runner.harness_launch_args(prof, entry, list(args), tools=tools)
        reached["env"] = runner.harness_child_env(prof, entry, base_env={}, tools=tools)
        return 0

    monkeypatch.setattr(runner, "_plain_spawn", fake_plain_spawn)
    monkeypatch.setattr(harnesses.Harness, "available", lambda self: True)
    assert cli_main(["run", "work:pi", "--no-worktree", "--tools", "none"]) == 0
    assert str(pi_provider.tools_extension_path()) not in reached["cmd"]
    assert reached["env"][pi_provider.ENV_TOOLS] == ""
    assert cli_main(["run", "work:pi", "--no-worktree", "--tools", "full_read"]) == 0
    assert str(pi_provider.tools_extension_path()) in reached["cmd"]
    assert cli_main(["run", "work:pi", "--no-worktree", "--tools", "bogus"]) == 1
    capsys.readouterr()
    # `claunch tools` writes the profile default and shows it.
    assert cli_main(["tools", "work", "--off", "full_read"]) == 0
    out = capsys.readouterr().out
    assert "full_read    off" in out
    assert store.profile_entry("work")["harness_options"]["pi"]["tools"] == {"full_read": False}
    assert cli_main(["tools", "work", "--on", "full_read"]) == 0
    assert "harness_options" not in store.profile_entry("work")
    out = capsys.readouterr().out
    for name in pi_provider.BUILTIN_TOOLS:
        assert f"{name:<12} on" in out
    # A flow tool can be switched off by name, and the listing says so.
    assert cli_main(["tools", "work", "--off", "flow_report"]) == 0
    out = capsys.readouterr().out
    assert "flow_report  off" in out and "flow_status  on" in out


# --- the xlarge tier (Fable) above large (Opus) ---------------------------------------


def test_xlarge_follows_large_unless_set():
    spec = provider_spec.from_entry({"models": {"default": "flash", "large": "pro"}}, "p")
    assert spec.model("xlarge") == "pro"
    assert spec.model_list() == ("flash", "pro")
    env = translators.claude(spec).env
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "pro"
    assert env["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "pro"
    spec = provider_spec.from_entry(
        {"models": {"default": "flash", "large": "pro", "xlarge": "max"}}, "p"
    )
    assert spec.model_list() == ("flash", "pro", "max")
    env = translators.claude(spec).env
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "pro"
    assert env["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "max"


def test_legacy_env_keeps_xlarge_only_when_it_differs():
    same = provider_spec.from_legacy_env(
        {"ANTHROPIC_DEFAULT_OPUS_MODEL": "pro", "ANTHROPIC_DEFAULT_FABLE_MODEL": "pro"}
    )
    assert same.models == {"large": "pro"}
    apart = provider_spec.from_legacy_env(
        {"ANTHROPIC_DEFAULT_OPUS_MODEL": "pro", "ANTHROPIC_DEFAULT_FABLE_MODEL": "max"}
    )
    assert apart.models == {"large": "pro", "xlarge": "max"}
    assert translators.claude(apart).env["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "max"


def test_profile_layer_moving_large_moves_fable_unless_xlarge_is_pinned(home):
    _provider("ds", DEEPSEEK)
    p = _profile_on("work", "ds")
    store.set_profile_field(p.name, "models", {"large": "bigger"})
    env = providers.claude_env(p)
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "bigger[1m]"
    assert env["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "bigger[1m]"
    store.set_profile_field(p.name, "models", {"large": "bigger", "xlarge": "biggest"})
    env = providers.claude_env(p)
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "bigger[1m]"
    assert env["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "biggest[1m]"
    # The provider pins xlarge: a profile moving only large leaves Fable alone.
    store.set_profile_field(p.name, "models", {"large": "bigger"})
    doc_models = dict(DEEPSEEK["models"], xlarge="provider-max")
    _provider("ds", dict(DEEPSEEK, models=doc_models))
    env = providers.claude_env(p)
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "bigger[1m]"
    assert env["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "provider-max[1m]"


def test_claude_alias_vars_are_read_off_the_role_table():
    """``--model=sonnet`` is resolved through ANTHROPIC_DEFAULT_SONNET_MODEL.

    Those variables are already in :data:`CLAUDE_MODEL_VARS` -- one per role --
    so the alias names are derived from that table rather than typed beside it.
    A role added there adds its alias, and the two directions cannot disagree.
    """
    assert provider_spec.CLAUDE_ALIAS_VARS == {
        "sonnet": "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "haiku": "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        "opus": "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "fable": "ANTHROPIC_DEFAULT_FABLE_MODEL",
    }
    for alias, var in provider_spec.CLAUDE_ALIAS_VARS.items():
        assert alias == alias.lower()
        assert var in provider_spec.CLAUDE_MODEL_KEYS


def test_every_declared_claude_model_has_an_alias_variable(home):
    """The harness's own choices must each be resolvable.

    ``harnesses.yaml`` lists what the Claude picker offers; the alias table is
    what says which environment variable decides where each one lands. A model
    added to the declaration without one would be offered and then shown with
    nothing beside it, with no error to notice.
    """
    entry = harnesses.registry()["claude"]
    assert set(entry.models) <= set(provider_spec.CLAUDE_ALIAS_VARS)
