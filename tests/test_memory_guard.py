"""Memory-pressure guards (claunch-eqhdk, claunch-44qww, claunch-yl2gy) and the
broadcast approval gate (claunch-gaz90)."""
from __future__ import annotations

import asyncio
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from claude_launcher.daemon import broadcast_gate as bg
from claude_launcher.daemon import memory_guard
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import ManagerError, SessionManager
from claude_launcher.daemon.mesh import MeshManager
from claude_launcher.daemon.window import WindowManager

from test_mesh import _register_py_harness

GIB = 1024 ** 3


def _use(pct: float) -> None:
    """Make the machine read ``pct`` percent of 100 GiB in use."""
    total = 100 * GIB
    memory_guard.set_reader(lambda: (total, int(total * (100 - pct) / 100)))


@pytest.fixture(autouse=True)
def _admit_at_80(monkeypatch):
    """The cases below were written against an 80% admission limit (the
    default before daemon.memory_admit_pct became a setting with default 95%);
    pin it so their readings keep their meaning. test_memory_admit_setting.py
    covers the setting itself."""
    monkeypatch.setattr(memory_guard, "admit_pct", lambda: 80.0)


# ---- the reading ---------------------------------------------------------- #

def test_the_reading_is_the_used_share_and_unknown_refuses_nothing():
    _use(79.5)
    assert memory_guard.used_pct() == pytest.approx(79.5)
    assert memory_guard.admission_refusal("a new session") is None
    _use(80.0)
    why = memory_guard.admission_refusal("a new session")
    assert why and "80%" in why and "a new session" in why
    memory_guard.set_reader(lambda: None)
    assert memory_guard.used_pct() is None
    assert memory_guard.admission_refusal("a new session") is None

    def broken():
        raise OSError("no /proc")

    memory_guard.set_reader(broken)
    assert memory_guard.admission_refusal("a new session") is None


def test_the_platform_reader_answers_on_this_machine():
    memory_guard.set_reader(None)
    pct = memory_guard.used_pct(fresh=True)
    assert pct is None or 0.0 <= pct <= 100.0
    memory_guard.set_reader(lambda: None)


# ---- sessions: new and restored (claunch-eqhdk) --------------------------- #

def test_no_session_starts_or_comes_back_above_80_percent(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        try:
            _use(85)
            with pytest.raises(ManagerError, match="memory pressure"):
                mgr.create(SessionDef(name="fresh", harness="py", cwd=str(tmp_path)))
            # a refused create leaves no record behind
            assert "fresh" not in [s.sdef.name for s in mgr.list()]

            _use(10)
            mgr.create(SessionDef(name="kept", harness="py", cwd=str(tmp_path)))
            mgr.kill("kept", force=True)
            deadline = time.monotonic() + 15
            while not mgr.get("kept").exited and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            assert mgr.get("kept").exited

            _use(91)
            with pytest.raises(ManagerError, match="a restore of session 'kept'"):
                mgr.respawn("kept")
            # the exited record is kept for a later respawn
            assert mgr.get("kept").exited

            _use(10)
            assert not mgr.respawn("kept").exited
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())


# ---- the window: new sweeps (claunch-44qww) ------------------------------- #

def test_a_new_sweep_is_refused_above_80_percent_and_targeted_is_not(tmp_path):
    w = WindowManager(None, state_path=tmp_path / "window.json", cores=32)

    async def run():
        _use(81)
        refused = await w.acquire("sweep", session=None, pid=os.getpid())
        assert refused["granted"] is False
        assert refused["reason"] == "memory"
        assert "memory pressure" in refused["error"]
        assert not w.status()["holders"]
        targeted = await w.acquire("targeted", session=None, pid=os.getpid())
        assert targeted["granted"] is True
        w.release(targeted["grant_id"])
        _use(50)
        sweep = await w.acquire("sweep", session=None, pid=os.getpid())
        assert sweep["granted"] is True

    asyncio.run(run())


# ---- the clock: holders ended at 90% (claunch-yl2gy) ---------------------- #

def _sleeper_tree():
    """A parent that starts a child, both sleeping; returns the parent."""
    code = ("import subprocess,sys,time\n"
            "subprocess.Popen([sys.executable,'-c','import time; time.sleep(120)'])\n"
            "time.sleep(120)\n")
    return subprocess.Popen([sys.executable, "-c", code])


