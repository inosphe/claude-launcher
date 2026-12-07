"""The daemon's event loop keeps ticking while its file work is slow.

28 loop stalls of 5 s or more on a disk at 95-100 % use (claunch-lrt95.6)
had these on the loop thread in their stack samples: the cflow2 start's save,
the window state lock and file read (the reminder clock's scan, the pool
scheduler's cleanup), the session-opening marks, the notice store's save and
the launch preparation. Each now runs on a worker.

Every test here makes one of those calls take ``SLOW`` seconds and measures
the loop's largest lag with a 10 ms ticker while the daemon-side coroutine
that makes the call runs. On the loop the lag would be ``SLOW`` or more; on a
worker it stays under ``LAG_LIMIT``. Reverting one site's move makes its
test fail.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from claude_launcher import atomic
from claude_launcher.cflow2 import layers
from claude_launcher.cflow2.store import RunStore
from claude_launcher.daemon import cflow2_web, notice_sync, onboard, pool_scheduler
from claude_launcher.daemon import session_opening
from claude_launcher.daemon import window as window_mod
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager

#: How long a slowed file call takes.
SLOW = 0.5
#: The largest loop lag a test accepts while a slowed call runs.
LAG_LIMIT = 0.2

PICK = """\
cflow: 2
name: pick
description: one step
nodes:
  a: {title: Step A, prompt: do a}
body:
  seq: [a]
"""


async def _max_lag(work):
    """Run ``work`` (an awaitable) with a 10 ms ticker; the ticker's largest
    lateness and ``work``'s result."""
    lags = []
    done = asyncio.Event()

    async def tick():
        while not done.is_set():
            t0 = time.monotonic()
            await asyncio.sleep(0.01)
            lags.append(time.monotonic() - t0 - 0.01)

    ticker = asyncio.ensure_future(tick())
    await asyncio.sleep(0.03)
    try:
        result = await work
    finally:
        done.set()
        await ticker
    return max(lags), result


def _slowed(real):
    def slow(*args, **kwargs):
        time.sleep(SLOW)
        return real(*args, **kwargs)

    return slow


@pytest.fixture
def proj(home, tmp_path, monkeypatch):
    d = tmp_path / "proj"
    v2 = d / ".claunch" / "workflows" / "v2"
    v2.mkdir(parents=True)
    (v2 / "pick.yaml").write_text(PICK, encoding="utf-8")
    monkeypatch.setattr(layers, "package_dir", lambda: tmp_path / "no-package-v2")
    monkeypatch.setattr(cflow2_web, "_LISTS", {})
    monkeypatch.setattr(cflow2_web, "_DEFS", {})
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.chdir(d)
    return d


def test_a_slow_cflow2_save_does_not_hold_the_loop(proj, monkeypatch):
    chart = layers.load("pick", str(proj))
    monkeypatch.setattr(RunStore, "commit", _slowed(RunStore.commit))

    async def go():
        return await _max_lag(cflow2_web.start_run_async(
            chart, cwd=str(proj), scope="w1", caps={}))

    lag, out = asyncio.run(go())
    assert out["status"] == "running"
    assert lag < LAG_LIMIT, f"loop lag {lag:.3f}s during a {SLOW}s save"


class _OpeningSession:
    def __init__(self, name):
        self.sdef = SessionDef(name=name)
        self.argv = ()
        self.exited = False
        self.delivered = []

    def status(self):
        return "idle"

    async def deliver(self, text, *, before=None):
        if before is not None:
            await before()
        self.delivered.append(text() if callable(text) else text)
        return True


def test_slow_opening_marks_do_not_hold_the_loop(home, monkeypatch):
    """The owed mark is on disk when ``open_with_async`` returns, and the
    attempted and landed marks follow the delivery: all three are slow
    writes, none of them on the loop."""
    session_opening.record("op1", "opening task")  # the create records it first
    monkeypatch.setattr(atomic, "replace", _slowed(atomic.replace))
    session = _OpeningSession("op1")

    async def go():
        async def opening():
            await onboard.open_with_async(session, "opening task")
            assert session_opening.owed("op1") is not None
            while not session.delivered or session_opening.owed("op1") is not None:
                await asyncio.sleep(0.02)

        return await _max_lag(asyncio.wait_for(opening(), 20))

    lag, _ = asyncio.run(go())
    assert session.delivered == ["opening task"]
    assert lag < LAG_LIMIT, f"loop lag {lag:.3f}s during {SLOW}s opening marks"


