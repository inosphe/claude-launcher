"""The mesh link strategy (daemon/mesh_strategy.py), claunch-noib2.

A. DefaultStrategy rules, in order: self, kin/parent, leader, blacklist,
   whitelist, siblings (roots among roots, orphans of one lost parent among
   themselves, never a root with an orphan), otherwise apart.
B. Migration of a stored member table: used connected pairs and granted wire
   requests are kept, everything else dropped; cuts are not carried.
C. Guest flushes coalesce: many edits, one flush task in flight.
D. The validated responder edge (MeshManager.add_responder_link and the
   PATCH purpose=responder route): accepted cases and every refusal.
E. Persistence and the sync payload carry the strategy, not a pair table.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from claude_launcher.daemon import mesh_strategy as ms
from claude_launcher.daemon.mesh import MeshError, MeshManager
from claude_launcher.daemon.mesh_strategy import DefaultStrategy, MemberFacts

from test_mesh_wire import _Manager, _member


def _lookup(table):
    return table.get


F = MemberFacts


# --------------------------------------------------------------------------- #
# A. the rules
# --------------------------------------------------------------------------- #
def test_parent_child_connects_and_no_blacklist_overrides_it():
    st = DefaultStrategy()
    facts = {"p": F(), "c": F(parent="p")}
    assert st.connected("p", "c", facts.get)
    st.set_pair("p", "c", enabled=False, facts=facts.get)
    assert "c|p" in st.blacklist
    assert st.connected("p", "c", facts.get)


def test_kin_by_the_session_tree_connects_without_roster_lineage():
    st = DefaultStrategy()
    facts = {"a": F(parent="x"), "b": F(parent="y")}
    assert not st.connected("a", "b", facts.get)
    assert st.connected("a", "b", facts.get, kin=lambda a, b: True)


def test_the_leader_reaches_everyone_over_a_cut():
    st = DefaultStrategy()
    facts = {"l": F(roles=("leader",)), "deep": F(parent="mid"), "mid": F(parent="r"),
             "r": F()}
    assert st.connected("l", "deep", facts.get)
    st.set_pair("l", "deep", enabled=False, facts=facts.get)
    assert st.connected("deep", "l", facts.get)


def test_a_leader_held_as_a_subrole_counts():
    st = DefaultStrategy()
    facts = {"a": F(parent="x", roles=("worker", "leader")), "b": F(parent="y")}
    assert st.connected("a", "b", facts.get)


def test_siblings_connect_and_a_cut_holds_between_them():
    st = DefaultStrategy()
    facts = {"w1": F(parent="p"), "w2": F(parent="p"), "p": F()}
    assert st.connected("w1", "w2", facts.get)
    st.set_pair("w1", "w2", enabled=False, facts=facts.get)
    assert not st.connected("w1", "w2", facts.get)
    st.set_pair("w1", "w2", enabled=True, facts=facts.get)
    assert st.connected("w1", "w2", facts.get)
    assert st.blacklist == {} and st.whitelist == {}   # back to the rule


def test_roots_are_siblings_orphans_are_not_roots_siblings():
    st = DefaultStrategy()
    facts = {
        "r1": F(), "r2": F(),
        "o1": F(orphan_of="gone"), "o2": F(orphan_of="gone"),
        "o3": F(orphan_of="other"),
    }
    assert st.connected("r1", "r2", facts.get)
    assert not st.connected("r1", "o1", facts.get)
    assert st.connected("o1", "o2", facts.get)
    assert not st.connected("o1", "o3", facts.get)


def test_lineage_is_one_generation_and_uncles_are_apart():
    st = DefaultStrategy()
    facts = {"g": F(), "p": F(parent="g"), "u": F(parent="g"), "c": F(parent="p")}
    assert not st.connected("g", "c", facts.get)     # grandparent
    assert not st.connected("u", "c", facts.get)     # uncle
    st.set_pair("u", "c", enabled=True, facts=facts.get, meta={"by": "op"})
    assert st.connected("u", "c", facts.get)
    assert st.whitelist["c|u"]["by"] == "op"


def test_a_handle_outside_the_roster_is_connected_to_everyone():
    st = DefaultStrategy()
    assert st.connected("operator", "w1", {"w1": F(parent="p")}.get)


def test_connecting_a_pair_the_rule_already_connects_stores_nothing():
    st = DefaultStrategy()
    facts = {"a": F(), "b": F()}
    assert st.set_pair("a", "b", enabled=True, facts=facts.get) is False
    assert st.whitelist == {}


def test_forget_drops_entries_naming_departed_members():
    st = DefaultStrategy(whitelist={"a|b": {}, "a|c": {}}, blacklist={"b|c": {}})
    assert st.forget(["a", "b"]) == 2
    assert set(st.whitelist) == {"a|b"} and st.blacklist == {}


def test_lonely_matches_the_pair_by_pair_answer():
    st = DefaultStrategy(blacklist={"r1|r2": {}})
    facts = {"r1": F(), "r2": F(), "c": F(parent="p"), "p": F(orphan_of="x"),
             "solo": F(orphan_of="y")}
    members = list(facts)
    fast = st.lonely(members, members, facts)
    slow = ms.LinkStrategy.lonely(st, members, members, facts)
    assert fast == slow == {"r1", "r2", "solo"}


def test_round_trip_and_unknown_name_falls_back():
    st = DefaultStrategy(whitelist={"a|b": {"by": "x"}})
    again = ms.strategy_from_dict(json.loads(json.dumps(st.to_dict())))
    assert again == st
    assert ms.strategy_from_dict({"name": "nope"}).name == "default"
    # a hand-written list of keys reads with empty metadata, keys normalised
    assert ms.strategy_from_dict({"whitelist": ["b|a"]}).whitelist == {"a|b": {}}


# --------------------------------------------------------------------------- #
# B. migration
# --------------------------------------------------------------------------- #
def test_migration_keeps_used_pairs_and_granted_requests(tmp_path):
    log = tmp_path / "log.jsonl"
    log.write_text("\n".join(json.dumps(r) for r in [
        {"from": "rev", "to": "w1"},
        {"from": "w2", "to": ["rev", "w3"]},
        {"from": "w9", "to": "gone"},
        "not a dict",
    ]) + "\nnot json\n", encoding="utf-8")
    used = ms.used_pairs_from_log(log)
    assert used == {"rev|w1": 1, "rev|w2": 1, "w2|w3": 1, "gone|w9": 1}
    edges = {
        "rev|w1": True, "rev|w2": True,   # used: kept
        "rev|w3": True,                   # never used: dropped
        "w2|w3": False,                   # a cut: not carried
        "gone|w9": True,                  # names a departed member
    }
    out = ms.migrate_member_edges(
        edges, members=["rev", "w1", "w2", "w3", "w9"],
        wire_requests={"w1|w3": {"state": "granted", "decided_by": "lead"},
                       "w1|w9": {"state": "open"}},
        used=used,
    )
    assert set(out.strategy.whitelist) == {"rev|w1", "rev|w2", "w1|w3"}
    assert out.strategy.whitelist["w1|w3"]["by"] == "lead"
    assert out.strategy.blacklist == {}
    assert out.summary()["stored_true"] == 4 and out.summary()["stale"] == 1


def test_migration_with_lineage_drops_what_the_rule_explains():
    facts = {"p": F(), "c": F(parent="p"), "x": F(parent="q"), "q": F()}
    out = ms.migrate_member_edges(
        {"c|p": True, "c|x": True}, members=list(facts),
        used={"c|p": 3, "c|x": 1}, facts=facts.get,
    )
    assert set(out.strategy.whitelist) == {"c|x"}
    assert out.dropped_default == 1


# --------------------------------------------------------------------------- #
# C. flush coalescing
# --------------------------------------------------------------------------- #
def test_many_edits_keep_one_guest_flush_in_flight(home):
    async def run():
        mgr = _Manager()
        mgr.add("lead")
        for i in range(40):
            mgr.add(f"s{i}", parent="lead")
        mm = MeshManager(mgr, settle=0.01)
        mm.create("m")
        mesh = mm.get("m")
        _member(mesh, "boss", "lead", role="worker")
        for i in range(40):
            _member(mesh, f"w{i}", f"s{i}", role="worker")
        mesh.links = {"pcB": {"token_out": "t", "token_in": "u", "enabled": True}}
        mm.peer_transport = object()     # present; the flush itself is faked
        flushed = []
        started = asyncio.Event()
        release = asyncio.Event()

        async def fake_flush(mesh_, machine, urgent=False):
            flushed.append(machine)
            started.set()
            await release.wait()
            return True

        mm._flush_guest = fake_flush
        for i in range(1, 40):
            await mm.set_member_link("m", "w0", f"w{i}", enabled=False)
        await started.wait()
        assert len(flushed) == 1                       # one in flight, not 39
        # an edit made while that flush runs is owed one more pass
        await mm.set_member_link("m", "w1", "w2", enabled=False)
        assert len(flushed) == 1
        release.set()
        for _ in range(20):
            await asyncio.sleep(0)
        # one more pass for the edits made while the first ran, then quiet
        assert len(flushed) == 2
        assert "m" not in mm._flushing

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# D. the validated responder edge
# --------------------------------------------------------------------------- #
def _cousins():
    """w1 and rev are cousins: apart under the default rule."""
    mgr = _Manager()
    mgr.add("top")
    mgr.add("pa", parent="top")
    mgr.add("pb", parent="top")
    mgr.add("s1", parent="pa")
    mgr.add("sr", parent="pb")
    mm = MeshManager(mgr, settle=0.01)
    mm.create("m")
    mesh = mm.get("m")
    _member(mesh, "top", "top", role="worker")
    _member(mesh, "pa", "pa", role="worker")
    _member(mesh, "pb", "pb", role="worker")
    _member(mesh, "w1", "s1", role="worker")
    _member(mesh, "rev", "sr", role="reviewer")
    mgr._defs["s1"].status = lambda: "idle"
    mgr._defs["sr"].status = lambda: "idle"
    assert not mesh.connected("w1", "rev")
    return mgr, mm, mesh


def test_a_responder_edge_is_whitelisted_with_its_reason(home):
    mgr, mm, mesh = _cousins()
    asyncio.run(mm.add_responder_link("m", "w1", "rev", role="reviewer", run="r-1"))
    assert mesh.connected("w1", "rev")
    meta = mesh.link_strategy.whitelist["rev|w1"]
    assert (meta["by"], meta["reason"], meta["role"], meta["run"]) == (
        "w1", "responder", "reviewer", "r-1",
    )


@pytest.mark.parametrize("case", [
    "not-a-member", "wrong-role", "no-role", "responder-exited",
    "asker-exited", "asker-remote", "blacklisted",
])
def test_a_responder_edge_is_refused_unless_it_holds(home, case):
    mgr, mm, mesh = _cousins()
    me, other, role = "w1", "rev", "reviewer"
    if case == "not-a-member":
        other = "nobody"
    elif case == "wrong-role":
        role = "leader"
    elif case == "no-role":
        role = ""
    elif case == "responder-exited":
        mgr._defs["sr"].exited = True
    elif case == "asker-exited":
        mgr._defs["s1"].exited = True
    elif case == "asker-remote":
        mesh.peers = ["pcA", "pcB"]
        mesh.me = "pcA"
        mesh.members["w1"].machine = "pcB"
    elif case == "blacklisted":
        mesh.set_member_pair("w1", "rev", False, {"by": "operator"})
    with pytest.raises(MeshError):
        asyncio.run(mm.add_responder_link("m", me, other, role=role))
    assert "rev|w1" not in mesh.link_strategy.whitelist


def test_the_route_validates_a_responder_edge(home):
    import time

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app

    mgr, mm, mesh = _cousins()
    mgr.exit_hooks = []

    async def run():
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
        client = TestClient(TestServer(app))
        await client.start_server()
        auth = {"Authorization": "Bearer sekrit"}
        try:
            bad = await client.patch(
                "/api/mesh/m/members/w1/links/rev",
                json={"enabled": True, "purpose": "responder", "role": "leader"},
                headers=auth,
            )
            assert bad.status == 400
            assert not mesh.connected("w1", "rev")
            ok = await client.patch(
                "/api/mesh/m/members/w1/links/rev",
                json={"enabled": True, "purpose": "responder", "role": "reviewer",
                      "by": "w1"},
                headers=auth,
            )
            assert ok.status == 200
            assert mesh.link_strategy.whitelist["rev|w1"]["reason"] == "responder"
        finally:
            await client.close()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# E. persistence and sync
# --------------------------------------------------------------------------- #
def test_the_file_and_the_sync_carry_the_strategy(home):
    mgr, mm, mesh = _cousins()
    asyncio.run(mm.set_member_link("m", "w1", "rev", enabled=True))
    mm._persist_def(mesh)
    doc = json.loads((mm._mesh_dir("m") / "mesh.json").read_text(encoding="utf-8"))
    assert "member_edges" not in doc
    assert set(doc["link_strategy"]["whitelist"]) == {"rev|w1"}

    # a mirror adopts the authority's strategy and ignores a legacy table
    other = DefaultStrategy()
    assert mm._adopt_link_strategy(mesh, {"member_edges": {"a|b": True}}) is False
    assert set(mesh.link_strategy.whitelist) == {"rev|w1"}
    assert mm._adopt_link_strategy(mesh, {"link_strategy": other.to_dict()}) is True
    assert mesh.link_strategy.whitelist == {}
