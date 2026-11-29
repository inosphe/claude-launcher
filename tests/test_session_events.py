"""Mechanical events survive restarts and share the observer timeline."""
import asyncio
import threading
from types import SimpleNamespace

import pytest

from claude_launcher.daemon import observer, session_events
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.session import DeadSession


def test_history_is_bounded_durable_and_isolated_by_creation(tmp_path, monkeypatch):
    monkeypatch.setattr(session_events, "LIMIT", 3)
    session = SimpleNamespace(sdef=SimpleNamespace(name="s1"), created_at="first")
    events = session_events.Events(tmp_path)
    for action in ("pause", "resume", "kill", "archive"):
        events.record(session, action, action)
    events.flush()
    restored = session_events.Events(tmp_path)
    assert [e["kind"] for e in restored.rows(session)] == ["resume", "kill", "archive"]
    assert restored.rows(session) == events.rows(session)
    session.created_at = "second"
    assert restored.rows(session) == []


def test_observer_merges_all_origins_by_instant_while_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(observer.paths, "daemon_dir", lambda: tmp_path)
    session = SimpleNamespace(sdef=SimpleNamespace(name="s1", cwd="/repo"),
                              created_at="first", exited=True, info=lambda: {})
    events = session_events.Events(tmp_path)
    manager = SimpleNamespace(list=lambda: [session], events=events)
    service = observer.Observer(manager, SimpleNamespace(meshes_for_session=lambda _: []))
    mechanical = events.record(session, "archive", "세션 보관")
    mechanical["at"] = "2026-09-18T09:30:00+09:00"
    service.data["sessions"]["s1"] = {"events": [
        {"id": "observed", "at": "2026-09-18T01:00:00Z", "text": "observed"}]}
    monkeypatch.setattr(service.reports, "rows", lambda _: [
        {"id": "direct", "at": "2026-09-18T00:00:00+00:00", "text": "direct", "state": "done"}])
    result = service.snapshot()
    assert not result["enabled"]
    assert [e["id"] for e in result["sessions"][0]["events"]] == ["direct", mechanical["id"], "observed"]
    assert mechanical["needs_action"] is False
    assert mechanical["origin"] == "daemon"


def test_control_events_only_follow_success_and_preserve_resume_history(home, monkeypatch):
    mgr = SessionManager(idle_threshold=1, scrollback=100, restore_default=True)
    old = DeadSession(SessionDef(name="s1", cwd="/repo"), paused_at="paused")
    mgr._sessions["s1"] = old
    monkeypatch.setattr(mgr, "persist", lambda: None)

    def fail(*args, **kwargs):
        raise RuntimeError("launch failed")

    monkeypatch.setattr(mgr, "create", fail)
    with pytest.raises(RuntimeError):
        mgr.respawn("s1")
    assert mgr.events.rows(old) == []
    assert mgr.get("s1") is old

    def create(sdef, **kwargs):
        new = DeadSession(sdef, created_at=kwargs["created_at"])
        mgr._sessions[sdef.name] = new
        return new

    monkeypatch.setattr(mgr, "create", create)
    resumed = mgr.respawn("s1")
    respawned = mgr.respawn("s1")
    mgr.archive("s1")
    mgr.archive("s1")
    mgr.kill("s1")
    mgr.pause("s1")
    assert [e["kind"] for e in mgr.events.rows(respawned)] == ["resume", "respawn", "archive"]
    assert mgr.events.rows(resumed) == mgr.events.rows(old)


def test_worktree_event_contains_old_and_new_location_only_after_success(home, tmp_path, monkeypatch):
    mgr = SessionManager(idle_threshold=1, scrollback=100, restore_default=True)
    old = DeadSession(SessionDef(name="s1", harness="codex", cwd="/old"))
    mgr._sessions["s1"] = old

    def fail(*args):
        raise RuntimeError("launch failed")

    monkeypatch.setattr(mgr, "_recreate", fail)
    with pytest.raises(RuntimeError):
        asyncio.run(mgr.migrate("s1", str(tmp_path)))
    assert mgr.events.rows(old) == []
    monkeypatch.setattr(mgr, "_recreate", lambda name, session, definition:
                        DeadSession(definition, created_at=session.created_at))
    moved, carried, _slots = asyncio.run(mgr.migrate("s1", str(tmp_path)))
    event = mgr.events.rows(moved)[-1]
    assert event["kind"] == "worktree" and not carried
    assert event["details"] == {
        "previous": "/old",
        "current": str(tmp_path),
        "transcript_moved": False,
        "slots_moved": [],
        "project": None,
    }