@pytest.mark.skipif(sys.platform == "win32", reason="process tree read from /proc or psutil")
def test_window_holders_are_ended_with_their_tree_at_90_percent(tmp_path):
    w = WindowManager(None, state_path=tmp_path / "window.json", cores=32)
    proc = _sleeper_tree()
    # Reap while the tree is being ended. ``end_tree`` waits out its grace for
    # every pid it still sees alive, and a child this process has not reaped
    # stays a zombie -- ``os.kill(pid, 0)`` succeeds on a zombie -- so without
    # this the test paid the whole KILL_GRACE (5.06 s measured, 0.22 s with
    # this reap; parent of the zombie is this test process, claunch-cc1j6).
    # The production path does not pay it: the guard runs ``end_tree`` off the
    # event loop, and a daemon is not the parent that would reap it.
    reaper = threading.Thread(target=proc.wait, daemon=True)
    reaper.start()
    try:
        deadline = time.monotonic() + 10
        while len(memory_guard.process_tree(proc.pid)) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        tree = memory_guard.process_tree(proc.pid)
        assert len(tree) >= 2

        async def run():
            _use(50)
            grant = await w.acquire("targeted", session=None, pid=proc.pid, label="t1")
            assert grant["granted"]
            clock = memory_guard.MemoryGuardClock(w)
            _use(89)
            assert await clock.tick() == []
            assert w.status()["holders"]
            _use(92)
            ended = await clock.tick()
            assert [h["grant_id"] for h in ended] == [grant["grant_id"]]
            assert not w.status()["holders"]

        asyncio.run(run())
        reaper.join(timeout=10)
        assert proc.returncode is not None, "the sleeper tree was not reaped"
        deadline = time.monotonic() + 10
        while any(memory_guard._alive(p) for p in tree[1:]) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not any(memory_guard._alive(p) for p in tree[1:])
    finally:
        if proc.poll() is None:
            proc.kill()


def test_a_holder_without_a_process_is_not_a_victim(tmp_path):
    w = WindowManager(None, state_path=tmp_path / "window.json", cores=32)

    async def run():
        _use(10)
        await w.acquire("targeted", session=None, pid=0)
        assert w.memory_victims() == []
        _use(95)
        assert await memory_guard.MemoryGuardClock(w, ender=lambda pid: 0).tick() == []

    asyncio.run(run())


# ---- the broadcast gate (claunch-gaz90) ----------------------------------- #

def test_the_gate_sends_only_on_approval(tmp_path):
    told = []
    sent = []

    async def send(record):
        sent.append(record)
        return {"id": "msg-1"}

    async def run():
        gate = bg.BroadcastGate(path=tmp_path / "b.json",
                                notify=lambda s, m: told.append((s, m)) or True,
                                send=send)
        rec = gate.submit(mesh="m", session="s1", sender="s1", from_handle="lead",
                          to="*", body="hello", recipients=["a", "b"], session_count=6)
        assert gate.get(rec["id"])["status"] == bg.PENDING
        assert "body" not in gate.get(rec["id"])
        done = await gate.approve(rec["id"])
        assert done["status"] == bg.APPROVED and done["message_id"] == "msg-1"
        assert sent[0]["body"] == "hello"
        assert told and "approved" in told[-1][1]
        assert await gate.approve(rec["id"]) is None  # settled once

        other = gate.submit(mesh="m", session="s1", sender="s1", from_handle="lead",
                            to="*", body="x", recipients=[], session_count=5)
        assert gate.reject(other["id"])["status"] == bg.REJECTED
        assert "rejected" in told[-1][1]
        assert len(sent) == 1
        # persisted
        rows = json.loads((tmp_path / "b.json").read_text())
        assert {r["status"] for r in rows} == {bg.APPROVED, bg.REJECTED}

    asyncio.run(run())


