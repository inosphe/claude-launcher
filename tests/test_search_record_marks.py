"""The corpus pass writes a session's records only when one of its record
writers moved them (claunch-lrt95.8.2).

Each pass handed every registered session's observer rows, reports, session
events and opening task to ``search_records.remember_many``, which serialised
every one to JSON for SQLite to find the payload unchanged: 143,417 records and
2.5 s per pass in a replay of the live archive, 68% of it ``json.dumps``. The
three writers now stamp a session when they load or save its list, and the pass
skips a session whose stamps are the ones it last wrote under.

These tests drive the real writers (``Observer``, ``Reports``, ``Events``):
a warm pass hands nothing to ``remember_many``, and after every kind of change
the archive equals what a full rewrite into an empty archive holds.
"""

import asyncio
from types import SimpleNamespace

import pytest

from claude_launcher.daemon import observer, search_anything, search_records, session_events


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Three sessions under a real observer, with the writers' own index
    mirrors switched off, so the archive holds only what corpus passes wrote."""
    monkeypatch.setattr(observer.paths, "daemon_dir", lambda: tmp_path / "daemon")
    monkeypatch.setattr(search_records, "remember", lambda *a, **k: None)
    monkeypatch.setattr(observer, "_index", lambda *a, **k: None)
    sessions = [SimpleNamespace(sdef=SimpleNamespace(name=f"s{i}", cwd=str(tmp_path / "w"),
                                                     task=f"task {i}", issue=None,
                                                     identity="", note=""),
                                created_at=f"2026-12-07T00:00:0{i}+00:00", exited=False)
                for i in range(3)]
    events = session_events.Events(tmp_path / "daemon")
    manager = SimpleNamespace(list=lambda: list(sessions), events=events)
    obs = observer.Observer(manager, SimpleNamespace(meshes_for_session=lambda _: []))
    for s in sessions:
        obs.data["sessions"][s.sdef.name] = {"events": [
            {"id": "o1", "kind": "observer", "text": "observed " + s.sdef.name, "at": "1"}]}
        obs.save(s.sdef.name)
        obs.reports.publish(s.sdef.name, {"text": "report " + s.sdef.name, "state": "done"})
        events.record(s, "pause", "paused " + s.sdef.name)

    async def resolve(cwd, verdicts=None):
        return None

    service = SimpleNamespace(manager=manager, board=None, known_roots=lambda: [],
                              resolve_root=resolve, config=lambda: {})
    corpus = search_anything.Corpus(service, obs)
    return SimpleNamespace(corpus=corpus, obs=obs, events=events, sessions=sessions,
                           service=service, tmp=tmp_path)


def _pass(corpus):
    asyncio.run(corpus.docs())


def _spy(monkeypatch):
    written = []
    real = search_records.remember_many

    def spy(batch, **kw):
        written.extend(name for name, _ in batch)
        return real(batch, **kw)

    monkeypatch.setattr(search_records, "remember_many", spy)
    return written


def test_a_warm_pass_writes_no_unchanged_session(world, monkeypatch):
    _pass(world.corpus)
    written = _spy(monkeypatch)
    _pass(world.corpus)
    assert written == []


def test_a_pass_writes_only_the_session_that_moved(world, monkeypatch):
    _pass(world.corpus)
    written = _spy(monkeypatch)
    world.obs.reports.publish("s1", {"text": "another report", "state": "done"})
    _pass(world.corpus)
    assert sorted(set(written)) == ["s1"]


def _archive():
    return sorted(search_records.raw_rows())


def _full_rewrite_from(world, monkeypatch, where):
    """Copy the archive as it stands, then return a callable giving what a
    fresh corpus (no stamps kept) writes over that copy: the full rewrite the
    skipping pass must equal. The archive keeps rows (it never deletes), so
    the rewrite starts from the same archive, not an empty one."""
    import shutil
    src = world.tmp / "daemon" / "search-records.sqlite3"
    dst_dir = world.tmp / where
    dst_dir.mkdir()
    if src.exists():
        shutil.copy(src, dst_dir / src.name)

    def run():
        with monkeypatch.context() as m:
            m.setattr(search_records.paths, "daemon_dir", lambda: dst_dir)
            _pass(search_anything.Corpus(world.service, world.corpus.observer))
            return _archive()
    return run


def test_after_each_change_the_archive_equals_a_full_rewrite(world, monkeypatch):
    s0, s1, s2 = world.sessions

    def edit_observer_row():
        row = world.obs.load_session("s0")
        row["events"].append({"id": "o2", "kind": "observer", "text": "observed again", "at": "4"})
        world.obs.save("s0")

    def edit_observer_in_place():
        world.obs.load_session("s2")["events"][0]["text"] = "observed, corrected"
        world.obs.save("s2")

    def publish_report():
        world.obs.reports.publish("s1", {"text": "second report", "state": "done"})

    def record_event():
        world.events.record(s2, "resume", "resumed s2")

    def change_task():
        # SessionDef is frozen: an edit replaces the object.
        s0.sdef = SimpleNamespace(**{**vars(s0.sdef), "task": "task 0, restated"})

    def recreate_session():
        s1.created_at = "2026-12-07T01:00:00+00:00"

    steps = [("unchanged", lambda: None), ("observer row", edit_observer_row),
             ("observer in place", edit_observer_in_place), ("report", publish_report),
             ("session event", record_event), ("task", change_task),
             ("recreated", recreate_session)]
    for i, (why, change) in enumerate(steps):
        full = _full_rewrite_from(world, monkeypatch, f"fresh{i}")
        change()
        _pass(world.corpus)
        assert _archive() == full(), why


def test_a_failed_pass_keeps_the_old_stamps(world, monkeypatch):
    """The stamps are kept only once the records are written: a pass that
    raised leaves the next one to write the sessions it could not."""
    _pass(world.corpus)
    world.obs.reports.publish("s1", {"text": "lost?", "state": "done"})

    def boom(batch, **kw):
        raise RuntimeError("locked")

    with monkeypatch.context() as m:
        m.setattr(search_records, "remember_many", boom)
        with pytest.raises(RuntimeError):
            _pass(world.corpus)
    written = _spy(monkeypatch)
    _pass(world.corpus)
    assert sorted(set(written)) == ["s1"]


def test_a_writer_without_stamps_is_written_every_pass(world, monkeypatch):
    """An observer (a stub, an older object) that keeps no stamps gets the
    old behaviour: every session, every pass."""
    del world.obs.marks
    _pass(world.corpus)
    written = _spy(monkeypatch)
    _pass(world.corpus)
    assert sorted(set(written)) == ["s0", "s1", "s2"]


def test_each_writer_moves_its_stamp_on_load_and_save(world):
    obs, events, s0 = world.obs, world.events, world.sessions[0]
    before = (obs.marks["s0"], obs.reports.marks["s0"], events.mark(s0))
    assert None not in before
    assert (obs.marks["s0"], obs.reports.marks["s0"], events.mark(s0)) == before
    obs.save("s0")
    assert obs.marks["s0"] > before[0]
    obs.reports.save("s0")
    assert obs.reports.marks["s0"] > before[1]
    events.record(s0, "kill", "killed")
    assert events.mark(s0) > before[2]
    # A fresh reader stamps what it reads in.
    fresh = session_events.Events(world.tmp / "daemon")
    assert fresh.mark(s0) is None
    fresh.rows(s0)
    assert fresh.mark(s0) is not None


def test_without_session_events_a_new_creation_rewrites_its_task(world, monkeypatch):
    """The opening task is archived under the session's creation time; with
    no session-event stamp to move, the creation time in the key does."""
    del world.obs.session_events
    _pass(world.corpus)
    written = _spy(monkeypatch)
    world.sessions[1].created_at = "2026-12-07T01:00:00+00:00"
    _pass(world.corpus)
    assert sorted(set(written)) == ["s1"]
