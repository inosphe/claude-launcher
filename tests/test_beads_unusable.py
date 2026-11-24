"""Decision 2 -- a board whose migration failed is "unusable, with the reason".

The user's answer: the daemon starts; the failed board is marked unusable
and names why; every other board works. A marked board refuses reads too,
so nothing answers from a half-migrated database, and the refusal carries
the reason -- an empty board with no reason would read as "this board has
no issues", the 0-vs-could-not-read shape claunch-nw6b1 fixes.

MECHANISM ONLY in this round: nothing calls ``mark_unusable`` yet. The
migration runner (phase P3) sets it on failure, and that is P3's done test.
"""
from __future__ import annotations

import asyncio

import pytest

from claude_launcher import cli_beads
from claude_launcher.daemon import beads as beads_mod
from test_beads_daemon import FakeBr, _board, repo  # noqa: F401

WHY = "bd import exited 1: dolt server on 3307 refused the connection"


@pytest.fixture
def other(tmp_path):
    root = tmp_path / "other"
    (root / ".beads").mkdir(parents=True)
    (root / ".beads" / "beads.db").write_bytes(b"")
    return root


def _two_boards(repo, other):
    br = FakeBr()
    br.add(id="t-a", title="on the marked board")
    roots = {str(repo): repo, str(other): other}
    board = beads_mod.Board(br, root_for=lambda cwd: roots.get(str(cwd)))
    return br, board


def test_a_marked_board_refuses_reads_with_the_reason(repo, other):
    br, board = _two_boards(repo, other)
    board.mark_unusable(repo, WHY)

    with pytest.raises(beads_mod.BeadsUnavailable) as exc:
        asyncio.run(board.issues(repo))
    assert WHY in str(exc.value)
    assert "unusable" in str(exc.value)
    assert not [c for c in br.calls if "list" in c], "no read reached the database"


def test_a_marked_board_refuses_writes_with_the_reason(repo, other):
    br, board = _two_boards(repo, other)
    board.mark_unusable(repo, WHY)

    with pytest.raises(beads_mod.BeadsUnavailable) as exc:
        asyncio.run(board.br(repo, ["update", "t-a", "--status", "in_progress"]))
    assert WHY in str(exc.value)
    assert not [c for c in br.calls if "update" in c]


def test_the_listing_cached_before_the_mark_is_not_served_after_it(repo, other):
    br, board = _two_boards(repo, other)
    assert [r["id"] for r in asyncio.run(board.issues(repo))] == ["t-a"]
    board.mark_unusable(repo, WHY)
    with pytest.raises(beads_mod.BeadsUnavailable):
        asyncio.run(board.issues(repo))


def test_the_other_board_still_answers(repo, other):
    br, board = _two_boards(repo, other)
    board.mark_unusable(repo, WHY)
    asyncio.run(board.issues(other))   # no raise
    assert board.unusable_reason(other) is None


def test_the_fleet_view_carries_the_reason_not_an_empty_board(repo, other):
    """The response the Beads page draws: the marked board's entry has an
    ``error`` and a ``reason`` naming the failure, and no rows -- so it
    cannot be read as a board with nothing on it. The other board lists."""
    br, board = _two_boards(repo, other)
    board.mark_unusable(repo, WHY)

    view = asyncio.run(board.fleet_view([], extra_roots=[str(repo), str(other)]))
    by_root = {b["root"]: b for b in view["boards"]}
    marked = by_root[str(repo)]
    assert marked["issues"] == []
    assert marked["error"] and WHY in marked["error"]
    assert marked.get("reason") and WHY in marked["reason"]
    assert by_root[str(other)]["error"] is None


def test_a_marked_board_does_not_take_the_bulk_read(repo, other):
    """The bulk reads go around ``br()``; the mark closes that door too."""
    _, board = _two_boards(repo, other)
    board._bd_serve_for = lambda name: "http://127.0.0.1:9"
    assert board._local_bulk_read(repo, "dependencies") is not None
    board.mark_unusable(repo, WHY)
    assert board._local_bulk_read(repo, "dependencies") is None


def test_clearing_the_mark_restores_the_board(repo, other):
    br, board = _two_boards(repo, other)
    board.mark_unusable(repo, WHY)
    board.clear_unusable(repo)
    assert [r["id"] for r in asyncio.run(board.issues(repo))] == ["t-a"]


def test_unusable_is_a_beads_error_so_every_existing_catch_sees_it():
    assert issubclass(beads_mod.BeadsUnavailable, cli_beads.BeadsError)


def test_two_unregistered_boards_share_a_name_but_not_a_database(repo, tmp_path):
    """Why the mark is keyed by the database file. If a later edit keys it
    by name again, the two tests above and this one go red together.

    Two checkouts nobody registered are named after their directories, so
    two with the same basename share a name. (The retired ``claunch-default``
    pin was the other way two roots shared one, claunch-58gv7.)"""
    from claude_launcher import beads_db
    twin = tmp_path / "elsewhere" / repo.name
    twin.mkdir(parents=True)
    a, b = beads_db.ref_for_root(repo), beads_db.ref_for_root(twin)
    assert a.name == b.name == repo.name
    assert a.db != b.db


def test_marking_one_unregistered_board_leaves_the_other_usable(repo, other):
    br, board = _two_boards(repo, other)
    board.mark_unusable(repo, WHY)
    assert board.unusable_reason(repo)
    assert board.unusable_reason(other) is None
    board.mark_unusable(other, "second")
    board.clear_unusable(repo)
    assert board.unusable_reason(repo) is None
    assert "second" in board.unusable_reason(other)