def test_an_unanswered_request_expires_unsent(tmp_path):
    told = []

    async def send(record):
        raise AssertionError("must not send")

    async def run():
        gate = bg.BroadcastGate(path=tmp_path / "b.json", timeout=0.2,
                                notify=lambda s, m: told.append(m) or True, send=send)
        rec = gate.submit(mesh="m", session="s1", sender="s1", from_handle="lead",
                          to="*", body="x", recipients=[], session_count=9)
        # A margin for the timer, not for a rounding: since claunch-wkju9 the
        # deadline keeps milliseconds, so a 0.2 s timeout expires 0.2 s after
        # it was filed -- it used to be truncated to whole seconds and could
        # read EXPIRED the moment the record landed.
        await asyncio.sleep(0.5)
        assert gate.get(rec["id"])["status"] == bg.EXPIRED
        assert told and "expired" in told[-1] and "nothing was sent" in told[-1]

    asyncio.run(run())
    assert bg.GATE_TIMEOUT == 300.0 and bg.MIN_SESSIONS == 5


def test_the_deadline_keeps_the_fraction_of_a_sub_second_timeout(tmp_path, monkeypatch):
    """The caller's timeout is honored to the millisecond (claunch-wkju9).

    The clock is pinned to a whole second and the timeout is 2.5 s, so the
    answer does not depend on where in the second the test happens to run: a
    deadline stored to whole seconds is 2.0 s away (red), a millisecond one
    is exactly 2.5 s (green). Reading the record back against the wall clock
    would let the fraction decide and pass on the broken code now and then.
    """
    from datetime import datetime, timezone

    fixed = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(bg, "_now", lambda: fixed)

    async def send(record):
        raise AssertionError("nothing is sent while the send waits")

    gate = bg.BroadcastGate(path=tmp_path / "b.json", timeout=2.5,
                            notify=lambda s, m: True, send=send)
    rec = gate.submit(mesh="m", session="s1", sender="s1", from_handle="lead",
                      to="*", body="x", recipients=[], session_count=6)
    requested = datetime.fromisoformat(rec["requested_at"])
    deadline = datetime.fromisoformat(rec["deadline"])
    assert (deadline - requested).total_seconds() >= 2.5 - 0.05, (
        "the deadline lost the caller's 2.5 s timeout: "
        f"requested {rec['requested_at']}, deadline {rec['deadline']}")


def test_an_agent_send_to_five_sessions_waits_and_four_do_not(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr)
        sent = []

        async def send(record):
            result = await mm.send(record["mesh"], record["sender"], record["to"],
                                   record["body"], broadcast_approved=True)
            sent.append(result)
            return result

        gate = bg.BroadcastGate(path=tmp_path / "b.json", send=send)
        mm.broadcast_gate = gate
        mesh = mm.create("b")
        for i, h in enumerate(["leader", "worker_a", "worker_b", "worker_c", "worker_d", "worker_e"]):
            mgr.create(SessionDef(name=f"s{i}", harness="py", cwd=str(tmp_path)))
            await mm.join("b", f"s{i}", handle=h)
        before = len(mesh.messages)

        four = await mm.send("b", "leader", ["worker_a", "worker_b", "worker_c", "worker_d"], "four")
        assert not four.get("pending") and len(mesh.messages) == before + 1

        held = await mm.send("b", "leader", "*", "everyone")
        assert held["pending"] is True and held["session_count"] == 5
        assert held["broadcast_request"] and "approval" in held["notice"]
        assert len(mesh.messages) == before + 1  # nothing logged

        human = await mm.send("b", "operator", "*", "from the person", external=True)
        assert not human.get("pending")
        assert len(mesh.messages) == before + 2

        done = await gate.approve(held["broadcast_request"])
        assert done["status"] == bg.APPROVED
        assert mesh.messages[-1]["body"] == "everyone"
        assert len(mesh.messages) == before + 3

        await mm.shutdown()
        await mgr.shutdown_all()

    asyncio.run(run())


# ---- tools/rehold_sessions.py --------------------------------------------- #

