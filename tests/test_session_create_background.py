"""A create answers before its session is arranged (claunch-6qhv4).

``POST /api/sessions`` and ``POST /api/sessions/{name}/children`` answer once
the request is checked and the session staged. The issue link, the mesh join,
the run and the opening are arranged after the answer while the program comes
up, and the opening is typed in once both are done. These tests fix:

* the answer does not wait for the arrangement, and the program is started
  while the arrangement is still running;
* the opening reaches the program, ahead of any delivery that arrived while
  it was being composed;
* a failure after the answer keeps the session as a failed record with its
  reason, undoes what was arranged, and tells the parent agent;
* a request that can be refused is still refused in the answer (400, 409),
  with no session left behind;
* ``wait: true`` answers with the arranged report, as every create did before.
"""

from __future__ import annotations

import asyncio
import re
import logging
import sys
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import lineage, profile, store
from claude_launcher.daemon import api, onboard
from claude_launcher.daemon import session as session_mod
from claude_launcher.daemon import session_opening
from claude_launcher.daemon import beads as beads_mod
from claude_launcher.daemon.api import build_app, settle_creates
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import MemoryRefused, SessionManager
from claude_launcher.daemon.mesh import MeshManager

BEARER = {"Authorization": "Bearer sekrit"}

CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip())\n"
)


#: The releases of the arrangements a scenario holds (``held_arrange``).
_HELD: list = []


def _register_py_harness(image_paste_keys=None):
    body = {"command": [sys.executable, "-u", "-c", CHILD]}
    if image_paste_keys:
        body["image_paste_keys"] = list(image_paste_keys)
    store.update(lambda doc: doc.update({"harnesses": {"py": body}}))
    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")


def _serving(scenario, tmp_path, *, image_paste_keys=None):
    _register_py_harness(image_paste_keys)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=400, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await scenario(client, app, mgr, mm)
        finally:
            # A scenario that failed while it held an arrangement would leave
            # the create waiting for it forever.
            for release in _HELD:
                release.set()
            _HELD.clear()
            await asyncio.wait_for(settle_creates(app), 30)
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def _flat(text: str) -> str:
    """``text`` with every whitespace character taken out."""
    return "".join(text.split())


async def _screen(session, needle: str, timeout: float = 15.0) -> str:
    """The session's whole screen once ``needle`` is on it ('' if never).

    Read flat (:func:`_flat`): line breaks and spaces taken out, of the
    screen and of ``needle`` alike, so look for and count other texts in it
    through :func:`_flat` too. The harness echoes each line while the
    terminal still echoes the paste, so an echo can start mid-row and wrap
    at the screen's width (``echo:opening of x`` / ``21``). Rows are read
    right-trimmed, so a wrap that falls on a space loses that space as well
    (``echo:opening of`` / ``x20`` joins as ``ofx20``, claunch-zpyur); a
    needle split either way would read as never typed in."""
    want = _flat(needle)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        await session.screen_synced()
        text = _flat("".join(session.capture(history=True) + session.capture()))
        if want in text:
            return text
        await asyncio.sleep(0.1)
    return ""


class _Rows:
    """A session whose screen is ``rows``, as :meth:`Session.capture` reads
    them: one right-trimmed string per row."""

    def __init__(self, rows):
        self.rows = rows

    async def screen_synced(self):
        pass

    def capture(self, *, history=False):
        return [] if history else list(self.rows)


@pytest.mark.parametrize("rows", [
    # the echo started mid-row and wrapped on the space after "of": the
    # trimmed row ends "of", the next row starts "x20" (claunch-zpyur)
    ["user to type one.echo:opening of", "x20", "echo:"],
    # ... on the space after "opening"
    ["user to type one.echo:opening", "of x20"],
    # ... inside a word (12669acce)
    ["user to type one.echo:opening of x", "20"],
])
def test_a_needle_wrapped_at_the_screen_width_is_found(rows):
    """claunch-zpyur. A wrap that falls on a space loses it to the row's
    trim; the needle is still on the screen and is found, and counted once."""
    async def run():
        screen = await _screen(_Rows(rows), "echo:opening of x20", timeout=1)
        assert screen, rows
        assert screen.count(_flat("echo:opening of x20")) == 1, screen

    asyncio.run(run())


@pytest.fixture
def held_arrange(monkeypatch):
    """``onboard.arrange`` waits for ``release`` before it does its work, so
    a test can look at a create between its answer and its arrangement."""
    real = onboard.arrange
    entered, release = asyncio.Event, asyncio.Event
    state = {}

    async def held(*args, **kwargs):
        state["entered"].set()
        await state["release"].wait()
        return await real(*args, **kwargs)

    def arm():
        state["entered"], state["release"] = entered(), release()
        _HELD.append(state["release"])
        return state["entered"], state["release"]

    monkeypatch.setattr(onboard, "arrange", held)
    return arm


def _events(mgr, name):
    return mgr.events.rows(mgr.get(name))


def test_the_answer_comes_before_the_arrangement_and_the_program_starts_meanwhile(
        home, tmp_path, held_arrange):
    async def scenario(client, app, mgr, mm):
        entered, release = held_arrange()
        mm.create("team")
        resp = await asyncio.wait_for(client.post("/api/sessions", headers=BEARER, json={
            "name": "x1", "profile": "py", "cwd": str(tmp_path), "beads": False,
            "mesh": "team", "role": "worker", "task": "do the thing",
        }), 10)
        doc = await resp.json()
        assert resp.status == 201, doc
        assert doc["launch"]["state"] == "pending"
        assert doc["name"] == "x1"
        # None of what is arranged after the answer is in it.
        assert "mesh" not in doc and "beads" not in doc
        await asyncio.wait_for(entered.wait(), 10)
        assert "x1" not in mm.get("team").members
        # The program is started while the join waits.
        session = mgr.get("x1")
        for _ in range(100):
            if session.pty is not None:
                break
            await asyncio.sleep(0.05)
        assert session.pty is not None, "the program did not start before the arrangement ended"
        release.set()
        await settle_creates(app)
        assert "x1" in mm.get("team").members
        assert await _screen(session, "echo:do the thing")

    _serving(scenario, tmp_path)


