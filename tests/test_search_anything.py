import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import store
from claude_launcher.daemon import observer, rag, search_anything, search_records, status_checks
from test_rag import Endpoint, FakeBr, _start_endpoint, _cfg


def _world(tmp_path, n_sessions=3):
    """A registry of sessions with observer events, reports, daemon events
    and opening tasks, on one board with a commented issue.

    ``br`` answers like ``bd show``: the comments ride along only when the
    argv asks for them with ``--include-comments`` (claunch-cfvwg.5). It
    hands back the row ITSELF rather than a copy, because a test here
    mutates ``issue`` in place and expects the next read to show it (this
    fake board has no update stamp to move).
    """
    root = tmp_path / "repo"
    issue = {"id": "x-1", "title": "board", "description": "body",
             "comments": [{"id": 1, "text": "comment needle"}]}

    class Board:
        async def issues(self, root): return [issue]
        async def br(self, root, args):
            if "--include-comments" in args:
                return [issue]
            return [{k: v for k, v in issue.items() if k != "comments"}]

    sessions = [SimpleNamespace(sdef=SimpleNamespace(name=f"s{i}", cwd=str(root), task=f"task needle {i}",
                                                     issue=None, identity=f"w{i}", note=""),
                                created_at="2026-09-23T00:00:00+00:00")
                for i in range(n_sessions)]

    async def resolve(cwd, verdicts=None): return root

    service = SimpleNamespace(manager=SimpleNamespace(list=lambda: list(sessions)), board=Board(),
                              known_roots=lambda: [root], resolve_root=resolve,
                              config=lambda: {"index_comments": True})
    obs = SimpleNamespace(
        load_session=lambda n: {"events": [{"id": "o1", "kind": "observer", "text": "observed " + n, "at": "1"}],
                                "summary": "summary " + n},
        reports=SimpleNamespace(rows=lambda n: [{"id": "r1", "kind": "report", "text": "report " + n, "at": "2"}]),
        session_events=SimpleNamespace(rows=lambda s: [{"id": "e1", "kind": "action",
                                                        "text": "acted " + s.sdef.name, "at": "3"}]))
    return search_anything.Corpus(service, obs), sessions


def test_the_corpus_is_built_off_the_event_loop(tmp_path, monkeypatch):
    """The event loop is the one every terminal's keystrokes wait on, and a
    pass hashes every chunk of every issue, comment and record and writes
    every session's records: 17 s on this machine, and 56% of the loop's busy
    time in a profile taken during one (claunch-lol7h). The hashing and the
    writes happen on a worker thread."""
    corpus, _ = _world(tmp_path)
    seen = {"hash": set(), "write": set()}
    real_hash, real_write = rag.content_hash, search_records.remember_many

    def spy_hash(*parts):
        seen["hash"].add(threading.get_ident())
        return real_hash(*parts)

    def spy_write(batch, **kw):
        seen["write"].add(threading.get_ident())
        return real_write(batch, **kw)

    monkeypatch.setattr(rag, "content_hash", spy_hash)
    monkeypatch.setattr(search_records, "remember_many", spy_write)

    async def run():
        loop_thread = threading.get_ident()
        docs = await corpus.docs()
        return loop_thread, docs

    loop_thread, docs = asyncio.run(run())
    assert docs
    assert seen["hash"] and loop_thread not in seen["hash"]
    assert seen["write"] and loop_thread not in seen["write"]


def test_import_current_runs_once_per_process_off_the_loop(tmp_path, monkeypatch):
    """The pre-upgrade import is a one-time migration, and it is not the
    loop's work (claunch-0ephi.18 / claunch-6ackf.1).

    ``import_current`` asks ``kinds_present`` for 2,684 (session, kind) pairs
    through SQLite before it writes anything -- 1.5-2.4 s on this machine.
    The first unified pass after every daemon start paid it on the loop
    (stall samples at 15:38:43 and 15:55:00, 90% of their frames in
    ``kinds_present``). It now runs in a worker, and the flag is the
    process's: a second ``Corpus`` in the same process must not repeat it.

    Mutation: calling ``search_records.import_current_once`` directly in
    ``Corpus.docs`` puts the import back on the loop (the thread assertion
    goes red), and a per-object flag makes the second corpus import again.
    """
    first, _ = _world(tmp_path)
    second, _ = _world(tmp_path)
    ran, seen = [], []
    monkeypatch.setattr(search_records, "_imported", False)
    monkeypatch.setattr(search_records, "import_current",
                        lambda: (ran.append(1), seen.append(threading.get_ident())))

    async def run():
        loop_thread = threading.get_ident()
        await first.docs()
        await second.docs()
        return loop_thread

    loop_thread = asyncio.run(run())
    assert len(ran) == 1, "the one-time import must not repeat for a new Corpus"
    assert seen and loop_thread not in seen, "import_current ran on the event loop"


def test_a_pass_does_not_queue_another_pass_for_its_own_writes(tmp_path):
    """The records a pass writes are read back later in the same pass, so
    they are already in what it returns. Firing the change hook for them --
    whose production handler is enqueue("unified") -- queued a second full pass
    that found nothing new: 26 hook calls on a twelve-session fixture before
    this change, 0 after, with identical documents."""
    corpus, _ = _world(tmp_path)
    fired = []
    hook = lambda: fired.append(1)
    search_records.change_hooks.append(hook)
    try:
        docs = asyncio.run(corpus.docs())
    finally:
        search_records.change_hooks.remove(hook)
    assert fired == []
    texts = [d.chunks[0] for d in docs]
    # ...and what it wrote is in what it returned.
    for needle in ("observed s1", "report s1", "acted s1", "task needle 1"):
        assert any(needle in t for t in texts), needle


def test_another_writer_still_fires_the_change_hook():
    """Only the corpus's own writes are quiet. An observer save or a report
    elsewhere is news the index has not seen, and must queue a pass."""
    fired = []
    hook = lambda: fired.append(1)
    search_records.change_hooks.append(hook)
    try:
        search_records.remember("s9", [{"id": "a", "text": "new", "at": "1"}])
        assert fired == [1]
        search_records.remember("s9", [{"id": "a", "text": "new", "at": "1"}])
        assert fired == [1], "an unchanged row is not a change"
    finally:
        search_records.change_hooks.remove(hook)


def test_one_connection_for_every_session_in_a_pass(tmp_path, monkeypatch):
    """Three writes per registered session, each opening the database, was
    hundreds of connections per pass on this machine."""
    corpus, _ = _world(tmp_path, n_sessions=20)
    opened = []
    real = search_records.database

    def counting():
        opened.append(1)
        return real()

    monkeypatch.setattr(search_records, "database", counting)
    asyncio.run(corpus.docs())
    # One for the batched writes, one for reading the records back; the
    # one-time import of pre-upgrade snapshots reads once more.
    assert len(opened) <= 3, len(opened)


def test_owners_come_from_one_index_of_the_board(tmp_path, monkeypatch):
    """The owners of each issue are read off one ``beads.MatchIndex`` per
    board. ``beads.match`` walked every issue for every session -- 12-16 s of
    a 25-31 s corpus build over 9,600 sessions and 3,400 issues
    (claunch-1jy63.4) -- and the owners it gave are the same, in the same
    order: by session, each with its ``via`` reasons in match's order."""
    corpus, sessions = _world(tmp_path)
    issue = corpus.service.board
    rows = asyncio.run(issue.issues(tmp_path))
    rows[0]["assignee"] = "s1"
    rows[0]["created_by"] = "s1"
    sessions[0].sdef.task = "see issue: x-1"
    sessions[2].sdef.issue = "x-1"

    def walked(*a, **k):
        raise AssertionError("the corpus walked the board for one session")

    monkeypatch.setattr(search_anything.beads, "match", walked)
    docs = asyncio.run(corpus.docs())
    for kind in ("beads", "comment"):
        doc = next(d for d in docs if d.meta["kind"] == kind)
        assert doc.meta["sessions"] == [{"name": "s0", "via": ["task"]},
                                        {"name": "s1", "via": ["assignee", "created_by"]},
                                        {"name": "s2", "via": ["link"]}]


def test_an_unchanged_record_is_not_chunked_again_on_the_next_pass(tmp_path, monkeypatch):
    """A pass runs every couple of minutes and nearly every archived record
    is what the last pass read; its documents are reused rather than decoded
    and chunked again (claunch-1jy63.4). A record whose stored payload
    changed is rebuilt, and the corpus is the one a fresh build gives."""
    corpus, _ = _world(tmp_path)
    search_records.remember("s0", [{"id": "n1", "kind": "note", "text": "first needle", "at": "9"}])
    made = []
    real = search_anything.documents

    def counting(key, *a, **k):
        if key.startswith("event:"):
            made.append(key)
        return real(key, *a, **k)

    monkeypatch.setattr(search_anything, "documents", counting)
    first = asyncio.run(corpus.docs())
    assert "event:s0:n1" in made
    made.clear()
    second = asyncio.run(corpus.docs())
    assert made == []
    assert second == first

    search_records.remember("s0", [{"id": "n1", "kind": "note", "text": "second needle", "at": "9"}])
    third = asyncio.run(corpus.docs())
    assert made == ["event:s0:n1"]
    fresh = asyncio.run(search_anything.Corpus(corpus.service, corpus.observer).docs())
    assert third == fresh
    (note,) = [d for d in third if d.id.startswith("event:s0:n1:")]
    assert "second needle" in note.chunks[0]


def test_a_batch_applies_in_order_like_separate_calls():
    """The batch replaces calls made one after another, so a later entry for
    the same record wins, as the later call did."""
    search_records.remember_many([
        ("s1", [{"id": "k", "text": "first", "at": "1"}]),
        ("s1", [{"id": "k", "text": "second", "at": "2"}]),
        ("s2", []),
    ], notify=False)
    assert search_records.find("s1", "k")["text"] == "second"
    assert search_records.rows("s2") == []
    assert search_records.remember_many([], notify=False) is False


def test_archive_survives_display_retention_and_updates():
    events = [{"id": str(i), "kind": "test", "text": f"test {i}", "at": str(i)} for i in range(210)]
    search_records.remember("s1", events)
    search_records.remember("s1", events[-200:])
    search_records.remember("s1", [{**events[0], "acknowledged": True}])
    assert len(search_records.rows("s1")) == 210
    assert search_records.find("s1", "0")["acknowledged"] is True
    assert search_records.find("s2", "0") is None


def test_checks_events_preserve_old_answers_without_poll_duplicates():
    status_checks.set_entries([{"id": "c1", "name": "tests", "question": "Tests pass?"}])
    status_checks.report("s1", [{"id": "c1", "answer": "no"}])
    status_checks.report("s1", [{"id": "c1", "answer": "yes"}])
    session = SimpleNamespace(sdef=SimpleNamespace(name="s1", cwd="/repo"), exited=False, info=lambda: {})
    service = observer.Observer(SimpleNamespace(list=lambda: [session]), SimpleNamespace(meshes_for_session=lambda n: []))
    first = service.snapshot()["sessions"][0]["events"]
    second = service.snapshot()["sessions"][0]["events"]
    assert first == second and len(first) == 2
    assert [search_records.find("s1", e["id"])["evidence"][0]["answer"] for e in first] == ["no", "yes"]


def test_config_preserves_secret_and_removes_requested_dimensions():
    store.save({"rag": {"base_url": "http://localhost:123/v1", "api_key": "secret", "embedding_model": "embed", "dimensions": 1024}})
    doc = search_anything.proposed({"api_key": "", "rerank_model": "rerank"})
    # The per-path values are stored in their row, and the first save after a
    # legacy block writes the rows and drops the flat copies (claunch-pxxn4).
    assert doc["rag"]["sources"]["custom"]["api_key"] == "secret"
    assert "api_key" not in doc["rag"] and "base_url" not in doc["rag"]
    assert "dimensions" not in doc["rag"]
    assert "secret" not in str(search_anything.public_settings())
    # public_settings migrates a configured legacy block into a preset
    # (claunch-rag-preset-always-hn5bc), and with a preset in force the bad
    # connection rows below are not the ones validated -- so exercise the
    # legacy validation path with a fresh no-preset block.
    store.save({"rag": {"source": "custom",
                        "sources": {"custom": {"base_url": "http://localhost:123/v1", "api_key": "secret", "embedding_model": "embed", "rerank_model": ""},
                                    "profile": {"profile": "", "embedding_model": "", "rerank_model": ""}}}})
    for bad in ({"dimensions": 123}, {"batch": 1.5}, {"timeout": float("nan")}, {"base_url": "http://user:pass@host/v1"}):
        with pytest.raises(ValueError):
            search_anything.proposed(bad)


def test_unified_corpus_includes_comments_events_and_session_links(tmp_path):
    root = tmp_path / "repo"
    issue = {"id": "x-1", "title": "board", "description": "body", "assignee": "s1", "created_by": "s2",
             "comments": [{"id": 1, "text": "relay comment needle"}]}
    class Board:
        async def issues(self, root): return [issue]
        async def br(self, root, args):
            row = dict(issue)
            if "--include-comments" not in args:
                row.pop("comments", None)
            return [row]
    session = SimpleNamespace(sdef=SimpleNamespace(name="s1", cwd=str(root), task="task", issue="x-1"))
    async def resolve(cwd, verdicts=None): return root
    service = SimpleNamespace(manager=SimpleNamespace(list=lambda: [session]), board=Board(),
                              known_roots=lambda: [root], resolve_root=resolve,
                              config=lambda: {"index_comments": True})
    obs = SimpleNamespace(load_session=lambda n: {}, reports=SimpleNamespace(rows=lambda n: []))
    search_records.capture("s1", "briefing", {"goal": "kanban needle"}, "2026-09-18")
    docs = asyncio.run(search_anything.Corpus(service, obs).docs())
    comment = next(d for d in docs if d.meta["kind"] == "comment")
    assert "relay comment needle" in comment.chunks[0]
    assert comment.meta["sessions"] == [{"name": "s1", "via": ["link", "assignee"]}]
    for doc in docs:
        if doc.meta["kind"] in ("beads", "comment"):
            assert doc.meta["assignee"] == "s1"
            assert doc.meta["created_by"] == "s2"
    assert any(d.meta["kind"] == "briefing" and "kanban needle" in d.chunks[0] for d in docs)
    # Content beyond the old eight-chunk limit must remain searchable.
    long = search_anything.documents("long", "title", "x" * 30000 + "tail needle")
    assert "tail needle" in long[-1].chunks[0]


def test_opening_task_is_its_own_source_and_outlives_the_registry(tmp_path):
    root = tmp_path / "repo"

    class Board:
        async def issues(self, root): return []
        async def br(self, root, args): return []

    sdef = SimpleNamespace(name="s1", cwd=str(root), task="ship the kanban needle",
                           issue=None, identity="worker w1", note="")
    live = [SimpleNamespace(sdef=sdef, created_at="2026-09-21T00:00:00+00:00")]

    async def resolve(cwd, verdicts=None): return root

    service = SimpleNamespace(manager=SimpleNamespace(list=lambda: list(live)), board=Board(),
                              known_roots=lambda: [], resolve_root=resolve,
                              config=lambda: {"index_comments": True})
    obs = SimpleNamespace(load_session=lambda n: {}, reports=SimpleNamespace(rows=lambda n: []))
    corpus = search_anything.Corpus(service, obs)

    docs = asyncio.run(corpus.docs())
    task_docs = [d for d in docs if d.meta["kind"] == "opening-task"]
    assert len(task_docs) == 1
    assert "ship the kanban needle" in task_docs[0].chunks[0]
    # A result the reader can open: the record endpoint returns the whole task.
    assert task_docs[0].meta["source_url"] == "api/search/records/s1/opening-task"
    assert task_docs[0].meta["href"] == "#/s/s1"
    # One match, one result: the session's own document no longer repeats it.
    session_doc = next(d for d in docs if d.meta["kind"] == "session")
    assert "ship the kanban needle" not in session_doc.chunks[0]
    assert "worker w1" in session_doc.chunks[0]

    # The registry entry is what a clear removes; the opening task is not.
    live.clear()
    docs = asyncio.run(corpus.docs())
    assert not [d for d in docs if d.meta["kind"] == "session"]
    survivors = [d for d in docs if d.meta["kind"] == "opening-task"]
    assert len(survivors) == 1 and "ship the kanban needle" in survivors[0].chunks[0]


def test_opening_task_record_replaces_itself_and_skips_empty_tasks():
    search_records.capture_task("s2", "first task", "2026-09-21T00:00:00+00:00")
    search_records.capture_task("s2", "second task", "2026-09-21T01:00:00+00:00")
    rows = [r for r in search_records.rows("s2") if r["kind"] == "opening-task"]
    assert len(rows) == 1 and rows[0]["text"] == "second task"
    assert search_records.capture_task("s3", "   ") is None
    assert search_records.capture_task("s3", None) is None
    assert search_records.rows("s3") == []


def test_settings_routes_test_without_saving_and_persist_models(tmp_path):
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        cfg = _cfg(server, watch_interval=0)
        store.save({"rag": cfg})
        service = rag.RagService(root_dir=tmp_path / "index")
        app = web.Application()
        app["rag"] = service
        app["observer"] = SimpleNamespace()
        search_anything.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            response = await client.post("/api/rag/test", json={"embedding_model": "new", "api_key": ""})
            assert response.status == 200
            assert (await response.json())["dimensions"] == 8
            assert store.rag_config()["embedding_model"] == "emb"
            assert "dimensions" not in endpoint.embed_calls[-1]
            assert len(endpoint.rerank_calls) == 1
            response = await client.put("/api/rag/settings", json={"embedding_model": "new", "api_key": ""})
            assert response.status == 200
            assert "rag-secret" not in await response.text()
            assert store.rag_config()["embedding_model"] == "new"
            assert store.rag_config()["api_key"] == "rag-secret"
            class FailedRerank(rag.RagClient):
                async def rerank(self, *args):
                    raise rag.RagError("private provider error")
            service._client_factory = FailedRerank
            response = await client.post("/api/rag/test", json={})
            failure = await response.json()
            assert response.status == 400 and failure["stage"] == "rerank" and failure["dimensions"] == 8
            assert "private provider error" not in str(failure)
            service._client_factory = rag.RagClient
            endpoint.fail_embed = True
            response = await client.post("/api/rag/test", json={})
            assert response.status == 400 and "rag-secret" not in await response.text()
        finally:
            await service.shutdown()
            await client.close()
            await server.close()
    asyncio.run(run())


