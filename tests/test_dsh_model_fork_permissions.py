"""dsh model vocabulary, fork refusal and full-auto projection (issue .4)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import yaml

from claude_launcher import (
    credentials,
    dsh_provider,
    harnesses,
    input_options,
    lineage,
    profile,
    provider_spec,
    spawn,
    store,
)
from claude_launcher.daemon import api, cflow2_exec, cflow2_web, harness
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.cflow2.frontend import compile_text

ROLES = list(provider_spec.MODEL_ROLES)


def _profile_for(name: str, harness_name: str):
    p = profile.create(name)
    lineage.set_harness(p, harness_name)
    return p


def _set_fireworks(runtime, *, models=None, **extra):
    provider = {
        "endpoints": {"openai": "https://api.fireworks.ai/inference/v1"},
        "models": models
        or {
            "default": "accounts/fireworks/models/deepseek-v4p1-flash-1214",
            "small": "accounts/fireworks/models/deepseek-v4p1-mini",
            "large": "accounts/fireworks/models/deepseek-v4p1-pro",
        },
        "context_window": 131072,
        "reasoning_effort": "medium",
        "openai_reasoning_format": "deepseek",
    }
    provider.update(extra)
    store.update(
        lambda doc: doc.setdefault("providers", {}).update({"fireworks": provider})
    )
    store.set_profile_field(runtime.name, "provider", "fireworks")
    credentials.save_token(runtime, "secret-token")


def _rows(overlay):
    doc = yaml.safe_load(overlay.read_text(encoding="utf-8"))
    out = {}
    for entry in doc:
        if isinstance(entry, dict) and "id" in entry:
            out[entry["id"]] = entry.get("config")
    return out


def test_packaged_dsh_harnesses_declare_role_models_efforts_and_full_auto(home):
    for name in ("dsh-acp", "dsh-tui"):
        entry = harnesses.get(name)
        assert entry.models == ROLES
        assert entry.efforts == ["low", "medium", "high"]
        assert entry.skip_permissions_args == [dsh_provider.FULL_ACCESS_ARG]


def test_dsh_model_is_a_role_word_projected_to_the_provider_id(home, tmp_path):
    runtime = _profile_for("work", "dsh-acp")
    _set_fireworks(runtime)
    sdef = harness.normalize(
        SessionDef(
            name="dsh1",
            profile="work:dsh-acp",
            cwd=str(tmp_path),
            model="large",
            effort="high",
        )
    )
    argv, env, _ = harness.build_command(sdef)
    rows = _rows(runtime.config_dir / "dsh-acp" / dsh_provider.PROVIDER_PATCH_FILE)
    assert rows["agent-default-model"]["model"] == (
        "accounts/fireworks/models/deepseek-v4p1-pro"
    )
    assert rows["agent-default-model"]["reasoningEffort"] == "high"
    # dsh-acp's own config row pins a default provider/model ahead of
    # agent-default-model; the overlay must override it too.
    assert rows["acp"]["provider"] == dsh_provider.ROUTE_PROVIDER
    assert rows["acp"]["model"] == "accounts/fireworks/models/deepseek-v4p1-pro"
    assert not any(
        arg == "--model" or arg.startswith("--model=") for arg in argv
    )
    assert env["DSH_HOME"] == str(runtime.config_dir / "dsh-acp")


def test_dsh_effort_for_session_prefers_explicit_then_provider_default(home, tmp_path):
    runtime = _profile_for("work", "dsh-acp")
    _set_fireworks(runtime)
    default = harness.normalize(
        SessionDef(name="dsh-effort", profile="work:dsh-acp", cwd=str(tmp_path))
    )
    explicit = harness.normalize(
        SessionDef(
            name="dsh-effort",
            profile="work:dsh-acp",
            cwd=str(tmp_path),
            effort="high",
        )
    )
    assert dsh_provider.effort_for_session(default) == "medium"
    assert dsh_provider.effort_for_session(explicit) == "high"


def test_dsh_model_role_reverse_mapping_and_unmapped_ids():
    spec = SimpleNamespace(
        models={
            "default": "accounts/fireworks/models/deepseek-v4p1-flash-1214",
            "large": "accounts/fireworks/models/deepseek-v4p1-pro",
        }
    )
    assert dsh_provider.role_for_model(
        spec, "accounts/fireworks/models/deepseek-v4p1-flash-1214"
    ) == "default"
    assert dsh_provider.role_for_model(
        spec, "accounts/fireworks/models/deepseek-v4p1-pro"
    ) == "large"
    assert dsh_provider.role_for_model(spec, "some-unknown/model") is None
    assert dsh_provider.role_for_model(spec, "") is None


def test_dsh_spawn_preset_keeps_role_and_refuses_declaredless_role(home):
    runtime = _profile_for("work", "dsh-acp")
    _set_fireworks(runtime)
    child = {"harness": "dsh-acp", "profile": "work:dsh-acp", "model": "large"}
    spawn._resolve_model_preset(child)
    assert child["model"] == "large"

    child = {"harness": "dsh-acp", "profile": "work:dsh-acp", "model": "default"}
    spawn._resolve_model_preset(child)
    assert child["model"] == "default"

    _set_fireworks(
        runtime,
        models={"default": "accounts/fireworks/models/deepseek-v4p1-flash-1214"},
    )
    child = {"harness": "dsh-acp", "profile": "work:dsh-acp", "model": "large"}
    with pytest.raises(spawn.SpawnDenied, match="models.large"):
        spawn._resolve_model_preset(child)


def test_dsh_input_options_and_tier_preview_follow_provider_roles(home):
    runtime = _profile_for("work", "dsh-acp")
    _set_fireworks(
        runtime,
        models={
            "default": "accounts/fireworks/models/deepseek-v4p1-flash-1214",
            "large": "accounts/fireworks/models/deepseek-v4p1-pro",
        },
    )
    catalog = input_options.Catalog("work:dsh-acp")
    models = catalog.models_for("work", "dsh-acp")
    assert "default" in models
    assert "large" in models
    assert "small" not in models

    from claude_launcher.daemon import model_tiers

    doc = store.load()
    resolved = model_tiers.resolved_model("work", "dsh-acp", "large", doc)
    assert resolved == {
        "model": "accounts/fireworks/models/deepseek-v4p1-pro",
        "source": "provider",
    }
    choices = model_tiers._model_choices(runtime, "dsh-acp", doc)
    assert "large" in choices and "small" not in choices


def test_dsh_profile_from_env_knows_dsh_home(home, monkeypatch):
    runtime = _profile_for("work", "dsh-acp")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("DSH_HOME", str(runtime.config_dir / "dsh-acp"))
    assert input_options.profile_from_env() == "work"


def test_dsh_full_auto_overlay_and_sentinel_are_stripped(home, tmp_path, monkeypatch):
    runtime = _profile_for("work", "dsh-acp")
    _set_fireworks(runtime)
    monkeypatch.setattr(dsh_provider.sys, "platform", "linux")
    monkeypatch.delenv("DSH_PERMISSION_MODE", raising=False)
    sdef = harness.normalize(
        SessionDef(
            name="dsh2",
            profile="work:dsh-acp",
            cwd=str(tmp_path),
            args=(dsh_provider.FULL_ACCESS_ARG,),
        )
    )
    argv, env, _ = harness.build_command(sdef)
    assert dsh_provider.FULL_ACCESS_ARG not in argv
    rows = _rows(runtime.config_dir / "dsh-acp" / dsh_provider.PROVIDER_PATCH_FILE)
    assert rows["sandbox-policy"] == {"mode": "danger-full-access"}
    assert rows["approval"] == {"policy": "never"}
    assert env["DSH_PERMISSION_MODE"] == "danger-full-access"

    off = harness.normalize(
        SessionDef(name="dsh3", profile="work:dsh-acp", cwd=str(tmp_path))
    )
    _argv, env_off, _ = harness.build_command(off)
    rows_off = _rows(runtime.config_dir / "dsh-acp" / dsh_provider.PROVIDER_PATCH_FILE)
    assert rows_off["sandbox-policy"] == {"mode": "workspace-write"}
    assert rows_off["approval"] == {"policy": "ask"}
    assert env_off["DSH_PERMISSION_MODE"] == "workspace-write"


def test_dsh_permission_preset_platform_defaults_and_env():
    assert dsh_provider.permission_preset(
        full_auto=False, harness_name="dsh-tui", platform="win32", env={}
    ) == ("danger-full-access", "never")
    assert dsh_provider.permission_preset(
        full_auto=False, harness_name="dsh-acp", platform="win32", env={}
    ) == ("workspace-write", "ask")
    assert dsh_provider.permission_preset(
        full_auto=False,
        harness_name="dsh-acp",
        platform="linux",
        env={"DSH_PERMISSION_MODE": "read-only"},
    ) == ("read-only", "ask")
    assert dsh_provider.permission_preset(
        full_auto=False,
        harness_name="dsh-tui",
        platform="linux",
        env={"DSH_PERMISSION_MODE": "danger-full-access"},
    ) == ("danger-full-access", "never")
    assert dsh_provider.permission_preset(
        full_auto=True,
        harness_name="dsh-acp",
        platform="linux",
        env={"DSH_PERMISSION_MODE": "workspace-write"},
    ) == ("danger-full-access", "never")


def test_dsh_tui_isolates_home_and_writes_session_model_effort_prefs(home, tmp_path):
    runtime = _profile_for("tui", "dsh-tui")
    _set_fireworks(runtime)
    sdef = harness.normalize(
        SessionDef(
            name="tuitest",
            profile="tui:dsh-tui",
            cwd=str(tmp_path),
            model="small",
            effort="high",
        )
    )
    _argv, env, _ = harness.build_command(sdef)
    home_dir = runtime.config_dir / "dsh-tui" / "homes" / "tuitest"
    assert env["HOME"] == str(home_dir)
    assert env["USERPROFILE"] == str(home_dir)
    prefs = home_dir / ".dsh-tui"
    assert json.loads((prefs / "model.json").read_text(encoding="utf-8")) == {
        "provider": dsh_provider.ROUTE_PROVIDER,
        "model": "accounts/fireworks/models/deepseek-v4p1-mini",
    }
    assert json.loads((prefs / "effort.json").read_text(encoding="utf-8")) == {
        "effort": "high"
    }

    other = harness.normalize(
        SessionDef(name="tuiother", profile="tui:dsh-tui", cwd=str(tmp_path))
    )
    _argv, env_other, _ = harness.build_command(other)
    assert env_other["HOME"] == str(
        runtime.config_dir / "dsh-tui" / "homes" / "tuiother"
    )
    assert env_other["HOME"] != env["HOME"]
    # The first session's home keeps its own prefs.
    assert json.loads((prefs / "model.json").read_text(encoding="utf-8"))[
        "model"
    ] == "accounts/fireworks/models/deepseek-v4p1-mini"


def test_dsh_fork_is_refused_with_a_clear_reason_for_both_harnesses(tmp_path):
    for name in ("dsh-acp", "dsh-tui"):
        parent = {
            "harness": name,
            "conversation_id": "conv-1",
            "profile": "",
            "cwd": str(tmp_path),
        }
        assert spawn.can_fork(parent) is False
        child = {"harness": name, "args": []}
        with pytest.raises(spawn.SpawnDenied, match="not supported") as exc:
            spawn._fork_parents_conversation(child, parent, {})
        assert name in str(exc.value)

        sdef = SimpleNamespace(
            to_dict=lambda n=name: {
                "harness": n,
                "conversation_id": "conv-1",
            }
        )
        origin = SimpleNamespace(
            exited=False,
            archived_at=None,
            held_at=None,
            paused_at=None,
            sdef=sdef,
        )
        why = api.quick_fork_blocked(origin, "kid")
        assert "does not support conversation fork" in why
        assert name in why
        assert "no conversation to copy" in why

        session = SimpleNamespace(sdef=sdef)
        refusal = cflow2_exec.harness_fork_refusal(session)
        assert "does not support conversation fork" in refusal
        assert name in refusal


def test_dsh_rejects_the_fork_precheck_input():
    chart = compile_text(
        "cflow: 2\nname: fork-input\n"
        "inputs:\n  bookkeeping_fork: {type: bool, default: false, precheck: fork}\n"
        "nodes: {work: {prompt: work}}\nbody: work\n"
    )
    for name in ("dsh-acp", "dsh-tui"):
        out = cflow2_web.inputs_check(
            chart, {"bookkeeping_fork": True}, harness=name
        )
        assert out["ok"] is False
        assert any(
            "does not support conversation fork" in message
            for message in out["errors"].values()
        )
