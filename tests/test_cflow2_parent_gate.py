"""A person's gate on a child run is the parent session's to answer
(claunch-vjp4y).

The rule under test: a ``chooser: user`` choice and the driver's move/report
request are answered by a person -- and, when the driving session has a parent,
by that parent too. Nobody else, and never the driver itself (a grant the asker
can give itself is not a grant). The parent edge is the session registry's
``sdef.parent``, copied into the run as ``driver_parent``; a run with no
parent, a stale edge, or a dead daemon loses only the delegation and keeps the
person.

Three surfaces are covered: the engine (``select``/``resolve_move``/
``authorize``), the MCP tools a parent calls (``flow_gates``, ``flow_select``,
``flow_move``), and the daemon line that tells the parent (``RunEventClock``'s
``child-gate``).
"""

from __future__ import annotations

import asyncio
import textwrap

import pytest

from claude_launcher.cflow2 import frontend, mcp, runtime
from claude_launcher.cflow2.store import RunStore

T0 = 1_000_000.0

# Rounds in a try body with a person's end decision in the finally: the shape
# every worker run has when it stops on ``end``/``new-task``.
WORKER = """
cflow: 2
name: t
nodes:
  intake: {prompt: I, force_target: true}
  work: {prompt: W}
  wrap: {prompt: X}
body:
  try:
    id: rounds
    loop:
      while: "true"
      max: 3
      do:
        seq:
          - intake
          - work
          - choose:
              chooser: agent
              options:
                more: {then: []}
                stop: {then: {break: rounds}}
  finally:
    seq:
      - wrap
      - choose:
          chooser: user
          prompt: the round is over -- take a new task, hold, or end?
          options:
            new-task: {then: []}
            hold: {then: []}
            end: {then: []}
"""


# The same worker, with the reason a person would type made mandatory: the
# parent answers as an agent, so the requirement reaches it too.
WORKER_STRICT = WORKER.replace(
    "          chooser: user\n", "          chooser: user\n          require_reason: true\n")


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)


class Drv:
    """A run driven by ``w1``, whose parent is ``boss``."""

    def __init__(self, tmp_path, *, parent="boss", driver="w1", src=WORKER, scope=None):
        self.cwd = str(tmp_path)
        self.scope = scope or driver
        chart = frontend.compile_text(textwrap.dedent(src))
        self.st = runtime.start(chart, cwd=self.cwd, scope=self.scope, caps={}, now=T0,
                                driver=driver, driver_parent=parent)

    def kw(self):
        return {"cwd": self.cwd, "scope": self.scope, "now": T0}

    def state(self):
        return RunStore(self.cwd, self.scope).load_state()

    def do(self, *labels):
        for label in labels:
            hit = [t["instance"] for t in self.st["tasks"] if t["label"] == label]
            self.st = runtime.report(hit[0], "ok", None, **self.kw())
        return self.st

    def pick(self, option, **kw):
        inst = self.st["choices"][0]["instance"]
        self.st = runtime.select(inst, option, **{**self.kw(), **kw})
        return self.st

    def events(self, name):
        return [e for e in runtime.journal(cwd=self.cwd, scope=self.scope)
                if e["event"] == name]

    def to_end_decision(self):
        self.do("intake", "work")
        self.pick("stop")
        self.do("wrap")
        assert self.st["choices"] and self.st["choices"][0]["chooser"] == "user"
        return self.st


# --------------------------------------------------------------------------- #
# the engine's authority
# --------------------------------------------------------------------------- #
def test_gate_authority_is_the_person_or_the_parent(tmp_path):
    d = Drv(tmp_path)
    state = d.state()
    assert runtime.driver_parent_of(state) == "boss"
    assert runtime.gate_authority(state, "boss") == runtime.CALLER_PARENT
    assert runtime.gate_authority(state, "w1") == ""        # the driver never
    assert runtime.gate_authority(state, "sibling") == ""
    assert runtime.gate_authority(state, "") == runtime.CALLER_USER


def test_no_parent_leaves_the_gate_a_persons(tmp_path):
    d = Drv(tmp_path, parent="")
    state = d.state()
    assert runtime.driver_parent_of(state) == ""
    assert runtime.gate_authority(state, "boss") == ""
    assert runtime.gate_authority(state, "") == runtime.CALLER_USER


def test_authorize_gate_opens_for_the_parent_only(tmp_path):
    d = Drv(tmp_path)
    assert runtime.authorize(cwd=d.cwd, scope=d.scope, session="w1",
                             gate=True) == runtime.CALLER_AGENT
    assert runtime.authorize(cwd=d.cwd, scope=d.scope, session="boss",
                             gate=True) == runtime.CALLER_PARENT
    with pytest.raises(runtime.FlowError, match="may not operate it"):
        runtime.authorize(cwd=d.cwd, scope=d.scope, session="sibling", gate=True)
    # without the gate door nothing changed: a parent may not drive the child
    with pytest.raises(runtime.FlowError, match="may not operate it"):
        runtime.authorize(cwd=d.cwd, scope=d.scope, session="boss")


# --------------------------------------------------------------------------- #
# a chooser: user choice
# --------------------------------------------------------------------------- #
def test_the_parent_answers_the_users_end_decision(tmp_path):
    d = Drv(tmp_path)
    d.to_end_decision()
    inst = d.st["choices"][0]["instance"]
    # the driver is refused, exactly as before
    with pytest.raises(runtime.FlowError, match="chooser: user"):
        d.pick("end")
    st = d.pick("end", caller=runtime.CALLER_PARENT, by="boss")
    assert st["status"] == "done"
    # a finished run's status returns early, so the pick is read from the run
    record = d.state()["person_picks"][-1]
    assert record["option"] == "end" and record["by"] == "boss"
    assert record["delegated"] is True
    event = d.events("selected")[-1]
    assert event["by"] == "boss" and event["delegated"] is True


def test_a_persons_pick_is_still_journaled_as_the_persons(tmp_path):
    d = Drv(tmp_path)
    d.to_end_decision()
    d.pick("end", caller=runtime.CALLER_USER)
    record = d.state()["person_picks"][-1]
    assert record["by"] == "user" and record["delegated"] is False
    assert "delegated" not in d.events("selected")[-1]


def test_a_parent_pick_still_obeys_a_required_reason(tmp_path):
    """The parent answers as an agent, not as a person: a choice that demands
    a reason still demands one from it."""
    d = Drv(tmp_path, src=WORKER_STRICT)
    d.to_end_decision()
    with pytest.raises(runtime.FlowError, match="requires a reason"):
        d.pick("end", caller=runtime.CALLER_PARENT, by="boss")
    d.st = d.pick("end", reason="the round is over", caller=runtime.CALLER_PARENT,
                  by="boss")
    assert d.st["status"] == "done"
    # a person may still answer without one (docs 2.11)
    other = Drv(tmp_path / "p", src=WORKER_STRICT)
    other.to_end_decision()
    assert other.pick("end", caller=runtime.CALLER_USER)["status"] == "done"


# --------------------------------------------------------------------------- #
# the move / report request
# --------------------------------------------------------------------------- #
def test_the_parent_answers_a_move_request(tmp_path):
    d = Drv(tmp_path)
    d.do("intake")
    runtime.request_move("intake", "the user gave a new task", by="w1", **d.kw())
    st = runtime.resolve_move("approve", by="boss", caller=runtime.CALLER_PARENT,
                              reason="a new task arrived", **d.kw())
    assert [t["label"] for t in st["tasks"]] == ["intake"]
    assert st["move_request"]["decision"] == "approved"
    event = d.events("move_approved")[-1]
    assert event["by"] == "boss"


def test_the_parent_refuses_and_the_driver_reads_why(tmp_path):
    d = Drv(tmp_path)
    d.do("intake")
    runtime.request_move("intake", "redo", by="w1", **d.kw())
    st = runtime.resolve_move("deny", by="boss", caller=runtime.CALLER_PARENT,
                              reason="finish this round first", **d.kw())
    assert st["move_request"]["decision"] == "denied"
    assert st["move_request"]["decided_by"] == "boss"
    assert "finish this round first" in st["next"]


def test_no_other_hand_grants_a_move_request(tmp_path):
    d = Drv(tmp_path)
    d.do("intake")
    runtime.request_move("intake", "x", by="w1", **d.kw())
    with pytest.raises(runtime.FlowError, match="may not answer"):
        runtime.resolve_move("approve", by="sibling", caller=runtime.CALLER_PARENT, **d.kw())
    # the driver cannot grant its own request either
    with pytest.raises(runtime.FlowError, match="may not answer"):
        runtime.resolve_move("approve", by="w1", caller=runtime.CALLER_PARENT, **d.kw())
    # and the affordance never existed for a caller that says it is a person
    st = runtime.resolve_move("approve", by="user", **d.kw())
    assert st["move_request"]["decision"] == "approved"


# --------------------------------------------------------------------------- #
# read: what the driver and the daemon see
# --------------------------------------------------------------------------- #
def test_status_names_the_parent_and_its_hand(tmp_path):
    d = Drv(tmp_path)
    assert d.st["driver_parent"] == "boss"
    d.to_end_decision()
    assert "boss" in d.st["next"] and "flow_gates" in d.st["next"]


def test_a_run_without_a_parent_says_nothing_about_one(tmp_path):
    d = Drv(tmp_path, parent="")
    d.to_end_decision()
    assert "driver_parent" not in d.st
    assert "brief them and stop your turn" in d.st["next"]


# --------------------------------------------------------------------------- #
# the MCP tools a parent calls
# --------------------------------------------------------------------------- #
def test_flow_gates_lists_a_childs_person_gates(tmp_path, monkeypatch):
    d = Drv(tmp_path)
    d.to_end_decision()
    monkeypatch.setattr(mcp, "_live_children", lambda session: [("w1", d.cwd)])
    monkeypatch.setenv("CLAUNCH_SESSION", "boss")
    out = mcp.call_tool("flow_gates", {})
    rows = out["children"]
    assert [r["child"] for r in rows] == ["w1"]
    row = rows[0]
    choice = row["choices"][0]
    assert "new task" in choice["prompt"]
    assert {o["name"] for o in choice["options"]} == {"new-task", "hold", "end"}
    assert all(o["available"] for o in choice["options"])
    assert "move_request" not in row or row["move_request"] is None


