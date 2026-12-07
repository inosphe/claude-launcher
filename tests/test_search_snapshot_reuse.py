"""A corpus pass reads and snapshots only the sessions that moved since the
previous pass (claunch-lrt95.23.1).

Every pass read every registered session's observer row, reports and session
events on the event loop and built a snapshot of each: 44 ms of loop time a
pass over 11,700 sessions when nothing had changed. A session whose session
object, definition, creation stamp, root and writer stamps are the ones of the
previous pass now hands the build last pass's snapshot.

These tests drive the real writers (``Observer``, ``Reports``, ``Events``) and
count the snapshots a pass builds; each also checks that the documents the pass
answers carry the change, so a stale snapshot cannot pass for a reused one.
"""

import asyncio
from types import SimpleNamespace

import pytest

from claude_launcher.daemon import observer, search_anything, search_records, session_events


def _session(i, cwd):
    return SimpleNamespace(sdef=SimpleNamespace(name=f"s{i}", cwd=cwd, task=f"task {i}", issue=None,
                                                identity="", note=""),
                           created_at=f"2026-12-07T00:00:0{i}+00:00", exited=False)


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(observer.paths, "daemon_dir", lambda: tmp_path / "daemon")
    monkeypatch.setattr(search_records, "remember", lambda *a, **k: None)
    monkeypatch.setattr(observer, "_index", lambda *a, **k: None)
    monkeypatch.setattr(observer, "_capture", lambda *a, **k: None)
    cwd = str(tmp_path / "w")
    sessions = [_session(i, cwd) for i in range(4)]
    events = session_events.Events(tmp_path / "daemon")
    manager = SimpleNamespace(list=lambda: list(sessions), events=events)
    obs = observer.Observer(manager, SimpleNamespace(meshes_for_session=lambda _: []))
    for s in sessions:
        _summarise(obs, s.sdef.name, "first summary of " + s.sdef.name)
        obs.reports.publish(s.sdef.name, {"text": "report " + s.sdef.name, "state": "done"})
        events.record(s, "pause", "paused " + s.sdef.name)
    roots = {}

    async def resolve(cwd, verdicts=None):
        return roots.get(cwd)

    class Board:
        async def issues(self, root):
            return []

    service = SimpleNamespace(manager=manager, board=Board(), known_roots=lambda: [],
                              resolve_root=resolve, config=lambda: {})
    built = []
    real = search_anything._Snap

    class Counted(real):
        __slots__ = ()

        def __init__(self, name, *a, **k):
            built.append(name)
            super().__init__(name, *a, **k)

    monkeypatch.setattr(search_anything, "_Snap", Counted)
    return SimpleNamespace(corpus=search_anything.Corpus(service, obs), obs=obs, events=events,
                           sessions=sessions, built=built, roots=roots)


def _summarise(obs, name, text):
    obs.data["sessions"].setdefault(name, {"events": []})["summary"] = text
    obs.save(name)


def _pass(world):
    world.built.clear()
    return asyncio.run(world.corpus.docs())


def _session_text(docs, name):
    return [d.meta["excerpt"] for d in docs if d.id.startswith(f"session:{name}:")]


def _record_texts(docs, name):
    return {d.meta["excerpt"] for d in docs if d.meta.get("kind") != "session"
            and any(s.get("name") == name for s in d.meta.get("sessions") or [])}


def test_a_warm_pass_builds_no_snapshot_and_reads_no_session(world, monkeypatch):
    _pass(world)
    assert sorted(world.built) == ["s0", "s1", "s2", "s3"]
    reads = []
    for owner, attr in ((world.obs, "load_session"), (world.obs.reports, "rows"),
                        (world.events, "rows")):
        real = getattr(owner, attr)
        monkeypatch.setattr(owner, attr,
                            lambda *a, _real=real, _attr=attr, **k: reads.append(_attr) or _real(*a, **k))
    docs = _pass(world)
    assert world.built == []
    assert reads == []
    assert _session_text(docs, "s2") == ["s2\nfirst summary of s2"]


