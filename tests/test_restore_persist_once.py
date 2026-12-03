"""A daemon restart persists the registry once, not once per relaunch.

``restore_all`` relaunches every session that was running, one after
another, before the port is bound. Each relaunch used to end in
``persist()``, which rewrites every record in the registry (exited ones
included, about a thousand on the machine that reported it) and re-reads
every live session's transcript for its model. That is work growing with
the square of the fleet, on the stretch of the boot nobody can reach the
daemon (claunch-t8bgj). The relaunches now skip it and the one persist at
the end of ``restore_all`` writes the whole fleet.

The boot and the shutdown also report their slow parts in the log, so the
next slow restart is read off the log rather than re-measured.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
from dataclasses import replace

from claude_launcher import lineage, profile, store
from claude_launcher.daemon import __main__ as daemon_main
from claude_launcher.daemon import db
from claude_launcher.daemon import manager as manager_mod
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.session import Session

CHILD = "import sys\nprint('READY')\nsys.stdin.readline()\n"


def _register_py_harness() -> None:
    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )
    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")


class _CountingManager(SessionManager):
    """Counts persists; the launch path is the real one minus the process."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.persists = 0

    def persist(self) -> None:
        self.persists += 1
        super().persist()


def _seed(names, exited=()) -> None:
    entries = [
        {
            "def": SessionDef(name=n, harness="py", restore=True).to_dict(),
            "was_running": True,
            "created_at": f"2026-10-09T00:00:0{i}+00:00",
        }
        for i, n in enumerate(names)
    ]
    entries += [
        {
            "def": SessionDef(name=n, harness="py").to_dict(),
            "was_running": False,
            "exit_code": 0,
        }
        for n in exited
    ]
    db.open_default().save(entries, prune=True, allow_empty=True)


def test_restore_persists_once_for_the_whole_fleet(home, monkeypatch):
    _register_py_harness()
    _seed(["s1", "s2", "s3"], exited=["old1", "old2"])
    monkeypatch.setattr(Session, "start", lambda self, argv, env, cwd: None)

    async def run():
        mgr = _CountingManager(idle_threshold=0.5, scrollback=100, restore_default=True)
        assert mgr.restore_all() == []
        assert mgr.persists == 1
        # The one persist still writes every record, relaunched and exited.
        mgr.flush_persist()  # the registry write runs off the loop (claunch-4p0st.4)
        names = {e["def"]["name"] for e in db.open_default().load_all()}
        assert names == {"s1", "s2", "s3", "old1", "old2"}

    asyncio.run(run())


def test_a_relaunch_outside_a_restore_still_persists(home, monkeypatch):
    """Respawn, wake and redefine relaunch with ``restoring=True`` too. They
    still persist, but the ones that land within
    :attr:`SessionManager.PERSIST_COALESCE_SECONDS` of each other -- the
    restore queue and the use-wakes after a restart -- share one write
    (claunch-7l7b7)."""
    _register_py_harness()
    monkeypatch.setattr(Session, "start", lambda self, argv, env, cwd: None)
    monkeypatch.setattr(SessionManager, "PERSIST_COALESCE_SECONDS", 0.05)

    async def run():
        mgr = _CountingManager(idle_threshold=0.5, scrollback=100, restore_default=True)
        for name in ("s7", "s8", "s9"):
            mgr.create(SessionDef(name=name, harness="py", restore=True), restoring=True)
        assert mgr.persists == 0
        await asyncio.sleep(0.2)
        assert mgr.persists == 1
        mgr.flush_persist()  # the registry write runs off the loop (claunch-4p0st.4)
        names = {e["def"]["name"] for e in db.open_default().load_all()}
        assert names == {"s7", "s8", "s9"}

    asyncio.run(run())


def test_persist_soon_without_a_loop_persists_at_once(home):
    mgr = _CountingManager(idle_threshold=0.5, scrollback=100, restore_default=True)
    mgr.persist_soon()
    assert mgr.persists == 1