def test_rehold_marks_named_records_held_and_not_running(tmp_path):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    try:
        import rehold_sessions
    finally:
        sys.path.pop(0)
    db = tmp_path / "sessions.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE sessions (name TEXT PRIMARY KEY, data TEXT NOT NULL)")
    rows = {
        "woke": {"was_running": True, "was_busy": True, "held_at": None, "delayed_at": None},
        "held": {"was_running": False, "was_busy": False, "delayed_at": None,
                 "failed_at": None, "held_at": "2026-11-19T00:00:00+00:00",
                 "exited_at": "2026-11-19T00:00:00+00:00"},
        "gone": {"was_running": True, "archived_at": "2026-11-18T00:00:00+00:00"},
    }
    with conn:
        for name, entry in rows.items():
            conn.execute("INSERT INTO sessions VALUES (?, ?)", (name, json.dumps(entry)))
    conn.close()

    dry = rehold_sessions.rehold(db, ["woke", "held", "gone", "nobody"], dry_run=True)
    assert dry == {"changed": ["woke"], "unchanged": ["held"], "archived": ["gone"],
                   "missing": ["nobody"]}
    conn = sqlite3.connect(str(db))
    assert json.loads(conn.execute("SELECT data FROM sessions WHERE name='woke'").fetchone()[0])["was_running"]
    conn.close()

    rehold_sessions.rehold(db, ["woke", "held", "gone"])
    conn = sqlite3.connect(str(db))
    woke = json.loads(conn.execute("SELECT data FROM sessions WHERE name='woke'").fetchone()[0])
    gone = json.loads(conn.execute("SELECT data FROM sessions WHERE name='gone'").fetchone()[0])
    conn.close()
    assert woke["held_at"] and woke["exited_at"]
    assert woke["was_running"] is False and woke["was_busy"] is False
    assert woke["delayed_at"] is None
    assert gone["was_running"] is True  # an archived record is left alone


# ---- backoff of refused automatic relaunches (claunch-oq0a8 follow-up) ---- #

def test_the_backoff_doubles_from_30_seconds_up_to_60_minutes():
    steps = [memory_guard.backoff_delay(n) for n in range(0, 10)]
    assert steps == [0.0, 30.0, 60.0, 120.0, 240.0, 480.0, 960.0, 1920.0, 3600.0, 3600.0]
    assert memory_guard.backoff_delay(500) == 3600.0


def _held(mgr, name, cwd="/work", harness="claude", **markers):
    from claude_launcher.daemon.session import DeadSession

    record = DeadSession(SessionDef(name=name, harness=harness, cwd=str(cwd),
                                    conversation_id="c-1"),
                         exit_code=0, held_at="2026-11-20T00:00:00+00:00", **markers)
    mgr._sessions[name] = record
    return record


def test_an_automatic_wake_refused_for_memory_backs_off_and_resumes(home):
    from claude_launcher.daemon.manager import MemoryRefused

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        _held(mgr, "h")
        attempts = []

        async def respawn(name):
            attempts.append(name)
            mgr._admit_launch(mgr.get(name), True)  # what launch_async does first
            fresh = mgr.get(name)
            fresh.held_at = None
            return fresh

        mgr.respawn_async = respawn
        _use(85)
        # the automatic wake is answered with the held record, no error
        assert (await mgr.wake_async("h", by="mesh")).held_at
        assert attempts == ["h"]
        assert 29 < mgr.memory_backoff_wait("h") <= 30
        # inside the wait no automatic caller tries again
        assert (await mgr.wake_async("h", by="mesh")).held_at
        assert mgr.wake_soon("h", by="mesh") is False
        assert attempts == ["h"]
        # a person's wake tries anyway and sees the refusal; the wait doubles
        with pytest.raises(MemoryRefused):
            await mgr.wake_async("h", by="attach")
        assert attempts == ["h", "h"]
        assert 59 < mgr.memory_backoff_wait("h") <= 60
        assert mgr.get("h").held_at  # still held, not failed or killed

        # the wait ends and memory is back: the next automatic wake starts it
        _use(40)
        n, _ = mgr._memory_backoff["h"]
        mgr._memory_backoff["h"] = (n, 0.0)
        assert (await mgr.wake_async("h", by="mesh")).held_at is None
        assert mgr.memory_backoff_wait("h") == 0.0 and "h" not in mgr._memory_backoff

    asyncio.run(run())


