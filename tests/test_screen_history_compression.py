"""Scrollback history rows are compressed without changing what renders (claunch-k0cs6.3).

pyte's ``HistoryScreen.index`` appends the whole ``StaticDefaultDict`` row to
``history.top``, keeping a 9-field ``Char`` per written cell alive for as long
as the line is in scrollback (1.4 GB of ``Char`` measured across 42 sessions).
The daemon now stores each scrolled-off row as text plus SGR runs
(``_CompressedRow``). These tests pin what has to stay true:

* every rendering path (``render_history``, ``history_sequence``,
  ``repaint_sequence(offset)``, ``row_sequence``) gives byte-for-byte the same
  output as the uncompressed pyte row -- dense, sparse, CJK with stub cells,
  SGR colours and attributes, combining sequences;
* random escape streams, history-limit changes (500 <-> 5000), full rotation,
  resize and alternate-screen / reset clears keep that equivalence;
* compression never raises on odd cell combinations, and pyte's history
  paging (which cannot put compressed rows back on the grid) is blocked.
"""

from __future__ import annotations

import random

import pyte
import pytest
from pyte.screens import Char, StaticDefaultDict

from claude_launcher.daemon import screen as screen_mod
from claude_launcher.daemon.screen import (
    ScreenState,
    _CompressedRow,
    _compress_for_history,
    _compress_row,
)


class _RawHistoryScreen(screen_mod._HistoryScreen):
    """The pre-compression screen: history keeps pyte's raw row mappings."""

    def index(self):
        self.before_event("index")
        top, bottom = self.margins or screen_mod._PyteMargins(0, self.lines - 1)
        if self.cursor.y == bottom:
            self.history.top.append(self.buffer[top])
        screen_mod._PyteScreen.index(self)
        self.after_event("index")

    def reverse_index(self):
        self.before_event("reverse_index")
        top, bottom = self.margins or screen_mod._PyteMargins(0, self.lines - 1)
        if self.cursor.y == top:
            self.history.bottom.append(self.buffer[bottom])
        screen_mod._PyteScreen.reverse_index(self)
        self.after_event("reverse_index")


def _pair(cols=40, rows=6, history=50):
    """A compressed ScreenState and a raw-row twin fed the same bytes."""
    fast = ScreenState(cols, rows, history=history)
    raw = ScreenState(cols, rows, history=history)
    raw._screen = _RawHistoryScreen(cols, rows, history=history, ratio=0.5)
    raw._stream = pyte.ByteStream(raw._screen)
    return raw, fast


