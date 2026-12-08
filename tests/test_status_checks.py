"""Configurable agent-reported Y/N status checks."""

from __future__ import annotations

import asyncio
import sys
import threading
import time

from claude_launcher import harnesses, status_checks_mcp, store
from claude_launcher.daemon import status_checks
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager


BEARER = {"Authorization": "Bearer sekrit"}


async def _serve(mgr):
    from aiohttp.test_utils import TestClient, TestServer

    client = TestClient(TestServer(build_app(
        mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr)
    )))
    await client.start_server()
    return client


def _register_py_harness() -> None:
    store.update(lambda doc: doc.update({
        "harnesses": {"py": {"command": [sys.executable, "-u", "-c", "import time; time.sleep(60)"]}}
    }))


def test_status_check_storage_keeps_reports_per_session(home):
    rows = status_checks.set_entries([
        {"name": "Tests", "question": "Tests passed?"},
        {"name": "Merged", "question": "Merged?", "enabled": False},
    ])
    assert len(rows) == 2 and rows[0]["enabled"] is True

    reported = status_checks.report("s1", [{"id": rows[0]["id"], "answer": "yes"}])
    assert reported[0]["report"]["answer"] == "yes"
    assert reported[0]["report"]["source"] == "agent"
    assert status_checks.session_entries("s2", enabled_only=True) == [
        {"id": rows[0]["id"], "name": "Tests", "question": "Tests passed?", "enabled": True}
    ]
    assert status_checks.digests(["s1"])["s1"][0]["answer"] == "yes"


def test_status_checks_upgrade_sentence_only_entries_to_named_entries(home):
    rows = status_checks.set_entries([{"question": "Tests passed?"}])

    assert rows[0]["name"] == "Tests passed?"