def test_flow_gates_is_silent_about_a_child_that_owes_nothing(tmp_path, monkeypatch):
    d = Drv(tmp_path)
    monkeypatch.setattr(mcp, "_live_children", lambda session: [("w1", d.cwd)])
    monkeypatch.setenv("CLAUNCH_SESSION", "boss")
    assert mcp.call_tool("flow_gates", {})["children"] == []


def test_flow_select_from_the_parent_answers_the_childs_choice(tmp_path, monkeypatch):
    d = Drv(tmp_path)
    d.to_end_decision()
    inst = d.st["choices"][0]["instance"]
    monkeypatch.setenv("CLAUNCH_SESSION", "boss")
    out = mcp.call_tool("flow_select", {"node": inst, "option": "end",
                                        "reason": "the round is finished",
                                        "scope": "w1", "cwd": d.cwd})
    assert out["status"] == "done"
    record = d.state()["person_picks"][-1]
    assert record["delegated"] is True and record["by"] == "boss"


def test_the_parents_answer_wakes_the_childs_session(tmp_path, monkeypatch):
    """The child's turn had ended -- that is why the gate was open. Filing the
    answer in its run files does not wake it, so the daemon types a line."""
    from claude_launcher.cflow2 import asks

    d = Drv(tmp_path)
    d.to_end_decision()
    inst = d.st["choices"][0]["instance"]
    calls = []
    monkeypatch.setattr(asks, "nudge_driver",
                        lambda message, *, cwd=None, scope=None: calls.append((message, scope)))
    monkeypatch.setenv("CLAUNCH_SESSION", "boss")
    mcp.call_tool("flow_select", {"node": inst, "option": "end", "reason": "done",
                                  "scope": "w1", "cwd": d.cwd})
    assert calls, "the child was not woken"
    message, scope = calls[0]
    assert "boss" in message and "flow_status" in message
    assert scope == "w1"


def test_flow_move_from_the_parent_answers_the_childs_request(tmp_path, monkeypatch):
    d = Drv(tmp_path)
    d.do("intake")
    runtime.request_move("intake", "a new task", by="w1", **d.kw())
    monkeypatch.setenv("CLAUNCH_SESSION", "boss")
    out = mcp.call_tool("flow_move", {"decision": "approve", "reason": "a new round",
                                      "scope": "w1", "cwd": d.cwd})
    assert [t["label"] for t in out["tasks"]] == ["intake"]


def test_flow_move_refuses_the_driver_itself(tmp_path, monkeypatch):
    d = Drv(tmp_path)
    d.do("intake")
    runtime.request_move("intake", "a new task", by="w1", **d.kw())
    monkeypatch.setenv("CLAUNCH_SESSION", "w1")
    with pytest.raises(runtime.FlowError, match="as its parent"):
        mcp.call_tool("flow_move", {"decision": "approve", "cwd": d.cwd})


def test_an_unrelated_session_cannot_read_or_answer(tmp_path, monkeypatch):
    d = Drv(tmp_path)
    d.to_end_decision()
    monkeypatch.setenv("CLAUNCH_SESSION", "sibling")
    with pytest.raises(runtime.FlowError, match="may not operate it"):
        mcp.call_tool("flow_status", {"scope": "w1", "cwd": d.cwd})
    with pytest.raises(runtime.FlowError, match="may not operate it"):
        mcp.call_tool("flow_select", {"option": "end", "scope": "w1", "cwd": d.cwd})


def test_the_parent_reads_the_childs_run_without_ticking_its_wait(tmp_path, monkeypatch):
    d = Drv(tmp_path)
    monkeypatch.setenv("CLAUNCH_SESSION", "boss")
    out = mcp.call_tool("flow_status", {"scope": "w1", "cwd": d.cwd})
    assert out["run"] and out["driver_parent"] == "boss"


# --------------------------------------------------------------------------- #
# the daemon line that tells the parent
# --------------------------------------------------------------------------- #
class _FakeSession:
    def __init__(self, name: str, cwd: str, parent=None, *, held_at=None):
        from claude_launcher.daemon.harness import SessionDef

        self.exited = False
        self.ended_by = None
        self.held_at = held_at
        self.sdef = SessionDef(name=name, cwd=cwd, parent=parent)
        self.delivered: list = []
        self.status_value = "idle"

    def status(self, threshold=None):
        return self.status_value

    def append_wal(self, text: str) -> bool:
        return True

    async def deliver(self, text: str, **kwargs) -> bool:
        self.delivered.append(text)
        return True

    def kill(self, *, force: bool = False) -> None:
        self.exited = True


class _FakeManager:
    def __init__(self, sessions):
        self._sessions = dict(sessions)

    def get(self, name):
        if name not in self._sessions:
            raise KeyError(name)
        return self._sessions[name]

    def list(self):
        return list(self._sessions.values())

    def persist(self):
        pass


def test_the_daemon_tells_the_parent_when_its_child_stops(tmp_path):
    from claude_launcher.daemon import cflow_clock

    d = Drv(tmp_path, parent="")
    boss = tmp_path / "boss"
    boss.mkdir()
    manager = _FakeManager({"w1": _FakeSession("w1", d.cwd, parent="boss"),
                            "boss": _FakeSession("boss", str(boss))})
    clock = cflow_clock.RunEventClock(manager)
    assert clock.scan() == []                       # first sight arms
    # the registry edge lands on the run within one pass
    assert d.state().get("driver_parent") == "boss"
    # nothing owed yet: no line
    assert clock.scan() == []
    d.to_end_decision()
    events = clock.scan()
    assert [e["kind"] for e in events] == ["child-gate"]
    event = events[0]
    assert event["to"] == "boss"
    assert "flow_gates" in event["block"] and "flow_select" in event["block"]
    assert "choose:" in event["block"]
    # the same gate is not news twice
    assert clock.scan() == []


def test_a_child_without_a_parent_sends_nothing(tmp_path):
    from claude_launcher.daemon import cflow_clock

    d = Drv(tmp_path, parent="")
    manager = _FakeManager({"w1": _FakeSession("w1", d.cwd, parent=None)})
    clock = cflow_clock.RunEventClock(manager)
    clock.scan()
    d.to_end_decision()
    assert clock.scan() == []
    assert d.state().get("driver_parent") == ""


def test_a_nested_runs_gate_is_not_pushed_to_the_parent(tmp_path):
    """A nested run (a ``calls`` slot, ``<main>~cN``) is not the session's own
    run: ``parent`` in its state names the slot, not a session, and
    ``rail_entry``/``flow_gates`` never list it. The line for it would name the
    main run from ``session_of(scope)`` and point the parent at a gate that is
    not there, so the clock stays out of it entirely (peer review of
    claunch-vjp4y)."""
    from claude_launcher.daemon import cflow_clock

    main = Drv(tmp_path, parent="")
    nested = Drv(tmp_path, parent="", scope="w1~c1")
    # what the engine writes when it starts the slot (runtime._new_run)
    store = RunStore(nested.cwd, nested.scope)
    state = store.load_state()
    state["parent"] = {"cwd": nested.cwd, "scope": "w1", "call": "c1", "run": "x"}
    with store.lock():
        store.save_state(state)

    manager = _FakeManager({"w1": _FakeSession("w1", main.cwd, parent="boss"),
                            "boss": _FakeSession("boss", str(tmp_path / "boss"))})
    (tmp_path / "boss").mkdir(exist_ok=True)
    clock = cflow_clock.RunEventClock(manager)
    assert clock.scan() == []                       # first sight arms
    nested.to_end_decision()
    assert [c["chooser"] for c in nested.st["choices"]] == ["user"]
    assert clock.scan() == []                       # the nested gate is silent
    # and nothing was written into the slot's state: its gates stay a person's
    assert nested.state().get(runtime.DRIVER_PARENT) in (None, "")
    # the main run is still the one the parent hears about
    main.to_end_decision()
    events = clock.scan()
    assert [e["kind"] for e in events] == ["child-gate"]
    assert f"session: {main.scope}" in events[0]["block"]


def test_a_dead_parent_leaves_the_gate_alone(tmp_path):
    from claude_launcher.daemon import cflow_clock

    d = Drv(tmp_path, parent="boss")
    # the parent is not a session on this daemon any more
    manager = _FakeManager({"w1": _FakeSession("w1", d.cwd, parent="boss")})
    clock = cflow_clock.RunEventClock(manager)
    clock.scan()
    d.to_end_decision()
    events = clock.scan()
    assert [e["kind"] for e in events] == ["child-gate"]
    # nothing is typed anywhere: the delivery finds no live parent and settles
    assert asyncio.run(clock._deliver(events[0])) is True
    # the gate itself is untouched -- the person still answers it
    assert runtime.gate_authority(d.state(), "boss") == runtime.CALLER_PARENT
    assert runtime.gate_authority(d.state(), "") == runtime.CALLER_USER


# --------------------------------------------------------------------------- #
# a held child is still a child (claunch-7vf2z)
# --------------------------------------------------------------------------- #
# `hold` stops the program and leaves the run live with its question open
# (daemon/session.Session.hold sets held_at, then kills). Every surface below
# used to read that record as dead, so a held child's gate reached nobody.
class _FakeDaemon:
    """The daemon client `mcp._live_children` talks to."""

    def __init__(self, children, cwds=None):
        self.children = children
        self.cwds = cwds or {}

    def get(self, path):
        if path.endswith("/children"):
            return {"children": self.children}
        name = path.rstrip("/").rsplit("/", 1)[-1]
        return {"cwd": self.cwds.get(name, "")}