def test_backfill_pause_resume_routes_flip_the_flag_reported_by_status(tmp_path):
    async def run():
        service = rag.RagService(root_dir=tmp_path / "index")
        app = web.Application()
        app["rag"] = service
        app["observer"] = SimpleNamespace()
        search_anything.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            # /api/rag/status itself is api.py's route; the flag this pair of
            # endpoints flips is what service.status() reports.
            assert service.status()["backfill_paused"] is False
            response = await client.post("/api/rag/backfill/pause")
            assert response.status == 200
            assert (await response.json())["paused"] is True
            assert service.backfill_paused() is True
            # Pausing twice is the same state, not an error.
            response = await client.post("/api/rag/backfill/pause")
            assert (await response.json())["paused"] is True
            response = await client.post("/api/rag/backfill/resume")
            assert response.status == 200
            assert (await response.json())["paused"] is False
            assert service.backfill_paused() is False
            assert service.status()["backfill_paused"] is False
        finally:
            await service.shutdown()
            await client.close()
    asyncio.run(run())


def test_paused_consumer_holds_the_queue_and_resume_drains_it(tmp_path):
    """Pause holds before the dequeue, not mid-pass: the queued key keeps its
    place and a resume drains it without a re-enqueue."""
    async def run():
        service = rag.RagService(
            config=lambda: {**store.RAG_DEFAULTS, "base_url": "http://127.0.0.1:9/v1",
                            "api_key": "k", "embedding_model": "m"},
            root_dir=tmp_path / "index",
        )
        consumed = []
        async def spy_consume(kind, root):
            consumed.append(kind)
        service._consume = spy_consume
        service.pause_backfill()
        try:
            assert service.enqueue("sessions") is True
            await asyncio.sleep(0.05)
            assert consumed == []
            assert service._queue.qsize() == 1
            assert "sessions" in service._pending
            service.resume_backfill()
            for _ in range(200):
                if consumed:
                    break
                await asyncio.sleep(0.01)
            assert consumed == ["sessions"]
            assert service._queue.empty()
            assert not service._pending
        finally:
            await service.shutdown()
    asyncio.run(run())


def test_pause_while_consumer_parked_in_get_holds_the_next_key(tmp_path):
    """The idle consumer parks inside queue.get(); a pause that arrives in
    that window must still hold a key enqueued afterwards — the peer review
    of claunch-fhs7f measured the pass running while paused without this."""
    async def run():
        service = rag.RagService(
            config=lambda: {**store.RAG_DEFAULTS, "base_url": "http://127.0.0.1:9/v1",
                            "api_key": "k", "embedding_model": "m"},
            root_dir=tmp_path / "index",
        )
        consumed = []
        async def spy_consume(kind, root):
            consumed.append(kind)
        service._consume = spy_consume
        try:
            assert service.enqueue("sessions") is True
            for _ in range(200):
                if consumed:
                    break
                await asyncio.sleep(0.01)
            assert consumed == ["sessions"]
            # The consumer is now parked in get(). Pause, then enqueue: the
            # key must wait, not run, until resume.
            service.pause_backfill()
            assert service.enqueue("beads", tmp_path / "board") is True
            await asyncio.sleep(0.1)
            assert consumed == ["sessions"]
            assert service.backfill_paused() is True
            service.resume_backfill()
            for _ in range(200):
                if len(consumed) > 1:
                    break
                await asyncio.sleep(0.01)
            assert consumed == ["sessions", "beads"]
            assert service._queue.empty()
            assert not service._pending
        finally:
            await service.shutdown()
    asyncio.run(run())


def test_all_search_uses_reranker_and_rebuilds_for_endpoint_change(tmp_path):
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        cfg = _cfg(server)
        service = rag.RagService(config=lambda: cfg, root_dir=tmp_path / "index")
        async def docs(progress=None):
            return search_anything.documents("a", "record", "relay needle", kind="checks", sessions=[{"name": "s1"}])
        service.all_docs = docs
        try:
            result = await service.search("unified","relay", wait=10)
            assert result["results"][0]["kind"] == "checks"
            assert result["reranked"] and endpoint.rerank_calls
            class FailedRerank(rag.RagClient):
                async def rerank(self, *args):
                    raise rag.RagError("provider rerank unavailable")
            service._client_factory = FailedRerank
            fallback = await service.search("unified","relay", wait=10)
            assert fallback["results"] and not fallback["reranked"]
            assert fallback["warnings"]
            index = await service._index("unified",None, cfg)
            assert index.dims == 8 and index.entries
            cfg["base_url"] += "/changed"
            assert not (await service._index("unified",None, cfg)).entries
        finally:
            await service.shutdown()
            await server.close()
    asyncio.run(run())


def test_search_answer_reports_the_sessions_state_read_now(tmp_path):
    """The state a result shows is the fleet's state when it was asked for.

    The index is embedded in the background, so a status stored in a
    document's metadata is only as old as the sync that wrote it — and the
    session a person is looking for may have gone busy or been paused since.
    This pins the two places a row can name a session (the row itself, and the
    chips a record carries) against a registry that moved after the index was
    written, and pins that reading it again cost no embedding.
    """

    class Sdef:
        def __init__(self, name):
            self.name = name

    class Sess:
        def __init__(self, name, status="idle", paused_at=None, archived_at=None):
            self.sdef = Sdef(name)
            self._status, self.paused_at, self.archived_at = status, paused_at, archived_at

        def status(self):
            return self._status

    sessions = [Sess("s1", "busy"), Sess("s9", "exited", paused_at="2026-09-20")]
    manager = SimpleNamespace(list=lambda: sessions)

    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        cfg = _cfg(server, watch_interval=0)
        service = rag.RagService(manager=manager, config=lambda: cfg, root_dir=tmp_path / "index")

        async def docs(progress=None):
            return (search_anything.documents("session:s1", "s1", "relay needle", kind="session",
                                              name="s1", sessions=[{"name": "s1"}], href="#/s/s1")
                    + search_anything.documents("beads:r:x-1", "x-1 · board", "relay needle",
                                                kind="beads", sessions=[{"name": "s1"}, {"name": "s9"},
                                                                        {"name": "s7"}]))

        service.all_docs = docs
        try:
            result = await service.search("unified","relay", wait=10, rerank=False)
            session_row = next(r for r in result["results"] if r["kind"] == "session")
            assert session_row["name"] == "s1"
            assert (session_row["status"], session_row["paused"], session_row["archived"]) == ("busy", False, False)
            assert session_row["sessions"][0]["status"] == "busy"
            record = next(r for r in result["results"] if r["kind"] == "beads")
            chips = {chip["name"]: chip for chip in record["sessions"]}
            assert chips["s1"]["status"] == "busy" and chips["s1"]["paused"] is False
            assert chips["s9"]["status"] == "exited" and chips["s9"]["paused"] is True
            # A name the registry does not hold stays exactly as it was
            # indexed: there is no live state to put beside it.
            assert chips["s7"] == {"name": "s7"}
            # The registry moves on; the next answer says so, and costs no
            # endpoint call at all — a state read from the registry is not a
            # reason to re-embed the corpus, and the repeated query answers
            # from the query-vector cache.
            embedded = len(endpoint.embed_calls)
            sessions[0]._status = "idle"
            again = await service.search("unified","relay", wait=10, rerank=False)
            assert next(r for r in again["results"] if r["kind"] == "session")["status"] == "idle"
            assert len(endpoint.embed_calls) == embedded
            assert again["timing"]["embed_cached"] is True
        finally:
            await service.shutdown()
            await server.close()

    asyncio.run(run())


def test_board_and_record_changes_queue_unified_search(tmp_path):
    service = rag.RagService()
    service.all_docs = object()
    queued = []
    service.enqueue = lambda kind, root=None, **_kw: queued.append(kind)
    service.on_board_write(tmp_path)
    assert queued == ["beads", "unified"]
    queued.clear()
    service._board_moved(tmp_path)
    assert queued == ["beads", "unified"]
    queued.clear()
    hook = lambda: queued.append("unified")
    search_records.change_hooks.append(hook)
    try:
        search_records.capture("s1", "checks", {"answer": "yes"}, "2026-09-18")
        search_records.capture("s1", "checks", {"answer": "yes"}, "2026-09-18")
        assert queued == ["unified"]
    finally:
        search_records.change_hooks.remove(hook)


def test_rerank_candidates_are_cut_to_rerank_chars(tmp_path):
    """A candidate reaches the reranker as its title and RERANK_CHARS of body.

    The unified corpus keeps a whole chunk as a result's excerpt so the page
    can show any part of a long issue, and that excerpt is what the reranker
    text is built from. Uncut, a 30-result screen sent five times the
    reranker's intended budget per document; it was measured at 18.6 s of a
    29.7 s search.
    """

    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        cfg = _cfg(server, watch_interval=0, rerank_top=2)
        service = rag.RagService(config=lambda: cfg, root_dir=tmp_path / "index")

        async def docs(progress=None):
            body = "relay " + ("padding " * 900)
            return (search_anything.documents("beads:r:x-1", "x-1 long issue", body, kind="beads")
                    + search_anything.documents("beads:r:x-2", "x-2 long issue", body, kind="beads"))

        service.all_docs = docs
        try:
            result = await service.search("unified","relay", wait=10)
            assert result["reranked"] is True
            sent = endpoint.rerank_calls[-1]["documents"]
            assert len(sent) == 2
            for text in sent:
                title, _, excerpt = text.partition(chr(10))
                assert len(excerpt) <= rag.RERANK_CHARS
                assert title.startswith("x-")
            # The result itself still carries the whole chunk it was indexed
            # from: cutting is what the reranker reads, not what the page shows.
            assert len(result["results"][0]["excerpt"]) > rag.RERANK_CHARS
        finally:
            await service.shutdown()
            await server.close()

    asyncio.run(run())


def _stream_corpus(service):
    """Three records in the unified corpus: enough for the reranker to reorder."""
    async def docs(progress=None):
        out = []
        out += search_anything.documents("a", "zebra notes", "relay stripes", kind="checks")
        out += search_anything.documents("b", "relay board", "relay relay relay", kind="checks")
        out += search_anything.documents("c", "other record", "relay once", kind="checks")
        return out
    service.all_docs = docs


def test_body_keyword_rescues_a_document_outside_the_vector_candidates(tmp_path):
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        service = rag.RagService(config=lambda: _cfg(server, candidates=3, rerank_model=""),
                                 root_dir=tmp_path / "index")

        async def docs(progress=None):
            out = search_anything.documents("target", "pytest 프로필 지침",
                "`.beads/issues.jsonl`을 직접 수정 금지", kind="beads", root="A", issue="target")
            for i in range(8):
                out += search_anything.documents(f"noise{i}", "beads unrelated",
                    "ordinary workflow", kind="checks")
            return out

        service.all_docs = docs
        try:
            view = await service.search("unified","issues.jsonl", limit=3, wait=10)
            assert view["results"][0]["id"] == "target:0"
            assert view["results"][0]["lexical"] is True
            assert "직접 수정 금지" in view["results"][0]["excerpt"]
            # The keyword postings are reconstructed from durable metadata.
            await service.shutdown()
            service = rag.RagService(config=lambda: _cfg(server, candidates=3, rerank_model=""),
                                     root_dir=tmp_path / "index")
            service.all_docs = docs
            again = await service.search("unified","issues.jsonl", limit=3, wait=10)
            assert again["results"][0]["id"] == "target:0"
        finally:
            await service.shutdown()
            await server.close()
    asyncio.run(run())


def test_grouped_search_has_diverse_candidates_before_and_after_reranking(tmp_path):
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        service = rag.RagService(config=lambda: _cfg(server, candidates=3, rerank_top=3),
                                 root_dir=tmp_path / "index")

        async def docs(progress=None):
            out = []
            for i in range(20):
                out += search_anything.documents(f"comment:A:x:{i}", "relay issue",
                    "relay " * (i + 1), kind="comment", root="A", issue="x",
                    source_url="api/beads/x?cwd=A")
            out += search_anything.documents("beads:B:x", "relay issue",
                "relay another board", kind="beads", root="B", issue="x")
            out += search_anything.documents("beads:A:y", "relay issue",
                "relay other issue", kind="beads", root="A", issue="y")
            return out

        service.all_docs = docs
        try:
            events = [v async for v in service.search_stream("unified","relay", limit=3, wait=10)]
            assert [event for event, _ in events] == ["ranked", "reranked"]
            for _, view in events:
                rows = view["results"]
                assert len(rows) == 3
                assert {(r["root"], r["issue"]) for r in rows} == {("A", "x"), ("B", "x"), ("A", "y")}
                grouped = next(r for r in rows if (r["root"], r["issue"]) == ("A", "x"))
                assert len(grouped["matches"]) == 2
                assert grouped["source_url"] == "api/beads/x?cwd=A"
            assert len(endpoint.rerank_calls[-1]["documents"]) == 3
            assert all(len(t.partition("\n")[2]) <= rag.RERANK_CHARS
                       for t in endpoint.rerank_calls[-1]["documents"])
        finally:
            await service.shutdown()
            await server.close()
    asyncio.run(run())


def test_search_stream_answers_ranked_before_the_reranker_returns(tmp_path):
    """The first answer does not wait on the reranker.

    The reranker is the slow half of a search: 1.2-11 s on the live endpoint
    against 43-104 ms for the vector ranking (claunch-1sszr). This holds the
    reranker until the ranked answer has been read, so the test fails if the
    stream ever waits for it before yielding.
    """
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        cfg = _cfg(server)
        service = rag.RagService(config=lambda: cfg, root_dir=tmp_path / "index")
        _stream_corpus(service)
        gate = asyncio.Event()

        class HeldRerank(rag.RagClient):
            async def rerank(self, *args):
                await gate.wait()
                return await super().rerank(*args)

        service._client_factory = HeldRerank
        try:
            await service.search("unified","relay", wait=10, rerank=False)  # build the index
            embeds = len(endpoint.embed_calls)
            stream = service.search_stream("unified","relay", wait=10)
            event, ranked = await asyncio.wait_for(stream.__anext__(), 5)
            assert event == "ranked"
            assert ranked["results"] and ranked["rerank_pending"] is True
            assert ranked["reranked"] is False and ranked["timing"]["rerank_ms"] is None
            assert not any("rerank_score" in row for row in ranked["results"])
            assert not endpoint.rerank_calls
            gate.set()
            event, reranked = await asyncio.wait_for(stream.__anext__(), 5)
            assert event == "reranked"
            assert reranked["reranked"] is True and reranked["rerank_pending"] is False
            assert reranked["timing"]["rerank_ms"] is not None
            assert {r["id"] for r in reranked["results"]} == {r["id"] for r in ranked["results"]}
            with pytest.raises(StopAsyncIteration):
                await stream.__anext__()
            # One query embedding serves both answers.
            assert len(endpoint.embed_calls) <= embeds + 1
        finally:
            await service.shutdown()
            await server.close()
    asyncio.run(run())


def test_search_stream_keeps_the_ranked_answer_when_the_reranker_fails(tmp_path):
    """A reranker failure after ``ranked`` went out is an ``error`` event that
    carries the same results, so a page keeps what it is showing; ``search()``
    keeps its old contract on top of the stream (fall back for ``all``)."""
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        cfg = _cfg(server)
        service = rag.RagService(config=lambda: cfg, root_dir=tmp_path / "index")
        _stream_corpus(service)

        class FailedRerank(rag.RagClient):
            async def rerank(self, *args):
                raise rag.RagError("provider rerank unavailable")

        try:
            await service.search("unified","relay", wait=10, rerank=False)
            service._client_factory = FailedRerank
            events = [e async for e in service.search_stream("unified","relay", wait=10)]
            assert [name for name, _ in events] == ["ranked", "error"]
            ranked, failed = events[0][1], events[1][1]
            assert failed["results"] == ranked["results"]
            assert failed["error"] == "provider rerank unavailable"
            assert failed["warnings"] and failed["rerank_pending"] is False
            fallback = await service.search("unified","relay", wait=10)
            assert "error" not in fallback and fallback["warnings"] and not fallback["reranked"]
        finally:
            await service.shutdown()
            await server.close()
    asyncio.run(run())


def test_search_without_a_reranker_streams_one_event(tmp_path):
    """No reranker configured: ``ranked`` says nothing else is coming and the
    stream ends there."""
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        cfg = _cfg(server, rerank_model="")
        service = rag.RagService(config=lambda: cfg, root_dir=tmp_path / "index")
        _stream_corpus(service)
        try:
            events = [e async for e in service.search_stream("unified","relay", wait=10)]
            assert [name for name, _ in events] == ["ranked"]
            assert events[0][1]["rerank_pending"] is False
            assert not endpoint.rerank_calls
        finally:
            await service.shutdown()
            await server.close()
    asyncio.run(run())


def _read_sse(text):
    """``[(event, data)]`` from a server-sent event body."""
    out = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        if "event" in fields:
            out.append((fields["event"], json.loads(fields["data"])))
    return out