def test_status_checks_api_reports_and_force_refresh(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        client = await _serve(mgr)
        try:
            mgr.create(SessionDef(name="s1", harness="py", cwd=str(tmp_path)))
            created = await client.post(
                "/api/status-checks", json={"name": "Tests", "question": "Tests passed?"}, headers=BEARER
            )
            assert created.status == 201
            check = (await created.json())["check"]

            got = await client.get("/api/sessions/s1/status-checks", headers=BEARER)
            assert (await got.json())["checks"][0]["name"] == "Tests"
            report = await client.post(
                "/api/sessions/s1/status-checks/reports",
                json={"answers": [{"id": check["id"], "answer": "no"}]}, headers=BEARER,
            )
            assert report.status == 200
            assert (await report.json())["checks"][0]["report"]["answer"] == "no"

            refreshed = await client.post(
                "/api/sessions/s1/status-checks/refresh", headers=BEARER
            )
            assert refreshed.status == 200
            assert (await refreshed.json())["delivered"] is True
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_refresh_wakes_a_held_session_and_queues_the_request(home, tmp_path):
    """claunch-t1r9j: a held session is asleep, not gone. The checks button
    wakes it and the refresh block is typed into the woken session; a killed
    record is still refused."""
    from claude_launcher.daemon.session import DeadSession

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        client = await _serve(mgr)
        try:
            status_checks.set_entries([{"name": "Tests", "question": "Tests passed?"}])
            for name, held_at in (("asleep", "2026-10-13T08:00:00+00:00"), ("dead", None)):
                mgr._sessions[name] = DeadSession(
                    SessionDef(name=name, harness="claude", cwd=str(tmp_path)),
                    exit_code=0, held_at=held_at,
                )
            woken = []
            mgr.wake_soon = lambda name, **kw: woken.append((name, kw)) or True

            response = await client.post(
                "/api/sessions/asleep/status-checks/refresh", headers=BEARER
            )
            assert response.status == 200
            body = await response.json()
            assert body["delivered"] is True and body["woken"] is True
            assert [c["name"] for c in body["checks"]] == ["Tests"]
            assert woken == [("asleep", {"by": "status-checks",
                                         "deliver": status_checks.REFRESH_PROMPT})]

            response = await client.post(
                "/api/sessions/dead/status-checks/refresh", headers=BEARER
            )
            assert response.status == 409
            assert len(woken) == 1

            # Nothing configured: nothing to ask, so nothing is woken.
            status_checks.set_entries([])
            response = await client.post(
                "/api/sessions/asleep/status-checks/refresh", headers=BEARER
            )
            assert (await response.json())["delivered"] is False
            assert len(woken) == 1
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_report_route_writes_off_the_loop_and_the_hooks_return_to_it(home, tmp_path, loop_io_guard):
    """The report route's two writes run in a worker; its hooks run on the loop.

    claunch-0ephi.16: the loop-stall samples caught ``atomic.replace`` (the
    status-check JSON) and ``search_records.remember_many`` (the index mirror)
    on the loop thread, inside this route. The write moved to
    ``asyncio.to_thread``; the hook asks the RAG queue for a corpus sync and
    ``enqueue`` answers ``False`` when the calling thread has no running loop,
    so the hook must come back to the loop -- firing it in the worker would
    drop the sync silently.

    Mutation: calling ``status_checks.report`` directly from the handler makes
    this red on the guard; firing the hooks inside the worker makes ``hooked``
    hold the worker thread instead of the loop thread.
    """
    from claude_launcher.daemon import search_records

    _register_py_harness()
    loop_idents, hooked = [], []

    def hook():
        hooked.append(threading.get_ident())

    # The hook list is a module global and other tests (or a leaked app from
    # an earlier test) can leave hooks in it; a hook that raises would stop
    # this one before it runs. Keep only this test's hook for the duration.
    saved_hooks = list(search_records.change_hooks)
    search_records.change_hooks[:] = [hook]
    try:
        async def run():
            loop_idents.append(threading.get_ident())
            mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
            client = await _serve(mgr)
            try:
                mgr.create(SessionDef(name="s1", harness="py", cwd=str(tmp_path)))
                created = await client.post(
                    "/api/status-checks",
                    json={"name": "Tests", "question": "Tests passed?"},
                    headers=BEARER,
                )
                assert created.status == 201
                check = (await created.json())["check"]
                with loop_io_guard():
                    report = await client.post(
                        "/api/sessions/s1/status-checks/reports",
                        json={"answers": [{"id": check["id"], "answer": "yes"}]},
                        headers=BEARER,
                    )
                status = report.status
                body = await report.json()
                saved = status_checks.session_entries("s1", enabled_only=True)
            finally:
                await mgr.shutdown_all()
                await client.close()
            return status, body, saved

        status, body, saved = asyncio.run(run())
    finally:
        search_records.change_hooks[:] = saved_hooks

    assert status == 200
    assert body["checks"][0]["report"]["answer"] == "yes"
    assert saved[0]["report"]["answer"] == "yes"
    # Other paths (session creation, the events flush) fire the same hooks in
    # their own threads, so the assertion is that the route's hook ran on the
    # loop at least once -- a hook fired inside the report worker would leave
    # the loop thread out of the list entirely.
    assert loop_idents[0] in hooked, "the report's change hook must run on the loop thread"


def test_concurrent_reports_keep_every_session(home, monkeypatch):
    """Two reports at once must not lose each other's answers.

    ``report`` rewrites the whole status-check document from a snapshot it
    read first. While it ran on the event loop the two writers could not
    overlap; it now runs in a worker thread (claunch-0ephi.16), so the
    read-modify-write needs one lock across both writers
    (``status_checks._write_lock``). Without it the second writer's
    ``atomic.replace`` drops the first session's answers -- the first writer
    is parked inside ``_write`` here, so the losing order is forced rather
    than left to timing.

    Mutation: removing the ``with _write_lock:`` from ``report`` makes the
    second thread finish while the first is parked (``b.is_alive()`` false)
    and leaves only ``sA`` in the file.
    """
    status_checks.set_entries([{"name": "Tests", "question": "Tests passed?"}])
    preset = status_checks.entries()[0]

    real_write = status_checks._write
    entered, release = threading.Event(), threading.Event()
    first = []

    def gated_write(data):
        if not first:
            first.append(True)
            entered.set()
            # A generous bound: the test thread releases this in a finally.
            assert release.wait(15.0), "the first writer was never released"
        return real_write(data)

    monkeypatch.setattr(status_checks, "_write", gated_write)

    errors = []

    def report_as(name):
        try:
            status_checks.report(name, [{"id": preset["id"], "answer": "yes"}])
        except BaseException as exc:  # surfaced by the assertion below
            errors.append(exc)

    a = threading.Thread(target=report_as, args=("sA",), daemon=True)
    b = threading.Thread(target=report_as, args=("sB",), daemon=True)
    a.start()
    try:
        assert entered.wait(10.0), "the first report never reached its write"
        b.start()
        b.join(0.5)
        # The first writer holds the lock while parked; a second report that
        # ignores it would already be done.
        assert b.is_alive(), "the second report must wait for the first writer"
    finally:
        release.set()
        a.join(10.0)
        b.join(10.0)

    assert not errors, errors
    assert set(status_checks._read()["reports"]) == {"sA", "sB"}


def test_a_read_racing_a_replace_retries_instead_of_failing(home, monkeypatch):
    """``_read`` must open the file the way ``_write`` replaces it (claunch-67um8.1).

    ``_write`` swaps ``status-checks.json`` in with ``atomic.scratch`` plus
    ``atomic.replace``. On Windows a reader that opens the destination inside
    that rename's window gets ``PermissionError`` (WinError 5/32, or bare
    ``EACCES`` through the C runtime) -- the old file is delete-pending and the
    new one is not under the name yet. ``atomic.read_text`` exists for exactly
    this and every other module that reads a file it also replaces uses it;
    ``status_checks._read`` was the one that did not, so one writer's replace
    surfaced to another caller as ``StatusCheckError: cannot read status
    checks ... Permission denied``.

    Measured before the fix with three writers and three readers on one home:
    11 reader failures in eight seconds, and 0 with ``atomic.read_text``. The
    whole module repeats it here with two writers and two readers for ~2s,
    which is enough on this machine (the failure shows up in the first tenth of
    a second) and costs a second when it does not.

    Mutation: change ``atomic.read_text(path)`` back to ``path.read_text()``
    and this test raises ``StatusCheckError`` naming the rename window.
    """
    from claude_launcher.daemon import paths

    status_checks.set_entries([{"name": "Tests", "question": "Tests passed?"}])
    stop = threading.Event()
    read_failures, write_failures = [], []

    def write_loop():
        while not stop.is_set():
            try:
                status_checks._write({"presets": [], "reports": {}})
            except BaseException as exc:  # noqa: BLE001 - reported below
                write_failures.append(exc)

    def read_loop():
        while not stop.is_set():
            try:
                status_checks._read()
            except BaseException as exc:  # noqa: BLE001 - reported below
                read_failures.append(exc)

    threads = [threading.Thread(target=write_loop, daemon=True) for _ in range(2)]
    threads += [threading.Thread(target=read_loop, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    stop.wait(2.0)
    stop.set()
    for thread in threads:
        thread.join(10.0)

    # The writers contend with each other too; ``atomic.replace`` absorbs the
    # transient half of that, so a writer error is whatever survived its budget
    # (on POSIX, none of this happens at all). The read side is the defect.
    assert not read_failures, read_failures
    assert not write_failures or sys.platform == "win32", write_failures
    assert paths.status_checks_json().is_file()


def test_status_checks_mcp_reads_and_reports_only_its_session(monkeypatch):
    class Client:
        def __init__(self):
            self.calls = []

        def get(self, path):
            self.calls.append(("get", path, None))
            return {"checks": []}

        def post(self, path, body):
            self.calls.append(("post", path, body))
            return {"checks": body["answers"]}

    client = Client()
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    monkeypatch.setattr(status_checks_mcp, "_client", lambda: client)
    assert status_checks_mcp.call_tool("status_checks", {}) == {"checks": []}
    assert status_checks_mcp.call_tool(
        "report_status_checks", {"answers": [{"id": "c1", "answer": "yes"}]}
    ) == {"checks": [{"id": "c1", "answer": "yes"}]}
    assert client.calls == [
        ("get", "/api/sessions/s1/status-checks", None),
        ("post", "/api/sessions/s1/status-checks/reports", {"answers": [{"id": "c1", "answer": "yes"}]}),
    ]


def test_a_locked_index_does_not_turn_a_saved_answer_into_a_500(home, tmp_path, monkeypatch):
    """A locked index DB is a derived-store failure, not a report failure.

    ``status_checks.report`` writes the answers to disk with ``_write`` and
    *then* mirrors them into ``search_records``. That mirror opens SQLite, so
    the failure that arrives is ``sqlite3.OperationalError`` -- not an
    ``OSError`` -- and with no guard it escapes ``POST
    /api/sessions/{name}/status-checks/reports`` as a 500. The user's cost is
    the opposite of the truth: the answer WAS saved and the card says the
    report failed, so the user reports it again.

    What is asserted is the route's answer and the file behind it, not the
    index: the report must come back 200 with the answer on it, and
    ``status_checks.session_entries`` -- which reads the JSON file, the
    canonical store -- must carry it.

    Mutation: dropping the guard in ``_index_answers`` makes this red on the
    status code. The ``acid`` answer is what drives the route through
    ``capture`` at all; without an answer there is nothing to index and the
    guard would be untested.
    """
    import sqlite3

    from claude_launcher.daemon import search_records

    _register_py_harness()

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        client = await _serve(mgr)
        try:
            mgr.create(SessionDef(name="s1", harness="py", cwd=str(tmp_path)))
            created = await client.post(
                "/api/status-checks",
                json={"name": "Tests", "question": "Tests passed?"},
                headers=BEARER,
            )
            assert created.status == 201
            check = (await created.json())["check"]

            # Installed after the preset exists: the preset route does not
            # touch the index, so the only caller under test is `report`.
            monkeypatch.setattr(search_records, "capture", locked)

            report = await client.post(
                "/api/sessions/s1/status-checks/reports",
                json={"answers": [{"id": check["id"], "answer": "yes"}]},
                headers=BEARER,
            )
            status = report.status
            body = await report.json() if status == 200 else {}
            saved = status_checks.session_entries("s1", enabled_only=True)
        finally:
            await mgr.shutdown_all()
            await client.close()
        return status, body, saved

    status, body, saved = asyncio.run(run())
    assert status == 200
    assert body["checks"][0]["report"]["answer"] == "yes"
    assert saved[0]["report"]["answer"] == "yes"