def test_a_slow_notice_save_does_not_hold_the_sync_route(home):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    class SlowStore:
        def sync(self, body):
            time.sleep(SLOW)
            return {"epoch": "e", "seq": 1, "changes": [], "conflicts": [],
                    "standing": []}

    async def go():
        app = web.Application()
        notice_sync.install(app, SlowStore())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            async def post():
                resp = await client.post("/api/notices/sync", json={"since": 0})
                return resp.status

            return await _max_lag(post())
        finally:
            await client.close()

    lag, status = asyncio.run(go())
    assert status == 200
    assert lag < LAG_LIMIT, f"loop lag {lag:.3f}s during a {SLOW}s notice save"


def test_a_slow_window_scan_does_not_hold_the_reminder_clock(home):
    scanned = threading.Event()

    def slow_status():
        time.sleep(SLOW)
        scanned.set()
        return {"holders": [], "instance": ""}

    window = SimpleNamespace(reap_exited=lambda: time.sleep(SLOW) or [],
                             status=slow_status)
    clock = window_mod.WindowReminderClock(SimpleNamespace(), window, poll=0.01)

    async def go():
        clock.start()
        try:
            async def until_scanned():
                while not scanned.is_set():
                    await asyncio.sleep(0.02)

            return await _max_lag(asyncio.wait_for(until_scanned(), 10))
        finally:
            await clock.shutdown()

    lag, _ = asyncio.run(go())
    assert lag < LAG_LIMIT, f"loop lag {lag:.3f}s during a {2 * SLOW}s window scan"


def test_a_slow_window_read_does_not_hold_the_scheduler_cleanup():
    sched = pool_scheduler.PoolScheduler.__new__(pool_scheduler.PoolScheduler)
    dropped = []

    async def nothing():
        return None

    async def drop_local(entries):
        dropped.append(entries)

    sched._cleaning = None
    sched.window = SimpleNamespace(
        borrowable=lambda: time.sleep(SLOW) or [{"grant_id": "g1"}])
    sched._collect = nothing
    sched._drop_local = drop_local
    sched.clock = lambda: 0.0
    sched._swept_at = 0.0
    sched.config = lambda: {"ref_sweep": 1e9}

    lag, _ = asyncio.run(_max_lag(sched.cleanup_once()))
    assert dropped == [{"g1": {"grant_id": "g1"}}]
    assert lag < LAG_LIMIT, f"loop lag {lag:.3f}s during a {SLOW}s window read"