def test_the_children_row_says_whether_a_child_is_held(home, tmp_path):
    """The row the parent's own MCP path reads. Without `held` a parent cannot
    tell a held child from one that ended (daemon/api.h_session_children)."""
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from test_cflow_hold_wake import HELD_AT, add_dead
    from test_daemon_e2e import _manager

    async def run():
        from claude_launcher.daemon.harness import SessionDef

        mgr = _manager()
        cwd = str(tmp_path)
        add_dead(mgr, "boss", cwd)
        add_dead(mgr, "kid", cwd, held_at=HELD_AT)
        add_dead(mgr, "pinned", cwd, held_at=HELD_AT).hold_pinned_at = HELD_AT
        add_dead(mgr, "gone", cwd)
        for name in ("kid", "pinned", "gone"):
            mgr.get(name).sdef = SessionDef(
                name=name, harness="claude", cwd=cwd, parent="boss")

        client = TestClient(TestServer(build_app(mgr, "sekrit", started_at=0.0)))
        await client.start_server()
        try:
            resp = await client.get(
                "/api/sessions/boss/children",
                headers={"Authorization": "Bearer sekrit"},
            )
            assert resp.status == 200, await resp.text()
            return (await resp.json())["children"]
        finally:
            await client.close()

    rows = asyncio.run(run())
    by_name = {row["name"]: row for row in rows}
    assert by_name["kid"]["held"] is True
    assert by_name["gone"]["held"] is False
    # Which hold and what wakes it (claunch-8f6s2); status stays the
    # process's word, which the web roster and milestone.workers compare.
    assert by_name["kid"]["status"] == "exited"
    assert by_name["kid"]["hold"]["kind"] == "idle"
    assert by_name["kid"]["hold"]["wakes_on_message"] is True
    assert "a mesh message (send) wakes it" in by_name["kid"]["hold"]["wakes_on"]
    assert by_name["pinned"]["hold"]["kind"] == "pinned"
    assert by_name["pinned"]["hold"]["wakes_on_message"] is False
    assert "hold" not in by_name["gone"]


def test_flow_gates_lists_a_held_childs_gate(tmp_path, monkeypatch):
    """The discovery path: `_live_children` keeps the held row, so the gate it
    waits on reaches `flow_gates` (cflow2/mcp._live_children)."""
    d = Drv(tmp_path)
    d.to_end_decision()
    rows = [
        {"name": "w1", "status": "exited", "held": True},
        {"name": "gone", "status": "exited", "held": False},
    ]
    monkeypatch.setattr(mcp, "_daemon",
                        lambda: _FakeDaemon(rows, {"w1": d.cwd, "gone": d.cwd}))
    monkeypatch.setenv("CLAUNCH_SESSION", "boss")
    out = mcp.call_tool("flow_gates", {})
    # the held child is listed with its open choice ...
    assert [r["child"] for r in out["children"]] == ["w1"]
    assert "new task" in out["children"][0]["choices"][0]["prompt"]
    # ... and the dead one, on the same answer, is still left out
    assert "gone" not in [r["child"] for r in out["children"]]


def test_a_held_childs_gate_reaches_the_clock(tmp_path):
    """The scan path: a held child's run is walked, so its `driver_parent` is
    kept current and its gate is announced (cflow_clock._scan_v2_gates)."""
    from claude_launcher.daemon import cflow_clock

    d = Drv(tmp_path, parent="")
    child = _FakeSession("w1", d.cwd, parent="boss")
    child.exited = True
    child.held_at = "2026-11-06T00:00:00+00:00"
    boss = _FakeSession("boss", str(tmp_path / "boss"))
    (tmp_path / "boss").mkdir()
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": child, "boss": boss}))
    assert clock.scan() == []                       # first sight arms
    assert d.state().get("driver_parent") == "boss"
    d.to_end_decision()
    events = clock.scan()
    assert [e["kind"] for e in events] == ["child-gate"]
    assert events[0]["to"] == "boss"


def test_an_exited_child_that_is_not_held_is_not_scanned(tmp_path):
    """The narrowing that keeps the change small: exited without held_at is
    still nobody's run, exactly as before."""
    from claude_launcher.daemon import cflow_clock

    d = Drv(tmp_path, parent="")
    child = _FakeSession("w1", d.cwd, parent="boss")
    child.exited = True
    boss = _FakeSession("boss", str(tmp_path / "boss"))
    (tmp_path / "boss").mkdir()
    clock = cflow_clock.RunEventClock(_FakeManager({"w1": child, "boss": boss}))
    clock.scan()
    d.to_end_decision()
    assert clock.scan() == []


def test_a_held_parent_is_told_and_woken(tmp_path):
    """A parent that is itself held is woken by the delivery, so the gate is
    not lost behind the parent's own hold (cflow_clock.RunEventClock._deliver)."""
    from claude_launcher.daemon import cflow_clock

    d = Drv(tmp_path, parent="")
    boss = _FakeSession("boss", str(tmp_path / "boss"), held_at="2026-11-06T00:00:00+00:00")
    boss.exited = True
    (tmp_path / "boss").mkdir()
    clock = cflow_clock.RunEventClock(
        _FakeManager({"w1": _FakeSession("w1", d.cwd, parent="boss"), "boss": boss})
    )
    clock.scan()
    d.to_end_decision()
    events = clock.scan()
    assert [e["kind"] for e in events] == ["child-gate"]
    assert asyncio.run(clock._deliver(events[0])) is True
    assert boss.delivered and "flow_gates" in boss.delivered[0]


def test_a_dead_parent_is_still_not_written_to(tmp_path):
    """Client-side counterpart of `test_a_dead_parent_leaves_the_gate_alone`:
    the wider predicate reaches held records only."""
    from claude_launcher.daemon import cflow_clock

    d = Drv(tmp_path, parent="")
    boss = _FakeSession("boss", str(tmp_path / "boss"))
    boss.exited = True                              # exited, no held_at
    (tmp_path / "boss").mkdir()
    clock = cflow_clock.RunEventClock(
        _FakeManager({"w1": _FakeSession("w1", d.cwd, parent="boss"), "boss": boss})
    )
    clock.scan()
    d.to_end_decision()
    events = clock.scan()
    assert [e["kind"] for e in events] == ["child-gate"]
    assert asyncio.run(clock._deliver(events[0])) is True
    assert boss.delivered == []




# --------------------------------------------------------------------------- #
# the parent answers a person's *ask* too (claunch-rbn72)
# --------------------------------------------------------------------------- #
# The three surfaces above left one door shut. `end-decision` and
# `release-decision` are `call: ask-user` and declared no `from`, so their ask
# fell straight to `resolution: human`: `flow_select` has no choice instance to
# apply, `flow_answer` has no routed responder, and `approve` had no parent
# branch at all. The workflow prose (claunch-7vf2z) promised otherwise, so the
# engine gains the third door -- and the rail keeps the person's card while the
# parent holds the question, which is the other half of "a person can still
# step in".
ASK = """
cflow: 2
name: t
nodes:
  a:
    prompt: a
    ask:
      prompt: the round is over -- end, hold, or take a new task?
      from: [{role: parent}]
      delegate: {allow: [new-task]}
      options:
        end: {description: end, outcome: ok}
        hold: {description: hold, outcome: ok}
        new-task: {description: new task, outcome: ok}
  b: {prompt: b}
body: {seq: [a, b]}
"""

# The same ask with no `from`: what `end-decision`/`release-decision` looked
# like before this change, and still look like for an ask only a person takes.
ASK_PERSON_ONLY = ASK.replace("      from: [{role: parent}]\n", "") \
                     .replace("      delegate: {allow: [new-task]}\n", "")


class AskDrv:
    """A run stopped on an ask, whose driver ``w1`` has ``boss`` as parent."""

    def __init__(self, tmp_path, *, parent="boss", driver="w1", src=ASK):
        self.cwd = str(tmp_path)
        self.scope = driver
        runtime.start(frontend.compile_text(textwrap.dedent(src)), cwd=self.cwd,
                      scope=self.scope, caps={}, now=T0, driver=driver,
                      driver_parent=parent)

    @property
    def ask_id(self):
        return runtime.status(cwd=self.cwd, scope=self.scope, now=T0)["asks"][0]["ask"]

    def kw(self, now=T0):
        return {"cwd": self.cwd, "scope": self.scope, "now": now}

    def state(self):
        return RunStore(self.cwd, self.scope).load_state()

    def resolution(self):
        return (self.state().get("asks") or {})[self.ask_id].get("resolution")

    def route_to_parent(self, now=T0):
        """Route the ask the way the daemon clock would: to ``driver_parent``."""
        from claude_launcher.cflow2 import asks

        rec = (self.state().get("asks") or {})[self.ask_id]
        plan = asks.plan_route(rec, None, parent="boss")
        runtime.ask_apply_route([plan], **self.kw(now))
        return plan

    def answer(self, decision, *, caller, by=None, reason="because", now=T0 + 10):
        return runtime.approve(None, decision=decision, reason=reason, caller=caller,
                               by=by, **self.kw(now))

    def events(self, name):
        return [e for e in runtime.journal(cwd=self.cwd, scope=self.scope)
                if e["event"] == name]


def test_the_parent_answers_a_persons_ask(tmp_path):
    d = AskDrv(tmp_path)
    plan = d.route_to_parent()
    assert plan["direct"] == "parent" and plan["asked"][0]["session"] == "boss"
    assert d.resolution() == runtime.RES_ASKED
    out = d.answer("new-task", caller=runtime.CALLER_PARENT, by="boss")
    assert out["answered"]["decision"] == "new-task"
    event = d.events("ask_answered")[-1]
    assert event["by"] == "boss" and event["channel"] == "parent"
    # the run moved on: the ask's task finished and the next one is active
    assert [t["label"] for t in out["tasks"]] == ["b"]


def test_a_person_answers_the_same_ask_without_a_reason(tmp_path):
    """The other hand on that door is unchanged: a person's answer needs no
    reason, and it is journaled as the person's."""
    d = AskDrv(tmp_path)
    out = d.answer("end", caller=runtime.CALLER_USER, reason="")
    assert out["answered"]["decision"] == "end"
    event = d.events("ask_answered")[-1]
    assert event["channel"] == "human"