def test_a_moved_stamp_rebuilds_only_that_session(world):
    _pass(world)
    _summarise(world.obs, "s1", "second summary of s1")
    docs = _pass(world)
    assert world.built == ["s1"]
    assert _session_text(docs, "s1") == ["s1\nsecond summary of s1"]
    assert _session_text(docs, "s0") == ["s0\nfirst summary of s0"]

    world.obs.reports.publish("s2", {"text": "late report of s2", "state": "done"})
    docs = _pass(world)
    assert world.built == ["s2"]
    assert any("late report of s2" in t for t in _record_texts(docs, "s2"))

    world.events.record(world.sessions[3], "resume", "resumed s3")
    docs = _pass(world)
    assert world.built == ["s3"]
    assert any("resumed s3" in t for t in _record_texts(docs, "s3"))


def test_a_replaced_definition_rebuilds_only_that_session(world):
    _pass(world)
    s0 = world.sessions[0]
    s0.sdef = SimpleNamespace(**{**vars(s0.sdef), "note": "why s0 exists"})
    docs = _pass(world)
    assert world.built == ["s0"]
    assert _session_text(docs, "s0") == ["s0\nwhy s0 exists\nfirst summary of s0"]


def test_a_moved_root_or_creation_stamp_rebuilds_that_session(world, tmp_path):
    _pass(world)
    s1, s2 = world.sessions[1], world.sessions[2]
    s1.sdef = SimpleNamespace(**{**vars(s1.sdef), "cwd": str(tmp_path / "other")})
    world.roots[str(tmp_path / "other")] = tmp_path / "board"
    _pass(world)
    assert world.built == ["s1"]
    s2.created_at = "2026-12-07T09:00:00+00:00"
    _pass(world)
    assert world.built == ["s2"]


def test_membership_changes_rebuild_only_the_added_session(world, tmp_path):
    _pass(world)
    added = _session(7, str(tmp_path / "w"))
    world.sessions.append(added)
    _summarise(world.obs, "s7", "summary of the newcomer")
    docs = _pass(world)
    assert world.built == ["s7"]
    assert _session_text(docs, "s7") == ["s7\nsummary of the newcomer"]

    del world.sessions[1]
    docs = _pass(world)
    assert world.built == []
    assert _session_text(docs, "s1") == []
    assert sorted(n for n in ("s0", "s2", "s3", "s7") if _session_text(docs, n)) == ["s0", "s2", "s3", "s7"]

    # The pass after a membership change reads only what moves again.
    _summarise(world.obs, "s3", "s3 moved after the removal")
    docs = _pass(world)
    assert world.built == ["s3"]
    assert _session_text(docs, "s3") == ["s3\ns3 moved after the removal"]


def test_a_stamp_log_that_no_longer_reaches_back_looks_at_every_session(world, monkeypatch):
    _pass(world)
    monkeypatch.setattr(search_records, "_mark_log",
                        search_records.collections.deque(maxlen=2))
    for i in range(3):
        _summarise(world.obs, "s0", f"s0 rewrite {i}")
    _summarise(world.obs, "s2", "s2 moved out of the log's reach")
    for i in range(3):
        _summarise(world.obs, "s0", f"s0 again {i}")
    docs = _pass(world)
    assert sorted(world.built) == ["s0", "s2"]
    assert _session_text(docs, "s2") == ["s2\ns2 moved out of the log's reach"]


def test_marked_since_names_only_the_stamps_after_the_cursor(monkeypatch):
    monkeypatch.setattr(search_records, "_mark_log", search_records.collections.deque(maxlen=4))
    first = search_records.next_mark("a")
    search_records.next_mark("b")
    search_records.next_mark("c")
    names, last = search_records.marked_since(first)
    assert names == {"b", "c"}
    assert search_records.marked_since(last) == (set(), last)
    for name in "defg":
        search_records.next_mark(name)
    assert search_records.marked_since(first)[0] is None
