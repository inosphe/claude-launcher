"""The urgent one-shot send: the exception to the member graph.

Built by hand like test_mesh_wire.py (no PTYs). What each test pins is a
requirement from the issue: recorded in both meshes, no change to the graph,
no wire request, no broadcast, and an authority check that does not read any
caller-supplied ``external`` claim.
"""

from __future__ import annotations

import pytest

from claude_launcher.daemon import mesh as mesh_mod
from claude_launcher.daemon.mesh import MeshError, MeshManager, Member

from test_mesh_wire import _Manager, _connect, _member


def _two_meshes():
    mgr = _Manager()
    for n in ("lead", "s1", "far"):
        mgr.add(n)
    mm = MeshManager(mgr, settle=0.01)
    mm.create("home")
    mm.create("other")
    home, other = mm.get("home"), mm.get("other")
    _member(home, "lead", "lead", role="leader")
    _member(home, "w1", "s1", role="worker")
    _connect(home, "lead", "w1")
    _member(other, "qf1", "s26-qf1", role="worker")
    _member(other, "boss", "boss", role="leader")
    return mm, home, other


def test_leader_reaches_unconnected_member_in_same_mesh():
    mm, home, _ = _two_meshes()
    _member(home, "w2", "s2", role="worker")          # no edge recorded
    # The link strategy lets a leader reach every member anyway; the urgent
    # path must still record nothing on the graph.
    assert home.connected("lead", "w2")
    edges_before = home.link_strategy.to_dict()

    res = mm.urgent_send("home", "lead", "w2", "stop pushing", reason="release freeze now")

    assert res["urgent"]["authority"] == "leader"
    msg = home.messages[-1]
    assert msg["type"] == "fyi" and msg["to"] == "w2"
    assert msg["ref"]["urgent"]["reason"] == "release freeze now"
    assert "URGENT" in msg["body"] and "stop pushing" in msg["body"]
    assert home.addressed_to(msg, "w2")                # delivery will re-derive it
    assert home.link_strategy.to_dict() == edges_before           # graph untouched
    assert mm.wire_request_rows("home") == []          # no wire request
    assert res["audited_in"] == ["home"]


def test_cross_mesh_delivers_and_audits_in_both_meshes():
    mm, home, other = _two_meshes()

    res = mm.urgent_send("home", "lead", "s26-qf1", "call me", reason="no shared mesh exists")

    delivered = other.messages[-1]
    assert delivered["to"] == "qf1" and other.addressed_to(delivered, "qf1")
    assert delivered["ref"]["urgent"]["from_mesh"] == "home"
    audit = home.messages[-1]
    assert audit["to"] == []                            # recorded, delivered to nobody
    assert audit["ref"]["urgent"]["delivered_id"] == delivered["id"]
    assert not any(home.addressed_to(audit, h) for h in home.members)
    assert set(res["audited_in"]) == {"home", "other"}
    assert "qf1" not in [h for h in home.members]      # nobody was enrolled
    assert not other.link_strategy.whitelist and not mm.wire_request_rows("other")


def test_worker_is_refused():
    mm, home, other = _two_meshes()
    with pytest.raises(MeshError, match="only a leader or the operator"):
        mm.urgent_send("home", "s1", "s26-qf1", "hi", reason="worker wants to try")
    assert not other.messages and not home.messages


def test_operator_needs_no_session_and_is_not_rate_limited():
    mm, _, other = _two_meshes()
    for i in range(5):
        mm.urgent_send("home", "", "s26-qf1", f"m{i}", reason="operator override")
    assert len(other.messages) == 5
    assert other.messages[-1]["ref"]["urgent"]["authority"] == "operator"


def test_single_recipient_only():
    mm, *_ = _two_meshes()
    for bad in ("*", "@in_review", "", "  "):
        with pytest.raises(MeshError):
            mm.urgent_send("home", "lead", bad, "x", reason="a valid long reason")


def test_reason_and_body_required():
    mm, *_ = _two_meshes()
    with pytest.raises(MeshError, match="reason"):
        mm.urgent_send("home", "lead", "s26-qf1", "x", reason="short")
    with pytest.raises(MeshError, match="empty"):
        mm.urgent_send("home", "lead", "s26-qf1", "  ", reason="a valid long reason")


