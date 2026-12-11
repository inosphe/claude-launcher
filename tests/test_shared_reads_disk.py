"""A prebuilt answer outlives the process that built it (claunch-3gb17).

The daemon's builder keeps the dashboard's own polls warm in memory, and a
restart used to throw them away: the first request after the restart paid the
whole cold build (255 s measured on the live daemon). The builder now writes
each warmed answer to disk and the next process serves those bytes from the
moment it starts until its own first build lands.

What these tests pin:

- a published answer is on disk under the next process's key and is served
  by it while its builder has published nothing yet;
- what it cannot use -- unreadable bytes, another schema, an answer older
  than ``HARD_STALE``, a key the target no longer warms -- is discarded and
  the build runs as before;
- only the keys the builder itself warms are written, and an answer that
  cannot be written down is still served from memory;
- an answer this process already stored is never replaced by a file;
- the boot takes those files before the port opens, and the builder does not
  take them on its own (claunch-x8dqu);
- with no directory, nothing is written and nothing is read.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import __main__ as daemon_main
from claude_launcher.daemon import shared_reads
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.shared_reads import (
    HARD_STALE,
    Prebuild,
    PrebuildTarget,
    SharedReads,
)

BEARER = {"Authorization": "Bearer sekrit"}
PATH = "/api/_test/counted"


class Stable:
    """A route that always answers the same bytes."""

    def __init__(self, body: bytes = b'{"ok": true}') -> None:
        self.runs = 0
        self.body = body

    async def __call__(self, request):
        self.runs += 1
        resp = web.Response(body=self.body, status=200,
                            content_type="application/json")
        resp["X-Row"] = "row text"
        return resp


class Boom:
    """A route whose build always fails: nothing fresh can replace the file."""

    def __init__(self) -> None:
        self.runs = 0

    async def __call__(self, request):
        self.runs += 1
        raise RuntimeError("this build always fails")


class AliveBuilder:
    def is_alive(self) -> bool:
        return True

    def stop(self) -> None:
        pass

    def join(self, timeout=None) -> None:
        pass


def _target(path: str = PATH) -> PrebuildTarget:
    return PrebuildTarget(name="counted", handler=Stable(),
                          specs=(Prebuild("counted", path),))


def _reads(disk_dir, handler=None, *, max_age: float = 4.0, path: str = PATH):
    target = PrebuildTarget(name="counted", handler=handler or Stable(),
                            specs=(Prebuild("counted", path),))
    return SharedReads(max_age, clock=time.monotonic, rules={}, overrides={},
                       prebuild=(target,), disk_dir=disk_dir)


def _key(path: str = PATH) -> tuple:
    return ("counted", path, ())


def _response(body: bytes = b'{"ok": true}') -> web.Response:
    resp = web.Response(body=body, status=200, content_type="application/json")
    resp["X-Row"] = "row text"
    return resp


def _second_process(reads: SharedReads) -> None:
    """What ``start_builder`` leaves behind when it restores: a live builder
    that has published nothing of its own yet."""
    reads._builder = AliveBuilder()


def test_a_published_answer_is_served_by_the_next_process(tmp_path):
    first = _reads(tmp_path)
    assert first.publish("counted", _key(), _response()) is not None

    second = _reads(tmp_path)
    _second_process(second)
    assert second.restore() == 1

    served = second._served_by_builder("counted", _key())
    assert served is not None, "the restored answer was not served"
    assert served.body == b'{"ok": true}'
    assert served.extra == {"X-Row": "row text"}
    stats = second.stats()["routes"]["counted"]
    assert stats["restored"] == 1
    assert stats["restored_built_at"] is not None


def test_an_unreadable_file_is_discarded_and_the_build_runs(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    junk = tmp_path / "not-json.json"
    junk.write_text("this is not json", encoding="utf-8")

    reads = _reads(tmp_path)
    _second_process(reads)
    assert reads.restore() == 0
    assert not junk.exists(), "a file this process cannot read was left behind"
    assert reads._served_by_builder("counted", _key()) is None


def test_another_schema_is_not_reinterpreted(tmp_path):
    record = {
        "schema": shared_reads.DISK_SCHEMA + 1, "name": "counted",
        "path": PATH, "query": [], "built_at": time.time(), "status": 200,
        "headers": [], "compress": False, "extra": {},
        "body": "e30=",
    }
    (tmp_path / "other.json").write_text(json.dumps(record), encoding="utf-8")

    reads = _reads(tmp_path)
    assert reads.restore() == 0
    assert not (tmp_path / "other.json").exists()


def test_an_answer_past_the_hard_ceiling_is_not_served(tmp_path):
    first = _reads(tmp_path)
    first.publish("counted", _key(), _response())
    # The file says it was built longer ago than a wedged builder may serve.
    for path in tmp_path.glob("*.json"):
        record = json.loads(path.read_text("utf-8"))
        record["built_at"] = time.time() - HARD_STALE - 1.0
        path.write_text(json.dumps(record), encoding="utf-8")

    reads = _reads(tmp_path)
    _second_process(reads)
    assert reads.restore() == 0
    assert reads._served_by_builder("counted", _key()) is None


def test_a_key_the_target_no_longer_warms_is_discarded(tmp_path):
    first = _reads(tmp_path)
    first.publish("counted", _key(), _response())

    # The next process warms another path; the file answers a key nobody asked.
    reads = _reads(tmp_path, path="/api/_test/other")
    assert reads.restore() == 0
    assert list(tmp_path.glob("*.json")) == []


def test_an_answer_that_says_partial_is_not_restored(tmp_path):
    """A "not the whole fleet yet" answer does not outlive its boot.

    The roster says ``partial`` while a successor is still restoring its
    fleet (claunch-fa83c.1), and the page reads that flag as "a record this
    answer does not list is not known yet, not ended" (claunch-fa83c.2). A
    restored copy of such an answer would hand the next, ready process a
    fleet that is not there -- and the page would keep every row it cannot
    see for the file's whole HARD_STALE life. So the file is dropped, not
    served, and the first build writes a whole answer.
    """
    first = _reads(tmp_path)
    partial = _response(b'{"sessions": [], "boot": {"phase": "restoring"},'
                        b' "partial": true}')
    assert first.publish("counted", _key(), partial) is not None

    reads = _reads(tmp_path)
    _second_process(reads)
    assert reads.restore() == 0
    assert reads._served_by_builder("counted", _key()) is None
    assert list(tmp_path.glob("*.json")) == [], "the stale partial answer stayed on disk"


def test_a_row_whose_text_says_partial_is_still_restored(tmp_path):
    """The marker is the encoded member, so a session named "partial" is not
    mistaken for one -- a word in a row's text never reaches the check."""
    first = _reads(tmp_path)
    body = b'{"partial": false, "sessions": [{"name": "partial", "note": "partial"}]}'
    assert first.publish("counted", _key(), _response(body)) is not None

    reads = _reads(tmp_path)
    _second_process(reads)
    assert reads.restore() == 1
    assert reads._served_by_builder("counted", _key()).body == body