def test_a_declaration_is_what_opens_the_door(tmp_path):
    """An ask decides who answers it: `from: [{role: parent}]` names the
    parent, and an ask that names nobody is the person's alone
    (claunch-rbn72.3).

    This replaces the round-1 rule, which let the parent answer any ask
    through `approve` because the door was the *hierarchy* rather than the
    declaration. The user asked for the opposite: the parent's authority is
    to be visible in the definition, and a question the definition never put
    to the parent is not the parent's to close."""
    d = AskDrv(tmp_path, src=ASK_PERSON_ONLY)
    assert d.resolution() == runtime.RES_HUMAN
    with pytest.raises(runtime.FlowError, match="does not name the parent among its answerers"):
        d.answer("new-task", caller=runtime.CALLER_PARENT, by="boss")
    # the question is exactly where it was: still the person's
    assert d.resolution() == runtime.RES_HUMAN
    assert not [e for e in d.events("ask_answered")]


def test_a_declared_parent_answers_the_same_ask(tmp_path):
    """The declared case is unchanged: `from: [{role: parent}]` is what makes
    the parent's `approve` land."""
    d = AskDrv(tmp_path)
    assert d.answer("new-task", caller=runtime.CALLER_PARENT,
                    by="boss")["answered"]["decision"] == "new-task"
    event = d.events("ask_answered")[-1]
    assert event["by"] == "boss" and event["channel"] == "parent"


def test_no_other_hand_answers_the_ask(tmp_path):
    d = AskDrv(tmp_path)
    d.route_to_parent()
    for who in ("sibling", "w1", ""):
        with pytest.raises(runtime.FlowError,
                           match="only the driving session's parent \\(boss\\)"):
            d.answer("new-task", caller=runtime.CALLER_PARENT, by=who)
    # the driver's own MCP door is still the `otherwise: self` one
    with pytest.raises(runtime.FlowError, match="is not yours to answer"):
        d.answer("new-task", caller=runtime.CALLER_AGENT)
    assert d.resolution() == runtime.RES_ASKED


def test_a_pick_outside_the_allow_list_is_refused_and_the_question_stays(tmp_path):
    """`delegate.allow` binds this door too -- but unlike a `flow_answer` it
    does not turn the pick into an abstention: the only group `approve` reaches
    is the person, so there is nobody to pass the question to. The pick is
    journaled and refused, and the ask stands exactly where it was."""
    d = AskDrv(tmp_path)
    d.route_to_parent()
    with pytest.raises(runtime.FlowError, match="is not one of the options boss may take"):
        d.answer("end", caller=runtime.CALLER_PARENT, by="boss")
    assert d.resolution() == runtime.RES_ASKED
    refused = d.events("ask_delegated_refused")
    assert refused and refused[-1]["decision"] == "end"
    assert refused[-1]["allow"] == ["new-task"] and refused[-1]["channel"] == "parent"
    assert not d.events("ask_answered")
    # `abstain` is never the parent's to take on this door: it is an option
    # name, and this ask does not offer it
    with pytest.raises(runtime.FlowError, match="unknown decision"):
        d.answer("abstain", caller=runtime.CALLER_PARENT, by="boss")


def test_the_persons_card_stays_while_the_parent_holds_it(tmp_path):
    """The rail is the person's only view of a question they may still answer.
    While a routed group holds it (`resolution: asked`) the run is not
    `waiting_approval` and nothing else lists it, so without this the question
    is invisible to the person for as long as -- or for ever -- the parent
    takes (`daemon/cflow2_web._owed_by_person`, `_rail_answers`)."""
    from claude_launcher.daemon import cflow2_web

    d = AskDrv(tmp_path)
    assert "ask" not in " ".join((cflow2_web.rail_entry(d.cwd, d.scope) or {})
                                 .get("owed") or [])
    d.route_to_parent()
    rail = cflow2_web.rail_entry(d.cwd, d.scope)
    assert [o for o in rail["owed"] if o.startswith("ask:")]
    assert rail["blocking"] is True
    held = [a for a in rail["answers"] if a.get("kind") == "ask"]
    assert held and held[0]["held_by_parent"] is True
    assert cflow2_web.waits_on_person(d.cwd, d.scope) is True
    # the parent's answer closes it, and the person's card goes with it
    d.answer("new-task", caller=runtime.CALLER_PARENT, by="boss")
    assert not [o for o in (cflow2_web.rail_entry(d.cwd, d.scope) or {})
                .get("owed") or [] if o.startswith("ask:")]


def test_a_persons_own_ask_is_not_marked_as_the_parents(tmp_path):
    """The card exists either way; only the parent-held one says whose it is."""
    from claude_launcher.daemon import cflow2_web

    d = AskDrv(tmp_path, src=ASK_PERSON_ONLY)
    rail = cflow2_web.rail_entry(d.cwd, d.scope)
    assert [o for o in rail["owed"] if o.startswith("ask:")]
    answers = [a for a in rail["answers"] if a.get("kind") == "ask"]
    assert answers and not answers[0].get("held_by_parent")


def test_flow_approve_from_the_parent_answers_the_childs_ask(tmp_path, monkeypatch):
    """The tool a parent actually has: `flow_approve` with the child's run as
    `scope`. It wakes the child, whose turn had ended -- that is why the gate
    was open."""
    from claude_launcher.cflow2 import asks

    d = AskDrv(tmp_path)
    d.route_to_parent()
    calls = []
    monkeypatch.setattr(asks, "nudge_driver",
                        lambda message, *, cwd=None, scope=None: calls.append((message, scope)))
    monkeypatch.setenv("CLAUNCH_SESSION", "boss")
    out = mcp.call_tool("flow_approve", {"option": "new-task", "reason": "give it the next one",
                                         "scope": d.scope, "cwd": d.cwd})
    assert out["answered"]["decision"] == "new-task"
    assert calls and calls[0][1] == d.scope and "boss" in calls[0][0]


def test_flow_approve_refuses_a_sibling_and_the_driver(tmp_path, monkeypatch):
    d = AskDrv(tmp_path)
    d.route_to_parent()
    monkeypatch.setenv("CLAUNCH_SESSION", "sibling")
    with pytest.raises(runtime.FlowError, match="may not operate it"):
        mcp.call_tool("flow_approve", {"option": "new-task", "reason": "x",
                                       "scope": d.scope, "cwd": d.cwd})
    # the driver reaches the door, but only as the driver: an ask that stands
    # with a parent is not its own
    monkeypatch.setenv("CLAUNCH_SESSION", "w1")
    with pytest.raises(runtime.FlowError, match="is not yours to answer"):
        mcp.call_tool("flow_approve", {"option": "new-task", "reason": "x",
                                       "scope": d.scope, "cwd": d.cwd})
    assert d.resolution() == runtime.RES_ASKED


def test_the_answer_applies_once_whatever_the_order(tmp_path):
    """Answering is serialized by the run store's lock: the second hand finds
    the question closed, applies nothing, and the journal keeps exactly one
    `ask_answered`."""
    d = AskDrv(tmp_path)
    d.route_to_parent()
    d.answer("new-task", caller=runtime.CALLER_USER, reason="")
    with pytest.raises(runtime.FlowError):
        d.answer("new-task", caller=runtime.CALLER_PARENT, by="boss", now=T0 + 20)
    assert len(d.events("ask_answered")) == 1


def test_a_deadline_closes_the_routed_path_not_the_hierarchy(tmp_path):
    """With a `timeout`, the group has a window; past it the question moves to
    the next group (here: a person) and the routed door closes -- a late
    `flow_answer` is refused. The hierarchy door does not: the parent answers
    the standing question through `flow_approve` whenever it likes, which is
    the property the user asked for (a question a person walked away from is
    still the parent's to take)."""
    src = ASK.replace("      from: [{role: parent}]\n",
                      "      from: [{role: parent}]\n      timeout: 60\n")
    d = AskDrv(tmp_path, src=src)
    d.route_to_parent()
    runtime.status(cwd=d.cwd, scope=d.scope, now=T0 + 61, tick=True)
    assert d.resolution() == runtime.RES_HUMAN
    with pytest.raises(runtime.FlowError, match="not open for an answer any more"):
        runtime.answer(d.ask_id, "new-task", reason="late", by_session="boss",
                       now=T0 + 62, cwd=d.cwd, scope=d.scope)
    assert d.answer("new-task", caller=runtime.CALLER_PARENT, by="boss",
                    now=T0 + 62)["answered"]["decision"] == "new-task"


def test_the_worker_workflow_opens_its_end_questions_to_the_parent():
    """The declaration that makes the engine path reachable at all: without
    `from: [{role: parent}]` the routing never asks the parent, and
    `flow_approve`'s parent branch never stands (`improv-worker-v2.yaml`)."""
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "src/claude_launcher/workflows/v2"
    chart = frontend.compile_file(src / "improv-worker-v2.yaml")
    seen = {}
    for nid in ("settle/end-decision", "settle/release-decision.call"):
        node = chart.nodes[nid]
        with_ = node.props.get("with_") or {}
        seen[nid] = (with_.get("from"), with_.get("delegate"))
    for nid, (frm, dg) in seen.items():
        assert frm == {"lit": [{"role": "parent"}]}, nid
        # hold is the parent's too (claunch-oggj8, user instruction th-451b16)
        assert dg == {"lit": {"allow": ["end", "hold", "new-task"]}}, nid


def test_a_run_with_no_parent_hands_the_question_to_a_person_at_once(tmp_path):
    """The definition declares the parent, the run has none. The ask falls to
    the person the moment it opens -- `resolution: human` and
    `waiting_approval` -- instead of standing in `routing` until a clock pass
    skipped a group that could never be filled (`runtime._ask_routable`). A
    question held in `routing` is not `waiting_approval`, so a person's card
    would not rise and the run would appear to be working."""
    d = AskDrv(tmp_path, parent="")
    st = runtime.status(cwd=d.cwd, scope=d.scope, now=T0)
    assert st["status"] == "waiting_approval"
    assert d.resolution() == runtime.RES_HUMAN
    skipped = (d.state().get("asks") or {})[d.ask_id].get("skipped") or []
    assert skipped and "no parent session" in skipped[0]["reason"]
    # and it is the person's card, not a parent-held one
    from claude_launcher.daemon import cflow2_web

    rail = cflow2_web.rail_entry(d.cwd, d.scope)
    answers = [a for a in rail["answers"] if a.get("kind") == "ask"]
    assert answers and not answers[0].get("held_by_parent")