def test_active_search_filters_before_limits_and_refreshes_liveness(tmp_path):
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        cfg = _cfg(server, candidates=2, rerank_top=2, watch_interval=0)
        live = SimpleNamespace(sdef=SimpleNamespace(name="live"), exited=False)
        sessions = [live, SimpleNamespace(sdef=SimpleNamespace(name="dead"), exited=True),
                    SimpleNamespace(sdef=SimpleNamespace(name="paused"), exited=True, paused_at="now"),
                    SimpleNamespace(sdef=SimpleNamespace(name="archived"), exited=False, archived_at="now")]
        service = rag.RagService(config=lambda: cfg, root_dir=tmp_path / "index",
                                 manager=SimpleNamespace(list=lambda: sessions))

        async def docs(progress=None):
            out = []
            # Many irrelevant exact and vector matches must not exhaust the
            # candidate window before the live task and owned board record.
            for i in range(30):
                out += search_anything.documents(f"dead{i}", "relay", "relay", kind="checks", sessions=[{"name": "dead"}])
            for name in ("paused", "archived", "removed"):
                out += search_anything.documents(name, "relay", "relay", kind="opening-task", sessions=[{"name": name}])
            out += search_anything.documents("live-task", "relay task", "relay task details", kind="opening-task", sessions=[{"name": "live"}])
            for name in ("dead", "paused", "archived", "removed", None):
                for kind in ("beads", "comment"):
                    out += search_anything.documents(f"irrelevant-{kind}-{name}", "relay", "relay details",
                                                     kind=kind, assignee=name, created_by=name,
                                                     sessions=[{"name": "live", "via": ["link", "task"]}])
            out += search_anything.documents("board", "relay board", "relay closed issue", kind="beads",
                                             assignee="live", created_by="dead", sessions=[])
            out += search_anything.documents("comment", "relay comment", "relay comment details", kind="comment",
                                             assignee="dead", created_by="live", sessions=[])
            return out
        service.all_docs = docs
        try:
            general = await service.search("unified","relay", limit=50, wait=10, rerank=False)
            assert any(r["id"].startswith("dead") for r in general["results"])
            active = await service.search("unified","relay", limit=3, mode="active", wait=10)
            assert {r["id"] for r in active["results"]} == {"live-task:0", "board:0", "comment:0"}
            assert all("dead" not in text for text in endpoint.rerank_calls[-1]["documents"])
            partial = await service.search("unified","relay unmatched-title-word", limit=2, mode="active", wait=0)
            assert len(partial["results"]) == 2
            # BM25 admits the matching term even when another query term is absent.
            assert all(r["lexical"] and r["id"] in {"live-task:0", "board:0", "comment:0"}
                       for r in partial["results"])
            stream = service.search_stream("unified","relay", limit=3, mode="active", wait=0)
            _, first = await stream.__anext__()
            assert any(r["id"] == "live-task:0" for r in first["results"])
            live.exited = True
            _, reranked = await stream.__anext__()
            assert reranked["results"] == []
            await stream.aclose()
            # Reusing the same index must reflect process exit without a sync.
            active = await service.search("unified","relay", limit=3, mode="active", wait=0)
            assert active["results"] == []
            live.exited = False
            live.archived_at = "now"
            active = await service.search("unified","relay", mode="active", wait=0)
            assert active["results"] == []
            live.archived_at = None
            restored = await service.search("unified","relay", mode="active", wait=0)
            assert {r["id"] for r in restored["results"]} == {"live-task:0", "board:0", "comment:0"}
            service.manager = None
            active = await service.search("unified","relay", mode="active", wait=0)
            assert active["results"] == []
        finally:
            await service.shutdown()
            await server.close()
    asyncio.run(run())


def test_active_beads_ownership_changes_without_text_changes(tmp_path):
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        cfg = _cfg(server, watch_interval=0)
        corpus, sessions = _world(tmp_path)
        for session in sessions:
            session.exited = False
        issue = (await corpus.service.board.issues(tmp_path))[0]
        # A link/task reference alone must never qualify either passage.
        sessions[0].sdef.issue = issue["id"]
        sessions[0].sdef.task = "issue: " + issue["id"]
        service = rag.RagService(config=lambda: cfg, root_dir=tmp_path / "index",
                                 manager=corpus.service.manager)
        service.all_docs = corpus.docs

        async def board_results():
            await service.wait_sync(service.ensure_sync("unified",None), 10)
            result = await service.search("unified","board", mode="active", limit=50, wait=10, rerank=False)
            # Search starts another background pass on a populated index.
            # Finish it before the fixture mutates the next ownership field.
            await service.wait_sync(service.ensure_sync("unified",None), 10)
            return [r for r in result["results"] if r["kind"] in ("beads", "comment")]

        async def assert_owned_group():
            rows = await board_results()
            assert len(rows) == 1
            assert rows[0]["issue"] == issue["id"]
            assert {rows[0]["kind"], *(m["kind"] for m in rows[0].get("matches", []))} == {"beads", "comment"}

        try:
            assert await board_results() == []
            issue["assignee"] = "s1"
            await assert_owned_group()
            issue["assignee"] = "unknown"
            assert await board_results() == []
            issue["created_by"] = "s2"
            await assert_owned_group()
            sessions[2].exited = True
            assert await board_results() == []
            # An active assignee still qualifies an issue with a dead creator.
            issue["assignee"] = "s1"
            await assert_owned_group()
            sessions[1].archived_at = "now"
            assert await board_results() == []
        finally:
            await service.shutdown()
            await server.close()
    asyncio.run(run())


def test_search_stream_route_speaks_server_sent_events(tmp_path):
    """``GET /api/search/stream``: two events in order on one response; a
    request that fails validation is plain JSON with the status the JSON
    route uses, before any stream starts."""
    from claude_launcher.daemon import api

    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        cfg = _cfg(server, watch_interval=0)
        store.save({"rag": cfg})
        service = rag.RagService(root_dir=tmp_path / "index")
        _stream_corpus(service)
        app = web.Application()
        app["rag"] = service
        app.router.add_get("/api/search/stream", api.h_search_stream)
        app.router.add_get("/api/search", api.h_search)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            response = await client.get("/api/search/stream",
                                        params={"q": "relay", "kind": "unified", "wait": "10"})
            assert response.status == 200
            assert response.headers["Content-Type"].startswith("text/event-stream")
            events = _read_sse(await response.text())
            assert [name for name, _ in events] == ["ranked", "reranked"]
            assert events[0][1]["rerank_pending"] is True
            assert events[1][1]["reranked"] is True
            # The combined corpus is `unified`; `all` was its name before the
            # rename and is refused now, with the 400 listing the names that
            # answer (claunch-7aujp.1).
            response = await client.get("/api/search", params={"q": "relay", "kind": "unified"})
            assert response.status == 200
            assert (await response.json())["kind"] == "unified"
            for route in ("/api/search", "/api/search/stream"):
                response = await client.get(route, params={"q": "relay", "kind": "all"})
                assert response.status == 400
                assert (await response.json())["error"] == "kind must be one of beads, sessions, unified"
            response = await client.get("/api/search/stream", params={"q": "", "kind": "unified"})
            assert response.status == 400 and (await response.json())["error"] == "q is required"
            response = await client.get("/api/search/stream", params={"q": "x", "kind": "nope"})
            assert response.status == 400
            for route in ("/api/search", "/api/search/stream"):
                response = await client.get(route, params={"q": "relay", "kind": "unified", "mode": "active"})
                assert response.status == 200
                views = [v for _, v in _read_sse(await response.text())] if route.endswith("stream") else [await response.json()]
                assert views and all(v["results"] == [] for v in views)
                for params in ({"kind": "unified", "mode": "invalid"}, {"kind": "sessions", "mode": "active"}):
                    response = await client.get(route, params={"q": "relay", **params})
                    assert response.status == 400
        finally:
            await service.shutdown()
            await client.close()
            await server.close()
    asyncio.run(run())


def test_import_current_reads_only_the_sessions_it_imports(monkeypatch):
    """The first Observer snapshot after a start ran ``import_current``,
    which read and decoded every record to learn which sessions already had
    a briefing or checks row -- 0.6 s of event loop on this machine
    (claunch-fh8u1). It asks the key for those sessions alone now."""
    from claude_launcher.daemon import briefing
    search_records.remember_many([
        (f"other{i}", [{"id": str(j), "kind": "observer", "text": "x", "at": str(j)} for j in range(50)])
        for i in range(20)
    ])
    status_checks.set_entries([{"id": "c1", "name": "tests", "question": "Tests pass?"}])
    status_checks.report("s1", [{"id": "c1", "answer": "yes"}])
    status_checks.report("s2", [{"id": "c1", "answer": "no"}])
    search_records.capture("s2", "checks", {"id": "c1", "answer": "old"}, "0")
    monkeypatch.setattr(briefing, "_restore_cache", lambda: None)
    monkeypatch.setattr(briefing, "_cache", {"s3": ((), {"briefing": {"goal": "g"}, "generated_at": "5"})})

    decoded = []
    real_loads = search_records.json.loads
    monkeypatch.setattr(search_records.json, "loads", lambda s, *a, **k: decoded.append(s) or real_loads(s, *a, **k))
    monkeypatch.setattr(search_records, "rows", lambda *a, **k: pytest.fail("import_current read every row"))

    search_records.import_current()
    # The status-check file is decoded too; no record payload is.
    assert not [s for s in decoded if '"origin": "record"' in s]
    assert search_records.kinds_present([("s1", "checks"), ("s2", "checks"), ("s3", "briefing"),
                                         ("s3", "checks"), ("other1", "checks")]) == {
        ("s1", "checks"), ("s2", "checks"), ("s3", "briefing")}

    # A second pass finds them all and writes nothing.
    monkeypatch.setattr(search_records, "capture", lambda *a, **k: pytest.fail("imported twice"))
    search_records.import_current()


def _rag_profile(name="ds4", *, provider="fireworks", api_key="fw-secret",
                 endpoints=None):
    """A profile whose provider serves an OpenAI-compatible API (claunch-dkrqf)."""
    from claude_launcher import profile
    profile.create(name)

    def mutate(doc):
        doc.setdefault("providers", {})[provider] = {
            "api_key": api_key,
            "endpoints": {"openai": "https://api.fireworks.ai/inference/v1"} if endpoints is None else endpoints,
            "models": {"default": "accounts/fireworks/models/deepseek-v4p1-flash"},
        }
        doc.setdefault("profiles", {}).setdefault(name, {})["provider"] = provider
    store.update(mutate)


def test_a_block_without_source_reads_as_the_typed_endpoint():
    cfg = store.rag_config({"rag": {"base_url": "http://localhost:8000/v1", "api_key": "k",
                                    "embedding_model": "e", "profile": "ds4"}})
    assert cfg["source"] == "custom"
    assert (cfg["base_url"], cfg["api_key"]) == ("http://localhost:8000/v1", "k")
    assert store.rag_configured(cfg)


def test_profile_source_uses_the_profile_backend_and_keeps_the_typed_pair():
    _rag_profile()
    store.update(lambda doc: doc.__setitem__("rag", {
        "base_url": "http://localhost:8000/v1", "api_key": "local-secret", "embedding_model": "embed"}))
    doc = search_anything.proposed({"source": "profile", "profile": "ds4", "api_key": ""})
    # Both paths stay in the file; only the choice moved.
    assert doc["rag"]["sources"]["custom"]["base_url"] == "http://localhost:8000/v1"
    assert doc["rag"]["sources"]["custom"]["api_key"] == "local-secret"
    cfg = store.rag_config(doc)
    assert cfg["source"] == "profile" and not cfg["profile_error"]
    assert cfg["base_url"] == "https://api.fireworks.ai/inference/v1"
    assert cfg["api_key"] == "fw-secret"
    store.save(doc)
    public = search_anything.public_settings()
    # The first card read migrates the legacy block into a preset named
    # after the model (claunch-rag-preset-always-hn5bc); the card edits
    # presets now, so the pointer and the preset row are what it is told.
    assert public["preset"] == "embed"
    assert public["presets"][0]["profile"] == "ds4"
    assert public["resolved"] == {"base_url": "https://api.fireworks.ai/inference/v1", "has_key": True}
    assert public["configured"]
    assert [row["name"] for row in public["profiles"]] == ["ds4"]
    assert "fw-secret" not in str(public) and "local-secret" not in str(public)


def test_the_environment_key_belongs_to_the_custom_endpoint(monkeypatch):
    _rag_profile()
    monkeypatch.setenv("CLAUNCH_RAG_API_KEY", "env-secret")
    block = {"base_url": "http://localhost:8000/v1", "embedding_model": "e", "profile": "ds4"}
    assert store.rag_config({"rag": {**block, "source": "custom"}})["api_key"] == "env-secret"
    assert store.rag_config({**store.load(), "rag": {**block, "source": "profile"}})["api_key"] == "fw-secret"


def test_switching_the_connection_keeps_each_paths_model_ids():
    """claunch-pxxn4: the two connection paths keep their own model ids.

    A local oMLX server and a provider name their embedding models differently,
    and sharing one pair of fields meant that choosing a path overwrote the
    other path's names. Each row is now saved and read on its own, in both
    directions, and switching the radio does not need the unused path to have
    a usable address yet.
    """
    _rag_profile()
    store.save({**store.load(), "rag": {"sources": {
        "custom": {"base_url": "http://localhost:8000/v1", "api_key": "local-secret",
                   "embedding_model": "omlx-embed", "rerank_model": "omlx-rerank"},
        "profile": {"profile": "ds4", "embedding_model": "fw-embed", "rerank_model": ""},
    }, "source": "custom"}})
    # (a) profile -> custom: the custom path's ids are the ones that come back.
    store.save(search_anything.proposed({"source": "profile"}))
    assert store.rag_config()["embedding_model"] == "fw-embed"
    store.save(search_anything.proposed({"source": "custom"}))
    cfg = store.rag_config()
    assert cfg["source"] == "custom"
    assert (cfg["embedding_model"], cfg["rerank_model"]) == ("omlx-embed", "omlx-rerank")

    # (b) the other direction, with the custom ids replaced while in force.
    store.save(search_anything.proposed({"source": "custom", "embedding_model": "omlx-2"}))
    store.save(search_anything.proposed({"source": "profile"}))
    assert store.rag_config()["embedding_model"] == "fw-embed"
    store.save(search_anything.proposed({"source": "custom"}))
    assert store.rag_config()["embedding_model"] == "omlx-2"
    assert store.load()["rag"]["sources"]["profile"]["embedding_model"] == "fw-embed"

    # The card posts both rows; the path not in force keeps what it had.
    doc = search_anything.proposed({"source": "profile", "sources": {
        "profile": {"profile": "ds4", "embedding_model": "fw-2", "rerank_model": ""},
        "custom": {"base_url": "http://localhost:8000/v1", "embedding_model": "omlx-2",
                   "rerank_model": "omlx-rerank"}}})
    assert doc["rag"]["sources"]["custom"]["embedding_model"] == "omlx-2"
    assert store.rag_config(doc)["embedding_model"] == "fw-2"

    # A path with no address yet does not block choosing the other one.
    store.save({**store.load(), "rag": {"sources": {"profile": {"profile": "ds4", "embedding_model": "fw-embed"}},
                                        "source": "profile"}})
    assert search_anything.proposed({"source": "profile", "profile": "ds4"})["rag"]["source"] == "profile"


def test_a_legacy_block_feeds_both_rows_and_the_first_save_splits_them():
    """(c) A block written before the rows existed had one set of values.

    That one set is what both paths meant then, so both rows start from it --
    that reading is the migration. The first save writes the rows and drops the
    flat copies, so the two can then disagree without the flat copy going stale.
    """
    _rag_profile()
    store.save({**store.load(), "rag": {"base_url": "http://localhost:8000/v1", "api_key": "local-secret",
                                        "embedding_model": "legacy-embed", "rerank_model": "legacy-rerank",
                                        "profile": "ds4"}})
    rows = store.rag_source_rows(store.load()["rag"])
    assert rows["custom"]["embedding_model"] == "legacy-embed"
    assert rows["profile"]["embedding_model"] == "legacy-embed"
    assert rows["profile"]["profile"] == "ds4"
    assert rows["custom"]["base_url"] == "http://localhost:8000/v1"

    doc = search_anything.proposed({"source": "profile", "embedding_model": "fw-embed"})
    assert doc["rag"]["sources"]["custom"]["embedding_model"] == "legacy-embed"
    assert set(doc["rag"]) & {"base_url", "api_key", "profile", "embedding_model", "rerank_model"} == set()
    # The rows are now the only place those values live, and they disagree.
    assert store.rag_config(doc)["embedding_model"] == "fw-embed"
    assert store.rag_config({**doc, "rag": {**doc["rag"], "source": "custom"}})["embedding_model"] == "legacy-embed"


def test_a_stale_profile_name_does_not_block_a_custom_save():
    """The row out of force is kept, not validated (claunch-pxxn4 review).

    The card sends both rows on every save, so "the body carried the profile
    row" is always true and cannot mean "the profile path is the one being
    chosen". A profile the person deleted therefore used to block a custom
    save -- the reader had to fix a path they were not using. The stale name
    stays in the file so switching back restores it, and ``profile_error``
    diagnoses it at that point.
    """
    _rag_profile()
    store.save({**store.load(), "rag": {"sources": {
        "custom": {"base_url": "http://localhost:8000/v1", "api_key": "k",
                   "embedding_model": "omlx-embed", "rerank_model": ""},
        "profile": {"profile": "gone", "embedding_model": "fw-embed", "rerank_model": ""},
    }, "source": "profile"}})
    # The card's shape: both rows, the custom one chosen.
    doc = search_anything.proposed({"source": "custom", "sources": {
        "custom": {"base_url": "http://localhost:8000/v1", "api_key": "",
                   "embedding_model": "omlx-2", "rerank_model": ""},
        "profile": {"profile": "gone", "embedding_model": "fw-embed", "rerank_model": ""}}})
    assert doc["rag"]["sources"]["custom"]["embedding_model"] == "omlx-2"
    assert doc["rag"]["sources"]["profile"]["profile"] == "gone"  # kept, not dropped
    assert store.rag_config(doc)["embedding_model"] == "omlx-2"
    # Choosing that path is where the missing profile is reported.
    switched = {**doc, "rag": {**doc["rag"], "source": "profile"}}
    assert store.rag_config(switched)["profile_error"]
    with pytest.raises(ValueError):
        search_anything.proposed({"source": "profile"})