def test_a_delivery_made_while_the_opening_is_composed_follows_it(home, tmp_path, held_arrange):
    async def scenario(client, app, mgr, mm):
        entered, release = held_arrange()
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x2", "profile": "py", "cwd": str(tmp_path), "beads": False,
            "task": "the opening task",
        })
        assert resp.status == 201, await resp.text()
        await asyncio.wait_for(entered.wait(), 10)
        session = mgr.get("x2")
        for _ in range(100):
            if session.pty is not None:
                break
            await asyncio.sleep(0.05)
        early = asyncio.ensure_future(session.deliver("early bird"))
        await asyncio.sleep(1.5)  # the program is up and settled by now
        assert not early.done(), "a delivery went in ahead of the opening"
        release.set()
        await settle_creates(app)
        assert await asyncio.wait_for(early, 30) is True
        screen = await _screen(session, "echo:early bird")
        assert screen, "the held delivery never landed"
        # Read flat: the terminal wraps long lines anywhere, the needles
        # included. The first sight of each text is where the terminal
        # echoed what was typed, in the order it was typed.
        assert (screen.index(_flat("the opening task"))
                < screen.index(_flat("early bird"))), screen

    _serving(scenario, tmp_path)


def test_a_failed_start_keeps_a_failed_record_undoes_the_join_and_tells_the_parent(
        home, tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="claunch.daemon.api")

    async def scenario(client, app, mgr, mm):
        mm.create("team")
        mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
        await mm.join("team", "lead", handle="lead")
        real = mgr.launch_async

        async def failing(session, **kwargs):
            if session.sdef.name == "w1":
                # After the join, so there is a membership to undo.
                await asyncio.sleep(0.5)
                raise RuntimeError("no such program")
            return await real(session, **kwargs)

        monkeypatch.setattr(mgr, "launch_async", failing)
        resp = await client.post("/api/sessions/lead/children", headers=BEARER, json={
            "name": "w1", "mesh": "team", "role": "worker", "task": "work",
        })
        doc = await resp.json()
        assert resp.status == 201, doc
        assert doc["launch"]["state"] == "pending"
        await settle_creates(app)
        child = mgr.get("w1")
        assert child.exited and child.failed_at, "the record was not filed as failed"
        reasons = [e["details"].get("reason", "") for e in _events(mgr, "w1")
                   if e["kind"] == "fail"]
        assert any("no such program" in r for r in reasons), reasons
        assert "w1" not in mm.get("team").members
        # The parent agent is told, in its terminal.
        assert await _screen(mgr.get("lead"), "echo:[claunch spawn] session w1 failed to start")
        assert "half=background-failed" in caplog.text

    _serving(scenario, tmp_path)


def test_an_arrangement_that_raises_files_the_session_as_failed(home, tmp_path, monkeypatch):
    async def scenario(client, app, mgr, mm):
        async def broken(*args, **kwargs):
            raise RuntimeError("the run would not start")

        monkeypatch.setattr(onboard, "arrange", broken)
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x3", "profile": "py", "cwd": str(tmp_path), "beads": False,
            "task": "anything",
        })
        assert resp.status == 201, await resp.text()
        await settle_creates(app)
        session = mgr.get("x3")
        # The program had started beside the arrangement: it is ended, and
        # its ending is a failure with the arrangement's reason.
        for _ in range(100):
            if session.exited:
                break
            await asyncio.sleep(0.05)
            session = mgr.get("x3")
        assert session.exited and session.failed_at
        reasons = [e["details"].get("reason", "") for e in _events(mgr, "x3")
                   if e["kind"] == "fail"]
        assert any("the run would not start" in r for r in reasons), reasons

    _serving(scenario, tmp_path)


def test_an_issue_the_board_does_not_hold_files_the_session_as_failed(home, tmp_path):
    async def scenario(client, app, mgr, mm):
        async def not_on_board(session, **kwargs):
            raise beads_mod.IssueNotOnBoard("claunch-zzz", str(tmp_path))

        app["beads"].ensure_issue = not_on_board
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x4", "profile": "py", "cwd": str(tmp_path), "issue": "claunch-zzz",
        })
        assert resp.status == 201, await resp.text()
        await settle_creates(app)
        for _ in range(100):
            if mgr.get("x4").exited:
                break
            await asyncio.sleep(0.05)
        assert mgr.get("x4").failed_at
        reasons = [e["details"].get("reason", "") for e in _events(mgr, "x4")
                   if e["kind"] == "fail"]
        assert any("not on the board" in r for r in reasons), reasons

    _serving(scenario, tmp_path)


def test_a_request_that_can_be_refused_is_refused_in_the_answer(home, tmp_path):
    async def scenario(client, app, mgr, mm):
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x5", "profile": "py", "cwd": str(tmp_path), "beads": False,
            "mesh": "nosuch-mesh", "task": "t",
        })
        assert resp.status == 400, await resp.text()
        assert "x5" not in [s.sdef.name for s in mgr.list()]
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x5", "profile": "py", "cwd": str(tmp_path),
            "beads": False, "issue_text": "t", "issue": "claunch-1",
        })
        assert resp.status == 400, await resp.text()
        assert "x5" not in [s.sdef.name for s in mgr.list()]

    _serving(scenario, tmp_path)


