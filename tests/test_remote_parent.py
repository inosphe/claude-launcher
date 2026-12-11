"""A parent on another host (claunch-oyrb6.2, epic claunch-oyrb6 step 1).

A session may be adopted by a session on another daemon. The child host's
record keeps the parent in its own fields (``SessionDef.remote_parent`` +
``remote_parent_machine`` + ``remote_parent_mesh``) and leaves ``parent``
empty, so every path that compares a local parent *name* reads "no local
parent". This file pins:

R1 the record round-trips through ``to_dict``/``from_dict`` and the daemon's
   store (a restart keeps it), and ``parent_ref`` reads it;
R2 ``manager.adopt_remote`` records it (depth guard, previous parent named);
   a local reparent or detach clears it;
R3 the adopt gate files a relayed ask, shows the previous parent, never looks
   the asker up locally, and on approval records the remote parent, tells
   the target and a local former parent, and relays the outcome;
R4 the mesh relay admits the ask only with the link token and both
   memberships, and carries the outcome back;
R5 a run whose driver has a remote parent: ``$session.parent`` names it (so
   the parent's plan accept still stands), the ``{role: parent}`` group is
   skipped with a reason naming the host and falls to a person, a local
   session of the same name gets no authority, and the run-event recipient
   is nobody (never the local leader);
R6 the daemon's v2 scan writes the remote parent into the run state and
   removes it when the parent is cut.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json

import pytest

from claude_launcher import parent_ref
from claude_launcher.cflow2 import runtime
from claude_launcher.cflow2.store import RunStore
from claude_launcher.daemon import adopt_gate, cflow_clock, db
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import ManagerError, SessionManager
from claude_launcher.daemon.mesh import MeshError

from test_reparent import _Fake, _tree


def _remote(name: str, parent: str = "boss", machine: str = "pcA",
            mesh: str = "m") -> SessionDef:
    return SessionDef(name=name, harness="py", remote_parent=parent,
                      remote_parent_machine=machine, remote_parent_mesh=mesh)


# --------------------------------------------------------------------------- #
# R1 the record
# --------------------------------------------------------------------------- #
def test_the_remote_parent_round_trips_and_leaves_parent_empty():
    sdef = _remote("w1")
    doc = sdef.to_dict()
    assert doc["remote_parent"] == "boss"
    assert doc["remote_parent_machine"] == "pcA"
    assert doc["remote_parent_mesh"] == "m"
    assert "parent" not in doc or doc["parent"] is None
    back = SessionDef.from_dict(json.loads(json.dumps(doc)))
    assert back.parent is None
    assert (back.remote_parent, back.remote_parent_machine,
            back.remote_parent_mesh) == ("boss", "pcA", "m")
    ref = parent_ref.of_sdef(back)
    assert ref == parent_ref.ParentRef("boss", "pcA", "m") and ref.remote
    assert ref.label() == "boss (host pcA)"
    # a session without one writes none of the keys
    plain = SessionDef(name="x", harness="py").to_dict()
    assert not any(k.startswith("remote_parent") for k in plain)
    assert parent_ref.of_sdef(SessionDef(name="x", harness="py")) is None


def test_a_local_parent_is_read_first():
    sdef = SessionDef(name="w", harness="py", parent="lead")
    assert parent_ref.of_sdef(sdef) == parent_ref.ParentRef("lead")
    assert not parent_ref.of_sdef(sdef).remote


# --------------------------------------------------------------------------- #
# R2 the manager
# --------------------------------------------------------------------------- #
def test_adopt_remote_records_it_and_survives_a_restart(home):
    mgr = _tree()
    out = mgr.adopt_remote("w1", "boss", "pcA", "m")
    assert out["previous"] == "lead" and out["depth"] == 1
    sdef = mgr.get("w1").sdef
    assert sdef.parent is None and sdef.orphan_of is None
    assert parent_ref.remote_of_sdef(sdef) == parent_ref.ParentRef("boss", "pcA", "m")
    # nothing local holds it any more; its own subtree stays under it
    assert mgr.children("lead") == ["w2"]
    assert mgr.descendants("w1") == ["w1a"]
    # the daemon's next start reads the same record
    saved = {e["def"]["name"]: e["def"] for e in db.open_default().load_all()}
    back = SessionDef.from_dict(saved["w1"])
    assert back.parent is None and back.remote_parent == "boss"
    assert back.remote_parent_machine == "pcA" and back.remote_parent_mesh == "m"


def test_adopt_remote_names_a_remote_previous_parent(home):
    mgr = _tree()
    mgr.adopt_remote("w1", "boss", "pcA", "m")
    out = mgr.adopt_remote("w1", "chief", "pcC", "m")
    assert out["previous"] == "boss (host pcA)"
    assert mgr.get("w1").sdef.remote_parent == "chief"


def test_adopt_remote_holds_the_depth_limit(home):
    mgr = _tree()
    mgr._sessions["s1"] = _Fake("s1", "solo")
    mgr._sessions["s2"] = _Fake("s2", "s1")
    mgr._sessions["s3"] = _Fake("s3", "s2")  # solo -> s1 -> s2 -> s3: height 3
    with pytest.raises(ManagerError, match="spawn.max_depth"):
        mgr.adopt_remote("solo", "boss", "pcA", "m")  # s3 would sit at 4
    assert mgr.get("solo").sdef.remote_parent is None
    mgr.adopt_remote("s1", "boss", "pcA", "m")  # s3 lands at 3: allowed


def test_adopt_remote_needs_all_three(home):
    mgr = _tree()
    with pytest.raises(ManagerError):
        mgr.adopt_remote("w1", "boss", "", "m")


def test_a_local_reparent_clears_the_remote_parent(home):
    mgr = _tree()
    mgr.adopt_remote("w1", "boss", "pcA", "m")
    out = mgr.reparent("w1", "w2")
    assert out["parent"] == "w2"
    sdef = mgr.get("w1").sdef
    assert sdef.parent == "w2" and sdef.remote_parent is None
    assert sdef.remote_parent_machine is None and sdef.remote_parent_mesh is None


def test_detach_cuts_a_remote_parent(home):
    mgr = _tree()
    mgr.adopt_remote("w1", "boss", "pcA", "m")
    out = mgr.detach("w1")
    assert out == {"session": "w1", "previous": "boss (host pcA)"}
    assert parent_ref.of_sdef(mgr.get("w1").sdef) is None
    with pytest.raises(ManagerError, match="no parent"):
        mgr.detach("w1")


# --------------------------------------------------------------------------- #
# R3 the adopt gate
# --------------------------------------------------------------------------- #
class _GateTree:
    """lead -> w1, plus a LOCAL session named ``boss`` -- the remote asker's
    name -- which must never be read as the asker."""

    def __init__(self):
        self.sessions = {n: _GateS(n, p) for n, p in
                         (("lead", None), ("w1", "lead"), ("boss", None), ("solo", None))}
        self.adopted = []

    def get(self, name):
        if name not in self.sessions:
            raise ManagerError(f"no session named {name!r}")
        return self.sessions[name]

    def descendants(self, name):
        return []

    def adopt_remote(self, child, session, machine, mesh):
        node = self.sessions[child]
        previous = parent_ref.previous_label(node.sdef)
        node.sdef = dataclasses.replace(
            node.sdef, parent=None, remote_parent=session,
            remote_parent_machine=machine, remote_parent_mesh=mesh)
        self.adopted.append((child, session, machine, mesh))
        return {"session": child, "previous": previous, "depth": 1}


class _GateS:
    def __init__(self, name, parent=None):
        self.sdef = SessionDef(name=name, harness="py", cwd=f"/w/{name}", parent=parent)
        self.exited = False
        self.held_at = None


def _remote_gate(tmp_path, tree=None):
    tree = tree or _GateTree()
    told, relayed = [], []

    async def remote_tell(record):
        relayed.append(dict(record))
        return True

    async def move(child, parent):  # the local move: must not be called
        raise AssertionError(f"local move {child} -> {parent}")

    gate = adopt_gate.AdoptGate(
        manager=tree, path=tmp_path / adopt_gate.FILE,
        notify=lambda to, msg: told.append((to, msg)) or True,
        move=move, remote_tell=remote_tell,
    )
    return gate, tree, told, relayed


def _submit(gate, target="w1", session="boss", machine="pcA"):
    return gate.submit_remote(session=session, machine=machine, mesh="m",
                              target=target, reason="its area", host="pcB")


def test_a_relayed_ask_is_filed_and_shows_the_previous_parent(home, tmp_path):
    gate, tree, told, relayed = _remote_gate(tmp_path)
    rec = _submit(gate)
    assert rec["status"] == adopt_gate.PENDING
    assert rec["remote"] == {"machine": "pcA", "mesh": "m"}
    assert rec["target_parent"] == "lead" and rec["host"] == "pcB"
    assert adopt_gate.asker_label(rec) == "boss (host pcA)"
    assert told == [] and relayed == [] and tree.adopted == []


def test_approval_records_the_remote_parent_and_tells_who_it_should(home, tmp_path):
    gate, tree, told, relayed = _remote_gate(tmp_path)
    rec = _submit(gate)

    async def run():
        out = await gate.approve(rec["id"], decided_by="web")
        await asyncio.sleep(0)  # the relay task
        await asyncio.sleep(0)
        return out

    out = asyncio.run(run())
    assert out["status"] == adopt_gate.APPROVED and out["previous"] == "lead"
    assert tree.adopted == [("w1", "boss", "pcA", "m")]
    sdef = tree.sessions["w1"].sdef
    assert sdef.parent is None and sdef.remote_parent == "boss"
    # the outcome went over the relay, never into the local 'boss'
    assert [r["id"] for r in relayed] == [rec["id"]]
    assert "boss" not in [to for to, _ in told]
    assert [to for to, _ in told] == ["w1", "lead"]
    assert "boss (host pcA)" in told[0][1] and "a person here" in told[0][1]
    assert "boss (host pcA)" in told[1][1] and "no longer your child" in told[1][1]
    msg = adopt_gate.outcome_message(relayed[0])
    assert "remote child" in msg and "host pcB" in msg


def test_a_target_with_a_remote_parent_is_moved_and_its_old_parent_not_typed_to(
        home, tmp_path):
    tree = _GateTree()
    tree.sessions["solo"].sdef = _remote("solo", "chief", "pcC")
    gate, tree, told, relayed = _remote_gate(tmp_path, tree)
    rec = _submit(gate, target="solo")
    assert rec["target_parent"] == "chief (host pcC)"
    out = asyncio.run(gate.approve(rec["id"]))
    assert out["previous"] == "chief (host pcC)"
    # the remote former parent is step 2's to tell; nothing typed locally
    assert [to for to, _ in told] == ["solo"]


def test_a_local_session_of_the_askers_name_does_not_make_it_moot(home, tmp_path):
    gate, tree, told, relayed = _remote_gate(tmp_path)
    rec = _submit(gate)
    tree.sessions["boss"].exited = True  # the LOCAL boss, not the asker
    assert gate.get(rec["id"])["status"] == adopt_gate.PENDING
    tree.sessions["w1"].exited = True  # the target is local: that one counts
    assert gate.get(rec["id"])["status"] == adopt_gate.MOOT


def test_one_open_remote_ask_per_target(home, tmp_path):
    gate, tree, told, relayed = _remote_gate(tmp_path)
    rec = _submit(gate)
    again = _submit(gate)
    assert again["existing"] and again["id"] == rec["id"]
    with pytest.raises(adopt_gate.GateRefused) as exc:
        _submit(gate, machine="pcC")  # same name, another host: another asker
    assert exc.value.status == 409
    with pytest.raises(adopt_gate.GateRefused) as exc:
        gate.submit(session="lead", target="w1")  # a local asker meanwhile
    assert exc.value.status == 409


def test_a_remote_ask_for_its_own_child_is_refused(home, tmp_path):
    tree = _GateTree()
    tree.sessions["solo"].sdef = _remote("solo", "boss", "pcA")
    gate, *_ = _remote_gate(tmp_path, tree)
    with pytest.raises(adopt_gate.GateRefused) as exc:
        _submit(gate, target="solo")
    assert exc.value.status == 409


def test_a_remote_ask_survives_a_reload(home, tmp_path):
    gate, tree, *_ = _remote_gate(tmp_path)
    rec = _submit(gate)
    again, *_ = _remote_gate(tmp_path, tree)
    assert again.get(rec["id"])["remote"] == {"machine": "pcA", "mesh": "m"}


# --------------------------------------------------------------------------- #
# R4 the relay
# --------------------------------------------------------------------------- #
def test_the_relay_files_on_the_child_host_and_carries_the_outcome(home, tmp_path):
    from test_mesh_ops import _dispatch_peer, _linked_pair, _manager, _register_py_harness

    _register_py_harness()
    calls = []

    async def run():
        mgr = _manager()
        mm_a, mm_b = await _linked_pair(mgr, tmp_path, calls)
        machines = {"pcA": mm_a, "pcB": mm_b}
        gate_b = adopt_gate.AdoptGate(
            manager=mgr, path=tmp_path / "b" / adopt_gate.FILE,
            notify=lambda to, msg: True,
            remote_tell=mm_b.adopt_outcome_send)
        outcomes = []

        async def call(machine, path, body):
            calls.append((machine, path))
            mm = machines[machine]
            if path == "/peer/adopt/request":
                info = mm.peer_adopt_accept(body["mesh"], body["machine"],
                                            body["token"], body["asker"],
                                            body["session"])
                rec = gate_b.submit_remote(
                    session=info["asker"], machine=info["machine"],
                    mesh=info["mesh"], target=info["target"],
                    reason=body.get("reason") or "", host=info["host"])
                return {"adopt_request": rec["id"]}
            if path == "/peer/adopt/outcome":
                mm.peer_adopt_outcome_accept(body["mesh"], body["machine"],
                                             body["token"], body["session"])
                outcomes.append((machine, body["session"], body["record"]))
                return {"told": True}
            return _dispatch_peer(mm, path, body)

        for mm in machines.values():
            mm.peer_transport = call

        # sa on pcA asks to adopt bob (sb on pcB)
        found = mm_a.remote_adopt_target("sa", "bob")
        assert found is not None
        mesh, me, member = found
        assert member.machine == "pcB"
        answer = await mm_a.adopt_remote_request(mesh, me, member, "its area")
        assert ("pcB", "/peer/adopt/request") in calls
        rid = answer["adopt_request"]
        assert gate_b.get(rid)["remote"]["machine"] == "pcA"
        assert mgr.get("sb").sdef.remote_parent is None  # nothing moved yet

        out = await gate_b.approve(rid)
        for _ in range(5):
            await asyncio.sleep(0)
        assert out["status"] == adopt_gate.APPROVED
        sdef = mgr.get("sb").sdef
        assert sdef.parent is None
        assert (sdef.remote_parent, sdef.remote_parent_machine) == ("sa", "pcA")
        assert outcomes and outcomes[0][:2] == ("pcA", "sa")
        assert outcomes[0][2]["status"] == adopt_gate.APPROVED

        # a local session is not a remote target: the local gate takes it
        assert mm_a.remote_adopt_target("sa", "alice") is None
        # a bad link token is refused on the child host
        with pytest.raises(MeshError):
            mm_b.peer_adopt_accept(mesh.wire_name, "pcA", "wrong", "sa", "sb")
        # an asker that is not a member FROM that machine is refused
        link = mm_b.get(mm_b.meshes_for_session("sb")[0]["mesh"]).links["pcA"]
        with pytest.raises(MeshError, match="not a member from daemon"):
            mm_b.peer_adopt_accept(mesh.wire_name, "pcA", link["token_in"],
                                   "sx", "sb")
        # a target that is not a member of the mesh here is refused
        with pytest.raises(MeshError, match="not a member of mesh"):
            mm_b.peer_adopt_accept(mesh.wire_name, "pcA", link["token_in"],
                                   "sa", "sx")
        await mm_a.shutdown()
        await mm_b.shutdown()
        await mgr.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# R5 the run's view
# --------------------------------------------------------------------------- #
def _remote_state(local: str = "") -> dict:
    return {runtime.DRIVER_PARENT: local, "driver": "w1",
            parent_ref.DRIVER_PARENT_REMOTE:
                {"session": "boss", "machine": "pcA", "mesh": "m"}}


def test_the_session_env_names_a_remote_parent_but_gives_it_no_authority():
    state = _remote_state()
    env = runtime._session_env(state)
    assert env == {"driver": "w1", "parent": "boss", "parent_host": "pcA"}
    # driver_parent_of keeps its meaning: the LOCAL parent, so ""
    assert runtime.driver_parent_of(state) == ""
    assert runtime.driver_parent_ref(state).remote
    # a local session that shares the name is not the parent
    assert runtime.gate_authority(state, "boss") == ""
    # a local parent is unchanged
    local = {runtime.DRIVER_PARENT: "lead", "driver": "w1"}
    assert runtime._session_env(local) == {"driver": "w1", "parent": "lead",
                                           "parent_host": ""}
    assert runtime.gate_authority(local, "lead") == runtime.CALLER_PARENT


LATE_ASK = """
cflow: 2
name: t
nodes:
  w: {prompt: work}
  a:
    prompt: a
    ask:
      prompt: accept the plan?
      from: [{role: parent}]
      options:
        accept: {description: accept, outcome: ok}
        revise: {description: revise, outcome: ok}