def test_a_slow_launch_preparation_does_not_hold_the_loop():
    """The preparation (MCP entry, VM-only hook mark, a routed session's shim
    start and port probes) runs before the spawn, off the loop."""
    order = []

    async def start_async(*args):
        order.append("spawn")

    session = SimpleNamespace(sdef=SessionDef(name="l1"), start_async=start_async)

    def prepare(sess, *, restoring, opening):
        time.sleep(SLOW)
        order.append("prepare")
        return ["argv"], {}, "/", None, None

    stub = SimpleNamespace(
        _admit_launch=lambda *a: None,
        _prepare_launch=prepare,
        _launched=lambda sess, *a, **kw: sess,
        _launch_disk_writes=lambda sess: None,
        _run_change_hooks=lambda: None,
    )

    lag, launched = asyncio.run(_max_lag(SessionManager.launch_async(stub, session)))
    assert launched is session
    assert order == ["prepare", "spawn"]
    assert lag < LAG_LIMIT, f"loop lag {lag:.3f}s during a {SLOW}s launch preparation"


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl.flock is POSIX-only")
def test_window_work_moved_off_the_loop_keeps_the_loops_short_lock_wait(tmp_path):
    """A worker running window work for the loop (``window.off_loop``) holds
    the thread lock the loop's window calls queue on, so a peer holding the
    state lock costs it ``LOOP_LOCK_WAIT``, as it would on the loop."""
    import fcntl

    w = window_mod.WindowManager(None, state_path=tmp_path / "window.json", cores=32)
    w.status()  # the lock file exists
    peer = open(tmp_path / "window.lock", "a+b")
    fcntl.flock(peer.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        async def go():
            t0 = time.monotonic()
            await asyncio.to_thread(window_mod.off_loop, w.status)
            return time.monotonic() - t0

        took = asyncio.run(go())
    finally:
        peer.close()
    assert took < window_mod.LOOP_LOCK_WAIT + 1.5, (
        f"the off-loop window call waited {took:.1f}s for a held state lock")


# -- cflow watch subscriptions (claunch-lrt95.6.1) ---------------------------

class _WatchSession:
    def __init__(self, name, cwd):
        self.sdef = SimpleNamespace(name=name, cwd=str(cwd), parent=None)
        self.exited = False
        self.created_at = None

    def queue_delivery(self, text, on_done=None):
        if on_done is not None:
            on_done(True)
        return True


class _WatchManager:
    def __init__(self, names, cwd, children):
        self._sessions = {n: _WatchSession(n, cwd) for n in names}
        self._children = children

    def get(self, name):
        return self._sessions[name]

    def list(self):
        return list(self._sessions.values())

    def descendants(self, name):
        return list(self._children.get(name, []))

    def children(self, name):
        return list(self._children.get(name, []))


def _watch_board(home, tmp_path, monkeypatch, children):
    from claude_launcher.daemon import cflow_watch as board_mod

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    names = {"boss", *children.get("boss", [])}
    manager = _WatchManager(sorted(names), tmp_path, children)
    return board_mod.WatchBoard(manager, mesh=None, interval=1e9)


def test_a_slow_watch_save_does_not_hold_the_tick(home, tmp_path, monkeypatch):
    """The tick's save of a new auto child row is a slow write on the store
    thread, not on the loop."""
    from claude_launcher.daemon import loops

    board = _watch_board(home, tmp_path, monkeypatch, {"boss": ["kid"]})
    monkeypatch.setattr(loops, "save_watch", _slowed(loops.save_watch))

    async def go():
        board.start()
        try:
            return await _max_lag(board.tick())
        finally:
            await board.shutdown()

    lag, _ = asyncio.run(go())
    assert [r["target"] for r in loops.watch_rows("boss")] == ["kid"]
    assert lag < LAG_LIMIT, f"loop lag {lag:.3f}s during a {SLOW}s watch save"


def test_a_subscribe_during_a_slow_tick_save_is_not_lost(home, tmp_path, monkeypatch):
    """The lost update claunch-lrt95.6 hit: a tick read the rows, a subscribe
    saved a new one, and the tick's later write of what it had read dropped
    it. On the store thread the subscribe runs after the tick's write."""
    from claude_launcher.daemon import loops

    board = _watch_board(home, tmp_path, monkeypatch, {"boss": ["kid", "kid2"]})
    monkeypatch.setattr(board, "_children", lambda watcher: {"kid": str(tmp_path)})
    monkeypatch.setattr(loops, "save_watch", _slowed(loops.save_watch))

    async def go():
        board.start()
        try:
            tick = asyncio.ensure_future(board.tick())
            await asyncio.sleep(SLOW / 5)  # the tick is in its slow save now
            await board._store(board.subscribe, "boss", "kid2")
            await tick
        finally:
            await board.shutdown()

    asyncio.run(go())
    rows = {r["target"]: r for r in loops.watch_rows("boss")}
    assert set(rows) == {"kid", "kid2"}, rows
    assert rows["kid"].get("auto") and not rows["kid2"].get("auto")


def test_shutdown_writes_what_the_store_still_holds(home, tmp_path, monkeypatch):
    """A settled delivery queued on the store thread is on disk when the
    board's shutdown returns, and the shutdown does not wait past its bound."""
    from claude_launcher.daemon import cflow_watch as board_mod
    from claude_launcher.daemon import loops

    board = _watch_board(home, tmp_path, monkeypatch, {})
    monkeypatch.setattr(loops, "save_watch", _slowed(loops.save_watch))
    row = {"target": "kid", "cursor": "c1"}

    async def go():
        board.start()
        board._store_later(board._save, "boss", [row])
        t0 = time.monotonic()
        await asyncio.wait_for(board.shutdown(), board_mod.FLUSH_TIMEOUT)
        return time.monotonic() - t0

    took = asyncio.run(go())
    assert loops.watch_rows("boss") == [row]
    assert took < board_mod.FLUSH_TIMEOUT


def test_the_loop_ledger_and_the_watch_rows_do_not_drop_each_other(home, monkeypatch):
    """``loops`` and ``watch`` share one file; with the watch write on the
    store thread, two writers may meet. Each keeps the other's key."""
    from claude_launcher.daemon import loops

    real = loops._read_doc

    def slow_read(session):
        doc = real(session)
        time.sleep(0.2)  # both writers have read before either writes
        return doc

    monkeypatch.setattr(loops, "_read_doc", slow_read)
    a = threading.Thread(target=loops._save, args=("boss", [{"id": "l1"}]))
    b = threading.Thread(target=loops.save_watch, args=("boss", [{"target": "kid"}]))
    a.start()
    b.start()
    a.join(5)
    b.join(5)
    assert [r["id"] for r in loops._load("boss")] == ["l1"]
    assert [r["target"] for r in loops.watch_rows("boss")] == ["kid"]



def test_two_loop_writers_on_threads_keep_both_changes(home, monkeypatch):
    """The HTTP add/close run on worker threads while the mesh writes the
    same ledger from its ledger thread: each read-modify-write of ``loops`` holds the
    session lock from its read to its write, so neither drops the other."""
    from claude_launcher.daemon import loops

    kept = loops.add("boss", "resend to kid", key="resend:m:kid")
    real = loops._read_doc

    def slow_read(session):
        doc = real(session)
        time.sleep(0.2)  # both writers have read before either writes
        return doc

    monkeypatch.setattr(loops, "_read_doc", slow_read)
    a = threading.Thread(target=loops.add, args=("boss", "wait for ci"))
    b = threading.Thread(target=loops.close_key, args=("boss", "resend:m:kid"))
    a.start()
    b.start()
    a.join(5)
    b.join(5)
    rows = {r["what"]: r for r in loops._load("boss")}
    assert set(rows) == {"resend to kid", "wait for ci"}
    assert rows["resend to kid"]["id"] == kept["id"]
    assert rows["resend to kid"]["closed_at"]
    assert not rows["wait for ci"]["closed_at"]


# -- encodes moved off the loop in claunch-lrt95.6 ---------------------------

def _slow_dumps(monkeypatch):
    from claude_launcher.daemon import api

    monkeypatch.setattr(api, "_dumps", _slowed(api._dumps))


def _lag_of_get(app, path):
    from aiohttp.test_utils import TestClient, TestServer

    async def go():
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            async def get():
                resp = await client.get(path)
                return resp.status

            return await _max_lag(get())
        finally:
            await client.close()

    return asyncio.run(go())


def test_a_slow_gates_encode_does_not_hold_the_loop(monkeypatch):
    from aiohttp import web

    from claude_launcher.daemon import api

    class Gates:
        def rows(self, **kwargs):
            return [{"seq": 1, "session": "s"}]

        def meta(self, key):
            return None

    _slow_dumps(monkeypatch)
    app = web.Application()
    app["gates"] = Gates()
    app.router.add_get("/api/gates", api.h_gates)
    lag, status = _lag_of_get(app, "/api/gates")
    assert status == 200
    assert lag < LAG_LIMIT, f"loop lag {lag:.3f}s during a {SLOW}s gates encode"


def test_a_slow_shadows_encode_does_not_hold_the_loop(monkeypatch):
    from aiohttp import web

    from claude_launcher.daemon import api

    class Directory:
        async def list(self):
            return [{"machine": "m", "session": "s"}]

    mesh = SimpleNamespace(machine="here", relay_connected=lambda: False)
    _slow_dumps(monkeypatch)
    app = web.Application()
    app["mesh"] = mesh
    app["shadow"] = {"directory": Directory(), "mesh": mesh}
    app.router.add_get("/api/shadows", api.h_shadows_list)
    lag, status = _lag_of_get(app, "/api/shadows")
    assert status == 200
    assert lag < LAG_LIMIT, f"loop lag {lag:.3f}s during a {SLOW}s shadows encode"


def test_a_loop_add_and_close_wait_for_the_doc_lock_off_the_loop(home):
    """The cflow-watch store thread holds a session's doc lock through a slow
    watch save; the loop ledger's HTTP add/close wait for that lock, so they
    must not wait on the loop (claunch-lrt95.6.1 review)."""
    import threading

    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import api, loops

    app = web.Application()
    app["manager"] = SimpleNamespace(get=lambda name: object())
    app.router.add_post("/s/{name}/loops", api.h_session_loop_add)
    app.router.add_post("/s/{name}/loops/{loop}/close", api.h_session_loop_close)

    def hold(held):
        with loops._doc_lock("s"):
            held.set()
            time.sleep(SLOW)

    async def go():
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            async def call(method, path, body):
                held = threading.Event()
                threading.Thread(target=hold, args=(held,), daemon=True).start()
                await asyncio.to_thread(held.wait, 5)
                resp = await client.request(method, path, json=body)
                return resp.status, await resp.json()

            add_lag, (add_status, added) = await _max_lag(
                call("POST", "/s/s/loops", {"what": "wait for ci"}))
            loop_id = added["loop"]["id"]
            close_lag, (close_status, _) = await _max_lag(
                call("POST", f"/s/s/loops/{loop_id}/close", {}))
            return add_lag, add_status, close_lag, close_status
        finally:
            await client.close()

    add_lag, add_status, close_lag, close_status = asyncio.run(go())
    assert add_status == 200 and close_status == 200
    assert add_lag < LAG_LIMIT, f"loop lag {add_lag:.3f}s while add waited on the doc lock"
    assert close_lag < LAG_LIMIT, f"loop lag {close_lag:.3f}s while close waited on the doc lock"


# -- the mesh's loop-ledger writes (claunch-lrt95.6.1.1) ---------------------

async def _team(tmp_path):
    """A mesh ``team`` of lead (s1) and w1 (s2) whose lead takes one message."""
    import sys

    from claude_launcher import store
    from claude_launcher.daemon.mesh import MeshManager

    store.update(lambda doc: doc.update(
        {"harnesses": {"py": {"command": [sys.executable, "-c", "pass"]}}}))
    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    mm = MeshManager(mgr, root=tmp_path / "mesh")
    mm.create("team")
    for name in ("s1", "s2"):
        mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path)))
    await mm.join("team", "s1", handle="lead")
    await mm.join("team", "s2", handle="w1")
    mm.set_policy("team", {"backpressure": {"inbox_max": 1, "retry_after": 45.0}})
    await mm.send("team", "w1", "lead", "report 0")  # lead's inbox is now full
    return mm