def test_memory_pressure_is_still_refused_in_the_answer(home, tmp_path, monkeypatch):
    async def scenario(client, app, mgr, mm):
        def refuse(session, restoring, memory_override=False):
            raise MemoryRefused("memory is short")

        monkeypatch.setattr(mgr, "_admit_launch", refuse)
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x6", "profile": "py", "cwd": str(tmp_path), "beads": False,
        })
        assert resp.status == 409, await resp.text()
        assert "memory is short" in (await resp.json())["error"]
        assert "x6" not in [s.sdef.name for s in mgr.list()]

    _serving(scenario, tmp_path)


def test_wait_answers_with_the_arranged_report(home, tmp_path):
    async def scenario(client, app, mgr, mm):
        mm.create("team")
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x7", "profile": "py", "cwd": str(tmp_path), "beads": False,
            "mesh": "team", "role": "worker", "task": "t", "wait": True,
        })
        doc = await resp.json()
        assert resp.status == 201, doc
        assert "launch" not in doc
        assert doc["mesh"]["ok"] is True and doc["mesh"]["handle"] == "x7"
        assert doc["beads"] == {"issue": None, "mode": beads_mod.NONE_WAIT}
        assert "x7" in mm.get("team").members

    _serving(scenario, tmp_path)


def test_a_join_that_did_not_happen_is_reported_after_the_answer(home, tmp_path, monkeypatch):
    real = onboard.arrange

    async def partial(*args, **kwargs):
        arranged, opening = await real(*args, **kwargs)
        arranged["workflow"] = {"ok": False, "error": "no such workflow here"}
        return arranged, opening

    monkeypatch.setattr(onboard, "arrange", partial)

    async def scenario(client, app, mgr, mm):
        mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
        resp = await client.post("/api/sessions/lead/children", headers=BEARER, json={
            "name": "w2", "task": "t",
        })
        assert resp.status == 201, await resp.text()
        await settle_creates(app)
        assert not mgr.get("w2").failed_at
        reported = [e for e in _events(mgr, "w2") if e["kind"] == "fallback"]
        assert reported and "workflow did not start: no such workflow here" in reported[-1]["text"]

    _serving(scenario, tmp_path)


def test_each_half_of_a_create_logs_its_phases(home, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="claunch.daemon.api")

    async def scenario(client, app, mgr, mm):
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x8", "profile": "py", "cwd": str(tmp_path), "beads": False, "task": "t",
        })
        assert resp.status == 201, await resp.text()
        await settle_creates(app)

    _serving(scenario, tmp_path)
    answer = [r.getMessage() for r in caplog.records
              if "session-create profile name=x8 half=answer" in r.getMessage()]
    background = [r.getMessage() for r in caplog.records
                  if "session-create profile name=x8 half=background:" in r.getMessage()]
    assert answer and "check.preflight=" in answer[0] and "stage=" in answer[0], answer
    assert background and "launch.beads=" in background[0] and "launch.process=" in background[0]


def test_the_spawn_gate_answers_an_approval_without_waiting_for_the_arrangement(
        home, tmp_path, held_arrange):
    """An agent's spawn waits for a person; the person's approve then creates
    the child. It answers once the child is staged, not once it is arranged."""
    async def scenario(client, app, mgr, mm):
        entered, release = held_arrange()
        mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
        resp = await client.post(
            "/api/sessions/lead/children",
            headers={**BEARER, "X-Claunch-Actor": "agent:lead"},
            json={"name": "w3", "task": "t"},
        )
        doc = await resp.json()
        assert resp.status == 202, doc
        rid = doc["request"]["id"]
        resp = await asyncio.wait_for(client.post(
            f"/api/spawn-requests/{rid}/approve", headers=BEARER), 10)
        assert resp.status < 300, await resp.text()
        await asyncio.wait_for(entered.wait(), 10)
        assert mgr.get("w3").sdef.parent == "lead"
        release.set()
        await settle_creates(app)
        assert await _screen(mgr.get("w3"), "echo:t")

    _serving(scenario, tmp_path)


def test_a_session_killed_while_it_is_arranged_keeps_no_membership(home, tmp_path, held_arrange):
    """A kill in the seconds after the answer: the arrangement that finishes
    after it is undone, and the ending stays a kill (not a failure)."""
    async def scenario(client, app, mgr, mm):
        entered, release = held_arrange()
        mm.create("team")
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x9", "profile": "py", "cwd": str(tmp_path), "beads": False,
            "mesh": "team", "role": "worker", "task": "t",
        })
        assert resp.status == 201, await resp.text()
        await asyncio.wait_for(entered.wait(), 10)
        session = mgr.get("x9")
        for _ in range(100):
            if session.pty is not None:
                break
            await asyncio.sleep(0.05)
        mgr.kill("x9", force=True)
        for _ in range(100):
            if mgr.get("x9").exited:
                break
            await asyncio.sleep(0.05)
        release.set()
        await settle_creates(app)
        assert mgr.get("x9").exited and not mgr.get("x9").failed_at
        assert "x9" not in mm.get("team").members
        # Nor is the person warned about a join that a killed session could
        # not make: the arrangement was undone, not reported.
        assert [e for e in _events(mgr, "x9") if e["kind"] == "fallback"] == []

    _serving(scenario, tmp_path)


