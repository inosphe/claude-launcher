"""A session's run slots outside its own directory (claunch-gwxi6).

A v2 start runs in the session's own process (its MCP server or the CLI), so
the daemon learns of a slot only by scanning the directories its live sessions
stand in. A start from a shell that ``cd``-ed into another checkout leaves a
slot in a directory outside that set: before this, the clock never ticked it
and its person gate reached neither ``/api/gates`` nor a card -- a person who
needed to answer it had to find the directory and run ``claunch cflow2
approve`` by hand.

The fix: the session's runtime announces the slot's directory
(``POST /api/cflow2/slot``), the clock keeps it (and re-reads it from its
heartbeat after a restart), the gate registry closes only the rows of the slot
it compared, and the rail row gathers every slot's answers, each tagged with
the slot a press must post to.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.cflow2 import executors, frontend, runtime
from claude_launcher.daemon import (api as api_mod, cflow2_clock, cflow2_web,
                                    flow_nudge, gate_registry)

PICK = """\
cflow: 2
name: pick
description: a user choice
nodes:
  a: {title: Step A, prompt: do a}
body:
  choose:
    prompt: which way?
    chooser: user
    options:
      left: {then: a}
      right: {then: a}
"""


class FakeSession:
    def __init__(self, name, cwd):
        self.sdef = SimpleNamespace(name=name, cwd=cwd)
        self.exited = False
        self.held_at = None
        self.paused_at = None


class FakeManager:
    def __init__(self, *sessions):
        self.sessions = {s.sdef.name: s for s in sessions}

    def list(self):
        return list(self.sessions.values())

    def get(self, name):
        if name not in self.sessions:
            raise KeyError(name)
        return self.sessions[name]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(cflow2_web, "_RAIL", {})
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    gate_registry.install(None)
    yield
    gate_registry.install(None)


@pytest.fixture
def reg(tmp_path):
    r = gate_registry.GateRegistry(tmp_path / "gates.db")
    gate_registry.install(r)
    return r


def _start(cwd, scope="s1"):
    chart = frontend.compile_text(PICK)
    return runtime.start(chart, cwd=str(cwd), scope=scope, caps={})


def _clock(manager) -> cflow2_clock.Cflow2Clock:
    return cflow2_clock.Cflow2Clock(manager, poll=5)


# -- the clock scans a slot outside the session's own directory ------------- #


def test_a_gate_in_another_checkout_is_recorded(tmp_path, reg):
    """The slot in ``b`` belongs to a session whose own directory is ``a``:
    ``remember_cwd(b)`` makes the clock scan it, and its person gate reaches
    the registry (which ``/api/gates`` serves)."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _start(b)
    clock = _clock(FakeManager(FakeSession("s1", str(a))))

    assert clock.remember_cwd(str(b)) is True
    clock.sync_gates()

    rows = reg.open_gates()
    assert len(rows) == 1
    row = list(rows.values())[0]
    assert (row["session"], row["cwd"], row["kind"]) == ("s1", str(b), "choose")


def test_a_remembered_directory_with_no_slot_is_not_kept(tmp_path, reg):
    a = tmp_path / "a"
    a.mkdir()
    empty = tmp_path / "empty"
    empty.mkdir()
    clock = _clock(FakeManager(FakeSession("s1", str(a))))

    assert clock.remember_cwd(str(empty)) is False
    assert str(empty) not in clock.cwds()


def test_two_slots_of_one_session_do_not_close_each_other(tmp_path, reg):
    """Two runs of one session, in different directories, both waiting on a
    person: each comparison closes only its own slot's rows, so a pass over
    ``a`` after ``b`` leaves both gates open."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _start(a)
    _start(b)
    clock = _clock(FakeManager(FakeSession("s1", str(a))))
    clock.remember_cwd(str(b))

    clock.sync_gates()
    assert sorted(r["cwd"] for r in reg.open_gates().values()) == [str(a), str(b)]

    # The pass reads the session-directory slot first and then the outer one;
    # a registry that closes a session's rows wholesale would close ``a``'s
    # here and ``b``'s on the next pass.
    clock.sync_gates()
    clock.sync_gates()
    rows = reg.rows(state="all")
    assert [r["closed_at"] for r in rows] == [None, None]


def test_the_query_that_closes_a_slot_leaves_the_others_rows_alone(tmp_path, reg):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _start(b)
    clock = _clock(FakeManager(FakeSession("s1", str(a))))
    clock.remember_cwd(str(b))
    clock.sync_gates()
    assert len(reg.open_gates()) == 1

    # The run in ``b`` is answered: the next comparison of that slot closes
    # its row and says so.
    runtime.select(None, "left", cwd=str(b), scope="s1", caller=runtime.CALLER_USER)
    clock.sync_gates()
    closed = reg.rows(state="closed")
    assert len(closed) == 1
    assert closed[0]["close_reason"] == gate_registry.CLOSE_RESOLVED


def test_a_directory_is_taken_only_for_a_slot_this_daemon_drives(tmp_path, reg):
    """The announcement names a directory, and the daemon decides: a slot
    whose scope names another daemon, or whose driver session is not known
    here, adds no scan work (``owns``)."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _start(b, scope="someone-else")  # a slot of a session this daemon has none of
    clock = _clock(FakeManager(FakeSession("s1", str(a))))

    assert clock.remember_cwd(str(b)) is False
    assert str(b) not in clock.cwds()


