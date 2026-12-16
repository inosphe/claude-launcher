"""Session settings snapshot and the settings/auth/runtime env split.

Covers claunch-yjrha.1 (parent claunch-yjrha invariants 1-9):

- ``runner.env_axis`` is the single classification; settings snapshots never
  carry auth or runtime keys, and neither does the persisted session record.
- The first launch captures a snapshot; resume/restore reads it plus explicit
  ``SessionDef.env`` overrides and never re-reads template/profile settings.
- Auth is resolved fresh on every launch (token rotation is reflected) without
  changing the settings surface or the MCP ``tools/list`` fingerprint.
- A pre-snapshot session migrates with one capture whose values equal the old
  ``runner.child_env`` resolution; a capture failure leaves no partial record.
"""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest

from claude_launcher import credentials, mcp_surface, profile as profile_mod
from claude_launcher import runner, settings, template
from claude_launcher.daemon import harness as harness_mod
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager

TS = mcp_surface.TOOL_SEARCH_ENV
SE = mcp_surface.SURFACE_ENV

CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip())\n"
)


@pytest.fixture(autouse=True)
def _clean_ambient_mcp_env(monkeypatch):
    """Do not let the test runner's own session env leak into launch env."""
    for name in (TS, SE):
        monkeypatch.delenv(name, raising=False)


def _fake_claude_build_command(sdef, *, restoring=False, opening=""):
    return [sys.executable, "-u", "-c", CHILD], {"CLAUNCH_SESSION": sdef.name}, sdef.cwd


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


def _sdef(tmp_path, name="s1", profile="work", **kwargs) -> SessionDef:
    return SessionDef(
        name=name, harness="claude", profile=profile, cwd=str(tmp_path), **kwargs
    )


# --------------------------------------------------------------------------- #
# 1. one classification; snapshots and serialization exclude auth/runtime
# --------------------------------------------------------------------------- #
def test_env_axis_is_one_disjoint_classification():
    for key in (
        TS, SE, "CLAUDE_CODE_EFFORT_LEVEL", "ANTHROPIC_MODEL", "FOO",
        "CLAUNCH_PI_MODELS", "CLAUNCH_PI_CONTEXT_WINDOW",
        "CLAUNCH_PI_REASONING_EFFORT", "CLAUNCH_PI_API", "CLAUNCH_PI_TOOLS",
    ):
        assert runner.env_axis(key) == runner.SETTINGS
    for key in (
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "CLAUNCH_MCP_TOKEN",
        "CLAUNCH_SYNC_TOKEN",
        "GEMINI_API_KEY",
        "GITHUB_TOKEN",
        "NPM_TOKEN",
        "HF_TOKEN",
        "MY_SECRET",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_ACCESS_KEY_ID",
    ):
        assert runner.env_axis(key) == runner.AUTH, key
    for key in (
        "CLAUDE_CONFIG_DIR",
        "CLAUNCH_SESSION",
        "CLAUNCH_MCP_URL",
        "CLAUNCH_SCRATCH",
        "CLAUNCH_TEST_DIR",
        "CLAUNCH_PROJECT",
        "CLAUNCH_PI_BASE_URL",
        "CLAUNCH_PI_STREAM_USAGE",
        "CODEX_HOME",
        "TERM",
    ):
        assert runner.env_axis(key) == runner.RUNTIME, key
    # A harness-declared token env is auth even when its name is unusual.
    assert runner.env_axis("ACME_TOKEN", extra_auth=("ACME_TOKEN",)) == runner.AUTH