body: {seq: [w, a]}
"""


def _late_ask_run(tmp_path):
    """A run whose driver's parent is on another host: the daemon's scan has
    written the remote parent before the ask opens (as it does for a run
    that started before the adoption)."""
    import textwrap

    from claude_launcher.cflow2 import frontend

    from test_cflow2_parent_gate import T0

    cwd, scope = str(tmp_path), "w1"
    runtime.start(frontend.compile_text(textwrap.dedent(LATE_ASK)), cwd=cwd,
                  scope=scope, caps={}, now=T0, driver="w1", driver_parent="")
    st = RunStore(cwd, scope)
    cflow_clock.RunEventClock._sync_driver_parent(
        st, st.load_state(), "", {"session": "boss", "machine": "pcA", "mesh": "m"})
    inst = runtime.status(cwd=cwd, scope=scope, now=T0)["tasks"][0]["instance"]
    runtime.report(inst, "ok", None, cwd=cwd, scope=scope, now=T0)
    state = RunStore(cwd, scope).load_state()
    (rec,) = (state.get("asks") or {}).values()
    return cwd, scope, rec


def test_the_parent_accept_falls_to_a_person_with_the_host_named(tmp_path):
    """The parent-plan-accept shape: the only candidate is the parent. With
    the parent on another host the ask goes to a person at once, and the
    card's reason names the parent and its host."""
    cwd, scope, rec = _late_ask_run(tmp_path)
    assert rec["resolution"] == runtime.RES_HUMAN
    reason = rec["skipped"][0]["reason"]
    assert "'boss'" in reason and "pcA" in reason and "claunch-oyrb6" in reason
    falls = [e for e in runtime.journal(cwd=cwd, scope=scope)
             if e["event"] == "fallback"]
    assert falls and "pcA" in falls[-1]["cause"]
    # and the step that exists only for a delegated run still stands
    assert runtime._session_env(RunStore(cwd, scope).load_state())["parent"] == "boss"


