"""``GET /api/observer`` pages its rows and leaves the lifecycle tail out (claunch-dszc0).

The answer used to be every session in the fleet: 5.33 MB and 8,019 rows on
2026-12-01, of which killed and archived were 94.7% of the rows and 64.5% of
the bytes. The tests here pin the three contracts that replace it -- the
default set, the cursor, and the row filter -- against a fixture whose
expected values are constants of the fixture (TEST NOTE): nothing here reads
an expectation back out of the code under test.
"""

from __future__ import annotations

import gc
import json
import weakref
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import observer, search_records, session_events
from claude_launcher.daemon.harness import SessionDef


def _session(name, *, running=True, archived=False, paused=False, failed=False, held=False,
             delayed=False):
    return SimpleNamespace(
        sdef=SessionDef(name=name),
        exited=not running,
        archived_at="2026-12-01T00:00:00+00:00" if archived else None,
        paused_at="2026-12-01T00:00:00+00:00" if paused else None,
        held_at="2026-12-01T00:00:00+00:00" if held else None,
        delayed_at="2026-12-01T00:00:00+00:00" if delayed else None,
        failed_at="2026-12-01T00:00:00+00:00" if failed else None,
        info=lambda: {"status": "busy" if running else "exited"},
    )


def _served(tmp_path, sessions):
    manager = SimpleNamespace(list=lambda: list(sessions), events=session_events.Events(tmp_path))
    mesh = SimpleNamespace(meshes_for_session=lambda name: [])
    app = web.Application()
    app["manager"], app["mesh"] = manager, mesh
    observer.install(app)
    return manager, app, mesh


@pytest.fixture
def home_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(observer.paths, "daemon_dir", lambda: tmp_path)
    monkeypatch.setattr(search_records.paths, "daemon_dir", lambda: tmp_path)
    return tmp_path


def _serve(app, body):
    async def run():
        async with TestClient(TestServer(app)) as client:
            async def get(path):
                response = await client.get(path)
                return response.status, await response.json()
            return await body(get)
    import asyncio
    return asyncio.run(run())


def test_the_bare_answer_leaves_killed_and_archived_out(home_paths):
    sessions = [_session("live"), _session("over", running=False, archived=True),
                _session("killed", running=False), _session("paused", running=False, paused=True),
                _session("failed", running=False, failed=True),
                _session("held", running=False, held=True)]
    _, app, _ = _served(home_paths, sessions)

    async def body(get):
        status, doc = await get("/api/observer")
        assert status == 200
        assert [r["name"] for r in doc["sessions"]] == ["live", "paused", "failed", "held"]
        assert doc["total"] == 4
        assert doc["next_cursor"] is None and doc["limit"] is None
    _serve(app, body)


def test_include_brings_the_lifecycle_rows_back(home_paths):
    sessions = [_session("live"), _session("over", running=False, archived=True),
                _session("killed", running=False)]
    _, app, _ = _served(home_paths, sessions)

    async def body(get):
        status, comma = await get("/api/observer?include=killed,archived")
        assert status == 200
        assert [r["name"] for r in comma["sessions"]] == ["live", "over", "killed"]
        assert comma["total"] == 3
        status, repeated = await get("/api/observer?include=killed&include=archived")
        assert [r["name"] for r in repeated["sessions"]] == ["live", "over", "killed"]
        status, all_of = await get("/api/observer?include=all")
        assert [r["name"] for r in all_of["sessions"]] == ["live", "over", "killed"]
        status, _ = await get("/api/observer?include=nope")
        assert status == 400
    _serve(app, body)


def test_pages_cover_every_row_once(home_paths):
    sessions = [_session(f"s{i}") for i in range(5)]
    _, app, _ = _served(home_paths, sessions)

    async def body(get):
        seen, cursor, pages = [], None, 0
        while True:
            path = "/api/observer?limit=2"
            if cursor:
                path += f"&cursor={cursor}"
            status, page = await get(path)
            assert status == 200 and page["total"] == 5 and page["limit"] == 2
            seen += [r["name"] for r in page["sessions"]]
            pages += 1
            cursor = page["next_cursor"]
            if not cursor:
                break
        assert pages == 3
        assert seen == [f"s{i}" for i in range(5)]
    _serve(app, body)


def test_a_cursor_outside_its_filter_is_refused(home_paths):
    sessions = [_session(f"s{i}") for i in range(3)]
    _, app, _ = _served(home_paths, sessions)

    async def body(get):
        status, first = await get("/api/observer?limit=1")
        cursor = first["next_cursor"]
        assert cursor
        status, _ = await get(f"/api/observer?cursor={cursor}")
        assert status == 400          # cursor needs limit
        status, _ = await get(f"/api/observer?limit=1&include=killed&cursor={cursor}")
        assert status == 400          # another lifecycle filter mid-traversal
        status, _ = await get("/api/observer?limit=1&cursor=%25%25%25")
        assert status == 400          # not a cursor at all
        status, _ = await get("/api/observer?limit=-1")
        assert status == 400
    _serve(app, body)


