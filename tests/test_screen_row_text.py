"""Reading one row of the grid costs the cells that exist (claunch-8xdbt).

The idle sampler reads every session's grid every ``SAMPLE_INTERVAL`` (0.4s)
and the fault scanner reads the bottom rows once a second, both on the event
loop thread. Every row read used to walk all ``columns`` of the row through
pyte's ``StaticDefaultDict``, whose missing-key answer is a Python
``__missing__`` call: 303 of them for a 303-wide row whether the row holds a
line of text, one word, or nothing at all.

A row only stores the cells the program wrote, so the same string comes out
of laying those cells over the row's default character. These pin the two
things that has to keep meaning:
  * the text is exactly what the column-by-column read gave (dense rows,
    sparse ones, wide glyphs, erases, and a cell stored past the width), and
  * the read does not ask the row for a column it never wrote -- so the
    saving cannot quietly become "read every column again".

The last test walks the sampler's path over 46 sessions, the fleet size the
perf issue was measured at, and pins that a second sample of an unchanged
grid materializes no rows and a one-line change materializes fewer than all
of them.
"""

from __future__ import annotations

import pytest
from pyte.screens import StaticDefaultDict

from claude_launcher.daemon.screen import ScreenState


def _naive(s: ScreenState) -> list:
    """The column-by-column read the helper has to reproduce."""
    screen = s._screen
    cols = screen.columns
    return [
        "".join(screen.buffer[y][x].data for x in range(cols)).rstrip()
        for y in range(screen.lines)
    ]


def test_row_text_matches_the_column_by_column_read():
    """Every shape a grid takes: text, a cursor jump, an erase, a wide
    glyph whose second cell is a stub, a scroll, and a resize."""
    s = ScreenState(20, 5)
    steps = [
        b"hello\r\nworld\r\n",
        b"\x1b[3;1H",                       # cursor jump to an empty row
        b"\x1b[2J\x1b[H",                   # clear
        b"\xed\x95\x9c\xea\xb8\x80 wide",   # 한글: a two-cell glyph
        b"\x1b[K",                          # erase to end of line
        b"a\r\nb\r\nc\r\nd\r\ne\r\nf",      # scrolls the grid
        b"\x1b[?1049h",                     # alternate screen
        b"\x1b[2;5Htail",
        b"\x1b[?1049l",
    ]
    for data in steps:
        s.feed(data)
        assert s.render_screen() == _naive(s), f"after {data!r}"


class _CountingRow(StaticDefaultDict):
    """A row that counts the columns asked of it."""

    def __init__(self, default):
        super().__init__(default)
        self.missing = 0

    def __missing__(self, key):
        self.missing += 1
        return self.default


def test_row_text_does_not_ask_the_row_for_a_column_it_never_wrote():
    """The saving is the point: no ``__missing__`` call per column."""
    s = ScreenState(40, 3)
    row = _CountingRow(s._screen.default_char)
    row[0] = s._screen.default_char._replace(data="a")
    row[39] = s._screen.default_char._replace(data="z")

    text = s._row_text(row)
    assert text == "a" + " " * 38 + "z"
    assert row.missing == 0, f"asked the row for {row.missing} missing columns"

    # The column-by-column read is what this replaces; show the spy sees it:
    # every column except the two that hold a cell.
    cols = s._screen.columns
    assert "".join(row[x].data for x in range(cols)).rstrip() == text
    assert row.missing == cols - 2


def test_a_stored_cell_past_the_grid_width_is_ignored():
    """A shrunken grid can keep cells the old width had; the column read
    never saw them, so neither may this."""
    s = ScreenState(10, 2)
    row = StaticDefaultDict(s._screen.default_char)
    row[0] = s._screen.default_char._replace(data="a")
    row[12] = s._screen.default_char._replace(data="LOST")
    assert s._row_text(row) == "a"


def test_the_rows_own_default_fills_columns_it_never_wrote():
    """Not a hard-coded space: whatever pyte answers for a missing cell."""
    s = ScreenState(6, 2)
    default = s._screen.default_char._replace(data="*")
    row = StaticDefaultDict(default)
    row[1] = default._replace(data="x")
    assert s._row_text(row) == "*x****"
    # Same answer as asking pyte for each column, which is the rule.
    assert "".join(row[x].data for x in range(6)).rstrip() == "*x****"


def test_line_hashes_and_tail_lines_read_through_the_row_text_helper(monkeypatch):
    """Wiring: the sampler and the fault scanner both use the cheap read."""
    s = ScreenState(20, 6)
    s.feed(b"one\r\ntwo\r\nthree\r\nfour\r\nfive\r\nsix")
    calls = []
    real = ScreenState._row_text

    def watched(self, line):
        calls.append(1)
        return real(self, line)

    monkeypatch.setattr(ScreenState, "_row_text", watched)
    s.line_hashes()
    assert len(calls) == 6, "first sample: every row"
    calls.clear()
    s.tail_lines(2)
    assert len(calls) == 2, "the scanner materializes only its rows"
    calls.clear()
    s.bottom_line()
    assert len(calls) == 1


def test_forty_six_sessions_sample_incrementally(monkeypatch):
    """The fleet the issue measured: 46 sessions at 2.5 samples a second.

    An unchanged grid costs no row at all (the revision memo), and a session
    that printed one line costs the rows pyte marked, not the whole grid.
    """
    sessions = []
    for i in range(46):
        s = ScreenState(80, 24)
        s.feed(b"session %d\r\nworking\r\n" % i)
        s.line_hashes()          # first sample: the whole grid
        sessions.append(s)

    calls = []
    real = ScreenState._row_text
    monkeypatch.setattr(
        ScreenState, "_row_text", lambda self, line: (calls.append(1), real(self, line))[1]
    )
    for s in sessions:
        s.line_hashes()          # nothing printed: the memo answers
    assert calls == [], "an unchanged grid must not materialize a row"

    for s in sessions:
        s.feed(b".")             # one cell on a row that is not the bottom
    for s in sessions:
        s.line_hashes()
    assert calls, "a changed grid has to re-hash something"
    assert len(calls) < 46 * 24, "and only the rows that changed"


@pytest.mark.parametrize("rows_n", [1, 5, 24])
def test_every_row_of_every_height_round_trips(rows_n):
    s = ScreenState(12, rows_n)
    s.feed(b"x" * 11)
    assert s.render_screen() == _naive(s)
    assert s.tail_lines(rows_n) == _naive(s)