def test_plan_route_skips_the_parent_group_with_the_host_named(tmp_path):
    from claude_launcher.cflow2 import asks

    from test_cflow2_parent_gate import ASK, AskDrv

    d = AskDrv(tmp_path, src=ASK)  # a local parent: the ask is routed
    rec = (d.state().get("asks") or {})[d.ask_id]
    ref = parent_ref.ParentRef("boss", "pcA", "m")
    plan = asks.plan_route(rec, None, parent="", remote_parent=ref)
    assert plan["asked"] == []
    reason = plan["skipped"][0]["reason"]
    assert "'boss'" in reason and "pcA" in reason
    # with no remote parent the old words stand
    plan = asks.plan_route(rec, None, parent="")
    assert plan["skipped"][0]["reason"] == "the driving session has no parent session"


class _ClockS:
    def __init__(self, sdef, exited=False):
        self.sdef = sdef
        self.exited = exited


class _ClockMgr:
    def __init__(self, sessions):
        self._sessions = sessions

    def get(self, name):
        if name not in self._sessions:
            raise KeyError(name)
        return self._sessions[name]

    def list(self):
        return list(self._sessions.values())


def test_the_run_event_recipient_is_nobody_for_a_remote_child():
    w1 = _ClockS(_remote("w1"))
    boss = _ClockS(SessionDef(name="boss", harness="py"))  # same name, local

    class _Mesh:
        def meshes_for_session(self, scope):  # the leader fallback: unreached
            raise AssertionError("asked the mesh for a leader")

    clock = cflow_clock.RunEventClock(_ClockMgr({"w1": w1, "boss": boss}), _Mesh())
    assert clock._recipient("/w", "w1") is None
    # a local child still reaches its parent
    w2 = _ClockS(SessionDef(name="w2", harness="py", parent="boss"))
    clock = cflow_clock.RunEventClock(_ClockMgr({"w2": w2, "boss": boss}), _Mesh())
    assert clock._recipient("/w", "w2") is boss


