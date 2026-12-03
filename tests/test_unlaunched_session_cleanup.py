"""A session whose program never started does not outlive its create
(claunch-l4vl0).

The create path stages a session (registered, no PTY), settles its board
issue, composes the opening and only then launches it. s7493-relay was
staged, ``beads.ensure_issue`` raised a ``RuntimeError`` (claunch-iwx08),
and the create answered 500 with the record left behind: status
``starting``, no pid, never to start. ``Session.kill`` signals a PTY, and
there was none, so kill did nothing and respawn and DELETE kept refusing a
session "still running".

What these pin:

* an exception from the board link discards the staged record
  (claunch-l4vl0.1), as every other failure between stage and launch does;
* kill of a record nobody is going to launch -- no PTY, no adoption, and
  the task that staged it has finished -- files it as ended, so respawn and
  remove reach it (claunch-l4vl0.2);
* a kill that arrives while the create is still in flight is not that
  case: the record stays for the create to launch.
"""

from __future__ import annotations

import asyncio
import sys
import time

import pytest

from claude_launcher import lineage, profile, store
from claude_launcher.daemon import api as api_mod, pty_backend
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.session import DeadSession


BEARER = {"Authorization": "Bearer sekrit"}


@pytest.fixture
def py_harness(home, monkeypatch):
    store.update(lambda doc: doc.update(
        {"harnesses": {"py": {"command": [sys.executable, "-c", "pass"]}}}))
    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)

    def no_spawn(*a, **kw):
        raise AssertionError("nothing in these tests may start a program")

    monkeypatch.setattr(pty_backend, "spawn", no_spawn)


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=100, restore_default=True)


# --- claunch-l4vl0.1: the create path discards on any board-link failure ---


class _BrokenBoard:
    """A board whose link raises what claunch-iwx08 raised."""

    async def ensure_issue(self, session, **kw):
        raise RuntimeError("<asyncio.locks.Lock ...> is bound to a different event loop")

    def __getattr__(self, name):  # anything else the app asks of a board
        async def nothing(*a, **kw):
            return None
        return nothing


def _create_with_a_broken_board(tmp_path, **extra):
    from aiohttp.test_utils import TestClient, TestServer

    async def run():
        mgr = _manager()
        app = api_mod.build_app(mgr, "sekrit", started_at=time.monotonic())
        app["beads"] = _BrokenBoard()
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post("/api/sessions", headers=BEARER, json={
                "name": "w1", "profile": "py", "cwd": str(tmp_path), "task": "do it",
                **extra})
            await api_mod.settle_creates(app)
            names = [s.sdef.name for s in mgr.list()]
            record = mgr.get("w1") if "w1" in names else None
            return resp.status, names, record
        finally:
            await mgr.shutdown_all()
            await client.close()

    return asyncio.run(run())


def test_a_board_link_that_raises_leaves_no_session_behind(py_harness, tmp_path):
    """A create that waits for its arrangement (``wait: true``) answers the
    failure and discards the staged record."""
    status, names, _ = _create_with_a_broken_board(tmp_path, wait=True)
    assert status >= 500
    assert "w1" not in names


def test_a_board_link_that_raises_after_the_answer_files_the_session_failed(
        py_harness, tmp_path):
    """A background create (claunch-6qhv4) was answered before the link ran:
    the record is not discarded under a caller that was told it exists, and
    it is not left ``starting`` either -- it is an exited, failed record,
    which respawn and remove reach."""
    status, names, record = _create_with_a_broken_board(tmp_path)
    assert status == 201
    assert "w1" in names
    assert record.exited and record.failed_at


# --- claunch-l4vl0.2: kill ends a record nobody will launch ---------------


def test_kill_of_an_orphaned_staged_session_ends_it(py_harness):
    async def run():
        mgr = _manager()

        async def create_that_dies():
            mgr.stage(SessionDef(name="w1", harness="py"))
            raise RuntimeError("the create failed after staging")

        with pytest.raises(RuntimeError):
            await asyncio.create_task(create_that_dies())
        orphan = mgr.get("w1")
        assert orphan.pty is None and not orphan.exited

        mgr.kill("w1", by={"kind": "user", "via": "web"})
        ended = mgr.get("w1")
        assert ended.exited
        assert isinstance(ended, DeadSession)
        assert ended.ended_by == {"kind": "user", "via": "web"}
        # what kept refusing before: removal reaches it now
        mgr.remove("w1")
        assert "w1" not in [s.sdef.name for s in mgr.list()]

    asyncio.run(run())


def test_kill_during_an_in_flight_create_keeps_the_staged_record(py_harness):
    async def run():
        mgr = _manager()
        staged = asyncio.Event()
        release = asyncio.Event()

        async def create_in_flight():
            mgr.stage(SessionDef(name="w1", harness="py"))
            staged.set()
            await release.wait()

        task = asyncio.create_task(create_in_flight())
        await staged.wait()
        mgr.kill("w1")
        session = mgr.get("w1")
        assert not isinstance(session, DeadSession) and not session.exited
        release.set()
        await task
        mgr.discard("w1")

    asyncio.run(run())
