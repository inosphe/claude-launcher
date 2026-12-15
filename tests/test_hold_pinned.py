"""Pinned hold (claunch-oq0a8): a hold no automatic wake ends.

On 2026-11-20 the 185 sessions an agent's broadcast had woken were put back on
hold in the registry, and the boot kept them held -- then the broadcast, still
pending for every one of them, woke them again through the mesh delivery pass.
A pinned hold is the hold that pass (and every other daemon clock, a viewer's
attach and typing) leaves alone; only the wake route or a respawn ends it.
"""

from __future__ import annotations

import asyncio
import json

from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import cli_sessions
from claude_launcher.daemon import mesh as mesh_mod
from claude_launcher.daemon import thread_notices
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import is_manual_wake
from claude_launcher.daemon.mesh import MeshManager
from claude_launcher.daemon.session import DeadSession
from test_daemon_e2e import _manager, _register_py_harness, _screen_text, _wait_screen

HELD_AT = "2026-11-20T00:49:17+00:00"


def add_dead(mgr, name: str, **markers) -> DeadSession:
    record = DeadSession(SessionDef(name=name, harness="claude", cwd="C:/work"),
                         exit_code=0, **markers)
    mgr._sessions[name] = record
    return record


def test_only_the_wake_route_and_a_plan_action_are_manual_wakes():
    assert is_manual_wake("api")
    assert is_manual_wake("plan")
    for by in ("mesh", "attach", "input", "cflow2", "notice", "restore-queue",
               "thread", "qa", "timer", "message", ""):
        assert not is_manual_wake(by), by


def test_the_pin_survives_a_restart_and_needs_a_hold(home):
    mgr = _manager()
    add_dead(mgr, "pinned", held_at=HELD_AT, hold_pinned_at=HELD_AT)
    # a pin without a hold is no pin
    add_dead(mgr, "killed", hold_pinned_at=HELD_AT)
    mgr.persist()

    restarted = _manager()
    assert restarted.restore_all() == []
    assert restarted.get("pinned").hold_pinned_at == HELD_AT
    assert restarted.hold_pinned("pinned")
    assert restarted.get("killed").hold_pinned_at is None
    assert not restarted.hold_pinned("killed")


def test_no_automatic_wake_ends_a_pinned_hold(home):
    async def run():
        mgr = _manager()
        add_dead(mgr, "p", held_at=HELD_AT, hold_pinned_at=HELD_AT)
        relaunched = []

        async def fake_respawn(name):
            relaunched.append(name)
            return mgr.get(name)

        mgr.respawn_async = fake_respawn
        for by in ("mesh", "attach", "input", "cflow2", "restore-queue"):
            assert (await mgr.wake_async("p", by=by)).exited
            assert mgr.wake_soon("p", by=by) is False
            # A pinned hold keeps the block but starts no wake, and it is
            # the person's wake that types it in (claunch-aojyf.1). The
            # answer is True -- the sender's text was taken, not dropped.
            assert mgr.wake_soon("p", by=by, deliver="hello") is True
            assert mgr.queue_message("p", "hello", by=by) is True
        await asyncio.sleep(0)
        assert relaunched == [], "an automatic wake ended a pinned hold"
        assert mgr._wake_messages == {}, "a pinned hold used the in-memory FIFO"
        assert thread_notices.pending("p"), "the block was not kept anywhere"
        await mgr.wake_async("p", by="api")
        assert relaunched == ["p"]

    asyncio.run(run())


