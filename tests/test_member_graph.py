"""The member graph: who inside a mesh may message whom.

One layer up from ``test_mesh_graph.py``, whose edges are between *daemons*
and only move traffic around. An edge here is an ACL: members are never
routed, so a cut pair simply cannot speak.

Reach is the mesh's link strategy (daemon/mesh_strategy.py): lineage,
siblings (roots are siblings), the leader reaches everyone, plus a whitelist
and a blacklist. Nothing is stored per pair (claunch-noib2).

Scenario matrix:

A. The default strategy
   A1 roots reach each other
   A2 a spawned child reaches its parent and its siblings, no further
   A3 a join records nothing
   A4 a stored pair table from before strategies is converted on load

B. Cutting
   B1 a send to a disconnected member is refused, and the refusal names who
      the sender CAN reach
   B2 '*' narrows silently to the sender's neighbours
   B3 a cut is duplex — it holds whichever end sends
   B4 a fully isolated member's broadcast says so, not "no other members"

C. Isolation and the parent edge
   C1 isolate() leaves a member connected to the peers named, no others
   C2 a member is decided by the strategy whenever the other end joined
   C4 no cut withholds the parent edge, at either end of it

D. Authority
   D1 an agent may rewire an edge touching a session it spawned
   D2 an agent may not rewire an edge between two sessions it does not own
   D3 a human (no actor) may rewire anything

E. Lifecycle
   E1 list entries naming a departed member are pruned
   E2 the graph survives a reload from disk

F. The graph and the debt ledger agree

G. Nothing to rewire
"""

from __future__ import annotations

import asyncio
import json
import sys

import pytest

from claude_launcher import store
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshError, MeshManager

CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip())\n"
)

def _register_py_harness():
    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=False)


async def _team(mm: MeshManager, mgr: SessionManager, *, names=("lead", "w1", "w2")):
    """A mesh of real sessions, the first one parent to all the others. A
    first member named ``lead`` joins with the leader role (a handle's
    spelling alone never makes a leader)."""
    mm.create("team")
    for name in names:
        parent = None if name == names[0] else names[0]
        mgr.create(SessionDef(name=name, harness="py", parent=parent))
        await mm.join("team", name, role="leader" if name == "lead" else "")
    return mm.get("team")


async def _settled(mgr, timeout: float = 20.0):
    """Wait until every session has booted and gone idle (delivery is
    idle-gated, so a test that sends immediately would just queue)."""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if all(s.status() == "idle" for s in mgr.list()):
            return
        await asyncio.sleep(0.1)
    raise AssertionError("sessions never settled")


async def _drained(mesh, handle: str, timeout: float = 20.0):
    """Wait until `handle` has actually been delivered its mail -- `owed` only
    counts DELIVERED messages, so asserting before this races the worker."""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if mesh.pending(handle) == []:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{handle!r} still has pending mail")


def _unanswered(mesh, handle: str) -> bool:
    """The heartbeat's own verdict, computed exactly as mesh_policy does."""
    st = mesh.activity.get(handle) or {}
    return st.get("last_asked", 0.0) > 0 and st.get("last_sent", 0.0) < st["last_asked"]

# --------------------------------------------------------------------------- #
# A. default
# --------------------------------------------------------------------------- #
def test_sessions_a_human_started_all_reach_each_other(home, tmp_path):
    """A1: nobody spawned them, so they are all tier 0 and the packaged rule
    connects them — the complete graph a mesh of peers has always been."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mm.create("team")
        for name in ("a", "b", "c"):
            mgr.create(SessionDef(name=name, harness="py"))
            await mm.join("team", name)
        mesh = mm.get("team")
        assert mesh.neighbours("a") == ["b", "c"]
        assert mesh.neighbours("c") == ["a", "b"]
        await mgr.shutdown_all()

    asyncio.run(run())


def test_a_spawned_child_reaches_its_parent_and_its_siblings(home, tmp_path):
    """A2: the default link strategy. A child reaches the member that spawned
    it and the other children of that member, and nobody further: a
    grandchild reaches its parent, its own siblings and the leader (who
    reaches everyone), not its uncles."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mesh = await _team(mm, mgr, names=("lead", "w1", "w2"))
        assert mesh.neighbours("w1") == ["lead", "w2"]
        assert mesh.neighbours("w2") == ["lead", "w1"]
        mgr.create(SessionDef(name="helper", harness="py", parent="w1"))
        await mm.join("team", "helper")
        assert mesh.neighbours("helper") == ["lead", "w1"]
        assert mesh.connected("helper", "w2") is False
        await mgr.shutdown_all()

    asyncio.run(run())

