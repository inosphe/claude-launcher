"""The cursor append journal: one short line per delivery (claunch-ddewf.1).

A delivery used to rewrite ``cursors.json`` whole -- every cursor, receipt,
response watch and dismissal on the mesh -- to move one member's position.
#1837 made that cheaper by deferring the write, and the deferral broke the
reload contract: a restart could read a position older than the one the
terminal had already been given. The revert restored the contract and the
cost. This journal keeps the write synchronous and makes it small instead:
the append carries only the keys the write touched, and the snapshot is
rewritten when the journal is folded back into it.

What the tests below hold on to:

* a delivery appends one line and leaves the snapshot alone, and a reload
  sees the position the write carried;
* a line a crash cut in half is dropped on its own: replay skips it, keeps
  reading the lines after it, and rewrites the journal with the lines that
  did parse, so the positions on both sides survive -- the last delivered one
  included;
* a death between the append and the next snapshot loses nothing, because
  the append is the durable record until the compaction folds it in;
* compaction rewrites the snapshot first and truncates the journal second,
  so a reload at any point in between reads the newer value of every key the
  journal named -- applied once from the snapshot, or twice when a line is
  replayed onto it. A key moved in memory without being named is only in the
  snapshot, and a stale journal line replayed onto it moves it back, which
  asks for a re-delivery and loses no message;
* the write is safe to call from a thread, which is what moving the delivery
  path off the event loop (claunch-oopm9) will need;
* the cursor lock covers the rename, not the write: a worker's slow snapshot
  rewrite does not make a loop caller that appends a journal line wait for
  its duration (claunch-52egj).
* a full write that lands between an off-loop write's text and its worker
  taking the lock is not overwritten by that older text: every text carries
  the stamp it was built at, and a worker skips a text no newer than the one
  already on disk (claunch-0ephi.17 rework, review ask2-d52e5dcc). The stamp
  is what keeps the *newer* text when two off-loop writes overlap in either
  lock order (review ask2-c1b3304c).
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading

import pytest

from claude_launcher.daemon import mesh as mesh_mod
from claude_launcher.daemon.mesh import CURSOR_JOURNAL, Member, MeshManager

from test_mesh import _manager
from test_mesh_delivery_receipt_window import FakeSession


def _team(tmp_path):
    sessions = {name: FakeSession(name) for name in ("s1", "s2", "s3")}
    mgr = _manager()
    mgr.get = lambda name: sessions[name]
    mm = MeshManager(mgr, root=tmp_path / "mesh")
    mesh = mm.create("team")
    mesh.members = {
        "lead": Member("lead", "s1", role="leader"),
        "w1": Member("w1", "s2", role="worker"),
        "w2": Member("w2", "s3", role="worker"),
    }
    mm._persist_def(mesh)
    mm.set_policy("team", {"backpressure": {"enabled": False, "min_gap": 0.0}})
    mm._persist_cursors(mesh)
    return mm, mesh, tmp_path / "mesh" / "team", sessions


def _reload(tmp_path):
    mm = MeshManager(_manager(), root=tmp_path / "mesh")
    mm.load_all()
    return mm.get("team")


def _journal_lines(d):
    path = d / CURSOR_JOURNAL
    if not path.is_file():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_a_delivery_appends_one_line_and_leaves_the_snapshot(tmp_path, home):
    """The hot path's write: one line naming what moved, snapshot untouched."""
    mm, mesh, d, _ = _team(tmp_path)
    snapshot = (d / "cursors.json").read_text(encoding="utf-8")

    async def run():
        await mm.send("team", "w1", "lead", "one")
        await mm._deliver_to(mesh, mesh.members["lead"])

    asyncio.run(run())

    assert mesh.cursors["lead"] == 1
    assert (d / "cursors.json").read_text(encoding="utf-8") == snapshot
    assert len(_journal_lines(d)) == 1
    # The journal line is what a restart reads the position back from.
    assert _reload(tmp_path).cursors["lead"] == 1


