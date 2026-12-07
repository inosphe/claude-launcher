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
import fcntl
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


def test_window_work_moved_off_the_loop_keeps_the_loops_short_lock_wait(tmp_path):
    """A worker running window work for the loop (``window.off_loop``) holds
    the thread lock the loop's window calls queue on, so a peer holding the
    state lock costs it ``LOOP_LOCK_WAIT``, as it would on the loop."""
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