def test_a_pinned_hold_keeps_a_thread_block_and_types_it_after_the_wake(home, tmp_path):
    """claunch-aojyf.1: a block addressed to a pinned hold is not dropped.

    A pinned hold is ended only by a person's wake or a respawn, so no wake
    is scheduled for it (claunch-oq0a8). ``queue_message`` used to answer
    False and keep nothing, and the person who woke the session afterwards
    found no block to read: the thread said delivered-to-asleep and the
    terminal never showed it.

    The block is now kept on the session's FIFO and typed in by the launch
    hook once the wake relaunches it -- once, in arrival order, and never
    while it is still held."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mgr.resumable = lambda _s: True
        app = build_app(mgr, "sekrit", started_at=0.0)
        client = TestClient(TestServer(app))
        await client.start_server()
        headers = {"Authorization": "Bearer sekrit"}
        try:
            s = mgr.create(SessionDef(name="p0", harness="py", cwd=str(tmp_path)))
            await _wait_screen(s, "READY")

            r = await client.post("/api/sessions/p0/hold?pin=1", headers=headers)
            assert r.status == 200, await r.text()
            await mgr.get("p0").wait_for("exited", timeout=10.0, threshold=0.5)
            assert mgr.hold_pinned("p0")

            # A block addressed to it (what threads_api's delivery asks for)
            # is taken, and nothing wakes the session for it.
            assert mgr.queue_message("p0", "first block", by="thread") is True
            assert mgr.queue_message("p0", "second block", by="mesh") is True
            assert mgr.hold_pinned("p0")
            assert mgr.get("p0").exited
            assert [r["text"] for r in thread_notices.pending("p0")] == [
                "first block", "second block"]
            assert mgr._wake_messages == {}, "the in-memory FIFO was used"
            assert mgr_wake_tasks(mgr) == [], "a pinned hold started a wake task"

            # Still held: neither block is on the terminal.
            assert "first block" not in await _screen_text(mgr.get("p0"))

            # The person's wake is what takes it: both blocks, in order.
            r = await client.post("/api/sessions/p0/wake", headers=headers)
            assert r.status == 200, await r.text()
            body = await r.json()
            assert body["woken"] is True
            woken = mgr.get("p0")
            assert not woken.exited and not woken.held_at
            await _wait_screen(woken, "echo:second block")
            text = await _screen_text(woken)
            assert "echo:first block" in text, text
            # Typed once: a second read of the journal would type it again.
            assert text.count("echo:first block") == 1, text
            assert thread_notices.pending("p0") == []
        finally:
            for s in list(mgr.list()):
                await s.shutdown()
            await client.close()

    asyncio.run(run())


def test_a_thread_message_to_a_pinned_hold_is_read_after_the_wake(home, tmp_path):
    """The whole route (claunch-aojyf.1): a post reaches the pinned hold.

    ``POST /api/threads/<id>/messages`` delivers through
    ``threads_api.deliver`` -> ``Session.queue_delivery`` -> ``queue_on_message``
    -> ``SessionManager.queue_message``. On a pinned hold that last hop used
    to answer False in both places (``queue_delivery`` and the ``wake_soon``
    that follows it), and the pane was told the block went in while nothing
    was kept. A person who then woke the session found no block.

    Here the session is woken by hand and the block appears on its terminal
    once, in arrival order."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mgr.resumable = lambda _s: True
        app = build_app(mgr, "sekrit", started_at=0.0)
        client = TestClient(TestServer(app))
        await client.start_server()
        owner = {"Authorization": "Bearer sekrit", "X-Claunch-Actor": "agent:q1"}
        try:
            s1 = mgr.create(SessionDef(name="q1", harness="py", cwd=str(tmp_path)))
            s2 = mgr.create(SessionDef(name="q2", harness="py", cwd=str(tmp_path)))
            await _wait_screen(s1, "READY")
            await _wait_screen(s2, "READY")
            threads = app["threads"]
            tid = threads.open("q1", "q1", "review", "the plan")["thread"]["id"]
            resp = await client.post(f"/api/threads/{tid}/guests",
                                     json={"guest": "q2"}, headers=owner)
            assert resp.status == 200, await resp.text()

            r = await client.post("/api/sessions/q2/hold?pin=1", headers=owner)
            assert r.status == 200, await r.text()
            await mgr.get("q2").wait_for("exited", timeout=10.0, threshold=0.5)
            assert mgr.hold_pinned("q2")

            resp = await client.post(f"/api/threads/{tid}/messages",
                                     json={"text": "read this after waking @q2"},
                                     headers=owner)
            assert resp.status == 200, await resp.text()
            body = await resp.json()
            assert body.get("guests_delivered") == {"q2": True}, body
            # Accepted, not typed: still held and absent from its screen.
            assert mgr.get("q2").exited and mgr.hold_pinned("q2")
            assert "read this after waking" not in await _screen_text(mgr.get("q2"))

            r = await client.post("/api/sessions/q2/wake", headers=owner)
            assert r.status == 200, await r.text()
            assert (await r.json())["woken"] is True
            woken = mgr.get("q2")
            # The block arrives in threads_api's framing, not as an echoing
            # line: what matters is that it reached the terminal at all.
            await _wait_screen(woken, "read this after waking @q2")
            text = await _screen_text(woken)
            # The block is framed by threads_api and the harness echoes the
            # line back, so the text shows twice for one typing; the echo is
            # what a second delivery of the same block would double.
            assert text.count("echo:> read this after waking @q2") == 1, text
        finally:
            for s in list(mgr.list()):
                await s.shutdown()
            await client.close()

    asyncio.run(run())