def _held_launch(mgr, monkeypatch):
    """Hold ``mgr.launch_async`` until the returned gate is set: the create
    has answered and staged its record, and the program is not up yet."""
    gate = asyncio.Event()
    _HELD.append(gate)
    real = mgr.launch_async

    async def held_launch(*args, **kwargs):
        await gate.wait()
        return await real(*args, **kwargs)

    monkeypatch.setattr(mgr, "launch_async", held_launch)
    return gate


async def _until_exited(mgr, name, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not mgr.get(name).exited:
        await asyncio.sleep(0.05)
    return mgr.get(name)


def test_a_kill_before_the_program_is_up_ends_it_once_it_is(
        home, tmp_path, monkeypatch):
    """The request that staged the session has answered, but the background
    task still launches it (claunch-aatjh). A kill then is owed, not
    dropped: the record stays for the create -- it is not one nobody will
    launch (session.unlaunched, claunch-l4vl0) -- and the program is
    signalled the moment it is attached, so the kill's asker is who ended
    it. Before, kill returned without a PTY to signal and the program came
    up and stayed."""
    by = {"kind": "user", "via": "web"}

    async def scenario(client, app, mgr, mm):
        gate = _held_launch(mgr, monkeypatch)
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x10", "profile": "py", "cwd": str(tmp_path), "beads": False,
            "task": "t",
        })
        assert resp.status == 201, await resp.text()
        session = mgr.get("x10")
        assert session.pty is None
        assert not session_mod.unlaunched(session)
        mgr.kill("x10", force=True, by=by)
        assert mgr.get("x10") is session and not session.exited
        assert session.kill_requested
        gate.set()
        await settle_creates(app)
        ended = await _until_exited(mgr, "x10")
        assert ended.exited, "the program the kill was owed to is still running"
        assert not ended.failed_at
        assert ended.ended_by == by
        assert [e for e in _events(mgr, "x10")
                if e["kind"] == "kill" and "시작되지 않은" in (e.get("text") or "")] == []

    _serving(scenario, tmp_path)


def test_a_kill_before_the_program_is_up_keeps_no_membership(
        home, tmp_path, monkeypatch):
    """The owed kill is signalled when the program is attached, and the exit
    it causes may land after the create looks. The create reads the kill
    that was asked for (``kill_requested``), not only an exit already
    processed, and undoes the join it arranged (as
    test_a_session_killed_while_it_is_arranged_keeps_no_membership).

    The signal is held back here until the create has looked, so the test
    does not depend on how fast the program dies."""
    real_deliver = session_mod.Session._deliver_owed_ending
    held: list = []

    def deliver_later(self):
        held.append(self)

    monkeypatch.setattr(session_mod.Session, "_deliver_owed_ending", deliver_later)

    async def scenario(client, app, mgr, mm):
        mm.create("team")
        gate = _held_launch(mgr, monkeypatch)
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x13", "profile": "py", "cwd": str(tmp_path), "beads": False,
            "mesh": "team", "role": "worker", "task": "t",
        })
        assert resp.status == 201, await resp.text()
        for _ in range(200):
            if "x13" in mm.get("team").members:
                break
            await asyncio.sleep(0.05)
        assert "x13" in mm.get("team").members
        mgr.kill("x13")
        gate.set()
        await settle_creates(app)
        session = mgr.get("x13")
        assert held == [session] and not session.exited
        assert "x13" not in mm.get("team").members
        real_deliver(session)
        ended = await _until_exited(mgr, "x13")
        assert ended.exited and not ended.failed_at

    _serving(scenario, tmp_path)


@pytest.mark.parametrize("ending", ["pause", "hold"])
def test_a_pause_or_hold_before_the_program_is_up_keeps_the_membership(
        home, tmp_path, monkeypatch, ending):
    """A pause or hold in the same window also reaches ``kill_requested``
    (both end through ``Session.kill``), but the session resumes later as a
    member: the create keeps the join it arranged. The signal is held back
    as in test_a_kill_before_the_program_is_up_keeps_no_membership."""
    real_deliver = session_mod.Session._deliver_owed_ending
    held: list = []

    def deliver_later(self):
        held.append(self)

    monkeypatch.setattr(session_mod.Session, "_deliver_owed_ending", deliver_later)

    async def scenario(client, app, mgr, mm):
        mm.create("team")
        gate = _held_launch(mgr, monkeypatch)
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x14", "profile": "py", "cwd": str(tmp_path), "beads": False,
            "mesh": "team", "role": "worker", "task": "t",
        })
        assert resp.status == 201, await resp.text()
        for _ in range(200):
            if "x14" in mm.get("team").members:
                break
            await asyncio.sleep(0.05)
        assert "x14" in mm.get("team").members
        if ending == "hold":
            # pinned: the py harness would not reopen a conversation, and an
            # unpinned hold refuses such a session (Manager.hold)
            mgr.hold("x14", force=True, pin=True)
        else:
            mgr.pause("x14", force=True)
        gate.set()
        await settle_creates(app)
        session = mgr.get("x14")
        assert session.kill_requested
        assert held == [session] and not session.exited
        assert "x14" in mm.get("team").members
        real_deliver(session)
        ended = await _until_exited(mgr, "x14")
        assert ended.exited and not ended.failed_at

    _serving(scenario, tmp_path)


def test_a_pause_before_the_program_is_up_pauses_it_once_it_is(
        home, tmp_path, monkeypatch):
    """A pause in the same window (claunch-aatjh) is owed the same way, and
    the record reads as paused, not killed, once the program it was owed to
    has ended."""
    async def scenario(client, app, mgr, mm):
        gate = _held_launch(mgr, monkeypatch)
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x12", "profile": "py", "cwd": str(tmp_path), "beads": False,
            "task": "t",
        })
        assert resp.status == 201, await resp.text()
        mgr.pause("x12", force=True)
        assert not mgr.get("x12").exited
        gate.set()
        await settle_creates(app)
        ended = await _until_exited(mgr, "x12")
        assert ended.exited, "the program the pause was owed to is still running"
        assert ended.paused_at and not ended.failed_at

    _serving(scenario, tmp_path)