@pytest.mark.parametrize("dying", [
    ("a",),          # a row before the anchor leaves the filter
    ("b",),          # the anchor itself leaves the filter
    ("a", "b"),      # both: the anchor's stored position is the only thing left
])
def test_the_cursor_anchor_keeps_the_rows_behind_it(home_paths, dying):
    """A session that dies before or at the cursor must not pull the next page up.

    The cursor names the row it ended on and carries that row's position in
    the manager's order *before* the lifecycle filter. Counting the position
    after the filter is what broke here (s7458 review): when the anchor itself
    died, every later row moved up by one and ``index + 1`` skipped ``c``.
    """
    sessions = [_session("a"), _session("b"), _session("c"), _session("d")]
    _, app, _ = _served(home_paths, sessions)

    async def body(get):
        status, first = await get("/api/observer?limit=2")
        assert [r["name"] for r in first["sessions"]] == ["a", "b"]
        # Each named session is killed now: it leaves the default set between
        # the pages, which is what used to shift the rows behind the cursor.
        for row in sessions:
            if row.sdef.name in dying:
                row.exited = True
                row.archived_at = None
        status, second = await get(f"/api/observer?limit=2&cursor={first['next_cursor']}")
        assert [r["name"] for r in second["sessions"]] == ["c", "d"]
        assert [r["name"] for r in second["sessions"]].count("b") == 0
    _serve(app, body)


def test_a_traversal_that_kills_every_earlier_row_still_reaches_the_tail(home_paths):
    """The pathological run of the same defect: the whole prefix dies.

    Every row before the anchor gone means the filtered position of the anchor
    is ``-1``; the stored unfiltered position still decides where the next page
    starts, so the tail is reached exactly once.
    """
    sessions = [_session(f"s{i}") for i in range(6)]
    _, app, _ = _served(home_paths, sessions)

    async def body(get):
        status, first = await get("/api/observer?limit=3")
        assert [r["name"] for r in first["sessions"]] == ["s0", "s1", "s2"]
        for row in sessions[:3]:
            row.exited = True
        status, second = await get(f"/api/observer?limit=3&cursor={first['next_cursor']}")
        assert [r["name"] for r in second["sessions"]] == ["s3", "s4", "s5"]
        assert second["next_cursor"] is None
    _serve(app, body)


def test_names_answers_only_those_rows(home_paths):
    sessions = [_session("live"), _session("other"), _session("over", running=False, archived=True)]
    _, app, _ = _served(home_paths, sessions)

    async def body(get):
        status, doc = await get("/api/observer?names=live,over&include=archived&ended=1")
        assert status == 200
        assert [r["name"] for r in doc["sessions"]] == ["live", "over"]
    _serve(app, body)


def test_the_settings_write_returns_after_the_file_is_there(home_paths):
    """The save is a file create plus ``os.replace``; the route now hands it
    to a worker thread and still answers only once it is done."""
    sessions = [_session("live")]
    _, app, _ = _served(home_paths, sessions)

    async def run():
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/api/observer/settings",
                                         json={"enabled": False, "scope": "all"})
            assert response.status == 200
            settings = json.loads((home_paths / "observer.json").read_text(encoding="utf-8"))
            assert settings["enabled"] is False
    import asyncio
    asyncio.run(run())


# --------------------------------------------------------------------------- #
# claunch-g56ik: one to_dict per definition object
# --------------------------------------------------------------------------- #
def test_a_definition_builds_its_dict_once_and_keeps_the_value():
    from claude_launcher.daemon import harness
    sdef = SessionDef(name="cached", task="do the thing", env={"A": "1"})
    first = sdef.to_dict()
    second = sdef.to_dict()
    assert first is second
    assert first["task"] == "do the thing" and first["env"] == {"A": "1"}
    ref, cached = harness._TO_DICT_CACHE[id(sdef)]
    assert ref() is sdef and cached is first


def test_a_replaced_definition_does_not_read_the_old_dict():
    from dataclasses import replace
    sdef = SessionDef(name="shape", task="before")
    sdef.to_dict()
    newer = replace(sdef, task="after")
    assert newer.to_dict()["task"] == "after"
    assert sdef.to_dict()["task"] == "before"


def test_a_recycled_address_does_not_receive_the_old_dict():
    """The entry keeps a weak reference and the lookup compares with ``is``,
    so a new definition that lands on a collected one's address rebuilds."""
    from claude_launcher.daemon import harness
    first = SessionDef(name="reuse", task="before")
    address = id(first)
    first.to_dict()
    assert harness._TO_DICT_CACHE[address][0]() is first
    del first
    gc.collect()
    # Whatever address the next definition gets, a stale entry at ``address``
    # must not answer for it.
    entry = harness._TO_DICT_CACHE.get(address)
    assert entry is None or entry[0]() is None
    newer = SessionDef(name="reuse", task="after")
    assert newer.to_dict()["task"] == "after"


def test_concurrent_definitions_do_not_race_the_cache():
    """The loop's handlers and the observer's worker threads both call this.

    Unguarded, the prune iterated the cache while another thread inserted into
    it -- and in this free-threading build that came back out of a
    session-create request as a 500 (`RuntimeError: dictionary changed size
    during iteration`, found by the 372-module landing-tree run, 2026-12-01).
    Enough definitions to cross the prune threshold, from several threads.
    """
    import threading

    errors = []

    def work(n):
        try:
            for i in range(200):
                sdef = SessionDef(name=f"t{n}-{i}", task="concurrent")
                assert sdef.to_dict()["name"] == f"t{n}-{i}"
        except BaseException as exc:        # noqa: BLE001 - the failure is the point
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
