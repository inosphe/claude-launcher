"""The window state file is written off the event loop (claunch-we4h7).

On 2026-12-02 the daemon's event loop sat in ``tempfile.mkstemp`` for 13.879 s
while ``WindowManager._save`` rewrote the window state on a report. This module
pins the split that removes it: the loop builds the document and hands it to
one writer thread, a newer document replaces one still waiting (last write
wins), a shutdown flushes what is pending, and a failed write stays a log line
rather than a failed grant.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time

from claude_launcher.daemon import window as window_mod
from claude_launcher.daemon.window import WindowManager


def _make(tmp_path, caps=(1, 0), **limits) -> WindowManager:
    limits.setdefault("lane_targeted", 0)
    limits.setdefault("lane_sweep", 0)
    shape = dict(window_mod.DEFAULT_LIMITS, **limits)
    return WindowManager(
        None,
        caps=lambda: caps,
        limits=lambda: shape,
        state_path=tmp_path / "window.json",
    )


def _blocking_write(manager, gate: threading.Event, calls=None):
    """A write that keeps the writer thread off the disk until ``gate``."""

    def write(text: str) -> None:
        gate.wait(5)
        if calls is not None:
            calls.append(json.loads(text))
        manager._write_state_text(text)

    return write


def test_a_slow_write_does_not_hold_the_caller(tmp_path):
    """The grant returns before the disk does: that is the whole fix."""

    async def run():
        w = _make(tmp_path)
        gate = threading.Event()
        w._state_writer._write = _blocking_write(w, gate)
        w.start()
        began = time.monotonic()
        w._save()  # the synchronous part of a save, on the calling thread
        held = time.monotonic() - began
        try:
            # Before the fix this call waited for the slow write to finish.
            assert held < 0.1, f"the save held the caller for {held:.3f}s"
        finally:
            gate.set()
            assert w.flush(5)

    asyncio.run(run())


def test_the_newest_document_is_the_one_written(tmp_path):
    """A burst of decisions coalesces to the last state (last write wins)."""

    async def run():
        w = _make(tmp_path)
        gate = threading.Event()
        calls = []
        w._state_writer._write = _blocking_write(w, gate, calls)
        w.start()
        await w.acquire("sweep", session="a", pid=os.getpid())
        # The release's document arrives while the grant's write is stuck.
        w.release_session("a")
        gate.set()
        assert w.flush(5)
        assert calls, "no write landed"
        # The newest document (no holders) is the one that stays.
        assert calls[-1]["holders"] == []

    asyncio.run(run())


def test_close_flushes_what_is_pending(tmp_path):
    """Shutdown does not leave the file a decision behind."""

    async def run():
        w = _make(tmp_path)
        gate = threading.Event()
        w._state_writer._write = _blocking_write(w, gate)
        w.start()
        grant = await w.acquire("sweep", session="a", pid=os.getpid())
        gate.set()
        w.close(timeout=5)
        doc = json.loads((tmp_path / "window.json").read_text(encoding="utf-8"))
        assert [h["grant_id"] for h in doc["holders"]] == [grant["grant_id"]]

    asyncio.run(run())


def test_a_failed_write_stays_a_log_line_not_a_failed_grant(tmp_path, monkeypatch):
    """``_saved_ok`` keeps its old meaning: the operation still succeeds."""

    async def run():
        w = _make(tmp_path)
        w.start()

        def boom(path):
            raise OSError("disk full")

        monkeypatch.setattr(window_mod.atomic, "scratch", boom)
        grant = await w.acquire("sweep", session="a", pid=os.getpid())
        assert grant["granted"]
        assert w.flush(5)
        assert w._saved_ok is False

    asyncio.run(run())


def test_before_start_the_write_is_inline(tmp_path):
    """A test that drives the manager directly still sees the file at once."""

    async def run():
        w = _make(tmp_path)  # no start()
        grant = await w.acquire("sweep", session="a", pid=os.getpid())
        doc = json.loads((tmp_path / "window.json").read_text(encoding="utf-8"))
        assert [h["grant_id"] for h in doc["holders"]] == [grant["grant_id"]]

    asyncio.run(run())


def test_a_pending_save_is_not_rolled_back_by_a_load(tmp_path):
    """Loading an older file while a newer save is in flight would lose it."""

    async def run():
        w = _make(tmp_path)
        w.start()
        first = await w.acquire("sweep", session="a", pid=os.getpid())
        assert w.flush(5)  # the file now holds [first]

        gate = threading.Event()
        w._state_writer._write = _blocking_write(w, gate)
        # The release is the new memory state; its save is held on the gate.
        w.release_session("a")
        # ``status`` is @_shared, so it runs _load under the lock. The pending
        # save must keep it from reading the older file ([first]) into memory.
        holders = [h["grant_id"] for h in w.status()["holders"]]
        try:
            assert holders == []
            assert first["grant_id"] not in holders
        finally:
            gate.set()
            assert w.flush(5)

    asyncio.run(run())