def test_history_write_failure_does_not_change_control_result(tmp_path, monkeypatch, caplog):
    events = session_events.Events(tmp_path)
    session = SimpleNamespace(sdef=SimpleNamespace(name="s1"), created_at="first")
    def fail(*args):
        raise OSError("disk unavailable")
    monkeypatch.setattr(session_events.atomic, "replace", fail)
    event = events.record(session, "kill", "세션 종료 요청")
    events.flush()
    assert events.rows(session) == [event]
    assert "could not persist session event" in caplog.text


def test_index_failure_does_not_change_control_result(tmp_path, monkeypatch, caplog):
    """The index mirror failing must not fail the control operation.

    ``search_records.remember`` runs after the row is in the cache and the file,
    outside the lock, in its own guard (claunch-tsmqd). A caller that treated
    its failure as the operation's failure would invite a retry of a control
    action that already happened.
    """
    events = session_events.Events(tmp_path)
    session = SimpleNamespace(sdef=SimpleNamespace(name="s1"), created_at="first")

    from claude_launcher.daemon import search_records

    def fail(*args, **kwargs):
        raise OSError("index unavailable")

    monkeypatch.setattr(search_records, "remember", fail)
    event = events.record(session, "kill", "세션 종료 요청")
    events.flush()

    assert events.rows(session) == [event]
    restored = session_events.Events(tmp_path)
    assert [row["id"] for row in restored.rows(session)] == [event["id"]]
    assert "could not index session event" in caplog.text


def test_a_locked_index_database_does_not_change_control_result(
        tmp_path, monkeypatch, caplog):
    """A locked or full index database must not fail the control operation.

    ``search_records.remember`` opens SQLite with a 10 s timeout against the
    daemon directory, so the failure it actually hits in production is
    ``sqlite3.OperationalError`` ("database is locked" / "database or disk is
    full") -- not ``OSError``. ``sqlite3.Error`` is not an ``OSError``
    subclass (its MRO is OperationalError -> DatabaseError -> Error ->
    Exception), so a guard written for ``OSError`` alone lets it escape
    :meth:`Events.record` and the caller sees a failed kill/pause/archive that
    did happen (claunch-mxar3).

    This is the same guarantee as
    ``test_index_failure_does_not_change_control_result`` for the exception
    class that actually arrives. Both are kept: narrowing the guard back to
    ``OSError`` turns this one red while leaving the other green.
    """
    import sqlite3

    events = session_events.Events(tmp_path)
    session = SimpleNamespace(sdef=SimpleNamespace(name="s1"), created_at="first")

    from claude_launcher.daemon import search_records

    def locked(name, batch):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(search_records, "remember", locked)
    event = events.record(session, "kill", "세션 종료 요청")
    events.flush()

    # The control operation returned, its row is on disk, and the failure was
    # reported rather than swallowed silently.
    assert events.rows(session) == [event]
    restored = session_events.Events(tmp_path)
    assert [row["id"] for row in restored.rows(session)] == [event["id"]]
    assert "could not index session event" in caplog.text


def test_a_reader_does_not_wait_on_the_index_write(tmp_path, monkeypatch):
    """The lock must end before ``search_records.remember`` (claunch-tsmqd).

    ``record`` runs on a worker thread (``pools.background`` reports refused
    spawns through ``spawn_events``) while the event loop reads the same
    session through ``rows`` for its observer snapshot. ``remember`` opens
    SQLite and commits -- median 189 ms on this host against 213 ms for the
    whole call -- so holding ``_lock`` across it parks the loop behind the
    worker's disk I/O.

    The index write is held open here, on the writer's thread, at a point the
    loop can only reach after it. If the lock still spans that call, ``rows``
    blocks until the stub returns and the reader only runs afterwards; with
    the lock released first, the reader runs while the stub is still inside.
    The assertion is the reader's completion, recorded from the stub itself.

    Mutation: moving the ``search_records.remember`` call back inside the
    ``with self._lock`` block makes this red -- the reader finishes after the
    stub returns instead of during it.
    """
    events = session_events.Events(tmp_path)
    session = SimpleNamespace(sdef=SimpleNamespace(name="s1"), created_at="first")
    # Populate the cache first, so ``rows`` from the reader cannot block on a
    # file read that has nothing to do with the lock.
    events.record(session, "kill", "첫 이벤트")

    from claude_launcher.daemon import search_records

    reader_done = threading.Event()
    reader_finished_inside = {}

    def slow_remember(name, batch):
        # The reader thread starts while this call is in progress.
        reader_done.wait(timeout=2.0)
        reader_finished_inside["value"] = reader_done.is_set()
        return True

    def read():
        events.rows(session)
        reader_done.set()

    monkeypatch.setattr(search_records, "remember", slow_remember)
    reader = threading.Thread(target=read)
    writer = threading.Thread(target=lambda: events.record(session, "resume", "재개"))
    writer.start()
    reader.start()
    writer.join(timeout=15)
    reader.join(timeout=15)
    events.flush(timeout=60)

    assert not writer.is_alive(), "the writer never returned"
    assert not reader.is_alive(), "the reader never returned"
    assert reader_finished_inside.get("value") is True, (
        "rows() was still blocked while the index write was in progress -- the "
        "lock spans search_records.remember, so the event loop waits on it")



