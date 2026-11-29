"""GET /api/observer keeps its disk and index reads off the event loop (claunch-0ephi.3)."""
import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import observer, search_records, session_events


@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setattr(observer.paths, "daemon_dir", lambda: tmp_path)
    monkeypatch.setattr(search_records.paths, "daemon_dir", lambda: tmp_path)
    session = SimpleNamespace(sdef=SimpleNamespace(name="s1", task="task", cwd="/repo", conversation_id="c1"),
                              created_at="first", exited=False, info=lambda: {"status": "busy"})
    events = session_events.Events(tmp_path)
    manager = SimpleNamespace(list=lambda: [session], events=events)
    mesh = SimpleNamespace(meshes_for_session=lambda name: [{"mesh": "team"}])
    # State written by an earlier daemon: the observer row, a report and a
    # mechanical event, all only on disk until the first request reads them.
    writer = observer.Observer(manager, mesh)
    writer.data["sessions"]["s1"] = {"summary": "요약", "state": "working", "events": [
        {"id": "o1", "kind": "test", "text": "observed", "at": "2026-11-26T01:00:00+00:00", "acknowledged": False}]}
    writer.save("s1")
    writer.reports.cache["s1"] = [{"id": "r1", "text": "report", "state": "working", "kind": "result",
                                   "at": "2026-11-26T02:00:00+00:00", "origin": "agent", "source": "agent:s1"}]
    writer.reports.save("s1")
    events.record(session, "kill", "종료 요청")
    assert events.flush(timeout=60)
    return tmp_path, session, manager, mesh


def _app(manager, mesh):
    app = web.Application()
    app["manager"], app["mesh"] = manager, mesh
    observer.install(app)
    return app


def test_the_first_snapshot_reads_nothing_on_the_loop_thread(served, monkeypatch, loop_io_guard):
    tmp_path, session, manager, mesh = served
    # A fresh daemon: nothing cached, so every read in the request is a first read.
    manager.events = session_events.Events(tmp_path)
    touched = []
    original = Path.read_text

    def read_text(self, *args, **kwargs):
        touched.append(("read_text", str(self)))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    for name in ("rows", "remember", "capture", "import_current"):
        real = getattr(search_records, name)

        def traced(*args, _name=name, _real=real, **kwargs):
            touched.append((_name, ""))
            return _real(*args, **kwargs)

        monkeypatch.setattr(search_records, name, traced)

    # Both done before the guard, because neither is the request: constructing
    # the service reads its own file, and ``snapshot`` imports the api module on
    # its first call -- an import the running daemon has already done, since it
    # calls ``observer.install`` from that module.
    from claude_launcher.daemon import api  # noqa: F401  (warmed before the guard)
    app = _app(manager, mesh)

    async def scenario():
        async with TestClient(TestServer(app)) as client:
            touched.clear()
            response = await client.get("/api/observer")
            assert response.status == 200
            return await response.json()

    # The guard raises on any disk, index or SQLite call the loop thread makes
    # while the request is served; the handler's reads must run off the loop.
    with loop_io_guard():
        body = asyncio.run(scenario())
    assert touched, "the request read nothing; the test would pass for any code"
    row = body["sessions"][0]
    # The newer direct report outranks the stored summary, as before.
    assert row["summary"] == "report"
    assert {e["id"] for e in row["events"]} >= {"o1", "r1"}
    assert any(e["kind"] == "kill" for e in row["events"])


def test_the_response_shape_does_not_change_when_the_state_is_already_loaded(served):
    tmp_path, session, manager, mesh = served

    async def get(app):
        async with TestClient(TestServer(app)) as client:
            return await (await client.get("/api/observer")).json()

    cold = asyncio.run(get(_app(manager, mesh)))
    app = _app(manager, mesh)
    app["observer"].load_session("s1")
    warm = asyncio.run(get(app))
    for body in (cold, warm):
        body.pop("usage_summary", None)
    assert cold == warm
    assert set(cold) >= {"enabled", "error", "interval", "scope", "ended", "sessions"}


def test_mutating_the_stored_rows_while_the_payload_is_encoded_does_not_leak_in(served, monkeypatch):
    """The encoder thread walks the payload while the loop keeps writing.

    The in-place writers are ``acknowledge`` (``event["acknowledged"]``),
    ``reports.answer`` (``event.update(...)``) and ``Observer.failed``
    (``row["error"]``); all set top-level keys on the stored dict, and the
    payload holds copies. Do exactly that from another thread in the middle of
    the encode and require a valid response that still shows the old values.
    """
    from claude_launcher.daemon import api

    tmp_path, session, manager, mesh = served
    app = _app(manager, mesh)
    service = app["observer"]
    real = api._dumps
    mutated = threading.Event()

    def racing(payload):
        def mutate():
            for event in service.data["sessions"]["s1"]["events"]:
                event["acknowledged"] = True
                event["extra"] = {"changed": True}
            service.failed("s1")   # the real writer of row["error"]
            for report in service.reports.cache["s1"]:
                report.update(answer={"text": "late"}, needs_action=False)
            service.session_events.rows(session).append({"id": "late", "at": "2026-11-26T03:00:00+00:00",
                                                         "kind": "x", "text": "late", "origin": "daemon"})
            mutated.set()

        thread = threading.Thread(target=mutate)
        thread.start()
        thread.join()
        return real(payload)

    monkeypatch.setattr(api, "_dumps", racing)

    async def scenario():
        async with TestClient(TestServer(app)) as client:
            response = await client.get("/api/observer")
            assert response.status == 200
            return await response.json()

    body = asyncio.run(scenario())
    assert mutated.is_set()
    row = body["sessions"][0]
    observed = next(e for e in row["events"] if e["id"] == "o1")
    assert observed["acknowledged"] is False and "extra" not in observed
    assert row["error"] is None
    assert "late" not in {e["id"] for e in row["events"]}


def test_adopt_does_not_replace_a_row_the_loop_installed_meanwhile(served):
    tmp_path, session, manager, mesh = served
    service = observer.Observer(manager, mesh)
    rows = service.warm([session])
    assert rows["s1"]["summary"] == "요약"
    service.data["sessions"]["s1"] = {"summary": "newer"}
    service.adopt(rows)
    assert service.data["sessions"]["s1"] == {"summary": "newer"}


def test_an_exited_session_is_not_read_into_the_caches_unless_ended_is_asked(served):
    tmp_path, session, manager, mesh = served
    session.exited = True
    manager.events = session_events.Events(tmp_path)
    service = observer.Observer(manager, mesh)
    rows = service.warm([session], ended=False)
    # The light row still needs the observer file; the two timeline readers stay cold.
    assert "s1" in rows
    assert service.reports.cache == {}
    assert manager.events.cache == {}
    service.warm([session], ended=True)
    assert "s1" in service.reports.cache
    assert manager.events.cache