def test_snapshot_keeps_only_settings_and_never_credentials():
    snapshot = runner.make_settings_snapshot(
        {
            TS: "false",
            SE: "eco",
            "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1",
            "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-secret",
            "ANTHROPIC_AUTH_TOKEN": "backend-secret",
            "ANTHROPIC_API_KEY": "api-key-secret",
            "GITHUB_TOKEN": "gh-secret",
            "NPM_TOKEN": "npm-secret",
            "HF_TOKEN": "hf-secret",
            "AWS_SECRET_ACCESS_KEY": "aws-secret",
            "AWS_SESSION_TOKEN": "aws-session-token",
            "CLAUNCH_MCP_TOKEN": "mcp-token",
            "CLAUDE_CONFIG_DIR": "/profiles/work",
            "CLAUNCH_SESSION": "s1",
        },
        {TS: "template", SE: "profile"},
    )
    assert snapshot["version"] == 1
    assert snapshot["captured_at"]
    assert snapshot["env"] == {
        TS: "false",
        SE: "eco",
        "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1",
    }
    assert snapshot["sources"] == {TS: "template", SE: "profile"}
    blob = json.dumps(snapshot)
    for secret in (
        "sk-ant-secret", "backend-secret", "api-key-secret", "gh-secret",
        "npm-secret", "hf-secret", "aws-secret", "aws-session-token", "mcp-token",
    ):
        assert secret not in blob


def test_stored_snapshot_with_tampered_auth_or_runtime_keys_is_cleaned():
    cleaned = runner.clean_settings_snapshot(
        {
            "version": 1,
            "captured_at": "2026-01-01T00:00:00+00:00",
            "env": {TS: "false", "ANTHROPIC_AUTH_TOKEN": "leak", "CLAUDE_CONFIG_DIR": "/x"},
            "sources": {TS: "template", "ANTHROPIC_AUTH_TOKEN": "profile"},
        }
    )
    assert cleaned["env"] == {TS: "false"}
    assert cleaned["sources"] == {TS: "template"}
    assert runner.clean_settings_snapshot("nope") is None


def test_session_def_round_trips_snapshot_and_old_records_have_none():
    plain = SessionDef(name="plain", harness="claude", profile="work")
    assert plain.settings_snapshot is None
    assert "settings_snapshot" not in plain.to_dict()
    assert SessionDef.from_dict(plain.to_dict()) == plain

    snapshot = runner.make_settings_snapshot(
        {TS: "false", SE: "eco"}, {TS: "template", SE: "profile"},
        captured_at="2026-12-16T07:00:00+00:00",
    )
    sdef = SessionDef(
        name="snap", harness="claude", profile="work", settings_snapshot=snapshot
    )
    record = sdef.to_dict()
    assert record["settings_snapshot"] == snapshot
    assert SessionDef.from_dict(record) == sdef
    # An old record without the field reads as no snapshot (migration path).
    old = dict(record)
    old.pop("settings_snapshot")
    assert SessionDef.from_dict(old).settings_snapshot is None


def test_capture_excludes_profile_and_provider_credentials(home):
    from claude_launcher import store

    profile = profile_mod.create("work")
    settings.set_env(profile, {TS: "false", "MY_FEATURE": "on"})
    store.update(lambda doc: doc.setdefault("providers", {}).update({
        "glm": {
            "env": {
                "ANTHROPIC_BASE_URL": "https://api.example.com/inference",
                "ANTHROPIC_AUTH_TOKEN": "plaintext-key",
                "CLAUDE_CODE_OAUTH_TOKEN": "",
            }
        }
    }))
    store.set_profile_field("work", "provider", "glm")
    credentials.save_token(profile, "backend-secret")
    template.set_env({TS: "false", "FROM_TEMPLATE": "yes"})

    snapshot = harness_mod.settings_snapshot_for(_sdef("/tmp"))
    assert snapshot["env"][TS] == "false"
    assert snapshot["env"]["MY_FEATURE"] == "on"
    assert snapshot["env"]["FROM_TEMPLATE"] == "yes"
    assert snapshot["sources"][TS] == "profile"
    assert snapshot["sources"]["FROM_TEMPLATE"] == "template"
    blob = json.dumps(snapshot)
    for secret in ("plaintext-key", "backend-secret", "ANTHROPIC_AUTH_TOKEN",
                   "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"):
        assert secret not in blob
    sdef = _sdef("/tmp", settings_snapshot=snapshot)
    assert "backend-secret" not in json.dumps(sdef.to_dict())