def test_the_join_records_nothing(home, tmp_path):
    """A3: reach is computed, so a join writes no edge. The file carries the
    strategy and its (empty) exceptions, never a pair table."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        await _team(mm, mgr, names=("lead", "w1", "w2"))
        doc = json.loads(
            (mm._mesh_dir("team") / "mesh.json").read_text(encoding="utf-8")
        )
        assert "member_edges" not in doc
        assert doc["link_strategy"] == {
            "name": "default", "whitelist": {}, "blacklist": {},
        }
        await mgr.shutdown_all()

    asyncio.run(run())

def test_a_stored_pair_table_is_converted_on_load(home, tmp_path):
    """A4: a ``mesh.json`` from before link strategies carries
    ``member_edges``. Load converts it once: a connected pair that exchanged a
    message stays connected (whitelist), a pair that never did is dropped, the
    cuts are not carried, and the next file has no table."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        root = tmp_path / "mesh"
        mm = MeshManager(mgr, root=root)
        mesh = await _team(mm, mgr, names=("lead", "w1", "w2"))
        mgr.create(SessionDef(name="w1a", harness="py", parent="w1"))
        await mm.join("team", "w1a")
        assert mesh.connected("w1a", "w2") is False      # an uncle
        path = mm._mesh_dir("team") / "mesh.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc.pop("link_strategy")
        doc["member_edges"] = {
            "w1a|w2": True,       # used below: kept
            "lead|w1a": True,     # never used: dropped
            "w1|w2": False,       # a cut: not carried
            "gone|w1": True,      # names nobody: dropped
        }
        path.write_text(json.dumps(doc), encoding="utf-8")
        (path.parent / "log.jsonl").write_text(
            json.dumps({"id": "m1", "from": "w2", "to": ["w1a"], "body": "hi"}) + "\n",
            encoding="utf-8",
        )

        reloaded = MeshManager(mgr, root=root)
        reloaded.load_all()
        again = reloaded.get("team")
        assert set(again.link_strategy.whitelist) == {"w1a|w2"}
        assert again.link_strategy.blacklist == {}
        assert again.connected("w1a", "w2") is True
        assert again.connected("w1", "w2") is True        # siblings again
        assert again.link_strategy_migrated["used_true"] == 1
        after = json.loads(path.read_text(encoding="utf-8"))
        assert "member_edges" not in after
        assert set(after["link_strategy"]["whitelist"]) == {"w1a|w2"}
        await mgr.shutdown_all()

    asyncio.run(run())