async def _resumed(mgr, name):
    """Resume a paused record the way the rail's resume does."""
    return await asyncio.wait_for(mgr.respawn_async(name), 30)


def test_a_pause_before_the_program_is_up_gets_the_opening_on_resume(
        home, tmp_path, monkeypatch):
    """claunch-5e0uv. The pause is owed to the program and lands as soon as
    it is up (claunch-aatjh), so the opening -- typed in after the program is
    up -- never reaches it. The record keeps the opening owed, and the resume
    types it into the new program, once."""
    async def scenario(client, app, mgr, mm):
        gate = _held_launch(mgr, monkeypatch)
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x15", "profile": "py", "cwd": str(tmp_path), "beads": False,
            "task": "opening of x15",
        })
        assert resp.status == 201, await resp.text()
        mgr.pause("x15", force=True)
        gate.set()
        await settle_creates(app)
        ended = await _until_exited(mgr, "x15")
        assert ended.exited and ended.paused_at
        assert session_opening.owed("x15") is not None
        back = await _resumed(mgr, "x15")
        screen = await _screen(back, "echo:opening of x15")
        assert screen, "the resumed session never got its opening"
        for _ in range(100):
            if session_opening.owed("x15") is None:
                break
            await asyncio.sleep(0.05)
        assert session_opening.owed("x15") is None

    _serving(scenario, tmp_path)


def test_a_pause_before_the_opening_lands_gets_it_on_resume(
        home, tmp_path, held_arrange):
    """The other window: the program is up and the opening is still being
    composed when the pause lands. The loop that types the opening stops at
    the ending; the resume hands it over."""
    async def scenario(client, app, mgr, mm):
        entered, release = held_arrange()
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x16", "profile": "py", "cwd": str(tmp_path), "beads": False,
            "task": "opening of x16",
        })
        assert resp.status == 201, await resp.text()
        await asyncio.wait_for(entered.wait(), 10)
        session = mgr.get("x16")
        for _ in range(100):
            if session.pty is not None:
                break
            await asyncio.sleep(0.05)
        mgr.pause("x16", force=True)
        release.set()
        await settle_creates(app)
        ended = await _until_exited(mgr, "x16")
        assert ended.paused_at
        assert session_opening.owed("x16") is not None
        back = await _resumed(mgr, "x16")
        assert await _screen(back, "echo:opening of x16"), \
            "the resumed session never got its opening"

    _serving(scenario, tmp_path)


def test_an_opening_that_landed_is_not_typed_again_on_resume(
        home, tmp_path, monkeypatch):
    async def scenario(client, app, mgr, mm):
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x17", "profile": "py", "cwd": str(tmp_path), "beads": False,
            "task": "opening of x17",
        })
        assert resp.status == 201, await resp.text()
        await settle_creates(app)
        session = mgr.get("x17")
        assert await _screen(session, "echo:opening of x17")
        for _ in range(100):
            if session_opening.owed("x17") is None:
                break
            await asyncio.sleep(0.05)
        assert session_opening.owed("x17") is None
        mgr.pause("x17", force=True)
        await _until_exited(mgr, "x17")
        typed: list = []
        monkeypatch.setattr(onboard, "open_with",
                            lambda s, block, **kw: typed.append(block))
        await _resumed(mgr, "x17")
        assert typed == []

    _serving(scenario, tmp_path)


def test_a_hold_whose_opening_is_still_being_typed_gets_it_once(
        home, tmp_path, monkeypatch):
    """A held session's opening loop keeps going: a delivery to a hold wakes
    the session (session._deliver_after_hold). A wake while it runs is left
    to that loop, so the opening goes in once and not twice."""
    async def scenario(client, app, mgr, mm):
        gate = _held_launch(mgr, monkeypatch)
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x18", "profile": "py", "cwd": str(tmp_path), "beads": False,
            "task": "opening of x18",
        })
        assert resp.status == 201, await resp.text()
        # pinned: the py harness would not reopen a conversation
        mgr.hold("x18", force=True, pin=True)
        gate.set()
        await settle_creates(app)
        ended = await _until_exited(mgr, "x18")
        assert ended.held_at
        assert onboard._typing_openings.get("x18")
        back = await _resumed(mgr, "x18")
        screen = await _screen(back, "echo:opening of x18")
        assert screen, "the woken session never got its opening"
        await asyncio.sleep(2.5)  # a second copy would be in by now
        screen = await _screen(back, "echo:opening of x18")
        assert screen.count(_flat("echo:opening of x18")) == 1, screen

    _serving(scenario, tmp_path)


def _cut_after_the_paste(mgr, name, monkeypatch):
    """The next paste into ``name`` began, then the program went down (a
    pause) before the write returned -- the window where an opening may have
    been submitted while its delivery reports failure (claunch-5e0uv.1).

    Nothing reaches this program's screen: whether the opening reached the
    conversation is what each test's conversation file says, and a clean
    screen lets a test count what the resume typed."""
    session = mgr.get(name)
    real = session.paste
    cut = {"done": False}

    async def paste(text, *, enter=False):
        if not cut["done"]:
            cut["done"] = True
            mgr.pause(name, force=True)
            raise session_mod.SessionGone("the program went down mid-paste")
        return await real(text, enter=enter)

    monkeypatch.setattr(session, "paste", paste)
    return cut