# --------------------------------------------------------------------------- #
# 2-5, 9. launch/restore resolution, override precedence, migration
# --------------------------------------------------------------------------- #
def test_build_command_uses_snapshot_not_changed_template_and_auth_is_fresh(home, tmp_path):
    profile = profile_mod.create("work")
    credentials.save_token(profile, "token-old")
    template.set_env({TS: "false", SE: "eco", "FROM_TEMPLATE": "v1"})
    sdef = _sdef(tmp_path)

    first_snapshot = harness_mod.settings_snapshot_for(sdef)
    sdef = replace(sdef, settings_snapshot=first_snapshot)
    _argv, env_before, _cwd = harness_mod.build_command(sdef, restoring=True)
    assert env_before[TS] == "false"
    assert env_before[SE] == "eco"
    assert env_before["FROM_TEMPLATE"] == "v1"
    assert env_before[runner.OAUTH_TOKEN_ENV] == "token-old"

    # Template and profile env change after capture; token rotates too.
    template.set_env({TS: "true", SE: "legacy", "FROM_TEMPLATE": "v2", "NEW_KEY": "x"})
    settings.set_env(profile, {TS: "true"})
    credentials.save_token(profile, "token-new")

    _argv, env_after, _cwd = harness_mod.build_command(sdef, restoring=True)
    assert env_after[TS] == "false"
    assert env_after[SE] == "eco"
    assert env_after["FROM_TEMPLATE"] == "v1"
    assert "NEW_KEY" not in env_after
    assert env_after[runner.OAUTH_TOKEN_ENV] == "token-new"
    # Auth rotation changed only auth; settings values are identical.
    assert {k: env_after[k] for k in (TS, SE, "FROM_TEMPLATE")} == {
        k: env_before[k] for k in (TS, SE, "FROM_TEMPLATE")
    }


def test_explicit_session_env_overrides_snapshot_and_falls_back_to_snapshot(home, tmp_path):
    profile_mod.create("work")
    template.set_env({TS: "false", SE: "eco"})
    sdef = _sdef(tmp_path)
    snapshot = harness_mod.settings_snapshot_for(sdef)
    sdef = replace(sdef, settings_snapshot=snapshot)
    overridden = replace(sdef, env={TS: "true", SE: "legacy"})

    # Template changes later; removing the override returns to the snapshot,
    # never to the live template.
    template.set_env({TS: "auto", SE: "eco"})
    _argv, env_override, _cwd = harness_mod.build_command(overridden, restoring=True)
    assert env_override[TS] == "true" and env_override[SE] == "legacy"

    removed = replace(overridden, env={})
    _argv, env_snapshot, _cwd = harness_mod.build_command(removed, restoring=True)
    assert env_snapshot[TS] == "false" and env_snapshot[SE] == "eco"


def test_first_launch_equals_old_child_env_resolution_for_migration(home, tmp_path):
    profile_mod.create("work")
    template.set_env({TS: "false", SE: "eco", "FEATURE_FLAG": "on"})
    sdef_without_snapshot = _sdef(tmp_path)

    # The old resolution: what runner.child_env still produces directly.
    old_env = runner.child_env(
        profile_mod.require_selector("work"), with_token=False, base_env={}
    )
    snapshot = harness_mod.settings_snapshot_for(sdef_without_snapshot)
    captured = replace(sdef_without_snapshot, settings_snapshot=snapshot)
    _argv, launch_env, _cwd = harness_mod.build_command(
        captured, restoring=True
    )
    for key in (TS, SE, "FEATURE_FLAG"):
        assert launch_env[key] == old_env[key]
    assert snapshot["env"][TS] == old_env[TS]
    assert snapshot["env"][SE] == old_env[SE]