def test_a_legacy_stale_profile_name_does_not_block_the_first_save():
    """Same, for a block written before the rows existed: its flat ``profile``
    becomes the profile row's initial value, and that name may be gone. The
    first custom save must still go through."""
    _rag_profile()
    store.save({**store.load(), "rag": {"base_url": "http://localhost:8000/v1", "api_key": "k",
                                        "embedding_model": "embed", "profile": "gone"}})
    # The card's shape again: the first save after a legacy block carries both
    # rows, the profile one seeded from that flat ``profile``.
    doc = search_anything.proposed({"source": "custom", "sources": {
        "custom": {"base_url": "http://localhost:8000/v1", "api_key": "",
                   "embedding_model": "embed", "rerank_model": ""},
        "profile": {"profile": "gone", "embedding_model": "", "rerank_model": ""}}})
    assert doc["rag"]["sources"]["custom"]["embedding_model"] == "embed"
    assert doc["rag"]["sources"]["profile"]["profile"] == "gone"
    assert store.rag_config(doc)["embedding_model"] == "embed"


def test_an_empty_password_in_the_row_keeps_the_saved_secret():
    """The card's rows carry ``api_key: ""`` when the field was left blank.

    That blank means "unchanged", not "erase": the reader never sees the saved
    key, so posting the field back empty is the only thing the form can do. The
    row shape reaches this through its own branch (``sources``), which is why
    one test covers the flat body's ``api_key: ""`` and this one the rows'
    (claunch-pxxn4 leader review: a mutation dropping that branch passed).
    """
    _rag_profile()
    store.save({**store.load(), "rag": {"sources": {
        "custom": {"base_url": "http://localhost:8000/v1", "api_key": "local-secret",
                   "embedding_model": "omlx-embed", "rerank_model": ""},
        "profile": {"profile": "ds4", "embedding_model": "fw-embed", "rerank_model": ""},
    }, "source": "custom"}})
    doc = search_anything.proposed({"source": "custom", "sources": {
        "custom": {"base_url": "http://localhost:8000/v1", "api_key": "",
                   "embedding_model": "omlx-2", "rerank_model": ""}}})
    assert doc["rag"]["sources"]["custom"]["api_key"] == "local-secret"
    assert doc["rag"]["sources"]["custom"]["embedding_model"] == "omlx-2"
    # A row that omits the key entirely keeps it too.
    doc = search_anything.proposed({"source": "custom", "sources": {
        "custom": {"base_url": "http://localhost:8000/v1", "embedding_model": "omlx-3"}}})
    assert doc["rag"]["sources"]["custom"]["api_key"] == "local-secret"
    # A non-empty value replaces it.
    doc = search_anything.proposed({"source": "custom", "sources": {
        "custom": {"base_url": "http://localhost:8000/v1", "api_key": "new-secret"}}})
    assert doc["rag"]["sources"]["custom"]["api_key"] == "new-secret"


def test_the_settings_card_is_told_both_rows_and_no_secret():
    """``public_settings()`` feeds each path's model ids to the card.

    Without ``sources`` the card cannot show the ids of the path that is not in
    force, so switching the radio would appear to have changed the models --
    the defect claunch-pxxn4 fixes. ``api_key`` must not ride along in the row:
    the card posts these rows straight back and ``_check_source_row`` refuses an
    unknown key, so a secret in the row would also break every save
    (claunch-pxxn4 leader review: a mutation dropping ``sources`` passed).
    """
    _rag_profile()
    store.save({**store.load(), "rag": {"sources": {
        "custom": {"base_url": "http://localhost:8000/v1", "api_key": "local-secret",
                   "embedding_model": "omlx-embed", "rerank_model": "omlx-rerank"},
        "profile": {"profile": "ds4", "embedding_model": "fw-embed", "rerank_model": ""},
    }, "source": "profile"}})
    public = search_anything.public_settings()
    # The first read migrates the legacy rows into a preset (named after the
    # in-force model), which becomes the pointer — the card edits presets.
    assert public["preset"] == "fw-embed"
    assert set(public["sources"]) == {"custom", "profile"}
    assert public["sources"]["custom"]["embedding_model"] == "omlx-embed"
    assert public["sources"]["custom"]["rerank_model"] == "omlx-rerank"
    assert public["sources"]["profile"] == {"profile": "ds4", "embedding_model": "fw-embed", "rerank_model": ""}
    assert "api_key" not in public["sources"]["custom"]
    assert "local-secret" not in str(public) and "fw-secret" not in str(public)
    # api_key_set describes the row the card edits (the active preset): a
    # profile-source preset carries no typed key. The legacy custom row
    # still holds local-secret on file — proven by the PUT below preserving
    # it through an empty field.
    assert not public["api_key_set"]
    # Every row sails through the save's own check, since the card posts it back.
    assert search_anything.proposed({"source": "profile", "sources": public["sources"]})["rag"]["source"] == "profile"


def test_profile_source_validation():
    _rag_profile()
    _rag_profile("anthropic-only", provider="anth", endpoints={"anthropic": "https://example.test/anthropic"})
    store.save({**store.load(), "rag": {"embedding_model": "e"}})
    # A profile-backed block needs no typed address.
    assert search_anything.proposed({"source": "profile", "profile": "ds4"})["rag"]["source"] == "profile"
    for bad in ({"source": "other"}, {"source": "profile"}, {"source": "profile", "profile": "no-such"},
                {"source": "profile", "profile": "anthropic-only"}, {"source": "custom"}):
        with pytest.raises(ValueError):
            search_anything.proposed(bad)
    rows = search_anything.profile_rows()
    assert [row["name"] for row in rows] == ["ds4"]
    cfg = store.rag_config({**store.load(), "rag": {"source": "profile", "profile": "no-such", "embedding_model": "e"}})
    assert cfg["profile_error"] and not store.rag_configured(cfg)


def test_settings_routes_call_the_profile_backend(tmp_path):
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        _rag_profile(endpoints={"openai": str(server.make_url("/v1"))})
        store.save({**store.load(), "rag": _cfg(server, watch_interval=0, base_url="http://localhost:9/v1")})
        service = rag.RagService(root_dir=tmp_path / "index")
        app = web.Application()
        app["rag"] = service
        app["observer"] = SimpleNamespace()
        search_anything.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            response = await client.post("/api/rag/test", json={"source": "profile", "profile": "ds4"})
            assert response.status == 200, await response.text()
            assert endpoint.headers[-1]["Authorization"] == "Bearer fw-secret"
            response = await client.put("/api/rag/settings", json={"source": "profile", "profile": "ds4"})
            assert response.status == 200
            text = await response.text()
            assert "fw-secret" not in text and "rag-secret" not in text
            assert store.load()["rag"]["sources"]["custom"]["base_url"] == "http://localhost:9/v1"
            assert store.rag_config()["base_url"] == str(server.make_url("/v1"))
        finally:
            await service.shutdown()
            await client.close()
            await server.close()
    asyncio.run(run())


def test_settings_routes_round_trip_presets_without_secrets(tmp_path):
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        cfg = _cfg(server, watch_interval=0)
        store.save({"rag": cfg})
        service = rag.RagService(root_dir=tmp_path / "index")
        app = web.Application()
        app["rag"] = service
        app["observer"] = SimpleNamespace()
        search_anything.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            presets = [
                {"id": "local", "source": "custom", "base_url": "http://h:1/v1",
                 "api_key": "first-secret", "embedding_model": "emb-a",
                 "rerank_model": "", "model_key": "shared-key"},
                {"id": "cloud", "source": "custom", "base_url": "http://h:2/v1",
                 "api_key": "second-secret", "embedding_model": "emb-b",
                 "model_key": "shared-key"},
            ]
            response = await client.put("/api/rag/settings",
                                        json={"presets": presets, "preset": "cloud"})
            assert response.status == 200
            body = await response.json()
            # secrets never cross the boundary; whether one is on file does
            assert "first-secret" not in json.dumps(body)
            assert "second-secret" not in json.dumps(body)
            assert body["presets"][0]["api_key_set"] is True
            assert body["preset"] == "cloud"
            assert [p["id"] for p in body["presets"]] == ["local", "cloud"]
            assert body["presets"][0]["model_key"] == "shared-key"

            saved = store.rag_config()
            assert saved["preset"] == "cloud"
            assert saved["model_key"] == "shared-key"  # the active preset's key
            assert saved["embedding_model"] == "emb-b"
            # the secrets actually landed in the file
            stored = store.rag_presets()
            assert stored[0]["api_key"] == "first-secret"
            assert stored[1]["api_key"] == "second-secret"

            # an empty api_key preserves the saved secret under that id
            response = await client.put("/api/rag/settings", json={
                "presets": [{**presets[0], "api_key": ""}, presets[1]]})
            assert response.status == 200
            assert store.rag_presets()[0]["api_key"] == "first-secret"
        finally:
            await service.shutdown()
            await client.close()
            await server.close()

    asyncio.run(run())


def test_settings_routes_refuse_bad_presets(tmp_path):
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        cfg = _cfg(server, watch_interval=0)
        store.save({"rag": cfg})
        service = rag.RagService(root_dir=tmp_path / "index")
        app = web.Application()
        app["rag"] = service
        app["observer"] = SimpleNamespace()
        search_anything.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            good = {"id": "one", "source": "custom", "base_url": "http://h/v1",
                    "api_key": "k", "embedding_model": "emb"}
            for bad, needle in [
                ({"presets": "nope"}, "presets must be a list"),
                ({"presets": [{"id": "Bad Name", "embedding_model": "emb"}]},
                 "lowercase letters, digits and hyphens"),
                ({"presets": [good, dict(good)]}, "duplicate preset id"),
                ({"presets": [good], "preset": "ghost"}, "not one of the saved presets"),
                ({"presets": [good], "preset": 5}, "preset must be text"),
                ({"presets": [{"id": f"p{i}"} for i in range(21)]}, "at most"),
            ]:
                response = await client.put("/api/rag/settings", json=bad)
                assert response.status == 400, bad
                if needle:
                    assert needle in (await response.json())["error"]
            # a failed save leaves the file as it was
            assert store.rag_config()["embedding_model"] == "emb"
        finally:
            await service.shutdown()
            await client.close()
            await server.close()

    asyncio.run(run())


def test_legacy_direct_settings_migrate_into_a_named_preset():
    """claunch-rag-preset-always-hn5bc: the card is preset-only, so a block
    whose pointer resolves to nothing is migrated on the first settings
    read — the pre-preset direct settings become a preset named after the
    embedding model, exactly the backfill the user asked for."""
    store.save({"rag": {"base_url": "http://host/v1", "api_key": "secret-key",
                        "embedding_model": "qwen3-embedding-8b", "rerank_model": "r"}})
    public = search_anything.public_settings()
    assert public["preset"] == "qwen3-embedding-8b"
    row = public["presets"][0]
    assert row["embedding_model"] == "qwen3-embedding-8b"
    assert row["rerank_model"] == "r"
    assert row["api_key_set"] is True
    assert "secret-key" not in json.dumps(public)
    assert store.load()["rag"]["preset"] == "qwen3-embedding-8b"
    # idempotent — a second read adds nothing
    again = search_anything.public_settings()
    assert [p["id"] for p in again["presets"]] == ["qwen3-embedding-8b"]


def test_migration_takes_a_suffix_when_the_model_name_is_taken():
    store.save({"rag": {"base_url": "http://host/v1", "api_key": "k",
                        "embedding_model": "qwen3-embedding-8b",
                        "presets": [{"id": "qwen3-embedding-8b", "source": "custom",
                                     "base_url": "http://other/v1", "api_key": "k2",
                                     "embedding_model": "other-model"}]}})
    public = search_anything.public_settings()
    assert public["preset"] == "qwen3-embedding-8b-2"
    assert [p["id"] for p in public["presets"]] == ["qwen3-embedding-8b", "qwen3-embedding-8b-2"]
    assert public["presets"][1]["base_url"] == "http://host/v1"


def test_migration_wakes_a_dangling_pointer_to_the_first_preset():
    store.save({"rag": {"source": "custom",
                        "sources": {"custom": {"base_url": "", "api_key": "", "embedding_model": "", "rerank_model": ""},
                                    "profile": {"profile": "", "embedding_model": "", "rerank_model": ""}},
                        "presets": [{"id": "only", "source": "custom", "base_url": "http://h/v1",
                                     "api_key": "k", "embedding_model": "m"}]}})
    public = search_anything.public_settings()
    assert public["preset"] == "only"
    assert [p["id"] for p in public["presets"]] == ["only"]


def test_migration_leaves_an_unconfigured_block_alone():
    store.save({"rag": {"source": "custom",
                        "sources": {"custom": {"base_url": "", "api_key": "", "embedding_model": "", "rerank_model": ""},
                                    "profile": {"profile": "", "embedding_model": "", "rerank_model": ""}}}})
    public = search_anything.public_settings()
    assert public["preset"] == ""
    assert public["presets"] == []


def test_base_url_without_a_version_root_is_normalized_for_calls():
    """A bare host answers the protocol paths with 404 (measured live: oMLX
    with no /v1, selftest failing on /embeddings). The stored spelling is
    kept; the call target gains the /v1 root."""
    for typed, called in [("https://omlx.inosphe.work", "https://omlx.inosphe.work/v1"),
                          ("https://omlx.inosphe.work/", "https://omlx.inosphe.work/v1"),
                          ("https://h/v1", "https://h/v1"),
                          ("https://h/openai/v1", "https://h/openai/v1")]:
        cfg = store.rag_config({"rag": {"source": "custom", "base_url": typed,
                                        "api_key": "k", "embedding_model": "m"}})
        assert cfg["base_url"] == called, typed
    # a profile-sourced block borrows its root from the provider, untouched
    assert store.rag_normalize_base_url("") == ""


def test_root_serving_endpoint_opts_out_of_the_v1_correction():
    """claunch-rag-preset-always-hn5bc.1: TEI serves /embeddings at the host
    root, so <host>/v1/embeddings is 404 — the /v1 correction must be
    escapable. The preset row's root_serving flag (or the legacy block's)
    keeps the bare host as the call target; the stored spelling is untouched
    either way."""
    cfg = store.rag_config({"rag": {"source": "custom", "base_url": "https://tei.local",
                                    "api_key": "k", "embedding_model": "m",
                                    "root_serving": True}})
    assert cfg["base_url"] == "https://tei.local"
    assert cfg["root_serving"] is True
    # without the flag the correction stands
    cfg = store.rag_config({"rag": {"source": "custom", "base_url": "https://tei.local",
                                    "api_key": "k", "embedding_model": "m"}})
    assert cfg["base_url"] == "https://tei.local/v1"
    assert cfg["root_serving"] is False
    # a preset row carries its own flag and wins while it is active
    doc = {"rag": {"source": "custom",
                   "presets": [
                       {"id": "tei", "source": "custom", "base_url": "https://tei.local",
                        "api_key": "k", "embedding_model": "m", "root_serving": True},
                       {"id": "plain", "source": "custom", "base_url": "https://h/v1",
                        "api_key": "k", "embedding_model": "m"}],
                   "preset": "tei"}}
    assert store.rag_config(doc)["base_url"] == "https://tei.local"
    doc["rag"]["preset"] = "plain"
    assert store.rag_config(doc)["base_url"] == "https://h/v1"
    # only the exact boolean counts: a truthy string does not become the flag
    cleaned = store.clean_rag_preset({"id": "x", "source": "custom", "base_url": "https://h",
                                      "embedding_model": "m", "root_serving": "yes"})
    assert cleaned == {"id": "x", "base_url": "https://h", "embedding_model": "m"}
    # a hand-set legacy flag travels onto the preset the migration mints —
    # otherwise the preset branch would lose it and the /v1 correction
    # would quietly break the endpoint again
    store.save({"rag": {"source": "custom", "base_url": "https://tei.local",
                        "api_key": "k", "embedding_model": "m", "root_serving": True}})
    public = search_anything.public_settings()
    assert public["presets"][0]["root_serving"] is True
    assert store.rag_config()["base_url"] == "https://tei.local"


def test_settings_routes_round_trip_the_root_serving_flag_and_expose_the_cap(tmp_path):
    """The card checkbox rides the preset row through the settings PUT, the
    active flag answers at the top level, and the saved-list ceiling the
    daemon enforces is surfaced as preset_max so the card can show N/20."""
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        cfg = _cfg(server, watch_interval=0)
        store.save({"rag": cfg})
        service = rag.RagService(root_dir=tmp_path / "index")
        app = web.Application()
        app["rag"] = service
        app["observer"] = SimpleNamespace()
        search_anything.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            response = await client.put("/api/rag/settings", json={
                "presets": [{"id": "tei", "source": "custom", "base_url": "http://tei.local",
                             "api_key": "k", "embedding_model": "emb", "root_serving": True}],
                "preset": "tei"})
            assert response.status == 200
            body = await response.json()
            assert body["presets"][0]["root_serving"] is True
            assert body["root_serving"] is True
            assert body["resolved"]["base_url"] == "http://tei.local"  # no /v1 appended
            assert body["preset_max"] == store.RAG_MAX_PRESETS
            # a non-boolean spelling is refused, not coerced
            response = await client.put("/api/rag/settings", json={"root_serving": "yes"})
            assert response.status == 400
            assert "boolean" in (await response.json())["error"]
        finally:
            await service.shutdown()
            await client.close()
            await server.close()

    asyncio.run(run())