def test_the_restore_queue_keeps_a_memory_refused_record_delayed_and_retries(home, monkeypatch):
    from claude_launcher.daemon import restore_queue
    from claude_launcher.daemon import session as session_mod

    monkeypatch.setattr(memory_guard, "BACKOFF_FIRST", 0.01)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True,
                             restore_stagger=0.01)
        _held(mgr, "d", delayed_at="2026-11-20T00:00:00+00:00")
        _held(mgr, "ok", delayed_at="2026-11-20T00:00:00+00:00")
        mgr.restore_queue.extend(["d", "ok"])
        attempts = []

        async def respawn(name):
            attempts.append(name)
            if name == "d" and len([a for a in attempts if a == "d"]) < 3:
                _use(85)
            else:
                _use(40)
            mgr._admit_launch(mgr.get(name), True)
            fresh = mgr.get(name)
            fresh.held_at = fresh.delayed_at = None
            return fresh

        mgr.respawn_async = respawn
        queue = restore_queue.RestoreQueue(mgr, interval=0.0)
        queue.start()
        # while it waits out the backoff the record is delayed, not failed
        for _ in range(100):
            if attempts.count("d") == 1 and "ok" in attempts:
                break
            await asyncio.sleep(0.01)
        rec = mgr.get("d")
        assert rec.delayed_at and not rec.failed_at
        assert session_mod.session_category(rec) == "delayed"
        assert "d" in queue.waiting()
        await asyncio.wait_for(queue._task, timeout=20)
        assert attempts.count("d") == 3
        assert queue.started == ["ok", "d"] or queue.started == ["d", "ok"]
        assert mgr.get("d").delayed_at is None and not mgr.get("d").failed_at

    asyncio.run(run())


def test_a_refused_relaunch_keeps_the_session_s_briefing(home, tmp_path):
    """A failed relaunch discards only the staged incarnation: the briefing
    of the record it replaces stays (2026-11-20: every memory-refused wake
    erased the refused session's briefing)."""
    from claude_launcher.daemon import briefing
    from claude_launcher.daemon.manager import MemoryRefused

    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        _held(mgr, "h", cwd=tmp_path, harness="py")
        briefing._restore_cache()
        briefing._cache["h"] = (("k",), {"briefing": {
            "one-line-job-description": "sweep 헤더바 표시", "state": "working"}})
        _use(85)
        with pytest.raises(MemoryRefused):
            await mgr.wake_async("h", by="api")
        assert mgr.get("h").held_at
        assert (briefing.digest("h") or {}).get("one_line") == "sweep 헤더바 표시"
        # a brand-new name that never started still leaves nothing behind
        briefing._cache["fresh"] = (("k",), {"briefing": {
            "one-line-job-description": "old", "state": "idle"}})
        with pytest.raises(MemoryRefused):
            mgr.create(SessionDef(name="fresh", harness="py", cwd=str(tmp_path)))
        assert briefing.digest("fresh") is None
        briefing._cache.pop("h", None)

    asyncio.run(run())


def test_messages_for_a_refused_wake_wait_out_the_backoff(home, monkeypatch):
    """A notice that wakes a held session is kept while memory refuses the
    wake and delivered once a retry gets through (2026-11-20: the queue was
    dropped at the first refusal)."""
    monkeypatch.setattr(memory_guard, "BACKOFF_FIRST", 0.05)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        _held(mgr, "h")
        attempts = []
        delivered = []

        class Live:
            exited = False
            held_at = None

            def queue_delivery(self, text):
                delivered.append(text)
                return True

        async def respawn(name):
            attempts.append(name)
            mgr._admit_launch(mgr.get(name), True)
            live = Live()
            mgr._sessions[name] = live
            return live

        mgr.respawn_async = respawn
        _use(85)
        assert mgr.wake_soon("h", by="cflow2", deliver="notice 1") is True
        assert mgr.queue_message("h", "message 2", by="thread") is True
        for _ in range(50):
            if len(attempts) >= 2:
                break
            await asyncio.sleep(0.02)
        assert len(attempts) >= 2 and delivered == []
        _use(40)
        for _ in range(200):
            if delivered:
                break
            await asyncio.sleep(0.02)
        assert delivered == ["notice 1", "message 2"]
        assert "h" not in mgr._wake_messages

    asyncio.run(run())


# ---- a spawn refused for memory waits instead of failing (claunch-gdy6i) -- #

def _spawn_app(mgr, mm):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app

    app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
    return app, TestClient(TestServer(app))


BEARER = {"Authorization": "Bearer sekrit"}


