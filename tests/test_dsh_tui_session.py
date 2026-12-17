"""dsh-tui PTY session helpers: launch env, session id claim, slash commands."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from dataclasses import replace

import pytest

from claude_launcher import dsh_provider, harnesses, lineage, profile, store
from claude_launcher.daemon import dsh_tui_session, harness
from claude_launcher.daemon.dsh_tui_session import DshTuiSession
from claude_launcher.daemon.harness import SessionDef


def _profile_for(name: str, harness_name: str):
    p = profile.create(name)
    lineage.set_harness(p, harness_name)
    return p


def _set_provider(runtime):
    store.update(
        lambda doc: doc.setdefault("providers", {}).update(
            {
                "fireworks": {
                    "endpoints": {"openai": "https://api.fireworks.ai/inference/v1"},
                    "models": {
                        "default": "accounts/fireworks/models/deepseek-v4p1-flash-1214"
                    },
                    "context_window": 131072,
                    "reasoning_effort": "medium",
                    "openai_reasoning_format": "deepseek",
                }
            }
        )
    )
    store.set_profile_field(runtime.name, "provider", "fireworks")


def test_dsh_tui_declares_bracketed_paste_readiness(home):
    entry = harnesses.get("dsh-tui")
    assert entry.input_readiness == "bracketed-paste"
    assert entry.provider_adapter == dsh_provider.ADAPTER


def test_dsh_tui_build_command_skips_launchpad_and_targets_cwd(home, tmp_path):
    runtime = _profile_for("tui", "dsh-tui")
    _set_provider(runtime)
    cwd = str(tmp_path)
    sdef = harness.normalize(
        SessionDef(name="tui1", profile="tui:dsh-tui", cwd=cwd)
    )
    argv, env, _ = harness.build_command(sdef)
    assert env["DSH_TUI_NO_LAUNCHPAD"] == "1"
    assert env["DSH_TUI_BACKEND"] == "dsh"
    assert env["DSH_TUI_WORKSPACE_TARGET"] == cwd
    assert "DSH_TUI_RESUME_SESSION" not in env
    isolated = runtime.config_dir / "dsh-tui" / "homes" / "tui1"
    assert env["HOME"] == str(isolated)
    assert env["USERPROFILE"] == str(isolated)
    assert env["DSH_HOME"] == str(runtime.config_dir / "dsh-tui")
    assert "--patch" in argv
    assert "--resume" not in argv

    resumed = replace(sdef, conversation_id="sid-123")
    _argv2, env2, _ = harness.build_command(resumed, restoring=True)
    assert env2["DSH_TUI_RESUME_SESSION"] == "sid-123"
    assert env2["DSH_TUI_NO_LAUNCHPAD"] == "1"
    assert "DSH_TUI_WORKSPACE_TARGET" not in env2


def test_dsh_tui_session_id_reads_last_run_and_claims_only_a_new_id(tmp_path):
    home = tmp_path / "home"
    prefs = home / ".dsh-tui"
    prefs.mkdir(parents=True)
    (prefs / "last-run.json").write_text(
        json.dumps(
            {"backendId": "dsh", "sessionId": "sid-a", "cwd": str(tmp_path)}
        ),
        encoding="utf-8",
    )
    assert dsh_tui_session.read_session_id(home) == "sid-a"
    assert dsh_tui_session.snapshot(home) == "sid-a"
    assert dsh_tui_session.claim_new(home, "sid-a", timeout=0) is None

    (prefs / "last-run.json").write_text(
        json.dumps({"backendId": "dsh", "sessionId": "sid-b"}),
        encoding="utf-8",
    )
    assert dsh_tui_session.claim_new(home, "sid-a", timeout=0) == "sid-b"

    # Another backend's record is not this harness's session.
    (prefs / "last-run.json").write_text(
        json.dumps({"backendId": "claude", "sessionId": "other-backend"}),
        encoding="utf-8",
    )
    assert dsh_tui_session.read_session_id(home) is None
    (prefs / "resume.txt").write_text("sid-fallback\n", encoding="utf-8")
    assert dsh_tui_session.read_session_id(home) == "sid-fallback"


def test_dsh_tui_claim_new_waits_for_the_record_to_appear(tmp_path):
    home = tmp_path / "home"
    prefs = home / ".dsh-tui"

    def writer():
        time.sleep(0.2)
        prefs.mkdir(parents=True, exist_ok=True)
        (prefs / "last-run.json").write_text(
            json.dumps({"backendId": "dsh", "sessionId": "sid-new"}),
            encoding="utf-8",
        )

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        assert dsh_tui_session.claim_new(home, None, timeout=2.0) == "sid-new"
    finally:
        thread.join()


def test_dsh_tui_send_command_types_a_slash_command(tmp_path, monkeypatch):
    session = object.__new__(DshTuiSession)
    calls = []

    async def paste(text, *, enter=False):
        calls.append((text, enter))

    monkeypatch.setattr(session, "paste", paste)
    asyncio.run(session.send_command("effort high"))
    asyncio.run(session.send_command("/model"))
    assert calls == [("/effort high", True), ("/model", True)]


def test_manager_stages_the_dsh_tui_driver(home, tmp_path):
    from claude_launcher.daemon.manager import SessionManager

    runtime = _profile_for("tui", "dsh-tui")
    _set_provider(runtime)
    async def run():
        mgr = SessionManager(
            idle_threshold=60.0, scrollback=100, restore_default=True
        )
        session = mgr.stage(
            SessionDef(name="tui-stage", profile="tui:dsh-tui", cwd=str(tmp_path))
        )
        try:
            assert isinstance(session, DshTuiSession)
        finally:
            mgr.discard("tui-stage")

    asyncio.run(run())
