"""The beads listing and the rag search path do no synchronous I/O on the loop.

The daemon serves every request on one asyncio loop. py-spy over the live
daemon (claunch-0ephi) put the board's ``br`` path at 18 s and the rag search
path (``embed``/``_post``, the ``llm_usage`` ledger append, ``rag._sync``'s
``resolve_root``) at 10-11 s of loop-thread time. What these pin, with the
``loop_io_guard`` of claunch-0ephi.7:

- ``Board.issues``, a cold ``issues_or_stale`` refresh and ``Board.br`` (read
  and write) stat, read and spawn only from worker threads;
- ``RagService.resolve_root`` and ``search`` read the settings file, the
  active-selection record and the board's files, and append to the usage
  ledger, only from worker threads;
- the answers and the order of the ledger lines are what they were: the
  ledger lines of one request land in request order, and a write and a
  listing running together leave the listing after the write.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path

import pytest

from claude_launcher import store
from claude_launcher.daemon import beads as beads_mod
from claude_launcher.daemon import llm_usage, rag
from test_beads_daemon import FakeBr as DaemonFakeBr
from test_rag import Endpoint, FakeBr, _board, _cfg, _issues, _start_endpoint, repo  # noqa: F401

#: Disk reads that the default guard list leaves out, and the ledger append
#: (``llm_usage.record`` swallows every exception, so its own file calls cannot
#: report: the guard goes on the entry function).
EXTRA = (
    "pathlib.Path.is_file", "pathlib.Path.exists", "pathlib.Path.is_dir",
    "pathlib.Path.mkdir", "pathlib.Path.stat", "pathlib.Path.read_bytes",
    "pathlib.Path.write_bytes",
    "claude_launcher.daemon.llm_usage.record",
)


@pytest.fixture(autouse=True)
def _settings_parse_expires_at_once(monkeypatch):
    """``store.load`` keeps its parse for ``_DISK_TTL`` (100 ms) and re-reads
    the file after that. With the window at zero every lookup re-reads: the
    code under test must have read the settings in a worker thread and passed
    the result down, whatever the loop's load does to the timing."""
    monkeypatch.setattr(store, "_DISK_TTL", 0.0)


def test_listing_a_board_does_no_io_on_the_loop(loop_io_guard, repo):
    board = _board(FakeBr(_issues()), repo)

    async def run():
        rows = await board.issues(repo)
        assert [r["id"] for r in rows] == ["x-1", "x-2", "x-3"]

    with loop_io_guard(*EXTRA):
        asyncio.run(run())


def test_a_stale_listing_is_refreshed_off_the_loop(loop_io_guard, repo):
    br = FakeBr(_issues())
    now = [100.0]
    board = beads_mod.Board(br, root_for=lambda cwd: repo, clock=lambda: now[0])

    async def run():
        await board.issues(repo)
        now[0] += beads_mod.CACHE_TTL + 0.1
        # Past the TTL, inside STALE_TTL: answered at once, refreshed behind.
        assert len(await board.issues_or_stale(repo)) == 3
        await asyncio.gather(*list(board._tasks))  # the background refresh
        assert sum(1 for c in br.calls if "list" in c) == 2

    with loop_io_guard(*EXTRA):
        asyncio.run(run())


def test_peek_answers_from_the_held_listing_and_warm_reads_behind(loop_io_guard, repo):
    """``peek_issues`` is the door for a reader that may not wait for a fork
    (claunch-xle5f): nothing held answers ``None``, a held listing answers at
    once, and ``warm_issues`` starts one background read per board -- the one
    that fills it for the next caller."""
    br = FakeBr(_issues())
    now = [100.0]
    board = beads_mod.Board(br, root_for=lambda cwd: repo, clock=lambda: now[0])

    async def run():
        assert board.peek_issues(repo) is None, "nothing held yet, no fork"
        assert sum(1 for c in br.calls if "list" in c) == 0
        board.warm_issues(repo)
        await asyncio.gather(*list(board._tasks))
        assert [r["id"] for r in board.peek_issues(repo)] == ["x-1", "x-2", "x-3"]
        forks = sum(1 for c in br.calls if "list" in c)

        now[0] += beads_mod.CACHE_TTL + 0.1     # past CACHE_TTL, inside STALE
        board.warm_issues(repo)                  # starts the refresh
        board.warm_issues(repo)                  # the second call joins it
        await asyncio.gather(*list(board._tasks))
        assert sum(1 for c in br.calls if "list" in c) == forks + 1

        now[0] += beads_mod.STALE_TTL            # too old to be held
        assert board.peek_issues(repo) is None

    with loop_io_guard(*EXTRA):
        asyncio.run(run())