# -- a restart keeps the directory ----------------------------------------- #


def test_the_previous_clock_heartbeat_seeds_the_next_one(tmp_path, reg):
    """A daemon restart loses the in-memory set; the heartbeat the previous
    clock wrote names the directories it scanned, and one that still holds a
    live slot is taken up again."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _start(b)
    executors.write_heartbeat([str(a), str(b)], 5)

    clock = _clock(FakeManager(FakeSession("s1", str(a))))
    clock._seed_extra_cwds()

    assert str(b) in clock.cwds()


def test_a_stale_heartbeat_is_not_taken_up(tmp_path, reg):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _start(b)
    path = executors.heartbeat_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "pid": 1, "ts": time.time() - 10 * executors.HEARTBEAT_STALE,
        "poll": 5, "cwds": [str(b)]}), encoding="utf-8")

    clock = _clock(FakeManager(FakeSession("s1", str(a))))
    clock._seed_extra_cwds()

    assert str(b) not in clock.cwds()


# -- the rail row gathers the slots ---------------------------------------- #


def test_the_rail_row_names_both_slots_and_tags_their_answers(tmp_path, reg):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _start(a)
    _start(b)

    rows = cflow2_web.rail_entries([("s1", str(a)), ("s1", str(b))])

    row = rows["s1"]
    # The session's own directory is the row's identity.
    assert row["cwd"] == str(a)
    assert [s["cwd"] for s in row["slots"]] == [str(a), str(b)]
    assert row["gated"] is True
    assert [(x["cwd"], x["kind"]) for x in row["answers"]] == [
        (str(a), "choose"), (str(b), "choose")]


def test_a_press_posts_to_the_slot_its_answer_names(tmp_path, reg):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _start(a)
    _start(b)
    row = cflow2_web.rail_entries([("s1", str(a)), ("s1", str(b))])["s1"]

    gates = flow_nudge.v2_gates(row)

    assert [g["cwd"] for g in gates] == [str(a), str(b)]
    for g in gates:
        for press in g["presses"]:
            assert press["body"]["cwd"] == g["cwd"]


# -- the dashboard endpoint gathers the slots ------------------------------- #


def test_the_rail_endpoint_gathers_the_outer_slot(tmp_path, reg, monkeypatch):
    """``/api/cflow2/rail`` reads the session-directory slot plus the slots
    the clock knows: the dashboard's row then offers the outer run's gate,
    with the press posting to that slot."""
    import asyncio
    from claude_launcher.daemon.manager import SessionManager

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _start(a)
    _start(b)
    sessions = [SimpleNamespace(
        sdef=SimpleNamespace(name="s1", cwd=str(a)),
        exited=False, status=lambda: "idle")]

    class StubClock:
        def slot_pairs(self, names):
            return [("s1", str(b))]

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=True)
        monkeypatch.setattr(mgr, "list", lambda *a, **k: sessions)
        app = api_mod.build_app(mgr, "sekrit", started_at=time.monotonic())
        app["cflow2_clock"] = StubClock()
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.get("/api/cflow2/rail",
                                    headers={"Authorization": "Bearer sekrit"})
            return resp.status, await resp.json()
        finally:
            await client.close()

    status, body = asyncio.run(run())
    assert status == 200
    row = body["rows"]["s1"]
    assert row["cwd"] == str(a)
    assert [(x["cwd"], x["kind"]) for x in row["answers"]] == [
        (str(a), "choose"), (str(b), "choose")]
    assert [s["cwd"] for s in row["slots"]] == [str(a), str(b)]



def test_the_slot_endpoint_asks_the_clock_to_scan_the_directory(tmp_path):
    import asyncio

    seen = []

    class StubClock:
        def remember_cwd(self, cwd):
            seen.append(cwd)
            return True

    app = web.Application()
    app["cflow2_clock"] = StubClock()
    app.router.add_post("/api/cflow2/slot", api_mod.h_cflow2_slot_register)
    target = tmp_path / "checkout"
    target.mkdir()

    async def run():
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post("/api/cflow2/slot", json={
                "cwd": str(target), "scope": "s1"})
            body = await resp.json()
            # A request naming neither half is refused rather than resolving
            # to the daemon's own directory.
            bad = await client.post("/api/cflow2/slot", json={"scope": "s1"})
            return resp.status, body, bad.status
        finally:
            await client.close()

    status, body, bad_status = asyncio.run(run())
    assert status == 200
    assert body["remembered"] is True
    assert seen == [str(target)]
    assert bad_status == 400