def test_any_persist_takes_the_place_of_a_pending_one(home, monkeypatch):
    """A direct persist (shutdown_all's first of all) writes everything the
    pending one would have, so the pending one does not run after it."""
    _register_py_harness()
    monkeypatch.setattr(Session, "start", lambda self, argv, env, cwd: None)
    monkeypatch.setattr(SessionManager, "PERSIST_COALESCE_SECONDS", 0.05)

    async def run():
        mgr = _CountingManager(idle_threshold=0.5, scrollback=100, restore_default=True)
        mgr.create(SessionDef(name="s9", harness="py", restore=True), restoring=True)
        mgr.persist()
        assert mgr.persists == 1
        await asyncio.sleep(0.2)
        assert mgr.persists == 1
        mgr.flush_persist()  # the registry write runs off the loop (claunch-4p0st.4)
        assert [e["def"]["name"] for e in db.open_default().load_all()] == ["s9"]

    asyncio.run(run())


def test_a_pending_persist_keeps_the_restore_guard(home, monkeypatch):
    """The coalesced write is the same persist: while a restore is filling
    the set it must not prune the records not loaded yet."""
    _register_py_harness()
    _seed(["s1"], exited=["old1"])
    monkeypatch.setattr(Session, "start", lambda self, argv, env, cwd: None)
    monkeypatch.setattr(SessionManager, "PERSIST_COALESCE_SECONDS", 0.05)

    async def run():
        mgr = _CountingManager(idle_threshold=0.5, scrollback=100, restore_default=True)
        mgr.persist_soon()
        mgr._loading = True  # a restore began before the write came due
        try:
            await asyncio.sleep(0.2)
        finally:
            mgr._loading = False
        assert mgr.persists == 1
        mgr.flush_persist()  # the registry write runs off the loop (claunch-4p0st.4)
        names = {e["def"]["name"] for e in db.open_default().load_all()}
        assert names == {"s1", "old1"}

    asyncio.run(run())


def test_restore_logs_where_its_time_went(home, monkeypatch, caplog):
    _register_py_harness()
    _seed(["s1", "s2"])
    monkeypatch.setattr(Session, "start", lambda self, argv, env, cwd: None)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=True)
        with caplog.at_level(logging.INFO, logger="claude_launcher.daemon.manager"):
            mgr.restore_all()

    asyncio.run(run())
    lines = [r.getMessage() for r in caplog.records if "restore took" in r.getMessage()]
    assert len(lines) == 1
    assert "for 2 session(s)" in lines[0]
    for part in ("prepare/replay", "spawn", "persist", "other"):
        assert part in lines[0]


def test_teardown_names_the_slow_steps(monkeypatch, caplog):
    monkeypatch.setattr(daemon_main, "SLOW_TEARDOWN_STEP", 0.05)

    async def run():
        teardown = daemon_main._Teardown()
        await teardown.step("quick", asyncio.sleep(0))
        await teardown.step("slow", asyncio.sleep(0.1))
        teardown.report()

    with caplog.at_level(logging.INFO, logger=daemon_main.log.name):
        asyncio.run(run())
    messages = [r.getMessage() for r in caplog.records]
    assert any("shutdown step 'slow' took" in m for m in messages)
    assert not any("'quick'" in m for m in messages)
    summary = [m for m in messages if m.startswith("shutdown teardown took")]
    assert len(summary) == 1 and "; slow " in summary[0]


def test_a_failing_teardown_step_is_logged_and_the_teardown_goes_on(caplog, monkeypatch):
    """A step that raises is logged, still timed, and does not stop the steps
    after it; the summary names it. An exception that left ``step`` skipped
    the rest of the teardown and the successor spawn, so a restart left the
    daemon down (claunch-5men0)."""
    monkeypatch.setattr(daemon_main, "SLOW_TEARDOWN_STEP", 0.0)
    ran = []

    async def boom():
        raise RuntimeError("deque mutated during iteration")

    async def after():
        ran.append("after")

    async def run():
        teardown = daemon_main._Teardown()
        await teardown.step("boom", boom())
        await teardown.step("after", after())
        teardown.report()

    with caplog.at_level(logging.INFO, logger=daemon_main.log.name):
        asyncio.run(run())
    assert ran == ["after"]
    messages = [r.getMessage() for r in caplog.records]
    assert "shutdown step 'boom' failed" in messages
    assert any("shutdown step 'boom' took" in m for m in messages)
    summary = [m for m in messages if m.startswith("shutdown teardown took")]
    assert len(summary) == 1 and summary[0].endswith("; failed: boom")


def test_a_cancelled_teardown_step_still_cancels():
    async def run():
        teardown = daemon_main._Teardown()
        task = asyncio.ensure_future(teardown.step("wait", asyncio.sleep(10)))
        await asyncio.sleep(0)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return True
        return False

    assert asyncio.run(run())