def _conversation(path, *user_texts):
    """A claude-format conversation file holding ``user_texts``."""
    import json as _json

    path.write_text("".join(
        _json.dumps({"type": "user", "timestamp": "2026-12-03T00:00:00Z",
                     "message": {"role": "user", "content": t}}) + "\n"
        for t in user_texts), encoding="utf-8")
    return path


async def _create_cut_mid_paste(client, app, mgr, name, monkeypatch, tmp_path):
    gate = _held_launch(mgr, monkeypatch)
    resp = await client.post("/api/sessions", headers=BEARER, json={
        "name": name, "profile": "py", "cwd": str(tmp_path), "beads": False,
        "task": f"opening of {name}",
    })
    assert resp.status == 201, await resp.text()
    for _ in range(100):
        if mgr.get(name) is not None:
            break
        await asyncio.sleep(0.05)
    cut = _cut_after_the_paste(mgr, name, monkeypatch)
    gate.set()
    await settle_creates(app)
    ended = await _until_exited(mgr, name)
    assert cut["done"] and ended.paused_at
    found = session_opening.owed(name)
    assert found is not None and found["attempted"] is True
    return ended


def test_an_opening_cut_off_mid_paste_that_reached_the_conversation_is_not_typed_again(
        home, tmp_path, monkeypatch):
    """claunch-5e0uv.1 (2). The paste went in, then the program went down
    before the delivery returned. The conversation holds the opening as a
    user message, so the resume does not type it a second time."""
    from claude_launcher.daemon import transcript_view

    async def scenario(client, app, mgr, mm):
        await _create_cut_mid_paste(client, app, mgr, "x19", monkeypatch, tmp_path)
        typed = session_opening.owed("x19")["text"]
        convo = _conversation(tmp_path / "x19.jsonl",
                              "[claunch delivered 2026-12-03 09:00:00 +0900]\n" + typed)
        monkeypatch.setattr(transcript_view, "_source_of",
                            lambda sdef, deep=True: convo)
        back = await _resumed(mgr, "x19")
        for _ in range(100):
            if session_opening.owed("x19") is None:
                break
            await asyncio.sleep(0.05)
        assert session_opening.owed("x19") is None
        await asyncio.sleep(1.5)  # a copy typed in would be on screen by now
        assert not await _screen(back, "echo:", timeout=0.5)

    _serving(scenario, tmp_path)


def test_an_opening_cut_off_mid_paste_missing_from_the_conversation_is_typed_once(
        home, tmp_path, monkeypatch):
    """The paste began but the conversation does not hold the opening (the
    Enter never went in): the resume types it, once."""
    from claude_launcher.daemon import transcript_view

    async def scenario(client, app, mgr, mm):
        await _create_cut_mid_paste(client, app, mgr, "x20", monkeypatch, tmp_path)
        convo = _conversation(tmp_path / "x20.jsonl", "something else")
        monkeypatch.setattr(transcript_view, "_source_of",
                            lambda sdef, deep=True: convo)
        back = await _resumed(mgr, "x20")
        assert await _screen(back, "echo:opening of x20"), \
            "the resumed session never got its opening"
        await asyncio.sleep(1.5)
        screen = await _screen(back, "echo:opening of x20")
        assert screen.count(_flat("echo:opening of x20")) == 1, screen

    _serving(scenario, tmp_path)


def test_a_cut_off_opening_framed_like_other_blocks_is_typed_again_when_only_they_are_in_the_conversation(
        home, tmp_path, monkeypatch):
    """Review of claunch-5e0uv.1. An opening opens with the same ``---``
    framing as every other block the daemon types (packs, a mesh briefing);
    a conversation holding only another such block does not hold the
    opening, so the resume types it, once."""
    from claude_launcher.daemon import transcript_view

    task = "---\n# claunch mesh: join briefing\n---\n\nopening of x25"

    async def scenario(client, app, mgr, mm):
        gate = _held_launch(mgr, monkeypatch)
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x25", "profile": "py", "cwd": str(tmp_path), "beads": False,
            "task": task,
        })
        assert resp.status == 201, await resp.text()
        for _ in range(100):
            if mgr.get("x25") is not None:
                break
            await asyncio.sleep(0.05)
        cut = _cut_after_the_paste(mgr, "x25", monkeypatch)
        gate.set()
        await settle_creates(app)
        ended = await _until_exited(mgr, "x25")
        assert cut["done"] and ended.paused_at
        assert session_opening.owed("x25")["attempted"] is True
        convo = _conversation(
            tmp_path / "x25.jsonl",
            "---\n# claunch mesh: join briefing\n---\nsomething else entirely")
        monkeypatch.setattr(transcript_view, "_source_of",
                            lambda sdef, deep=True: convo)
        back = await _resumed(mgr, "x25")
        assert await _screen(back, "echo:opening of x25"), \
            "a conversation holding only another framed block hid the opening"
        await asyncio.sleep(1.5)
        screen = await _screen(back, "echo:opening of x25")
        # Typed once: counted on the harness's echo of the briefing's head
        # line. "echo:opening of x25" does not count typings -- the task has
        # a blank line before the opening, the harness answers it with a
        # bare "echo:", and where the terminal interleaves its echo of the
        # paste line by line (Windows) the flat screen reads that "echo:"
        # straight into the pasted "opening of x25", twice for one typing.
        # The head line follows "---", never a blank line, so its "echo:"
        # is the harness's own and appears once per typing.
        assert screen.count(_flat("echo:# claunch mesh: join briefing")) == 1, screen
        assert screen.count(_flat("opening of x25")) >= 1, screen

    _serving(scenario, tmp_path)