# --------------------------------------------------------------------------- #
# 6. display equals launch; /api/profiles stays live for new sessions
# --------------------------------------------------------------------------- #
def test_snapshot_view_matches_launch_and_profile_listing_stays_live(home, tmp_path):
    from claude_launcher.daemon import api, profile_facts
    from claude_launcher.daemon.api import h_profiles

    class _Request:
        def __init__(self):
            self.app = {"profile_facts": profile_facts.ProfileFacts(interval=0)}

    profile_mod.create("work")
    template.set_env({TS: "false", SE: "eco"})
    facts = profile_facts.ProfileFacts(interval=0)
    sdef = _sdef(tmp_path)
    snapshot = harness_mod.settings_snapshot_for(sdef)
    sdef = replace(sdef, settings_snapshot=snapshot)

    _argv, launch_env, _cwd = harness_mod.build_command(sdef, restoring=True)
    view = api._session_tool_search_view(SimpleNamespace(sdef=sdef), facts)
    assert view["effective"] == launch_env[TS] == "false"
    assert view["source"] == "template"
    assert view["surface"] == launch_env[SE] == "eco"

    # Template edit afterwards: the session view stays on the snapshot, while
    # the profile listing (/api/profiles, new-session guidance) is live.
    template.set_env({TS: "true", SE: "legacy"})
    view_after = api._session_tool_search_view(SimpleNamespace(sdef=sdef), facts)
    assert view_after == view
    _argv, launch_after, _cwd = harness_mod.build_command(sdef, restoring=True)
    assert launch_after[TS] == "false" and launch_after[SE] == "eco"

    listing = json.loads(asyncio.run(h_profiles(_Request())).text)
    rows = {
        row["profile"]: row
        for row in listing["profile_details"]
        if row.get("explicit") is False
    }
    assert rows["work"]["enable_tool_search"] == "true"
    assert rows["work"]["mcp_surface"] == "legacy"
    # Overrides still apply on top of the snapshot and revert to it.
    overridden = replace(sdef, env={TS: "true"})
    view_override = api._session_tool_search_view(
        SimpleNamespace(sdef=overridden), facts
    )
    assert view_override["effective"] == "true" and view_override["source"] == "session"
    cleared = replace(overridden, env={})
    assert api._session_tool_search_view(
        SimpleNamespace(sdef=cleared), facts
    )["effective"] == "false"


# --------------------------------------------------------------------------- #
# 7-8. MCP tools/list fingerprint and invalidations
# --------------------------------------------------------------------------- #
def _endpoint(environments):
    from claude_launcher import mcp_forward, mcp_server, request_context
    from claude_launcher.daemon import mcp_endpoint

    request_context.set_mode(request_context.DAEMON)
    endpoint = mcp_endpoint.Endpoint(
        KEY,
        server=lambda: mcp_server.SERVER,
        workers=1,
        session_source=lambda name: (environments[name], "/work"),
    )
    return endpoint, mcp_forward, request_context


KEY = "settings-snapshot-test-key"


def _headers(session, *, mcp_id=None):
    from claude_launcher import mcp_forward
    from claude_launcher.daemon import mcp_endpoint

    headers = {
        mcp_endpoint.SESSION_HEADER: session,
        "Authorization": f"Bearer {mcp_forward.session_token(KEY, session)}",
        "Accept": "application/json, text/event-stream",
    }
    if mcp_id:
        headers[mcp_endpoint.MCP_SESSION_HEADER] = mcp_id
    return headers


def _rpc(method, msg_id=1, **params):
    return {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params}