def test_the_comment_switch_round_trips_through_the_settings_routes(tmp_path):
    """``rag.index_comments`` is a block-level setting the corpus reads, so it
    has to be editable from the card and answer on the read the card opens
    with; a non-boolean spelling is refused, not coerced (claunch-cfvwg.5)."""
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        store.save({"rag": _cfg(server, watch_interval=0)})
        service = rag.RagService(root_dir=tmp_path / "index")
        app = web.Application()
        app["rag"] = service
        app["observer"] = SimpleNamespace()
        search_anything.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            body = await (await client.get("/api/rag/settings")).json()
            assert body["index_comments"] is True
            assert store.rag_config()["index_comments"] is True

            response = await client.put("/api/rag/settings", json={"index_comments": False})
            assert response.status == 200, await response.text()
            assert store.rag_config()["index_comments"] is False
            body = await (await client.get("/api/rag/settings")).json()
            assert body["index_comments"] is False

            # The corpus reads the same key the card wrote.
            assert await _corpus_argv_flag(tmp_path) is False

            response = await client.put("/api/rag/settings", json={"index_comments": "no"})
            assert response.status == 400
            assert "boolean" in (await response.json())["error"]
        finally:
            await service.shutdown()
            await client.close()
            await server.close()

    asyncio.run(run())


async def _corpus_argv_flag(tmp_path):
    """What the corpus appends to ``bd show`` under the saved settings now."""
    root = tmp_path / "repo"

    class Board:
        calls = []

        async def issues(self, root):
            return [{"id": "x-1", "title": "t", "updated_at": "1", "comment_count": 0}]

        async def br(self, root, args):
            Board.calls.append(list(args))
            return [{"id": "x-1", "title": "t"}]

    async def resolve(cwd, verdicts=None):
        return root

    service = SimpleNamespace(manager=None, board=Board(), known_roots=lambda: [root],
                              resolve_root=resolve, config=store.rag_config)
    obs = SimpleNamespace(load_session=lambda n: {}, reports=SimpleNamespace(rows=lambda n: []))
    await search_anything.Corpus(service, obs).docs()
    return "--include-comments" in Board.calls[-1]


def test_connection_test_honors_the_root_serving_escape(tmp_path):
    """The probe must exercise the same call shape the save would use: with
    root_serving set, a bare-host TEI endpoint is called at its root."""
    async def run():
        endpoint = Endpoint()
        root_app = web.Application()
        root_app.router.add_post("/embeddings", endpoint.embeddings)
        root_app.router.add_post("/rerank", endpoint.rerank)
        server = TestServer(root_app)
        await server.start_server()
        live = str(server.make_url("/"))
        store.save({"rag": {"source": "custom", "watch_interval": 0,
                            "sources": {"custom": {"base_url": live, "api_key": "k",
                                                   "embedding_model": "m", "rerank_model": ""},
                                        "profile": {"profile": "", "embedding_model": "", "rerank_model": ""}}}})
        service = rag.RagService(root_dir=tmp_path / "index")
        app = web.Application()
        app["rag"] = service
        app["observer"] = SimpleNamespace()
        search_anything.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            body = {"timeout": 2, "root_serving": True,
                    "sources": {"custom": {"base_url": live, "api_key": "k",
                                           "embedding_model": "m", "rerank_model": ""},
                                "profile": {"profile": "", "embedding_model": "", "rerank_model": ""}}}
            calls_before = len(endpoint.embed_calls)
            response = await client.post("/api/rag/test", json=body)
            assert response.status == 200, await response.text()
            assert len(endpoint.embed_calls) > calls_before  # reached the root-serving endpoint
            # without the escape the same address is probed at /v1, which this
            # server does not serve
            body["root_serving"] = False
            response = await client.post("/api/rag/test", json=body)
            assert response.status == 400
        finally:
            await service.shutdown()
            await client.close()
            await server.close()

    asyncio.run(run())


def test_settings_delete_one_preset_drops_only_that_row_and_repoints_the_pointer(tmp_path):
    """claunch-rag-preset-always-hn5bc.2: deletion is a settings PUT carrying
    the list minus the row. The pointer moves to a remaining preset when the
    active one went away, the kept rows' secrets survive, and the deleted
    row's secret leaves the file."""
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        cfg = _cfg(server, watch_interval=0)
        cfg["presets"] = [
            {"id": "one", "source": "custom", "base_url": "http://h:1/v1",
             "api_key": "secret-1", "embedding_model": "emb-a"},
            {"id": "two", "source": "custom", "base_url": "http://h:2/v1",
             "api_key": "secret-2", "embedding_model": "emb-b"},
        ]
        cfg["preset"] = "two"
        store.save({"rag": cfg})
        service = rag.RagService(root_dir=tmp_path / "index")
        app = web.Application()
        app["rag"] = service
        app["observer"] = SimpleNamespace()
        search_anything.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            kept = dict(cfg["presets"][0])
            kept.pop("api_key")
            # the active preset is deleted: the pointer wakes at the first remaining row
            response = await client.put("/api/rag/settings",
                                        json={"presets": [kept], "preset": "one"})
            assert response.status == 200
            assert [p["id"] for p in store.rag_presets()] == ["one"]
            assert store.rag_presets()[0]["api_key"] == "secret-1"  # empty key preserves it
            assert store.rag_config()["preset"] == "one"
            assert "secret-2" not in json.dumps(store.load())
            # an empty list that ever reaches the server is NOT a deletion
            # either — the read-side migration immediately re-wraps the
            # still-alive legacy connection as a model-named preset, so the
            # stored result is one fresh preset, not zero. The card knows
            # this and refuses to delete the last preset up front; this
            # block pins the read-side safety net the refusal text cites.
            response = await client.put("/api/rag/settings", json={"presets": [], "preset": ""})
            assert response.status == 200
            rows = store.rag_presets()
            assert [p["id"] for p in rows] == ["emb"]
            assert store.rag_config()["preset"] == "emb"
            assert rows[0]["base_url"] == cfg["base_url"]
        finally:
            await service.shutdown()
            await client.close()
            await server.close()

    asyncio.run(run())


def test_connection_test_probes_the_screen_rows_not_the_saved_preset(tmp_path):
    """POST /api/rag/test must evaluate what is on the card — the reader
    tests edits before saving. A saved preset in the same body must not
    redirect the probe at the preset's stored connection."""
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        live = str(server.make_url("/v1"))
        store.save({"rag": {
            "source": "custom",
            "watch_interval": 0,
            "presets": [{"id": "saved", "source": "custom", "base_url": live,
                         "api_key": "rag-secret", "embedding_model": "saved-model"}],
            "preset": "saved",
            "sources": {"custom": {"base_url": live, "api_key": "rag-secret",
                                   "embedding_model": "screen-model", "rerank_model": ""},
                        "profile": {"profile": "", "embedding_model": "", "rerank_model": ""}}}})
        service = rag.RagService(root_dir=tmp_path / "index")
        app = web.Application()
        app["rag"] = service
        app["observer"] = SimpleNamespace()
        search_anything.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            calls_before = len(endpoint.embed_calls)
            # screen rows point at the live server while the saved preset is
            # unreachable: the probe succeeds, proving it used the screen
            body = {"preset": "saved", "timeout": 2,
                    "sources": {"custom": {"base_url": live, "api_key": "rag-secret",
                                           "embedding_model": "screen-model", "rerank_model": ""},
                                "profile": {"profile": "", "embedding_model": "", "rerank_model": ""}}}
            response = await client.post("/api/rag/test", json=body)
            assert response.status == 200, await response.text()
            assert len(endpoint.embed_calls) > calls_before
            # and the inverse: screen rows unreachable, saved preset live —
            # the probe fails, so it cannot have used the preset
            body["sources"]["custom"]["base_url"] = "http://localhost:9/v1"
            response = await client.post("/api/rag/test", json=body)
            assert response.status == 400
        finally:
            await service.shutdown()
            await client.close()
            await server.close()
    asyncio.run(run())


def test_settings_save_with_a_preset_validates_the_preset_connection(tmp_path):
    """Only the connection in force is validated: a preset save needs the
    preset's endpoint, and an unresolvable active profile is refused."""
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        cfg = _cfg(server, watch_interval=0)
        store.save({"rag": cfg})
        service = rag.RagService(root_dir=tmp_path / "index")
        app = web.Application()
        app["rag"] = service
        app["observer"] = SimpleNamespace()
        search_anything.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            response = await client.put("/api/rag/settings", json={
                "presets": [{"id": "local", "source": "custom", "api_key": "k",
                             "embedding_model": "emb"}],
                "preset": "local"})
            assert response.status == 400
            assert "base_url" in (await response.json())["error"]
            response = await client.put("/api/rag/settings", json={
                "presets": [{"id": "prof", "source": "profile", "profile": "ghost",
                             "embedding_model": "emb"}],
                "preset": "prof"})
            assert response.status == 400
            # the legacy rows out of force are not validated: a custom save
            # with a preset active ignores the legacy custom row's address
            response = await client.put("/api/rag/settings", json={
                "presets": [{"id": "prof", "source": "profile", "profile": "ghost",
                             "embedding_model": "emb"}],
                "preset": ""})
            assert response.status == 200
        finally:
            await service.shutdown()
            await client.close()
            await server.close()

    asyncio.run(run())


def test_selftest_route_reports_the_sample_against_the_threshold(tmp_path):
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        cfg = _cfg(server, watch_interval=0)
        store.save({"rag": cfg})
        root = tmp_path / "repo"
        (root / ".beads").mkdir(parents=True)
        (root / ".beads" / "beads.db").write_bytes(b"")

        issue = {"id": "x-1", "title": "kanban lanes", "status": "open",
                 "description": "kanban lanes\n\nadd the column"}
        from claude_launcher.daemon import beads as beads_mod
        br = FakeBr([issue])
        board = beads_mod.Board(br, root_for=lambda cwd: root if cwd and str(cwd).startswith(str(root)) else None)
        service = rag.RagService(board=board, root_dir=tmp_path / "index")
        app = web.Application()
        app["rag"] = service
        app["observer"] = SimpleNamespace()
        search_anything.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            prog = service.ensure_sync("beads", root)
            await service.wait_sync(prog, 5)
            assert prog.error is None
            response = await client.post("/api/rag/selftest",
                                         json={"kind": "beads", "cwd": str(root),
                                               "sample": 1, "threshold": 0.5, "top_k": 2})
            assert response.status == 200
            body = await response.json()
            assert body["sampled"] == 1 and body["passed"] == 1 and body["failed"] == 0
            assert body["similarity"]["max"] == pytest.approx(1.0)
            assert "rag-secret" not in json.dumps(body)
            # a beads self test needs a cwd that resolves to a board
            response = await client.post("/api/rag/selftest",
                                         json={"kind": "beads", "cwd": "/nowhere"})
            assert response.status == 400
            response = await client.post("/api/rag/selftest", json={"kind": "nope"})
            assert response.status == 400
            # no body at all: the sessions corpus is the default
            response = await client.post("/api/rag/selftest")
            assert response.status in (200, 400)  # empty registry: 400, nothing to sample
        finally:
            await service.shutdown()
            await client.close()
            await server.close()

    asyncio.run(run())




# -- claunch-fhs7f.1: renaming a preset, and a preset that names its store ----


def _write_store(base, name, *, dims, model, model_key=""):
    """A collection directory plus the sidecar a preset has to match."""
    path = base / f"{name}.zvec"
    path.mkdir(parents=True, exist_ok=True)
    meta = {"format": rag.FORMAT, "model": model, "model_key": model_key,
            "dims": dims, "signature": "", "updated_at": "2026-11-02T00:00:00Z"}
    path.with_suffix(".meta.json").write_text(json.dumps(meta), encoding="utf-8")


def test_the_dbs_route_can_skip_the_size_walk_the_search_card_does_not_draw(tmp_path):
    """The card lists these to find collections no index has opened yet.

    ``/api/rag/dbs`` walks every collection to total its files, which is what
    the DB panel shows and what a listing read on a timer cannot afford.
    ``?sizes=0`` answers the same rows with ``bytes`` 0 and never walks them,
    and the facts the card does draw — the path, the width, the model, the
    identity — are unchanged (claunch-c7vjm).
    """
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        base = tmp_path / "index"
        _write_store(base, "sessions.kept", dims=768, model="emb-a", model_key="kept")
        (base / "sessions.kept.zvec" / "part.parquet").write_bytes(b"x" * 4096)
        _write_store(base, "unified.kept", dims=768, model="emb-a", model_key="kept")
        cfg = _cfg(server, watch_interval=0)
        store.save({"rag": cfg})
        service = rag.RagService(root_dir=base)
        app = web.Application()
        app["rag"] = service
        app["observer"] = SimpleNamespace()
        search_anything.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            full = await client.get("/api/rag/dbs")
            thin = await client.get("/api/rag/dbs?sizes=0")
            assert full.status == 200 and thin.status == 200
            counted = {row["name"]: row for row in (await full.json())["dbs"]}
            light = {row["name"]: row for row in (await thin.json())["dbs"]}
            assert counted["sessions.kept"]["bytes"] == 4096
            assert light["sessions.kept"]["bytes"] == 0
            # Same rows, same facts: only the size is left out.
            assert set(light) == set(counted)
            for name in counted:
                assert {k: v for k, v in light[name].items() if k != "bytes"} == \
                       {k: v for k, v in counted[name].items() if k != "bytes"}
        finally:
            await service.shutdown()
            await client.close()
            await server.close()

    asyncio.run(run())


def test_renaming_a_preset_carries_the_saved_secret_and_stores_no_hint(tmp_path):
    """The id names the row AND files the secret — a rename must move it.

    Without ``renamed_from`` the save looks up the secret under an id nobody
    has written yet and the API key is silently dropped (claunch-fhs7f.1).
    """
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        cfg = _cfg(server, watch_interval=0)
        store.save({"rag": cfg})
        service = rag.RagService(root_dir=tmp_path / "index")
        app = web.Application()
        app["rag"] = service
        app["observer"] = SimpleNamespace()
        search_anything.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            preset = {"id": "old-name", "source": "custom", "base_url": "http://h:1/v1",
                      "api_key": "kept-secret", "embedding_model": "emb-a"}
            response = await client.put("/api/rag/settings",
                                        json={"presets": [preset], "preset": "old-name"})
            assert response.status == 200
            assert store.rag_presets()[0]["api_key"] == "kept-secret"

            renamed = {**preset, "id": "new-name", "api_key": "",
                       "renamed_from": "old-name"}
            response = await client.put("/api/rag/settings",
                                        json={"presets": [renamed], "preset": "new-name"})
            assert response.status == 200
            body = await response.json()
            assert [p["id"] for p in body["presets"]] == ["new-name"]
            assert body["preset"] == "new-name"
            stored = store.rag_presets()
            assert stored[0]["id"] == "new-name"
            assert stored[0]["api_key"] == "kept-secret"
            # the hint is a save-time input, not a field that lands on disk
            assert "renamed_from" not in stored[0]
            assert "renamed_from" not in json.dumps(store.load())
        finally:
            await service.shutdown()
            await client.close()
            await server.close()

    asyncio.run(run())


def test_a_preset_named_db_decides_the_collection_path(tmp_path):
    """``db`` wins over ``model_key``, and an absent one keeps the old rule."""
    service = rag.RagService(root_dir=tmp_path)
    base = tmp_path
    assert service._index_path(base, "sessions", {"db": "kept", "model_key": "m1"}) == base / "sessions.kept.zvec"
    assert service._index_path(base, "sessions", {"model_key": "m1"}) == base / "sessions.m1.zvec"
    assert service._index_path(base, "sessions", {}) == base / "sessions.zvec"

    block = {"preset": "p", "presets": [{"id": "p", "source": "custom",
                                         "base_url": "http://h:1/v1", "api_key": "k",
                                         "embedding_model": "emb-a", "db": "Shared DB"}]}
    cfg = store.rag_config({"rag": block})
    assert cfg["db"] == "shared-db"          # stored as a directory-safe slug
    assert cfg["model_key"] == "emb-a"       # the model identity is unchanged

    block["presets"][0].pop("db")
    cfg = store.rag_config({"rag": block})
    assert cfg["db"] == "emb-a"              # no db: the model identity stands in


def test_a_named_db_that_cannot_hold_the_models_width_is_refused(tmp_path):
    """The save is where a 4096-vs-768 mismatch is caught, not the query."""
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        base = tmp_path / "index"
        # the model this preset uses has built a 768-dimension collection
        _write_store(base, "sessions.emb-a", dims=768, model="emb-a")
        # and the DB it now names holds 4096-dimension vectors
        _write_store(base, "sessions.wide", dims=4096, model="old-model", model_key="wide")
        block = dict(_cfg(server, watch_interval=0))
        block.update({
            "preset": "p",
            "presets": [{"id": "p", "source": "custom", "base_url": "http://h:1/v1",
                         "api_key": "rag-secret", "embedding_model": "emb-a", "db": "wide"}],
        })
        store.save({"rag": block})
        service = rag.RagService(root_dir=base)
        app = web.Application()
        app["rag"] = service
        app["observer"] = SimpleNamespace()
        search_anything.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            response = await client.put("/api/rag/settings", json={
                "presets": [{"id": "p", "source": "custom", "base_url": "http://h:1/v1",
                             "api_key": "rag-secret", "embedding_model": "emb-a", "db": "wide"}],
                "preset": "p",
            })
            assert response.status == 400
            error = (await response.json())["error"]
            assert "4096" in error and "768" in error and "wide" in error

            # the same model against a DB of its own width saves
            response = await client.put("/api/rag/settings", json={
                "presets": [{"id": "p", "source": "custom", "base_url": "http://h:1/v1",
                             "api_key": "rag-secret", "embedding_model": "emb-a",
                             "db": "emb-a"}],
                "preset": "p",
            })
            assert response.status == 200
        finally:
            await service.shutdown()
            await client.close()
            await server.close()

    asyncio.run(run())


