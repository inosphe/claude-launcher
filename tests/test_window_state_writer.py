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
    """A burst of decisions coalesces to the last state (last write wins).

    Two locked sections no longer overlap -- the second waits for the first
    one's write, which is the point of the lock handover -- so the burst this
    pins is the one inside a section: several saves with one write pending.
    """

    written = []
    gate = threading.Event()
    taken = threading.Event()

    def write(text):
        if not taken.is_set():
            taken.set()
            gate.wait(5)
        written.append(text)

    writer = window_mod._StateWriter(write)
    writer.start()
    try:
        writer.submit("first")
        assert taken.wait(5), "the writer never took the first document"
        writer.submit("second")
        writer.submit("third")  # replaces "second" before it is written
        gate.set()
        assert writer.flush(5)
    finally:
        writer.close(2)
    assert written == ["first", "third"]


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


def test_another_instance_decides_only_after_the_write_lands(tmp_path):
    """The state lock outlives the write (claunch-afmzw).

    Two managers on one state path are two daemons on one machine: the lock
    makes one decision at a time true across them. A write that is still on
    its way to the file must keep the lock, or the second instance decides
    from a document missing the first instance's grant.
    """

    async def run():
        a, b = _make(tmp_path), _make(tmp_path)
        a.start()
        b.start()
        try:
            first = await a.acquire("sweep", session="a", pid=os.getpid())
            assert first["granted"]
            second = await b.acquire("sweep", session="b", pid=os.getpid())
            assert not second.get("granted"), "two instances both took the sweep"
            doc = json.loads((tmp_path / "window.json").read_text(encoding="utf-8"))
            assert [h["session"] for h in doc["holders"]] == ["a"]
        finally:
            a.close(2)
            b.close(2)

    asyncio.run(run())


def test_a_failed_write_still_releases_the_state_lock(tmp_path):
    """A write that dies must not keep the machine's lock held (claunch-we4h7).

    The writer releases the handed-over lock in a ``finally``; a lock left
    behind by a failed write would block every daemon instance.
    """

    async def run():
        a, b = _make(tmp_path), _make(tmp_path)

        def boom(text):
            raise OSError("disk went away")

        a._state_writer._write = boom
        a.start()
        b.start()
        try:
            first = await a.acquire("sweep", session="a", pid=os.getpid())
            assert first["granted"]
            assert a.flush(5)  # the failed write is over, not pending
            began = time.monotonic()
            second = await b.acquire("sweep", session="b", pid=os.getpid())
            held = time.monotonic() - began
            # Not waiting out LOOP_LOCK_WAIT is the proof: the lock went back.
            assert held < 0.4, f"b waited {held:.2f}s on a lock nobody holds"
            assert second.get("granted")
        finally:
            a.close(2)
            b.close(2)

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


def test_two_intervals_in_one_manager_share_the_state_lock(tmp_path):
    """One daemon's next interval serializes with its own handed-over write.

    The lock keeps travelling with the write inside one process too
    (claunch-we4h7.1): the interval that saved hands the lock to the writer
    and gets it back only after the last pending text has landed, so a second
    interval -- same manager, same process -- must wait for that release. The
    assertion is the order (both decisions in the file, first one first), not
    the duration: a time bound would move with the machine's load.
    """

    async def run():
        w = _make(tmp_path, caps=(1, 2))
        gate = threading.Event()

        def held_write(text: str) -> None:
            gate.wait(5)
            w._write_state_text(text)

        w._state_writer._write = held_write
        w.start()
        try:
            first = await w.acquire("targeted", session="a", pid=os.getpid())
            assert first["granted"]
            # The interval handed the lock to the writer; nothing released it.
            assert w._state_writer._release, "the lock did not travel with the write"
            path = tmp_path / "window.json"
            before = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            assert "a" not in [h["session"] for h in before.get("holders", [])], (
                "the first decision was on disk before its write landed"
            )

            gate.set()
            assert w.flush(5)
            assert w._state_writer._release == [], "the writer did not release the lock"

            second = await w.acquire("targeted", session="b", pid=os.getpid())
            assert second["granted"]
            assert w.flush(5)
            doc = json.loads(path.read_text(encoding="utf-8"))
            assert [h["session"] for h in doc["holders"]] == ["a", "b"]
        finally:
            gate.set()
            w.close(2)

    asyncio.run(run())