def test_mcp_surface_fingerprint_and_invalidations_across_resume_and_auth_rotation(
    home, tmp_path
):
    from claude_launcher import request_context
    from claude_launcher.daemon import mcp_endpoint

    profile = profile_mod.create("work")
    credentials.save_token(profile, "token-1")
    template.set_env({TS: "false", SE: "eco"})
    sdef = _sdef(tmp_path)
    snapshot = harness_mod.settings_snapshot_for(sdef)
    sdef = replace(sdef, settings_snapshot=snapshot)

    _argv, env_first, _cwd = harness_mod.build_command(sdef, restoring=True)
    environments = {"s1": env_first}
    endpoint, _mcp_forward, _rc = _endpoint(environments)
    request_context.set_mode(request_context.DAEMON)
    try:
        status, _answer, extra = asyncio.run(endpoint.http_post(
            _headers("s1"), _rpc("initialize", protocolVersion="2025-06-18")))
        assert status == 200
        mcp_id = extra[mcp_endpoint.MCP_SESSION_HEADER]
        status, listed, _ = asyncio.run(endpoint.http_post(
            _headers("s1", mcp_id=mcp_id), _rpc("tools/list", 2)))
        assert status == 200
        names = [t["name"] for t in listed["result"]["tools"]]
        assert names == ["help", "call"]
        fp = mcp_surface.metrics(listed["result"]["tools"])["fingerprint"]
        stats = endpoint.surface_stats("s1")
        assert stats["mode"] == mcp_surface.ECO
        assert stats["invalidations"] == 0

        # Template edit + resume: snapshot keeps the same settings env.
        template.set_env({TS: "true", SE: "legacy"})
        _argv, env_resumed, _cwd = harness_mod.build_command(sdef, restoring=True)
        environments["s1"] = env_resumed
        status, listed, _ = asyncio.run(endpoint.http_post(
            _headers("s1", mcp_id=mcp_id), _rpc("tools/list", 3)))
        assert status == 200
        assert mcp_surface.metrics(listed["result"]["tools"])["fingerprint"] == fp
        stats = endpoint.surface_stats("s1")
        assert stats["mode"] == mcp_surface.ECO and stats["invalidations"] == 0

        # Token rotation changes auth only: reflected in env, same surface.
        credentials.save_token(profile, "token-2")
        _argv, env_rotated, _cwd = harness_mod.build_command(sdef, restoring=True)
        assert env_rotated[runner.OAUTH_TOKEN_ENV] == "token-2"
        environments["s1"] = env_rotated
        status, listed, _ = asyncio.run(endpoint.http_post(
            _headers("s1", mcp_id=mcp_id), _rpc("tools/list", 4)))
        assert status == 200
        assert mcp_surface.metrics(listed["result"]["tools"])["fingerprint"] == fp
        assert endpoint.surface_stats("s1")["invalidations"] == 0

        # An explicit override changes the surface: new fingerprint/invalidation.
        overridden = replace(sdef, env={TS: "true", SE: "legacy"})
        _argv, env_override, _cwd = harness_mod.build_command(overridden, restoring=True)
        environments["s1"] = env_override
        status, listed, _ = asyncio.run(endpoint.http_post(
            _headers("s1", mcp_id=mcp_id), _rpc("tools/list", 5)))
        assert status == 200
        changed_fp = mcp_surface.metrics(listed["result"]["tools"])["fingerprint"]
        assert changed_fp != fp
        stats = endpoint.surface_stats("s1")
        assert stats["mode"] == mcp_surface.LEGACY
        assert stats["invalidations"] == 1
    finally:
        request_context.set_mode(request_context.PROCESS)


# --------------------------------------------------------------------------- #
# manager lifecycle: capture, migration, refresh, definition edit, failure
# --------------------------------------------------------------------------- #
def test_manager_captures_first_launch_and_keeps_snapshot_over_template_edits(
    home, tmp_path, monkeypatch
):
    profile_mod.create("work")
    template.set_env({TS: "false", SE: "eco"})
    real_build = harness_mod.build_command
    monkeypatch.setattr(harness_mod, "build_command", _fake_claude_build_command)

    async def run():
        mgr = _manager()
        try:
            session = mgr.create(_sdef(tmp_path))
            snapshot = session.sdef.settings_snapshot
            assert snapshot and snapshot["env"][TS] == "false"
            assert snapshot["sources"][TS] == "template"
            # Persisted before/with the launch record.
            rows = {row["def"]["name"]: row for row in mgr._store.load_all()}
            assert rows["s1"]["def"]["settings_snapshot"]["env"][TS] == "false"

            # Template edit does not touch the existing session's snapshot.
            template.set_env({TS: "true", SE: "legacy"})
            assert mgr.get("s1").sdef.settings_snapshot == snapshot

            # An env-only edit (mcp_settings) keeps the snapshot; clearing the
            # override falls back to the snapshot, not the live template.
            await mgr.mcp_settings("s1", tool_search="true")
            assert mgr.get("s1").sdef.settings_snapshot == snapshot
            await mgr.mcp_settings("s1", tool_search=None, surface=None)
            assert mgr.get("s1").sdef.settings_snapshot == snapshot
            _argv, env, _cwd = real_build(mgr.get("s1").sdef, restoring=True)
            assert env[TS] == "false"

            # Explicit re-resolve updates the snapshot from live settings.
            refreshed = await mgr.refresh_settings_snapshot("s1")
            assert refreshed.sdef.settings_snapshot["env"][TS] == "true"
            assert refreshed.sdef.settings_snapshot["env"][SE] == "legacy"

            # A definition edit (args here) also re-resolves the snapshot.
            template.set_env({TS: "auto", SE: "eco"})
            edited = await mgr.redefine("s1", args=["--extra"])
            assert edited.sdef.settings_snapshot["env"][TS] == "auto"
            assert edited.sdef.settings_snapshot["env"][SE] == "eco"
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())


