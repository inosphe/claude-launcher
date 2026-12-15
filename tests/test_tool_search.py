"""ENABLE_TOOL_SEARCH control for sessions (claunch-445ge.1).

- The profile's env is the default and the session's own env is the last
  launch layer; the session form inherits the profile value and may override
  it, and a spawn may do the same for its child (ungated like auto_compact).
- ``CLAUNCH_MCP_SURFACE=legacy|eco`` is an independent explicit choice that
  wins over the ENABLE_TOOL_SEARCH default rule in both directions.
- ``SessionManager.mcp_settings`` (and the tool-search / mcp-surface routes)
  restart a running session with either or both answers changed, refuse a
  no-op or bad value before stopping anything, and the answers survive a
  daemon restart.
- ``GET /api/profiles`` publishes the profile env values the form starts from.
- The detail meta view reports both settings' overrides, profile defaults,
  effective sources and the MCP surface that results.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from types import SimpleNamespace

import pytest

from claude_launcher import mcp_surface, profile as profile_mod
from claude_launcher import lineage, spawn, store
from claude_launcher.daemon import harness as harness_mod
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import ManagerError, SessionManager
from claude_launcher.daemon.mesh import MeshManager

TS = mcp_surface.TOOL_SEARCH_ENV
SE = mcp_surface.SURFACE_ENV
BEARER = {"Authorization": "Bearer sekrit"}

CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip())\n"
)


def _fake_claude_build_command(sdef, *, restoring=False, opening=""):
    """Stand in for the claude launch: a real child process, no real claude."""
    return [sys.executable, "-u", "-c", CHILD], {"CLAUNCH_SESSION": sdef.name}, sdef.cwd


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


async def _serve(mgr, tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    mm = MeshManager(mgr, root=tmp_path / "mesh")
    app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


# --------------------------------------------------------------------------- #
# env translation
# --------------------------------------------------------------------------- #
def test_with_tool_search_sets_and_clears_only_the_session_key():
    base = {"KEEP": "1", TS: "true"}
    assert mcp_surface.with_tool_search(base, value="false") == {"KEEP": "1", TS: "false"}
    assert mcp_surface.with_tool_search(base, value=None) == {"KEEP": "1"}
    assert base == {"KEEP": "1", TS: "true"}  # not mutated
    with pytest.raises(ValueError):
        mcp_surface.with_tool_search(base, value="nope")


def test_route_body_parse_shapes():
    assert mcp_surface.parse_tool_search({"value": "true"}) == "true"
    assert mcp_surface.parse_tool_search({"value": False}) == "false"
    assert mcp_surface.parse_tool_search({"value": None}) is None
    for bad in ({}, {"value": "sometimes"}, None, []):
        with pytest.raises(ValueError):
            mcp_surface.parse_tool_search(bad)


# --------------------------------------------------------------------------- #
# a spawn
# --------------------------------------------------------------------------- #
CLAUDE_PARENT = {
    "name": "lead", "harness": "claude", "profile": "talk", "cwd": "/tmp/p",
    "args": [], "env": {"A": "1"}, "effort": None,
}


def test_a_child_inherits_the_parents_tool_search_answer(home):
    profile_mod.create("talk")
    parent = {**CLAUDE_PARENT, "env": {TS: "false", "A": "1"}}
    child = spawn.check(spawn.SpawnPolicy.load(), {}, parent=parent, depth=0)
    assert child["env"] == {TS: "false", "A": "1"}


def test_a_child_may_answer_tool_search_ungated(home):
    profile_mod.create("talk")
    policy = spawn.SpawnPolicy.load()
    assert not policy.allow_env
    child = spawn.check(
        policy, {"tool_search": "false"}, parent=CLAUDE_PARENT, depth=0,
    )
    assert child["env"] == {"A": "1", TS: "false"}


def test_a_child_may_answer_mcp_surface_ungated(home):
    profile_mod.create("talk")
    policy = spawn.SpawnPolicy.load()
    assert not policy.allow_env
    child = spawn.check(
        policy, {"mcp_surface": "eco"}, parent=CLAUDE_PARENT, depth=0,
    )
    assert child["env"] == {"A": "1", SE: "eco"}


def test_a_child_inherits_the_parents_mcp_surface_answer(home):
    profile_mod.create("talk")
    parent = {**CLAUDE_PARENT, "env": {SE: "legacy", "A": "1"}}
    child = spawn.check(spawn.SpawnPolicy.load(), {}, parent=parent, depth=0)
    assert child["env"] == {SE: "legacy", "A": "1"}


def test_a_malformed_spawn_mcp_surface_is_refused(home):
    profile_mod.create("talk")
    with pytest.raises(ValueError):
        spawn.check(spawn.SpawnPolicy.load(), {"mcp_surface": "both"},
                    parent=CLAUDE_PARENT, depth=0)


def test_a_non_claude_child_is_refused_mcp_surface(home):
    store.update(lambda doc: doc.setdefault("harnesses", {}).update(
        {"py": {"command": "python"}}))
    work = profile_mod.create("work")
    lineage.set_harness(work, "py")
    parent = {**CLAUDE_PARENT, "harness": "py", "profile": "work"}
    with pytest.raises(ValueError, match="claude's switch"):
        spawn.check(spawn.SpawnPolicy.load(), {"mcp_surface": "eco"},
                    parent=parent, depth=0)


def test_a_malformed_spawn_tool_search_is_refused(home):
    profile_mod.create("talk")
    with pytest.raises(ValueError):
        spawn.check(spawn.SpawnPolicy.load(), {"tool_search": "perhaps"},
                    parent=CLAUDE_PARENT, depth=0)


def test_a_non_claude_child_is_refused_tool_search(home):
    store.update(lambda doc: doc.setdefault("harnesses", {}).update(
        {"py": {"command": "python"}}))
    work = profile_mod.create("work")
    lineage.set_harness(work, "py")
    parent = {**CLAUDE_PARENT, "harness": "py", "profile": "work"}
    with pytest.raises(ValueError, match="claude's switch"):
        spawn.check(spawn.SpawnPolicy.load(), {"tool_search": "false"},
                    parent=parent, depth=0)


# --------------------------------------------------------------------------- #
# a running session: restart with the answer changed
# --------------------------------------------------------------------------- #
def test_tool_search_restart_sets_clears_and_survives(home, tmp_path, monkeypatch):
    profile_mod.create("p1")
    monkeypatch.setattr(harness_mod, "build_command", _fake_claude_build_command)

    async def run():
        mgr = _manager()
        session = mgr.create(SessionDef(
            name="s1", harness="claude", profile="p1", cwd=str(tmp_path),
            env={"KEEP": "1"},
        ))
        off = await mgr.tool_search("s1", "false")
        assert off.sdef.env == {"KEEP": "1", TS: "false"}
        assert not off.exited
        assert off.sdef.conversation_id == session.sdef.conversation_id
        on = await mgr.tool_search("s1", "true")
        assert on.sdef.env == {"KEEP": "1", TS: "true"}
        cleared = await mgr.tool_search("s1", None)
        assert cleared.sdef.env == {"KEEP": "1"}
        await mgr.tool_search("s1", "false")
        await mgr.shutdown_all()

        restarted = _manager()
        assert not restarted.restore_all()
        assert restarted.get("s1").sdef.env == {"KEEP": "1", TS: "false"}
        assert not restarted.get("s1").exited
        await restarted.shutdown_all()

    asyncio.run(run())


def test_mcp_settings_restart_sets_both_and_survives(home, tmp_path, monkeypatch):
    profile_mod.create("p1")
    monkeypatch.setattr(harness_mod, "build_command", _fake_claude_build_command)

    async def run():
        mgr = _manager()
        session = mgr.create(SessionDef(
            name="s1", harness="claude", profile="p1", cwd=str(tmp_path),
            env={"KEEP": "1"},
        ))
        surfaced = await mgr.mcp_surface("s1", "legacy")
        assert surfaced.sdef.env == {"KEEP": "1", SE: "legacy"}
        assert not surfaced.exited
        assert surfaced.sdef.conversation_id == session.sdef.conversation_id
        both = await mgr.mcp_settings(
            "s1", tool_search="false", surface="eco")
        assert both.sdef.env == {"KEEP": "1", TS: "false", SE: "eco"}
        cleared = await mgr.mcp_settings("s1", tool_search=None, surface=None)
        assert cleared.sdef.env == {"KEEP": "1"}
        await mgr.mcp_settings("s1", tool_search="false", surface="legacy")
        await mgr.shutdown_all()

        restarted = _manager()
        assert not restarted.restore_all()
        assert restarted.get("s1").sdef.env == {
            "KEEP": "1", TS: "false", SE: "legacy"}
        await restarted.shutdown_all()

    asyncio.run(run())


def test_mcp_surface_refusals_touch_nothing(home, tmp_path, monkeypatch):
    profile_mod.create("p1")
    monkeypatch.setattr(harness_mod, "build_command", _fake_claude_build_command)

    async def run():
        mgr = _manager()
        s1 = mgr.create(SessionDef(
            name="s1", harness="claude", profile="p1", cwd=str(tmp_path)))
        with pytest.raises(ManagerError, match="already runs"):
            await mgr.mcp_surface("s1", None)
        with pytest.raises(ManagerError):
            await mgr.mcp_surface("s1", "both")
        assert not s1.exited
        after = await mgr.mcp_surface("s1", "eco")
        with pytest.raises(ManagerError, match="already runs"):
            await mgr.mcp_surface("s1", "eco")
        with pytest.raises(ManagerError, match="already runs"):
            await mgr.mcp_settings("s1", tool_search=None, surface="eco")
        assert not after.exited and not mgr.get("s1").exited
        await mgr.shutdown_all()

    asyncio.run(run())


def test_tool_search_refusals_touch_nothing(home, tmp_path, monkeypatch):
    profile_mod.create("p1")
    monkeypatch.setattr(harness_mod, "build_command", _fake_claude_build_command)

    async def run():
        mgr = _manager()
        s1 = mgr.create(SessionDef(
            name="s1", harness="claude", profile="p1", cwd=str(tmp_path)))
        store.update(lambda doc: doc.setdefault("harnesses", {}).update(
            {"py": {"command": "python"}}))
        other = mgr.create(SessionDef(name="s2", harness="py", cwd=str(tmp_path)))
        with pytest.raises(ManagerError, match="claude's switch"):
            await mgr.tool_search("s2", "false")
        assert not other.exited
        with pytest.raises(ManagerError, match="already runs"):
            await mgr.tool_search("s1", None)
        with pytest.raises(ManagerError):
            await mgr.tool_search("s1", "sometimes")
        assert not s1.exited
        after = await mgr.tool_search("s1", "false")
        with pytest.raises(ManagerError, match="already runs"):
            await mgr.tool_search("s1", "false")
        assert not after.exited and not mgr.get("s1").exited
        await mgr.shutdown_all()

    asyncio.run(run())


def test_api_tool_search(home, tmp_path, monkeypatch):
    profile_mod.create("p1")
    monkeypatch.setattr(harness_mod, "build_command", _fake_claude_build_command)

    async def run():
        mgr = _manager()
        client = await _serve(mgr, tmp_path)
        try:
            mgr.create(SessionDef(
                name="s1", harness="claude", profile="p1", cwd=str(tmp_path)))
            resp = await client.post(
                "/api/sessions/s1/tool-search",
                json={"value": "false"}, headers=BEARER,
            )
            assert resp.status == 200
            assert (await resp.json())["env"] == {TS: "false"}
            resp = await client.post(
                "/api/sessions/s1/tool-search",
                json={"value": "false", "surface": "legacy"}, headers=BEARER,
            )
            assert resp.status == 200
            assert (await resp.json())["env"] == {TS: "false", SE: "legacy"}
            for body in ({"value": "false"},
                         {"value": "false", "surface": "legacy"},
                         {"value": "sometimes"}, {"surface": "both"}, {}):
                resp = await client.post(
                    "/api/sessions/s1/tool-search", json=body, headers=BEARER)
                assert resp.status == 400, body
            assert not mgr.get("s1").exited
            resp = await client.post(
                "/api/sessions/s1/mcp-surface",
                json={"value": "eco"}, headers=BEARER)
            assert resp.status == 200
            assert (await resp.json())["env"] == {TS: "false", SE: "eco"}
            resp = await client.post(
                "/api/sessions/s1/mcp-surface",
                json={"value": "both"}, headers=BEARER)
            assert resp.status == 400
            resp = await client.post(
                "/api/sessions/s1/tool-search",
                json={"value": None, "surface": None}, headers=BEARER)
            assert resp.status == 200
            assert (await resp.json())["env"] == {}
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# profile listing + meta view
# --------------------------------------------------------------------------- #
class _Request:
    def __init__(self, payload=None):
        from claude_launcher.daemon import profile_facts

        self._payload = payload
        self.app = {"profile_facts": profile_facts.ProfileFacts(interval=0)}

    async def json(self):
        if self._payload is None:
            raise ValueError("no body")
        return self._payload


def _listing():
    from claude_launcher.daemon import api

    return json.loads(asyncio.run(api.h_profiles(_Request())).text)


def test_profiles_api_reports_the_profile_env_default(home):
    from claude_launcher import settings

    off = profile_mod.create("omlx")
    settings.set_env(off, {TS: "false", SE: "legacy"})
    on = profile_mod.create("work")
    settings.set_env(on, {TS: "true", SE: "eco"})
    profile_mod.create("plain")
    rows = {
        row["profile"]: row
        for row in _listing()["profile_details"]
        if row.get("explicit") is False
    }
    assert rows["omlx"]["enable_tool_search"] == "false"
    assert rows["omlx"]["mcp_surface"] == "legacy"
    assert rows["work"]["enable_tool_search"] == "true"
    assert rows["work"]["mcp_surface"] == "eco"
    assert rows["plain"]["enable_tool_search"] is None
    assert rows["plain"]["mcp_surface"] is None


def test_meta_tool_search_view_names_override_profile_and_surface(home):
    from claude_launcher import settings
    from claude_launcher.daemon import api, profile_facts

    p = profile_mod.create("p1")
    settings.set_env(p, {TS: "false"})
    facts = profile_facts.ProfileFacts(interval=0)

    inherited = SessionDef(name="s1", harness="claude", profile="p1", cwd="/tmp")
    view = api._session_tool_search_view(SimpleNamespace(sdef=inherited), facts)
    assert view == {
        "override": None,
        "profile": "false",
        "template": None,
        "effective": "false",
        "source": "profile",
        "surface_override": None,
        "surface_profile": None,
        "surface_template": None,
        "surface_source": "tool-search",
        "surface": "eco",
    }

    overridden = SessionDef(
        name="s2", harness="claude", profile="p1", cwd="/tmp", env={TS: "true"})
    view = api._session_tool_search_view(SimpleNamespace(sdef=overridden), facts)
    assert view["override"] == "true"
    assert view["profile"] == "false"
    assert view["effective"] == "true" and view["source"] == "session"
    assert view["surface"] == "legacy"

    plain = SessionDef(name="s3", harness="claude", profile="p2", cwd="/tmp")
    profile_mod.create("p2")
    facts = profile_facts.ProfileFacts(interval=0)
    view = api._session_tool_search_view(SimpleNamespace(sdef=plain), facts)
    assert view == {
        "override": None,
        "profile": None,
        "template": None,
        "effective": None,
        "source": "default",
        "surface_override": None,
        "surface_profile": None,
        "surface_template": None,
        "surface_source": "tool-search",
        "surface": "legacy",
    }

    surfaced = profile_mod.create("p3")
    settings.set_env(surfaced, {TS: "false", SE: "eco"})
    facts = profile_facts.ProfileFacts(interval=0)
    inherited_surface = SessionDef(
        name="s4", harness="claude", profile="p3", cwd="/tmp")
    view = api._session_tool_search_view(
        SimpleNamespace(sdef=inherited_surface), facts)
    assert view["surface_override"] is None
    assert view["surface_profile"] == "eco"
    assert view["surface_source"] == "profile"
    assert view["surface"] == "eco"

    overridden_surface = SessionDef(
        name="s5", harness="claude", profile="p3", cwd="/tmp",
        env={TS: "false", SE: "legacy"})
    view = api._session_tool_search_view(
        SimpleNamespace(sdef=overridden_surface), facts)
    assert view["surface_override"] == "legacy"
    assert view["surface_profile"] == "eco"
    assert view["surface_source"] == "session"
    assert view["surface"] == "legacy"


def test_template_env_is_the_shared_default_for_launch_listing_and_session(home):
    from claude_launcher import runner, settings, template
    from claude_launcher.daemon import api, profile_facts

    template.set_env({TS: "false", SE: "eco"})
    p = profile_mod.create("templated")
    facts = profile_facts.ProfileFacts(interval=0)
    sdef = SessionDef(name="s1", harness="claude", profile="templated", cwd="/tmp")
    view = api._session_tool_search_view(SimpleNamespace(sdef=sdef), facts)
    env = runner.child_env(p, with_token=False, base_env={})
    assert env[TS] == "false" and env[SE] == "eco"
    assert view["template"] == "false"
    assert view["effective"] == "false" and view["source"] == "template"
    assert view["surface_template"] == "eco"
    assert view["surface"] == "eco" and view["surface_source"] == "template"
    rows = {
        row["profile"]: row
        for row in _listing()["profile_details"]
        if row.get("explicit") is False
    }
    assert rows["templated"]["enable_tool_search"] == "false"
    assert rows["templated"]["enable_tool_search_source"] == "template"
    assert rows["templated"]["mcp_surface"] == "eco"
    assert rows["templated"]["mcp_surface_source"] == "template"

    settings.set_env(p, {TS: "true"})
    env = runner.child_env(p, with_token=False, base_env={})
    assert env[TS] == "true" and env[SE] == "eco"
    facts = profile_facts.ProfileFacts(interval=0)
    view = api._session_tool_search_view(SimpleNamespace(sdef=sdef), facts)
    assert view["effective"] == "true" and view["source"] == "profile"
    assert view["surface"] == "eco" and view["surface_source"] == "template"
    rows = {
        row["profile"]: row
        for row in _listing()["profile_details"]
        if row.get("explicit") is False
    }
    assert rows["templated"]["enable_tool_search"] == "true"
    assert rows["templated"]["enable_tool_search_source"] == "profile"
    assert rows["templated"]["mcp_surface"] == "eco"
    assert rows["templated"]["mcp_surface_source"] == "template"

    override = SessionDef(
        name="s2", harness="claude", profile="templated", cwd="/tmp",
        env={TS: "false", SE: "legacy"})
    env = runner.child_env(p, with_token=False, base_env={})
    env.update(override.env)
    view = api._session_tool_search_view(SimpleNamespace(sdef=override), facts)
    assert env[TS] == "false" and env[SE] == "legacy"
    assert view["effective"] == "false" and view["source"] == "session"
    assert view["surface"] == "legacy" and view["surface_source"] == "session"


def test_borrow_env_reaches_the_session_view_like_the_launch(home):
    from claude_launcher import runner, settings
    from claude_launcher.daemon import api, profile_facts

    lender = profile_mod.create("lender")
    settings.set_env(lender, {TS: "false", SE: "eco"})
    borrower = profile_mod.create("borrower")
    env = runner.child_env(
        borrower, with_token=True, base_env={}, borrow=lender
    )
    assert env[TS] == "false" and env[SE] == "eco"
    facts = profile_facts.ProfileFacts(interval=0)
    sdef = SessionDef(
        name="sb", harness="claude", profile="borrower", cwd="/tmp",
        borrow="lender")
    view = api._session_tool_search_view(SimpleNamespace(sdef=sdef), facts)
    assert view["effective"] == "false" and view["source"] == "profile"
    assert view["surface"] == "eco" and view["surface_source"] == "profile"


def test_template_default_survives_a_broken_routing_config(home):
    from claude_launcher import runner, store, template
    from claude_launcher.daemon import api, profile_facts
    from claude_launcher.profile import create

    template.set_env({TS: "false", SE: "eco"})
    store.update(lambda doc: doc.setdefault("providers", {}).update(
        {"bad-routing": {"dynamic": "yes"}}))
    p = create("routed")
    store.set_profile_field("routed", "provider", "bad-routing")
    with pytest.raises(runner.RunnerError):
        runner.claude_mcp_layers(p)
    rows = {
        row["profile"]: row
        for row in _listing()["profile_details"]
        if row.get("explicit") is False
    }
    assert rows["routed"]["enable_tool_search"] == "false"
    assert rows["routed"]["enable_tool_search_source"] == "template"
    assert rows["routed"]["mcp_surface"] == "eco"
    assert rows["routed"]["mcp_surface_source"] == "template"
    facts = profile_facts.ProfileFacts(interval=0)
    sdef = SessionDef(name="sr", harness="claude", profile="routed", cwd="/tmp")
    view = api._session_tool_search_view(SimpleNamespace(sdef=sdef), facts)
    assert view["effective"] == "false" and view["source"] == "template"
    assert view["surface"] == "eco" and view["surface_source"] == "template"