def test_a_key_the_builder_does_not_warm_is_not_written(tmp_path):
    reads = _reads(tmp_path)
    other = ("counted", "/api/_test/elsewhere", ())
    reads.publish("counted", other, _response())
    assert list(tmp_path.glob("*.json")) == []
    # ... but it is still served from memory, as before.
    with reads._lock:
        assert other in reads._stored


def test_an_answer_json_cannot_encode_is_served_from_memory_only(tmp_path):
    first = _reads(tmp_path)

    class OddResponse(web.Response):
        pass

    resp = _response()
    resp["X-Row"] = object()  # not a string: json cannot write it down
    assert first.publish("counted", _key(), resp) is not None
    assert list(tmp_path.glob("*.json")) == []
    with first._lock:
        assert _key() in first._stored


def test_a_file_never_replaces_an_answer_this_process_stored(tmp_path):
    first = _reads(tmp_path)
    first.publish("counted", _key(), _response(b'{"ok": "old"}'))

    second = _reads(tmp_path)
    _second_process(second)
    second.publish("counted", _key(), _response(b'{"ok": "new"}'))
    assert second.restore() == 0
    assert second._served_by_builder("counted", _key()).body == b'{"ok": "new"}'


def test_without_a_directory_nothing_is_read_or_written(tmp_path):
    unused = tmp_path / "disk"
    reads = _reads(None)
    assert reads.publish("counted", _key(), _response()) is not None
    reads._builder = AliveBuilder()
    assert reads.restore() == 0
    assert not unused.exists()