def test_the_guard_clock_calls_free_hooks_below_the_admit_limit(tmp_path):
    w = WindowManager(None, state_path=tmp_path / "window.json", cores=32)

    async def run():
        clock = memory_guard.MemoryGuardClock(w, ender=lambda pid: 0)
        seen = []
        clock.on_free(lambda pct: seen.append(pct))
        _use(92)
        await clock.tick()
        assert seen == []
        _use(70)
        await clock.tick()
        assert seen and seen[-1] == pytest.approx(70.0)

    asyncio.run(run())


def test_a_spawn_refused_for_memory_waits_and_is_created_when_it_clears(home, tmp_path):
    """The asking session gets a request id, not a 4xx; the request's own
    clock does not create it while pressure holds; a reading below the limit
    creates it without a person answering."""
    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        app, client = _spawn_app(mgr, mm)
        await client.start_server()
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            _use(85)
            resp = await client.post("/api/sessions/lead/children",
                                     json={"name": "w1"}, headers=BEARER)
            assert resp.status == 202, await resp.text()
            body = await resp.json()
            assert body["pending"] is True and body["memory_wait"] is True
            assert "waiting for memory" in body["note"], body["note"]
            assert "80%" in body["note"]
            rid = body["request"]["id"]
            assert "w1" not in mgr._sessions

            # the deadline does not create it while the pressure holds
            row = await app["spawn_gate"].expire(rid)
            assert row["status"] == "pending" and row["extensions"] == 1
            assert "w1" not in mgr._sessions

            # a reading below the limit creates it on its own
            _use(40)
            assert await app["spawn_gate"].release_memory_waits(40) == [rid]
            assert "w1" in mgr._sessions
            record = app["spawn_gate"].get(rid)
            assert record["status"] == "approved"
            assert record["decided_by"] == "memory"
            assert record["created"] == "w1"

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_the_person_can_approve_a_memory_wait_while_pressure_holds(home, tmp_path):
    """The card's Approve creates the session even above the limit: that is
    the permission it was asked for."""
    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        app, client = _spawn_app(mgr, mm)
        await client.start_server()
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            _use(88)
            resp = await client.post("/api/sessions/lead/children",
                                     json={"name": "w2"}, headers=BEARER)
            assert resp.status == 202, await resp.text()
            rid = (await resp.json())["request"]["id"]
            assert "w2" not in mgr._sessions

            answer = await client.post(f"/api/spawn-requests/{rid}/approve",
                                       headers=BEARER)
            assert answer.status == 200, await answer.text()
            record = (await answer.json())["request"]
            assert record["status"] == "approved" and record["created"] == "w2"
            assert "w2" in mgr._sessions

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_rejected_memory_wait_creates_nothing(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        app, client = _spawn_app(mgr, mm)
        await client.start_server()
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            _use(85)
            resp = await client.post("/api/sessions/lead/children",
                                     json={"name": "w3"}, headers=BEARER)
            rid = (await resp.json())["request"]["id"]
            answer = await client.post(f"/api/spawn-requests/{rid}/reject",
                                       headers=BEARER)
            assert answer.status == 200, await answer.text()
            record = (await answer.json())["request"]
            assert record["status"] == "rejected"
            assert "w3" not in mgr._sessions
            # and a later low reading does not create it either
            _use(30)
            assert await app["spawn_gate"].release_memory_waits(30) == []
            assert "w3" not in mgr._sessions

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_pending_request_approved_under_pressure_is_created(home, tmp_path):
    """The person's FIRST answer creates the session even while memory is
    over the limit: a spawn is gated before it is created, so this approval
    is the permission the guard exists to ask for (claunch-gdy6i)."""
    from claude_launcher.daemon import spawn_gate

    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        app, client = _spawn_app(mgr, mm)
        await client.start_server()
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            _use(88)
            record = app["spawn_gate"].submit_spawn(
                session="lead", spec={"name": "w4"}, reason="no one does it",
                scope=spawn_gate.CHILD)
            assert record.get("memory_wait") is None
            answer = await client.post(f"/api/spawn-requests/{record['id']}/approve",
                                       headers=BEARER)
            assert answer.status == 200, await answer.text()
            done = (await answer.json())["request"]
            assert done["status"] == "approved", done
            assert done["created"] == "w4"
            assert "w4" in mgr._sessions
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_refused_create_turns_its_own_request_into_the_wait(home, tmp_path):
    """The gate's path (an unanswered request the clock creates, setup=agent)
    is not demoted to ``failed`` when memory refuses it: the request itself
    becomes the wait, and the person can still answer it (claunch-gdy6i)."""
    from claude_launcher.daemon import spawn_gate

    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        app, client = _spawn_app(mgr, mm)
        await client.start_server()
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            _use(88)
            record = app["spawn_gate"].submit_spawn(
                session="lead", spec={"name": "w5"}, reason="no one does it",
                scope=spawn_gate.CHILD)
            # the deadline fires: this create is nobody's answer (setup=agent)
            row = await app["spawn_gate"].expire(record["id"])
            assert row["status"] == "pending", row
            assert row.get("memory_wait") is True
            assert "memory pressure" in (row.get("memory") or "")
            assert "w5" not in mgr._sessions
            # ... and a low reading later creates it, as for any wait
            _use(40)
            assert await app["spawn_gate"].release_memory_waits(40) == [record["id"]]
            assert "w5" in mgr._sessions
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_the_memory_clock_creates_the_wait_and_tells_the_asker(home, tmp_path, monkeypatch):
    """The wiring __main__ makes: a low reading on the guard's clock creates
    the waiting session and the asking session is told so."""
    from claude_launcher.daemon import api as api_mod

    _register_py_harness()
    # The gate's notify is bound at build_app time, so the stub is installed
    # before the app is built: it records what the asking session is told.
    notes = []
    monkeypatch.setattr(
        api_mod, "_deliver_to_session",
        lambda manager, name, message: notes.append((name, message)) or True)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        app, client = _spawn_app(mgr, mm)
        await client.start_server()
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            _use(88)
            resp = await client.post("/api/sessions/lead/children",
                                     json={"name": "w6"}, headers=BEARER)
            assert resp.status == 202, await resp.text()
            rid = (await resp.json())["request"]["id"]
            clock = memory_guard.MemoryGuardClock(app["window"], ender=lambda pid: 0)
            app["spawn_gate"].install(clock)
            # install registers exactly one free hook -- the one that does the
            # work; a hook-less install would leave this test green otherwise.
            assert clock._free_hooks == [app["spawn_gate"].release_memory_waits]
            _use(40)
            await clock.tick()
            assert "w6" in mgr._sessions
            assert app["spawn_gate"].get(rid)["decided_by"] == "memory"
            told = [m for who, m in notes if who == "lead"]
            assert told and "memory pressure cleared" in told[-1], notes
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_the_daemon_wires_the_gate_into_the_memory_clock():
    """__main__ must call ``SpawnGate.install`` -- a test that wires the hook
    itself stays green when that line is dropped, which is the gap
    claunch-gdy6i's review found."""
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1]
              / "src/claude_launcher/daemon/__main__.py").read_text(encoding="utf-8")
    assert "spawn_gate" in source and ".install(memory_guard_clock)" in source, (
        "the daemon no longer wires the spawn gate into the memory guard clock; "
        "memory waits would never be released without a person's answer")


