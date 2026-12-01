"""The session index behind ``agent_timers.session_names()`` (claunch-1hpmj.1).

The clock used to find its ledgers by walking ``<sessions root>/*/timers.json``
-- one directory lookup per session on the machine, ~9.7k of them, 88% of a
boot stall. It now reads an index the daemon maintains where a ledger is
created or deleted. These pin what the index has to keep meaning:

  * the same set of names the walk produced, and nothing else;
  * no walk at all when the index is there (counted calls, not seconds);
  * exactly one walk that rebuilds it when it is missing, unreadable, or was
    left ``dirty`` by a process that died mid-write;
  * a name whose ledger is gone dropped, a ledger that appears added where it
    is created, and an index never built short from a single session.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_launcher.daemon import agent_timers as at


@pytest.fixture()
def scanned(monkeypatch):
    """Count the directory walks the clock does -- the index's whole point."""
    calls = []
    real = Path.glob

    def spy(self, pattern, **kw):
        # Python 3.14's rglob calls glob(..., case_sensitive=..., recurse_symlinks=...);
        # conftest teardown runs one while this spy is installed.
        calls.append(pattern)
        return real(self, pattern, **kw)

    monkeypatch.setattr(Path, "glob", spy)
    return calls


def _walk() -> list:
    """The read this index replaces, written out so the two can be compared."""
    root = at.paths.sessions_root()
    return sorted(p.parent.name for p in root.glob(f"*/{at.FILENAME}"))


def _forget_memo():
    """A new process: nothing remembered about the index file."""
    at._INDEX_MEMO.update(key=None, doc=None)


def _raw_index() -> dict:
    return json.loads(at._index_file().read_text(encoding="utf-8"))


def test_the_index_answers_with_the_set_the_walk_produced(home, scanned):
    at.add("alpha", every=60, times=1, message="go")
    at.add("beta", every=60, times=1, message="go")
    at.add("gamma", every=60, times=1, message="go")
    at.remove_session("beta")

    expected = _walk()                  # what the old read answers
    at._index_file().unlink(missing_ok=True)   # first boot: nothing stored yet
    _forget_memo()
    scanned.clear()
    assert at.session_names() == expected == ["alpha", "gamma"]
    assert len(scanned) == 1, "a first boot has to look at the disk once"


def test_a_later_boot_reads_the_index_and_does_not_walk(home, scanned):
    at.add("alpha", every=60, times=1, message="go")
    at.session_names()                 # builds the index
    scanned.clear()
    _forget_memo()                     # next daemon

    assert at.session_names() == ["alpha"]
    assert scanned == [], f"the boot walked the sessions root: {scanned}"


def test_create_and_remove_land_in_the_same_call(home, scanned):
    at.session_names()                 # index exists now
    scanned.clear()

    at.add("s1", every=60, times=1, message="go")
    assert "s1" in at.session_names()
    at.remove_session("s1")
    assert "s1" not in at.session_names()
    assert scanned == [], "maintaining the index must not fall back to a walk"


def test_a_missing_index_walks_once_then_stores_the_answer(home, scanned):
    # A ledger written by something that is not this process: no index update.
    for name in ("one", "two"):
        path = at.ledger_file(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"timers": [{"message": "x"}]}), encoding="utf-8")

    assert at.session_names() == ["one", "two"]
    assert at._index_file().exists()
    first = len(scanned)
    assert first == 1, f"expected one walk, saw {first}"

    assert at.session_names() == ["one", "two"]
    assert len(scanned) == first, "the second read walked again"


def test_an_unreadable_index_is_rebuilt_once(home, scanned):
    at.add("s1", every=60, times=1, message="go")
    at.session_names()
    expected = _walk()
    at._index_file().write_text("{not json", encoding="utf-8")
    _forget_memo()
    scanned.clear()

    assert at.session_names() == expected == ["s1"]
    assert len(scanned) == 1, "a corrupt index is one walk, not a permanent one"
    assert _raw_index()["dirty"] is False

    assert at.session_names() == ["s1"]
    assert len(scanned) == 1, "the rebuilt index is trusted after the repair"


def test_a_dirty_index_is_rebuilt_once(home, scanned):
    """The process died between the ledger write and the index write."""
    for name in ("s1", "s2"):
        path = at.ledger_file(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"timers": [{"message": "x"}]}), encoding="utf-8")
    at._index_file().parent.mkdir(parents=True, exist_ok=True)
    at._index_file().write_text(
        json.dumps({"sessions": [], "dirty": True}), encoding="utf-8")
    _forget_memo()
    scanned.clear()

    assert at.session_names() == ["s1", "s2"], "a dirty index is not trusted"
    assert len(scanned) == 1
    assert _raw_index() == {"sessions": ["s1", "s2"], "dirty": False}

    assert at.session_names() == ["s1", "s2"]
    assert len(scanned) == 1


def test_a_name_whose_ledger_is_gone_is_dropped_and_the_index_rewritten(home, scanned):
    at.add("s1", every=60, times=1, message="go")
    at.session_names()
    doc = _raw_index()
    at._index_file().write_text(
        json.dumps({"sessions": doc["sessions"] + ["ghost"], "dirty": False}),
        encoding="utf-8")
    _forget_memo()
    scanned.clear()

    assert at.session_names() == ["s1"], "a dead name must not stay in the answer"
    assert _raw_index()["sessions"] == ["s1"] or "ghost" not in _raw_index()["sessions"]
    assert scanned == [], "dropping a dead name needs a stat, not a walk"


def test_an_index_is_never_built_short_from_one_session(home, scanned):
    """A ledger that exists while no index does must not produce a one-name
    index: that answer would hide every other session's timers."""
    path = at.ledger_file("other")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"timers": [{"message": "x"}]}), encoding="utf-8")

    at.add("fresh", every=60, times=1, message="go")   # no index yet
    assert at.session_names() == ["fresh", "other"]


def test_saving_rows_keeps_the_index_in_step(home, scanned):
    """The scan rewrites ledgers every pass; membership changes only when a
    ledger empties."""
    at.add("s1", every=60, times=1, message="go")
    at.session_names()                 # builds the index
    scanned.clear()
    at._save("s1", [])
    assert "s1" not in at.session_names(), "an emptied ledger leaves the index"
    assert scanned == []