# --------------------------------------------------------------------------- #
# R6 the scan keeps the run's copy
# --------------------------------------------------------------------------- #
def test_the_scan_writes_and_clears_the_remote_parent(tmp_path):
    from test_cflow2_parent_gate import ASK, AskDrv

    d = AskDrv(tmp_path, parent="", src=ASK)
    st = RunStore(d.cwd, d.scope)
    remote = {"session": "boss", "machine": "pcA", "mesh": "m"}
    cflow_clock.RunEventClock._sync_driver_parent(st, st.load_state(), "", remote)
    saved = RunStore(d.cwd, d.scope).load_state()
    assert saved[parent_ref.DRIVER_PARENT_REMOTE] == remote
    assert runtime.driver_parent_of(saved) == ""
    assert runtime.driver_parent_ref(saved) == parent_ref.ParentRef("boss", "pcA", "m")
    # cut (detach, or a local reparent): the key goes and the local edge lands
    cflow_clock.RunEventClock._sync_driver_parent(st, saved, "lead", None)
    saved = RunStore(d.cwd, d.scope).load_state()
    assert parent_ref.DRIVER_PARENT_REMOTE not in saved
    assert runtime.driver_parent_of(saved) == "lead"


# --------------------------------------------------------------------------- #
# the adopt route and the tool
# --------------------------------------------------------------------------- #
class _Req:
    def __init__(self, app):
        self.app = app