def test_a_derived_db_is_width_checked_and_a_measured_probe_wins(tmp_path):
    """The common preset names no ``db`` — its identity is the model's.

    Only a stored ``db`` was checked before, so the preset nobody configured
    by hand could save a model of one width over a collection of another and
    fail at the first query (claunch-i2i95). The probe is the width the
    card's connection test just measured, which beats a sidecar that may
    predate a server changing its output width under the same model name.
    """
    base = tmp_path / "index"
    _write_store(base, "sessions.emb-a", dims=4096, model="emb-a", model_key="emb-a")
    doc = {"rag": {
        "preset": "p",
        "presets": [{"id": "p", "source": "custom", "base_url": "http://h:1/v1",
                     "api_key": "rag-secret", "embedding_model": "emb-a"}],
    }}
    error = search_anything._db_width_conflict(doc, base, probe_dims=768)
    assert error and "emb-a" in error and "4096" in error and "768" in error
    # the width the collection already holds is no conflict
    assert search_anything._db_width_conflict(doc, base, probe_dims=4096) is None
    # a named DB that does not exist yet has nothing to conflict with
    assert search_anything._db_width_conflict(doc, tmp_path / "empty", probe_dims=768) is None


def test_the_probe_width_rides_the_save_without_being_stored(tmp_path):
    """``probe_dims`` is read from the body and must not reach the file.

    ``proposed`` treats an unknown numeric key as a numeric setting, so the
    key is taken out before the walk — otherwise every save would store the
    card's last measured width as if it were configuration (claunch-i2i95).
    """
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        base = tmp_path / "index"
        _write_store(base, "sessions.emb-a", dims=4096, model="emb-a", model_key="emb-a")
        block = dict(_cfg(server, watch_interval=0))
        block.update({
            "preset": "p",
            "presets": [{"id": "p", "source": "custom", "base_url": "http://h:1/v1",
                         "api_key": "rag-secret", "embedding_model": "emb-a"}],
        })
        store.save({"rag": block})
        service = rag.RagService(root_dir=base)
        app = web.Application()
        app["rag"] = service
        app["observer"] = SimpleNamespace()
        search_anything.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            preset = {"id": "p", "source": "custom", "base_url": "http://h:1/v1",
                      "api_key": "rag-secret", "embedding_model": "emb-a"}
            response = await client.put("/api/rag/settings", json={
                "presets": [preset], "preset": "p", "probe_dims": 768,
            })
            assert response.status == 400
            assert "768" in (await response.json())["error"]

            response = await client.put("/api/rag/settings", json={
                "presets": [preset], "preset": "p", "probe_dims": 4096,
            })
            assert response.status == 200
            assert "probe_dims" not in json.dumps(store.load())
        finally:
            await service.shutdown()
            await client.close()
            await server.close()

    asyncio.run(run())


def test_read_paths_attributes_a_board_collection_to_its_reader(tmp_path):
    """The DB panel said ``없음`` beside a collection search was reading.

    ``_read_paths`` asked for the three fixed kinds only; a board corpus is
    keyed ``beads-<hash>`` per root, so no reader was ever paired with it
    (claunch-i2i95).
    """
    base = tmp_path / "index"
    base.mkdir()
    service = rag.RagService(root_dir=base)
    root = tmp_path / "board"
    root.mkdir()
    key = service._key("beads", root)
    service._watched = {key: root}
    cfg = {"db": "kept", "model_key": "kept"}
    paths = search_anything._read_paths(service, base, cfg)[""]
    assert base / f"{key}.kept.zvec" in paths
    assert base / "sessions.kept.zvec" in paths


def test_the_dbs_route_lists_collections_and_the_presets_that_read_them(tmp_path):
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        base = tmp_path / "index"
        _write_store(base, "sessions.emb-a", dims=768, model="emb-a")
        _write_store(base, "sessions.kept", dims=768, model="emb-a", model_key="kept")
        cfg = _cfg(server, watch_interval=0)
        cfg.update({
            "preset": "p",
            "presets": [{"id": "p", "source": "custom", "base_url": "http://h:1/v1",
                         "api_key": "rag-secret", "embedding_model": "emb-a", "db": "kept"}],
        })
        store.save({"rag": cfg})
        service = rag.RagService(root_dir=base)
        app = web.Application()
        app["rag"] = service
        app["observer"] = SimpleNamespace()
        search_anything.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            response = await client.get("/api/rag/dbs")
            assert response.status == 200
            body = await response.json()
            rows = {row["name"]: row for row in body["dbs"]}
            assert set(rows) == {"sessions.emb-a", "sessions.kept"}
            assert rows["sessions.kept"]["dims"] == 768
            assert rows["sessions.kept"]["presets"] == ["p"]
            assert rows["sessions.kept"]["in_use"] is True
            assert rows["sessions.emb-a"]["presets"] == []
            assert rows["sessions.emb-a"]["in_use"] is False
            assert body["active"] == "kept"
        finally:
            await service.shutdown()
            await client.close()
            await server.close()

    asyncio.run(run())


def test_deleting_a_collection_refuses_readers_and_removes_the_rest(tmp_path):
    """A store a preset reads stays; one nobody reads goes, sidecar included.

    Deleting a collection whose vectors a preset answers from would make
    that preset rebuild them from the provider, so the readers are named and
    the delete is refused until the preset points elsewhere
    (claunch-fhs7f.1).
    """
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        base = tmp_path / "index"
        _write_store(base, "sessions.kept", dims=768, model="emb-a", model_key="kept")
        _write_store(base, "sessions.orphan", dims=768, model="emb-a", model_key="orphan")
        cfg = _cfg(server, watch_interval=0)
        cfg.update({
            "preset": "p",
            "presets": [{"id": "p", "source": "custom", "base_url": "http://h:1/v1",
                         "api_key": "rag-secret", "embedding_model": "emb-a", "db": "kept"}],
        })
        store.save({"rag": cfg})
        service = rag.RagService(root_dir=base)
        app = web.Application()
        app["rag"] = service
        app["observer"] = SimpleNamespace()
        search_anything.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            refused = await client.post("/api/rag/dbs/delete", json={"name": "sessions.kept"})
            assert refused.status == 400
            error = (await refused.json())["error"]
            assert "kept" in error and "p" in error
            assert (base / "sessions.kept.zvec").is_dir()

            removed = await client.post("/api/rag/dbs/delete", json={"name": "sessions.orphan"})
            assert removed.status == 200
            body = await removed.json()
            assert body["deleted"] == "sessions.orphan"
            assert [row["name"] for row in body["dbs"]] == ["sessions.kept"]
            assert not (base / "sessions.orphan.zvec").exists()
            assert not (base / "sessions.orphan.meta.json").exists()

            missing = await client.post("/api/rag/dbs/delete", json={"name": "no-such-db"})
            assert missing.status == 400
            assert "no-such-db" in (await missing.json())["error"]
        finally:
            await service.shutdown()
            await client.close()
            await server.close()

    asyncio.run(run())


def _db_app(tmp_path, server, presets, active):
    cfg = _cfg(server, watch_interval=0)
    cfg.update({"preset": active, "presets": presets})
    store.save({"rag": cfg})
    service = rag.RagService(root_dir=tmp_path / "index")
    app = web.Application()
    app["rag"] = service
    app["observer"] = SimpleNamespace()
    search_anything.install(app)
    return service, TestClient(TestServer(app))


def test_renaming_a_db_moves_every_collection_and_repoints_its_readers(tmp_path):
    """A DB rename moves each corpus's directory and sidecar to the new name.

    Every preset that read the old name follows it -- the one that named
    ``db`` and the one that read it through its model key alone -- so none
    of them goes looking for the old directory and embeds the corpus again.
    A preset reading another DB is left alone, and so is its secret
    (claunch-r4796).
    """
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        base = tmp_path / "index"
        _write_store(base, "sessions.old", dims=768, model="emb-a", model_key="old")
        _write_store(base, "beads-abc.old", dims=768, model="emb-a", model_key="old")
        (base / "all.old.meta.json").write_text("{}", encoding="utf-8")
        _write_store(base, "sessions.other", dims=768, model="emb-b", model_key="other")
        presets = [
            {"id": "named", "source": "custom", "base_url": "http://h:1/v1",
             "api_key": "named-secret", "embedding_model": "emb-a", "db": "old"},
            {"id": "by-model", "source": "custom", "base_url": "http://h:1/v1",
             "api_key": "model-secret", "embedding_model": "old"},
            {"id": "elsewhere", "source": "custom", "base_url": "http://h:1/v1",
             "api_key": "other-secret", "embedding_model": "emb-b", "db": "other"},
        ]
        service, client = _db_app(tmp_path, server, presets, "named")
        await client.start_server()
        try:
            response = await client.post("/api/rag/dbs/rename",
                                         json={"from": "old", "to": "Kept Vectors"})
            assert response.status == 200, await response.text()
            body = await response.json()
            assert body["db"] == "kept-vectors"
            assert body["presets"] == ["named", "by-model"]
            assert (base / "sessions.kept-vectors.zvec").is_dir()
            assert (base / "beads-abc.kept-vectors.zvec").is_dir()
            assert (base / "sessions.kept-vectors.meta.json").is_file()
            assert (base / "all.kept-vectors.meta.json").is_file()
            assert not list(base.glob("*.old.*"))
            assert (base / "sessions.other.zvec").is_dir()
            stored = {p["id"]: p for p in store.rag_presets()}
            assert stored["named"]["db"] == "kept-vectors"
            assert stored["by-model"]["db"] == "kept-vectors"
            assert stored["elsewhere"]["db"] == "other"
            assert stored["named"]["api_key"] == "named-secret"
            assert store.rag_config()["db"] == "kept-vectors"
            names = {row["identity"] for row in body["dbs"]}
            assert names == {"kept-vectors", "other"}
        finally:
            await service.shutdown()
            await client.close()
            await server.close()

    asyncio.run(run())


def test_a_db_rename_refuses_a_taken_unknown_or_empty_name(tmp_path):
    """Nothing moves when the target exists on disk or is already named by
    another preset, the source does not exist, or the new name slugs to
    nothing (claunch-r4796)."""
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        base = tmp_path / "index"
        _write_store(base, "sessions.a", dims=768, model="emb-a", model_key="a")
        _write_store(base, "sessions.b", dims=768, model="emb-a", model_key="b")
        presets = [{"id": "p", "source": "custom", "base_url": "http://h:1/v1",
                    "api_key": "s", "embedding_model": "emb-a", "db": "a"},
                   {"id": "q", "source": "custom", "base_url": "http://h:1/v1",
                    "api_key": "s", "embedding_model": "emb-q", "db": "planned"}]
        service, client = _db_app(tmp_path, server, presets, "p")
        await client.start_server()
        try:
            # q names "planned" before anything was embedded there: moving a's
            # vectors under that name would hand q another model's vectors.
            claimed = await client.post("/api/rag/dbs/rename", json={"from": "a", "to": "planned"})
            assert claimed.status == 400
            assert "q" in (await claimed.json())["error"]
            assert not (base / "sessions.planned.zvec").exists()
            taken = await client.post("/api/rag/dbs/rename", json={"from": "a", "to": "b"})
            assert taken.status == 400
            assert "b" in (await taken.json())["error"]
            missing = await client.post("/api/rag/dbs/rename", json={"from": "zz", "to": "c"})
            assert missing.status == 400
            assert "zz" in (await missing.json())["error"]
            empty = await client.post("/api/rag/dbs/rename", json={"from": "a", "to": "!!!"})
            assert empty.status == 400
            same = await client.post("/api/rag/dbs/rename", json={"from": "a", "to": "A"})
            assert same.status == 400
            assert (base / "sessions.a.zvec").is_dir() and (base / "sessions.b.zvec").is_dir()
            assert store.rag_presets()[0]["db"] == "a"
        finally:
            await service.shutdown()
            await client.close()
            await server.close()

    asyncio.run(run())


def test_deleting_a_db_by_name_takes_all_its_collections_unless_read(tmp_path):
    """``db`` deletes one DB as the panel lists it: every corpus's
    collection and sidecar, refused while a preset reads it
    (claunch-r4796)."""
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        base = tmp_path / "index"
        _write_store(base, "sessions.kept", dims=768, model="emb-a", model_key="kept")
        _write_store(base, "sessions.orphan", dims=768, model="emb-a", model_key="orphan")
        _write_store(base, "beads-abc.orphan", dims=768, model="emb-a", model_key="orphan")
        (base / "all.orphan.meta.json").write_text("{}", encoding="utf-8")
        presets = [{"id": "p", "source": "custom", "base_url": "http://h:1/v1",
                    "api_key": "s", "embedding_model": "emb-a", "db": "kept"}]
        service, client = _db_app(tmp_path, server, presets, "p")
        await client.start_server()
        try:
            refused = await client.post("/api/rag/dbs/delete", json={"db": "kept"})
            assert refused.status == 400
            assert "p" in (await refused.json())["error"]
            assert (base / "sessions.kept.zvec").is_dir()
            removed = await client.post("/api/rag/dbs/delete", json={"db": "orphan"})
            assert removed.status == 200
            assert not list(base.glob("*.orphan.*"))
            assert [row["name"] for row in (await removed.json())["dbs"]] == ["sessions.kept"]
            missing = await client.post("/api/rag/dbs/delete", json={"db": "orphan"})
            assert missing.status == 400
        finally:
            await service.shutdown()
            await client.close()
            await server.close()

    asyncio.run(run())


def test_deleting_a_legacy_collection_a_preset_adopts_is_refused(tmp_path):
    """The pre-preset ``<corpus>.zvec`` is adopted, not named.

    Its sidecar carries no ``model_key`` and the directory carries no
    identity suffix, so a name-based pairing found no reader beside it and
    the delete removed a collection the preset was answering from
    (claunch-fhs7f.1 review). The reader is the path ``_index_path`` would
    open, which is where the adoption rule lives.
    """
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        base = tmp_path / "index"
        _write_store(base, "sessions", dims=768, model="emb-a")
        cfg = _cfg(server, watch_interval=0)
        cfg.update({
            "preset": "p",
            "presets": [{"id": "p", "source": "custom", "base_url": "http://h:1/v1",
                         "api_key": "rag-secret", "embedding_model": "emb-a"}],
        })
        store.save({"rag": cfg})
        service = rag.RagService(root_dir=base)
        app = web.Application()
        app["rag"] = service
        app["observer"] = SimpleNamespace()
        search_anything.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            listed = await client.get("/api/rag/dbs")
            rows = {row["name"]: row for row in (await listed.json())["dbs"]}
            assert rows["sessions"]["presets"] == ["p"]
            assert rows["sessions"]["in_use"] is True

            refused = await client.post("/api/rag/dbs/delete", json={"name": "sessions"})
            assert refused.status == 400
            assert "p" in (await refused.json())["error"]
            assert (base / "sessions.zvec").is_dir()
        finally:
            await service.shutdown()
            await client.close()
            await server.close()

    asyncio.run(run())


def test_deleting_a_legacy_collection_the_direct_config_reads_is_refused(tmp_path):
    """A config with no preset reads the legacy store when its model matches.

    ``db`` is empty on the legacy branch, so the guard cannot ask
    ``cfg.db`` alone — the resolved path says the running service is on that
    collection (claunch-fhs7f.1 review).
    """
    async def run():
        endpoint = Endpoint()
        server = await _start_endpoint(endpoint)
        base = tmp_path / "index"
        _write_store(base, "sessions", dims=768, model="emb")
        store.save({"rag": _cfg(server, watch_interval=0)})
        service = rag.RagService(root_dir=base)
        app = web.Application()
        app["rag"] = service
        app["observer"] = SimpleNamespace()
        search_anything.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            listed = await client.get("/api/rag/dbs")
            rows = {row["name"]: row for row in (await listed.json())["dbs"]}
            assert rows["sessions"]["presets"] == []
            assert rows["sessions"]["in_use"] is True

            refused = await client.post("/api/rag/dbs/delete", json={"name": "sessions"})
            assert refused.status == 400
            assert "sessions" in (await refused.json())["error"]
            assert (base / "sessions.zvec").is_dir()
        finally:
            await service.shutdown()
            await client.close()
            await server.close()

    asyncio.run(run())


def test_a_cold_session_event_cache_is_read_off_the_event_loop(tmp_path):
    """After a restart every session's event file is uncached; reading them
    one by one on the loop stalled it 18.5s over 2742 sessions
    (claunch-1o4bz.1). The first read of each session happens on a worker."""
    corpus, sessions = _world(tmp_path)
    first = {}

    def rows(session):
        first.setdefault(session.sdef.name, threading.get_ident())
        return [{"id": "e1", "kind": "action", "text": "acted", "at": "3"}]

    corpus.observer.session_events = SimpleNamespace(rows=rows)

    async def run():
        loop_thread = threading.get_ident()
        await corpus.docs()
        return loop_thread

    loop_thread = asyncio.run(run())
    assert set(first) == {s.sdef.name for s in sessions}
    assert loop_thread not in set(first.values())