def test_a_write_and_a_listing_together_do_no_io_on_the_loop(loop_io_guard, tmp_path):
    root = tmp_path / "repo"
    (root / ".beads").mkdir(parents=True)
    (root / ".beads" / "beads.db").write_bytes(b"")
    br = DaemonFakeBr()
    board = beads_mod.Board(br, root_for=lambda cwd: root if cwd else None)

    async def run():
        await board.issues(root)
        # The write holds the board's lock; the listing is a lock-free read.
        # The listing that follows the write sees it (the write invalidated
        # the cache), however the two were interleaved.
        await asyncio.gather(board.br(root, ["create", "x"], actor="s1"),
                             board.issues(root))
        after = await board.issues(root)
        assert any(c[0:1] == ["create"] or "create" in c for c in br.calls)
        return after

    with loop_io_guard(*EXTRA):
        asyncio.run(run())
    created = [c for c in br.calls if "create" in c]
    listed_after = [i for i, c in enumerate(br.calls) if "list" in c]
    assert created and listed_after[-1] > br.calls.index(created[0])


def test_the_rag_search_path_does_no_io_on_the_loop(loop_io_guard, tmp_path, repo):
    ep = Endpoint()
    br = FakeBr(_issues())

    async def run():
        server = await _start_endpoint(ep)
        try:
            cfg = _cfg(server)
            svc = rag.RagService(board=_board(br, repo), config=lambda: cfg,
                                 root_dir=tmp_path / "rag")
            assert await svc.resolve_root(str(repo)) == repo
            assert await svc.resolve_root(str(tmp_path / "elsewhere")) is None
            # The index is empty, so search waits for the first sync -- by
            # default 2 s. That sync takes ~0.3 s alone; sweep ff76cfb1 failed
            # here with [] and the same traceback a 0.05 s budget reproduces,
            # i.e. a sync not done in time (claunch-jtiaw.1.1). This test is
            # about where the IO runs, not that budget.
            view = await svc.search("beads", "pytest permission", root=repo, limit=2,
                                    wait=60.0)
            assert view["results"]
            await svc.drain(5)
            await svc.shutdown()
        finally:
            await server.close()

    with loop_io_guard(*EXTRA):
        asyncio.run(run())
    # The ledger got its lines (the guard above forbids the loop thread from
    # writing them, so a worker did).
    lines = [json.loads(l) for l in
             (llm_usage.ledger_dir() / next(p.name for p in llm_usage.ledger_dir().iterdir())
              ).read_text(encoding="utf-8").splitlines()]
    assert {l["feature"] for l in lines} >= {"embedding", "rerank"}


def test_ledger_lines_keep_request_order(tmp_path):
    """One request per chunk, one ledger line per owner: the lines come out
    in the order the requests finished, as when the append ran on the loop."""
    ep = Endpoint()

    async def run():
        server = await _start_endpoint(ep)
        try:
            client = rag.RagClient(_cfg(server, batch=1))
            await client.embed(["kanban a", "pytest b", "relay c", "beads d"],
                               owners=["s1", "s2", "s3", "s4"])
        finally:
            await server.close()

    asyncio.run(run())
    path = next(llm_usage.ledger_dir().iterdir())
    lines = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()]
    assert [l["session"] for l in lines] == ["s1", "s2", "s3", "s4"]
    assert [l["ts"] for l in lines] == sorted(l["ts"] for l in lines)


def test_the_real_br_spawn_runs_off_the_loop(loop_io_guard, tmp_path):
    """``_run_with_deadline`` (what ``LocalBackend.run`` calls) forks in a
    worker thread; the fake runners above never reach it, so this one does."""
    import sys

    async def run():
        return await beads_mod._run_with_deadline(
            [sys.executable, "-c", "print('ok')"], str(tmp_path), 30.0)

    with loop_io_guard():
        code, out, _err = asyncio.run(run())
    assert (code, out.strip()) == (0, "ok")


