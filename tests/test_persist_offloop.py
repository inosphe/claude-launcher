"""The registry write runs off the event loop, and the last snapshot stays.

``SessionManager.persist`` rewrote the registry -- the diff, ``json.dumps``
and the sqlite commit of a table that reached 40MB -- on the event loop, at
0.3-1.5s a call; the stall sampler caught it at 2.3s (a hold) and 1.5s (a
session exit) (claunch-4p0st.4). The snapshot is still built on the loop; the
write runs on one worker thread. A write may now finish after a newer one
made on another thread (the model-reconcile clock persists from a worker),
so each snapshot is numbered and an older one never overwrites a newer one
(the ordering claunch-dgnv.1.1 depends on).
"""

from __future__ import annotations

import asyncio
import threading

from claude_launcher.daemon import db
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager


def _manager_with(names):
    db.open_default().save(
        [
            {
                "def": SessionDef(name=n, harness="py").to_dict(),
                "was_running": False,
                "exit_code": 0,
            }
            for n in names
        ],
        prune=True,
        allow_empty=True,
    )
    mgr = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=True)
    mgr.restore_all()
    assert set(mgr._sessions) == set(names)
    return mgr


def _archived_on_disk(name):
    for entry in db.open_default().load_all():
        if entry["def"]["name"] == name:
            return entry.get("archived_at")
    raise AssertionError(f"{name} not on disk")


def test_a_loop_side_persist_writes_on_a_worker_thread(home, monkeypatch):
    mgr = _manager_with(["a", "b"])
    saved_on = []
    real_save = mgr._store.save

    def spy(*args, **kwargs):
        saved_on.append(threading.get_ident())
        return real_save(*args, **kwargs)

    monkeypatch.setattr(mgr._store, "save", spy)
    hooks_on = []
    mgr.change_hooks.append(lambda: hooks_on.append(threading.get_ident()))

    async def run():
        mgr._sessions["a"].archived_at = "2026-11-13T00:00:00+00:00"
        mgr.persist()
        await asyncio.to_thread(mgr.flush_persist)
        await asyncio.sleep(0)  # the hooks are called back onto the loop
        return threading.get_ident()

    loop_thread = asyncio.run(run())
    calls = list(saved_on)
    assert len(calls) == 1
    assert calls[0] != loop_thread, "the registry was written on the event loop's thread"
    assert hooks_on == [loop_thread]
    assert _archived_on_disk("a") == "2026-11-13T00:00:00+00:00"


def test_an_older_snapshot_written_late_does_not_overwrite_a_newer_one(home):
    mgr = _manager_with(["a"])
    release = threading.Event()

    async def run():
        # Hold the worker so the loop's snapshot waits behind it.
        mgr._persist_executor = None
        mgr.persist()  # makes the executor; this first write lands at once
        await asyncio.to_thread(mgr.flush_persist)
        mgr._persist_executor.submit(release.wait)
        mgr._sessions["a"].archived_at = None
        mgr.persist()  # snapshot 2: not archived, queued behind the hold
        mgr._sessions["a"].archived_at = "2026-11-13T01:00:00+00:00"
        # snapshot 3, from a thread with no loop (as the model-reconcile
        # clock does): written there and then
        worker = threading.Thread(target=mgr.persist)
        worker.start()
        await asyncio.to_thread(worker.join)
        assert _archived_on_disk("a") == "2026-11-13T01:00:00+00:00"
        release.set()
        await asyncio.to_thread(mgr.flush_persist)

    asyncio.run(run())
    assert _archived_on_disk("a") == "2026-11-13T01:00:00+00:00"


def test_the_shutdown_persist_is_on_disk_when_it_returns(home):
    mgr = _manager_with(["a"])

    async def run():
        mgr.shutting_down = True
        mgr._sessions["a"].archived_at = "2026-11-13T02:00:00+00:00"
        mgr.persist()
        # No flush: the write that the next boot restores from is synchronous.
        return _archived_on_disk("a")

    assert asyncio.run(run()) == "2026-11-13T02:00:00+00:00"
    assert mgr._persist_executor is None


def test_a_failed_worker_write_still_runs_the_change_hooks_on_the_loop(home, monkeypatch):
    # The hooks announce the in-memory change, which happened whether or not
    # the save did: the synchronous path, and the write before the worker,
    # ran them after a failed save too (claunch-4p0st.4.1).
    import sqlite3

    mgr = _manager_with(["a"])

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(mgr._store, "save", broken)
    hooks_on = []
    mgr.change_hooks.append(lambda: hooks_on.append(threading.get_ident()))

    async def run():
        mgr._sessions["a"].archived_at = "2026-11-13T03:00:00+00:00"
        mgr.persist()
        await asyncio.to_thread(mgr.flush_persist)
        await asyncio.sleep(0)  # the hooks are called back onto the loop
        return threading.get_ident()

    loop_thread = asyncio.run(run())
    assert hooks_on == [loop_thread]
    assert _archived_on_disk("a") is None


def test_a_snapshot_skipped_for_a_newer_one_leaves_the_hooks_to_that_one(home):
    mgr = _manager_with(["a"])
    hooks = []
    mgr.change_hooks.append(lambda: hooks.append(1))

    async def run():
        mgr.persist()
        await asyncio.to_thread(mgr.flush_persist)
        await asyncio.sleep(0)
        assert hooks == [1]
        # A worker-side snapshot already on disk is newer than this one.
        mgr._persist_written_seq = mgr._persist_seq + 1
        mgr.persist()
        await asyncio.to_thread(mgr.flush_persist)
        await asyncio.sleep(0)

    asyncio.run(run())
    assert hooks == [1]