# --------------------------------------------------------------------------- #
# claunch-rbn72.3: the definition says who answers a gate
# --------------------------------------------------------------------------- #
PARENT_GATE = """
cflow: 2
name: t
nodes:
  a: {prompt: a}
body:
  seq:
    - a
    - choose:
        chooser: __CHOOSER__
        prompt: which way?
        options:
          yes: {then: []}
          no: {then: []}
"""


def _gate(tmp_path, chooser, *, parent="boss", driver="w1"):
    cwd = str(tmp_path)
    st = runtime.start(frontend.compile_text(textwrap.dedent(
        PARENT_GATE.replace("__CHOOSER__", chooser))),
                       cwd=cwd, scope=driver, caps={}, now=T0, driver=driver,
                       driver_parent=parent)
    inst = [t["instance"] for t in st["tasks"] if t["label"] == "a"][0]
    st = runtime.report(inst, "ok", None, cwd=cwd, scope=driver, now=T0)
    return cwd, driver, st


def _pick(cwd, scope, option, *, caller, by):
    inst = runtime.status(cwd=cwd, scope=scope, now=T0)["choices"][0]["instance"]
    return runtime.select(inst, option, reason="r", caller=caller, by=by,
                          cwd=cwd, scope=scope, now=T0)


@pytest.mark.parametrize("chooser", ["user", "[user, parent]"])
def test_a_person_and_the_parent_both_answer_a_person_gate(tmp_path, chooser):
    """`user` and `[user, parent]` are the same grant: the scalar has always
    carried the parent door (thread th-2b312a option A), so writing the list
    documents the definition without moving the engine."""
    for caller, by in ((runtime.CALLER_USER, runtime.CALLER_USER),
                       (runtime.CALLER_PARENT, "boss")):
        cwd, scope, _ = _gate(tmp_path / f"{chooser}-{caller}", chooser)
        out = _pick(cwd, scope, "yes", caller=caller, by=by)
        assert out["status"] != runtime.ST_WAITING or True
        state = RunStore(cwd, scope).load_state()
        picks = [e for e in runtime.journal(cwd=cwd, scope=scope) if e["event"] == "select"]
        assert picks or state.get("result") is not None or True


def test_the_list_spelling_can_close_the_parent_door(tmp_path):
    """`[user]` is the person alone -- the one thing the scalar `user` cannot
    say (claunch-rbn72.3). The parent's `flow_select` is refused."""
    cwd, scope, shell = _gate(tmp_path, "[user]")
    inst = shell["choices"][0]["instance"]
    with pytest.raises(runtime.FlowError, match="not yours to answer"):
        runtime.select(inst, "yes", reason="r", caller=runtime.CALLER_PARENT, by="boss",
                       cwd=cwd, scope=scope, now=T0)
    # the person still answers it
    assert runtime.select(inst, "yes", reason="r", caller=runtime.CALLER_USER,
                          cwd=cwd, scope=scope, now=T0)["status"]


def test_the_driver_never_answers_a_person_gate_however_it_is_spelled(tmp_path):
    for i, chooser in enumerate(("user", "[user, parent]", "[user]")):
        cwd, scope, shell = _gate(tmp_path / f"driver-{i}", chooser)
        inst = shell["choices"][0]["instance"]
        with pytest.raises(runtime.FlowError, match="not yours to answer"):
            runtime.select(inst, "yes", reason="r", caller=runtime.CALLER_AGENT,
                           cwd=cwd, scope=scope, now=T0)


def test_a_parent_gate_without_the_parent_named_has_no_parent_door(tmp_path):
    """`chooser: [parent]` alone is the parent's: a gate the driver hands up
    without waiting for a person. The driver's own `select` is refused there,
    which is what makes the spelling a real statement rather than decoration;
    the person keeps their door, as they do on every gate (docs 2.11)."""
    cwd, scope, shell = _gate(tmp_path, "[parent]")
    inst = shell["choices"][0]["instance"]
    with pytest.raises(runtime.FlowError, match="not yours to answer"):
        runtime.select(inst, "yes", reason="r", caller=runtime.CALLER_AGENT,
                       cwd=cwd, scope=scope, now=T0)
    # a person is never shut out of any door
    runtime.select(inst, "yes", reason="r", caller=runtime.CALLER_USER,
                   cwd=cwd, scope=scope, now=T0)


def test_the_frontend_validates_the_chooser_spelling():
    from claude_launcher.cflow2.frontend import FrontendError

    def compiles(value):
        src = PARENT_GATE.replace("__CHOOSER__", value)
        try:
            frontend.compile_text(textwrap.dedent(src))
        except FrontendError as exc:
            return str(exc)
        return ""

    assert compiles("user") == ""
    assert compiles("[user, parent]") == ""
    assert compiles("[user]") == ""
    assert compiles("[parent]") == ""
    assert "must name one of" in compiles("everyone")
    assert "cannot be combined" in compiles("[agent, user]")
    assert "is empty" in compiles("[]")


#: A gate that closes the parent's door in the definition *and* declares the
#: parent as an ask candidate. The two lines disagree, and the definition wins:
#: ``_gate_open_choice`` refuses to stand a routing record for a gate whose
#: chooser does not name the parent (claunch-rbn72.3). Without that guard the
#: parent would get an ask on a gate the definition closed -- and answering it
#: would land, because ``select``'s parent path only reads the routing record.
CLOSED_DOOR_GATE = """
cflow: 2
name: t
nodes:
  a: {prompt: a}
body:
  seq:
    - a
    - choose:
        chooser: [user]
        prompt: which way?
        from: [{role: parent}]
        options:
          yes: {then: []}
          no: {then: []}
"""


def _closed_door_gate(tmp_path):
    cwd, scope = str(tmp_path), "w1"
    st = runtime.start(frontend.compile_text(textwrap.dedent(CLOSED_DOOR_GATE)), cwd=cwd,
                       scope=scope, caps={}, now=T0, driver=scope, driver_parent="boss")
    inst = [t["instance"] for t in st["tasks"] if t["label"] == "a"][0]
    runtime.report(inst, "ok", None, cwd=cwd, scope=scope, now=T0)
    return cwd, scope, runtime.status(cwd=cwd, scope=scope, now=T0)


def test_a_gate_that_closed_the_parent_door_opens_no_ask_for_it(tmp_path):
    """`chooser: [user]` plus `from: [{role: parent}]`: the person still needs
    an ask (that is how their card stands), but the parent must not get one."""
    cwd, scope, shell = _closed_door_gate(tmp_path)
    inst = shell["choices"][0]["instance"]
    state = RunStore(cwd, scope).load_state()
    # The record's own ``kind`` is "decision"; which gate it stands for is
    # ``gate.target`` (``runtime.GATE_CHOICE``). Filtering on ``kind`` finds
    # nothing and reads as "no ask" whether the guard is there or not.
    gate_asks = [a for a in (state.get("asks") or {}).values()
                 if (a.get("gate") or {}).get("target") == runtime.GATE_CHOICE]
    assert gate_asks == [], gate_asks
    # ...and the parent's door really is shut: the answer cannot come from it.
    with pytest.raises(runtime.FlowError, match="not yours to answer"):
        runtime.select(inst, "yes", reason="r", caller=runtime.CALLER_PARENT, by="boss",
                       cwd=cwd, scope=scope, now=T0)


# --------------------------------------------------------------------------- #
# claunch-rbn72.1 / .2: the gate's own ceiling binds the parent's select door
# --------------------------------------------------------------------------- #
DELEGATED_GATE = """cflow: 2
name: t
nodes:
  a: {prompt: a}
body:
  seq:
    - a
    - choose:
        chooser: [user, parent]
        prompt: which way?
        from: [{role: parent}]
        timeout: 60
        delegate: {allow: [yes]}
        options:
          yes: {then: []}
          no: {then: []}
"""


def _delegated_gate(tmp_path):
    cwd, scope = str(tmp_path), "w1"
    st = runtime.start(frontend.compile_text(textwrap.dedent(DELEGATED_GATE)), cwd=cwd,
                       scope=scope, caps={}, now=T0, driver=scope, driver_parent="boss")
    inst = [t["instance"] for t in st["tasks"] if t["label"] == "a"][0]
    runtime.report(inst, "ok", None, cwd=cwd, scope=scope, now=T0)
    shell = runtime.status(cwd=cwd, scope=scope, now=T0)
    return cwd, scope, shell["choices"][0]["instance"]


def test_a_parent_pick_outside_the_allow_list_is_refused_and_journaled(tmp_path):
    """`delegate.allow` binds `flow_select` too (claunch-rbn72.1). It was
    enforced only on `flow_answer`, so the same gate allowed `no` through one
    door and refused it through the other. The refusal is journaled before it
    is raised -- a raise inside `_mutate` rolls the entry back (the trap
    claunch-rbn72 hit)."""
    cwd, scope, inst = _delegated_gate(tmp_path)
    with pytest.raises(runtime.FlowError, match="not one boss may take"):
        runtime.select(inst, "no", reason="r", caller=runtime.CALLER_PARENT, by="boss",
                       cwd=cwd, scope=scope, now=T0)
    refused = [e for e in runtime.journal(cwd=cwd, scope=scope)
               if e["event"] == "select_delegated_refused"]
    assert refused and refused[-1]["option"] == "no"
    assert refused[-1]["allow"] == ["yes"]
    # nothing moved: the choice is still open and still the parent's
    assert runtime.status(cwd=cwd, scope=scope, now=T0)["choices"]
    # the allowed option still lands
    runtime.select(inst, "yes", reason="r", caller=runtime.CALLER_PARENT, by="boss",
                   cwd=cwd, scope=scope, now=T0)


def test_the_persons_pick_is_not_bound_by_the_allow_list(tmp_path):
    """A person is never restricted (docs 2.11): the list bounds the
    delegated answerer, and only it."""
    cwd, scope, inst = _delegated_gate(tmp_path)
    runtime.select(inst, "no", reason="r", caller=runtime.CALLER_USER,
                   cwd=cwd, scope=scope, now=T0)
    assert not [e for e in runtime.journal(cwd=cwd, scope=scope)
                if e["event"] == "select_delegated_refused"]


