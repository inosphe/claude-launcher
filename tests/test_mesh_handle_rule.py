"""A mesh handle may not look like another session's name (claunch-ef6m4).

Handle ``s7111`` was session ``s7104`` while session ``s7111`` was handle
``s7110-rev``: anyone reading ``s7111`` in a roster, a ``from`` field or a
``<machine>/<session>`` address took it for the wrong session. The daemon now
refuses a chosen handle of the session-name shape (``s`` and a digit) unless it
is the joining session's own name, and says in the refusal what to retry with.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from claude_launcher import mesh_mcp
from claude_launcher.daemon import mesh as mesh_mod
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.mesh import MeshError, MeshManager

from test_spawn_api import BEARER, _manager, _register_py_harness, _serve
from test_spawn_gate import AUTH, _FakeSession, _client
from test_spawn_gate import _manager as _fake_manager


# --------------------------------------------------------------------------- #
# the rule
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("handle", ["s7111", "s7110-rev", "s6709-qf1", "S12", "s1"])
def test_a_session_shaped_handle_on_another_session_is_refused(handle):
    problem = mesh_mod.handle_problem(handle, "s7104")
    assert problem.startswith(f"invalid handle {handle!r}")
    assert "look like a session name" in problem


@pytest.mark.parametrize("handle,session", [
    ("s7104", "s7104"),          # the default: the session's own name
    ("s6709-qf1", "s6709-qf1"),  # a quick-fork joins under its own name
    ("reviewer-s7193", "s7200"),
    ("worker-auth", "s7200"),
    ("specialist", "s7200"),     # roles that merely start with 's' stay legal
    ("sync-integrator-1", "s7200"),
    ("service_2", "s7200"),
    ("leader", "a1"),
])
def test_handles_that_do_not_impersonate_a_session_pass(handle, session):
    assert mesh_mod.handle_problem(handle, session) == ""


def test_the_refusal_says_why_and_what_to_retry_with():
    problem = mesh_mod.handle_problem("s7193-rev", "s7200")
    assert "would be read as that other session" in problem
    assert "'s7200'" in problem  # the one s-name that is allowed: its own
    assert "Retry with" in problem
    assert "reviewer-<your session>" in problem
    assert "omit the handle" in problem


def test_the_character_rule_keeps_its_old_words():
    assert mesh_mod.handle_problem("bad name", "x") == (
        "invalid handle 'bad name': use letters, digits, '.', '_' or '-'"
    )


def test_check_handle_defaults_to_the_session_and_raises_the_problem():
    assert mesh_mod.check_handle("", "s7104") == "s7104"
    assert mesh_mod.check_handle("  worker-1 ", "s7104") == "worker-1"
    with pytest.raises(MeshError, match="look like a session name"):
        mesh_mod.check_handle("s7111", "s7104")


# --------------------------------------------------------------------------- #
# the local join and its HTTP route
# --------------------------------------------------------------------------- #
def test_a_local_join_refuses_a_session_shaped_handle(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mm.create("m")
        mgr.create(SessionDef(name="s7104", harness="py", cwd=str(tmp_path)))
        mgr.create(SessionDef(name="s7105", harness="py", cwd=str(tmp_path)))
        try:
            with pytest.raises(MeshError, match="look like a session name"):
                await mm.join("m", "s7104", handle="s7111")
            assert "s7111" not in mm.get("m").members
            own = await mm.join("m", "s7104", handle="s7104")
            other = await mm.join("m", "s7105", handle="reviewer-s7104")
            assert (own.handle, other.handle) == ("s7104", "reviewer-s7104")
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())


def test_the_join_route_answers_400_with_the_retry_text(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mm.create("m")
        mgr.create(SessionDef(name="s7104", harness="py", cwd=str(tmp_path)))
        client = await _serve(mgr, mm)
        try:
            resp = await client.post(
                "/api/mesh/m/members", headers=BEARER,
                json={"session": "s7104", "handle": "s7111"},
            )
            return resp.status, await resp.json()
        finally:
            await client.close()
            await mgr.shutdown_all()

    status, body = asyncio.run(run())
    assert status == 400
    assert "look like a session name" in body["error"]
    assert "Retry with" in body["error"]


# --------------------------------------------------------------------------- #
# MCP: the refusal reaches the agent as a failed call with that text
# --------------------------------------------------------------------------- #
def test_mcp_join_posts_to_a_route_the_daemon_serves(home, monkeypatch):
    """The tool once posted to ``/api/mesh/{mesh}/join``, which no route
    serves: an agent's join failed with a 404 and never saw why. Pin the
    path the tool uses against the real router, not a fake client."""

    async def routes():
        app = build_app(_fake_manager(), "sekrit", started_at=time.monotonic())
        return {
            (r.method, r.resource.canonical)
            for r in app.router.routes() if r.resource is not None
        }

    posts = []

    class _Recorder:
        def post(self, path, body):
            posts.append(path)
            return {}

    monkeypatch.setenv("CLAUNCH_SESSION", "s7104")
    monkeypatch.setattr(mesh_mcp, "_client", lambda: _Recorder())
    mesh_mcp.call_tool("join", {"mesh": "m", "handle": "worker-1"})

    assert posts == ["/api/mesh/m/members"]
    assert ("POST", "/api/mesh/{mesh}/members") in asyncio.run(routes())


def test_an_agents_spawn_with_a_session_shaped_handle_is_refused_before_the_card(
    home, tmp_path,
):
    """Behind the approval card the agent would only learn of the bad handle
    after a person approved a child that then sits outside its mesh."""
    from claude_launcher.daemon import spawn_gate

    async def run():
        op = _FakeSession("op")
        op.sdef = SessionDef(name="op", harness="py", cwd="/w/op", profile="p")
        app = build_app(_fake_manager(op), "sekrit", started_at=time.monotonic())
        app["spawn_gate"].path = tmp_path / spawn_gate.FILE
        client = await _client(app)
        agent = {**AUTH, "X-Claunch-Actor": "agent:op"}
        try:
            resp = await client.post(
                "/api/sessions/op/children", headers=agent,
                json={"task": "review", "role": "reviewer", "handle": "s7193-rev"},
            )
            refused = (resp.status, await resp.json())
            resp = await client.post(
                "/api/sessions/op/children", headers=agent,
                json={"task": "work", "handle": "s7111"},
            )
            gated = (resp.status, await resp.json())
            return refused, gated
        finally:
            await client.close()

    refused, gated = asyncio.run(run())
    for status, body in (refused, gated):
        assert status == 400, body
        assert "look like a session name" in body["error"]