def mgr_wake_tasks(mgr) -> list:
    """The wake tasks a manager has running (its bookkeeping set)."""
    return [t for t in mgr._wake_tasks if not t.done()]


def _pinned_hold(mgr, name: str, cwd: str, **markers) -> DeadSession:
    """A pinned hold record, the state a restart leaves for one.

    ``cwd`` is the test's own directory: the wake route relaunches the
    program there, and the dummy ``C:/work`` the marker-only tests use does
    not exist on this machine.
    """
    record = DeadSession(SessionDef(name=name, harness="py", cwd=cwd),
                         exit_code=0, held_at=HELD_AT,
                         hold_pinned_at=HELD_AT, **markers)
    mgr._sessions[name] = record
    return record


def test_a_pinned_holds_block_outlives_the_daemon_and_is_typed_once(home, tmp_path):
    """The whole point of claunch-aojyf.1.1: the restart does not erase it.

    The queue a pinned hold keeps used to be the manager's in-memory FIFO.
    A restart took it: the queue is not in the registry, and the boot does
    not bring a pinned hold back (``_brings_back`` answers False for one),
    so the block was gone by the time a person woke the session. It lives
    in the session's thread-notice journal now, and the manager that comes
    back reads it from there.

    The failure this catches is the quiet one: the restarted record looks
    normal, the wake reports success, and the terminal simply has nothing.
    """
    _register_py_harness()

    async def run():
        down = _manager()
        try:
            _pinned_hold(down, "r1", str(tmp_path))
            assert down.queue_message("r1", "kept across the restart",
                                      by="thread") is True
            down.persist()
            down.flush_persist()
        finally:
            await down.shutdown_all()

        up = _manager()
        up.resumable = lambda _s: True
        try:
            assert up.restore_all() == []
            # The record is still a pinned hold, and the block is still owed:
            # it is on no terminal yet, because no wake has happened.
            assert up.hold_pinned("r1"), "the pin did not survive the restart"
            assert [r["text"] for r in thread_notices.pending("r1")] == [
                "kept across the restart"]
            assert up._wake_messages == {}

            app = build_app(up, "sekrit", started_at=0.0)
            client = TestClient(TestServer(app))
            await client.start_server()
            headers = {"Authorization": "Bearer sekrit"}
            try:
                r = await client.post("/api/sessions/r1/wake", headers=headers)
                assert r.status == 200, await r.text()
                assert (await r.json())["woken"] is True
                woken = up.get("r1")
                await _wait_screen(woken, "echo:kept across the restart")
                text = await _screen_text(woken)
                # Exactly once: a second read of the journal types it again.
                assert text.count("echo:kept across the restart") == 1, text
                assert thread_notices.pending("r1") == []
            finally:
                await client.close()
        finally:
            for s in list(up.list()):
                await s.shutdown()

    asyncio.run(run())


def test_a_block_typed_before_the_restart_is_not_typed_again(home, tmp_path):
    """The other half: no duplicate after the daemon comes back.

    ``thread_notices.flush`` writes ``sent`` after the typing, so a daemon
    that dies between the two types the block once more on the next launch
    (the deliberate choice: losing it is worse). What must not happen is a
    block that was *settled* before the restart coming back because the
    journal was re-read as a fresh queue.
    """
    _register_py_harness()

    async def run():
        down = _manager()
        try:
            _pinned_hold(down, "r2", str(tmp_path))
            assert down.queue_message("r2", "typed before the restart",
                                      by="thread") is True
            assert down.queue_message("r2", "still waiting", by="thread") is True
            # The first block is typed and settled, the second is not: this
            # is the state a restart can land in mid-flush. ``_settle`` is
            # what :func:`thread_notices.flush` calls after a typing.
            rows = thread_notices.pending("r2")
            thread_notices._settle("r2", rows[0]["notice"], "notice_sent",
                                   "sent", rows[0]["text"])
            down.persist()
            down.flush_persist()
        finally:
            await down.shutdown_all()

        up = _manager()
        up.resumable = lambda _s: True
        try:
            assert up.restore_all() == []
            owed = [r["text"] for r in thread_notices.pending("r2")]
            assert owed == ["still waiting"], owed
            app = build_app(up, "sekrit", started_at=0.0)
            client = TestClient(TestServer(app))
            await client.start_server()
            headers = {"Authorization": "Bearer sekrit"}
            try:
                r = await client.post("/api/sessions/r2/wake", headers=headers)
                assert r.status == 200, await r.text()
                woken = up.get("r2")
                await _wait_screen(woken, "echo:still waiting")
                text = await _screen_text(woken)
                assert text.count("echo:still waiting") == 1, text
                assert "typed before the restart" not in text, text
            finally:
                await client.close()
        finally:
            for s in list(up.list()):
                await s.shutdown()

    asyncio.run(run())