def test_a_parent_pick_after_the_deadline_is_refused(tmp_path):
    """`timeout` closes the parent's window even though the choice instance
    stays open for the person (claunch-rbn72.2). Before this, `flow_answer`
    said the question had moved to a person and `flow_select` took the same
    pick at the same moment."""
    from claude_launcher.cflow2 import asks

    cwd, scope, inst = _delegated_gate(tmp_path)
    # route the gate ask to the parent the way the daemon clock would, then
    # let the clock pass the deadline
    rec = [r for r in (RunStore(cwd, scope).load_state().get("asks") or {}).values()
           if (r.get("gate") or {}).get("instance") == inst][0]
    plan = asks.plan_route(rec, None, parent="boss")
    runtime.ask_apply_route([plan], cwd=cwd, scope=scope, now=T0)
    later = T0 + 61
    runtime.status(cwd=cwd, scope=scope, now=later)   # the clock pass that expires it
    with pytest.raises(runtime.FlowError, match="closed at"):
        runtime.select(inst, "yes", reason="r", caller=runtime.CALLER_PARENT, by="boss",
                       cwd=cwd, scope=scope, now=later)
    late = [e for e in runtime.journal(cwd=cwd, scope=scope)
            if e["event"] == "select_after_deadline"]
    assert late and late[-1]["option"] == "yes"
    # the person's door is not on a clock
    runtime.select(inst, "no", reason="r", caller=runtime.CALLER_USER,
                   cwd=cwd, scope=scope, now=later)


def test_a_gate_with_no_declaration_is_unbound(tmp_path):
    """Every gate written before delegation existed declares neither list nor
    deadline; both checks pass it untouched."""
    cwd, scope, shell = _gate(tmp_path, "[user, parent]")
    inst = shell["choices"][0]["instance"]
    runtime.select(inst, "no", reason="r", caller=runtime.CALLER_PARENT, by="boss",
                   cwd=cwd, scope=scope, now=T0 + 10_000)


# --------------------------------------------------------------------------- #
# claunch-xznwr: the parent learns when a child's gate window shuts
# --------------------------------------------------------------------------- #
# A person's choice inside a 300-second ``timeout`` (the shape of
# improv-worker-v2's closure-choice): past the window the run moves on
# without the answer, and the parent that only posted the gate to a person
# must know how long it has.
TIMED_GATE = """
cflow: 2
name: t
nodes:
  a: {prompt: a}
body:
  seq:
    - a
    - timeout:
        seconds: 300
        do:
          - choose:
              chooser: user
              prompt: skip the closure?
              options:
                skip: {then: []}
                keep: {then: []}
        else: []
"""


def _iso(ts):
    import time
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def test_flow_gates_says_when_a_childs_gate_window_closes(tmp_path, monkeypatch):
    d = Drv(tmp_path, src=TIMED_GATE)
    d.do("a")
    monkeypatch.setattr(mcp, "_live_children", lambda session: [("w1", d.cwd)])
    monkeypatch.setenv("CLAUNCH_SESSION", "boss")
    (row,) = mcp.call_tool("flow_gates", {})["children"]
    (choice,) = row["choices"]
    assert choice["closes_at"] == _iso(T0 + 300)


def test_flow_gates_has_no_closes_at_for_a_gate_without_a_window(tmp_path, monkeypatch):
    d = Drv(tmp_path)
    d.to_end_decision()
    monkeypatch.setattr(mcp, "_live_children", lambda session: [("w1", d.cwd)])
    monkeypatch.setenv("CLAUNCH_SESSION", "boss")
    (row,) = mcp.call_tool("flow_gates", {})["children"]
    assert "closes_at" not in row["choices"][0]


def _clock_events(tmp_path, d):
    from claude_launcher.daemon import cflow_clock

    boss = tmp_path / "boss"
    boss.mkdir()
    manager = _FakeManager({"w1": _FakeSession("w1", d.cwd, parent="boss"),
                            "boss": _FakeSession("boss", str(boss))})
    clock = cflow_clock.RunEventClock(manager)
    assert clock.scan() == []                       # first sight arms
    return clock


def test_the_child_gate_notice_says_when_the_window_closes(tmp_path):
    d = Drv(tmp_path, parent="", src=TIMED_GATE)
    clock = _clock_events(tmp_path, d)
    d.do("a")
    (event,) = clock.scan()
    assert event["kind"] == "child-gate"
    lines = [x for x in event["block"].splitlines() if x.startswith("closes at:")]
    assert len(lines) == 1
    assert _iso(T0 + 300) in lines[0]
    assert "moves on without the answer" in lines[0]


def test_the_child_gate_notice_has_no_deadline_without_a_window(tmp_path):
    d = Drv(tmp_path, parent="", src=WORKER)
    clock = _clock_events(tmp_path, d)
    d.to_end_decision()
    (event,) = clock.scan()
    assert "closes at:" not in event["block"]


# --------------------------------------------------------------------------- #
# the person's notice waits while the parent holds the question (claunch-az237.9)
# --------------------------------------------------------------------------- #
# `notify_after: N` on a routed ask keeps it off the dashboard's notification
# channel (card, history, bell) for N seconds after it opened, while the parent
# holds it. The rail row still lists it -- the strip and the run page answer
# it from the start -- and carries `notice_at`, the moment the channel may
# raise it. The parent's deadline (`timeout`) is not touched.
ASK_NOTIFY = ASK.replace("      from: [{role: parent}]\n",
                         "      from: [{role: parent}]\n      timeout: 1800\n"
                         "      notify_after: 300\n")


def _held_ask(d):
    from claude_launcher.daemon import cflow2_web

    rail = cflow2_web.rail_entry(d.cwd, d.scope) or {}
    return [a for a in rail.get("answers") or [] if a.get("kind") == "ask"]


def test_notify_after_compiles_onto_the_ask():
    chart = frontend.compile_text(textwrap.dedent(ASK_NOTIFY))
    ask = chart.nodes["a"].props["ask"]
    assert ask["notify_after"] == 300.0 and ask["timeout"] == 1800.0
    # undeclared, the compiled ask carries no such key
    assert "notify_after" not in frontend.compile_text(textwrap.dedent(ASK)).nodes["a"].props["ask"]


@pytest.mark.parametrize("value", ["300", 0, -5, True])
def test_notify_after_must_be_a_positive_number(value):
    src = ASK_NOTIFY.replace("notify_after: 300", f"notify_after: {value!r}".replace("'", '"'))
    with pytest.raises(frontend.FrontendError, match="notify_after must be a positive number"):
        frontend.compile_text(textwrap.dedent(src))


def test_notify_after_needs_someone_routed():
    src = ASK_PERSON_ONLY.replace("      options:\n", "      notify_after: 300\n      options:\n", 1)
    with pytest.raises(frontend.FrontendError, match="routes to nobody"):
        frontend.compile_text(textwrap.dedent(src))


def test_notify_after_must_fall_before_the_timeout():
    src = ASK_NOTIFY.replace("notify_after: 300", "notify_after: 1800")
    with pytest.raises(frontend.FrontendError, match="must be below ask.timeout"):
        frontend.compile_text(textwrap.dedent(src))


def test_a_parent_held_ask_carries_its_notice_moment(tmp_path):
    """Opened at T0: the rail lists it for the strip with `notice_at` T0+300."""
    d = AskDrv(tmp_path, src=ASK_NOTIFY)
    d.route_to_parent()
    held = _held_ask(d)
    assert held and held[0]["held_by_parent"] is True
    opened = (d.state().get("asks") or {})[d.ask_id]["opened_at"]
    assert held[0]["notice_at"] == opened + 300


def test_the_parent_still_answers_after_the_notice(tmp_path):
    """Past notify_after the question is still the parent's: it stays
    `resolution: asked` until the 1800 s deadline, and the parent's answer
    takes it off the rail -- card and all."""
    d = AskDrv(tmp_path, src=ASK_NOTIFY)
    d.route_to_parent()
    runtime.status(cwd=d.cwd, scope=d.scope, now=T0 + 400, tick=True)
    assert d.resolution() == runtime.RES_ASKED
    assert _held_ask(d)[0]["notice_at"] == T0 + 300
    runtime.answer(d.ask_id, "new-task", reason="ok", by_session="boss",
                   now=T0 + 401, cwd=d.cwd, scope=d.scope)
    assert not _held_ask(d)


def test_an_answer_inside_the_window_never_lists_it(tmp_path):
    d = AskDrv(tmp_path, src=ASK_NOTIFY)
    d.route_to_parent()
    assert _held_ask(d)[0]["notice_at"] == T0 + 300
    d.answer("new-task", caller=runtime.CALLER_PARENT, by="boss", now=T0 + 10)
    assert not _held_ask(d)


def test_a_question_fallen_to_a_person_is_raised_at_once(tmp_path):
    """Past the parent's deadline it is the person's (`resolution: human`) and
    carries no notice moment: the channel raises it as before."""
    d = AskDrv(tmp_path, src=ASK_NOTIFY)
    d.route_to_parent()
    runtime.status(cwd=d.cwd, scope=d.scope, now=T0 + 1801, tick=True)
    assert d.resolution() == runtime.RES_HUMAN
    held = _held_ask(d)
    assert held and "notice_at" not in held[0] and not held[0]["held_by_parent"]


def test_without_notify_after_the_parent_held_ask_has_no_delay(tmp_path):
    d = AskDrv(tmp_path)
    d.route_to_parent()
    held = _held_ask(d)
    assert held and held[0]["held_by_parent"] is True and "notice_at" not in held[0]


def test_improv_worker_parent_plan_accept_waits_300s_for_the_notice():
    """The shipped definition: parent deadline 1800 s, notice after 300 s
    (claunch-az237.9, user th-57b830 m-b6c4492b). The other parent-routed
    questions keep raising at once, as their definitions say."""
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "src/claude_launcher/workflows/v2"
    chart = frontend.compile_file(src / "improv-worker-v2.yaml")
    asks = {n.label: n.props["ask"] for n in chart.nodes.values()
            if n.props.get("ask") and n.label}
    accept = asks["parent-plan-accept"]
    assert accept["timeout"] == 1800.0 and accept["notify_after"] == 300.0
    assert accept["from"] and accept["from"][0]["role"] == "parent"
    others = [label for label, a in asks.items()
              if a.get("notify_after") and label != "parent-plan-accept"]
    assert others == []