def test_a_persist_from_a_worker_thread_leaves_the_pending_one(home, monkeypatch):
    """The model-reconcile clock persists on a worker thread; it must not
    cancel the loop's timer from there. The pending write still runs."""
    _register_py_harness()
    monkeypatch.setattr(Session, "start", lambda self, argv, env, cwd: None)
    monkeypatch.setattr(SessionManager, "PERSIST_COALESCE_SECONDS", 0.05)

    class _ThreadTaggingManager(SessionManager):
        """Records which thread each persist ran on. The timer may fire while
        the worker-thread persist is still running on a loaded machine, so
        the two writes are told apart by thread, not by order
        (claunch-uojc9)."""

        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.threads: list[int] = []

        def persist(self) -> None:
            self.threads.append(threading.get_ident())
            super().persist()

    async def run():
        mgr = _ThreadTaggingManager(
            idle_threshold=0.5, scrollback=100, restore_default=True
        )
        mgr.create(SessionDef(name="s9", harness="py", restore=True), restoring=True)
        loop_thread = threading.get_ident()
        await asyncio.to_thread(mgr.persist)
        deadline = time.monotonic() + 10
        while loop_thread not in mgr.threads and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        on_loop = [t for t in mgr.threads if t == loop_thread]
        assert len(mgr.threads) - len(on_loop) == 1  # the worker-thread one
        assert len(on_loop) == 1  # the pending write was not cancelled

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the snapshot is built once per record, not once per persist (claunch-3q2j2)
# --------------------------------------------------------------------------- #


def _seeded_manager(monkeypatch, names=("c1", "c2")):
    """A manager holding ``names`` as live sessions, the process not started."""
    _register_py_harness()
    monkeypatch.setattr(Session, "start", lambda self, argv, env, cwd: None)
    monkeypatch.setattr(SessionManager, "PERSIST_COALESCE_SECONDS", 0.05)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=True)
        for name in names:
            mgr.create(SessionDef(name=name, harness="py", restore=True), restoring=True)
        await asyncio.sleep(0.2)  # the coalesced persist fires
        mgr.flush_persist()
        return mgr

    return asyncio.run(run())


class _CountingDefs:
    """:meth:`SessionDef.to_dict` calls, by session name."""

    def __init__(self, monkeypatch):
        self.calls: list[str] = []
        real = SessionDef.to_dict

        def counting(self):  # noqa: ANN001 -- a method being wrapped
            self_calls.append(self.name)
            return real(self)

        self_calls = self.calls
        monkeypatch.setattr(SessionDef, "to_dict", counting)


def test_an_unchanged_record_is_written_again_not_rebuilt(home, monkeypatch):
    """Persist used to build ``sdef.to_dict()`` for every session on the loop
    on every write -- thousands of records, the 8.9s stall that reported this
    (claunch-3q2j2). A session whose record reads the same values keeps the
    record built last time, and the stored record is the one a rebuild would
    produce."""
    mgr = _seeded_manager(monkeypatch)
    counter = _CountingDefs(monkeypatch)

    before = dict(mgr._registry_cache)
    mgr.persist()
    mgr.flush_persist()
    assert counter.calls == []
    assert mgr._registry_cache["c1"] is before["c1"]
    assert mgr._registry_cache["c2"] is before["c2"]
    for name, session in mgr._sessions.items():
        stored = mgr._registry_cache[name][1]
        assert stored == mgr._registry_entry(session)


def test_a_changed_record_is_rebuilt_and_its_neighbours_are_not(home, monkeypatch):
    mgr = _seeded_manager(monkeypatch)
    counter = _CountingDefs(monkeypatch)

    session = mgr._sessions["c1"]
    session.sdef = replace(session.sdef, args=["--changed"])
    mgr.persist()
    mgr.flush_persist()
    assert counter.calls == ["c1"]
    assert mgr._registry_cache["c1"][1]["def"]["args"] == ["--changed"]
    assert mgr._registry_cache["c2"][1] is not None


