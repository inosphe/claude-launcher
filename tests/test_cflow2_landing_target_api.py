"""``GET /api/cflow2/landing-target`` -- the probe's server half.

The gate itself (``claunch gate landing-target``) holds no routing logic: it
asks this endpoint, which runs ``landing_route.Router`` -- the same code the
push clock runs -- so "somebody can take this request" and "the push found
somebody" cannot be two different answers.

What is pinned here is the wiring that keeps them the same answer:

* the endpoint reads ``cwds`` the way the trigger path reads it
  (``list(clock._cwds) or clock.cwds()``). A probe measuring a different set
  of directories could say "there is a target" where the push then finds
  none, and the whole point of asking first is to be right about that;
* the direction comes from the run's ``inputs.relation``, not an argument --
  the value ``integration-request``'s triggers branch on;
* a relation that is neither of the two pushes is "could not tell", never
  "nobody".
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from claude_launcher.daemon import landing_route
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager

AUTH = {"Authorization": "Bearer sekrit"}


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


def _client(app):
    from aiohttp.test_utils import TestClient, TestServer

    return TestClient(TestServer(app))


def _patch_holders(monkeypatch, holder_owner="p1"):
    """A ``landing_holders`` that gives ``holder_owner`` a v2 landing run."""
    from claude_launcher.daemon import cflow2_triggers

    def fake(manager, cwds, **kwargs):  # api passes the probe's scan cache
        def holders(session, repo):
            if session == holder_owner:
                return [landing_route.Holder("/repo", "main", True, "v2")]
            return []
        return holders

    monkeypatch.setattr(cflow2_triggers, "landing_holders", fake)


@pytest.mark.parametrize("relation", ["stacked", "independent"])
def test_the_endpoint_answers_with_the_routers_own_verdict(home, monkeypatch, relation):
    """No clock and no mesh in this app, so the walk finds the parent (stacked)
    or the leader fallback (independent) -- and either way the answer is a
    dict the probe can turn into an exit code."""
    _patch_holders(monkeypatch)

    async def run():
        mgr = _manager()
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = _client(app)
        await client.start_server()
        try:
            resp = await client.get(
                f"/api/cflow2/landing-target?cwd=/repo&scope=w1&relation={relation}",
                headers=AUTH,
            )
            assert resp.status == 200
            doc = await resp.json()
            assert set(doc) >= {"owner", "holder", "why", "passed", "refused",
                                "undecidable", "demoted", "relation"}
            assert doc["relation"] == relation
            # no mesh, no parent: nobody, and definitely so
            assert doc["holder"] is None
            assert doc["undecidable"] is False, doc["why"]
            # a demotion is only reported with a target (claunch-0ka8c)
            assert doc["demoted"] == ""
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_answer_carries_the_receivers_preview_inputs(home, tmp_path):
    """claunch-cevpi: the routing answer carries the receiver run's
    ``use_preview_test`` / ``emergency_merge`` -- read with the same helpers the
    train build uses -- so improv-worker-v2's tests-measure skips its
    landing-tree measurement only on an explicit exemption. A worker that
    reads this answer and the daemon that builds the train see one value."""
    from claude_launcher.cflow2.store import RunStore
    from claude_launcher.daemon import api

    store = RunStore(str(tmp_path), "leaf@main")
    store.dir.mkdir(parents=True)
    store.state_path.write_text(json.dumps(
        {"data": {"inputs": {"use_preview_test": False, "emergency_merge": True}}}),
        encoding="utf-8")
    holder = landing_route.Holder(str(tmp_path), "leaf@main", True, "v2")

    out = api._receiver_preview(holder)
    assert out["use_preview_test"] is False, out
    assert out["emergency_merge"] is True, out
    assert out["preview_read_at"], out


def test_the_receiver_preview_defaults_when_the_run_is_unreadable(home, tmp_path):
    """A holder run that cannot be read answers the defaults true/false.
    Measure is the safe default -- an unreadable run is never an exemption."""
    from claude_launcher.daemon import api

    holder = landing_route.Holder(str(tmp_path), "leaf@main", True, "v2")
    out = api._receiver_preview(holder)
    assert out["use_preview_test"] is True, out
    assert out["emergency_merge"] is False, out


def test_an_unknown_relation_is_cannot_tell(home, monkeypatch):
    """A run whose relation is missing or misspelled gets no verdict: the
    endpoint does not guess which push it would have been."""
    _patch_holders(monkeypatch)

    async def run():
        mgr = _manager()
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = _client(app)
        await client.start_server()
        try:
            resp = await client.get(
                "/api/cflow2/landing-target?cwd=/repo&scope=w1&relation=", headers=AUTH)
            doc = await resp.json()
            assert doc["holder"] is None
            assert doc["undecidable"] is True, doc
            assert "relation" in doc["why"]
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_relation_is_read_from_the_run_when_not_given(home, monkeypatch, tmp_path):
    """The agent must not have to pass the direction: it is a start input the
    push already branches on. An unreadable run (no run here) is the empty
    relation, which the endpoint reports as cannot-tell rather than
    assuming one."""
    _patch_holders(monkeypatch)

    async def run():
        mgr = _manager()
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = _client(app)
        await client.start_server()
        try:
            resp = await client.get(
                f"/api/cflow2/landing-target?cwd={tmp_path}&scope=w1", headers=AUTH)
            doc = await resp.json()
            assert doc["undecidable"] is True
            # ...and the same run WITH a relation answers definitely
            resp = await client.get(
                f"/api/cflow2/landing-target?cwd={tmp_path}&scope=w1&relation=stacked",
                headers=AUTH)
            doc = await resp.json()
            assert doc["undecidable"] is False
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_probe_and_the_trigger_read_the_same_directories(home, monkeypatch):
    """The handler's own reason for existing (claunch-od1mx.1): the probe
    must measure what the push will measure.

    ``Cflow2Clock.run_triggers`` passes ``list(self._cwds) or self.cwds()``.
    This pins that the endpoint reads the clock the same way -- the last
    scan's directories when there is one, and a fresh walk only when there is
    not. A handler that always re-walked, or always used the cached list,
    would answer about a different set in exactly the window where sessions
    are being created or retired.
    """
    _patch_holders(monkeypatch)
    walked = []
    cached = ["/cached-a", "/cached-b"]

    class _Clock:
        _cwds = list(cached)

        def trigger_cwds(self):
            # the method the trigger path itself calls (cflow2_clock)
            return list(self._cwds) if self._cwds else self._walk()

        def _walk(self):
            walked.append(1)
            return ["/fresh"]

    async def run():
        mgr = _manager()
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        app["cflow2_clock"] = _Clock()
        client = _client(app)
        await client.start_server()
        seen = {}
        from claude_launcher.daemon import api

        real = api._landing_target

        def spy(manager, mesh, cwds, cwd, scope, relation):
            seen["cwds"] = list(cwds)
            return real(manager, mesh, cwds, cwd, scope, relation)

        monkeypatch.setattr(api, "_landing_target", spy)
        try:
            await client.get(
                "/api/cflow2/landing-target?cwd=/repo&scope=w1&relation=stacked",
                headers=AUTH)
            assert seen["cwds"] == cached, seen
            assert not walked, "a fresh walk ran while the clock had a scan's list"
            # ...and with no scan yet, it walks
            _Clock._cwds = []
            await client.get(
                "/api/cflow2/landing-target?cwd=/repo&scope=w1&relation=stacked",
                headers=AUTH)
            assert seen["cwds"] == ["/fresh"], seen
            assert walked
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


@pytest.mark.parametrize("relation", ["stacked", "independent"])
def test_the_router_reads_mesh_membership_by_session_name(home, monkeypatch, relation):
    """``scope`` is the run's slot (``s7051@main``) but mesh membership is
    keyed by session name, as ``push_landing`` passes it. A probe that handed
    the slot to the Router asked ``meshes_for_session('s7051@main')``, got no
    mesh, and reported "this session is in no mesh"."""
    from claude_launcher.daemon.api import _landing_target

    _patch_holders(monkeypatch)
    asked: list = []

    class FakeMesh:
        def meshes_for_session(self, name):
            asked.append(name)
            return [{"mesh": "m"}] if name == "s7051" else []

        def get(self, name):
            raise AssertionError("no leader lookup needed: membership is what is pinned")

    async def run():
        mgr = _manager()
        try:
            return await asyncio.to_thread(
                _landing_target, mgr, FakeMesh(), ["/repo"], "/repo",
                "s7051@main", relation)
        finally:
            await mgr.shutdown_all()

    doc = asyncio.run(run())
    assert asked and set(asked) == {"s7051"}, asked
    assert "no mesh" not in doc["why"], doc["why"]


def test_the_widened_walk_names_the_mesh_it_found_the_leader_in(home, monkeypatch):
    """``found_in`` reaches the probe's answer (claunch-t9rj8). The gate and
    the push share this Router, so the one thing a person reading the gate's
    output needs when the target is not in the worker's roster is this
    field; leaving it out of the payload would mean the widening is correct
    and still unexplainable."""
    from claude_launcher.daemon.api import _landing_target
    from types import SimpleNamespace

    monkeypatch.setattr(landing_route.cflow_landing, "common_dir", lambda c: "/repo")

    class Member:
        def __init__(self, session):
            self.session = session
            self.roles = ["leader"]

    class Mesh:
        def __init__(self, name, members):
            self.name = name
            self.members = {m: Member(m) for m in members}

    class MeshManager:
        machine = ""

        def __init__(self):
            self._m = {"gds6": Mesh("gds6", ["s7104"]),
                       "claunch": Mesh("claunch", ["s29"])}

        def meshes_for_session(self, name):
            return [{"mesh": m} for m, mesh in self._m.items() if name in mesh.members]

        def list(self):
            return list(self._m.values())

        def get(self, name):
            return self._m[name]

        def is_local_member(self, mesh, member):
            return True

    from claude_launcher.daemon import cflow2_triggers

    def fake_landing_holders(manager, cwds, **kwargs):
        def holders(session, repo):
            return [landing_route.Holder("/claunch", "main", True, "v2")] \
                if session == "s29" else []
        return holders

    monkeypatch.setattr(cflow2_triggers, "landing_holders", fake_landing_holders)

    async def run():
        mgr = _manager()
        try:
            mgr.get = lambda name: SimpleNamespace(
                exited=False, held_at=None, sdef=None) if name == "s29" else \
                (_ for _ in ()).throw(KeyError(name))
            return await asyncio.to_thread(
                _landing_target, mgr, MeshManager(), ["/w"], "/w",
                "s7104@main", "independent")
        finally:
            await mgr.shutdown_all()

    doc = asyncio.run(run())
    assert doc["owner"] == "s29", doc
    assert doc["found_in"] == "claunch", doc
    from claude_launcher.gates import landing_target as gate
    assert gate.verdict(doc) == gate.TARGET == 0
    assert "found in mesh 'claunch'" in gate._render(doc, gate.TARGET)


# --------------------------------------------------------------------------- #
# POST /api/cflow2/landing-target/connect (claunch-4ec0k)
# --------------------------------------------------------------------------- #
class _Member:
    def __init__(self, handle, session):
        self.handle, self.session = handle, session


class _ChanMesh:
    def __init__(self, members, edges=()):
        self.members = {h: _Member(h, s) for h, s in members.items()}
        self.edges = {frozenset(e) for e in edges}

    def connected(self, a, b):
        return frozenset((a, b)) in self.edges


class _ChanMgr:
    def __init__(self, mesh):
        self.mesh = mesh
        self.links = []

    def get(self, name):
        return self.mesh

    def member_for_session(self, mesh, session):
        return next((m for m in mesh.members.values() if m.session == session), None)

    async def set_member_link(self, name, a, b, *, enabled, actor="", by=""):
        assert actor == ""  # the daemon's own edge, not the worker's
        self.links.append((name, a, b, enabled))
        self.mesh.edges.add(frozenset((a, b)))


def _channel(monkeypatch, mgr, owner, mesh_name="claunch", scope="s7154@main"):
    from claude_launcher.daemon import api

    monkeypatch.setattr(api, "_run_mesh_name", lambda cwd, sc: mesh_name)
    return asyncio.run(api._open_landing_channel(mgr, "/w", scope, owner))


def test_connect_opens_the_edge_to_the_receiver_the_router_named(monkeypatch):
    """The s7154 case: a coordinator's stacked child demoted to s29's queue,
    with only its parent edge."""
    mgr = _ChanMgr(_ChanMesh({"worker-mdock": "s7154", "s29": "s29", "s7149": "s7149"},
                             edges=[("worker-mdock", "s7149")]))
    out = _channel(monkeypatch, mgr, "s29")
    assert out == {"connected": True, "opened": True, "mesh": "claunch",
                   "handle": "worker-mdock", "owner_handle": "s29"}
    assert mgr.links == [("claunch", "worker-mdock", "s29", True)]


def test_connect_leaves_an_existing_edge_alone(monkeypatch):
    mgr = _ChanMgr(_ChanMesh({"w": "s7154", "p": "s7149"}, edges=[("w", "p")]))
    out = _channel(monkeypatch, mgr, "s7149")
    assert out["connected"] is True and out["opened"] is False
    assert mgr.links == []


@pytest.mark.parametrize("owner, mesh_name, members, needle", [
    (None, "claunch", {"w": "s7154"}, "no landing receiver"),
    ("s29", "", {"w": "s7154"}, "names no mesh"),
    ("s29", "claunch", {"w": "s7154"}, "'s29' has no member in mesh 'claunch'"),
    ("s29", "claunch", {"lead": "s29"}, "'s7154' has no member in mesh 'claunch'"),
])
def test_connect_says_why_no_edge_was_opened(monkeypatch, owner, mesh_name, members, needle):
    mgr = _ChanMgr(_ChanMesh(members))
    out = _channel(monkeypatch, mgr, owner, mesh_name=mesh_name)
    assert out["connected"] is False and needle in out["why"], out
    assert mgr.links == []


def test_the_connect_route_answers_with_the_probe_and_a_channel(home, monkeypatch):
    """Over HTTP, with no mesh in this app: the routing answer is the GET's,
    and ``channel`` says why nothing was opened."""
    _patch_holders(monkeypatch)

    async def run():
        mgr = _manager()
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = _client(app)
        await client.start_server()
        try:
            resp = await client.post(
                "/api/cflow2/landing-target/connect?cwd=/repo&scope=w1&relation=stacked",
                headers=AUTH,
            )
            assert resp.status == 200
            doc = await resp.json()
            assert {"owner", "holder", "why", "relation", "channel"} <= set(doc)
            assert doc["channel"]["connected"] is False
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())