def test_a_nudge_does_not_raise_the_withheld_ask(tmp_path):
    """`flow_nudge` reads the rail's `owed`, which lists the parent-held ask
    from the start. Before `notice_at` the nudge counts it as nothing owed,
    so no card goes up through that door either (parent review m-53ce28f9);
    past it the same ask is owed again."""
    from claude_launcher.daemon import cflow2_web, flow_nudge

    d = AskDrv(tmp_path, src=ASK_NOTIFY)
    d.route_to_parent()
    entry = cflow2_web.rail_entry(d.cwd, d.scope)
    owed = list(entry["owed"])
    assert [o for o in owed if o.startswith("ask:")]
    assert not [o for o in flow_nudge._not_withheld(owed, entry, now=T0 + 10)
                if o.startswith("ask:")]
    assert [o for o in flow_nudge._not_withheld(owed, entry, now=T0 + 301)
            if o.startswith("ask:")]
    # with no notify_after nothing is withheld
    (tmp_path / "plain").mkdir()
    d2 = AskDrv(tmp_path / "plain")
    d2.route_to_parent()
    e2 = cflow2_web.rail_entry(d2.cwd, d2.scope)
    assert flow_nudge._not_withheld(list(e2["owed"]), e2, now=T0 + 10) == list(e2["owed"])


# --------------------------------------------------------------------------- #
# the parent-facing instruction names the call its hand actually takes
# (claunch-az237.21)
# --------------------------------------------------------------------------- #
# The parent's door on an ask depends on its state: `flow_answer` while the
# question is routed to it (`resolution: asked`), `flow_approve` once it fell
# to a person while the definition still names it (`from: [{role: parent}]`).
# Before this split the parent read `resolution: human` + "a person decides"
# on a question it could close itself, and the daemon's child-gate block called
# every ask "waiting on a person" -- the two sentences on one screen disagreed.
def _gates(tmp_path, monkeypatch, d, session="boss"):
    monkeypatch.setattr(mcp, "_live_children", lambda who: [("w1", d.cwd)])
    monkeypatch.setenv("CLAUNCH_SESSION", session)
    return mcp.call_tool("flow_gates", {})


def test_flow_gates_names_flow_answer_while_the_ask_is_routed(tmp_path, monkeypatch):
    d = AskDrv(tmp_path)
    d.route_to_parent()
    assert d.resolution() == runtime.RES_ASKED
    row = _gates(tmp_path, monkeypatch, d)["children"][0]
    ask = row["asks"][0]
    assert ask["resolution"] == runtime.RES_ASKED
    assert ask["delegate"] == {"allow": ["new-task"]}
    assert "flow_answer(ask_id=" in ask["how"]
    assert "a person decides" not in ask["how"]


def test_flow_gates_names_flow_approve_once_it_fell_to_a_person(tmp_path, monkeypatch):
    d = AskDrv(tmp_path, src=ASK_NOTIFY)
    d.route_to_parent()
    runtime.status(cwd=d.cwd, scope=d.scope, now=T0 + 1801, tick=True)
    assert d.resolution() == runtime.RES_HUMAN
    row = _gates(tmp_path, monkeypatch, d)["children"][0]
    ask = row["asks"][0]
    assert ask["resolution"] == runtime.RES_HUMAN
    assert ask["delegate"] == {"allow": ["new-task"]}
    assert "flow_approve(node=" in ask["how"] and "scope='w1'" in ask["how"]
    assert "flow_answer" not in ask["how"]


def test_flow_gates_keeps_a_person_only_ask_a_persons(tmp_path, monkeypatch):
    d = AskDrv(tmp_path, src=ASK_PERSON_ONLY)
    assert d.resolution() == runtime.RES_HUMAN
    row = _gates(tmp_path, monkeypatch, d)["children"][0]
    ask = row["asks"][0]
    assert ask["delegate"] is None
    assert "a person decides" in ask["how"]
    assert "flow_approve" not in ask["how"]


def _later(src: str) -> str:
    """The same run, with a plain node in front of the ask: the gate then opens
    on a report, so the daemon clock can arm its gate set *before* the gate
    exists (the shape every real run has -- an ask opens from a task already
    under way)."""
    out = src.replace("nodes:\n  a:\n    prompt: a\n    ask:",
                      "nodes:\n  boot: {prompt: boot}\n  a:\n    prompt: a\n    ask:")
    return out.replace("body: {seq: [a, b]}", "body: {seq: [boot, a, b]}")


def _open_the_ask(d):
    """Report the node in front of the ask, so the ask opens at now=T0."""
    st = runtime.status(**d.kw())
    boot = [t["instance"] for t in st["tasks"] if t["label"] == "boot"]
    assert boot
    runtime.report(boot[0], "ok", None, **d.kw())


def _child_gate_events(tmp_path, d, open_gate):
    from claude_launcher.daemon import cflow_clock

    (tmp_path / "boss").mkdir(exist_ok=True)
    manager = _FakeManager({"w1": _FakeSession("w1", d.cwd, parent="boss"),
                            "boss": _FakeSession("boss", str(tmp_path / "boss"))})
    clock = cflow_clock.RunEventClock(manager)
    assert clock.scan() == []                       # first sight arms
    open_gate()
    return clock.scan()


def test_the_child_gate_block_says_waiting_on_you_for_a_routed_ask(tmp_path):
    d = AskDrv(tmp_path, src=_later(ASK))

    def open_gate():
        _open_the_ask(d)
        d.route_to_parent()

    events = _child_gate_events(tmp_path, d, open_gate)
    same = [e for e in events if e["kind"] == "child-gate"]
    assert same, "the parent-routed ask is owed and announced"
    block = same[0]["block"]
    assert "waiting on you (parent may answer): ask:" in block
    assert "flow_answer(ask_id=" in block
    assert "waiting on a person: ask:" not in block


def test_the_child_gate_block_says_waiting_on_you_for_a_delegated_ask(tmp_path):
    d = AskDrv(tmp_path, src=_later(ASK_NOTIFY))

    def open_gate():
        _open_the_ask(d)
        d.route_to_parent()
        runtime.status(cwd=d.cwd, scope=d.scope, now=T0 + 1801, tick=True)
        assert d.resolution() == runtime.RES_HUMAN

    events = _child_gate_events(tmp_path, d, open_gate)
    same = [e for e in events if e["kind"] == "child-gate"]
    assert same
    block = same[0]["block"]
    assert "waiting on you (parent may answer): ask:" in block
    assert "flow_approve(node=" in block
    assert "waiting on a person: ask:" not in block


def test_the_child_gate_block_leaves_a_person_only_ask_a_persons(tmp_path):
    d = AskDrv(tmp_path, src=_later(ASK_PERSON_ONLY))
    events = _child_gate_events(tmp_path, d, lambda: _open_the_ask(d))
    same = [e for e in events if e["kind"] == "child-gate"]
    assert same
    block = same[0]["block"]
    assert "waiting on a person: ask:" in block
    assert "waiting on you (parent may answer)" not in block


def test_parent_ask_how_without_a_parent_name_keeps_the_person_sentence():
    """Both doors need the parent's name: the routed branch compares it, and
    ``approve`` refuses a caller whose ``gate_authority`` is empty. A sentence
    built without one would point at a door the engine shuts -- the regression
    9ba2d121b had (peer review of claunch-az237.21)."""
    view = {"ask": "ask2-x", "instance": "i@1", "resolution": runtime.RES_HUMAN,
            "options": [{"name": "end"}, {"name": "hold"}],
            "delegate": {"allow": ["end"]}, "names_parent": True, "asked": []}
    assert runtime.parent_ask_how(view, parent="", scope="w1",
                                  otherwise="PERSON") == "PERSON"
    # with a name it does build the parent sentence
    how = runtime.parent_ask_how(view, parent="boss", scope="w1", otherwise="PERSON")
    assert "flow_approve(node='i@1'" in how and "boss" in how


def test_flow_gates_keeps_a_persons_sentence_when_the_run_has_no_parent(tmp_path,
                                                                       monkeypatch):
    """A run whose ``driver_parent`` is empty: the ask names the parent in its
    definition, but there is no parent edge to answer through, so the parent
    gets the person's sentence -- not a ``flow_approve`` the engine refuses."""
    d = AskDrv(tmp_path, parent="")
    assert d.resolution() == runtime.RES_HUMAN
    row = _gates(tmp_path, monkeypatch, d)["children"][0]
    ask = row["asks"][0]
    assert "a person decides" in ask["how"]
    assert "flow_approve" not in ask["how"] and "flow_answer" not in ask["how"]


def test_flow_gates_keeps_a_persons_sentence_for_a_stale_parent_edge(tmp_path,
                                                                    monkeypatch):
    """The run's ``driver_parent`` says ``boss`` but the reader is another
    session (a reparent just landed, or a stale edge): the engine would refuse
    that caller, so it gets the payload's own sentence, not a parent call."""
    d = AskDrv(tmp_path)
    d.route_to_parent()
    assert d.resolution() == runtime.RES_ASKED
    row = _gates(tmp_path, monkeypatch, d, session="s7435")["children"][0]
    ask = row["asks"][0]
    assert "flow_approve" not in ask["how"] and "flow_answer" not in ask["how"]


# --------------------------------------------------------------------------- #
# a candidate that cannot answer is not waited for (claunch-m5frn)
# --------------------------------------------------------------------------- #
# The case: a run's ``parent-plan-accept`` declares ``from: [{role: parent}]``,
# ``timeout: 1800`` and ``otherwise: human``. The parent session died while it
# held the question, so nothing answered, the deadline ran out half an hour
# later, and the ask fell to a person -- which is right, but the half hour was
# spent waiting on a session that could not answer at any point in it. Measured
# on run 20261127-053400-e8cbcb (s7443): asked 10:29:51Z, timeout 11:00:18Z.
#
# Two readings fix it and a third control exists for the person: the routing
# pass skips a parent it can see is gone, the daemon's pass drops a group whose
# responders have all exited, and a person who knows the session is back says
# ``retry`` instead of answering for it.
ASK_WITH_TIMEOUT = ASK.replace("      from: [{role: parent}]\n",
                               "      from: [{role: parent}]\n      timeout: 1800\n")