def test_an_equal_definition_under_a_new_identity_is_rebuilt(home, monkeypatch):
    """The stamp compares the definition object, not its content
    (claunch-onftx).

    ``reconcile_models`` hands over a new object each time, and a copy that
    compares equal is still a different definition: the record is rebuilt.
    A stamp that compared content would keep the old record here, which is
    the stale read this fix removed.
    """
    mgr = _seeded_manager(monkeypatch, names=("c1",))
    counter = _CountingDefs(monkeypatch)

    session = mgr._sessions["c1"]
    session.sdef = replace(session.sdef)  # same content, new object
    mgr.persist()
    mgr.flush_persist()
    assert counter.calls == ["c1"]


def test_a_definition_at_a_reused_address_is_still_a_change(home, monkeypatch):
    """An address is not a definition.

    ``reconcile_models`` swaps the definition object, and the allocator may
    hand the new one the address the old one had (the reading that filed
    this saw 12 repeats in 20,000 allocations). ``id`` is pinned to one
    value here to stand in for that reuse: a stamp that matched on the
    address would write the old definition's record again, while a stamp
    that holds the object sees a different definition and rebuilds.
    """
    real_id = id
    monkeypatch.setattr(
        manager_mod, "id",
        lambda obj: 0 if isinstance(obj, SessionDef) else real_id(obj),
        raising=False,
    )
    mgr = _seeded_manager(monkeypatch, names=("c1",))
    counter = _CountingDefs(monkeypatch)

    session = mgr._sessions["c1"]
    session.sdef = replace(session.sdef, args=("--after",))
    mgr.persist()
    mgr.flush_persist()
    assert counter.calls == ["c1"]
    assert mgr._registry_cache["c1"][1]["def"]["args"] == ["--after"]


def test_a_pty_record_of_plain_dicts_is_not_a_change(home, monkeypatch):
    """The PTY record hands back a fresh dict with a fresh argv list on every
    call (``dict(self.adopting)``). Compared by identity it would look like a
    change every persist; the stamp compares its content."""
    mgr = _seeded_manager(monkeypatch, names=("c1",))
    mgr._sessions["c1"].adopting = {"sid": 1, "pid": 2, "argv": ["py", "-u"]}
    counter = _CountingDefs(monkeypatch)

    mgr.persist()  # the adoption is new: this one rebuilds
    assert counter.calls == ["c1"]
    mgr.persist()
    mgr.persist()
    mgr.flush_persist()
    assert counter.calls == ["c1"]


def test_a_removed_session_leaves_the_cache(home, monkeypatch):
    mgr = _seeded_manager(monkeypatch)
    mgr._sessions.pop("c2")
    mgr.persist()
    mgr.flush_persist()
    assert set(mgr._registry_cache) == {"c1"}


def test_the_snapshot_is_built_on_the_persist_thread(home, monkeypatch):
    """The completion criterion for claunch-3q2j2: the snapshot's records are
    built on the worker, not on the loop. What the loop keeps is the read
    that tells a changed session from a repeat."""
    _register_py_harness()
    monkeypatch.setattr(Session, "start", lambda self, argv, env, cwd: None)
    monkeypatch.setattr(SessionManager, "PERSIST_COALESCE_SECONDS", 0.05)
    threads: list[str] = []
    real = SessionDef.to_dict

    def counting(self):  # noqa: ANN001 -- a method being wrapped
        threads.append(threading.current_thread().name)
        return real(self)

    monkeypatch.setattr(SessionDef, "to_dict", counting)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=True)
        for name in ("c1", "c2"):
            mgr.create(SessionDef(name=name, harness="py", restore=True), restoring=True)
        await asyncio.sleep(0.2)  # the coalesced persist fires
        mgr.flush_persist()
        await asyncio.sleep(0)  # the loop drains the cache adoption
        # One session changes: exactly its record has to be built again.
        mgr._sessions["c1"].adopting = {"sid": 1, "pid": 2, "argv": ["py", "-u"]}
        threads.clear()
        loop_thread = threading.get_ident()
        mgr.persist()
        mgr.flush_persist()
        await asyncio.sleep(0)
        return mgr, loop_thread

    mgr, _loop_thread = asyncio.run(run())
    assert threads, "the changed session's record was never built"
    # Every build of this persist happened on the executor's thread, named
    # "claunch-persist_<n>"; the loop's own thread is "MainThread" here.
    assert all(name.startswith("claunch-persist") for name in threads), threads
    # And it landed in the cache, so the next persist builds nothing.
    assert mgr._registry_cache["c1"][1] is not None