def test_rate_limits_per_sender_and_per_pair(monkeypatch):
    mm, home, other = _two_meshes()
    _member(other, "q2", "s27", role="worker")
    _member(other, "q3", "s28", role="worker")
    _member(other, "q4", "s29x", role="worker")
    mm.urgent_send("home", "lead", "s26-qf1", "1", reason="first urgent send")
    with pytest.raises(MeshError, match="one per pair"):
        mm.urgent_send("home", "lead", "s26-qf1", "again", reason="second same target")
    mm.urgent_send("home", "lead", "s27", "2", reason="second urgent send")
    mm.urgent_send("home", "lead", "s28", "3", reason="third urgent send")
    with pytest.raises(MeshError, match="3 per hour"):
        mm.urgent_send("home", "lead", "s29x", "4", reason="fourth urgent send")


def test_remote_target_is_refused_with_reason():
    mm, home, other = _two_meshes()
    _member(other, "rem", "s-remote", role="worker", machine="elsewhere")
    with pytest.raises(MeshError, match="another machine"):
        mm.urgent_send("home", "lead", "s-remote", "x", reason="a valid long reason")


def test_unknown_target_and_self_and_ambiguity():
    mm, home, other = _two_meshes()
    with pytest.raises(MeshError, match="no member named"):
        mm.urgent_send("home", "lead", "ghost", "x", reason="a valid long reason")
    with pytest.raises(MeshError, match="yourself"):
        mm.urgent_send("home", "lead", "lead", "x", reason="a valid long reason")
    _member(other, "dup", "s-shared", role="worker")
    _mesh3 = mm.create("third")
    _member(mm.get("third"), "d3", "s-shared", role="worker")
    with pytest.raises(MeshError, match="name one"):
        mm.urgent_send("home", "lead", "s-shared", "x", reason="a valid long reason")
    res = mm.urgent_send(
        "home", "lead", "s-shared", "x", reason="a valid long reason", target_mesh="third"
    )
    assert res["urgent"]["to_mesh"] == "third"


def test_http_route_ignores_external_and_maps_refusals(home):
    """`external: true` in the body buys a worker nothing on this route."""
    import asyncio
    import time

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app

    async def run():
        mm, home_mesh, other = _two_meshes()
        app = build_app(mm.manager, "sekrit", started_at=time.monotonic(), mesh=mm)
        client = TestClient(TestServer(app))
        await client.start_server()
        auth = {"Authorization": "Bearer sekrit"}
        try:
            resp = await client.post(
                "/api/mesh/home/urgent", headers=auth,
                json={"from": "s1", "to": "s26-qf1", "body": "x",
                      "reason": "worker forging external", "external": True},
            )
            assert resp.status >= 400 and not other.messages
            resp = await client.post(
                "/api/mesh/home/urgent", headers=auth,
                json={"from": "lead", "to": "s26-qf1", "body": "hello",
                      "reason": "leader with a real need"},
            )
            data = await resp.json()
            assert resp.status == 200, data
            assert data["audited_in"] == ["other", "home"]
            assert other.messages[-1]["ref"]["urgent"]["from"] == "lead"
        finally:
            await client.close()

    asyncio.run(run())


def test_mcp_exposes_urgent_send_with_required_reason():
    from claude_launcher import mesh_mcp

    tool = next(t for t in mesh_mcp.TOOLS if t["name"] == "urgent_send")
    assert "reason" in tool["inputSchema"]["required"]


def test_operator_authority_is_written_into_both_audit_records():
    mm, home, other = _two_meshes()
    mm.urgent_send("home", "", "s26-qf1", "x", reason="operator override")
    assert other.messages[-1]["ref"]["urgent"]["authority"] == "operator"
    assert home.messages[-1]["ref"]["urgent"]["authority"] == "operator"


# --------------------------------------------------------------------------- #
# Who the sender is (claunch-6xfdv)
#
# ``urgent_send``'s ``if sender:`` branch checked ``holds("leader")`` on the
# member ``resolve_sender`` returned, and that function tries the token as a
# HANDLE first. A session whose name equals another member's handle was
# therefore authorized as that member: a reviewer whose session is ``sX``
# sent urgent with the authority of the leader who wears ``sX`` as a handle.
# That is an authority grant, not a misattribution — the message is delivered.
#
# The collision needs one daemon whose session name matches another member's
# handle, so every test below builds it explicitly.
# --------------------------------------------------------------------------- #
def _colliding_meshes():
    """Handle ``sX`` = leader session ``s-worker``; session ``sX`` = a reviewer.

    The shape measured for the issue (probe on an isolated home):
    ``who=sX | session_first=sX | handle_first=s-worker | leader_handle=sX``.
    ``peer`` is an unconnected recipient, so a successful send is visible as
    one message in the log.
    """
    mgr = _Manager()
    for n in ("s-worker", "sX", "s-peer"):
        mgr.add(n)
    mm = MeshManager(mgr, settle=0.01)
    mm.create("home")
    home = mm.get("home")
    _member(home, "sX", "s-worker", role="leader")      # the leader
    _member(home, "sX-rev", "sX", role="reviewer")      # the colliding session
    _member(home, "peer", "s-peer", role="worker")
    return mm, home