# ---- the top-level create path, and the release's own re-read (gdy6i.1) --- #

def _register_py_profile():
    """A ``py`` profile on the py harness: a create through the form takes
    its harness from the profile, and refuses a body that names one."""
    from claude_launcher import lineage, profile

    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")


def test_a_top_level_create_the_guard_refuses_becomes_its_own_wait(home, tmp_path):
    """The gate's top-level create -- ``_create_session``, the path a root
    request takes, not the child one -- folds the refusal into the request
    that drove it: the request stays pending with ``memory_wait``, nothing is
    left staged, and a later low reading creates the session as top-level
    (claunch-gdy6i.1)."""
    from claude_launcher.daemon import spawn_gate

    _register_py_harness()
    _register_py_profile()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        app, client = _spawn_app(mgr, mm)
        await client.start_server()
        try:
            gate = app["spawn_gate"]
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            _use(88)
            record = gate.submit_spawn(
                session="lead",
                spec={"name": "w7", "profile": "py", "cwd": str(tmp_path),
                      "beads": False},
                reason="no one does it", scope=spawn_gate.ROOT)
            # What the release reaches once its own look at memory said yes:
            # the stored row, aimed at the top-level spec (as_child=False).
            row = await gate._create_from(gate.records[record["id"]], "memory",
                                          as_child=False, setup=spawn_gate.SETUP_AGENT)
            assert row["status"] == "pending", row
            assert row.get("memory_wait") is True, row
            assert "memory pressure" in (row.get("memory") or ""), row
            assert "w7" not in mgr._sessions

            _use(40)
            assert await gate.release_memory_waits(40) == [record["id"]]
            assert "w7" in mgr._sessions
            done = gate.get(record["id"])
            assert done["status"] == "approved" and done["created"] == "w7"
            assert done["created_as"] == spawn_gate.ROOT

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_person_s_own_create_gets_the_reason_instead_of_a_wait(home, tmp_path):
    """A top-level create no request drives is somebody's own form: under
    pressure it is refused with the guard's reason, and nothing is filed on
    the gate -- there is no request whose wait it could become, and filing
    one would ask the person to approve what they just asked for."""
    _register_py_harness()
    _register_py_profile()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        app, client = _spawn_app(mgr, mm)
        await client.start_server()
        try:
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            _use(88)
            resp = await client.post(
                "/api/sessions",
                json={"name": "w8", "profile": "py", "cwd": str(tmp_path),
                      "beads": False},
                headers=BEARER)
            assert resp.status == 409, await resp.text()
            body = await resp.json()
            assert "memory pressure" in body["error"], body
            assert "w8" not in mgr._sessions
            assert app["spawn_gate"].list() == []

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_pressure_that_returns_before_the_launch_keeps_the_wait(home, tmp_path):
    """The release decides on one reading and creates on the next call; the
    launch takes its own, fresh reading. A pressure that came back between
    them refuses the launch, and the refusal folds into the same request --
    without the fresh read the guard's 2 s cache would answer the launch with
    the reading that has already been overtaken (claunch-gdy6i.1)."""
    from claude_launcher.daemon import spawn_gate

    _register_py_harness()
    _register_py_profile()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        app, client = _spawn_app(mgr, mm)
        await client.start_server()
        try:
            gate = app["spawn_gate"]
            mgr.create(SessionDef(name="lead", harness="py", cwd=str(tmp_path)))
            _use(85)
            refusal = memory_guard.admission_refusal("a new session")
            assert refusal is not None
            record = gate.submit_spawn(
                session="lead",
                spec={"name": "w9", "profile": "py", "cwd": str(tmp_path),
                      "beads": False},
                reason="no one does it", scope=spawn_gate.ROOT)
            gate.mark_memory_wait(record["id"], refusal)

            # 30% in use when the release looks, 90% by the time it launches.
            total = 100 * GIB
            readings = [(total, int(total * 0.70)), (total, int(total * 0.10))]
            memory_guard.set_reader(
                lambda: readings.pop(0) if readings else (total, int(total * 0.10)))
            assert await gate.release_memory_waits() == []
            assert "w9" not in mgr._sessions
            row = gate.get(record["id"])
            assert row["status"] == "pending", row
            assert row.get("memory_wait") is True
            assert "memory pressure" in (row.get("memory") or "")
            assert row["extensions"] >= 2

            # The wait is still live: a reading that really is low creates it.
            _use(35)
            assert await gate.release_memory_waits(35) == [record["id"]]
            assert "w9" in mgr._sessions
            assert gate.get(record["id"])["created"] == "w9"

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_liveness_on_windows_never_sends_signal_zero(monkeypatch):
    """``os.kill(pid, 0)`` is a console Ctrl-C there (claunch-ud8ih)."""
    from claude_launcher import daemon_client
    from claude_launcher.daemon import session_procs

    for mod in (memory_guard, session_procs):
        monkeypatch.setattr(mod.sys, "platform", "win32")
        monkeypatch.setattr(daemon_client, "process_alive", lambda pid: pid == 7)
        monkeypatch.setattr(mod.os, "kill", lambda *a: (_ for _ in ()).throw(AssertionError("os.kill")))
        assert mod._alive(7) is True
        assert mod._alive(8) is False
