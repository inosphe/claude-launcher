"""The mesh definition file is written off the event loop (claunch-noib2).

A ``/peer/mesh/sync`` that carries the roster rewrote the whole ``mesh.json``
where the sync ran, and the loop thread was sampled inside ``mkstemp`` and
``write_text`` for 3.578 s at 12:32:38 on 2026-12-02 -- every request and
terminal socket waiting on one file write. These tests pin the contract the
move has to keep, not the thread it happens to use:

* the caller returns before the write completes;
* the newest document for a path wins, and older ones are dropped;
* a reader never sees a partial file;
* ``flush`` (and a shutdown, a retire, a re-key) waits for what is pending;
* without a started manager -- a boot, most of the suite -- the write still
  happens inside the call, as it always did.

The other two moves on the same path have their own files: the request body
and roster build (``test_mesh_sync_offloop.py``) and the cursor journal use
(``test_mesh_cursor_journal.py``).
"""

from __future__ import annotations

import asyncio
import json
import threading
import time

from claude_launcher import atomic
from claude_launcher.daemon import mesh_defs
from claude_launcher.daemon.mesh import MeshManager
from claude_launcher.daemon.manager import SessionManager


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=False)


class BlockedWrite:
    """A definition write that waits until the test releases it."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.calls = []

    def __call__(self, path, text) -> None:
        self.calls.append((str(path), text))
        assert self.release.wait(10), "the test never released the write"
        mesh_defs.write_def(path, text)


def _started(write) -> mesh_defs.DefWriter:
    writer = mesh_defs.DefWriter(write)
    writer.start()
    return writer


def _until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition did not hold within the timeout")


def test_the_caller_returns_before_the_write_finishes(tmp_path):
    blocked = BlockedWrite()
    writer = _started(blocked)
    try:
        target = tmp_path / "m" / "mesh.json"
        started = time.monotonic()
        writer.submit(target, '{"n": 1}')
        assert time.monotonic() - started < 1.0
        _until(lambda: blocked.calls)          # the worker has it now
        assert not target.exists()             # ... and has not finished it
        assert writer.flush(timeout=0.05) is False
        blocked.release.set()
        assert writer.flush(timeout=10) is True
        assert json.loads(target.read_text("utf-8")) == {"n": 1}
    finally:
        blocked.release.set()
        writer.close()


def test_the_newest_text_for_one_path_wins(tmp_path):
    blocked = BlockedWrite()
    writer = _started(blocked)
    try:
        target = tmp_path / "mesh.json"
        writer.submit(target, "first")
        _until(lambda: blocked.calls)
        # Queued behind the blocked write: only the last one may be written.
        for text in ("second", "third", "fourth"):
            writer.submit(target, text)
        blocked.release.set()
        assert writer.flush(timeout=10) is True
        assert target.read_text("utf-8") == "fourth"
        assert [text for _path, text in blocked.calls] == ["first", "fourth"]
    finally:
        blocked.release.set()
        writer.close()


def test_a_reader_never_sees_a_partial_file(tmp_path):
    writer = _started(mesh_defs.write_def)
    target = tmp_path / "mesh.json"
    texts = [
        json.dumps({"n": i, "members": {
            str(k): {"handle": "h" * (3 + i), "joined_at": "j" * 40}
            for k in range(400)
        }})
        for i in range(2)
    ]
    stop = threading.Event()
    errors = []

    def read_forever() -> None:
        while not stop.is_set():
            try:
                # atomic.read_text retries the refusal Windows gives a reader
                # while os.replace swaps the file (claunch-labxh.1); a torn
                # document would still fail json.loads and be recorded.
                json.loads(atomic.read_text(target))
            except FileNotFoundError:
                pass
            except Exception as exc:  # noqa: BLE001 -- what the test looks for
                errors.append(exc)

    reader = threading.Thread(target=read_forever)
    reader.start()
    try:
        for i in range(60):
            writer.submit(target, texts[i % 2])
        assert writer.flush(timeout=10) is True
    finally:
        stop.set()
        reader.join(5)
        writer.close()
    assert errors == []


def test_without_a_started_manager_the_write_happens_inline(tmp_path):
    """A boot (load_all's migrations) and most of the suite never start the
    manager; a caller that reads the file next must still find it."""
    mm = MeshManager(_manager(), root=tmp_path / "mesh")
    mm.create("dev")
    assert (mm._mesh_dir("dev") / "mesh.json").is_file()


def test_a_started_manager_does_not_wait_for_the_write(tmp_path):
    async def run():
        blocked = BlockedWrite()
        mm = MeshManager(_manager(), root=tmp_path / "mesh")
        mm.start()
        mm._defs.close()
        mm._defs = _started(blocked)
        try:
            mesh = mm.create("dev")
            started = time.monotonic()
            mm._persist_def(mesh)
            assert time.monotonic() - started < 1.0
            _until(lambda: blocked.calls)
            blocked.release.set()
            assert mm.flush_defs(timeout=10) is True
            assert (mm._mesh_dir("dev") / "mesh.json").is_file()
        finally:
            blocked.release.set()
            await mm.shutdown()

    asyncio.run(run())


def test_shutdown_writes_what_is_still_pending(tmp_path):
    async def run():
        blocked = BlockedWrite()
        mm = MeshManager(_manager(), root=tmp_path / "mesh")
        mm.start()
        mm._defs.close()
        mm._defs = _started(blocked)
        mm.create("dev")
        assert not (mm._mesh_dir("dev") / "mesh.json").exists()
        blocked.release.set()
        await mm.shutdown()
        assert mm._defs is None
        assert (mm._mesh_dir("dev") / "mesh.json").is_file()

    asyncio.run(run())


def test_retiring_a_mesh_waits_for_its_last_write(tmp_path):
    """A write still queued for the old path would recreate the directory
    the retire just renamed."""
    blocked = BlockedWrite()
    mm = MeshManager(_manager(), root=tmp_path / "mesh")
    mm._defs = _started(blocked)
    try:
        mm.create("dev")
        _until(lambda: blocked.calls)
        done = threading.Event()

        def retire() -> None:
            mm._drop_mesh("dev")
            done.set()

        threading.Thread(target=retire, daemon=True).start()
        time.sleep(0.1)
        assert not done.is_set()              # waiting on the write
        blocked.release.set()
        assert done.wait(5)
        root = tmp_path / "mesh"
        retired = [p for p in root.iterdir() if p.name.startswith("dev.deleted-")]
        assert retired and (retired[0] / "mesh.json").is_file()
        assert not (root / "dev").exists()
    finally:
        blocked.release.set()
        mm._defs.close()
