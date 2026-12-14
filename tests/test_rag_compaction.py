"""Segment compaction and the bounded shutdown (claunch-4rie4).

zvec writes each batch into a segment and merges segments only when
``Collection.optimize`` asks; the daemon never asked, so the live indexes
reached 122 segments while the sessions corpus held 3,426 documents (4.7 GB
apparent, 38 MB after a merge). A restart then paid for the pile twice: the
shutdown closed every collection and a slow one held the hook for 121.3 s.
What these pin:

- a merge is asked for only past the threshold, and never on a closed index;
- a failed merge is reported, not raised into the pass that triggered it;
- the merge and the closes run in worker threads, not on the loop;
- shutdown bounds each wait and says which stage took the time;
- the board-root scan takes a copy of the board's table.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time

from claude_launcher.daemon import rag


class FakeCollection:
    """Stands in for a zvec collection: records merges, can block or fail."""

    def __init__(self, *, fail: bool = False, gate: threading.Event | None = None,
                 close_gate: threading.Event | None = None) -> None:
        self.optimized = 0
        self.closed = 0
        self.fail = fail
        self.gate = gate
        self.close_gate = close_gate

    def optimize(self, option=None) -> None:
        if self.gate is not None:
            self.gate.wait(5)
        if self.fail:
            raise RuntimeError("merge failed")
        self.optimized += 1

    def close(self) -> None:
        if self.close_gate is not None:
            self.close_gate.wait(5)
        self.closed += 1

    def flush(self) -> None:
        pass


class FakeZvec:
    @staticmethod
    def OptimizeOption():
        return object()


def _install_zvec(monkeypatch) -> None:
    monkeypatch.setattr(rag, "_zvec", lambda: FakeZvec)


def _index(tmp_path, *, segments: int = 0, col: FakeCollection | None = None) -> rag.VectorIndex:
    path = tmp_path / "sessions.zvec"
    path.mkdir(parents=True, exist_ok=True)
    for number in range(segments):
        (path / str(number)).mkdir(exist_ok=True)
    index = rag.VectorIndex(path, model="m", dims=4, signature="s", model_key="k")
    index._col = col if col is not None else FakeCollection()
    index._loaded = True
    return index


def _service(tmp_path) -> rag.RagService:
    return rag.RagService(config=lambda: {}, root_dir=tmp_path / "rag")


# -- the merge is asked for only when segments pile up ---------------------- #


def test_compact_merges_only_past_the_threshold(tmp_path, monkeypatch):
    _install_zvec(monkeypatch)
    below = _index(tmp_path / "below", segments=rag.COMPACT_AT_SEGMENTS - 1)
    assert below.compact() is False
    assert below._col.optimized == 0
    at = _index(tmp_path / "at", segments=rag.COMPACT_AT_SEGMENTS)
    assert at.compact() is True
    assert at._col.optimized == 1


def _fill(index: rag.VectorIndex, segment: int, files: int) -> None:
    directory = index.path / str(segment)
    directory.mkdir(exist_ok=True)
    for number in range(files):
        (directory / f"scalar.{number}.ipc").touch()


def test_compact_merges_a_few_segments_that_hold_many_files(tmp_path, monkeypatch):
    """Each flush adds files to one segment and the open collection keeps
    them all open: 21 segments held 16,522 files on the live daemon."""
    _install_zvec(monkeypatch)
    monkeypatch.setattr(rag, "COMPACT_AT_FILES", 6)
    below = _index(tmp_path / "below", segments=2)
    _fill(below, 0, 3)
    _fill(below, 1, 2)
    (below.path / "manifest.7").touch()
    assert below.segment_file_count() == 5
    assert below.compact() is False
    at = _index(tmp_path / "at", segments=2)
    _fill(at, 0, 3)
    _fill(at, 1, 3)
    assert at.compact() is True
    assert at._col.optimized == 1


def test_a_pass_compacts_when_files_pile_up(tmp_path, monkeypatch):
    _install_zvec(monkeypatch)
    monkeypatch.setattr(rag, "COMPACT_AT_FILES", 4)

    async def run():
        index = _index(tmp_path, segments=1)
        _fill(index, 0, 4)
        await _service(tmp_path)._compact_if_due(index)
        assert index._col.optimized == 1

    asyncio.run(run())


def test_a_merge_logs_the_files_it_left(tmp_path, monkeypatch, caplog):
    """The log line is what an operator reads after a restart to see the
    descriptors drop, so it carries the file count on both sides."""
    _install_zvec(monkeypatch)
    monkeypatch.setattr(rag, "COMPACT_AT_FILES", 4)
    index = _index(tmp_path, segments=2)
    _fill(index, 0, 3)
    _fill(index, 1, 2)
    merged = index._col

    def optimize(option=None):
        merged.optimized += 1
        for path in (index.path / "0").iterdir():
            path.unlink()
        for path in list((index.path / "1").iterdir())[1:]:
            path.unlink()

    merged.optimize = optimize
    with caplog.at_level(logging.INFO, logger=rag.log.name):
        assert index.compact() is True
    assert "2 segments -> 2, 5 files -> 1 in" in caplog.text


def test_a_merge_that_removed_nothing_waits_for_the_next_write(tmp_path, monkeypatch):
    """With every row in one segment zvec's optimize only starts an empty
    segment and keeps every file; a collection nobody writes to must not
    pay the write lock for that again every pass (claunch-a90re review)."""
    _install_zvec(monkeypatch)
    monkeypatch.setattr(rag, "COMPACT_AT_FILES", 4)
    index = _index(tmp_path, segments=1)
    _fill(index, 0, 4)
    merged = index._col

    def optimize(option=None):
        merged.optimized += 1
        (index.path / "1").mkdir(exist_ok=True)

    merged.optimize = optimize
    assert index.compact() is True
    assert index.compaction_due() is False
    assert index.compact() is False
    assert merged.optimized == 1
    (index.path / "1" / "scalar.0.ipc").touch()
    assert index.compaction_due() is True
    assert index.compact() is True
    assert merged.optimized == 2
    assert index.compact(0) is True
    assert merged.optimized == 3


def test_a_forced_merge_ignores_the_threshold(tmp_path, monkeypatch):
    _install_zvec(monkeypatch)
    index = _index(tmp_path, segments=2)
    assert index.compact(0) is True
    assert index._col.optimized == 1


def test_compact_skips_a_closed_index(tmp_path, monkeypatch):
    _install_zvec(monkeypatch)
    index = _index(tmp_path, segments=rag.COMPACT_AT_SEGMENTS)
    index.close()
    assert index.compact(0) is False


def test_a_failed_merge_is_logged_and_reported(tmp_path, monkeypatch, caplog):
    _install_zvec(monkeypatch)
    index = _index(tmp_path, segments=rag.COMPACT_AT_SEGMENTS,
                   col=FakeCollection(fail=True))
    with caplog.at_level(logging.WARNING, logger="claunch.daemon.rag"):
        assert index.compact() is False
    assert "compaction" in caplog.text and "merge failed" in caplog.text


def test_a_pass_compacts_when_segments_pile_up(tmp_path, monkeypatch):
    _install_zvec(monkeypatch)

    async def run():
        service = _service(tmp_path)
        index = _index(tmp_path, segments=rag.COMPACT_AT_SEGMENTS)
        await service._compact_if_due(index)
        assert index._col.optimized == 1, "a pile of segments is merged"
        small = _index(tmp_path / "small", segments=3)
        await service._compact_if_due(small)
        assert small._col.optimized == 0, "a small corpus pays for no merge"

    asyncio.run(run())


def test_the_merge_runs_in_a_worker_thread(tmp_path, monkeypatch):
    """The loop keeps running while zvec merges: a 3.9 s merge of the live
    sessions collection on the loop would stall every terminal socket."""
    _install_zvec(monkeypatch)
    gate = threading.Event()
    index = _index(tmp_path, segments=rag.COMPACT_AT_SEGMENTS,
                   col=FakeCollection(gate=gate))

    async def run():
        service = _service(tmp_path)
        merging = asyncio.ensure_future(service._compact_if_due(index))
        for _ in range(5):
            await asyncio.sleep(0.01)
        assert not merging.done(), "the merge is still in its worker thread"
        ticks = 0
        for _ in range(5):
            await asyncio.sleep(0.01)
            ticks += 1
        assert ticks == 5, "the loop ran while the merge was blocked"
        gate.set()
        await asyncio.wait_for(merging, 5)
        assert index._col.optimized == 1

    asyncio.run(run())


def test_compact_reports_every_open_index(tmp_path, monkeypatch):
    _install_zvec(monkeypatch)

    async def run():
        service = _service(tmp_path)
        first = _index(tmp_path / "a", segments=4)
        second = _index(tmp_path / "b", segments=4)
        service._indexes["a"] = first
        service._indexes["b"] = second
        rows = await service.compact(force=True)
        assert [row["key"] for row in rows] == ["a", "b"]
        assert all(row["compacted"] for row in rows)
        assert first._col.optimized == 1 and second._col.optimized == 1

    asyncio.run(run())


def test_a_pass_does_not_start_a_merge_once_shutdown_began(tmp_path, monkeypatch):
    """A merge started during shutdown holds the write lock the cancelled
    pass's ``save()`` needs, and that wait lands on the event loop
    (claunch-4rie4 review)."""
    _install_zvec(monkeypatch)

    async def run():
        service = _service(tmp_path)
        service._closed = True
        index = _index(tmp_path, segments=rag.COMPACT_AT_SEGMENTS)
        await service._compact_if_due(index)
        assert index._col.optimized == 0, "no merge starts under a shutdown"

    asyncio.run(run())


def test_the_swap_merges_the_index_it_just_opened(tmp_path, monkeypatch):
    """The call site, not the method: deleting ``fresh.compact()`` from
    ``_swap_index`` must show up here."""
    _install_zvec(monkeypatch)

    async def run():
        service = _service(tmp_path)
        fresh = _index(tmp_path, segments=rag.COMPACT_AT_SEGMENTS)
        await service._swap_index("beads", None, fresh)
        assert fresh._col.optimized == 1, "an opened corpus meets its pile"
        assert service._indexes["beads"] is fresh

    asyncio.run(run())


def test_the_end_of_a_pass_merges_an_index_that_is_due(tmp_path, monkeypatch):
    """The ``_sync`` call site: a pass that found nothing stale still merges
    an index whose segments piled up."""
    _install_zvec(monkeypatch)

    async def run():
        service = _service(tmp_path)
        index = _index(tmp_path, segments=rag.COMPACT_AT_SEGMENTS)

        async def fake_index(kind, root, cfg):
            return index

        async def fake_docs(kind, root, prog=None):
            return []

        def fake_reconcile(*_args):
            return []

        monkeypatch.setattr(service, "_index", fake_index)
        monkeypatch.setattr(service, "_docs", fake_docs)
        monkeypatch.setattr(service, "_reconcile", fake_reconcile)
        await service._sync("beads", None, {}, rag.Progress(), False)
        assert index._col.optimized == 1

    asyncio.run(run())


# -- shutdown: bounded, off the loop, and it says where the time went ------ #


def test_a_cancelled_pass_does_not_block_the_loop_on_the_write_lock(tmp_path, monkeypatch):
    """A cancelled pass writes what it embedded under the index's write lock.

    During shutdown a merge started by the same pass may still hold that lock
    in a worker thread. Waiting for it on the loop stops the loop, and the
    budgets ``shutdown`` just set never fire: measured 28.7 s of a 5 s budget
    with one loop tick (claunch-4rie4 review).
    """
    monkeypatch.setattr(rag, "SHUTDOWN_TASK_WAIT", 0.2)
    held = threading.Event()

    class HeldIndex:
        def save(self):
            held.wait(5)

    async def run():
        service = _service(tmp_path)
        service._closed = True
        index = HeldIndex()
        service._indexes[service._key("beads", None)] = index

        async def fake_index(kind, root, cfg):
            return index

        async def fake_docs(kind, root, prog=None):
            return []

        def fake_reconcile(*_args):
            held.wait(5)  # the worker the cancellation lands on
            return []

        monkeypatch.setattr(service, "_index", fake_index)
        monkeypatch.setattr(service, "_docs", fake_docs)
        monkeypatch.setattr(service, "_reconcile", fake_reconcile)
        task = asyncio.ensure_future(
            service._sync("beads", None, {}, rag.Progress(), False))
        for _ in range(5):
            await asyncio.sleep(0.01)
        assert not task.done(), "the pass is inside its worker"

        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        ticking = asyncio.ensure_future(ticker())
        began = time.monotonic()
        task.cancel()
        try:
            await asyncio.wait_for(task, 2)
        except asyncio.CancelledError:
            pass
        took = time.monotonic() - began
        ticking.cancel()
        held.set()
        assert took < 1.5, f"the save held the shutdown for {took:.1f}s"
        assert ticks > 3, "the loop ran while the save waited for the lock"

    asyncio.run(run())


def test_shutdown_bounds_a_stuck_open(tmp_path, monkeypatch, caplog):
    _install_zvec(monkeypatch)
    monkeypatch.setattr(rag, "SHUTDOWN_OPEN_WAIT", 0.2)
    monkeypatch.setattr(rag, "SHUTDOWN_LOG_AT", 0.0)
    release = threading.Event()

    async def run():
        service = _service(tmp_path)
        service._loading["sessions"] = asyncio.ensure_future(
            asyncio.to_thread(release.wait, 5))
        began = time.monotonic()
        await service.shutdown()
        took = time.monotonic() - began
        assert took < 1.5, f"shutdown waited {took:.1f}s for an open it cannot stop"
        release.set()

    with caplog.at_level(logging.INFO, logger="claunch.daemon.rag"):
        asyncio.run(run())
    assert "abandoned" in caplog.text


def test_shutdown_closes_indexes_concurrently_off_the_loop(tmp_path, monkeypatch, caplog):
    _install_zvec(monkeypatch)
    monkeypatch.setattr(rag, "SHUTDOWN_LOG_AT", 0.0)
    gate = threading.Event()
    ticks = 0

    async def run():
        nonlocal ticks
        service = _service(tmp_path)
        service._indexes["a"] = _index(tmp_path / "a", col=FakeCollection(close_gate=gate))
        service._indexes["b"] = _index(tmp_path / "b", col=FakeCollection(close_gate=gate))

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        ticking = asyncio.ensure_future(ticker())
        stopping = asyncio.ensure_future(service.shutdown())
        await asyncio.sleep(0.05)
        assert not stopping.done(), "both closes are blocked in their threads"
        assert ticks > 0, "the loop ran while the closes were blocked"
        gate.set()
        await asyncio.wait_for(stopping, 5)
        ticking.cancel()

    with caplog.at_level(logging.INFO, logger="claunch.daemon.rag"):
        asyncio.run(run())
    assert "closes" in caplog.text and "tasks" in caplog.text


def test_shutdown_abandons_a_close_past_its_budget(tmp_path, monkeypatch, caplog):
    _install_zvec(monkeypatch)
    monkeypatch.setattr(rag, "SHUTDOWN_CLOSE_WAIT", 0.2)
    monkeypatch.setattr(rag, "SHUTDOWN_LOG_AT", 0.0)
    gate = threading.Event()

    async def run():
        service = _service(tmp_path)
        service._indexes["a"] = _index(tmp_path / "a", col=FakeCollection(close_gate=gate))
        began = time.monotonic()
        await service.shutdown()
        took = time.monotonic() - began
        assert took < 1.5, f"shutdown waited {took:.1f}s for a close"
        gate.set()

    with caplog.at_level(logging.INFO, logger="claunch.daemon.rag"):
        asyncio.run(run())
    assert "abandoned" in caplog.text


# -- the board's root table is read under change --------------------------- #


def test_known_roots_reads_a_copy_of_the_board_table(tmp_path):
    """The watcher tick ran into "dictionary changed size during iteration"
    while a session's directory resolved a root (claunch-4rie4: 19:53:57)."""

    class MovingBoard:
        def __init__(self):
            self._roots = {"a": tmp_path / "a", "b": tmp_path / "b"}
            self.moved = False

        def has_board(self, root):
            if not self.moved:
                # What another thread does while the scan runs: a session's
                # directory resolves and adds its root.
                self.moved = True
                self._roots["c"] = tmp_path / "c"
            return True

    service = rag.RagService(board=MovingBoard(), config=lambda: {}, root_dir=tmp_path)
    roots = service.known_roots()
    assert {str(root) for root in roots} == {
        str(tmp_path / name) for name in ("a", "b")
    }, "the scan saw the table as it was when it started"


# -- the CLI asks for the merge ------------------------------------------- #


def test_the_cli_compact_command_asks_and_prints_the_counts(capsys, monkeypatch):
    import argparse

    from claude_launcher import cli_search

    class Client:
        def __init__(self):
            self.paths = []

        def post(self, path, body, **kw):
            self.paths.append((path, body, kw))
            return {"indexes": [{
                "key": "sessions", "segments_before": 122,
                "segments_after": 2, "compacted": True,
            }], "compacted": 1}

    client = Client()
    monkeypatch.setattr(cli_search, "_client", lambda: client)
    parser = argparse.ArgumentParser()
    cli_search.register(parser.add_subparsers(dest="cmd"))
    args = parser.parse_args(["rag", "compact"])
    assert args.func(args) == 0
    assert client.paths == [
        ("/api/rag/compact", {"force": True},
         {"timeout": cli_search.RAG_COMPACT_TIMEOUT}),
    ], "a merge takes longer than the client's 30 s default"
    assert cli_search.RAG_COMPACT_TIMEOUT > 30
    out = capsys.readouterr().out
    assert "sessions: 122 -> 2 segments (merged)" in out