def test_a_corrupt_last_line_falls_back_to_the_prior_position(tmp_path, home):
    """A crash mid-append leaves half a line: replay stops there."""
    mm, mesh, d, _ = _team(tmp_path)
    mesh.cursors["w1"] = 1
    mm._persist_cursors(mesh, changed={"members": ["w1"]})
    mesh.cursors["w1"] = 2
    mm._persist_cursors(mesh, changed={"members": ["w1"]})

    path = d / CURSOR_JOURNAL
    first, second = path.read_text(encoding="utf-8").splitlines()
    path.write_text(first + "\n" + second[: len(second) // 2], encoding="utf-8")

    assert _reload(tmp_path).cursors["w1"] == 1


def test_a_torn_tail_does_not_hide_the_lines_after_it(tmp_path, home):
    """A crash mid-append must not swallow every write after it.

    The reviewer's path (claunch-ddewf.1 CHANGES REQUESTED): the torn line has
    no newline, so an append that follows it joins the torn text, and a replay
    that stopped at the tear would read the position from before it until
    compaction happened to rewrite the snapshot. The reload after a restart
    must read the value written after the tear."""
    mm, mesh, d, _ = _team(tmp_path)
    mesh.cursors["w1"] = 1
    mm._persist_cursors(mesh, changed={"members": ["w1"]})

    path = d / CURSOR_JOURNAL
    first = path.read_text(encoding="utf-8").rstrip("\n")
    path.write_text(first + '\n{"m": {"w1":', encoding="utf-8")

    # The daemon that died is replaced: this one replays, skips the torn line
    # and repairs the file before anything else appends.
    mm2 = MeshManager(_manager(), root=tmp_path / "mesh")
    mm2.load_all()
    mesh2 = mm2.get("team")
    assert mesh2.cursors["w1"] == 1
    mesh2.cursors["w1"] = 2
    mm2._persist_cursors(mesh2, changed={"members": ["w1"]})

    assert len(_journal_lines(d)) == 2   # the append starts a whole line
    assert _reload(tmp_path).cursors["w1"] == 2


def test_an_append_after_a_torn_tail_starts_a_new_line(tmp_path, home):
    """The same contract inside one process: whatever left the file ending
    mid-line, the next append does not join it."""
    mm, mesh, d, _ = _team(tmp_path)
    mesh.cursors["w1"] = 1
    mm._persist_cursors(mesh, changed={"members": ["w1"]})

    path = d / CURSOR_JOURNAL
    first = path.read_text(encoding="utf-8").rstrip("\n")
    with path.open("a", encoding="utf-8") as fh:
        fh.write('{"m": {"w1":')

    mesh.cursors["w1"] = 2
    mm._persist_cursors(mesh, changed={"members": ["w1"]})

    assert len(_journal_lines(d)) == 3   # the torn line, then two whole ones
    assert _reload(tmp_path).cursors["w1"] == 2


def test_a_death_between_append_and_snapshot_keeps_the_position(tmp_path, home):
    """The snapshot lags; the append does not. Nothing between them is lost."""
    mm, mesh, d, _ = _team(tmp_path)
    mesh.cursors["w1"] = 1
    mm._persist_cursors(mesh, changed={"members": ["w1"]})
    # The daemon dies here: the snapshot on disk still says what it said at
    # the last compaction, and only the journal carries this delivery.
    assert json.loads((d / "cursors.json").read_text())["members"].get("w1") != 2
    mesh.cursors["w1"] = 2
    mm._persist_cursors(mesh, changed={"members": ["w1"]})

    assert _reload(tmp_path).cursors["w1"] == 2


def test_compaction_folds_the_journal_and_cannot_roll_back(tmp_path, home):
    """At the line bound the snapshot absorbs the journal and the journal is
    emptied; a reload that lands between the two steps still reads the newer
    value, because the snapshot was written from memory that already held it."""
    mm, mesh, d, _ = _team(tmp_path)
    bound = mesh_mod.CURSOR_JOURNAL_COMPACT
    for i in range(bound):
        mesh.cursors["w1"] = i + 1
        mm._persist_cursors(mesh, changed={"members": ["w1"]})

    # The bound was reached on the last write: snapshot rewritten, journal
    # truncated.
    assert _journal_lines(d) == []
    assert json.loads((d / "cursors.json").read_text())["members"]["w1"] == bound

    # A reload during the window between the snapshot write and the truncation
    # replays the old lines onto the newer snapshot: same values, applied
    # twice -- never a step back.
    mesh.cursors["w1"] = bound + 1
    mm._persist_cursors(mesh, changed={"members": ["w1"]})
    (d / "cursors.json").write_text(
        json.dumps({"members": dict(mesh.cursors), "links": {}}), encoding="utf-8"
    )
    assert _reload(tmp_path).cursors["w1"] == bound + 1


def test_a_removed_key_stays_removed_across_a_reload(tmp_path, home):
    """``None`` in the journal is how a replay learns the key is gone."""
    mm, mesh, d, _ = _team(tmp_path)
    mesh.response_watches["k"] = {"id": "m1", "from": "lead", "to": "w1"}
    mm._persist_cursors(mesh, changed={"response_watches": ["k"]})
    del mesh.response_watches["k"]
    mm._persist_cursors(mesh, changed={"response_watches": ["k"]})

    assert _reload(tmp_path).response_watches == {}


def test_writes_from_several_threads_keep_every_line(tmp_path, home):
    """The write is safe off the event loop: the lock orders the appends, and
    no line is lost to another thread rewriting the file under it."""
    mm, mesh, d, _ = _team(tmp_path)
    count = 40
    started = threading.Barrier(count)

    def work(i: int) -> None:
        started.wait()
        mesh.cursors[f"w{i}"] = i
        mm._persist_cursors(mesh, changed={"members": [f"w{i}"]})

    threads = [threading.Thread(target=work, args=(i,)) for i in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(_journal_lines(d)) == count
    reloaded = _reload(tmp_path)
    assert {f"w{i}": i for i in range(count)}.items() <= reloaded.cursors.items()


def test_receipts_and_watches_travel_in_the_same_line(tmp_path, home):
    """A delivery's three tables go out as one line, so a restart reads them
    as one state rather than three that can disagree."""
    mm, mesh, d, _ = _team(tmp_path)
    mesh.receipts["m1|lead"] = "2026-12-01T00:00:00+00:00"
    mesh.response_watches["m2|lead"] = {
        "id": "m2", "from": "w1", "to": "lead", "delivered_at": "t", "notices": 0,
    }
    mm._persist_cursors(mesh, changed={
        "members": ["lead"],
        "receipts": ["m1|lead"],
        "response_watches": ["m2|lead"],
    })

    (line,) = _journal_lines(d)
    assert set(json.loads(line)) == {"m", "r", "w"}
    reloaded = _reload(tmp_path)
    assert reloaded.receipts["m1|lead"] == "2026-12-01T00:00:00+00:00"
    assert reloaded.response_watches["m2|lead"]["id"] == "m2"


def test_a_peer_sync_names_only_the_cursors_whose_member_left(tmp_path, home):
    """The sync carries the whole roster every time, but the cursor snapshot
    only changes when a member goes. Rewriting it per sync was a 439 KB write
    on the event loop (a 1.11 s stall at 14:23:15, claunch-noib2); the sync
    names the departed handles instead and leaves the snapshot alone."""
    mm, mesh, d, _ = _team(tmp_path)
    mesh.peers = ["pcA"]
    mesh.links["pcA"] = {"token_in": "tok"}
    mesh.cursors["w2"] = 3
    mm._persist_cursors(mesh)
    snapshot = (d / "cursors.json").read_text(encoding="utf-8")

    result = mm.peer_sync_accept(
        "team", "pcA", "tok", len(mesh.messages),
        messages=[],
        members=[{"handle": "lead"}, {"handle": "w1"}],   # w2 left
        policy=None, nudges=[],
    )

    assert "resync" not in result
    assert (d / "cursors.json").read_text(encoding="utf-8") == snapshot
    (line,) = _journal_lines(d)
    assert json.loads(line) == {"m": {"w2": None}}
    again = _reload(tmp_path)
    assert "w2" not in again.cursors
    assert again.cursors.get("lead") == mesh.cursors.get("lead")


def test_a_peer_sync_without_a_departure_writes_no_cursor_line(tmp_path, home):
    """A roster that names the same members moves nothing here: the snapshot
    is untouched and the journal gains no line."""
    mm, mesh, d, _ = _team(tmp_path)
    mesh.peers = ["pcA"]
    mesh.links["pcA"] = {"token_in": "tok"}
    snapshot = (d / "cursors.json").read_text(encoding="utf-8")

    mm.peer_sync_accept(
        "team", "pcA", "tok", len(mesh.messages),
        messages=[],
        members=[{"handle": h} for h in sorted(mesh.members)],
        policy=None, nudges=[],
    )

    assert (d / "cursors.json").read_text(encoding="utf-8") == snapshot
    assert _journal_lines(d) == []


def test_a_guest_sync_names_the_link_cursor_it_moved(tmp_path, home):
    """The authority's side of a sync moves one link cursor; it is a journal
    line, and a reload reads the position back from it."""
    mm, mesh, d, _ = _team(tmp_path)
    mesh.peers = ["pcA", ""]
    mesh.links["pcA"] = {"token_in": "tok", "token_out": "out"}
    snapshot = (d / "cursors.json").read_text(encoding="utf-8")
    # roster_seen behind the mesh's version: a sync to send, as in real life.
    status = {"roster_seen": -1, "roles_seen": mesh.roles_version}

    async def transport(machine, path, body):
        assert path == "/peer/mesh/sync"
        return {}

    async def run():
        mm.peer_transport = transport
        return await mm._sync_guest_once(mesh, "pcA", {"token_out": "out"},
                                         status, first=True)

    assert asyncio.run(run()) is True
    assert (d / "cursors.json").read_text(encoding="utf-8") == snapshot
    (line,) = _journal_lines(d)
    assert json.loads(line) == {"l": {"pcA": 0}}
    assert _reload(tmp_path).link_cursors["pcA"] == mesh.link_cursors["pcA"]


def test_the_snapshot_write_runs_off_the_loop(tmp_path, home, loop_io_guard):
    """A peer write-off rewrites the whole snapshot. On a busy disk that write
    is seconds of wait (claunch-0ephi.17: the 7.331 s stall sampled at
    ``_write_cursor_snapshot``'s ``write_text``), so the async door hands it to
    a worker and still returns only after the bytes are on disk."""
    mm, mesh, d, _ = _team(tmp_path)
    mesh.cursors["w1"] = 3

    async def off_the_loop():
        await mm._persist_cursors_offloop(mesh)

    with loop_io_guard():
        asyncio.run(off_the_loop())

    assert json.loads((d / "cursors.json").read_text(encoding="utf-8"))["members"] == mesh.cursors


def test_the_offloop_snapshot_is_built_on_the_loop(tmp_path, home, loop_io_guard, monkeypatch):
    """The worker writes text that was built before it started.

    A free-threaded daemon lets the worker's ``json.dumps`` walk ``mesh.cursors``
    while the loop grows it -- this venv's GIL build cannot show that, so the
    worker is made to mutate the live table here and the file must still carry
    the state at the call (claunch-0ephi.17 rework, review ask2-a3bb7309).
    """
    mm, mesh, d, _ = _team(tmp_path)
    mesh.cursors["w1"] = 3
    real = mm._write_cursor_text
    written = []

    def writer(mesh_, text):
        mesh_.cursors["late"] = 9     # the loop's next delivery, while the worker writes
        written.append(text)
        return real(mesh_, text)

    monkeypatch.setattr(mm, "_write_cursor_text", writer)

    async def off_the_loop():
        await mm._persist_cursors_offloop(mesh)

    with loop_io_guard():
        asyncio.run(off_the_loop())

    assert written, "the worker never ran"
    doc = json.loads((d / "cursors.json").read_text(encoding="utf-8"))
    assert doc["members"] == {"w1": 3}
    assert mesh.cursors["w1"] == 3 and mesh.cursors["late"] == 9


def test_a_line_appended_while_the_worker_writes_survives(tmp_path, home, loop_io_guard, monkeypatch):
    """The journal is truncated only when nothing was appended since the text
    was built: a later line is not in the snapshot, so resetting would lose
    the position it carries. The line left behind replays on top of the newer
    snapshot -- the same value, applied twice."""
    mm, mesh, d, _ = _team(tmp_path)
    mesh.cursors["w1"] = 3
    real = mm._write_cursor_text_locked

    def slow(mesh_, text, lines, stamp):
        mesh_.cursors["w2"] = 7
        mm._persist_cursors(mesh_, changed={"members": ["w2"]})
        return real(mesh_, text, lines, stamp)

    monkeypatch.setattr(mm, "_write_cursor_text_locked", slow)

    async def off_the_loop():
        await mm._persist_cursors_offloop(mesh)

    with loop_io_guard():
        asyncio.run(off_the_loop())

    (line,) = _journal_lines(d)
    assert json.loads(line) == {"m": {"w2": 7}}
    doc = json.loads((d / "cursors.json").read_text(encoding="utf-8"))
    assert doc["members"] == {"w1": 3}
    assert _reload(tmp_path).cursors["w2"] == 7


def test_a_full_write_that_lands_before_the_worker_is_not_overwritten(
    tmp_path, home, loop_io_guard, monkeypatch
):
    """The loop's full write, made while the worker waits for the lock, wins.

    The worker's text was built before that write serialized the newer table,
    so the worker's stamp is older and it writes nothing: otherwise the older
    text would move ``w2`` back out of ``cursors.json`` and the reset journal
    would leave a reload no line to read it from
    (claunch-0ephi.17 rework, review ask2-d52e5dcc).
    """
    mm, mesh, d, _ = _team(tmp_path)
    mesh.cursors["w1"] = 3
    real = mm._write_cursor_text_locked

    def slow(mesh_, text, lines, stamp):
        mesh_.cursors["w2"] = 7      # the loop's full write, while the worker waits
        mm._persist_cursors(mesh_)
        return real(mesh_, text, lines, stamp)

    monkeypatch.setattr(mm, "_write_cursor_text_locked", slow)

    async def off_the_loop():
        await mm._persist_cursors_offloop(mesh)

    with loop_io_guard():
        asyncio.run(off_the_loop())

    doc = json.loads((d / "cursors.json").read_text(encoding="utf-8"))
    assert doc["members"] == {"w1": 3, "w2": 7}
    assert _journal_lines(d) == []
    reloaded = _reload(tmp_path)
    assert reloaded.cursors["w1"] == 3 and reloaded.cursors["w2"] == 7


def test_the_worker_write_then_a_full_write_keeps_both(tmp_path, home):
    """The other order: the worker writes first and the full write follows.

    Nothing is skipped there -- the full write serializes the memory that
    already holds both -- and the reload reads them from the snapshot alone
    (the worker's reset left no line behind).
    """
    mm, mesh, d, _ = _team(tmp_path)
    mesh.cursors["w1"] = 3
    text, stamp = mm._cursor_snapshot_text(mesh)
    mm._write_cursor_text_locked(
        mesh, text, mesh._cursor_journal_lines, stamp,
    )
    mesh.cursors["w2"] = 7
    mm._persist_cursors(mesh)

    doc = json.loads((d / "cursors.json").read_text(encoding="utf-8"))
    assert doc["members"] == {"w1": 3, "w2": 7}
    assert _journal_lines(d) == []
    reloaded = _reload(tmp_path)
    assert reloaded.cursors["w1"] == 3 and reloaded.cursors["w2"] == 7


def _overlapping_jobs(mm, mesh, monkeypatch):
    """Two off-loop texts built before either worker runs.

    ``asyncio.to_thread`` is stubbed so both writes are queued, then the
    caller runs them in whichever order it wants to freeze.
    """
    jobs = []

    async def capture(fn, *args, **kwargs):
        jobs.append((fn, args))
        return None

    monkeypatch.setattr(mesh_mod.asyncio, "to_thread", capture)

    async def build():
        mesh.cursors["w1"] = 3
        await mm._persist_cursors_offloop(mesh)      # A: {"w1": 3}
        mesh.cursors["w2"] = 7
        await mm._persist_cursors_offloop(mesh)      # B: {"w1": 3, "w2": 7}

    asyncio.run(build())
    assert len(jobs) == 2
    return jobs


def test_overlapping_offloop_writes_leave_the_newer_text(tmp_path, home, monkeypatch):
    """A first, then B: the later text must still land.

    A text's stamp orders the texts themselves, so B (built after A) writes
    over A even when the lock is taken in build order. A "did anything land"
    check alone would skip B here and leave A's older table on disk
    (claunch-0ephi.17 rework, review ask2-c1b3304c).
    """
    mm, mesh, d, _ = _team(tmp_path)
    jobs = _overlapping_jobs(mm, mesh, monkeypatch)

    jobs[0][0](*jobs[0][1])                          # A
    jobs[1][0](*jobs[1][1])                          # B

    doc = json.loads((d / "cursors.json").read_text(encoding="utf-8"))
    assert doc["members"] == {"w1": 3, "w2": 7}
    assert _journal_lines(d) == []
    assert _reload(tmp_path).cursors == {"w1": 3, "w2": 7}


def test_overlapping_offloop_writes_survive_the_reverse_order(tmp_path, home, monkeypatch):
    """B first, then A: A is older and is skipped, B's newer text stays."""
    mm, mesh, d, _ = _team(tmp_path)
    jobs = _overlapping_jobs(mm, mesh, monkeypatch)

    jobs[1][0](*jobs[1][1])                          # B
    jobs[0][0](*jobs[0][1])                          # A skipped

    doc = json.loads((d / "cursors.json").read_text(encoding="utf-8"))
    assert doc["members"] == {"w1": 3, "w2": 7}
    assert _journal_lines(d) == []
    assert _reload(tmp_path).cursors == {"w1": 3, "w2": 7}


def test_a_disk_error_on_the_worker_is_logged_not_raised(
    tmp_path, home, loop_io_guard, monkeypatch, caplog
):
    """``_write_off_backlog`` clears its backlog and tells failed senders only
    when this returns, and a mesh whose disk is slow is exactly what this
    change targets -- so its worker path logs like ``_persist_cursors`` does
    instead of raising through ``to_thread`` (the OSError guard the rework
    dropped, restored: claunch-0ephi.17 rework, review ask2-d52e5dcc)."""
    mm, mesh, d, _ = _team(tmp_path)
    mesh.cursors["w1"] = 3
    snapshot = (d / "cursors.json").read_text(encoding="utf-8")
    landed = mesh._cursor_landed_stamp

    def boom(mesh_, text):
        raise OSError("disk full")

    monkeypatch.setattr(mm, "_write_cursor_text", boom)

    async def off_the_loop():
        await mm._persist_cursors_offloop(mesh)

    with loop_io_guard():
        with caplog.at_level(logging.WARNING):
            asyncio.run(off_the_loop())

    assert "cannot persist cursors" in caplog.text
    assert mesh._cursor_landed_stamp == landed      # a failed write did not land
    assert (d / "cursors.json").read_text(encoding="utf-8") == snapshot


def test_a_failed_full_write_does_not_advance_the_landed_stamp(
    tmp_path, home, monkeypatch, caplog
):
    """A full write that raises must leave the landed stamp where it was: if
    it moved, a worker carrying its own older text would skip, and the disk
    would keep the older snapshot with nothing newer coming."""
    mm, mesh, _d, _ = _team(tmp_path)
    landed = mesh._cursor_landed_stamp

    def boom(mesh_, text):
        raise OSError("disk full")

    monkeypatch.setattr(mm, "_write_cursor_text", boom)
    with caplog.at_level(logging.WARNING):
        mm._persist_cursors(mesh)

    assert "cannot persist cursors" in caplog.text
    assert mesh._cursor_landed_stamp == landed


def test_the_same_snapshot_on_the_loop_still_trips_the_guard(tmp_path, home, loop_io_guard):
    """Control: the write the test above moved is what the guard reports on
    the loop thread, so that green is the move and not a blind spot."""
    import _loop_io_guard

    mm, mesh, _d, _ = _team(tmp_path)

    async def on_the_loop():
        mm._persist_cursors(mesh)

    with loop_io_guard():
        with pytest.raises(_loop_io_guard.LoopIOError):
            asyncio.run(on_the_loop())


def test_a_worker_snapshot_write_does_not_hold_the_cursor_lock(
    tmp_path, home, monkeypatch
):
    """claunch-52egj: the loop must not wait on a worker's slow write.

    A peer write-off rewrites the whole snapshot on a worker. Before this,
    that worker held ``_cursor_lock`` across the whole ``write_text`` --
    seconds on a busy disk (claunch-0ephi.17) -- and a loop caller that
    appended a journal line sat behind it. The lock now covers the rename
    only, so this test gates the write and has the loop append while it is
    held open. The gate is a safety valve, not the assertion: what is
    asserted is that the lock is free and the line lands before it opens.
    """
    mm, mesh, d, _ = _team(tmp_path)
    mesh.cursors["w1"] = 3
    entered = threading.Event()
    gate = threading.Event()
    real = mm._write_cursor_text

    def slow(mesh_, text):
        entered.set()
        assert gate.wait(10), "the test never opened the gate"
        return real(mesh_, text)

    monkeypatch.setattr(mm, "_write_cursor_text", slow)

    async def run():
        task = asyncio.create_task(mm._persist_cursors_offloop(mesh))
        assert await asyncio.to_thread(entered.wait, 10), "the worker never ran"
        # The worker is inside the slow half; the lock must not be held.
        assert not mm._cursor_lock.locked()
        # A loop caller's append lands now, not once the gate opens.
        mesh.cursors["w2"] = 7
        mm._persist_cursors(mesh, changed={"members": ["w2"]})
        assert json.loads(_journal_lines(d)[-1]) == {"m": {"w2": 7}}
        gate.set()
        await task

    asyncio.run(run())

    doc = json.loads((d / "cursors.json").read_text(encoding="utf-8"))
    assert doc["members"] == {"w1": 3}
    # The line was not in the text, so the journal was kept, not reset.
    assert len(_journal_lines(d)) == 1
    assert _reload(tmp_path).cursors == {"w1": 3, "w2": 7}
    assert not list(d.glob("*.tmp")), "the write left a temp file behind"


def test_a_full_write_on_another_thread_does_not_hold_the_lock(
    tmp_path, home, monkeypatch
):
    """The same property for the synchronous full write (claunch-52egj).

    ``_persist_cursors(mesh)`` keeps its contract -- it returns once the bytes
    are on disk -- but the lock is taken only for the rename, so a caller
    waiting on it is not waiting for the write's duration.
    """
    mm, mesh, d, _ = _team(tmp_path)
    mesh.cursors["w1"] = 3
    entered = threading.Event()
    gate = threading.Event()
    real = mm._write_cursor_text

    def slow(mesh_, text):
        entered.set()
        assert gate.wait(10), "the test never opened the gate"
        return real(mesh_, text)

    monkeypatch.setattr(mm, "_write_cursor_text", slow)
    done = []

    def writer():
        mm._persist_cursors(mesh)
        done.append(True)

    thread = threading.Thread(target=writer)
    thread.start()
    assert entered.wait(10), "the writer never reached the slow half"
    assert not mm._cursor_lock.locked()
    gate.set()
    thread.join(10)
    assert done == [True]
    assert not list(d.glob("*.tmp"))
    assert json.loads((d / "cursors.json").read_text(encoding="utf-8"))["members"] == {
        "w1": 3
    }


def test_a_line_appended_while_the_full_write_text_is_built_survives(
    tmp_path, home, monkeypatch
):
    """claunch-52egj rework (review ask2-ec75fd78): count before the text.

    The full write takes the journal's line count to decide whether the
    landing may reset the journal. Reading it *after* building the text
    counts a line the text does not hold, so the reset drops that position.
    Here the append lands while the build is held open -- after the text
    was produced, before it is landed -- and the reload must still see it.
    """
    mm, mesh, d, _ = _team(tmp_path)
    mesh.cursors["w1"] = 3
    entered = threading.Event()
    gate = threading.Event()
    real = mm._cursor_snapshot_string

    def slow(mesh_):
        text = real(mesh_)
        entered.set()
        assert gate.wait(10), "the test never opened the gate"
        return text

    monkeypatch.setattr(mm, "_cursor_snapshot_string", slow)
    done = []

    def writer():
        mm._persist_cursors(mesh)
        done.append(True)

    thread = threading.Thread(target=writer)
    thread.start()
    assert entered.wait(10), "the writer never built its text"
    # The text predates this line, so the landing must keep the journal.
    mesh.cursors["w2"] = 7
    mm._persist_cursors(mesh, changed={"members": ["w2"]})
    assert json.loads(_journal_lines(d)[-1]) == {"m": {"w2": 7}}
    gate.set()
    thread.join(10)
    assert done == [True]
    assert len(_journal_lines(d)) == 1, "the landing reset a journal the text lacked"
    assert _reload(tmp_path).cursors == {"w1": 3, "w2": 7}
    assert not list(d.glob("*.tmp"))


def test_a_line_appended_while_the_offloop_text_is_built_survives(
    tmp_path, home, monkeypatch
):
    """The same ordering for the off-loop write's text (review ask2-ec75fd78).

    The text is built on the loop, which is what blocks here; the append
    comes from another thread, the way a synchronous caller's does. With
    the count read after the build, the landing resets the journal and the
    position is gone.
    """
    mm, mesh, d, _ = _team(tmp_path)
    mesh.cursors["w1"] = 3
    entered = threading.Event()
    gate = threading.Event()
    real = mm._cursor_snapshot_string

    def slow(mesh_):
        text = real(mesh_)
        entered.set()
        assert gate.wait(10), "the test never opened the gate"
        return text

    monkeypatch.setattr(mm, "_cursor_snapshot_string", slow)

    def append():
        assert entered.wait(10), "the loop never built its text"
        mesh.cursors["w2"] = 7
        mm._persist_cursors(mesh, changed={"members": ["w2"]})
        gate.set()

    async def run():
        task = asyncio.create_task(mm._persist_cursors_offloop(mesh))
        thread = threading.Thread(target=append)
        thread.start()
        await task
        thread.join(10)

    asyncio.run(run())

    assert len(_journal_lines(d)) == 1, "the landing reset a journal the text lacked"
    assert _reload(tmp_path).cursors == {"w1": 3, "w2": 7}
    assert not list(d.glob("*.tmp"))