def test_snapshot_survives_persisted_restart_and_migrates_missing_field(
    home, tmp_path, monkeypatch
):
    profile_mod.create("work")
    template.set_env({TS: "false", SE: "eco"})
    monkeypatch.setattr(harness_mod, "build_command", _fake_claude_build_command)

    async def run():
        mgr = _manager()
        try:
            first = mgr.create(_sdef(tmp_path))
            original = first.sdef.settings_snapshot
        finally:
            await mgr.shutdown_all()

        # Simulate a pre-upgrade record: strip settings_snapshot from the
        # persisted row and mark it as running so the next boot restores it.
        rows = mgr._store.load_all()
        entry = rows[0]
        entry["def"].pop("settings_snapshot", None)
        entry["was_running"] = True
        mgr._store.save([entry], prune=False)
        template.set_env({TS: "false", SE: "eco"})

        restarted = _manager()
        try:
            assert not restarted.restore_all()
            migrated = restarted.get("s1")
            assert migrated.sdef.settings_snapshot is not None
            assert migrated.sdef.settings_snapshot["env"][TS] == "false"
            assert migrated.sdef.settings_snapshot["env"] == original["env"]
        finally:
            await restarted.shutdown_all()

    asyncio.run(run())


def test_capture_failure_writes_no_partial_snapshot(home, tmp_path, monkeypatch):
    profile_mod.create("work")
    template.set_env({TS: "false"})
    monkeypatch.setattr(harness_mod, "build_command", _fake_claude_build_command)

    def boom(sdef):
        raise runner.RunnerError("settings resolution failed")

    monkeypatch.setattr(harness_mod, "settings_snapshot_for", boom)

    async def run():
        mgr = _manager()
        try:
            with pytest.raises(Exception, match="settings resolution failed"):
                mgr.create(_sdef(tmp_path))
            rows = [row for row in mgr._store.load_all()
                    if row.get("def", {}).get("name") == "s1"]
            assert all(
                "settings_snapshot" not in row["def"]
                or row["def"].get("settings_snapshot") is None
                for row in rows
            )
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())


def test_quick_fork_inherits_parent_snapshot_and_keeps_tool_surface(
    home, tmp_path
):
    """A fork copies the parent's conversation, so it must keep the settings
    surface that conversation used even if template.env changed meanwhile."""
    from claude_launcher import spawn, transcripts

    profile = profile_mod.create("work")
    credentials.save_token(profile, "token-1")
    template.set_env({TS: "false", SE: "eco"})
    parent = _sdef(tmp_path, name="origin")
    snapshot = harness_mod.settings_snapshot_for(parent)
    parent = replace(parent, settings_snapshot=snapshot)
    _argv, parent_env, _cwd = harness_mod.build_command(parent, restoring=True)

    conversation = "11111111-2222-3333-4444-555555555555"
    parent_dict = {**parent.to_dict(), "conversation_id": conversation}
    where = transcripts.project_dir(
        profile_mod.require("work").config_dir, str(parent_dict["cwd"])
    )
    where.mkdir(parents=True, exist_ok=True)
    (where / f"{conversation}.jsonl").write_text("{}", encoding="utf-8")

    # The template changes after the parent's first launch, before the fork.
    template.set_env({TS: "true", SE: "legacy"})
    policy = spawn.SpawnPolicy.load()
    child = spawn.check(policy, {"fork": True}, parent=parent_dict, depth=0)
    assert child["settings_snapshot"]["env"][TS] == "false"
    assert child["settings_snapshot"]["env"][SE] == "eco"
    child_sdef = harness_mod.normalize(
        SessionDef.from_dict({**child, "name": "origin-qf1", "parent": "origin"})
    )
    _argv, child_env, _cwd = harness_mod.build_command(child_sdef, restoring=True)
    assert child_env[TS] == parent_env[TS] == "false"
    assert child_env[SE] == parent_env[SE] == "eco"
    # The copy owns its snapshot record; changing it cannot alter the parent's.
    child["settings_snapshot"]["env"][TS] = "mutated"
    assert snapshot["env"][TS] == "false"

    # An ordinary spawn is a new session and does not inherit the snapshot;
    # a fork of a parent with no snapshot has nothing to inherit yet.
    plain = spawn.check(policy, {}, parent=parent_dict, depth=0)
    assert "settings_snapshot" not in plain
    unsnapped = {k: v for k, v in parent_dict.items() if k != "settings_snapshot"}
    legacy_fork = spawn.check(policy, {"fork": True}, parent=unsnapped, depth=0)
    assert "settings_snapshot" not in legacy_fork
    # A fork onto another profile takes its new profile's settings, never a
    # parent snapshot carrying the old profile's endpoint/model pins.
    profile_mod.create("other")
    moved = spawn.check(
        replace(policy, allow_profile=True),
        {"fork": True, "profile": "other"},
        parent=parent_dict,
        depth=0,
    )
    assert moved["profile"] == "other"
    assert "settings_snapshot" not in moved