def _both_miss_the_cache_together(events, session, action_a, action_b):
    """Drive two ``record`` calls so both must miss the cache before either writes.

    The collision is the **cache miss**, so merely starting two threads does not
    reach it reliably: whichever finishes first populates the cache, and the
    second is then a plain ``list.append``, which the GIL already makes safe.
    The miss is held open at the one place both writers must pass before either
    can install a list -- the file read inside :meth:`Events.rows`.

    ``_path`` is that read's first step, and each ``record`` calls it twice
    (once through ``rows`` to read, once to name the file it writes). So the
    gate is per thread and only on its **first** call. Both threads wait there
    until both have arrived.

    With the lock this rendezvous is unreachable: the first writer holds
    ``_lock`` across the read *and* the write, so the second never reaches the
    read until the first is done. Its wait then times out and the barrier
    breaks, which is the pass case -- both rows end up in the file, because the
    two records were serialized. Without the lock both threads arrive, each
    reads the file, each gets its own list, and the second write drops the
    first writer's row -- which is the red case this test exists to show.
    """
    original = session_events.Events._path
    arrived = threading.Barrier(2, timeout=1.0)
    seen = {}
    failures = []

    def first_call_only(self, key):
        ident = threading.get_ident()
        seen[ident] = seen.get(ident, 0) + 1
        if seen[ident] == 1:
            try:
                arrived.wait()
            except threading.BrokenBarrierError:
                pass          # serialized by the lock -- see the docstring
        return original(self, key)

    def write(action):
        try:
            events.record(session, action, action)
        except BaseException as exc:  # noqa: BLE001 - surfaced to the caller
            failures.append(exc)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(session_events.Events, "_path", first_call_only)
        threads = [threading.Thread(target=write, args=(action,))
                   for action in (action_a, action_b)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

    assert not any(thread.is_alive() for thread in threads), "a writer never returned"
    return failures


def test_two_threads_recording_the_first_event_of_one_session_keep_both(
        tmp_path, monkeypatch):
    """The daemon records the same session from the loop and a worker thread.

    ``cflow2_exec.spawn_session``/``_spawn_fork`` report through
    ``spawn_events`` on ``pools.background``, and the loop records control
    events through ``manager``. For a session's **first** event both threads
    miss the cache, each reads the file into its own list, and whichever writes
    second writes a list the other's row is not in -- so one event survives.
    Once both share the cached list ``list.append`` is atomic under the GIL;
    the miss is the whole hazard (claunch-tn2wo).

    The lock must cover the miss, which is what this measures: replacing
    ``Events._lock`` with a no-op makes it read ``['fail']`` instead of
    ``['fail', 'kill']``, every run. Holding the lock across the write too
    guards a second hazard (the dump walking a list another thread appends to),
    and that half is not measured here -- guarding only the lookup still passes,
    so this test claims the miss and nothing more.
    """
    monkeypatch.setattr(session_events, "LIMIT", 200)
    session = SimpleNamespace(sdef=SimpleNamespace(name="s1"), created_at="first")
    events = session_events.Events(tmp_path)

    failures = _both_miss_the_cache_together(events, session, "kill", "fail")
    assert failures == [], f"record() raised: {failures}"

    # Both writers' rows are in the file, not just the one that wrote last.
    events.flush()
    restored = session_events.Events(tmp_path)
    kinds = sorted(row["kind"] for row in restored.rows(session))
    assert kinds == ["fail", "kill"], (
        "one event was lost: the two writers both missed the cache and the "
        f"second write replaced the first writer's list, got {kinds}")
def test_kill_records_request_then_exit_and_noop_is_silent(home, monkeypatch):
    mgr = SessionManager(idle_threshold=1, scrollback=100, restore_default=True)
    session = SimpleNamespace(sdef=SessionDef(name="s1"), created_at="first",
                              exited=False, exit_code=0, kill=lambda **kwargs: None)
    mgr._sessions["s1"] = session
    monkeypatch.setattr(mgr, "persist", lambda: None)
    mgr.kill("s1", force=True)
    assert mgr.events.rows(session)[0]["details"] == {"force": True}
    session.exited = True
    mgr._session_exited(session)
    mgr.kill("s1")
    assert [e["kind"] for e in mgr.events.rows(session)] == ["kill", "exit"]
    mgr.shutting_down = True
    mgr._session_exited(session)
    assert len(mgr.events.rows(session)) == 2



def _session(name="s1", created="first"):
    return SimpleNamespace(sdef=SimpleNamespace(name=name), created_at=created)


class _IndexProbe:
    """A ``search_records.remember`` stand-in scoped to one session's rows.

    ``Events._index`` resolves ``search_records.remember`` when the writer
    thread runs the job, and ``remember`` is a module attribute, so a queued
    index write from an earlier test's writer lands on whatever patch is
    installed when it finally runs. Every other collector in this module
    filters on its session name for that reason; the hold/collect pair here
    must too, or a foreign row sets ``entered`` (the test then waits on and
    judges a job it never armed) and joins ``collected``
    (claunch-0ephi.10.1).
    """

    def __init__(self, session):
        self.session = session
        self.entered = threading.Event()
        self.gate = threading.Event()
        self.collected = []

    def hold(self, name, batch):
        if name != self.session.sdef.name:
            return
        self.entered.set()
        self.gate.wait(timeout=10)

    def collect(self, name, batch):
        if name == self.session.sdef.name:
            self.collected.append((name, batch[0]["kind"]))


def test_record_returns_while_the_index_write_is_still_blocked(tmp_path, monkeypatch):
    """``record`` must not wait for the file or the index (claunch-0ephi.3).

    The index write is held open on the writer thread; ``record`` has to return
    and the cache has to show the row before it is released.
    """
    from claude_launcher.daemon import search_records

    gate, entered = threading.Event(), threading.Event()

    def blocked(name, batch):
        entered.set()
        gate.wait(timeout=10)

    monkeypatch.setattr(search_records, "remember", blocked)
    events = session_events.Events(tmp_path)
    session = _session()
    try:
        event = events.record(session, "kill", "요청")
        assert events.rows(session) == [event]
        assert entered.wait(timeout=5), "the writer never started the index write"
    finally:
        gate.set()
        assert events.flush(timeout=60)


def test_the_loop_thread_never_touches_the_file_or_the_index(tmp_path, monkeypatch, loop_io_guard):
    from claude_launcher.daemon import search_records

    touched = []
    original_replace = session_events.atomic.replace

    def replace(*args):
        touched.append("replace")
        return original_replace(*args)

    def remember(name, batch):
        touched.append("remember")

    monkeypatch.setattr(session_events.atomic, "replace", replace)
    monkeypatch.setattr(search_records, "remember", remember)
    events = session_events.Events(tmp_path)
    session = _session()
    # Warm the row cache off the loop: ``rows`` reads the file on a cache miss,
    # and this test measures the writes (file rewrite and index mirror), not
    # that read. The read on a cold cache is a separate finding (see the
    # comment on claunch-0ephi.8).
    assert events.rows(session) == []

    # The guard is applied to the two stubs themselves: a call on the loop
    # thread raises, and only a call from to_thread (the flush) passes.
    with loop_io_guard("claude_launcher.daemon.session_events.atomic.replace",
                       "claude_launcher.daemon.search_records.remember"):
        async def scenario():
            events.record(session, "kill", "요청")
            await asyncio.to_thread(events.flush)

        asyncio.run(scenario())
    assert set(touched) == {"replace", "remember"}


def test_index_writes_keep_one_call_per_record_in_recorded_order(tmp_path, monkeypatch):
    """File rewrites coalesce; index writes must not -- ``remember`` sends only
    the row it is given, so a merged call would drop rows from the index."""
    from claude_launcher.daemon import search_records

    calls = []
    # Only this test's two sessions: a queued index write from an earlier
    # test's writer is dispatched to whatever ``remember`` is installed when
    # the job runs (see _queued_index_write_is_dispatched_when_the_writer_runs).
    one, two = _session("a-index-order"), _session("b-index-order")

    def remember(name, batch):
        if name in (one.sdef.name, two.sdef.name):
            calls.append((name, [e["kind"] for e in batch]))

    monkeypatch.setattr(search_records, "remember", remember)
    events = session_events.Events(tmp_path)
    for action, session in (("pause", one), ("resume", two), ("kill", one), ("archive", two)):
        events.record(session, action, action)
    assert events.flush(timeout=60)
    assert calls == [(one.sdef.name, ["pause"]), (two.sdef.name, ["resume"]),
                     (one.sdef.name, ["kill"]), (two.sdef.name, ["archive"])]
    restored = session_events.Events(tmp_path)
    assert [e["kind"] for e in restored.rows(one)] == ["pause", "kill"]
    assert [e["kind"] for e in restored.rows(two)] == ["resume", "archive"]


def test_the_writer_survives_an_unexpected_exception(tmp_path, monkeypatch, caplog):
    from claude_launcher.daemon import search_records

    # A unique session name, and a collector that ignores other names: an
    # earlier test's queued index write is dispatched to this patch when the
    # writer thread runs it (see _queued_index_write_is_dispatched_when_the_writer_runs).
    session = _session("s1-writer-survives")
    seen = []

    def remember(name, batch):
        if name != session.sdef.name:
            return
        seen.append(batch[0]["kind"])
        if batch[0]["kind"] == "first":
            raise RuntimeError("unexpected")

    monkeypatch.setattr(search_records, "remember", remember)
    events = session_events.Events(tmp_path)
    events.record(session, "first", "첫")
    events.record(session, "second", "둘")
    assert events.flush(timeout=60)
    assert seen == ["first", "second"]
    assert "session events writer failed" in caplog.text


def test_close_drains_the_queue_and_a_later_record_restarts_the_writer(tmp_path, monkeypatch):
    from claude_launcher.daemon import search_records

    # A unique session name, and a collector that ignores other names: an
    # earlier test's queued index write is dispatched to this patch when the
    # writer thread runs it (see _queued_index_write_is_dispatched_when_the_writer_runs).
    session = _session("s1-close-drain")
    seen = []

    def remember(name, batch):
        if name == session.sdef.name:
            seen.append(batch[0]["kind"])

    monkeypatch.setattr(search_records, "remember", remember)
    events = session_events.Events(tmp_path)
    events.record(session, "one", "1")
    assert events.close(timeout=60)
    assert seen == ["one"]
    assert [e["kind"] for e in session_events.Events(tmp_path).rows(session)] == ["one"]
    events.record(session, "two", "2")
    assert events.flush(timeout=60)
    assert seen == ["one", "two"]


def test_a_queued_index_write_is_dispatched_when_the_writer_runs(tmp_path, monkeypatch):
    """Why the collectors above carry a session name and filter on it.

    ``Events._index`` resolves ``search_records.remember`` when the writer
    thread runs the job, not when the event was recorded. A test that records
    without ``flush`` leaves its index write queued, and the next test installs
    its own ``monkeypatch.setattr`` before that job runs -- so the earlier
    test's row is delivered to the later test's collector. In a sweep that
    showed up as a stray ``exit`` between two recorded events
    (``['one', 'exit', 'two']``, claunch-trh9f.17.1.1): whichever test ran
    before had recorded without flushing, and its ``exit`` row arrived here.
    """
    from claude_launcher.daemon import search_records

    session = _session("s1-dispatched-later")
    events = session_events.Events(tmp_path)
    probe = _IndexProbe(session)

    monkeypatch.setattr(search_records, "remember", probe.hold)
    events.record(session, "held", "h")  # occupies the writer thread
    assert probe.entered.wait(timeout=5), "the writer never started the held index write"
    events.record(session, "queued", "q")  # waits behind it
    monkeypatch.setattr(search_records, "remember", probe.collect)
    probe.gate.set()
    try:
        assert events.flush(timeout=60)
    finally:
        probe.gate.set()  # never leave the writer blocked if the flush above failed
    assert probe.collected == [(session.sdef.name, "queued")]


def test_the_queued_write_probe_ignores_a_foreign_sessions_index_write():
    """The probe filters on its own session, like every collector above.

    A queued index write from an earlier test's writer runs ``remember``
    after this test installs its patch. Without the name filter that foreign
    call would set ``entered`` -- the test would then judge a job it never
    armed -- and its row would join ``collected`` (claunch-0ephi.10.1).
    """
    probe = _IndexProbe(_session("s1-probe-own"))
    foreign = [{"kind": "from-an-earlier-test"}]

    probe.hold("s1-some-earlier-test", foreign)
    assert not probe.entered.is_set()
    probe.collect("s1-some-earlier-test", foreign)
    assert probe.collected == []

    probe.collect("s1-probe-own", [{"kind": "mine"}])
    assert probe.collected == [("s1-probe-own", "mine")]