async def _refused_then_delivered(mm, before=None):
    """Lag of a refused send (a re-send loop is added on s2's ledger) and of
    the send that lands after the door opens (that loop is closed); ``before``
    runs ahead of each send."""
    from claude_launcher.daemon import loops
    from claude_launcher.daemon.mesh import MeshBusy

    async def refused():
        if before:
            await before()
        with pytest.raises(MeshBusy):
            await mm.send("team", "w1", "lead", "assignment: claunch-x.1")

    refused_lag, _ = await _max_lag(refused())
    rows = loops.open_entries("s2")  # the send answered after its write
    assert [r["key"] for r in rows] == [loops.resend_key("team", "lead")]

    mm.set_policy("team", {"backpressure": {"inbox_max": 0}})

    async def delivered():
        if before:
            await before()
        await mm.send("team", "w1", "lead", "assignment, delivered")

    delivered_lag, _ = await _max_lag(delivered())
    assert loops.open_entries("s2") == []
    assert loops.all_entries("s2")[0]["closed_at"]
    return refused_lag, delivered_lag


def test_a_slow_ledger_file_does_not_hold_the_mesh_send(home, tmp_path, monkeypatch):
    """The re-send loop a bounced send records, and the close of it by the
    send that lands, read and write the sender's ``loops.json``; on a slow
    disk that must not stall the loop the send runs on."""
    from claude_launcher.daemon import loops

    async def go():
        mm = await _team(tmp_path)
        monkeypatch.setattr(loops, "_read_doc", _slowed(loops._read_doc))
        monkeypatch.setattr(loops, "_write_doc", _slowed(loops._write_doc))
        return await _refused_then_delivered(mm)

    refused_lag, delivered_lag = asyncio.run(go())
    assert refused_lag < LAG_LIMIT, f"loop lag {refused_lag:.3f}s, refused send"
    assert delivered_lag < LAG_LIMIT, f"loop lag {delivered_lag:.3f}s, delivered send"


def test_a_held_ledger_lock_does_not_hold_the_mesh_send(home, tmp_path):
    """The cflow-watch store thread holds a session's doc lock through a slow
    watch save; the mesh's ledger writes for that session wait for the lock
    off the loop."""
    from claude_launcher.daemon import loops

    def hold(held):
        with loops._doc_lock("s2"):
            held.set()
            time.sleep(SLOW)

    async def before():
        held = threading.Event()
        threading.Thread(target=hold, args=(held,), daemon=True).start()
        await asyncio.to_thread(held.wait, 5)

    async def go():
        mm = await _team(tmp_path)
        return await _refused_then_delivered(mm, before)

    refused_lag, delivered_lag = asyncio.run(go())
    assert refused_lag < LAG_LIMIT, f"loop lag {refused_lag:.3f}s, refused send"
    assert delivered_lag < LAG_LIMIT, f"loop lag {delivered_lag:.3f}s, delivered send"