def test_non_claude_snapshot_keeps_settings_after_template_and_profile_edits(
    home, tmp_path
):
    """Codex/Pi translation env is not re-applied over a frozen snapshot."""
    from claude_launcher import lineage, store

    work = profile_mod.create("work")
    lineage.set_harness(work, "codex")
    store.set_profile_field(
        "work", "harness_options", {"codex": {"env": {"FOO": "one", "BAR": "one"}}}
    )
    template.set_env({TS: "false", SE: "eco"})
    sdef = SessionDef(name="cx", harness="codex", profile="work", cwd=str(tmp_path))
    snapshot = harness_mod.settings_snapshot_for(sdef)
    assert snapshot["env"]["FOO"] == "one"
    assert snapshot["env"]["BAR"] == "one"
    sdef = replace(sdef, settings_snapshot=snapshot)
    _argv, env_first, _cwd = harness_mod.build_command(sdef, restoring=True)
    assert env_first["FOO"] == "one" and env_first["BAR"] == "one"

    # The profile and template change after the first launch.
    store.set_profile_field(
        "work", "harness_options", {"codex": {"env": {"FOO": "two", "BAR": "two", "NEW": "live"}}}
    )
    template.set_env({TS: "true", SE: "legacy", "TPL_NEW": "live"})
    _argv, env_resumed, _cwd = harness_mod.build_command(sdef, restoring=True)
    assert env_resumed["FOO"] == "one" and env_resumed["BAR"] == "one"
    assert env_resumed[TS] == "false" and env_resumed[SE] == "eco"
    assert "NEW" not in env_resumed and "TPL_NEW" not in env_resumed

    # An explicit session env still overrides the snapshot on a non-Claude
    # harness.
    overridden = replace(sdef, env={"FOO": "override", TS: "true"})
    _argv, env_override, _cwd = harness_mod.build_command(overridden, restoring=True)
    assert env_override["FOO"] == "override"
    assert env_override[TS] == "true"


