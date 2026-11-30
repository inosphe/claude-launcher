"""claunch-99gt2: the mesh cursor table is written once per burst.

The document covers the mesh's whole member roster (4,475 rows / 435 KB on
this daemon's claunch mesh, 50 ms to serialise and write from the event
loop), and the delivery worker calls :meth:`MeshManager._persist_cursors`
once per member it delivers to. These pin the coalescing: the first write
after a quiet spell is immediate, writes inside
:data:`mesh.CURSOR_WRITE_INTERVAL` are folded into one, and nothing waiting
is lost on shutdown.
"""

from __future__ import annotations

import asyncio
import json
import time

from claude_launcher.daemon import mesh as mesh_mod
from claude_launcher.daemon.mesh import MeshManager, Member


def _manager(tmp_path) -> MeshManager:
    # No SessionManager is needed: these drive the cursor write alone.
    return MeshManager(None, root=tmp_path)  # type: ignore[arg-type]


def _mesh(mm: MeshManager, name="m1"):
    mesh = mm.create(name)
    mesh.members = {"a": Member("a", "a"), "b": Member("b", "b")}
    mesh.cursors = {"a": 1}
    return mesh


def _written(mm: MeshManager, name="m1"):
    path = mm._mesh_dir(name) / "cursors.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def test_outside_a_loop_every_write_happens_now(tmp_path):
    """No running loop: nothing can flush later, so each call writes."""
    mm = _manager(tmp_path)
    mesh = _mesh(mm)

    mm._persist_cursors(mesh)
    assert _written(mm)["members"] == {"a": 1}

    mesh.cursors = {"a": 2}
    mm._persist_cursors(mesh)
    assert _written(mm)["members"] == {"a": 2}
    assert mm._cursor_flush is None


def test_a_burst_inside_the_window_is_written_once(tmp_path):
    """Two deliveries in one tick: the second is folded into the first's
    window, and the file holds the newest document afterwards."""

    async def run():
        mm = _manager(tmp_path)
        mesh = _mesh(mm)
        mm._persist_cursors(mesh)          # first after a quiet spell: now
        assert _written(mm)["members"] == {"a": 1}

        mesh.cursors = {"a": 2}
        mm._persist_cursors(mesh)          # inside the window: deferred
        assert _written(mm)["members"] == {"a": 1}
        assert mm._cursor_flush is not None

        mesh.cursors = {"a": 3}
        mm._persist_cursors(mesh)          # newest replaces the waiting one
        mm.flush_cursors()
        assert _written(mm)["members"] == {"a": 3}
        assert mm._cursor_flush is None

    asyncio.run(run())


def test_the_window_flushes_by_itself(tmp_path):
    """The deferred document does not need a caller: the timer writes it."""

    async def run():
        mm = _manager(tmp_path)
        mesh = _mesh(mm)
        mm._persist_cursors(mesh)
        mesh.cursors = {"a": 7}
        mm._persist_cursors(mesh)
        assert _written(mm)["members"] == {"a": 1}

        # Run the loop past the window and let the callback fire.
        await asyncio.sleep(mesh_mod.CURSOR_WRITE_INTERVAL + 0.2)
        assert _written(mm)["members"] == {"a": 7}

    asyncio.run(run())


def test_shutdown_writes_what_is_still_waiting(tmp_path):
    """Nothing else flushes once the loop is gone."""

    async def run():
        mm = _manager(tmp_path)
        mesh = _mesh(mm)
        mm._persist_cursors(mesh)
        mesh.cursors = {"a": 9}
        mm._persist_cursors(mesh)
        assert _written(mm)["members"] == {"a": 1}

        await mm.shutdown()
        assert _written(mm)["members"] == {"a": 9}

    asyncio.run(run())


def test_the_first_write_after_the_window_is_immediate(tmp_path):
    """Coalescing must not become batching with a lag: a delivery that
    arrives long after the last write pays nothing extra."""

    async def run():
        mm = _manager(tmp_path)
        mesh = _mesh(mm)
        mm._persist_cursors(mesh)
        mesh.cursors = {"a": 5}
        mm._cursor_written_at = time.monotonic() - mesh_mod.CURSOR_WRITE_INTERVAL - 0.1
        mm._persist_cursors(mesh)
        assert _written(mm)["members"] == {"a": 5}
        assert mm._cursor_flush is None

    asyncio.run(run())


def test_a_durable_change_writes_inside_the_window(tmp_path):
    """Receipts and response watches are read back after a reload, so a
    change to them must not wait out the window (claunch-99gt2: the receipt
    test in test_mesh_delivery_receipt_window.py caught exactly this)."""

    async def run():
        mm = _manager(tmp_path)
        mesh = _mesh(mm)
        mm._persist_cursors(mesh)                 # writes; durable recorded
        mesh.response_watches = {"a|m1": {"kind": "receipt"}}
        mm._persist_cursors(mesh)                 # inside the window, durable changed
        assert _written(mm)["response_watches"] == {"a|m1": {"kind": "receipt"}}

    asyncio.run(run())


def test_the_document_keeps_the_optional_attach_keys(tmp_path):
    """The split into ``_cursors_doc`` must not drop what the file carried:
    a reader of ``cursors.json`` sees the same keys it did before."""
    mm = _manager(tmp_path)
    mesh = _mesh(mm)
    mesh.response_watches = {"a": [{"id": "x"}]}
    mesh.receipts = {"a": 2}
    mesh.stranded_told = {"b": 1.5}
    mm._persist_cursors(mesh)
    doc = _written(mm)
    assert doc["members"] == {"a": 1}
    assert doc["response_watches"] == {"a": [{"id": "x"}]}
    assert doc["receipts"] == {"a": 2}
    assert doc["stranded_told"] == {"b": 1.5}