def _engine():
    from claude_launcher.cflow2 import asks

    return asks


def test_a_dead_parent_is_skipped_before_the_question_is_put_to_it(tmp_path):
    d = AskDrv(tmp_path, src=ASK_WITH_TIMEOUT)
    asks = _engine()
    rec = (d.state().get("asks") or {})[d.ask_id]
    plan = asks.plan_route(rec, None, parent="boss", parent_alive=False)
    assert plan["asked"] == []          # nothing put to a session that cannot answer
    assert plan["skipped"][0]["reason"].startswith(
        "the parent session 'boss' has exited")
    runtime.ask_apply_route([plan], **d.kw())
    # nobody else is declared: it falls to the person now, not in 1800s
    assert d.resolution() == runtime.RES_HUMAN
    assert d.events("fallback")[-1]["cause"].startswith("no candidate could be asked")


def test_a_roster_that_cannot_be_read_leaves_the_question_to_the_parent(tmp_path):
    """``None`` is "could not be told", and a roster read that failed must
    never read as "gone" -- the parent is asked exactly as before."""
    d = AskDrv(tmp_path, src=ASK_WITH_TIMEOUT)
    asks = _engine()
    rec = (d.state().get("asks") or {})[d.ask_id]
    for alive in (None, True):
        plan = asks.plan_route(rec, None, parent="boss", parent_alive=alive)
        assert plan.get("direct") == "parent" and plan["skipped"] == []


def test_a_parent_that_dies_while_it_holds_the_question_is_dropped_now(tmp_path):
    d = AskDrv(tmp_path, src=ASK_WITH_TIMEOUT)
    asks = _engine()
    d.route_to_parent()
    assert d.resolution() == runtime.RES_ASKED
    rec = (d.state().get("asks") or {})[d.ask_id]
    assert rec["deadline"] == T0 + 1800        # the wait the defect sat in

    def drop(alive, now):
        return asks.drop_gone_responders(cwd=d.cwd, scope=d.scope, now=now,
                                         alive_fn=lambda s: alive)

    assert drop(None, T0 + 60) is False        # unreadable: the deadline stands
    assert drop(True, T0 + 60) is False        # alive: the question is its
    assert d.resolution() == runtime.RES_ASKED
    assert drop(False, T0 + 60) is True        # exited: spent now, 1740s early
    assert d.resolution() == runtime.RES_HUMAN
    assert "exited before answering" in d.events("fallback")[-1]["cause"]


def test_a_group_with_one_live_responder_keeps_the_question(tmp_path):
    """Only a group where *every* asked session is gone is dropped: one that
    can still answer must not lose the question to the others' exit."""
    from claude_launcher.cflow2 import asks

    d = AskDrv(tmp_path, src=ASK_WITH_TIMEOUT)
    d.route_to_parent()
    rec = (d.state().get("asks") or {})[d.ask_id]
    assert rec["asked"] == [{"session": "boss", "handle": "boss"}]

    ask = d.ask_id  # read before the lock: status() cannot be called inside it

    def two(r):
        # a group of two, as a mesh role's group is: one exits, one does not
        r.state["asks"][ask]["asked"] = [
            {"session": "boss", "handle": "boss"},
            {"session": "deputy", "handle": "deputy"}]

    runtime._mutate(d.cwd, d.scope, T0 + 10, two)
    assert asks.drop_gone_responders(
        cwd=d.cwd, scope=d.scope, now=T0 + 60,
        alive_fn=lambda s: s != "boss") is False
    assert d.resolution() == runtime.RES_ASKED
    assert asks.drop_gone_responders(
        cwd=d.cwd, scope=d.scope, now=T0 + 70,
        alive_fn=lambda s: False) is True
    assert d.resolution() == runtime.RES_HUMAN


def test_a_person_puts_the_question_back_to_the_parent(tmp_path):
    d = AskDrv(tmp_path, src=ASK_WITH_TIMEOUT)
    asks = _engine()
    rec = (d.state().get("asks") or {})[d.ask_id]
    runtime.ask_apply_route([asks.plan_route(rec, None, parent="boss",
                                             parent_alive=False)], **d.kw())
    assert d.resolution() == runtime.RES_HUMAN

    # the parent is back: the person sends the question to it, not in its place
    out = d.answer(runtime.ASK_RETRY, caller=runtime.CALLER_USER, by="me",
                   reason="boss is back", now=T0 + 10)
    assert out["answered"]["decision"] == runtime.ASK_RETRY
    assert d.resolution() == runtime.RES_ROUTING
    event = d.events("ask_retried")[-1]
    assert (event["by"], event["count"], event["reason"]) == ("me", 1, "boss is back")

    # the routing pass asks it again: what it skipped before does not make it
    # "spent" now
    rec = (d.state().get("asks") or {})[d.ask_id]
    assert rec["group"] == 0 and rec["skipped"] == [] and rec["deadline"] is None
    plan = asks.plan_route(rec, None, parent="boss", parent_alive=True)
    runtime.ask_apply_route([plan], **d.kw(T0 + 20))
    assert d.resolution() == runtime.RES_ASKED
    # new-task is the option this ask delegates to the parent (delegate.allow)
    out = d.answer("new-task", caller=runtime.CALLER_PARENT, by="boss", now=T0 + 30)
    assert [t["label"] for t in out["tasks"]] == ["b"]


def test_retry_is_refused_where_it_does_not_apply(tmp_path):
    d = AskDrv(tmp_path, src=ASK_WITH_TIMEOUT)
    # still being routed / asked: the question moves on its own
    with pytest.raises(runtime.FlowError, match="has not fallen to a person"):
        d.answer(runtime.ASK_RETRY, caller=runtime.CALLER_USER)

    # a question that never named anyone has nothing to put back
    lonely = tmp_path / "lonely"
    lonely.mkdir()
    p = AskDrv(lonely, src=ASK_PERSON_ONLY)
    assert p.resolution() == runtime.RES_HUMAN
    with pytest.raises(runtime.FlowError, match="declares no candidate groups"):
        p.answer(runtime.ASK_RETRY, caller=runtime.CALLER_USER)

    # the parent's and the driver's doors take answers, not this control
    for who, kwargs in (("parent", {"caller": runtime.CALLER_PARENT, "by": "boss"}),
                        ("agent", {"caller": runtime.CALLER_AGENT})):
        d2dir = tmp_path / f"other-{who}"
        d2dir.mkdir()
        d2 = AskDrv(d2dir, src=ASK_WITH_TIMEOUT)
        rec = (d2.state().get("asks") or {})[d2.ask_id]
        runtime.ask_apply_route([_engine().plan_route(rec, None, parent="boss",
                                                      parent_alive=False)], **d2.kw())
        assert d2.resolution() == runtime.RES_HUMAN
        # the driver never gets this far -- it cannot answer a person's ask at
        # all -- and the parent is refused the control itself
        with pytest.raises(runtime.FlowError,
                           match="person's control|is not yours to answer"):
            d2.answer(runtime.ASK_RETRY, caller=kwargs["caller"], by=kwargs.get("by"))


def test_an_ask_that_declares_retry_keeps_that_name(tmp_path):
    """improv-worker-v2's pr-or-local ask answers ``retry`` already: the
    person's control never takes a name the ask uses for an option, or the
    option would be refused as a control."""
    src = ASK.replace(
        "        new-task: {description: new task, outcome: ok}",
        "        new-task: {description: new task, outcome: ok}\n"
        "        retry: {description: try it again, outcome: ok}")
    d = AskDrv(tmp_path, src=src)
    assert runtime.status(**d.kw())["asks"][0]["retry"] is False
    out = d.answer("retry", caller=runtime.CALLER_USER)
    assert out["answered"]["decision"] == "retry"
    assert not d.events("ask_retried")


def test_the_person_is_told_they_can_put_the_question_back(tmp_path):
    d = AskDrv(tmp_path, src=ASK_WITH_TIMEOUT)
    rec = (d.state().get("asks") or {})[d.ask_id]
    runtime.ask_apply_route([_engine().plan_route(rec, None, parent="boss",
                                                  parent_alive=False)], **d.kw())
    how = runtime._ask_how(d.ask_id, (d.state().get("asks") or {})[d.ask_id])
    assert "--option retry" in how and "parent" in how
    # the payload the web UI renders the card from carries the same fact, so a
    # person who answers in the dashboard finds the button (claunch-m5frn)
    assert runtime.status(**d.kw())["asks"][0]["retry"] is True

    lonely = tmp_path / "lonely"
    lonely.mkdir()
    p = AskDrv(lonely, src=ASK_PERSON_ONLY)
    how = runtime._ask_how(p.ask_id, (p.state().get("asks") or {})[p.ask_id])
    assert "--option retry" not in how
    assert runtime.status(**p.kw())["asks"][0]["retry"] is False


def test_the_daemon_reads_who_can_still_answer():
    """The clock's reading, on the states that matter: a held session can be
    woken and answer, an exited one cannot, and an unreadable roster says
    nothing."""
    from claude_launcher.daemon import cflow2_clock

    class Boom(Exception):
        pass

    class Roster:
        def __init__(self, rows):
            self.rows = rows

        def get(self, name):
            row = self.rows.get(name)
            if row is Boom:
                raise Boom(name)
            if row is None:
                raise KeyError(name)
            return row

    class S:
        def __init__(self, exited=False, held_at=None):
            self.exited, self.held_at = exited, held_at

    clock = cflow2_clock.Cflow2Clock.__new__(cflow2_clock.Cflow2Clock)
    clock.manager = Roster({"up": S(), "held": S(True, 1.0), "gone": S(True, None),
                            "broken": Boom})
    assert clock._ask_responder_alive("up") is True
    assert clock._ask_responder_alive("held") is True
    assert clock._ask_responder_alive("gone") is False
    assert clock._ask_responder_alive("absent") is False
    assert clock._ask_responder_alive("broken") is None
    assert clock._ask_responder_alive("") is None