def test_concurrent_calls_declare_the_policy_once(monkeypatch, tmp_path):
    """The stamp and the write run in worker threads, so two calls for one
    board could both find it unlooked-at. One lock per board keeps the count
    at what it was when the check and the write ran back to back on the loop."""
    root = tmp_path / "repo"
    (root / ".beads").mkdir(parents=True)
    (root / ".beads" / "beads.db").write_bytes(b"")
    real = beads_mod.cli_beads.ensure_policy
    writes = []

    def counted(beads_dir):
        writes.append(beads_dir)
        return real(beads_dir)

    monkeypatch.setattr(beads_mod.cli_beads, "ensure_policy", counted)
    board = beads_mod.Board(DaemonFakeBr(), root_for=lambda cwd: root if cwd else None)

    async def run():
        await asyncio.gather(*(board._ensure_policy(root / ".beads", root)
                               for _ in range(8)))

    asyncio.run(run())
    assert len(writes) == 1


def test_concurrent_ledger_appends_keep_whole_lines():
    """``llm_usage.record`` appends under ``llm_usage._lock``, so appends from
    several worker threads never interleave inside a line. No reader depends on
    line order: ``load`` filters on each line's own ``ts`` and the overview
    sums."""
    import threading

    def write(owner):
        for n in range(50):
            llm_usage.record("embedding", model="m", session=owner,
                             usage={"prompt_tokens": 2, "total_tokens": 2})

    threads = [threading.Thread(target=write, args=(f"s{i}",)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    path = next(llm_usage.ledger_dir().iterdir())
    lines = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 300
    for i in range(6):
        assert sum(1 for l in lines if l["session"] == f"s{i}") == 50
    assert sum(l["total"] for l in lines) == 600


# --------------------------------------------------------------------------- #
# the producers that fire from a request handler (claunch-67um8)
# --------------------------------------------------------------------------- #
def test_enqueue_from_the_loop_reads_no_settings_file(loop_io_guard, tmp_path):
    """``search_records.run_change_hooks`` calls ``rag.enqueue`` on the loop.

    That is the path a report request takes: ``POST
    /api/sessions/<name>/status-checks/reports`` writes in a worker, then
    fires the change hooks on the loop (claunch-0ephi.16). ``enqueue`` used to
    ask ``configured()``, which opens the settings file — the loop-stall
    sample that named ``store.read_text`` inside this route (claunch-67um8).
    The answer now comes from the store's cache, which the daemon's workers
    keep current.
    """
    store.update(lambda doc: doc.update({
        "rag": {"source": "custom", "base_url": "http://127.0.0.1:9/v1",
                "api_key": "k", "embedding_model": "m"},
    }))

    async def run():
        # A worker reads it once, as the watcher's tick does; from then on the
        # loop's producers answer from that parse.
        service = rag.RagService(root_dir=tmp_path / "index")
        try:
            async def warm():
                return await asyncio.to_thread(store.load)

            await warm()
            assert service.enqueue("unified", source="records") is True
        finally:
            await service.shutdown()

    with loop_io_guard(*EXTRA):
        asyncio.run(run())


def test_the_store_cache_hands_out_a_copy_and_never_reads(tmp_path, monkeypatch):
    """``store.cached`` is what a loop-side caller may use.

    It answers from the last parse any thread made (``None`` before one), and
    a caller that changes what it got must not reach the next reader.
    """
    store.update(lambda doc: doc.update({"rag": {"base_url": "http://a/v1"}}))
    first = store.cached()
    assert first is not None and first["rag"]["base_url"] == "http://a/v1"
    first["rag"]["base_url"] = "http://changed/v1"
    assert store.cached()["rag"]["base_url"] == "http://a/v1"


def test_cached_answers_nothing_for_another_home(tmp_path, monkeypatch):
    """A parse read under one home is not served under another.

    :func:`store._current` re-reads when ``snap[1] != path()``; ``cached``
    answers from the cache without reading, so it has to make the same check
    itself. Without it a process whose launcher home changed hands the
    previous home's document to a loop-side caller — and in this repository
    every test changes home in the same process, with no fixture that empties
    ``_fresh`` (claunch-tcbh5 review, reproduced before the fix).
    """
    store.update(lambda doc: doc.update({"rag": {"api_key": "FROM-TEST-A"}}))
    assert store.cached()["rag"]["api_key"] == "FROM-TEST-A"

    other = tmp_path / ".other-home"
    other.mkdir()
    monkeypatch.setenv("CLAUDE_LAUNCHER_HOME", str(other))

    assert store.cached() is None, "home B answered with home A's rag settings"


# --------------------------------------------------------------------------- #
# the boot path: the watcher, its catch-up and the queue consumer (claunch-k655s)
# --------------------------------------------------------------------------- #
@pytest.fixture
def settings_reads(monkeypatch):
    """Every ``store.load`` call, split by whether the caller sat on the loop.

    The loop-io guard cannot see this one. Its default targets are
    ``pathlib.Path`` reads; ``store._current`` reaches the file through
    ``Path.read_text`` on a path ``config.sync_file()`` built with
    ``os.path.abspath``, so the guard never sees the call (claunch-k655s,
    "## 영향"). That is why the offloop tests above passed while the boot path
    opened the settings file eleven times on the loop: counting ``store.load``
    is the instrument that sees it.
    """
    on_loop: list = []
    off_loop: list = []
    real = store.load

    def counting():
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            off_loop.append(1)
        else:
            import traceback
            stack = [f"{f.filename.split(chr(92))[-1].split('/')[-1]}:{f.lineno} {f.name}"
                     for f in traceback.extract_stack()[:-1][-6:]]
            on_loop.append(" <- ".join(reversed(stack)))
        return real()

    monkeypatch.setattr(store, "load", counting)
    return on_loop, off_loop


def _rag_on(tmp_path, *, interval=0.01):
    """A configured ``rag:`` block, and a service whose watcher ticks fast."""
    store.update(lambda doc: doc.update({
        "rag": {"source": "custom", "base_url": "http://127.0.0.1:9/v1",
                "api_key": "k", "embedding_model": "m",
                "watch_interval": interval},
    }))
    return rag.RagService(root_dir=tmp_path / "index")


def test_the_watcher_tick_reads_the_settings_off_the_loop(settings_reads, tmp_path):
    """The boot tick used to ask ``config()`` twice — once for the interval and
    once for ``configured()`` — so a fresh daemon opened the settings file on
    the loop repeatedly (the review measured eleven calls across the boot
    path: ``_watch_loop/configured`` 5, ``_watch_loop/watch_interval`` 5,
    ``_consume/ensure_sync`` 1).

    The tick now reads the document once, in a worker, and passes it down.
    Several ticks run here so one stray read is not mistaken for the pattern.
    """
    on_loop, off_loop = settings_reads
    service = _rag_on(tmp_path)

    async def run():
        task = asyncio.create_task(service._watch_loop())
        try:
            await asyncio.sleep(0.05)      # several ticks at this interval
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await service.shutdown()

    asyncio.run(run())

    assert off_loop, "no worker read the settings at all — the tick lost its source"
    assert on_loop == [], f"{len(on_loop)} loop-thread store.load call(s) in the boot tick"


def test_the_consumer_reads_the_settings_off_the_loop(settings_reads, tmp_path):
    """``_consume`` asked ``config()`` before every pass (the
    ``_consume/ensure_sync`` leg of the same measurement). A queued key now
    drains without opening the file on the loop."""
    on_loop, _off_loop = settings_reads
    service = _rag_on(tmp_path, interval=0)

    async def run():
        try:
            # Starts the consumer, which reads the settings in a worker.
            assert service.enqueue("unified", source="test") is True
            await asyncio.sleep(0.05)
        finally:
            await service.shutdown()

    asyncio.run(run())

    assert on_loop == [], f"{len(on_loop)} loop-thread store.load call(s) in the consumer"


def test_the_board_write_hook_reads_the_settings_off_the_loop(settings_reads, tmp_path, monkeypatch):
    """``Board`` runs its write hooks on whatever thread did the write.

    That is the loop for a request-driven write, and the hook re-stamps the
    board through :func:`board_stamp` → ``beads_db.ref_for_root``, which loads
    the settings unless it is handed a document. That load used to land on the
    loop, once per write (claunch-k655s).

    The hook still needs a document, and only two sources give one: the cache
    or the file. What this test pins is the file: the hook reads it on the loop
    exactly once per write, and it never reads more than that. The module's
    autouse fixture sets ``_DISK_TTL = 0.0`` so that every lookup reaches the
    disk — here that makes "read once" mean "the hook did not read twice".

    The stamp is asserted too. Counting reads alone cannot tell a working hook
    from one that died on a bad argument and whose ``except Exception``
    swallowed it — that is how the first attempt at this fix passed while the
    hook did nothing (review of ca3f05cdf).
    """
    on_loop, _off_loop = settings_reads
    disk: list = []
    real_read_text = Path.read_text

    def counting_read_text(self, *a, **kw):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            import traceback
            disk.append(" <- ".join(
                f"{f.filename.replace(chr(92), '/').split('/')[-1]}:{f.lineno} {f.name}"
                for f in traceback.extract_stack()[:-1][-5:][::-1]))
        return real_read_text(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", counting_read_text)
    store.update(lambda doc: doc.update({
        "rag": {"source": "custom", "base_url": "http://127.0.0.1:9/v1",
                "api_key": "k", "embedding_model": "m"},
    }))
    board = tmp_path / "board"
    (board / ".beads").mkdir(parents=True)

    async def run():
        service = rag.RagService(root_dir=tmp_path / "index")
        try:
            # Cold cache: a daemon that has just booted has not parsed the
            # settings, so the hook fetches them — once.
            monkeypatch.setattr(store, "_fresh", None)
            service.on_board_write(board)
            await asyncio.sleep(0)
            cold = list(disk)
            cold_stamp = service._stamps.get(str(board))

            # And it stays at one per write: a second write does not loom the
            # read into two (the ``ref_for_root`` load and the hook's own).
            disk.clear()
            service.on_board_write(board)
            await asyncio.sleep(0)
            warm = list(disk)
            warm_stamp = service._stamps.get(str(board))
        finally:
            await service.shutdown()
        return cold, cold_stamp, warm, warm_stamp

    cold, cold_stamp, warm, warm_stamp = asyncio.run(run())

    expected = rag.board_stamp(board, store.load())
    assert len(cold) == 1, (
        f"{len(cold)} loop-thread file read(s) for one write — exactly one is "
        f"the document the stamp needs: {cold}")
    assert cold_stamp == expected, (
        f"the hook re-stamped nothing: {cold_stamp!r} != {expected!r}")
    assert len(warm) == 1, (
        f"{len(warm)} loop-thread file read(s) for the second write, expected "
        f"one (the ref_for_root load the passed document prevents): {warm}")
    assert warm_stamp == expected, (
        f"the hook re-stamped nothing: {warm_stamp!r} != {expected!r}")


def test_a_cold_cache_drops_the_request_and_catch_up_covers_it(settings_reads, tmp_path, monkeypatch):
    """The decision claunch-k655s asked for, pinned in both halves.

    The store's cache may be empty when a request handler calls ``enqueue`` on
    the loop: no thread has parsed the file yet, or the parse on hand belongs
    to another home. :meth:`RagService._loop_safe_configured` folds that
    ``None`` into "not configured" and ``enqueue`` answers ``False`` — the
    request is dropped rather than the file being read on the loop. The branch
    keeps that fold on purpose; the alternative, an off-loop ``store.load()``,
    puts the read back on the request path. This half is the one the review's
    note left open.

    Half two: what the dropped request was for is recovered by ``catch_up``,
    which queues every known board once the block is visible — read off the
    loop, so the cold cache no longer matters.
    """
    on_loop, _off_loop = settings_reads
    store.update(lambda doc: doc.update({
        "rag": {"source": "custom", "base_url": "http://127.0.0.1:9/v1",
                "api_key": "k", "embedding_model": "m"},
    }))
    board = tmp_path / "board"
    board.mkdir()

    async def run():
        service = rag.RagService(root_dir=tmp_path / "index")
        try:
            # Cold cache: nothing in this process has parsed the settings.
            monkeypatch.setattr(store, "_fresh", None)
            assert service._loop_safe_configured() is False
            # The key is remembered even while the answer is "not configured",
            # so the catch-up has something to cover.
            assert service.enqueue("beads", board, source="test") is False
            assert str(board) in service._watched

            # Half two: the catch-up sees the block filled in and queues that
            # board. Reset the counter first — the reads half one made are the
            # fold this test is pinning, not the ones half two is about.
            on_loop.clear()
            queued = await service.catch_up()
            assert queued >= 1
            assert service._key("beads", board) in service._pending
        finally:
            await service.shutdown()

    asyncio.run(run())

    assert on_loop == [], f"{len(on_loop)} loop-thread store.load call(s) in catch-up"