def test_the_probe_reads_the_openings_own_words_after_its_framing():
    """The probe skips the framing and packs an opening shares with other
    blocks, and gives up rather than match on a short line alone."""
    import re as _re

    pack = ("---\n# claunch prompt pack: common -- shipped with claunch\n"
            "text id: abc\n---\nthe same pack body every session gets\n")
    opening = pack + "---\n\ndo the thing for x26\n\nissue: claunch-x26 -- yours\n"
    probe = onboard._probe(opening)
    assert _re.search(probe, "[claunch delivered]\n" + opening)
    assert not _re.search(probe, pack + "---\n\nsomething else\n")
    assert onboard._probe("---\n# claunch x\n---\nshort") == ""
    assert onboard._probe("---\n---\n") == ""


def test_a_cut_off_opening_whose_task_ends_with_a_daemon_block_is_found_by_its_task(
        home, tmp_path, monkeypatch):
    """claunch-5e0uv.1.1. The task ends with a block framed like the
    daemon's own, so what follows the opening's last ``---`` rule is the
    daemon's own note, not the task. The conversation holds the opening;
    the probe is taken from the task's words (the session's task reaches
    it), and the resume does not type it a second time."""
    from claude_launcher.daemon import transcript_view

    task = ("opening of x27, in words of its own\nsecond line of x27\n\n"
            "---\n# claunch quoted block\nquoted: yes\n---")

    async def scenario(client, app, mgr, mm):
        gate = _held_launch(mgr, monkeypatch)
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x27", "profile": "py", "cwd": str(tmp_path), "beads": False,
            "task": task,
        })
        assert resp.status == 201, await resp.text()
        for _ in range(100):
            if mgr.get("x27") is not None:
                break
            await asyncio.sleep(0.05)
        cut = _cut_after_the_paste(mgr, "x27", monkeypatch)
        gate.set()
        await settle_creates(app)
        ended = await _until_exited(mgr, "x27")
        assert cut["done"] and ended.paused_at
        typed = session_opening.owed("x27")["text"]
        assert typed.index("quoted: yes") < typed.index("no issue:"), typed
        convo = _conversation(tmp_path / "x27.jsonl",
                              "[claunch delivered 2026-12-03 09:00:00 +0900]\n" + typed)
        monkeypatch.setattr(transcript_view, "_source_of",
                            lambda sdef, deep=True: convo)
        queries = []
        search = transcript_view.search

        def recorded(*args, **kw):
            queries.append(kw.get("query"))
            return search(*args, **kw)

        monkeypatch.setattr(transcript_view, "search", recorded)
        back = await _resumed(mgr, "x27")
        for _ in range(100):
            if session_opening.owed("x27") is None:
                break
            await asyncio.sleep(0.05)
        assert session_opening.owed("x27") is None
        # The probe was the task's own words. The daemon's "no issue:" note
        # after the task would find this opening too, so the outcome alone
        # does not show where the probe came from (review of d918a340b).
        assert queries and all(q.startswith(re.escape("opening of x27"))
                               for q in queries), queries
        await asyncio.sleep(1.5)  # a copy typed in would be on screen by now
        assert not await _screen(back, "echo:", timeout=0.5)

    _serving(scenario, tmp_path)


def test_the_probe_reads_the_task_past_the_daemon_blocks_it_quotes():
    """With the task at hand the probe is its own words, wherever the
    daemon's blocks stand around or inside it; a markdown rule of the
    task's own is kept, and a task too short to tell apart leaves the
    probe to the opening's tail as before."""
    import re as _re

    block = "---\n# claunch quoted block\nquoted: yes\n---"
    task = "do the thing for x28\nwith a second line\n\n" + block
    opening = ("---\n# claunch mesh: join briefing\nyou: x28\n---\n\n" + task
               + "\n\n[claunch thread th-1 \"x\"] your channel")
    assert onboard._probe(opening) == ""
    probe = onboard._probe(opening, task)
    assert _re.search(probe, "[claunch delivered]\n" + opening)
    assert not _re.search(probe, block + "\nsomething else\n")
    assert onboard._probe(opening, block + "\n" + task.split("\n\n")[0]) == ""
    own = "intro line of x28 task\n---\n## a heading of its own\nbody"
    assert _re.search(onboard._probe(own, own), own)
    short = "fix x28"
    tail = "---\n# claunch x\n---\nfix x28\nissue: claunch-x28 -- yours\n"
    assert onboard._probe(tail, short) == onboard._probe(tail)
    assert onboard._probe(tail, "not in the opening at all, x28") == onboard._probe(tail)


def test_an_opening_cut_off_mid_paste_with_no_conversation_to_read_is_typed_once(
        home, tmp_path, monkeypatch):
    """A harness that keeps no conversation (this test's py harness) cannot
    tell whether the cut-off paste landed; the opening is typed in once
    rather than left out."""
    async def scenario(client, app, mgr, mm):
        await _create_cut_mid_paste(client, app, mgr, "x21", monkeypatch, tmp_path)
        back = await _resumed(mgr, "x21")
        assert await _screen(back, "echo:opening of x21"), \
            "the resumed session never got its opening"

    _serving(scenario, tmp_path)


def test_an_opening_cut_off_before_its_paste_is_not_noted_as_attempted(
        home, tmp_path, held_arrange):
    """A pause while the opening is still being composed stops the delivery
    before any paste: the record is owed and not attempted, so the resume
    types it without looking for it in the conversation."""
    async def scenario(client, app, mgr, mm):
        entered, release = held_arrange()
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x22", "profile": "py", "cwd": str(tmp_path), "beads": False,
            "task": "opening of x22",
        })
        assert resp.status == 201, await resp.text()
        await asyncio.wait_for(entered.wait(), 10)
        session = mgr.get("x22")
        for _ in range(100):
            if session.pty is not None:
                break
            await asyncio.sleep(0.05)
        mgr.pause("x22", force=True)
        release.set()
        await settle_creates(app)
        await _until_exited(mgr, "x22")
        found = session_opening.owed("x22")
        assert found is not None and found["attempted"] is False

    _serving(scenario, tmp_path)