class _RouteMgr:
    def __init__(self, names):
        self.names = set(names)

    def get(self, name):
        if name not in self.names:
            raise ManagerError(name)
        return object()


class _RouteMesh:
    def __init__(self, found):
        self.found = found
        self.asked = []

    def remote_adopt_target(self, actor, target, mesh_name=""):
        return self.found

    async def adopt_remote_request(self, mesh, me, member, reason=""):
        self.asked.append((me.session, member.session, reason))
        return {"adopt_request": "r1"}


class _M:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def test_the_adopt_route_relays_a_remote_target_and_leaves_a_local_one():
    from claude_launcher.daemon import api

    mesh = _M(name="m")
    found = (mesh, _M(session="sa", handle="alice"),
             _M(session="sb", handle="bob", machine="pcB"))
    mm = _RouteMesh(found)
    app = {"manager": _RouteMgr({"sa", "w1"}), "mesh": mm}

    async def run(target):
        return await api._adopt_remote_route(_Req(app), "sa", target,
                                             {"reason": "r"})

    resp = asyncio.run(run("sb"))
    assert resp.status == 202
    body = json.loads(resp.text)
    assert body["remote"] is True and body["machine"] == "pcB"
    assert body["adopt_request"] == "r1" and "THAT host" in body["note"]
    assert mm.asked == [("sa", "sb", "r")]
    # a local target never reaches the relay
    assert asyncio.run(run("w1")) is None
    # nothing remote by that name: the local path answers ("no session")
    mm.found = None
    assert asyncio.run(run("ghost")) is None


def test_the_tool_passes_the_mesh_through(home, monkeypatch):
    from claude_launcher import mesh_mcp

    from test_daemon_wedge import _stub_connect

    posted = []

    class Client:
        def post(self, path, body, **kw):
            posted.append((path, body))
            return {"pending": True}

    _stub_connect(monkeypatch, mesh_mcp.daemon_client, Client)
    monkeypatch.setenv("CLAUNCH_SESSION", "sa")
    mesh_mcp.call_tool("adopt", {"session": "sb", "reason": "r", "mesh": "m"})
    assert posted == [("/api/sessions/sb/adopt",
                       {"session": "sa", "reason": "r", "mesh": "m"})]
    tool = next(t for t in mesh_mcp.TOOLS if t["name"] == "adopt")
    assert "ANOTHER host" in tool["description"]