def test_colliding_session_name_cannot_send_with_the_handles_leader_authority():
    """축 1 — a reviewer whose SESSION name is another member's handle is refused.

    Before the fix this send succeeded: ``resolve_sender("sX")`` returned the
    leader (handle ``sX``), ``holds("leader")`` was true, and the message was
    delivered and audited as ``from: sX, authority: leader``. Assert the
    refusal AND that nothing was delivered — an authority check that raises
    after delivering would still leak the message.
    """
    mm, home = _colliding_meshes()

    with pytest.raises(MeshError, match="only a leader or the operator"):
        mm.urgent_send(
            "home", "sX", "peer", "ship it",
            reason="reviewer session named like the leaders handle",
        )

    assert not home.messages, "a refused urgent send must not be delivered"


def test_the_real_leader_still_passes_and_is_recorded_under_its_handle():
    """축 2 — the session-first rule must not lock the leader out.

    The leader's SESSION is ``s-worker``; its HANDLE is ``sX``. Resolving the
    token as a session name still finds that member, so the send passes and
    is recorded under the handle (``from: sX``) — the member, never the
    token. A fix that resolved to the wrong member would show here.
    """
    mm, home = _colliding_meshes()

    res = mm.urgent_send(
        "home", "s-worker", "peer", "stop pushing",
        reason="the leader needs an exception",
    )

    assert res["urgent"]["authority"] == "leader"
    assert res["urgent"]["from"] == "sX"          # the leader's handle
    assert res["urgent"]["to_session"] == "s-peer"
    assert home.messages[-1]["ref"]["urgent"]["from"] == "sX"


def test_a_token_that_is_no_session_still_resolves_as_a_handle():
    """축 3 — the handle reading stays reachable, and nothing else changed.

    No caller of this endpoint names a handle today (``cli_mesh._cmd_urgent``,
    ``mesh_mcp`` and ``h_mesh_urgent`` all pass a session), but the fallback
    is what keeps a wire-style token working. ``handler-only`` is a member's
    handle and no session's name, so it resolves the way it always did —
    which also pins that the fix did not turn into "sessions only".

    The remaining invariant of this axis — that the route still ignores a
    caller-supplied ``external`` flag and still maps a refusal to a 4xx — is
    pinned by ``test_http_route_ignores_external_and_maps_refusals`` above;
    it is not restated here.
    """
    mm, home = _colliding_meshes()
    _member(home, "handler-only", "s-honly", role="leader")

    res = mm.urgent_send(
        "home", "handler-only", "peer", "one shot",
        reason="a handle with no session of that name",
    )

    assert res["urgent"]["authority"] == "leader"
    assert res["urgent"]["from"] == "handler-only"



def test_cli_sends_the_managed_session_as_from(monkeypatch):
    """Inside a session the CLI never sends an empty `from` (= operator)."""
    import argparse

    from claude_launcher import cli_mesh

    sent = {}

    class FakeClient:
        def post(self, path, body, **kw):
            sent.update(path=path, body=body)
            return {"id": "m1", "urgent": {}, "audited_in": []}

    monkeypatch.setattr(cli_mesh.daemon_client, "ensure_running", lambda: FakeClient())
    monkeypatch.setenv("CLAUNCH_SESSION", "s29")
    args = argparse.Namespace(
        mesh="home", to="x", text=["hi"], reason="a valid long reason",
        target_mesh=None, session="",
    )
    assert cli_mesh._cmd_urgent(args) == 0
    assert sent["body"]["from"] == "s29"
    monkeypatch.delenv("CLAUNCH_SESSION")
    assert cli_mesh._cmd_urgent(args) == 0
    assert sent["body"]["from"] == ""