# --------------------------------------------------------------------------- #
# B. cutting
# --------------------------------------------------------------------------- #
def test_a_send_across_a_cut_is_refused_and_names_the_alternative(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        await _team(mm, mgr)
        await mm.set_member_link("team", "w1", "w2", enabled=False)
        # B1
        with pytest.raises(MeshError) as exc:
            await mm.send("team", "w1", "w2", "hello")
        # A blacklisted pair says so, with the entry's record (claunch-noib2).
        assert "w1 cannot message w2 in mesh team: the pair is blacklisted" in str(exc.value)
        assert "reason: none given; by operator at " in str(exc.value)
        assert "no connection to w2" not in str(exc.value)
        assert "lead" in str(exc.value)  # who it CAN reach
        await mgr.shutdown_all()

    asyncio.run(run())


def test_broadcast_narrows_to_the_senders_neighbours(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mesh = await _team(mm, mgr)
        await mm.set_member_link("team", "w1", "w2", enabled=False)
        # B2: no error — a broadcast means "everyone I can reach"
        result = await mm.send("team", "w1", "*", "morning")
        assert result["recipients"] == ["lead"]
        assert mesh.pending("w2") == []
        await mgr.shutdown_all()

    asyncio.run(run())


def test_a_cut_holds_from_either_end(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        await _team(mm, mgr)
        await mm.set_member_link("team", "w1", "w2", enabled=False)
        # B3: the edge was named (w1, w2); the reverse must be just as dead
        with pytest.raises(MeshError):
            await mm.send("team", "w2", "w1", "and back")
        await mgr.shutdown_all()

    asyncio.run(run())


def test_an_isolated_members_broadcast_explains_itself(home, tmp_path):
    """B4: 'no other members to deliver to' would be a lie with two peers in
    the roster — and sends the agent looking for the wrong problem."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        # No leader here: a leader reaches every member over any cut.
        await _team(mm, mgr, names=("lead", "w1", "w2"))
        # A direct parent/child pair reaches each other over any cut
        # (claunch-mz09h); an isolated member is one with no parent here.
        mgr.detach("w1")
        await mm.isolate_member("team", "w1", keep=())
        with pytest.raises(MeshError) as exc:
            await mm.send("team", "w1", "*", "anyone?")
        assert "not connected to any" in str(exc.value)
        await mgr.shutdown_all()

    asyncio.run(run())

# --------------------------------------------------------------------------- #
# C. rules and standing isolation
# --------------------------------------------------------------------------- #
def test_isolate_keeps_exactly_the_named_peers(home, tmp_path):
    """C1: still the operator's blunt instrument, now on a graph where most
    of the cuts it would make are already the default."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mm.create("team")
        for name in ("a", "b", "c", "qa"):
            mgr.create(SessionDef(name=name, harness="py"))
            await mm.join("team", name)
        mesh = mm.get("team")
        cut = await mm.isolate_member("team", "qa", keep={"a"})
        assert sorted(cut) == ["b", "c"]
        assert mesh.neighbours("qa") == ["a"]
        assert mesh.neighbours("b") == ["a", "c"]  # untouched pair
        await mgr.shutdown_all()

    asyncio.run(run())


def test_a_wired_member_stays_isolated_from_later_joiners(home, tmp_path):
    """C2: the reversal. Isolation used to be a snapshot — cuts against the
    members present, and a standing invitation to everyone who arrived after
    — so a child quietly gained a peer every time the fleet grew. A wired
    member has the edges its join recorded and no others, whenever the other
    end showed up."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mesh = await _team(mm, mgr, names=("lead", "w1"))
        mgr.create(SessionDef(name="late", harness="py"))
        await mm.join("team", "late")
        # `late` is a root, so the packaged rule connects it to the other
        # root — and to the child of that root, not at all.
        assert mesh.connected("lead", "late") is True
        assert mesh.connected("w1", "late") is False
        await mgr.shutdown_all()

    asyncio.run(run())


def test_a_parent_arriving_after_its_child_still_gets_the_edge(home, tmp_path):
    """C4, other end. A member can join at either end of a spawn edge — a
    lead that left and rejoined reaches the workers still running for it."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mesh = await _team(mm, mgr, names=("lead", "w1", "w2"))
        await mm.set_member_link("team", "lead", "w1", enabled=False)
        await mm.leave("team", "lead")
        strategy = mesh.link_strategy
        assert not [k for k in {**strategy.whitelist, **strategy.blacklist}
                    if "lead" in k.split("|")]
        await mm.join("team", "lead")
        assert mesh.neighbours("lead") == ["w1", "w2"]
        await mgr.shutdown_all()

    asyncio.run(run())

def test_no_cut_can_withhold_the_parent_edge(home, tmp_path):
    """C4: a child that cannot reach its parent cannot report, and the reply
    command its briefing hands it fails. A blacklist entry against the pair is
    recorded and does not hold while the spawn edge does."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mm.create("team")
        for name, parent in (("lead", None), ("w1", "lead"), ("other", None)):
            mgr.create(SessionDef(name=name, harness="py", parent=parent))
            await mm.join("team", name)
        mesh = mm.get("team")
        await mm.set_member_link("team", "lead", "w1", enabled=False)
        assert mesh.connected("lead", "w1") is True
        assert mesh.neighbours("w1") == ["lead"]
        # two roots are siblings; a cut between them holds
        assert mesh.connected("lead", "other") is True
        await mm.set_member_link("team", "lead", "other", enabled=False)
        assert mesh.connected("lead", "other") is False
        await mgr.shutdown_all()

    asyncio.run(run())

# --------------------------------------------------------------------------- #
# D. authority
# --------------------------------------------------------------------------- #
def test_a_parent_may_wire_up_its_own_children(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mesh = await _team(mm, mgr)
        # D1: lead spawned both, so it owns both ends
        await mm.set_member_link("team", "w1", "w2", enabled=False, actor="lead")
        assert mesh.connected("w1", "w2") is False
        await mgr.shutdown_all()

    asyncio.run(run())


def test_a_sibling_may_not_rewire_its_peers(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mesh = await _team(mm, mgr)
        # D2: w1 spawned nothing — it owns no edge, not even one it is on
        with pytest.raises(MeshError) as exc:
            await mm.set_member_link("team", "lead", "w2", enabled=False, actor="w1")
        assert "may not rewire" in str(exc.value)
        assert mesh.connected("lead", "w2") is True
        await mgr.shutdown_all()

    asyncio.run(run())


def test_a_human_owns_the_whole_graph(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mesh = await _team(mm, mgr)
        # D3: no actor = the CLI or the dashboard, which is not restricted
        await mm.set_member_link("team", "w1", "w2", enabled=False)
        assert mesh.connected("w1", "w2") is False
        await mgr.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# E. lifecycle
# --------------------------------------------------------------------------- #
def test_leaving_prunes_the_edges_that_named_you(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mesh = await _team(mm, mgr, names=("lead", "w1", "w2"))
        await mm.set_member_link("team", "w1", "w2", enabled=False)
        await mm.leave("team", "w2")
        strategy = mesh.link_strategy
        assert not [k for k in {**strategy.whitelist, **strategy.blacklist}
                    if "w2" in k.split("|")]
        # E1: a different session reusing the handle starts clean — it is
        # decided by the strategy, not by what its predecessor was dealt.
        mgr.create(SessionDef(name="w2b", harness="py", parent="lead"))
        await mm.join("team", "w2b", handle="w2")
        assert mesh.neighbours("w2") == ["lead", "w1"]
        assert mesh.connected("w1", "w2") is True
        await mgr.shutdown_all()

    asyncio.run(run())

def test_the_graph_survives_a_reload(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        root = tmp_path / "mesh"
        mm = MeshManager(mgr, root=root)
        await _team(mm, mgr)
        await mm.set_member_link("team", "w1", "w2", enabled=False)
        # E2
        reloaded = MeshManager(mgr, root=root)
        reloaded.load_all()
        assert reloaded.get("team").connected("w1", "w2") is False
        await mgr.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# F. the graph and the debt ledger agree
# --------------------------------------------------------------------------- #
def test_cutting_an_edge_settles_the_debt_it_carried(home, tmp_path):
    """F1: `owed` is recomputed through the graph, the heartbeat's
    `last_asked` is a stamp that would just sit there. Left alone the two
    disagree -- and the nudge would be worse than noise, because a member
    that obeyed it would have its reply refused by the same cut."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh", settle=0.05)
        mm.start()
        mesh = await _team(mm, mgr, names=("lead", "w1"))
        await _settled(mgr)

        await mm.send("team", "lead", "w1", "please answer", type="ask")
        await _drained(mesh, "w1")
        assert len(mesh.owed("w1")) == 1
        assert _unanswered(mesh, "w1") is True

        # A cut between a direct parent and child does not hold
        # (claunch-mz09h); the pair is detached first so it can.
        mgr.detach("w1")
        await mm.set_member_link("team", "lead", "w1", enabled=False)
        assert mesh.owed("w1") == []
        assert _unanswered(mesh, "w1") is False

        await mm.shutdown()
        await mgr.shutdown_all()

    asyncio.run(run())


def test_a_cut_elsewhere_leaves_a_real_debt_being_chased(home, tmp_path):
    """F2: settling is per member and only when nothing is left -- a member
    that still owes someone reachable must still be nudged."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh", settle=0.05)
        mm.start()
        mesh = await _team(mm, mgr, names=("lead", "w1", "w2"))
        await _settled(mgr)
        # Siblings reach each other by the default rule.
        assert mesh.connected("w2", "w1")

        await mm.send("team", "lead", "w1", "answer me", type="ask")
        await mm.send("team", "w2", "w1", "and me", type="ask")
        await _drained(mesh, "w1")
        assert len(mesh.owed("w1")) == 2

        await mm.set_member_link("team", "w2", "w1", enabled=False)
        assert len(mesh.owed("w1")) == 1        # lead's question stands
        assert _unanswered(mesh, "w1") is True  # ...so the chase continues

        await mm.shutdown()
        await mgr.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# G. nothing to rewire
# --------------------------------------------------------------------------- #
def test_rewire_has_nothing_to_open(home, tmp_path):
    """G1: the strategy is asked at every question, so a rule never needs
    applying to the members already here. The route still answers, with no
    edge opened, so an old CLI does not get a 404."""
    _register_py_harness()
    import time

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, settle=0.05, root=tmp_path / "mesh")
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
        client = TestClient(TestServer(app))
        await client.start_server()
        auth = {"Authorization": "Bearer sekrit"}
        try:
            await client.post("/api/mesh", json={"name": "web"}, headers=auth)
            for session in ("coder1", "qa1"):
                mgr.create(SessionDef(name=session, harness="py", cwd=str(tmp_path)))
                await client.post(
                    "/api/mesh/web/members",
                    json={"session": session, "handle": session}, headers=auth,
                )
            resp = await client.post("/api/mesh/web/rewire", json={}, headers=auth)
            assert resp.status == 200
            assert (await resp.json())["opened"] == []
            assert mm.get("web").link_strategy.whitelist == {}
        finally:
            await client.close()
        await mgr.shutdown_all()

    asyncio.run(run())
