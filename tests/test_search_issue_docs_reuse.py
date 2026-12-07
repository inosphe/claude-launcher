"""A corpus pass over a board whose listing did not move reads none of its
rows (claunch-lrt95.23.1.1).

``beads.Board.issues`` hands back the very listing object of its last read
while nothing was written to the board. A pass still compared every row's
stamps against the previous pass's records and every record's stamps against
its documents: 9-10 ms of the event loop a pass over the live board's 4,720
issues, growing with the board, for the answer the previous pass already had.

The rows and records here count their reads, so "reused" means no row was
looked at, and every pass's documents are compared with what a fresh corpus
builds from the same board.
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_launcher.daemon import search_anything, search_records

ROOT = Path("/repo")


class Row(dict):
    """A board row that counts the reads made of it."""

    reads = 0

    def get(self, *a):
        Row.reads += 1
        return super().get(*a)

    def __getitem__(self, key):
        Row.reads += 1
        return super().__getitem__(key)


def _issue(i, updated="2026-12-07T00:00:00Z", comments=2):
    return {"id": f"x-{i}", "title": f"issue {i}", "description": f"body {i}",
            "updated_at": updated, "comment_count": comments, "labels": ["a"],
            "assignee": None, "created_by": "someone",
            "comments": [{"id": f"{i}-{c}", "text": f"comment {c} of {i}",
                          "created_at": updated} for c in range(comments)]}


class Board:
    """A board whose listing is one object until :meth:`write` replaces it,
    the way :meth:`beads.Board.issues` answers its cache."""

    def __init__(self, n):
        self.records = {f"x-{i}": _issue(i) for i in range(n)}
        self.shows = []
        self.missing = set()
        self.write()

    def write(self, **changed):
        for iid, updated in changed.items():
            self.records[iid] = _issue(int(iid.split("-")[1]), updated=updated)
        self.listing = [Row({k: r[k] for k in ("id", "title", "updated_at", "comment_count",
                                               "assignee", "created_by")})
                        for r in self.records.values()]

    async def issues(self, root):
        return self.listing

    async def br(self, root, args):
        ids = [a for a in args[1:] if not a.startswith("--")]
        self.shows.extend(ids)
        return [Row(self.records[i]) for i in ids if i not in self.missing]

    def transport_for(self, root):
        return "local"


class NoRecords:
    def refresh(self):
        return []


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(search_records, "import_current_once", lambda: None)
    monkeypatch.setattr(search_records, "remember_many", lambda *a, **k: None)
    monkeypatch.setattr(search_anything, "_RecordDocs", NoRecords)
    board = Board(30)
    config = {}

    async def resolve(cwd, verdicts=None):
        return ROOT

    service = SimpleNamespace(manager=None, board=board, known_roots=lambda: [ROOT],
                              resolve_root=resolve, config=lambda: config)
    return SimpleNamespace(board=board, config=config, service=service,
                           corpus=search_anything.Corpus(service, SimpleNamespace()))


def _pass(corpus):
    return asyncio.run(corpus.docs())


def _key(docs):
    return [(d.id, d.hash, tuple(d.chunks), sorted(d.meta.items(), key=str)) for d in docs]


def _fresh(world):
    return _key(_pass(search_anything.Corpus(world.service, SimpleNamespace())))


def test_a_pass_over_an_unmoved_listing_reads_none_of_its_rows(world):
    first = _key(_pass(world.corpus))
    world.board.shows.clear()
    Row.reads = 0
    again = _key(_pass(world.corpus))
    assert Row.reads == 0
    assert world.board.shows == []
    assert again == first == _fresh(world)


def test_a_written_issue_is_read_again_and_only_its_documents_change(world):
    before = {k[0]: k for k in _key(_pass(world.corpus))}
    world.board.write(**{"x-7": "2026-12-08T00:00:00Z"})
    world.board.shows.clear()
    after = _key(_pass(world.corpus))
    assert world.board.shows == ["x-7"]
    assert after == _fresh(world)
    moved = {k[0] for k in after if before.get(k[0]) != k}
    assert moved and all(i.split(":")[2] == "x-7" for i in moved)


def test_a_row_the_reads_missed_is_asked_for_again_on_the_same_listing(world):
    world.board.missing = {"x-3"}
    first = _key(_pass(world.corpus))
    assert not any(k[0].split(":")[2] == "x-3" for k in first)
    world.board.missing = set()
    world.board.shows.clear()
    again = _key(_pass(world.corpus))
    assert world.board.shows == ["x-3"]
    assert again == _fresh(world)


def test_turning_comments_off_rereads_the_same_listing(world):
    _pass(world.corpus)
    world.config["index_comments"] = False
    world.board.shows.clear()
    _pass(world.corpus)
    assert sorted(world.board.shows) == sorted(world.board.records)


def test_a_new_owner_rebuilds_the_issue_it_owns_on_an_unmoved_board():
    """The owners come from the sessions, not the board: a session that
    takes an issue moves that issue's documents though the listing held."""
    full = [_issue(i) for i in range(5)]

    def snap(name, issue):
        return search_anything._Snap(name, ROOT, issue, None, None, "", "", "", "", None,
                                     write=False)

    docs = search_anything._IssueDocs()
    docs.begin()
    first = docs.board("k", ROOT, full, [snap("s1", None)])
    docs.end()
    docs.begin()
    again = docs.board("k", ROOT, full, [snap("s1", "x-2")])
    docs.end()
    owned = [d for d in again if d.meta["issue"] == "x-2"]
    assert owned and all(d.meta["sessions"] == [{"name": "s1", "via": ["link"]}] for d in owned)
    assert [d for d in again if d.meta["issue"] != "x-2"] == \
        [d for d in first if d.meta["issue"] != "x-2"]