def _counting_corpus(tmp_path, rows, *, index_comments=True):
    """A corpus over one board whose rows the test can change in place.

    ``Board.br`` answers the way ``bd show`` does: the comments ride along
    only when the argv asks for them with ``--include-comments``, so a test
    that pins the argv also sees what a real board would hand back
    (claunch-cfvwg.5).
    """
    root = tmp_path / "repo"

    class Board:
        calls = []

        async def issues(self, root):
            return [dict(r) for r in rows]

        async def br(self, root, args):
            Board.calls.append(list(args))
            asks = [a for a in args[1:] if not a.startswith("--")]
            out = []
            for row in rows:
                if row["id"] not in asks:
                    continue
                row = dict(row)
                if "--include-comments" not in args:
                    row.pop("comments", None)
                out.append(row)
            return out

    async def resolve(cwd, verdicts=None):
        return root

    cfg = {"index_comments": index_comments}
    service = SimpleNamespace(manager=None, board=Board(), known_roots=lambda: [root],
                              resolve_root=resolve, config=lambda: dict(cfg))
    obs = SimpleNamespace(load_session=lambda n: {"events": [], "summary": ""},
                          reports=SimpleNamespace(rows=lambda n: []),
                          session_events=SimpleNamespace(rows=lambda s: []))
    return search_anything.Corpus(service, obs), Board


def _row(**over):
    row = {"id": "x-1", "title": "board", "description": "body",
           "updated_at": "2026-12-02T00:00:00Z", "comment_count": 1,
           "comments": [{"id": 1, "text": "comment needle"}]}
    row.update(over)
    return row


def _two_board_corpus(tmp_path, *, index_comments=True):
    """A corpus over a local board and a board reached over the relay.

    Each board keeps its OWN call log, because the review asked for per-board
    call counts: a total would let one board's re-read cancel another board's
    zero and read as green (claunch-cfvwg.5 review).
    """
    local_root, relay_root = tmp_path / "local", tmp_path / "relay"
    rows = {"local": [_row(id="l-1")], "relay": [_row(id="r-1")]}

    class Board:
        calls = {"local": [], "relay": []}

        async def issues(self, root):
            return [dict(r) for r in rows["local" if root == local_root else "relay"]]

        def transport_for(self, root):
            return "local" if root == local_root else "remote"

        async def br(self, root, args):
            side = "local" if root == local_root else "relay"
            Board.calls[side].append(list(args))
            asks = [a for a in args[1:] if not a.startswith("--")]
            out = []
            for row in rows[side]:
                if row["id"] not in asks:
                    continue
                row = dict(row)
                if "--include-comments" not in args:
                    row.pop("comments", None)
                out.append(row)
            return out

    async def resolve(cwd, verdicts=None):
        return cwd if cwd in (local_root, relay_root) else None

    known = {"roots": [local_root, relay_root]}
    cfg = {"index_comments": index_comments}
    service = SimpleNamespace(manager=None, board=Board(),
                              known_roots=lambda: list(known["roots"]),
                              resolve_root=resolve, config=lambda: dict(cfg))
    obs = SimpleNamespace(load_session=lambda n: {"events": [], "summary": ""},
                          reports=SimpleNamespace(rows=lambda n: []),
                          session_events=SimpleNamespace(rows=lambda s: []))
    corpus = search_anything.Corpus(service, obs)
    return corpus, Board, rows, known


def test_a_second_pass_reads_only_the_issues_that_changed(tmp_path):
    """``bd show`` is about 0.09 s per issue (40 ids 3.55 s, 400 ids 75.8 s,
    2026-12-02), and a pass re-read every issue of every board every 16
    minutes. The listing's ``updated_at``/``comment_count`` say what moved
    (claunch-cfvwg.2)."""
    rows = [_row()]
    corpus, Board = _counting_corpus(tmp_path, rows)

    asyncio.run(corpus.docs())
    assert Board.calls == [["show", "x-1", "--include-comments"]]

    asyncio.run(corpus.docs())
    assert Board.calls == [["show", "x-1", "--include-comments"]], "an unchanged pass read the board again"

    # A comment-only write moves no ``updated_at``; ``comment_count`` is what
    # tells the pass to re-read, and the new comment reaches the corpus
    # (claunch-cfvwg.5's second half, on claunch-cfvwg.2's stamp).
    rows[0]["comment_count"] = 2
    rows[0]["comments"].append({"id": 2, "text": "second needle"})
    docs = asyncio.run(corpus.docs())
    assert Board.calls == [["show", "x-1", "--include-comments"],
                           ["show", "x-1", "--include-comments"]]
    assert any("second needle" in d.chunks[0] for d in docs)


def test_only_the_changed_issues_in_a_board_are_read(tmp_path):
    rows = [_row(), _row(id="x-2"), _row(id="x-3")]
    corpus, Board = _counting_corpus(tmp_path, rows)

    asyncio.run(corpus.docs())
    assert Board.calls == [["show", "x-1", "x-2", "x-3", "--include-comments"]]
    rows[1]["updated_at"] = "2026-12-02T00:01:00Z"
    asyncio.run(corpus.docs())
    assert Board.calls[-1] == ["show", "x-2", "--include-comments"]


def test_the_corpus_alone_asks_for_comments(tmp_path):
    """The flag is the corpus's, not the board's: ``Board.show`` (the issue
    detail API and every other reader) keeps the plain ``show <id>`` argv, so
    a request for one issue does not start carrying every comment
    (claunch-cfvwg.5, decision d-enable)."""
    from test_beads_bd_shapes import StubBoard

    (tmp_path / ".beads").mkdir(parents=True)
    (tmp_path / ".beads" / "beads.db").write_bytes(b"")
    board = StubBoard({"show": (0, json.dumps({"id": "x-1", "title": "t"}), ""),
                       "comments": (0, "[]", "")})
    asyncio.run(board.show(tmp_path, "x-1"))
    shows = [argv for argv in board.asked if "show" in argv]
    assert shows and all("--include-comments" not in argv for argv in shows), shows

    corpus, CorpusBoard = _counting_corpus(tmp_path, [_row(id="x-1")])
    docs = asyncio.run(corpus.docs())
    assert CorpusBoard.calls == [["show", "x-1", "--include-comments"]]
    assert [d for d in docs if d.meta["kind"] == "comment"]


def test_a_board_behind_the_relay_keeps_the_plain_show_argv(tmp_path):
    """The remote backend refuses ``show`` with flags -- one ``get`` per id
    and no flags, and ``bd serve`` has no ``include_comments`` query key --
    so asking a remote board for comments would fail its whole corpus pass.
    That board reads as before; only a local board takes the flag
    (claunch-cfvwg.5)."""
    rows = [_row()]
    root = tmp_path / "repo"

    class Board:
        calls = []

        async def issues(self, root):
            return [dict(r) for r in rows]

        # ``transport_for`` is what the corpus asks the board; a board with
        # no such attribute is the local stub every other test uses.
        def transport_for(self, root):
            return "remote"

        async def br(self, root, args):
            Board.calls.append(list(args))
            return [{"id": "x-1", "title": "t", "comment_count": 1}]

    async def resolve(cwd, verdicts=None):
        return root

    service = SimpleNamespace(manager=None, board=Board(), known_roots=lambda: [root],
                              resolve_root=resolve, config=lambda: {"index_comments": True})
    obs = SimpleNamespace(load_session=lambda n: {}, reports=SimpleNamespace(rows=lambda n: []))
    docs = asyncio.run(search_anything.Corpus(service, obs).docs())
    assert Board.calls == [["show", "x-1"]], "a remote board was asked for comments"
    assert not [d for d in docs if d.meta["kind"] == "comment"]


def test_turning_the_comment_switch_off_reads_and_builds_as_before(tmp_path):
    """``rag.index_comments`` off is the pre-switch corpus: no flag, no
    comment documents, and the cache keeps working -- the switch re-reads
    every board on the next pass because the cache holds one shape
    (claunch-cfvwg.5)."""
    rows = [_row()]
    corpus, Board = _counting_corpus(tmp_path, rows, index_comments=False)
    docs = asyncio.run(corpus.docs())
    assert Board.calls == [["show", "x-1"]]
    assert not [d for d in docs if d.meta["kind"] == "comment"]

    asyncio.run(corpus.docs())
    assert Board.calls == [["show", "x-1"]], "an unchanged pass read the board again"


def test_a_switch_flip_rereads_the_board_instead_of_reusing_the_old_shape(tmp_path):
    """A record cached without comments cannot serve a pass that now wants
    them (and the reverse), and the stamp cannot tell the two apart -- the
    issue did not change. So a flipped switch empties the cache and the
    pass reads the boards again (claunch-cfvwg.5)."""
    rows = [_row()]
    corpus, Board = _counting_corpus(tmp_path, rows, index_comments=False)
    docs = asyncio.run(corpus.docs())
    assert not [d for d in docs if d.meta["kind"] == "comment"]

    # Flip it on: the same issue, the same stamps.
    corpus.service.config = lambda: {"index_comments": True}
    docs = asyncio.run(corpus.docs())
    assert Board.calls == [["show", "x-1"], ["show", "x-1", "--include-comments"]]
    assert [d for d in docs if d.meta["kind"] == "comment"]

    # And off again, with the stamps still unchanged.
    corpus.service.config = lambda: {"index_comments": False}
    docs = asyncio.run(corpus.docs())
    assert Board.calls[-1] == ["show", "x-1"]
    assert not [d for d in docs if d.meta["kind"] == "comment"]


def test_a_two_board_corpus_keeps_each_board_cached_across_passes(tmp_path):
    """A corpus holds a local board and a board reached over the relay at the
    same time. The relay board never takes ``--include-comments``, so the two
    boards carry records of different shapes in one pass -- the cache keys its
    shape per board (claunch-cfvwg.5 review). A shape held for the whole
    corpus emptied every board's cache on every pass, so the second pass read
    both boards again. The counts quoted when the fix landed (a relay board's
    ~4.5k issues re-read as ~112 ``bd show`` batches) came from a reviewer's
    two-board run in their own ``.venv``; this test's fixture holds one issue
    per board and does not measure them."""
    corpus, Board, _, _ = _two_board_corpus(tmp_path)

    asyncio.run(corpus.docs())
    assert Board.calls["local"] == [["show", "l-1", "--include-comments"]]
    assert Board.calls["relay"] == [["show", "r-1"]]

    asyncio.run(corpus.docs())
    assert Board.calls["local"] == [["show", "l-1", "--include-comments"]], "the local board was read again"
    assert Board.calls["relay"] == [["show", "r-1"]], "the relay board was read again"


def test_a_switch_flip_rereads_only_the_board_whose_shape_moved(tmp_path):
    """The switch moves the local board's shape and nothing else: the relay
    board reads the plain argv either way, so its records stay. A flip
    re-reads the flipped board alone (claunch-cfvwg.5 review)."""
    corpus, Board, _, _ = _two_board_corpus(tmp_path, index_comments=False)
    asyncio.run(corpus.docs())
    assert Board.calls["local"] == [["show", "l-1"]]
    assert Board.calls["relay"] == [["show", "r-1"]]

    # Off -> on.
    corpus.service.config = lambda: {"index_comments": True}
    docs = asyncio.run(corpus.docs())
    assert Board.calls["local"] == [["show", "l-1"], ["show", "l-1", "--include-comments"]]
    assert Board.calls["relay"] == [["show", "r-1"]], "the relay board's shape did not move, so it was not read"
    assert [d for d in docs if d.meta["kind"] == "comment" and "comment needle" in d.chunks[0]]

    # On -> off, the other direction.
    corpus.service.config = lambda: {"index_comments": False}
    docs = asyncio.run(corpus.docs())
    assert Board.calls["local"][-1] == ["show", "l-1"]
    assert len(Board.calls["local"]) == 3
    assert Board.calls["relay"] == [["show", "r-1"]]
    assert not [d for d in docs if d.meta["kind"] == "comment" and "comment needle" in d.chunks[0]]


def test_a_board_that_left_the_corpus_leaves_its_cache_entry(tmp_path):
    """An issue that left a listing leaves that board's cache, and a board
    that left the corpus leaves its entry the same way -- the cache does not
    hold a board the pass no longer reads (claunch-cfvwg.5 review)."""
    corpus, Board, _, known = _two_board_corpus(tmp_path)
    asyncio.run(corpus.docs())
    assert set(corpus._details) == {str(tmp_path / "local"), str(tmp_path / "relay")}

    known["roots"] = [tmp_path / "local"]
    asyncio.run(corpus.docs())
    assert set(corpus._details) == {str(tmp_path / "local")}
    assert Board.calls["relay"] == [["show", "r-1"]], "a removed board was read again"


def test_the_tracked_boards_announce_what_they_read(tmp_path):
    """The corpus read is minutes long and publishes no counters of its own;
    the pass tells status which board it is on so the wait is legible
    (claunch-cfvwg.3)."""
    rows = [_row()]
    corpus, _ = _counting_corpus(tmp_path, rows)

    class Progress:
        boards_done = 0
        boards_total = 0

    progress = Progress()
    asyncio.run(corpus.docs(progress))
    assert progress.boards_total == 1 and progress.boards_done == 1
    # A caller that passes no progress (the sample path) still builds.
    assert asyncio.run(corpus.docs())


def test_an_issue_that_left_the_listing_leaves_the_corpus(tmp_path):
    rows = [_row(), _row(id="x-2")]
    corpus, _ = _counting_corpus(tmp_path, rows)

    docs = asyncio.run(corpus.docs())
    assert sum("comment needle" in d.chunks[0] for d in docs) == 2
    rows.pop(1)
    docs = asyncio.run(corpus.docs())
    assert sum("comment needle" in d.chunks[0] for d in docs) == 1


def _export_corpus(tmp_path, rows, *, transport="local", export_ok=True,
                   export_skips=(), index_comments=True):
    """A corpus over one board whose ``br`` also answers ``export -o <file>``
    the way ``bd export`` does: one JSON line per issue, comments always
    included, ``_type`` on every line (claunch-lrt95.11).

    ``export_skips`` names rows the export leaves out (bd export drops
    infrastructure records that ``list --all`` can still name).
    """
    root = tmp_path / "repo"
    rag_root = tmp_path / "rag"

    class Board:
        calls = []
        exported_to = []

        async def issues(self, root):
            return [dict(r) for r in rows]

        def transport_for(self, root):
            return transport

        async def br(self, root, args):
            Board.calls.append(list(args))
            if args[:1] == ["export"]:
                name = args[args.index("-o") + 1]
                Board.exported_to.append(name)
                if not export_ok:
                    raise RuntimeError("bd export failed (1): boom")
                with open(name, "w", encoding="utf-8") as fh:
                    for row in rows:
                        if row["id"] in export_skips:
                            continue
                        fh.write(json.dumps({**row, "_type": "issue"}) + "\n")
                return None
            asks = [a for a in args[1:] if not a.startswith("--")]
            out = []
            for row in rows:
                if row["id"] not in asks:
                    continue
                row = dict(row)
                if "--include-comments" not in args:
                    row.pop("comments", None)
                out.append(row)
            return out

    async def resolve(cwd, verdicts=None):
        return root

    cfg = {"index_comments": index_comments}
    service = SimpleNamespace(manager=None, board=Board(), known_roots=lambda: [root],
                              resolve_root=resolve, config=lambda: dict(cfg),
                              _root_dir=rag_root)
    obs = SimpleNamespace(load_session=lambda n: {"events": [], "summary": ""},
                          reports=SimpleNamespace(rows=lambda n: []),
                          session_events=SimpleNamespace(rows=lambda s: []))
    return search_anything.Corpus(service, obs), Board, rag_root


def _many_rows(n):
    return [_row(id=f"x-{i}", title=f"issue {i}",
                 comments=[{"id": i, "text": f"comment needle {i}"}])
            for i in range(n)]


def _doc_view(docs):
    return sorted((d.id, d.hash, tuple(d.chunks), json.dumps(d.meta, sort_keys=True, default=str))
                  for d in docs)


def test_a_large_changed_set_is_read_with_one_export(tmp_path):
    """A first pass over a big local board forked ``show <40 ids>
    --include-comments`` 117 times on the live claunch board (about 280 s of
    bd CPU); one ``bd export`` reads the same rows (claunch-lrt95.11)."""
    rows = _many_rows(search_anything.EXPORT_MIN)
    corpus, Board, rag_root = _export_corpus(tmp_path, rows)

    docs = asyncio.run(corpus.docs())

    assert [argv[0] for argv in Board.calls] == ["export"]
    assert len([d for d in docs if d.meta["kind"] == "comment"]) == len(rows)
    # The file sat under the service's index directory and is gone now.
    (name,) = Board.exported_to
    assert Path(name).parent == rag_root / "export"
    assert not Path(name).exists()

    # The next pass is incremental as before: nothing moved, nothing read.
    asyncio.run(corpus.docs())
    assert len(Board.calls) == 1


def test_export_and_show_build_the_same_documents(tmp_path, monkeypatch):
    """The export path changes how rows are read, never what the corpus holds."""
    rows = _many_rows(search_anything.EXPORT_MIN)
    by_export, ExportBoard, _ = _export_corpus(tmp_path, rows)
    exported = asyncio.run(by_export.docs())
    assert [argv[0] for argv in ExportBoard.calls] == ["export"]

    monkeypatch.setattr(search_anything, "EXPORT_MIN", 10 ** 9)
    by_show, ShowBoard, _ = _export_corpus(tmp_path, rows)
    shown = asyncio.run(by_show.docs())
    assert {argv[0] for argv in ShowBoard.calls} == {"show"}

    assert _doc_view(exported) == _doc_view(shown)


def test_a_small_changed_set_keeps_the_show_batches(tmp_path):
    rows = _many_rows(search_anything.EXPORT_MIN - 1)
    corpus, Board, _ = _export_corpus(tmp_path, rows)
    asyncio.run(corpus.docs())
    assert Board.calls and all(argv[0] == "show" for argv in Board.calls)
    assert all(len([a for a in argv if not a.startswith("-")]) <= 41 for argv in Board.calls)