def test_the_hold_being_dropped_settles_what_it_kept(home, tmp_path):
    """A hold ended for real must not leak its blocks into a later wake.

    ``unhold`` is the operator ending a held record. The journal is a file
    and outlives the record, so a block kept for that hold would be typed
    into any later session of the same name -- the loss this queue prevents,
    inverted. Only the blocks a pinned hold kept are settled; a notice
    queued for an exited session keeps its own contract.
    """
    mgr = _manager()
    add_dead(mgr, "dropped1", held_at=HELD_AT, hold_pinned_at=HELD_AT)
    assert mgr.queue_message("dropped1", "kept for the person", by="thread") is True
    assert thread_notices.queue("dropped1", "t1:m1", "a thread notice") is True

    assert mgr.unhold("dropped1") is True
    assert [r["text"] for r in thread_notices.pending("dropped1")] == [
        "a thread notice"], "the exited-session notice was settled with the hold"


def test_clearing_the_record_settles_what_its_hold_kept(home, tmp_path):
    """``clear()`` is the third way a held record goes away, and it leaked.

    ``remove`` and ``archive`` reach ``unhold``, which settles the blocks a
    pinned hold kept. ``clear`` deletes the record from the dict directly, so
    before this the journal kept them queued — and a hand-given name may be
    reused (``_reserve``: a cleared session's directory does not stop a person
    from reusing their own name), so the next session of that name would have
    its launch hook type in a block nothing meant for it. Found in review
    (s7540-a, th-a1531e m-98a0e17b) with a reproduction against the real
    manager.
    """
    mgr = _manager()
    add_dead(mgr, "cleared1", held_at=HELD_AT, hold_pinned_at=HELD_AT)
    assert mgr.queue_message("cleared1", "kept for the person", by="thread") is True
    assert thread_notices.queue("cleared1", "t1:m1", "a thread notice") is True
    assert len(thread_notices.pending("cleared1")) == 2

    assert mgr.clear() == ["cleared1"]
    # The hold's block is settled; the exited-session notice keeps its own
    # contract, as it does through ``unhold``.
    assert [r["text"] for r in thread_notices.pending("cleared1")] == [
        "a thread notice"], "the hold's block survived a clear"


def test_clear_with_logs_takes_the_journal_with_the_directory(home, tmp_path):
    """``logs=True`` removes the session directory, journal included."""
    mgr = _manager()
    add_dead(mgr, "cleared2", held_at=HELD_AT, hold_pinned_at=HELD_AT)
    assert mgr.queue_message("cleared2", "kept for the person", by="thread") is True
    assert thread_notices.path("cleared2").exists()

    assert mgr.clear(logs=True) == ["cleared2"]
    assert not thread_notices.path("cleared2").exists()


def test_the_mesh_pass_leaves_a_pinned_recipient_held(home, tmp_path):
    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "meshes")
        mesh = mm.create("sleepy")
        for handle in ("carol", "bob"):
            mesh.members[handle] = mesh_mod.Member(handle, handle)
        add_dead(mgr, "bob", held_at=HELD_AT, hold_pinned_at=HELD_AT)
        woken = []
        real = mgr.wake_async

        async def spy(name, **kw):
            woken.append(kw.get("by"))
            return await real(name, **kw)

        mgr.wake_async = spy
        mm._send_core(mesh, "carol", "bob", "are you there", type="ask")
        await mm._deliver_to(mesh, mesh.members["bob"])
        await asyncio.sleep(0.05)
        assert woken == []
        assert mgr.get("bob").exited and mgr.get("bob").held_at
        assert len(mesh.pending("bob")) == 1  # kept for after a manual wake

    asyncio.run(run())