def _snapshot(s: ScreenState) -> dict:
    """Every read path the daemon exposes over the grid and its scrollback."""
    hlen = s.history_len
    offsets = sorted({0, 1, hlen // 2, hlen, hlen + 3})
    return {
        "screen": s.render_screen(),
        "history": s.render_history(),
        "hlen": hlen,
        "cursor": s.cursor(),
        "history_sequence": s.history_sequence(),
        "history_sequence_5": s.history_sequence(limit=5),
        "repaint": [(off, s.repaint_sequence(off)) for off in offsets],
        "rows": [
            (off, [s.row_sequence(i, off) for i in range(min(s.rows, 4))])
            for off in offsets
        ],
        "line_hashes": s.line_hashes(),
        "bottom": s.bottom_line(),
        "tail": s.tail_lines(2),
    }


def _assert_same(raw: ScreenState, fast: ScreenState) -> None:
    assert _snapshot(fast) == _snapshot(raw)
    assert fast.history_len == raw.history_len
    assert fast.cols == raw.cols and fast.rows == raw.rows
    assert fast.cursor() == raw.cursor()


def test_compressed_history_matches_raw_for_dense_sparse_wide_and_sgr():
    raw, fast = _pair(cols=36, rows=4, history=40)
    parts = [
        b"\x1b[1;31mred \x1b[1mbold\x1b[0m\x1b[4munder\x1b[24m \x1b[3;5;7;9mattr\x1b[0m\r\n",
        # Sparse row: left text and a cursor jump far right.
        b"LEFT\x1b[1;30HRIGHTEDGE\r\n",
        # 256-colour and truecolor backgrounds/foregrounds.
        b"\x1b[38;5;196;48;2;10;20;30m256 \x1b[91;44mbright\x1b[0m\r\n",
        # Wide glyphs with their empty continuation stub cells.
        "\xed\x95\x9c\xea\xb8\x80 wide \u2603\r\n".encode("utf-8"),
        # Tab, erase-to-end and a DCH pushing a stub to column 0.
        b"a\tb\x1b[K\r\n",
        "\x1b[1;1H\uac00\ub098\ub2e4\x1b[1;1H\x1b[1P\r\n".encode("utf-8"),
        # Reverse-video screen mode makes the row default carry reverse.
        b"\x1b[?5h",
        b"reverse default row\r\n",
        b"second reverse row\r\n",
        b"\x1b[?5l",
        b"after reverse mode\r\n",
    ]
    for part in parts:
        raw.feed(part)
        fast.feed(part)
        _assert_same(raw, fast)
    assert fast.history_len > 0
    assert all(isinstance(row, _CompressedRow) for row in fast._screen.history.top)

    # A resize after rows are already in history reads at the new width.
    for size in ((50, 6), (14, 3), (36, 4)):
        raw.resize(*size)
        fast.resize(*size)
        _assert_same(raw, fast)


_TOKENS = [
    b"\r\n",
    b"\n",
    b"\r",
    b"\t",
    b"\x08",
    b"\x1b[H",
    b"\x1b[2J",
    b"\x1b[3J",
    b"\x1b[K",
    b"\x1b[1K",
    b"\x1b[2K",
    b"\x1b[1;1H",
    b"\x1b[2;4H",
    b"\x1b[4;18H",
    b"\x1b[A",
    b"\x1b[B",
    b"\x1b[C",
    b"\x1b[D",
    b"\x1bM",
    b"\x1bD",
    b"\x1bE",
    b"\x1b7",
    b"\x1b8",
    b"\x1b[?1049h",
    b"\x1b[?1049l",
    b"\x1b[?5h",
    b"\x1b[?5l",
    b"\x1b[1;31m",
    b"\x1b[0m",
    b"\x1b[1;3;4;5;7;9;38;5;196;48;2;1;2;3m",
    b"\x1b[38;2;255;128;0m",
    b"\x1b[92m",
    b"\x1b[44m",
    b"\x1b[1P",
    b"\x1b[2@",
    b"\x1b[3L",
    b"\x1b[2M",
    b"\x1b[4X",
    b"\x1b[2;4r",
    b"\x1b[r",
    b"abc",
    b"0123456789",
    b" " * 10,
    "한".encode("utf-8"),
    "글".encode("utf-8"),
    "e\u0301".encode("utf-8"),
]


def test_random_escape_streams_match_raw():
    for seed in range(6):
        rng = random.Random(seed)
        raw, fast = _pair(cols=20, rows=5, history=15)
        for step in range(90):
            chunk = b"".join(rng.choice(_TOKENS) for _ in range(rng.randint(1, 4)))
            raw.feed(chunk)
            fast.feed(chunk)
            if step % 17 == 0:
                _assert_same(raw, fast)
        _assert_same(raw, fast)
        # Resize and history-limit changes apply to both sides at once.
        for size, limit in (((28, 6), 8), ((12, 3), 25), ((20, 5), 15)):
            raw.resize(*size)
            fast.resize(*size)
            raw.set_history_limit(limit)
            fast.set_history_limit(limit)
            _assert_same(raw, fast)
        for _ in range(10):
            chunk = b"".join(rng.choice(_TOKENS) for _ in range(3))
            raw.feed(chunk)
            fast.feed(chunk)
        _assert_same(raw, fast)
        assert all(
            isinstance(row, _CompressedRow) for row in fast._screen.history.top
        )


def test_history_limit_500_to_5000_rotation_matches_raw():
    raw, fast = _pair(cols=40, rows=5, history=500)
    for i in range(700):
        line = b"\x1b[3%dmline %04d \x1b[1m%s\x1b[0m\r\n" % (
            i % 8,
            i,
            ("wide 한글 %d" % i).encode("utf-8"),
        )
        raw.feed(line)
        fast.feed(line)
    assert fast.history_len == raw.history_len == 500
    _assert_same(raw, fast)

    raw.set_history_limit(5000)
    fast.set_history_limit(5000)
    assert fast.history_limit == raw.history_limit == 5000
    _assert_same(raw, fast)

    for i in range(700, 1300):
        line = b"more %04d\r\n" % i
        raw.feed(line)
        fast.feed(line)
    assert fast.history_len == raw.history_len == 1100
    _assert_same(raw, fast)

    raw.set_history_limit(500)
    fast.set_history_limit(500)
    assert fast.history_len == raw.history_len == 500
    assert fast.render_history()[-1].startswith("more")
    _assert_same(raw, fast)

    for i in range(1300, 1400):
        line = b"tail %04d\r\n" % i
        raw.feed(line)
        fast.feed(line)
    assert fast.history_len == raw.history_len == 500
    _assert_same(raw, fast)


def test_resize_and_alternate_screen_reset_match_raw():
    raw, fast = _pair(cols=24, rows=4, history=30)
    for i in range(12):
        line = ("\x1b[1;3%dmrow %02d 한글\x1b[0m\r\n" % (i % 8, i)).encode("utf-8")
        raw.feed(line)
        fast.feed(line)
    _assert_same(raw, fast)

    for size in ((40, 7), (16, 3), (24, 4)):
        raw.resize(*size)
        fast.resize(*size)
        _assert_same(raw, fast)

    # Alternate screen sequence and a full redraw must keep history equal.
    for chunk in (
        b"\x1b[?1049h\x1b[Halt screen\r\nmore alt\r\n",
        b"\x1b[2J\x1b[H",
        b"\x1b[?1049l",
        b"back to main\r\n",
    ):
        raw.feed(chunk)
        fast.feed(chunk)
        _assert_same(raw, fast)

    # RIS (ESC c) resets the screen and clears history on both.
    raw.feed(b"\x1bc")
    fast.feed(b"\x1bc")
    assert fast.history_len == raw.history_len == 0
    _assert_same(raw, fast)

    # Erase-in-display 3 clears the scrollback again.
    raw.feed(b"fresh\r\none\r\ntwo\r\nthree\r\nfour\r\n")
    fast.feed(b"fresh\r\none\r\ntwo\r\nthree\r\nfour\r\n")
    assert fast.history_len > 0
    _assert_same(raw, fast)
    raw.feed(b"\x1b[3J")
    fast.feed(b"\x1b[3J")
    assert fast.history_len == raw.history_len == 0
    _assert_same(raw, fast)


def test_compressed_row_handles_odd_cells_and_renderers_agree():
    renderer = ScreenState(50, 2)
    default = Char(
        data=" ", fg="default", bg="default", bold=False, italics=False,
        underscore=False, strikethrough=False, reverse=False, blink=False,
    )
    row = StaticDefaultDict(default)
    # Stub at column 0, combining text at column 2, a cell past the width,
    # and a negative key the column read ignores.
    row[0] = default._replace(data="", fg="red")
    row[2] = default._replace(data="e\u0301", bold=True, bg="blue")
    row[4] = default._replace(data="\x00", reverse=True)
    row[49] = default._replace(data="Z", fg="00ff00")
    row[60] = default._replace(data="LOST", underscore=True)
    row[-1] = default._replace(data="NEG", blink=True)
    compressed = _compress_row(row)
    assert isinstance(compressed, _CompressedRow)
    assert compressed.columns is not None, "multi-codepoint/NUL text takes the tuple path"
    assert renderer._row_text(compressed) == renderer._row_text(row)
    assert renderer._row_with_attrs(compressed) == renderer._row_with_attrs(row)

    # A row whose default itself is a reverse space keeps that style in the
    # default tail instead of trimming it as a plain blank.
    reverse_default = default._replace(reverse=True)
    row2 = StaticDefaultDict(reverse_default)
    row2[3] = default._replace(data="x")
    c2 = _compress_row(row2)
    assert renderer._row_text(c2) == renderer._row_text(row2)
    assert renderer._row_with_attrs(c2) == renderer._row_with_attrs(row2)

    # All-default rows store zero columns.
    row3 = StaticDefaultDict(default)
    row3[10] = default
    c3 = _compress_row(row3)
    assert c3.width == 0 and c3.text == ""
    assert renderer._row_text(c3) == renderer._row_text(row3)
    assert renderer._row_with_attrs(c3) == renderer._row_with_attrs(row3)

    # Trailing default columns are not stored: sparse right-aligned content
    # only keeps up to its last non-default cell.
    row4 = StaticDefaultDict(default)
    row4[5] = default._replace(data="X")
    assert _compress_row(row4).width == 6

    # A row compression cannot handle falls back to the raw row instead of
    # raising into the feed path.
    class _Broken:
        def items(self):
            raise RuntimeError("no items")

    broken = _Broken()
    assert _compress_for_history(broken, 10) is broken


def test_blank_scrollback_rows_share_one_canonical_row():
    s = ScreenState(20, 3, history=10)
    s.feed(b"\r\n" * 9)
    rows = list(s._screen.history.top)
    assert len(rows) >= 2
    assert all(isinstance(row, _CompressedRow) for row in rows)
    assert len({id(row) for row in rows}) == 1
    assert s.render_history() == [""] * len(rows)

    # The shared shortcut still matches pyte's raw rendering.
    raw, fast = _pair(20, 3, history=10)
    for data in (b"\r\n" * 9, b"a\r\nb\r\nc\r\nd\r\n"):
        raw.feed(data)
        fast.feed(data)
        _assert_same(raw, fast)
    assert fast.history_len == raw.history_len
    assert all(isinstance(row, _CompressedRow) for row in fast._screen.history.top)


def test_adopt_carries_compressed_history_and_applies_local_limit():
    src = ScreenState(24, 4, history=20)
    for i in range(12):
        src.feed(("\x1b[31mrow %d\x1b[0m\r\n" % i).encode())
    snap = _snapshot(src)
    dst = ScreenState(24, 4, history=20)
    dst.feed(b"old\r\n")
    dst.adopt(src)
    assert _snapshot(dst) == snap
    assert all(isinstance(row, _CompressedRow) for row in dst._screen.history.top)

    src2 = ScreenState(24, 4, history=20)
    for i in range(12):
        src2.feed(("line %d\r\n" % i).encode())
    expected = src2.render_history()[-5:]
    small = ScreenState(24, 4, history=5)
    small.feed(b"stale\r\n")
    small.adopt(src2)
    assert small.history_limit == 5
    assert small.render_history() == expected


def test_paging_is_blocked_and_history_stays_usable():
    s = ScreenState(20, 3, history=10)
    for i in range(8):
        s.feed(b"line %d\r\n" % i)
    before = s.render_history()
    assert s.history_len > 0
    scr = s._screen
    with pytest.raises(NotImplementedError):
        scr.prev_page()
    with pytest.raises(NotImplementedError):
        scr.next_page()
    assert scr.history.position == scr.history.size
    assert s.render_history() == before
    assert all(isinstance(row, _CompressedRow) for row in scr.history.top)

    # The feed and render still work after the refused page turn.
    s.feed(b"after\r\n")
    assert s.history_len > 0
    assert s.render_history()[-1].startswith("line")