def test_rows_the_export_leaves_out_are_read_with_show(tmp_path):
    rows = _many_rows(search_anything.EXPORT_MIN)
    corpus, Board, _ = _export_corpus(tmp_path, rows, export_skips={"x-3", "x-7"})
    docs = asyncio.run(corpus.docs())
    assert Board.calls[0][0] == "export"
    assert Board.calls[1:] == [["show", "x-3", "x-7", "--include-comments"]]
    texts = " ".join(d.chunks[0] for d in docs)
    assert "comment needle 3" in texts and "comment needle 7" in texts


def test_a_failed_export_falls_back_to_show_and_leaves_no_file(tmp_path):
    rows = _many_rows(search_anything.EXPORT_MIN)
    corpus, Board, rag_root = _export_corpus(tmp_path, rows, export_ok=False)
    docs = asyncio.run(corpus.docs())
    assert Board.calls[0][0] == "export"
    assert all(argv[0] == "show" for argv in Board.calls[1:])
    assert len([d for d in docs if d.meta["kind"] == "comment"]) == len(rows)
    assert not list((rag_root / "export").iterdir())


def test_a_board_behind_the_relay_never_exports(tmp_path):
    """The remote backend has no ``export``; such a board reads as before."""
    rows = _many_rows(search_anything.EXPORT_MIN)
    corpus, Board, _ = _export_corpus(tmp_path, rows, transport="remote")
    asyncio.run(corpus.docs())
    assert Board.calls and all(argv[0] == "show" for argv in Board.calls)


def test_a_remote_root_on_the_real_board_sends_no_export_over_the_relay(tmp_path, monkeypatch):
    """claunch-xd5bn gave the remote backend an ``export`` (``export.rows``,
    the packed bytes answered to the CLI, nothing written to ``-o``). The
    corpus reads a remote root with show batches only: the ``transport_for``
    it asks is the real board's, and the relay sees no ``export.rows`` trip
    however many issues changed -- a pass would otherwise carry the whole
    board and then read an empty file."""
    from claude_launcher import beads_db
    from claude_launcher.daemon import beads as beads_mod

    root = tmp_path / "repo"
    monkeypatch.setattr(beads_db, "configured",
                        lambda n, doc=None: str(root / ".beads" / "beads.db"))
    trips = []

    async def link(machine, path, body):
        trips.append(body.get("op") if isinstance(body, dict) else body)
        return {"has_more": False, "items": []}

    class _Local:
        transport = "local"

        async def run(self, argv, cwd):
            raise AssertionError(f"a remote root reached local bd: {argv}")

        async def exists(self, ref):
            return False

        async def ensure(self, beads_dir):
            return False

        def available(self):
            return True

        async def capabilities(self):
            return set()

    board = beads_mod.Board(None, root_for=lambda cwd: root, backend=_Local(),
                            remote_for=lambda name: "host", remote_transport=link)
    monkeypatch.setattr(board, "_remote_for", lambda name: "host")
    assert board.transport_for(root) == "remote"

    rows = _many_rows(search_anything.EXPORT_MIN)
    sent = []

    async def br(r, args):
        sent.append(list(args))
        return await board.br(r, args)

    async def issues(r):
        return [dict(x) for x in rows]

    async def resolve(cwd, verdicts=None):
        return root

    service = SimpleNamespace(manager=None, known_roots=lambda: [root], resolve_root=resolve,
                              config=lambda: {"index_comments": True},
                              _root_dir=tmp_path / "rag",
                              board=SimpleNamespace(issues=issues, br=br,
                                                    transport_for=board.transport_for))
    obs = SimpleNamespace(load_session=lambda n: {"events": [], "summary": ""},
                          reports=SimpleNamespace(rows=lambda n: []),
                          session_events=SimpleNamespace(rows=lambda s: []))
    asyncio.run(search_anything.Corpus(service, obs).docs())

    assert sent and all(argv[0] == "show" for argv in sent)
    assert "export.rows" not in trips
    assert not (tmp_path / "rag" / "export").exists()


def test_an_export_read_without_comments_keeps_that_shape(tmp_path):
    """``rag.index_comments`` off: the export carries comments anyway, and the
    corpus drops them so the board's records stay of one shape."""
    rows = _many_rows(search_anything.EXPORT_MIN)
    corpus, Board, _ = _export_corpus(tmp_path, rows, index_comments=False)
    docs = asyncio.run(corpus.docs())
    assert [argv[0] for argv in Board.calls] == ["export"]
    assert not [d for d in docs if d.meta["kind"] == "comment"]


def test_a_corpus_pass_asks_each_board_root_once_whatever_the_session_count(tmp_path):
    """The pass resolved every registered session's board and asked
    ``Board.has_board`` (a settings load and up to three stats) for each one:
    3,325 sessions in 553 directories, 73,222 calls and 38 s of CPU in ten
    minutes on the live daemon (claunch-lrt95.8). The verdict belongs to the
    root, so a pass asks it once per root -- and resolves to the same roots
    as asking every time would."""
    root_a, root_b, bare = tmp_path / "ra", tmp_path / "rb", tmp_path / "nb"
    asked = []

    class Board:
        async def root_for(self, cwd):
            # Path containment, not a "/"-suffixed string prefix: on Windows
            # str(root) uses "\\" and the prefix never matched (claunch-q9q9g).
            return root_a if Path(cwd).is_relative_to(root_a) else (
                root_b if Path(cwd).is_relative_to(root_b) else bare)

        async def has_board_async(self, root, doc=None):
            asked.append(str(root))
            return root != bare

        async def issues(self, root): return []
        async def br(self, root, args): return []

    holder = SimpleNamespace(board=Board())

    async def resolve(cwd, verdicts=None):
        return await rag.RagService.resolve_root(holder, cwd, verdicts)

    cwds = [str(root_a / f"w{i}") for i in range(40)] + \
           [str(root_b / f"w{i}") for i in range(30)] + \
           [str(bare / f"w{i}") for i in range(20)]
    sessions = [SimpleNamespace(sdef=SimpleNamespace(name=f"s{i}", cwd=c, task="", issue=None,
                                                     identity="", note=""), created_at="")
                for i, c in enumerate(cwds)]
    service = SimpleNamespace(manager=SimpleNamespace(list=lambda: list(sessions)), board=holder.board,
                              known_roots=lambda: [], resolve_root=resolve, config=lambda: {})
    obs = SimpleNamespace(load_session=lambda n: {"events": []},
                          reports=SimpleNamespace(rows=lambda n: []))
    corpus = search_anything.Corpus(service, obs)
    seen = {}

    async def run():
        import unittest.mock as m
        with m.patch.object(search_anything, "_build", lambda b, s, e=None, i=None, d=None: (
                seen.__setitem__("roots", [x.root for x in s]) or ([], {}))):
            await corpus.docs()

    asyncio.run(run())
    assert sorted(asked) == sorted({str(root_a), str(root_b), str(bare)}), asked
    # The same answer asking every time would give: per session, its own root
    # where that root has a board, else none.
    assert seen["roots"] == [root_a] * 40 + [root_b] * 30 + [None] * 20


def test_resolve_root_without_a_memo_asks_every_time(tmp_path):
    """A single request (a rag sync or cancel route) passes no memo and gets a
    fresh verdict: a board created a moment ago is seen."""
    calls = []

    class Board:
        async def root_for(self, cwd): return tmp_path
        async def has_board_async(self, root, doc=None):
            calls.append(root)
            return len(calls) > 1

    holder = SimpleNamespace(board=Board())

    async def run():
        first = await rag.RagService.resolve_root(holder, str(tmp_path))
        second = await rag.RagService.resolve_root(holder, str(tmp_path))
        return first, second

    assert asyncio.run(run()) == (None, tmp_path)
    assert len(calls) == 2


def _record(rid, text, at="1", kind="observer"):
    return {"id": rid, "kind": kind, "text": text, "at": at}


def test_record_documents_follow_the_change_log_and_match_a_full_read(monkeypatch):
    """The archived records' documents are refreshed from the archive's change
    log: a pass reads the payloads logged since its cursor, not all 103 MB of
    them (claunch-lrt95.8). Whatever was written in between -- a new record, a
    changed one, an unchanged upsert -- the result equals a fresh full read,
    in the same order."""
    search_records.remember_many([("s1", [_record("a", "one"), _record("b", "two", "2")]),
                                  ("s2", [_record("c", "three", "3")])])
    decoded = []
    real = search_anything._event_documents

    def spy(event):
        decoded.append((event["session"], event["id"]))
        return real(event)

    monkeypatch.setattr(search_anything, "_event_documents", spy)
    state = search_anything._RecordDocs()
    assert state.refresh() == search_anything._RecordDocs().refresh()
    decoded.clear()
    search_records.remember_many([
        ("s1", [_record("a", "one, edited"), _record("b", "two", "2")]),  # one changed, one same
        ("s2", [_record("c", "three", "3")]),                              # unchanged
        ("s3", [_record("d", "four", "0")]),                               # new, sorts first
    ])
    incremental = state.refresh()
    assert sorted(decoded) == [("s1", "a"), ("s3", "d")]
    assert incremental == search_anything._RecordDocs().refresh()
    assert [d.id.split(":")[1:3] for d in incremental][0] == ["s3", "d"]
    decoded.clear()
    assert state.refresh() == incremental and decoded == []


def test_a_reader_behind_another_readers_trim_reads_in_full():
    """Each refresh trims the log up to its cursor. A second reader whose
    cursor fell behind that trim cannot tell what it missed and reads in
    full, so it still answers what a fresh read answers."""
    search_records.remember_many([("s1", [_record("a", "one")])])
    early, late = search_anything._RecordDocs(), search_anything._RecordDocs()
    early.refresh()
    late.refresh()
    search_records.remember_many([("s1", [_record("a", "one, edited")])])
    early.refresh()  # trims past late's cursor
    search_records.remember_many([("s2", [_record("b", "two", "2")])])
    assert late.refresh() == search_anything._RecordDocs().refresh()
    assert any("edited" in d.chunks[0] for d in late.docs[("s1", "a")])


def _count_order_reads(monkeypatch):
    reads = []
    real = search_records.changed_rows

    def spy(since):
        reads.append(since)
        return real(since)

    monkeypatch.setattr(search_records, "changed_rows", spy)
    return reads


def test_a_pass_where_no_record_moved_answers_the_kept_list_without_reading_the_order(monkeypatch):
    """Reading every record key in order was 0.16 s of a pass where nothing
    moved (148,141 records, claunch-lrt95.23). With the order kept, such a
    pass reads only the log and the count, and answers the very list it
    answered before."""
    search_records.remember_many([("s1", [_record("a", "one"), _record("b", "two", "2")])])
    state = search_anything._RecordDocs()
    first = state.refresh()
    reads = _count_order_reads(monkeypatch)
    assert state.refresh() is first
    assert reads == []


def test_records_changed_in_place_or_appended_are_patched_without_reading_the_order(monkeypatch):
    """A record edited without moving in the order keeps its slot, and new
    records that sort after every kept one are appended: neither reads the
    order, and the answer equals a fresh read."""
    search_records.remember_many([("s1", [_record("a", "one"), _record("b", "two", "2")])])
    state = search_anything._RecordDocs()
    state.refresh()
    reads = _count_order_reads(monkeypatch)
    search_records.remember_many([("s1", [_record("a", "one, edited")]),
                                  ("s2", [_record("d", "four", "4"), _record("c", "three", "3")])])
    patched = state.refresh()
    assert reads == []
    assert patched == search_anything._RecordDocs().refresh()
    assert [d.id.split(":")[1:3] for d in patched][-2:] == [["s2", "c"], ["s2", "d"]]


def test_a_record_that_moves_in_the_order_reads_the_order_again(monkeypatch):
    """An edit that changes a record's time moves it in the order; the kept
    slot is wrong then, so the pass reads the order (from the log's cursor,
    carrying what the log named) and still equals a fresh read."""
    search_records.remember_many([("s1", [_record("a", "one", "1"), _record("b", "two", "2")])])
    state = search_anything._RecordDocs()
    state.refresh()
    reads = _count_order_reads(monkeypatch)
    search_records.remember_many([("s1", [_record("a", "one, later", "3")])])
    moved = state.refresh()
    assert len(reads) == 1 and reads[0] is not None
    assert moved == search_anything._RecordDocs().refresh()
    assert [d.id.split(":")[1:3] for d in moved][-1] == ["s1", "a"]
    assert any("later" in d.chunks[0] for d in moved if d.id.split(":")[2] == "a")


def test_a_record_that_left_without_a_log_entry_is_caught_by_the_count(monkeypatch):
    """No code path deletes records, but a file edited by hand can lose one
    without the log saying so. The count no longer matches the kept map, so
    the pass reads the order and the record leaves the answer."""
    search_records.remember_many([("s1", [_record("a", "one"), _record("b", "two", "2")])])
    state = search_anything._RecordDocs()
    state.refresh()
    with search_records.database() as db:
        db.execute("DELETE FROM records WHERE id='a'")
        db.commit()
    reads = _count_order_reads(monkeypatch)
    gone = state.refresh()
    assert len(reads) == 1
    assert gone == search_anything._RecordDocs().refresh()
    assert ("s1", "a") not in state.docs


def test_an_unlogged_loss_in_a_pass_that_also_logged_changes_is_caught_by_the_count(monkeypatch):
    """The same loss in a pass whose log names an edit in place: the edit
    alone could be patched, but the count is one short of the kept map, so
    the pass reads the order."""
    search_records.remember_many([("s1", [_record("a", "one"), _record("b", "two", "2")])])
    state = search_anything._RecordDocs()
    state.refresh()
    with search_records.database() as db:
        db.execute("DELETE FROM records WHERE id='a'")
        db.commit()
    search_records.remember_many([("s1", [_record("b", "two, edited", "2")])])
    reads = _count_order_reads(monkeypatch)
    gone = state.refresh()
    assert len(reads) == 1
    assert gone == search_anything._RecordDocs().refresh()
    assert ("s1", "a") not in state.docs


def _issue(iid, text, at="1", comments=(), assignee=None):
    return {"id": iid, "title": iid.upper(), "description": text, "updated_at": at,
            "comment_count": len(comments), "assignee": assignee,
            "comments": [{"id": cid, "text": ctext, "created_at": at} for cid, ctext in comments]}


def _snap(name, root, issue):
    return search_anything._Snap(name, root, issue, [], None, "", "", "", "", None)


def test_issue_documents_are_reused_until_the_issue_or_its_owners_move(monkeypatch):
    """An issue's and its comments' documents are built again only when the
    issue's stamps, its comment ids, its board or its owners changed
    (claunch-lrt95.8.1); after every kind of change the cached pass equals a
    fresh build."""
    built = []
    real = search_anything._issue_documents
    cache = search_anything._IssueDocs()

    def check(boards, snaps):
        """The cached pass's documents and the issues it built, checked
        against a fresh build."""
        built.clear()
        monkeypatch.setattr(search_anything, "_issue_documents",
                            lambda k, r, i, o: built.append(i["id"]) or real(k, r, i, o))
        docs, _ = search_anything._build(boards, snaps, None, cache)
        monkeypatch.setattr(search_anything, "_issue_documents", real)
        fresh, _ = search_anything._build(boards, snaps, None, search_anything._IssueDocs())
        assert docs == fresh
        return docs, sorted(built)

    root = "/w/board"
    a, b = _issue("x-a", "alpha", comments=[("1", "first")]), _issue("x-b", "beta")
    assert check([(root, [a, b])], [])[1] == ["x-a", "x-b"]
    assert check([(root, [a, b])], [])[1] == [], "an unchanged pass builds nothing"
    a2 = _issue("x-a", "alpha edited", at="2", comments=[("1", "first"), ("2", "second")])
    assert check([(root, [a2, b])], [])[1] == ["x-a"]
    docs, built_now = check([(root, [a2, b])], [_snap("s9", root, "x-b")])
    assert built_now == ["x-b"], "a new owner rebuilds that issue alone"
    assert [d.meta["sessions"] for d in docs if d.meta.get("issue") == "x-b"][0][0]["name"] == "s9"
    assert check([(root.replace("board", "other"), [a2])], [])[1] == ["x-a"], "another board"
    docs, _ = check([(root, [a2])], [])
    assert {d.meta["issue"] for d in docs} == {"x-a"}
    assert all(k[1] != "x-b" for k in cache._kept), "an issue that left takes its documents"


def test_session_documents_are_reused_until_any_snapshot_field_moves():
    """A session's documents are the same objects pass after pass while
    nothing they read changed -- the index's sync skips a document whose
    object it verified (claunch-lrt95.19) -- and after a change to ANY field
    of the snapshot, one at a time, the cached pass equals a fresh build: no
    input reaches the document without reaching the cache key."""
    def snap(**over):
        fields = dict(name="s1", root=None, issue="x-1", events=[], extra=None, task="t",
                      created_at="c", identity="who", note="n", summary="sum", write=False)
        fields.update(over)
        return search_anything._Snap(**fields)

    def sessions(docs):
        return [d for d in docs if d.meta.get("kind") == "session"]

    cache = search_anything._SessionDocs()
    first = sessions(search_anything._build([], [snap()], None, None, cache)[0])
    again = sessions(search_anything._build([], [snap()], None, None, cache)[0])
    assert first and all(a is b for a, b in zip(first, again)), "an unchanged pass reuses"
    changed = {"name": "s2", "root": "/r", "issue": "x-2", "events": [{"id": "e"}],
               "extra": [], "task": "t2", "created_at": "c2", "identity": "other",
               "note": "n2", "summary": "sum2", "write": True}
    assert set(changed) == set(search_anything._Snap.__slots__), "a new field needs a case"
    for field, value in changed.items():
        moved = snap(**{field: value})
        cached = sessions(search_anything._build([], [moved], None, None, cache)[0])
        fresh = sessions(search_anything._build([], [moved], None, None,
                                                search_anything._SessionDocs())[0])
        assert cached == fresh, field
        search_anything._build([], [snap()], None, None, cache)