async def _get(client, path=PATH):
    resp = await client.get(path, headers=BEARER)
    return resp.status, await resp.text()


def test_the_restart_serves_the_previous_answer_while_its_build_fails(home, tmp_path):
    """End to end: process 1 publishes; process 2 starts its builder, whose
    builds all fail, and the poll is still answered -- from the file."""

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200,
                             restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(),
                        shared_read_max_age=4.0)
        handler = Stable()
        reads = _reads(tmp_path, handler)
        app["shared_reads"] = reads
        app.router.add_get(PATH, shared_reads.shared("counted")(handler))
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            reads.start_builder(app)
            assert await _wait_until(
                lambda: reads.stats()["routes"]["counted"]["prebuilds"] >= 1)
        finally:
            reads.stop_builder()
            await client.close()

        mgr2 = SessionManager(idle_threshold=0.5, scrollback=200,
                              restore_default=True)
        app2 = build_app(mgr2, "sekrit", started_at=time.monotonic(),
                         shared_read_max_age=4.0)
        boom = Boom()
        reads2 = _reads(tmp_path, boom)
        app2["shared_reads"] = reads2
        app2.router.add_get(PATH, shared_reads.shared("counted")(boom))
        client2 = TestClient(TestServer(app2))
        # The boot takes the previous process's answers before the socket
        # accepts, then starts the builder after the bind (claunch-x8dqu).
        assert reads2.restore() == 1
        await client2.start_server()
        try:
            reads2.start_builder(app2)
            assert reads2.stats()["routes"]["counted"]["restored"] == 1
            status, body = await _get(client2)
            assert status == 200 and body == '{"ok": true}'
            stats = reads2.stats()["routes"]["counted"]
            assert stats["computes"] == 0, "the poll waited for a build"
            assert stats["hits"] >= 1
            assert boom.runs >= 1, "the builder never tried its own build"
        finally:
            reads2.stop_builder()
            await client2.close()

    asyncio.run(run())


def test_the_boot_restores_before_the_port_opens():
    """claunch-x8dqu: a poll that lands between the bind and the builder's
    first pass has to find the previous answer already in memory.

    The daemon boot is not run by the tests, so the order is pinned where it
    is written: ``_serve`` takes the disk answers before ``site.start()``. A
    fix that moves the call back after the bind is red here even though every
    behavioral test would still pass, because the behavioral tests call
    ``restore()`` themselves.
    """
    source = inspect.getsource(daemon_main._serve)
    assert 'app["shared_reads"].restore()' in source, (
        "the boot no longer restores at all")
    restore_at = source.index('app["shared_reads"].restore()')
    listen_at = source.index("await site.start()")
    assert restore_at < listen_at, (
        "the boot takes the disk answers after the port opens, so the first "
        "request can still run the whole build itself")


def test_the_builder_leaves_restoring_to_the_boot():
    """The other half of the order: ``start_builder`` must not restore.

    While it did, the boot-side call could be removed and nothing would
    notice until a poll happened to arrive before the builder started.
    """
    source = inspect.getsource(shared_reads.SharedReads.start_builder)
    assert "self.restore()" not in source, (
        "start_builder restores again; the boot-side call then no longer "
        "guarantees the first request is answered from the file")


def test_a_second_restore_says_why_it_skips(tmp_path, caplog):
    """The skip branch is the one that used to leave no trace.

    A key this process already answered is not replaced by a file, and the
    reason is said out loud: without the line, ``restored`` staying flat
    reads the same whether a file was taken, skipped or unusable.
    """
    first = _reads(tmp_path)
    assert first.publish("counted", _key(), _response()) is not None

    second = _reads(tmp_path)
    with caplog.at_level("INFO",
                         logger="claude_launcher.daemon.shared_reads"):
        assert second.restore() == 1
        assert second.restore() == 0

    said = [r.getMessage() for r in caplog.records]
    assert any("not restored from" in line and "already answered" in line
               for line in said), said


async def _wait_until(predicate, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return False