def test_pin_by_api_single_and_bulk(home, tmp_path):
    """The py harness cannot reopen its conversation, so a plain hold is
    refused (400); a pinned hold skips that check. Exited held and delayed
    records are pinned in place; killed ones are skipped."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        app = build_app(mgr, "sekrit", started_at=0.0)
        client = TestClient(TestServer(app))
        await client.start_server()
        headers = {"Authorization": "Bearer sekrit"}
        try:
            for name in ("a0", "a1", "a2"):
                s = mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path)))
                await _wait_screen(s, "READY")
            add_dead(mgr, "held", held_at=HELD_AT)
            add_dead(mgr, "queued", held_at=HELD_AT, delayed_at=HELD_AT)
            mgr.restore_queue.append("queued")
            add_dead(mgr, "killed")

            r = await client.post("/api/sessions/a0/hold", headers=headers)
            assert r.status == 400
            r = await client.post("/api/sessions/a0/hold?pin=1", headers=headers)
            assert r.status == 200, await r.text()
            assert (await r.json())["pinned"] is True
            await mgr.get("a0").wait_for("exited", timeout=10.0, threshold=0.5)
            assert mgr.hold_pinned("a0")

            r = await client.post("/api/sessions/hold-pinned", headers=headers, json={
                "names": ["a1", "a2", "held", "queued", "killed", "nobody", "a1"]})
            assert r.status == 200, await r.text()
            body = await r.json()
            assert {key: body[key] for key in
                    ("held", "pinned", "skipped", "missing", "errors")} == {
                "held": ["a1", "a2"], "pinned": ["held", "queued"],
                "skipped": ["killed"], "missing": ["nobody"], "errors": []}
            for name in ("a1", "a2"):
                await mgr.get(name).wait_for("exited", timeout=10.0, threshold=0.5)
                assert mgr.hold_pinned(name)
            assert mgr.get("queued").delayed_at is None
            assert "queued" not in mgr.restore_queue
            assert mgr.get("killed").held_at is None

            # a viewer attaching does not wake it
            ws = await client.ws_connect("/api/sessions/a1/ws", headers=headers)
            try:
                init = json.loads((await ws.receive()).data)
                assert init["type"] == "init" and init["exited"] is True
            finally:
                await ws.close()
            assert mgr.get("a1").exited

            # the wake route does, and the new incarnation carries no pin
            r = await client.post("/api/sessions/a1/wake", headers=headers)
            body = await r.json()
            assert body["woken"] is True and body["status"] != "exited"
            assert mgr.get("a1").hold_pinned_at is None
            assert not mgr.hold_pinned("a1")

            r = await client.post("/api/sessions/hold-pinned", headers=headers,
                                  json={"names": "a2"})
            assert r.status == 400
        finally:
            for s in list(mgr.list()):
                await s.shutdown()
            await client.close()

    asyncio.run(run())


class _Client:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def post(self, path, body=None, **kw):
        self.calls.append((path, body))
        return self.reply


def test_cli_hold_pin_and_names_file(monkeypatch, capsys, tmp_path):
    client = _Client({"name": "s1", "held_at": HELD_AT, "pinned": True})
    monkeypatch.setattr(cli_sessions.daemon_client, "ensure_running", lambda: client)
    ns = cli_sessions.argparse.Namespace(session="s1", session_t=None, force=False,
                                         pin=True, names_file=None, wake=False)
    assert cli_sessions._cmd_hold_dispatch(ns) == 0
    assert client.calls == [("/api/sessions/s1/hold?pin=1", None)]
    assert "pinned hold" in capsys.readouterr().out

    names = tmp_path / "names.txt"
    names.write_text("# woken\ns1\n\ns2\n", encoding="utf-8")
    client = _Client({"held": ["s1"], "pinned": ["s2"], "skipped": [], "missing": [],
                      "errors": []})
    monkeypatch.setattr(cli_sessions.daemon_client, "ensure_running", lambda: client)
    ns = cli_sessions.argparse.Namespace(session=None, session_t=None, force=False,
                                         pin=True, names_file=str(names), wake=False)
    assert cli_sessions._cmd_hold_dispatch(ns) == 0
    assert client.calls == [("/api/sessions/hold-pinned",
                             {"names": ["s1", "s2"], "force": False})]
    out = capsys.readouterr().out
    assert "held: 1" in out and "pinned: 1" in out

    ns.pin = False
    assert cli_sessions._cmd_hold_dispatch(ns) == 2