def _staged_image(tag: str) -> str:
    from claude_launcher.daemon import opening_images

    return opening_images.stage([b"\x89PNG\r\n\x1a\n" + tag.encode()], "image/png")


def test_an_owed_opening_with_images_pastes_them_again_on_resume(
        home, tmp_path, held_arrange, monkeypatch):
    """claunch-5e0uv.1 (3). The images an opening carried stay in the
    session's folder; a resume that hands the opening over puts them in the
    composer again ahead of the text."""
    pasted: list = []

    async def paste_series(session, images, *, what="images"):
        pasted.append([img.path.name for img in images])
        return []

    monkeypatch.setattr(api, "_paste_image_series", paste_series)

    async def scenario(client, app, mgr, mm):
        entered, release = held_arrange()
        image = _staged_image("x23")
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x23", "profile": "py", "cwd": str(tmp_path), "beads": False,
            "task": "opening of x23", "opening_images": [image],
        })
        assert resp.status == 201, await resp.text()
        await asyncio.wait_for(entered.wait(), 10)
        session = mgr.get("x23")
        for _ in range(100):
            if session.pty is not None:
                break
            await asyncio.sleep(0.05)
        mgr.pause("x23", force=True)
        release.set()
        await settle_creates(app)
        await _until_exited(mgr, "x23")
        assert pasted == []
        back = await _resumed(mgr, "x23")
        assert await _screen(back, "echo:opening of x23")
        assert pasted == [[f"01-{image}"]]

    _serving(scenario, tmp_path, image_paste_keys=["M-v"])


def test_an_owed_opening_whose_images_are_gone_names_them_on_resume(
        home, tmp_path, held_arrange, monkeypatch):
    """An image file that is no longer in the session's folder cannot be
    pasted again; the text that goes in says which one is missing."""
    from claude_launcher.daemon import opening_images

    pasted: list = []

    async def paste_series(session, images, *, what="images"):
        pasted.append([img.path.name for img in images])
        return []

    monkeypatch.setattr(api, "_paste_image_series", paste_series)

    async def scenario(client, app, mgr, mm):
        entered, release = held_arrange()
        image = _staged_image("x24")
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x24", "profile": "py", "cwd": str(tmp_path), "beads": False,
            "task": "opening of x24", "opening_images": [image],
        })
        assert resp.status == 201, await resp.text()
        await asyncio.wait_for(entered.wait(), 10)
        session = mgr.get("x24")
        for _ in range(100):
            if session.pty is not None:
                break
            await asyncio.sleep(0.05)
        mgr.pause("x24", force=True)
        release.set()
        await settle_creates(app)
        await _until_exited(mgr, "x24")
        (opening_images.session_dir("x24") / f"01-{image}").unlink()
        back = await _resumed(mgr, "x24")
        assert await _screen(back, f"were not pasted: 01-{image}")
        assert pasted == []

    _serving(scenario, tmp_path, image_paste_keys=["M-v"])


def test_a_create_cancelled_by_shutdown_is_filed_failed_and_undone(
        home, tmp_path, monkeypatch, caplog):
    """Shutdown cancels a create still arranging after its answer
    (_settle_create_tasks). A restart keeps the PTY host's sessions, so the
    program would live on with no opening and no record of why: instead the
    opening gate is released, the arrangement undone, the session filed as
    failed and the parent told, and the cancellation still propagates."""
    caplog.set_level(logging.INFO, logger="claunch.daemon.api")

    async def scenario(client, app, mgr, mm):
        mm.create("team")
        mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
        await mm.join("team", "lead", handle="lead")
        started = asyncio.Event()
        real = mgr.launch_async

        async def hanging_launch(session, **kwargs):
            if session.sdef.name != "w2":
                return await real(session, **kwargs)
            # The program is slow to come up: the arrangement (the join)
            # finishes and the create waits on the start when shutdown comes.
            started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(mgr, "launch_async", hanging_launch)
        resp = await client.post("/api/sessions/lead/children", headers=BEARER, json={
            "name": "w2", "mesh": "team", "role": "worker", "task": "work",
        })
        assert resp.status == 201, await resp.text()
        await asyncio.wait_for(started.wait(), 10)
        child = mgr.get("w2")
        for _ in range(200):
            if "w2" in mm.get("team").members:
                break
            await asyncio.sleep(0.05)
        assert "w2" in mm.get("team").members
        tasks = [t for t in app["create_tasks"] if not t.done()]
        assert tasks
        monkeypatch.setattr(api, "CREATE_TASKS_SETTLE", 0.05)
        await api._settle_create_tasks(app)
        assert all(t.cancelled() for t in tasks), "the cancellation was swallowed"
        assert child._opening_gate.is_set()
        assert "w2" not in mm.get("team").members
        record = mgr.get("w2")
        assert record.exited and record.failed_at, "the record was not filed as failed"
        reasons = [e["details"].get("reason", "") for e in _events(mgr, "w2")
                   if e["kind"] == "fail"]
        assert any("daemon stopped" in r for r in reasons), reasons
        assert await _screen(mgr.get("lead"), "echo:[claunch spawn] session w2 failed to start")
        assert "half=background-cancelled" in caplog.text

    _serving(scenario, tmp_path)