def test_pi_snapshot_captures_projection_and_keeps_runtime_live(
    home, tmp_path
):
    """Pi projection settings freeze; base URL and shim/stream flags stay live."""
    from claude_launcher import credentials, lineage, pi_provider, store

    work = profile_mod.create("work")
    lineage.set_harness(work, "pi")
    credentials.save_token(work, "pi-secret")
    store.update(
        lambda doc: doc.setdefault("providers", {}).update(
            {
                "ds": {
                    "endpoints": {"openai": "https://api.example.com"},
                    "models": {"default": "model-one"},
                    "context_window": 1_000_000,
                    "reasoning_effort": "high",
                    "openai_reasoning_format": "deepseek",
                }
            }
        )
    )
    store.set_profile_field("work", "provider", "ds")
    store.set_profile_field(
        "work", "harness_options", {"pi": {"tools": {"full_read": False}}}
    )
    template.set_env({TS: "false", SE: "eco"})
    sdef = SessionDef(name="pi", harness="pi", profile="work", cwd=str(tmp_path))

    snapshot = harness_mod.settings_snapshot_for(sdef)
    env = snapshot["env"]
    assert json.loads(env[pi_provider.ENV_MODELS]) == ["model-one"]
    assert env[pi_provider.ENV_API] == "openai-completions"
    assert env[pi_provider.ENV_CONTEXT_WINDOW] == "1000000"
    assert env[pi_provider.ENV_REASONING_EFFORT] == "high"
    assert env[pi_provider.ENV_REASONING_FORMAT] == "deepseek"
    assert env[pi_provider.ENV_TOOLS] == "flow_status,flow_select,flow_report"
    assert snapshot["sources"][pi_provider.ENV_MODELS] == "profile"
    assert pi_provider.ENV_BASE_URL not in env
    assert pi_provider.ENV_STREAM_USAGE not in env
    assert "pi-secret" not in json.dumps(snapshot)

    sdef = replace(sdef, settings_snapshot=snapshot)
    _argv, first_env, _cwd = harness_mod.build_command(sdef, restoring=True)
    assert json.loads(first_env[pi_provider.ENV_MODELS]) == ["model-one"]
    assert first_env[pi_provider.ENV_TOOLS] == "flow_status,flow_select,flow_report"
    assert first_env[pi_provider.ENV_BASE_URL] == "https://api.example.com"

    def edit_provider(doc):
        doc["providers"]["ds"] = {
            "endpoints": {"openai": "https://api-two.example.com"},
            "models": {"default": "model-two", "small": "model-three"},
            "context_window": 500_000,
            "reasoning_effort": "low",
            "openai_reasoning_format": "deepseek",
        }

    store.update(edit_provider)
    store.set_profile_field(
        "work", "harness_options", {"pi": {"tools": {"full_read": True}}}
    )

    _argv, resumed, _cwd = harness_mod.build_command(sdef, restoring=True)
    assert json.loads(resumed[pi_provider.ENV_MODELS]) == ["model-one"]
    assert resumed[pi_provider.ENV_API] == "openai-completions"
    assert resumed[pi_provider.ENV_CONTEXT_WINDOW] == "1000000"
    assert resumed[pi_provider.ENV_REASONING_EFFORT] == "high"
    assert resumed[pi_provider.ENV_REASONING_FORMAT] == "deepseek"
    assert resumed[pi_provider.ENV_TOOLS] == "flow_status,flow_select,flow_report"
    # Runtime routing keys are resolved live, not frozen in the snapshot.
    assert resumed[pi_provider.ENV_BASE_URL] == "https://api-two.example.com"


def test_build_command_failure_after_capture_leaves_no_store_row(
    home, tmp_path, monkeypatch
):
    profile_mod.create("work")
    template.set_env({TS: "false"})

    def boom(*_args, **_kwargs):
        raise harness_mod.HarnessError("build failed")

    monkeypatch.setattr(harness_mod, "build_command", boom)

    async def run():
        mgr = _manager()
        try:
            with pytest.raises(Exception, match="build failed"):
                mgr.create(_sdef(tmp_path))
            rows = [
                row for row in mgr._store.load_all()
                if row.get("def", {}).get("name") == "s1"
            ]
            assert rows == []
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())


def test_spawn_failure_rolls_back_the_captured_snapshot_row(
    home, tmp_path, monkeypatch
):
    from claude_launcher.daemon.session import Session as DaemonSession

    profile_mod.create("work")
    template.set_env({TS: "false"})
    monkeypatch.setattr(harness_mod, "build_command", _fake_claude_build_command)

    def no_start(*_args, **_kwargs):
        raise RuntimeError("spawn failed")

    monkeypatch.setattr(DaemonSession, "start", no_start)

    async def run():
        mgr = _manager()
        try:
            with pytest.raises(Exception, match="spawn failed"):
                mgr.create(_sdef(tmp_path))
            rows = [
                row for row in mgr._store.load_all()
                if row.get("def", {}).get("name") == "s1"
            ]
            assert rows == []
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())
