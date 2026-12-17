"""A live managed session: one PTY child plus everything observed about it.

Concurrency model: all mutable state lives on the daemon's asyncio event loop.
The only other thread is a per-session *reader* pumping blocking PTY reads into
the loop via ``call_soon_threadsafe`` — identical on Windows (ConPTY reads have
no fd to select on) and Unix (kept symmetric on purpose).

Each output chunk is fed to the pyte screen, appended to the on-disk raw log,
and fanned out to attached subscribers (WebSocket viewers). A sampler task
fingerprints the rendered screen a few times a second so the
:class:`~claude_launcher.daemon.idle.IdleTracker` can tell "the program is
painting a spinner" apart from "the program printed something new".
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import functools
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Awaitable, Callable, Dict, List, Optional, Set, Tuple, Union

from .. import atomic
from .. import harnesses as harness_registry
from .. import pytest_basetemp, wsl_reg_stub
from . import compacting, delivery_strategy, keys as keys_mod, notice_attach, process_priority, progress, session_fault
from . import memory_limit, paths, pty_backend
from .harness import CLAUDE_HARNESS, SessionDef
from .idle import RESIZE_REPAINT_GRACE, IdleTracker
from .activity import Detector as ActivityDetector
from .screen import BACKGROUND_HISTORY, RenderBudget, ScreenFeeder, ScreenState

#: Screen sampling cadence for idle detection (seconds).
SAMPLE_INTERVAL = 0.4

#: How often :meth:`Session.shutdown` re-reads ``exited`` while it waits on
#: the exit event -- the fallback for an ``exited`` the event did not see.
SHUTDOWN_POLL = 0.1

#: Rotate the raw output log beyond this size (a single .1 backup is kept).
LOG_MAX_BYTES = 10 * 1024 * 1024

#: The most PTY output one session may have posted to the event loop and not
#: yet had processed there. The reader thread posts one callback per read;
#: with fourteen pi job sessions writing ~800 KiB/s between them (2026-09-11
#: 14:08) the loop fell behind, its ready queue reached 17,000 callbacks and
#: 4 GB, and it never got back to accept(). Past this cap the reader thread
#: keeps logging to disk (that write no longer happens on the loop at all)
#: and stops posting until the loop has caught up; what is skipped is the
#: live render and the viewer broadcast, and the person watching is told.
INBOUND_MAX = 4 * 1024 * 1024

#: How much of a session's log is replayed through pyte to rebuild its screen
#: — for an exited record on first capture, and for a restored session getting
#: its scrollback back (:meth:`Session.seed_screen_from_log`). Large enough for
#: a full-screen TUI repaint, small enough that neither attaching nor a daemon
#: restart stalls on it.
REPLAY_TAIL_BYTES = 256 * 1024
#: How much of that tail the off-loop replay feeds between handing the GIL
#: back (:meth:`Session.seed_screen_from_log_async`).
REPLAY_SLICE_BYTES = 4 * 1024

#: Gap between a paste and its submitting Enter (seconds), so the CR arrives in
#: its own PTY read — see :meth:`Session.paste`. Measured against Claude Code:
#: 0 never submits, 20ms already does; 150ms leaves room for a busy renderer.
PASTE_ENTER_DELAY = float(os.environ.get("CLAUNCH_PASTE_ENTER_DELAY") or 0.15)

#: Bound on waiting for a TUI to repaint after a paste. A repaint is positive
#: evidence that the consumer processed the paste; the timeout preserves
#: delivery for TUIs that update their composer without changing the sampled
#: screen (or whose repaint is hidden behind an animation).
PASTE_RENDER_TIMEOUT = float(
    os.environ.get("CLAUNCH_PASTE_RENDER_TIMEOUT") or 2.0
)

#: How long a ``submit_strategy: screen`` harness (Codex) has, after its
#: submitting Enter, to show that a turn started before the Enter is sent
#: again — see :meth:`Session._confirm_submit`. Codex animates its title
#: within a fraction of a second of accepting a message.
SUBMIT_CONFIRM_TIMEOUT = float(
    os.environ.get("CLAUNCH_SUBMIT_CONFIRM_TIMEOUT") or 2.5
)

#: Extra Enters :meth:`Session._confirm_submit` may send when no turn shows.
SUBMIT_RETRIES = int(os.environ.get("CLAUNCH_SUBMIT_RETRIES") or 2)

#: How long a TUI has, from spawn, to become deliverable-to before
#: :meth:`Session.deliver` stops waiting and writes anyway. Generous: it is
#: paid at most once per session, and being late is free while being early
#: loses the message.
INPUT_READY_TIMEOUT = float(os.environ.get("CLAUNCH_INPUT_READY_TIMEOUT") or 30.0)

#: How long a TUI must stay idle *after* taking the keyboard before it is
#: considered done starting up. On top of the idle threshold, so the real wait
#: is longer; measured against Claude Code, whose input mounts a few seconds
#: before it finishes loading and starts accepting a submit.
INPUT_SETTLE = float(os.environ.get("CLAUNCH_INPUT_SETTLE") or 3.0)

#: How long the keyboard must have been quiet before an automated delivery may
#: type into a terminal (seconds). A human composing a message pauses to think
#: for a couple of seconds — long enough for the *screen* to read as idle —
#: and a paste-plus-Enter landing in that pause submits their half-typed line
#: with the delivery folded into it. Keystrokes are a signal the screen
#: sampler cannot see, so they are tracked separately (see
#: :meth:`Session.note_human_input`).
TYPING_GUARD = float(os.environ.get("CLAUNCH_TYPING_GUARD") or 5.0)

#: Bound on how long :meth:`Session.deliver` waits for the keyboard to go
#: quiet. Someone typing continuously holds a message at most this long — a
#: delayed delivery is recoverable, an interleaved one already went wrong, but
#: the message itself must never be dropped (the INPUT_READY_TIMEOUT
#: reasoning, applied to the reader's other half: the human).
TYPING_HOLD_TIMEOUT = float(os.environ.get("CLAUNCH_TYPING_HOLD_TIMEOUT") or 30.0)

#: How long an *unsent draft* keeps the keyboard held (seconds). TYPING_GUARD
#: asks "was a key pressed in the last few seconds", which a human composing a
#: prompt answers "no" every time they stop to think — and a five-second pause
#: is not the end of a message, it is the middle of one. So the composer's
#: state is tracked as well as its timing: while characters are sitting in it
#: unsent (see :func:`draft_edit_from_bytes`) the keyboard counts as busy for
#: this much longer, and it is released the moment the human submits (Enter)
#: or clears the line — not on a timer. The cap is only for the person who
#: types one character and walks away.
DRAFT_GUARD = float(os.environ.get("CLAUNCH_DRAFT_GUARD") or 180.0)

#: The same cap for a draft that exists only as a composing mark — an IME
#: syllable the terminal has reported but whose bytes have not arrived.
#: While a composition is alive the client re-marks it at ~1s cadence, so
#: silence this long means it ended without a commit: cancelled, or the
#: mark was the last thing it ever sent. Text in the composer gets
#: DRAFT_GUARD; text that never reached the composer gets this.
COMPOSING_GUARD = float(os.environ.get("CLAUNCH_COMPOSING_GUARD") or 10.0)

#: How long an escape sequence cut off at a frame boundary waits for the rest
#: of itself (seconds). The web terminal sends one frame per keystroke event
#: and a terminal sequence is one event, but the halves can still land in
#: different frames (a socket split, a reader that handed back half a write).
#: Holding the tail makes the second half read as the end of a key rather
#: than as a letter somebody typed; dropping it after this long keeps one
#: abandoned fragment from swallowing the next person's first keystroke.
DRAFT_PARTIAL_TTL = float(os.environ.get("CLAUNCH_DRAFT_PARTIAL_TTL") or 2.0)

#: How long a FORCED delivery ("deliver now", pressed by a person) waits for
#: the keyboard before it stops waiting. The ordinary wait is
#: :data:`TYPING_HOLD_TIMEOUT`, which is right for a background sender and
#: wrong here twice over: the caller is an HTTP request somebody is watching,
#: and parking it for half a minute is the same non-answer as refusing. Kept
#: long enough to slip between two keystrokes of ordinary typing, short
#: enough that "now" means now.
FORCE_TYPING_GRACE = float(os.environ.get("CLAUNCH_FORCE_TYPING_GRACE") or 1.5)

#: After a forced delivery submits somebody's unsent line to get it out of the
#: way, how long to let the TUI clear its composer before pasting. Too short
#: and the paste lands in a composer that still holds the line it is meant to
#: follow -- the splice this whole path exists to avoid.
FORCE_DRAFT_SETTLE = float(os.environ.get("CLAUNCH_FORCE_DRAFT_SETTLE") or 0.4)

log = logging.getLogger(__name__)


class _SubmittedLineTracker:
    """Recover submitted terminal lines from the raw input byte stream.

    The tracker covers the input needed to recognize an explicitly typed
    ``/new`` before that command reaches the child: ordinary text,
    erase/clear keys and ANSI escape sequences. Bracketed-paste newlines stay
    inside the buffered composer content.
    """

    _MAX_BYTES = 4096

    def __init__(self) -> None:
        self._line = bytearray()
        self._escape: Optional[bytearray] = None
        self._bracketed_paste = False
        self._overflow = False
        self._last_was_cr = False

    def _append(self, value: int) -> None:
        if self._overflow:
            return
        if len(self._line) >= self._MAX_BYTES:
            self._line.clear()
            self._overflow = True
            return
        self._line.append(value)

    def _submit(self) -> Optional[str]:
        if self._overflow:
            result = None
        else:
            result = self._line.decode("utf-8", errors="replace")
        self._line.clear()
        self._overflow = False
        return result

    def feed(self, data: bytes) -> List[str]:
        """Return complete lines submitted by ``data`` in wire order."""
        submitted: List[str] = []
        for byte in data:
            if self._escape is not None:
                # ESC + Enter is the TUI's multiline spelling.  It changes
                # the composer content and does not submit it.
                if not self._escape and byte in (0x0D, 0x0A):
                    self._append(0x0A)
                    self._escape = None
                    self._last_was_cr = False
                    continue
                self._escape.append(byte)
                if len(self._escape) == 1 and byte not in (0x5B, 0x4F):
                    self._escape = None  # Alt-key chord
                    continue
                if len(self._escape) > 1 and 0x40 <= byte <= 0x7E:
                    sequence = bytes(self._escape)
                    if sequence == b"[200~":
                        self._bracketed_paste = True
                    elif sequence == b"[201~":
                        self._bracketed_paste = False
                    self._escape = None
                continue

            if byte == 0x1B:
                self._escape = bytearray()
                self._last_was_cr = False
            elif byte in (0x0D, 0x0A):
                if self._bracketed_paste:
                    self._append(0x0A)
                elif not (byte == 0x0A and self._last_was_cr):
                    line = self._submit()
                    if line is not None:
                        submitted.append(line)
                self._last_was_cr = byte == 0x0D
            elif byte in (0x03, 0x15):  # C-c / C-u clear the composer
                self._line.clear()
                self._overflow = False
                self._last_was_cr = False
            elif byte in (0x08, 0x7F):  # Backspace
                if self._line and not self._overflow:
                    self._line.pop()
                self._last_was_cr = False
            elif byte >= 0x20:
                self._append(byte)
                self._last_was_cr = False
        return submitted


#: ESC + one of these opens a control *string* (OSC, DCS, SOS, PM, APC) that
#: runs to BEL or ST. On the input side they are the terminal's own replies —
#: an OSC 10/11 colour answer, a DCS XTVERSION — never something typed.
_ESC_STRING_INTRODUCERS = frozenset(b"]PX^_")


def _input_tokens(data: bytes):
    """Split terminal input into ``(kind, start, end)`` spans.

    ``kind`` is ``"report"`` for what the terminal emulator writes on its own
    account — a reply to a query (OSC/DCS strings, DA, cursor position,
    DECRQM), a mouse report in either encoding, a focus report — and
    ``"seq"`` / ``"byte"`` for keys a person pressed. The web terminal sends
    both down one socket (xterm's ``onData``), so they arrive mixed in the
    same frames.
    """
    i = 0
    n = len(data)
    while i < n:
        b = data[i]
        if b != 0x1B:
            yield "byte", i, i + 1
            i += 1
            continue
        nxt = data[i + 1] if i + 1 < n else None
        if nxt in _ESC_STRING_INTRODUCERS:
            j = i + 2
            while j < n:
                if data[j] == 0x07:
                    j += 1
                    break
                if data[j] == 0x1B and j + 1 < n and data[j + 1] == 0x5C:
                    j += 2
                    break
                j += 1
            yield "report", i, j
            i = j
            continue
        if nxt == 0x5B:  # CSI — parameters up to the final byte
            j = i + 2
            while j < n and not (0x40 <= data[j] <= 0x7E):
                j += 1
            final = data[j] if j < n else None
            params = data[i + 2:j]
            j += 1
            if final == 0x4D and not params:
                # X10 mouse: CSI M and three raw bytes (button, column, row),
                # each >= 0x20 and so indistinguishable from typed text.
                yield "report", i, min(j + 3, n)
                i = min(j + 3, n)
                continue
            report = (
                (params[:1] == b"<" and final in (0x4D, 0x6D))  # SGR mouse
                or (not params and final in (0x49, 0x4F))  # focus in/out
                or (params[:1] in (b"?", b">") and final == 0x63)  # DA
                or final == 0x52 and b";" in params  # cursor position
                or params[:1] == b"?" and params.endswith(b"$") and final == 0x79
            )
            yield ("report" if report else "seq"), i, j
            i = j
            continue
        if nxt == 0x4F:  # SS3 — one final byte
            yield "seq", i, min(i + 3, n)
            i += 3
            continue
        yield "seq", i, min(i + 2, n)  # ESC alone, or Alt-<key> / ESC + Enter
        i += 2 if nxt is not None else 1


def is_terminal_report(data: bytes) -> bool:
    """Whether ``data`` is nothing but the terminal emulator's own replies
    and reports (see :func:`_input_tokens`) — no key a person pressed.

    Such a frame is not a human at the keyboard: it must neither open a
    draft nor keep one alive. A mouse hover under ``?1003`` or a focus report
    otherwise restarts the draft clock forever and holds the session's mail
    over a composer nobody is writing in.
    """
    if not data:
        return False
    return all(kind == "report" for kind, _, _ in _input_tokens(data))


def _split_incomplete_escape(data: bytes) -> Tuple[bytes, bytes]:
    """Split a trailing escape sequence that has not finished arriving.

    ``(complete, pending)``: ``complete`` ends on a token boundary and
    ``pending`` is the unfinished sequence's bytes, to be read with the next
    frame's. Without this an ``ESC[`` frame followed by an ``A`` frame reads
    as an arrow's prefix and then a typed letter, and the daemon opens a
    draft over a composer nobody touched (claunch-wzx2r).

    A lone ``ESC`` is not pending. As far as any terminal can tell it is the
    Escape key, and holding it back would turn the next frame's Enter into
    Alt-Enter — a newline where the person pressed submit, which weakens the
    protection instead of removing a false alarm.
    """
    esc = data.rfind(b"\x1b")
    if esc < 0:
        return data, b""
    rest = data[esc + 1:]
    if not rest:
        return data, b""
    intro = rest[0]
    if intro in _ESC_STRING_INTRODUCERS:
        # A control string runs to BEL or ST; until one arrives it is whole
        # unknown, so nothing after it may be read as a key.
        j = 1
        while j < len(rest):
            if rest[j] == 0x07:
                return data, b""
            if rest[j] == 0x1B:
                if j + 1 < len(rest):
                    return data, b""  # ST: the string ended here
                return data[:esc], data[esc:]  # maybe the start of ST
            j += 1
        return data[:esc], data[esc:]
    if intro == 0x5B:  # CSI — parameters, then one final byte
        j = 1
        while j < len(rest) and not (0x40 <= rest[j] <= 0x7E):
            j += 1
        if j >= len(rest):
            return data[:esc], data[esc:]  # no final byte yet
        if rest[j] == 0x4D and j == 1:
            # X10 mouse: three raw bytes follow the final byte and all three
            # are printable, so a missing one must not be read as typing.
            if len(rest) - j - 1 < 3:
                return data[:esc], data[esc:]
        return data, b""
    if intro == 0x4F:  # SS3 — exactly one final byte
        return (data, b"") if len(rest) >= 2 else (data[:esc], data[esc:])
    return data, b""


def _split_incomplete_utf8(data: bytes) -> Tuple[bytes, bytes]:
    """Split a trailing UTF-8 character that has not finished arriving.

    A Hangul syllable is three bytes, and a frame can end after one of them.
    Counting the halves as two characters would leave a character's worth of
    credit in the composer after the person deleted the only character they
    typed — the false hold this counting exists to remove, by another route.
    """
    for back in range(1, min(4, len(data)) + 1):
        byte = data[-back]
        if byte & 0xC0 == 0x80:
            continue  # a continuation byte; the lead byte is further back
        if byte < 0x80:
            return data, b""
        if byte & 0xE0 == 0xC0:
            need = 2
        elif byte & 0xF0 == 0xE0:
            need = 3
        elif byte & 0xF8 == 0xF0:
            need = 4
        else:
            return data, b""
        return (data, b"") if back >= need else (data[:-back], data[-back:])
    return data, b""


def _first_typed_char(data: bytes) -> str:
    """The first character in ``data`` a person typed, or ``""``.

    Used only when a composer goes from empty to holding something, so the
    character returned is the one that opens the line. Escape sequences are
    skipped — the terminal's own reports and the bracketed-paste markers are
    not text — and control keys carry nothing printable, so a frame of
    ``C-u`` alone answers ``""``.

    A multi-byte character arrives as consecutive one-byte spans (see
    :func:`_input_tokens`), which is why the bytes are collected first and
    decoded once rather than decoded span by span.
    """
    raw = bytearray()
    for kind, i, j in _input_tokens(data):
        if kind == "byte":
            raw += data[i:j]
    for ch in bytes(raw).decode("utf-8", errors="replace"):
        if ch.isprintable():
            return ch
    return ""


def _frame_ends_bash_mode(
    data: bytes, *, chars: int, in_paste: bool = False
) -> bool:
    """Whether ``data`` presses a key that ends bash mode, in frame order.

    Two keys end it, and both of them are judged against the composer *at the
    moment they arrive*, not against the count the frame leaves behind: a
    submit (a CR or LF outside a bracketed paste, not preceded by a backslash
    — the other spelling of a line break *inside* a draft) runs the line and
    the mode goes with it, and a backspace in an **already empty** query is
    the key that leaves the mode without running anything. ``chars`` is the
    composer's count before the frame; it moves through the frame the same
    way :func:`draft_edit_from_bytes` moves it.

    Order is the whole point: a frame that types a character and erases it
    again (``b"l\\x7f"``) leaves an empty, still-shell composer — its
    backspace deleted a character, which is not the same key as a backspace
    on nothing — so a net count of zero must not end the mode (s1249-rev's
    review of claunch-n8tji.1). Neither the count nor the open-draft state
    can answer this on their own: ``C-u`` and ``C-c`` empty the line as well
    and leave the mode on, which is why the mode needs a flag of its own.

    Delete forward is deliberately not an exit. It removes a character the
    same way a backspace does, but on an empty line it does nothing at all —
    including nothing to the mode — and answering "left" for it would send
    the next message into the shell.

    Multi-byte characters are counted per byte here, which overstates the
    length of a line. That error only ever keeps the mode on — the direction
    that sends one harmless backspace instead of typing a message into a
    shell — so it is left alone rather than re-deriving the decoder.
    """
    for kind, i, j in _input_tokens(data):
        if kind == "seq":
            seq = data[i:j]
            if seq == b"\x1b[200~":
                in_paste = True
            elif seq == b"\x1b[201~":
                in_paste = False
            elif seq == b"\x1b[3~" and not in_paste and chars > 0:
                chars -= 1  # Delete forward: a character less, no exit
            elif j - i == 2 and data[i + 1] in (0x0D, 0x0A) and not in_paste:
                chars += 1  # Alt/Shift-Enter: a line break *inside* the draft
            continue
        if kind != "byte":
            continue
        b = data[i]
        if in_paste:
            # Inside a bracketed paste every byte is text, not a key: it
            # lengthens the line and nothing else.
            if b >= 0x20 or b in (0x0D, 0x0A):
                chars += 1
            continue
        if b in (0x0D, 0x0A):
            if i and data[i - 1] == 0x5C:
                chars += 1  # the backslash spelling of the same line break
            elif chars > 0:
                return True  # the line is submitted, and the mode with it
            # A submit on an empty query runs nothing and leaves the mode
            # where it was; treating it as an exit would type the next
            # message into the shell.
        elif b in (0x03, 0x15):  # C-c, C-u — the line is gone, the mode is not
            chars = 0
        elif b in (0x08, 0x7F):
            if chars == 0:
                return True  # the key that leaves the mode
            chars -= 1
        elif b >= 0x20:
            chars += 1
    return False


def draft_edit_from_bytes(
    data: bytes, *, in_paste: bool = False
) -> Tuple[int, bool, bool]:
    """What ``data`` — keystrokes a human just sent — did to their composer.

    ``(delta, cleared, in_paste)``. ``cleared`` is True when the frame
    submitted the line (a bare Enter) or discarded it (``C-c``, ``C-u``): the
    composer is empty after those, whatever was in it. ``delta`` is the net
    number of *characters* the frame put in the composer after the last such
    key: printable text counts one per character (a committed Hangul syllable
    is one character and three bytes; a pasted run is counted the same way), a
    backspace or a forward Delete subtracts one, and a newline inserted *into*
    the draft (Alt/Shift-Enter, backslash + Enter, a line break inside a
    bracketed paste) adds one.

    ``in_paste`` is the bracketed-paste state the frame ended in. A frame can
    end between the paste's start marker and its body (:data:`ESC[200~` in one
    frame, the text in the next), and reading each frame on its own made the
    next frame's newline a submit instead of a pasted line break — the line
    was cleared and the draft with it (claunch-wzx2r.1). The caller passes the
    value back in with the following frame's bytes; only the caller can time
    out a marker whose body never finished (see
    :meth:`Session._carried_paste`).

    ``(0, False)`` means the frame said nothing about the composer: an arrow
    key, a lone Escape, Home, the terminal's own reports. That case matters
    as much as the others — a message typed into the terminal while somebody
    is writing a line is still typed into that line — and it is why the
    count lives on the session (:attr:`Session._draft_chars`) rather than in
    this answer: only the composer's running total can tell "backspace in a
    line" from "backspace in an empty one".

    Read from the bytes, not from the screen. A composer's contents are a
    guess to make from a rendered grid — placeholder hints look exactly like
    text once the colours are gone — but they are a fact on the wire: this is
    the keyboard, and these are the keys.
    """
    delta = 0
    cleared = False
    run = bytearray()

    def flush() -> None:
        nonlocal delta
        if run:
            delta += len(bytes(run).decode("utf-8", errors="replace"))
            run.clear()

    for kind, i, j in _input_tokens(data):
        if kind == "report":
            flush()
            continue
        if kind == "seq":
            flush()
            seq = data[i:j]
            if seq == b"\x1b[200~":
                in_paste = True
            elif seq == b"\x1b[201~":
                in_paste = False
            elif seq == b"\x1b[3~" and not in_paste:
                # Delete forward removes a character, the same way a
                # backspace does. A line erased with Home + Delete used
                # to leave the count positive over an empty composer, and
                # the phantom draft held the session's mail for
                # DRAFT_GUARD (claunch-m2v4w). Inside a bracketed paste
                # the same bytes are literal text, not a keypress.
                delta -= 1
            elif j - i == 2 and data[i + 1] in (0x0D, 0x0A):
                delta += 1  # Alt/Shift-Enter: a newline in the draft
            continue
        b = data[i]
        if b in (0x0D, 0x0A):
            flush()
            if in_paste:
                delta += 1  # a pasted line break stays in the composer
            elif i and data[i - 1] == 0x5C:
                delta += 1  # backslash + Enter: the other newline spelling
            else:
                delta = 0
                cleared = True
        elif b in (0x03, 0x15):  # C-c, C-u — the line is gone
            flush()
            delta = 0
            cleared = True
        elif b in (0x08, 0x7F):  # backspace — one character less
            flush()
            delta -= 1
        elif b >= 0x20:  # printable; collected so one Hangul syllable is one
            run.append(b)
    flush()
    return delta, cleared, in_paste

STATUS_STARTING = "starting"
STATUS_BUSY = "busy"
STATUS_IDLE = "idle"
STATUS_EXITED = "exited"

#: The lifecycle partition every reader filters a record by. An exited record
#: is ``killed`` unless it carries the delayed, hold, failed or pause marker,
#: and an archived one is none of those however it exited — so a record lands
#: in exactly one of the seven and the counts of the filters built on this add
#: up. Defined once, here: the session rail (``daemon/api.py``) and the mesh
#: roster (``daemon/mesh.py``) both ask this question, and two copies of the
#: answer would let the same record be filed two ways on one page.
CATEGORY_RUNNING = "running"
CATEGORY_HOLD = "hold"
CATEGORY_KILLED = "killed"
CATEGORY_PAUSED = "paused"
CATEGORY_ARCHIVED = "archived"
#: Waiting in the boot's restore queue (claunch-0j6gb.2): a held record whose
#: relaunch the daemon has scheduled rather than run (``delayed_at``).
CATEGORY_DELAYED = "delayed"
#: Ended on its own with a nonzero code, nobody having asked (claunch-0j6gb.1,
#: ``failed_at``).
CATEGORY_FAILED = "failed"


def session_category(session) -> str:
    """Which of the seven partitions ``session`` belongs to.

    The single answer to that question, decided from the state fields alone
    (``archived_at``, ``exited``, ``held_at``, ``delayed_at``, ``failed_at``,
    ``paused_at``); it has no side effects and reads nothing else. A caller
    asks it once per record it serves. ``git grep -n 'session_category('
    src/`` is the check for the callers below; the browser copies named
    after the list are found with ``git grep -nE 'function
    (sessionCategory|category)[(]' src/claude_launcher/web/static/``, which
    matches declarations only — an arrow-function copy needs its own
    pattern. The callers are:

    * ``session_states`` (the ``StateLists`` index rebuild) and the page
      check in ``api`` that compares those lists against it;
    * ``api``'s ``/api/sessions`` rows, the rail, ``in_state`` views and the
      state boards, and the per-record reads in ``beads``, ``category_api``,
      ``category_assign``, ``artifact_inventory``, ``plan_api``,
      ``statsboard`` and ``sysperf``;
    * ``manager``'s transition judgment, and the daemon's background passes —
      ``auto_archive``, ``leader_fault``, ``mesh``, ``observer``,
      ``operators_v2`` and ``ask_nudge`` — with ``cflow2_definition`` and
      ``gate_registry`` asking it as well;
    * ``cli_worktree``, outside the daemon, and ``preview_refs`` reading
      which checkouts a live session can still come back into.

    The partition is also re-derived from the fields in places that never
    call this function. This list is not closed — a change to the partition
    has to be carried to them by hand:
    ``cli_sessions`` (its ``_session_row_state``, for rows of an older
    daemon) and ``rag`` (its ``_session_state``, which writes the
    paused/hold/archived markers out as flags for the search rows). The web
    client keeps its own copies too — ``sessionCategory`` in ``app.js`` and
    again in ``megathread-page.js``, ``category`` in ``hive-page.js`` and in
    ``chart-page.js``, the last an older five-word version that has already
    drifted. Each call reads between one and five of the six fields:
    ``archived_at`` first, ``exited`` for everything else,
    then ``held_at`` and up to ``delayed_at``/``failed_at``/``paused_at``
    along the exited branches (``paused`` and ``killed`` read all five). The
    fields are ``_StateField`` descriptors, so each read goes through
    ``__get__`` (about 76 ns, claunch-tyuio.2.1); a caller walking a registry
    pays those reads per row.
    """
    if getattr(session, "archived_at", None):
        return CATEGORY_ARCHIVED
    if session.exited:
        if getattr(session, "held_at", None):
            if getattr(session, "delayed_at", None):
                return CATEGORY_DELAYED
            return CATEGORY_HOLD
        if getattr(session, "failed_at", None):
            return CATEGORY_FAILED
        return (
            CATEGORY_PAUSED
            if getattr(session, "paused_at", None)
            else CATEGORY_KILLED
        )
    return CATEGORY_RUNNING


#: The restart axis a row carries beside its lifecycle partition
#: (claunch-fa83c.1). The partition answers "what is this record now"; this
#: answers "is it on its way back, and why is it not running" -- a question
#: the partition cannot answer without changing its own words. Nothing here
#: is stored: every value is derived from the state fields and the boot's
#: own reading, so a boot that dies before it restores a record leaves no
#: stale "restarting" behind (a stored marker would -- the writer is the
#: daemon that is going down, and the eraser is the one that may die with it,
#: the reason daemon/restart_wait.py gives its marker a wall-clock deadline).
RESTART_NONE = "none"
#: Ended by the daemon itself for a restart, and the next boot owes it a
#: relaunch: the drain window, between the old daemon's `shutdown_all` and
#: whatever the next boot does with the record.
RESTART_DRAINING = "draining"
#: Waiting in the boot's restore queue (``delayed_at``). The queue's place
#: in line rides beside it as ``restore_queue`` (daemon/restore_queue.py).
RESTART_QUEUED = "queued"
#: A relaunch is in flight right now (``SessionManager.is_waking``).
RESTART_WAKING = "waking"
#: The reboot tried to bring it back and could not: filed failed after a
#: queued relaunch raised (``fail_delayed``), or retired without a marker by
#: a boot that could not relaunch it (restore off, a conversation that cannot
#: be reopened, a relaunch that raised). The ending is real -- the partition
#: is failed or killed -- so this only says a restart is behind it.
RESTART_FAILED = "failed"

#: Every value :func:`restart_state` and :func:`restart_axis` answer.
RESTART_STATES = (
    RESTART_NONE, RESTART_DRAINING, RESTART_QUEUED, RESTART_WAKING,
    RESTART_FAILED,
)


def restart_state(session, *, boot_restoring: bool = False,
                  waking: bool = False, boot_failed: bool = False) -> str:
    """Where ``session`` stands on the restart axis (:data:`RESTART_STATES`).

    ``boot_restoring``, ``waking`` and ``boot_failed`` are the three facts
    the record cannot carry by itself: they belong to the daemon life rather
    than to the record. The caller reads them once per answer (the boot's own
    phase, ``SessionManager.is_waking``, and :attr:`SessionManager.restore_failed`
    -- a pass that failed a relaunch) rather than per row, so a fleet-sized
    walk does not ask the manager anything.

    The partition stays the single answer to "what is this record" -- this
    one only adds why it is not running, and it never reports a record as
    running or ended on its own. That promise is why every branch below is
    tied to a *restart* fact and not to the record's ending: a crash nobody
    asked for (``failed_at`` with no restart behind it) is an ordinary
    failure and stays off the axis, a plain hold woken by hand is a wake and
    stays off it, and an archived record keeps its own mark (a review of
    claunch-fa83c.1 found all three drawn as "restoring"/"restore failed").
    """
    if getattr(session, "archived_at", None):
        # Archived wins over every marker in the partition (session_category
        # reads it first); it must win here too, or the row loses the
        # "archived" word the rail draws it by.
        return RESTART_NONE
    actor = getattr(session, "ended_by", None) or {}
    ended_for_restart = (
        isinstance(actor, dict)
        and actor.get("kind") == "daemon"
        and actor.get("reason") == "restart")
    exited = getattr(session, "exited", False)
    failed = bool(getattr(session, "failed_at", None))
    # ``restore_failed`` is the current pass's list, and the pass clears it
    # only when it starts again: a name that failed an hour ago and was
    # revived since is still on it. The list means "this boot has not
    # relaunched this name" only while this boot is restoring -- after that a
    # stale name must not turn an ordinary later crash or hold into "restore
    # failed". The one exception is a record that still carries
    # ``delayed_at``: an inline restore that raised (``restore_stagger`` off)
    # is retired WITH the registry's delayed_at and never re-queued, so
    # nothing will ever start it -- its queue place is a promise nobody keeps
    # and the failure list is the truth, boot ready or not.
    boot_failed_now = bool(
        boot_failed and (boot_restoring or getattr(session, "delayed_at", None)))
    # An ending comes before a pending relaunch: a record whose relaunch this
    # boot already failed is finished, whatever marker it still carries. Both
    # restart-backed failures land here -- a queued record whose relaunch
    # raised (``fail_delayed``; it clears ``delayed_at`` but keeps
    # ``ended_by``) and one this pass could not relaunch (``boot_failed``,
    # whose record ``_retire`` keeps the registry's ``delayed_at``). The
    # restart fact is the ender or the pass's own list; ``failed_at`` alone
    # is an ordinary crash and stays off the axis.
    if exited and (failed or boot_failed_now) and (ended_for_restart or boot_failed_now):
        return RESTART_FAILED
    # ``delayed_at`` is written only by the boot's restore queue
    # (manager._defer_restore) and by a PTY-host relaunch's own queue, so its
    # presence IS the restart fact: the boot owes this record a relaunch. A
    # hand wake of a plain hold has no delayed_at and never gets here.
    if getattr(session, "delayed_at", None):
        # A relaunch in flight for a queued record is still the queue's work.
        return RESTART_WAKING if waking else RESTART_QUEUED
    if (exited and ended_for_restart
            and not getattr(session, "held_at", None)
            and not getattr(session, "paused_at", None)):
        # The old daemon ended it for a restart. Whether the next boot
        # relaunches it is `restore`'s to say (a definition field, not a
        # record one); while this boot still owes the restore it is draining,
        # and one that keeps no conversation is left as an ordinary ending
        # with no restart behind it.
        sdef = getattr(session, "sdef", None)
        if (boot_restoring
                and bool(getattr(sdef, "restore", True))):
            return RESTART_DRAINING
    return RESTART_NONE


def restart_axis(session, *, boot_restoring: bool = False,
                 waking: bool = False, boot_failed: bool = False,
                 reason: Optional[str] = None) -> Optional[dict]:
    """The row's ``restart`` object, or ``None`` when it is not on the axis.

    ``{"state", "restarting", "will_restore"?}``. ``restarting`` is the
    boolean the operator asked for ("is this unavailable because of a
    restart") -- derived from the state, never stored, so it cannot outlive
    the condition it describes. ``will_restore`` is written only where the
    answer is known from the state (a drain the next boot owes a relaunch),
    because a record cannot promise a relaunch the next boot has not made.
    """
    state = restart_state(session, boot_restoring=boot_restoring,
                          waking=waking, boot_failed=boot_failed)
    if state == RESTART_NONE:
        return None
    row = {"state": state, "restarting": True}
    if state == RESTART_DRAINING:
        # Unknown to this process (the record has not been read yet) or known
        # and awaiting the queue -- both are "the boot still owes it".
        row["will_restore"] = True
    if reason:
        row["reason"] = str(reason)
    return row


#: A positive "a turn is in flight" marker the claude TUI paints into its
#: footer iff a turn is running, and omits when it is awaiting input. The
#: idle heuristic below is built to ignore exactly the rows that move during
#: a turn (the spinner + elapsed/token counter), so without this marker it
#: reads "idle" mid-turn and the status dot goes green while the agent works.
#: The marker is the one signal on those otherwise-ignored rows.
#:
#: VERSION-FRAGILE: this is an upstream UI string and *will* change across
#: claude versions. It is only consulted as an override when the quiescence
#: heuristic already reads idle, and then only on the *footer* row (the
#: bottom of the grid — see :meth:`_claude_turn_in_flight`), so a changed or
#: missing marker — or one that appears only in transcript content — degrades
#: to the old heuristic behaviour, never to a false "busy".
_CLAUDE_TURN_MARKER = "esc to interrupt"

#: Maximum age of a live activity signal or the Claude footer's spinner.
#: Native titles animate throughout a turn; Pi emits a heartbeat every 5s.
#: Expiry prevents a frozen process from retaining a busy status indefinitely.
#: The environment override also applies to the existing footer fallback.
TURN_MARKER_FRESH_FOR = float(
    os.environ.get("CLAUNCH_TURN_MARKER_FRESH_FOR") or 15.0
)


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def lost_output_note(gap: int) -> bytes:
    """The transcript line for output the PTY host's ring no longer had when
    the next daemon re-attached (claunch-xnnct.1)."""
    return f"\r\n[claunch: {gap} bytes lost while the daemon was down]\r\n".encode("utf-8")


def _typing_lock(session) -> asyncio.Lock:
    """The lock one typed input holds from its text to its submitting Enter.

    :meth:`Session.paste` and :meth:`Session.send_keys` write the text, sleep,
    then write the Enter in a separate write. Two writers that each did that
    unlocked could interleave: a peer's session line typed in the gap after a
    delivery's paste joined the delivery's last line and was submitted with it
    (``---hello``), and neither line reached the program as sent
    (claunch-i8aor). The delivery lock does not cover it -- it is held across
    the readiness and keyboard waits, and operator lines do not take it.

    Created on first use rather than in ``__init__`` because both methods are
    also borrowed by test doubles that never run it.
    """
    lock = getattr(session, "_typing_lock_obj", None)
    if lock is None:
        lock = asyncio.Lock()
        session._typing_lock_obj = lock
    return lock


#: How much of a queued message the rail shows. Long enough to tell a cflow
#: nudge from a mesh message from a briefing, short enough that a row stays a
#: row. The message itself is read in the terminal it is going to.
DELIVERY_PREVIEW_CHARS = 90


def _delivery_preview(text: str) -> str:
    """A single line standing for a message that has not been typed yet.

    Machine-generated deliveries open with a header line (``---``, a title,
    ``mesh:``), so the first line alone often says nothing about which one
    this is. The first line that carries words is the one worth showing.
    """
    for line in text.splitlines():
        stripped = line.strip().strip("#").strip()
        if stripped and stripped != "---":
            if len(stripped) > DELIVERY_PREVIEW_CHARS:
                return stripped[:DELIVERY_PREVIEW_CHARS - 1] + "…"
            return stripped
    return ""


def delivery_stamp() -> str:
    """The wall-clock line prefixed to every :meth:`Session.deliver` message.

    Machine-local time with its UTC offset, taken at the moment the paste is
    about to land (so the holds in :meth:`Session.deliver` are already behind
    it). One format, one place: agents and humans reading a transcript date
    an automated delivery from this line, so nothing else should invent its
    own variant of it.
    """
    return datetime.now().astimezone().strftime(
        "[claunch delivered %Y-%m-%d %H:%M:%S %z]"
    )


#: The ``by`` a delivery that finds its session held wakes it with
#: (:func:`_deliver_after_hold`, :meth:`Session.queue_delivery`). The
#: default, ``message``, is not in
#: :data:`~claude_launcher.daemon.manager.AUTOMATIC_WAKES`: a caller that
#: says nothing may be a person's door (a forced QA answer, a rebrief), and
#: the session it wakes keeps :attr:`Session.resumed_by_human`. The daemon's
#: own notices name themselves with :func:`delivery_wake` so a finished run's
#: kill-on-end still ends what they woke (claunch-2ri1b). A context variable
#: and not a parameter of :meth:`Session.deliver`: a queued send runs in a
#: task created inside the caller's context, so the word travels with it,
#: and the many stand-ins for ``deliver``/``queue_delivery`` keep their shape.
_DELIVERY_WAKE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "claunch_delivery_wake", default="message"
)


@contextlib.contextmanager
def delivery_wake(by: str):
    """Deliveries made inside this block wake a held session with ``by``."""
    token = _DELIVERY_WAKE.set(by)
    try:
        yield
    finally:
        _DELIVERY_WAKE.reset(token)


#: True inside the delivery that types a session's opening (onboard.open_with).
#: Every other delivery to a session whose opening is still to come waits for
#: it (:func:`hold_for_opening`), so a mesh message or a run notice that
#: arrives while a create is arranging in the background cannot reach the agent
#: ahead of the instruction it exists for (claunch-6qhv4).
_OPENING_DELIVERY: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "claunch_opening_delivery", default=False
)

#: The longest a delivery waits for a session's opening. Past it the delivery
#: goes ahead: the gate orders messages, it must never drop one.
OPENING_GATE_MAX = 600.0


@contextlib.contextmanager
def opening_delivery():
    """Mark the deliveries made inside this block as the session's opening."""
    token = _OPENING_DELIVERY.set(True)
    try:
        yield
    finally:
        _OPENING_DELIVERY.reset(token)


def hold_for_opening(session) -> asyncio.Event:
    """Make deliveries to ``session`` wait until :func:`release_opening`.

    For a session started before its opening is composed: the create answers
    first and arranges the issue link, the mesh join and the run while the
    program comes up, then types the opening in."""
    gate = asyncio.Event()
    session._opening_gate = gate
    return gate


def release_opening(session) -> None:
    """Let the deliveries :func:`hold_for_opening` held go out. Idempotent."""
    gate = getattr(session, "_opening_gate", None)
    if gate is not None:
        gate.set()


async def _wait_for_opening(session) -> None:
    gate = getattr(session, "_opening_gate", None)
    if gate is None or gate.is_set() or _OPENING_DELIVERY.get():
        return
    try:
        await asyncio.wait_for(gate.wait(), OPENING_GATE_MAX)
    except asyncio.TimeoutError:
        log.warning("delivery to %r went ahead of an opening that never came "
                    "within %.0fs", session.sdef.name, OPENING_GATE_MAX)
        gate.set()


async def _leave_bash_mode(session, reason: str) -> None:
    """Take a composer out of bash mode before typing an automated line.

    A backspace in the empty query is the key that leaves the mode. Escape
    and C-c leave it too, but they also cut off whatever the session is
    doing, and a message must not stop the receiver's turn to be heard
    (claunch-n8tji, s954-rev2's review). Only the empty-query case belongs
    here: while the line still holds text the backspace would delete that
    text instead, so a caller that finds an unsent line either submits it or
    leaves it alone.

    The flag goes with the write, so the next message does not send a second
    exit key into a composer that is already out of the mode (claunch-n8tji.1).
    A plain function rather than a method, like :func:`_deliver_after_hold`:
    the guard tests bind single ``Session`` methods onto a stand-in, and one
    more method to bind is one more thing that stand-in can forget.
    """
    session._bash_mode = False
    log.info(
        "delivery to %r closed bash mode before typing (%s)",
        getattr(getattr(session, "sdef", None), "name", "?"),
        reason,
    )
    await session.write_bytes(b"\x7f")


async def _deliver_after_hold(session, text, **kwargs) -> bool:
    """Resolve the new incarnation before using its readiness and input locks."""
    wake = getattr(session, "wake_on_message", None)
    if not getattr(session, "held_at", None) or wake is None:
        return False
    try:
        current = await wake(session.sdef.name, by=_DELIVERY_WAKE.get())
    except Exception:
        log.exception("message wake of %r failed", session.sdef.name)
        return False
    if current is session or current.exited:
        # Not woken: a pinned hold answers with the held record itself
        # (manager.wake_async), and before its exit is processed that record
        # is not exited -- delivering to it again came straight back here
        # until the stack ran out (claunch-5e0uv).
        return False
    return await current.deliver(text, **kwargs)



def _signallable(session) -> bool:
    """Whether an ending asked of ``session`` now reaches a program: one is
    attached, or the boot is adopting one (:attr:`Session.adopting`)."""
    return session.pty is not None or getattr(session, "adopting", None) is not None


def _creating(session) -> bool:
    """Whether ``session`` is a create in flight: staged, no program yet,
    and the task that staged it still running -- the window a background
    create (claunch-6qhv4) opens between its answer and its spawn. An ending
    asked for here is owed (:attr:`Session._ending_owed`) and delivered once
    :meth:`Session.start` attaches the program (claunch-aatjh); before, it
    was dropped and the program came up anyway."""
    if session.exited or getattr(session, "pty", None) is not None:
        return False
    task = getattr(session, "staged_by", None)
    return task is not None and not task.done()


def _endable(session) -> bool:
    """Whether kill, pause and hold act on ``session`` now: a program to
    signal (:func:`_signallable`), or one still coming (:func:`_creating`)."""
    return _signallable(session) or _creating(session)


def unlaunched(session) -> bool:
    """Whether ``session`` is a staged record nobody is going to launch.

    No PTY, no adoption, and the task that staged it has finished without
    launching or discarding it -- a create that raised past its discard
    (claunch-l4vl0). While that task still runs, the record is a create in
    flight and stays for it. A record no manager staged (no task on it)
    is never this case."""
    if session.exited or getattr(session, "pty", None) is not None:
        return False
    if getattr(session, "adopting", None) is not None:
        return False
    task = getattr(session, "staged_by", None)
    return task is not None and task.done()


def _terminate(session, force: bool) -> None:
    """Signal ``session``'s program, or owe the signal to
    :meth:`Session.adopt` while there is no PTY to signal yet."""
    if session.pty is not None:
        session.pty.terminate(force=force)
    else:
        session._ending_owed = bool(session._ending_owed) or force

#: The attributes :func:`session_category` reads. A write to one of them is
#: what moves a record between partitions, so the write is where a state
#: list is told (claunch-tyuio). Each one is a :class:`_StateField` data
#: descriptor below, so ``object.__setattr__`` finds the descriptor too and
#: the notification cannot be skipped (claunch-tyuio.2.1).
STATE_FIELDS = frozenset({"exited", "archived_at", "paused_at", "held_at",
                          "delayed_at", "failed_at"})


class _StateField:
    """One state attribute; writing it tells the registry's state lists.

    A data descriptor, so the notification rides the attribute itself:
    ``record.exited = True`` and ``object.__setattr__(record, "exited",
    True)`` both reach :meth:`__set__`. The value lives in the record's
    ``__dict__`` (a reader of the dict sees the same thing), and ``default``
    answers before the first write.

    A subclass that needs a different default re-declares the field with it
    (``DeadSession.exited``). A plain class attribute of the same name would
    shadow this descriptor and reopen the silent write;
    ``tests/test_session_state_lists.py`` pins both record types against it.
    """

    __slots__ = ("name", "default")

    def __init__(self, name: str, default=None) -> None:
        self.name = name
        self.default = default

    def __get__(self, record, owner=None):
        if record is None:
            return self
        try:
            return record.__dict__[self.name]
        except KeyError:
            return self.default

    def __set__(self, record, value) -> None:
        record.__dict__[self.name] = value
        hook = record.__dict__.get("_state_hook")
        if hook is not None:
            hook(record)


class _StateNotified:
    """Tells its registry's state lists that a state field moved.

    ``SessionManager`` attaches :meth:`~SessionManager.note_state` to
    ``_state_hook`` when a record enters its registry, so the move happens in
    the attribute write itself: a transition path written later cannot forget
    to report it. The manager also notes the transitions it knows by name
    (each is a no-op when this hook already ran) -- that belt covers a record
    whose hook was never attached, such as one a test built by hand.

    The six state fields are data descriptors (:class:`_StateField`), so a
    write made with ``object.__setattr__`` also reaches this hook; there is
    no write syntax on this class that skips the notification. A record
    whose hook was never attached (built outside a registry) writes the
    value and tells nothing; the state lists then answer from their stale
    filing until the next rebuild, unequally by direction --
    ``daemon/api.py``'s ``_STATE_CHECK_MAX`` gives both.
    """

    #: None until a registry takes the record.
    _state_hook = None

    exited = _StateField("exited", False)
    archived_at = _StateField("archived_at")
    paused_at = _StateField("paused_at")
    held_at = _StateField("held_at")
    delayed_at = _StateField("delayed_at")
    failed_at = _StateField("failed_at")


class Session(_StateNotified):
    """Owns one PTY child; created and torn down by the SessionManager.

    Constructed and *started* in two steps. Between them the session exists —
    it is in the registry, it has a name, it can be joined into a mesh — but
    nothing is running yet and its command line is not fixed. That gap is what
    lets a session be arranged before it runs: its mesh membership and its
    cflow run are settled first, and the opening message they compose is handed
    to the harness as an argument instead of typed into a terminal that may not
    be reading yet (see :meth:`_await_readable`). Only
    :class:`~claude_launcher.daemon.manager.SessionManager` should hold an
    unstarted one.
    """

    #: Set while :meth:`seed_screen_from_log_async` builds the replayed
    #: screen; :meth:`screen_synced` waits on it. A class default, so a
    #: session put together without ``__init__`` (tests do) reads None.
    _seed_done: Optional[asyncio.Event] = None
    #: True while :meth:`_finish` is running, and true once it has finished.
    #: ``_finish`` drains the tail off the loop, so it outlives ``exited``;
    #: the second flag is what :meth:`shutdown` waits on, so "shutdown
    #: returned" means the record was written and the exit hook ran. The
    #: restart guard and archive move the session directory or keep its work
    #: on that promise (claunch-0ephi.6 review). A class default, so a
    #: session put together without ``__init__`` (tests do) reads False.
    _finishing: bool = False
    _finished: bool = False
    #: Set when :meth:`_finish` has completed (see :meth:`_exit_or`). A class
    #: default for the same reason: a session set ``exited`` any other way
    #: has no event and waits by polling, as before.
    _exit_event: Optional[asyncio.Event] = None

    #: The key of the profile's pool this session's last launch handed the
    #: child (``harness.launch_key``), or None when it took none (no pool, a
    #: null-token session, a borrow) or has not launched yet. Kept in memory
    #: rather than in the definition: every launch recomputes it, and what it
    #: answers is "which key was that process on" — a fact about this daemon's
    #: process, not a setting that outlives it. The rail's key modal reads it
    #: (claunch-i985h); the profile's token file cannot answer, because every
    #: launch of the pool writes it. A class default for the same reason as
    #: ``_seed_done``.
    launched_key: Optional[str] = None

    def __init__(
        self,
        sdef: SessionDef,
        *,
        idle_threshold: float,
        scrollback: int,
        created_at: Optional[str] = None,
        last_visited_at: Optional[str] = None,
        last_input_at: Optional[str] = None,
        delivery_hold: bool = False,
        focused_session_scheduling: bool = True,
        background_render_delay: float = 0.05,
        render_budget: Optional[RenderBudget] = None,
    ) -> None:
        self.sdef = sdef
        self.argv: List[str] = []
        self.pty = None
        self.pid: Optional[int] = None
        self._reader: Optional[threading.Thread] = None
        #: The PTY host record :meth:`detach` made (claunch-xnnct.1).
        self.detached_pty: Optional[dict] = None
        self._detaching = False
        #: The saved PTY host record while the boot adopts this session
        #: (claunch-opirg): staged, its screen being built off the loop, not
        #: attached yet. The loop runs meanwhile, so a persist must still
        #: find the host session (:meth:`pty_record`), and an ending asked
        #: for has no PTY to signal yet -- it is owed (:attr:`_ending_owed`)
        #: and :meth:`adopt` delivers it once attached.
        self.adopting: Optional[dict] = None
        #: ``force`` of an ending asked for while :attr:`adopting`, or while
        #: the create that staged this session was still in flight
        #: (:func:`_creating`); None when none was.
        self._ending_owed: Optional[bool] = None
        #: The task that staged this session (SessionManager.stage), which
        #: either launches it or discards it. Once that task is over and no
        #: PTY came, nobody will launch it (:func:`unlaunched`).
        self.staged_by: Optional[asyncio.Task] = None
        #: A resize asked for while :attr:`adopting`, for :meth:`adopt` to
        #: pass to the program once attached.
        self._resize_owed = False
        self.idle_threshold = idle_threshold
        self._scrollback = scrollback
        self.screen = ScreenState(sdef.cols, sdef.rows, history=scrollback)
        # Nobody is attached to a new session: it starts on the background
        # scrollback and grows to the configured one when a viewer focuses it.
        self.screen.set_history_limit(min(scrollback, BACKGROUND_HISTORY))
        entry = harness_registry.get(sdef.harness)
        #: Harness-declared: whether the grid is kept current while nobody is
        #: attached (see ``Harness.background_render``).
        harness_background_render = entry.background_render if entry else True
        #: ``time.monotonic()`` of the last PTY chunk; the idle signal for a
        #: parked (attached-only, unattended) grid, see ``_heuristic_status``.
        self._last_output_mono = 0.0
        #: ``time.monotonic()`` up to which PTY output is taken as the
        #: program's repaint after a resize of an idle session, and does not
        #: move :attr:`_last_output_mono` (claunch-kv2gm, :meth:`resize`).
        self._repaint_until = 0.0
        self._focused_subscribers: Set[object] = set()
        self._focused_session_scheduling = focused_session_scheduling
        self._cpu_background: Optional[bool] = None
        self._feeder = ScreenFeeder(
            self.screen,
            foreground=self.is_focused,
            background_delay=background_render_delay,
            on_overflow=self._on_render_overflow,
            budget=render_budget,
            background_render=harness_background_render,
        )
        self.tracker = IdleTracker()
        #: (monotonic change time, rendered stamp) of the last
        #: :meth:`last_activity_at` answer, so an unchanged screen keeps one
        #: stamp instead of being re-derived against a drifting wall clock.
        self._activity_stamp: Optional[Tuple[float, str]] = None
        #: Compaction-notice scanner (see :mod:`compacting`): fed every pty
        #: chunk in :meth:`_on_output`, read by the dashboard row as the
        #: session's ``compacting`` flag.
        self._compacting = compacting.Detector(sdef.harness, name=lambda: self.sdef.name)
        #: Fault scanner (see :mod:`session_fault`): reads the bottom of the
        #: rendered screen for harness messages that say the account, the
        #: credentials or the service has stopped this session. Read by the
        #: rail poll and the ``session_faults`` MCP tool.
        self._fault = session_fault.Detector(sdef.harness)
        #: Last screen fingerprint the fault scanner was allowed to read (see
        #: :meth:`_sample_loop`); ``None`` before the first scan.
        self._fault_hashes: Optional[Tuple[int, ...]] = None
        self._activity = ActivityDetector(sdef.harness)
        #: Takes ``777;claunch;progress;`` sequences out of the output before
        #: anything renders it (see :mod:`progress`); their bodies go to
        #: :attr:`on_progress`.
        self._progress_filter = progress.OscFilter()
        #: When this session was *first* made, not when this object was.
        #: A relaunch that keeps the name — a daemon restart's restore, a
        #: respawn, a redefine — is the same session continuing, and the
        #: manager hands the old value back in so listings stay in the order
        #: the sessions were actually created (see SessionManager.list).
        self.created_at = created_at or _utcnow()
        self.last_output_at: Optional[str] = None
        #: The last moment a person was *here* — a viewer socket attached to
        #: this session (the web terminal, or ``claunch attach``). Stamped
        #: when the socket opens and again when it closes, so a tab left open
        #: for an hour is a visit that ended an hour later rather than one
        #: that ended the second it began; while a socket is still open,
        #: :meth:`viewers` says so and the reader should trust that over the
        #: stamp. Wall clock rather than monotonic because it is shown to a
        #: human and survives a daemon restart through
        #: :meth:`SessionManager.persist`.
        #:
        #: Carried in on the relaunch paths for the same reason
        #: ``created_at`` is: a restore, a respawn or a redefine is this
        #: session continuing, and starting it over with "never visited"
        #: would quietly wipe the very reading these exist to give.
        self.last_visited_at: Optional[str] = last_visited_at
        #: The last moment a person *typed* here, at a terminal they were
        #: sitting at. Deliberately not ``send-keys`` and not a delivery: the
        #: question this answers is "when did I last say something to this
        #: agent", and a script or another session typing into it is not an
        #: answer to that. The monotonic twin of this
        #: (``_last_terminal_input``) is what the delivery gate reads; this
        #: one exists to be read by a person, and is persisted with the visit.
        self.last_input_at: Optional[str] = last_input_at
        self.exit_code: Optional[int] = None
        self.exited_at: Optional[str] = None
        #: Set by the manager when Windows ended this process at a logoff or
        #: shutdown (manager.ended_by_os): the exit is recorded, but the
        #: record stays one the next boot restores.
        self.ended_by_os = False
        #: Set at the exit when the PTY host went away under the session (it
        #: stopped, or its connection was lost) rather than the program
        #: ending (claunch-hor3b.1). The manager relaunches it, as a restart
        #: without the host would, instead of filing it as failed.
        self.ended_by_host = False
        # Archiving is a retained record's lifecycle marker. A live session
        # always starts outside the archive; respawn therefore clears it by
        # constructing a new Session from the retained definition.
        self.archived_at: Optional[str] = None
        #: The other lifecycle marker: set by :meth:`pause` just before the
        #: child is terminated, so the record this session leaves reads as
        #: *paused* rather than killed. The process side is identical to a
        #: kill (the program is gone; the record stays respawnable) — the
        #: marker exists for the reader, and for the bulk resume that brings
        #: back exactly the ones that were paused. Cleared the same way
        #: ``archived_at`` is: respawn constructs a fresh Session.
        self.paused_at: Optional[str] = None
        #: The hold marker (claunch-5l35i): set by :meth:`hold` just before
        #: the child is terminated. Unlike a pause, a hold is not an ending
        #: of the session, only of its program: the daemon freed the process
        #: of a session nobody was using, and brings it back (respawn with
        #: the pinned conversation) the moment somebody does — a viewer
        #: attaches, a mesh message or a cflow notice arrives. So the exit it
        #: leaves skips the exit hooks (no board sweep, no side-run abort, no
        #: orphan report; :meth:`SessionManager._session_exited`). Cleared by
        #: a respawn (fresh Session), or by a kill of the held record, which
        #: is when those hooks finally run (:meth:`SessionManager.unhold`).
        self.held_at: Optional[str] = None
        #: The pinned-hold marker (claunch-oq0a8), only ever set together with
        #: :attr:`held_at`: a hold no automatic wake ends. A mesh message, a
        #: cflow notice, a timer, a viewer's attach and the restore queue all
        #: leave the record held (their messages are not queued for it); only
        #: a person's explicit wake or respawn brings it back, and the fresh
        #: Session that comes back carries no pin.
        self.hold_pinned_at: Optional[str] = None
        #: The restore-queue marker (claunch-0j6gb.2), only ever set together
        #: with :attr:`held_at` and only on a retired record: the boot's
        #: restore put this session in the queue instead of relaunching it,
        #: and the queue (or the first use, which every hold wake already
        #: covers) brings it back. A live Session never carries it.
        self.delayed_at: Optional[str] = None
        #: The failure marker (claunch-0j6gb.1): set by the manager when the
        #: program ended on its own with a nonzero code — no kill, pause or
        #: hold asked for it. The exit hooks run as for a kill, except the
        #: board sweep: its issue stays in_progress for the respawn, and is
        #: swept when a person settles it by kill, archive or remove
        #: (:meth:`SessionManager.unhold`). Cleared by a respawn.
        self.failed_at: Optional[str] = None
        #: When the board sweep this incarnation's ending owed was made
        #: (:meth:`beads.Board.sweep_many`). Persisted with the record, so a
        #: restart that retires it does not sweep the same ending again
        #: (claunch-fh8u1.2); a respawn starts a new incarnation at None.
        self.swept_at: Optional[str] = None
        #: Set by :meth:`kill` and :meth:`shutdown` just before the child is
        #: signalled: somebody asked for this ending (a person, a parent, the
        #: beads wind-down, kill-on-end, a pause, a redefine or migrate). The exit code cannot say so -- a signalled
        #: harness and one that crashed both leave 2 on Windows -- and the
        #: run event clock tells a parent only about the endings nobody
        #: asked for. In memory only; a respawn constructs a fresh Session.
        self.kill_requested = False
        #: Who ended this incarnation (daemon/actors.py, claunch-o6xws): set
        #: with the request by :meth:`kill`/:meth:`shutdown` callers that
        #: know it, and by the manager's exit funnel for an ending nobody
        #: asked for (``self``) or one the machine caused (``os``). The first
        #: writer wins: a person's kill that starts a wind-down stays the
        #: person's when the wind-down's own kill lands. Persisted with the
        #: record; a respawn constructs a fresh Session at None.
        self.ended_by: Optional[dict] = None
        #: Set by :meth:`SessionManager.respawn` right after this instance is
        #: constructed: a person explicitly asked for this incarnation, as
        #: opposed to :meth:`SessionManager.restore_all` starting it back up
        #: unattended after a daemon restart. A wake the daemon starts on its
        #: own (``manager.AUTOMATIC_WAKES``: the restore queue, a mesh
        #: delivery, a cflow notice) puts it back to False. In memory only, and
        #: deliberately not carried across a respawn's own relaunch or a
        #: restart's — each new incarnation starts False, so the deference
        #: this buys a session (see ``cflow kill-on-end`` in
        #: :mod:`cflow_clock`) lasts only until the daemon that saw the
        #: person's request goes down; the next boot re-judges from
        #: scratch, same as it always did.
        self.resumed_by_human = False
        #: How ``SessionManager._respawned`` brought this incarnation back:
        #: ``respawn`` / ``resume`` (a person), ``held`` (a held session
        #: woken), ``delayed`` (a delayed restore started); None otherwise.
        #: Read by the respawn hooks (``child_restart``, claunch-tb1ux).
        self.relaunch_kind: Optional[str] = None
        #: Epoch seconds when :class:`SessionManager` brought this incarnation
        #: back from an exited record (respawn, wake, resume out of a pause,
        #: hold or kill) or restarted it under a changed definition (a key
        #: switch, a borrow) -- None for a fresh session and for a restore
        #: after a daemon restart. The fault pause leaves the session alone
        #: for a grace after it (``fault_pause.GRACE``, claunch-x9agn). In
        #: memory only.
        self.resumed_at: Optional[float] = None
        self.exited = False
        self._finishing = False
        self._finished = False
        self._exit_event = asyncio.Event()
        self._started_mono = time.monotonic()
        #: Whether the current process was inherited from a surviving PTY host
        #: across a daemon restart: set by :meth:`adopt`, cleared by a fresh
        #: :meth:`start`/:meth:`start_async`. The keep-warm clock trusts this
        #: instance mark rather than the manager's name list, which outlives a
        #: respawn under the same name (claunch-j0ixf.1).
        self.adopted_process = False
        self._subscribers: Set[asyncio.Queue] = set()
        #: The viewer whose resizes reach the PTY (see :meth:`claim_size`).
        self._size_owner: Optional[object] = None
        self._loop = asyncio.get_running_loop()
        #: One writer into the PTY at a time; see :meth:`write_bytes`.
        self._write_lock = asyncio.Lock()
        self._status = STATUS_STARTING
        self._saw_output = False
        #: Latched once the harness has been seen ready to take a message; see
        #: :meth:`_await_readable`.
        self._input_ready = False
        #: Automated deliveries paste a block and then a separate Enter.  A
        #: newly created session can receive its mesh briefing and a cflow
        #: start nudge together; serialising the complete delivery keeps the
        #: two paste/Enter pairs whole and ordered.
        self._delivery_lock = asyncio.Lock()
        self._deferred_deliveries: Set[asyncio.Task] = set()
        #: One record per queued delivery that has not been typed yet, in the
        #: order they will go in. The tasks above are the delivery; this is
        #: the only thing anyone outside can see of it. Everything that comes
        #: through here is cflow's (the clock's reminders and stall pings, the
        #: dashboard's nudges); mesh messages take their own path and are
        #: already published by the queued view. Without it a person who
        #: presses a cflow button has nothing to read between pressing it and
        #: the message appearing in the session minutes later, and no way to
        #: tell a wait from a message that was dropped
        #: (claunch-restart-disconnect-banner-12p2). Not durable: a daemon
        #: restart loses the queue, and this list with it, which is the
        #: truth about the queue rather than a shortcoming of the list.
        self._pending_deliveries: list = []
        self._delivery_seq = 0
        self._deferred_delivery_lock = asyncio.Lock()
        #: Monotonic time a human last typed here (attach/web keystrokes,
        #: ``claunch send-keys``); 0.0 = never. See :meth:`keyboard_busy`.
        self._last_human_input = 0.0
        #: The subset of that which came from a *terminal* someone is sitting
        #: at (attach/web keystroke frames and the web terminal's composing
        #: marks) — never ``send-keys``. What the passthrough itself waits on;
        #: see :meth:`send_keys`.
        self._last_terminal_input = 0.0
        #: Whether characters typed at such a terminal are still sitting in
        #: the composer unsent. Opened and closed by the keys themselves (see
        #: :func:`draft_edit_from_bytes`), never by a timer: a delivery typed
        #: into a half-written line is the corruption all of this exists to
        #: prevent, and the human's own Enter is what says it is safe again.
        self._draft_open = False
        #: Whether the open draft exists only as a composing mark — an IME
        #: syllable or a phone word that lives in the terminal's textarea
        #: and has sent no bytes yet. The composer itself is still empty in
        #: that case, so the hold is a shorter one (:data:`COMPOSING_GUARD`):
        #: a composition abandoned mid-syllable (Esc, focus lost) produces
        #: no closing bytes at all, and DRAFT_GUARD would hold this
        #: session's mail for minutes over a draft that never existed here.
        self._draft_uncommitted = False
        #: What the composer holds, in characters, as far as the keys have
        #: said: +1 per character typed or pasted, -1 per backspace, reset by
        #: a submit or a discard. ``_draft_open`` is set from this whenever
        #: bytes arrive, so a line that was typed and then erased closes the
        #: draft instead of holding the session for DRAFT_GUARD over an empty
        #: composer (claunch-wzx2r). A composing mark opens a draft with this
        #: still at 0 — nothing has reached the composer yet.
        self._draft_chars = 0
        #: The first character a person put into that composer, or ``""``.
        #: One character is all the delivery path needs: Claude Code's bash
        #: mode is a *mode*, opened by a leading ``!`` that never appears in
        #: the query, so after C-u empties the line the mode is still on and
        #: the next paste would be run as a shell script (claunch-n8tji).
        #: Knowing which line was opened that way is what tells the sweep in
        #: :meth:`_deliver` to send the key that leaves the mode, and keeps
        #: that extra key out of harnesses that have no such mode.
        self._draft_head = ""
        #: Whether bash mode is on for the line right now. ``_draft_head``
        #: answers "which line was opened with ``!``", but it is emptied
        #: together with ``_draft_chars``, and a bare ``!`` leaves the query
        #: empty — so the character count cannot answer "is the mode on". This
        #: flag is that answer: set when a fresh line opens with ``!``, cleared
        #: when the line is submitted or when this daemon sends the key that
        #: leaves the mode. :meth:`send_keys` reads it, because a caller that
        #: types text into someone's terminal must not have that text run as a
        #: shell script (claunch-n8tji.1).
        self._bash_mode = False
        #: Bytes of an escape sequence or a UTF-8 character that were cut off
        #: at the end of the last keystroke frame, and when they arrived. They
        #: are read with the next frame's bytes instead of being taken for
        #: keys (see :meth:`_complete_keystroke_frame`).
        self._input_partial = b""
        self._input_partial_at = 0.0
        #: Whether the last keystroke frame ended inside a bracketed paste —
        #: its start marker has arrived and its end marker has not. The marker
        #: and the pasted text can land in different frames, and a newline
        #: read without this is a submit rather than a line break in the
        #: paste (claunch-wzx2r.1). Timed out like :attr:`_input_partial`: a
        #: marker whose body never finishes must not turn a later Enter into
        #: a pasted newline, which would hold this session's mail over a
        #: composer the person did submit.
        self._input_paste = False
        self._input_paste_at = 0.0
        #: A person's standing "don't type anything in here" — set from the
        #: dashboard, not derived from the keyboard. Every hold above is the
        #: daemon *guessing* from timing that now is a bad moment; this one
        #: is somebody saying so, and it does not expire, because a guess
        #: that lapses after five seconds is right and a decision that
        #: lapses after five seconds is broken. Read by the delivery gate
        #: (:meth:`MeshManager._deliver_to`) and reported by the queued view;
        #: cleared by :meth:`set_delivery_hold` and by nothing else.
        #:
        #: Persisted with the session record (:meth:`SessionManager.persist`)
        #: and handed back in here on every relaunch that keeps the name — a
        #: daemon restart's restore, a respawn, a redefine. It used to be kept
        #: in memory on the reading that it means "I am at this keyboard right
        #: now"; that reading is wrong for the case it is actually set in. A
        #: person pins a session shut and walks away, the daemon restarts for
        #: reasons that have nothing to do with them, and the session they had
        #: shut is taking mail again with nothing on screen to say the setting
        #: they made is gone. The automatic holds above still expire on their
        #: own — a guess should lapse; this one is a decision, and a decision
        #: that a restart silently reverses is the failure this fixes.
        self._delivery_hold = bool(delivery_hold)
        #: Called once, with this session, when the child is gone for good —
        #: whatever ended it (see :meth:`_finish`). Set by the manager, which
        #: fans it out to whoever asked (the board sweep in
        #: :mod:`claude_launcher.daemon.beads`). Synchronous: a hook that has
        #: work to do schedules it.
        self.on_exit: Optional[Callable[["Session"], None]] = None
        #: Called before a complete terminal line reaches the child.  The
        #: manager uses the one launcher-relevant command, ``/new``, to
        #: snapshot conversation ownership before the harness creates the
        #: replacement (Codex its rollout, pi its session file). Other
        #: submitted lines are intentionally ignored by the manager.
        self.on_command_submitted: Optional[
            Callable[["Session", str], None]
        ] = None
        self._submitted_lines = _SubmittedLineTracker()
        #: Called with the body of every progress sequence the session wrote
        #: (the bytes after ``777;claunch;progress;``). Set by the manager,
        #: which validates and stores it; called on the event loop.
        self.on_progress: Optional[Callable[["Session", bytes], None]] = None

        session_dir = paths.session_dir(sdef.name)
        session_dir.mkdir(parents=True, exist_ok=True)
        # The session's own scratch space, named to it in ``CLAUNCH_SCRATCH``
        # (see ``harness.build_command``). It is created here so that the
        # variable names a directory that exists from the session's first
        # command, rather than one its first writer has to remember to make.
        paths.session_scratch_dir(sdef.name).mkdir(parents=True, exist_ok=True)
        # Same for the general test directory named in ``CLAUNCH_TEST_DIR``
        # (``pytest_basetemp.session_test_dir``): per-session by name under
        # the test-output root, reaped by the exit reaper with the basetemps.
        # ensure() makes the root too -- pytest would not, and the parent of
        # a first-run root does not exist yet on a fresh host.
        pytest_basetemp.ensure(pytest_basetemp.session_test_dir(sdef.name))
        self._log_path = paths.session_log(sdef.name)
        self._log = open(self._log_path, "ab")
        #: Bytes posted to the loop by the reader thread and not yet consumed
        #: by :meth:`_on_output` (see :data:`INBOUND_MAX`). Shared between
        #: the two threads, hence the lock.
        self._inflight = 0
        self._inflight_lock = threading.Lock()
        self._inbound_overflowing = False
        #: Bytes the reader thread logged but did not post (cumulative).
        self.inbound_dropped_bytes = 0

    def start(self, argv: List[str], env: Dict[str, str], cwd: str) -> None:
        """Spawn the child and begin reading it. Called once, by the manager."""
        self.argv = argv
        self._started_mono = time.monotonic()
        self.adopted_process = False
        spawn_argv, spawn_env = self._spawn_command(argv, env)
        self._attach(pty_backend.spawn(
            spawn_argv,
            env=spawn_env, cwd=cwd, cols=self.sdef.cols, rows=self.sdef.rows,
            name=self.sdef.name,
        ))
        memory_limit.after_spawn(self.pid, self.sdef.name)
        self._deliver_owed_ending()

    def _spawn_command(self, argv: List[str], env: Dict[str, str]):
        """What is spawned for ``argv``: through the reg.exe shim
        (daemon.wsl_hide_reg_exe, WSL), under the session memory hard limit
        (daemon.session_memory_hard_limit_mb, :mod:`.memory_limit`)."""
        return memory_limit.spawn_argv(wsl_reg_stub.spawn_argv(argv), env, self.sdef.name)

    async def start_async(
        self, argv: List[str], env: Dict[str, str], cwd: str
    ) -> None:
        """:meth:`start`, with the spawn on a worker thread.

        Creating the process and its pseudo console took 250-350 ms per
        session on this machine, all of it on the event loop and so every
        socket's (claunch-y9ax9.1). The native part of that releases the GIL
        -- measured: a busy thread beside the spawn never waited longer than
        16 ms -- so a thread is enough to take it off the loop. Callers
        already see a staged session with no ``pty`` while an HTTP handler
        awaits between staging and launch, and every writer checks for it.
        """
        self.argv = argv
        self._started_mono = time.monotonic()
        self.adopted_process = False
        # ``self.argv`` stays the command the session asked for; only the
        # spawn goes through the reg.exe shim (daemon.wsl_hide_reg_exe, WSL).
        spawn_argv, spawn_env = self._spawn_command(argv, env)
        self._attach(await asyncio.to_thread(
            pty_backend.spawn,
            spawn_argv,
            env=spawn_env, cwd=cwd, cols=self.sdef.cols, rows=self.sdef.rows,
            name=self.sdef.name,
        ))
        memory_limit.after_spawn(self.pid, self.sdef.name)
        self._deliver_owed_ending()

    def adopt(
        self, handle, replay: bytes, reply: dict, saved: dict,
        screen: Optional[ScreenState] = None,
    ) -> None:
        """Take over a session the PTY host kept across a daemon restart
        (claunch-xnnct.1) instead of starting a program.

        ``handle`` is the re-attached :class:`ptyhost.client.RemotePty`,
        ``replay``/``reply`` what ``attach`` returned, ``saved`` the ``pty``
        record the previous daemon persisted. With a saved ``seq`` the log
        ends exactly where the replay begins: the screen is rebuilt from the
        log's tail as the program left it -- its grid on screen and the modes
        it asserted, which :meth:`seed_screen_from_log` drops for a program
        that is gone -- and the replay is appended to the log and fed on top.
        Without one (the previous daemon did not get to detach, a crash or a
        kill) where the log ends is not known: the screen is the host's ring
        alone and the log is left as it is, so it can miss what the program
        wrote between the crash and now.

        ``screen`` is that rebuilt screen when the caller already made it
        with :meth:`adopted_screen` -- the boot does, on a worker thread
        (claunch-opirg) -- and is built here otherwise. It must be built
        before the replay is appended below: the tail it reads ends where
        the replay begins.

        The replay is not fed to the activity or compaction scanners: it is
        old output, and the clocks those drive must not read it as new.
        """
        if screen is None:
            screen = self.adopted_screen(
                replay, saved, self.screen.cols, self.screen.rows,
                self.screen.history_limit,
            )
        self.argv = list(saved.get("argv") or [])
        self._started_mono = time.monotonic()
        self.adopted_process = True
        gap = int(reply.get("gap") or 0)
        if saved.get("seq") is not None:
            if gap:
                self._append_log(lost_output_note(gap))
            if replay:
                self._append_log(replay)
        self.screen.adopt(screen)
        # The program is running and has drawn; it is not STARTING, and it
        # took input before the restart.
        self._saw_output = True
        self._input_ready = True
        self._last_output_mono = time.monotonic()
        self.adopting = None
        self._attach(handle)
        if self._resize_owed:
            self._resize_owed = False
            self.pty.resize(self.sdef.cols, self.sdef.rows)
        self._deliver_owed_ending()

    def _deliver_owed_ending(self) -> None:
        """Signal the ending asked for before the program was attached --
        while the boot adopted it, or while its create was still in flight
        (:func:`_creating`) -- so the exit reads as that kill, pause or hold."""
        owed, self._ending_owed = self._ending_owed, None
        if owed is not None:
            self.pty.terminate(force=owed)

    async def _until_adopted(self, timeout: float = 30.0) -> None:
        """Wait while the boot adopts this session (:attr:`adopting`): a
        writer that reaches it between its stage and its attach is held for
        the attach (a fraction of a second) instead of told it has exited."""
        deadline = time.monotonic() + timeout
        while (self.pty is None and getattr(self, "adopting", None) is not None
               and not self.exited and time.monotonic() < deadline):
            await asyncio.sleep(0.02)

    def adopted_screen(
        self, replay: bytes, saved: dict, cols: int, rows: int, limit: int
    ) -> ScreenState:
        """The screen :meth:`adopt` takes over, built apart from the
        session's own.

        Safe on a worker thread: it reads the log and fills a screen of its
        own, and touches nothing the loop holds (``cols``/``rows``/``limit``
        are read off the session's screen by the caller, on the loop). The
        log it reads is not written meanwhile: the session is not attached
        yet, so nothing reads its program, and :meth:`adopt` appends the
        replay only after this returns. The
        pyte work is the boot's largest part -- 0.3s a session, 59.1s of a
        112.1s restore of 162 sessions on 2026-10-28 (claunch-opirg) -- and
        off the loop the loop serves everything else meanwhile.
        """
        screen = ScreenState(cols, rows, history=self._scrollback)
        screen.set_history_limit(limit)
        if saved.get("seq") is not None:
            tail = self._replay_tail()
            if tail:
                screen.feed(tail)
            screen.apply_modes(saved.get("modes") or {})
        if replay:
            screen.feed(replay)
        return screen

    async def detach(self, timeout: float = 5.0) -> Optional[dict]:
        """Let go of a session that runs in the PTY host, leaving it running
        (a daemon restart that keeps sessions, claunch-xnnct.1).

        Stops the reader once it has logged every chunk routed to it, so the
        returned record's ``seq`` is exactly where the log ends; the next
        daemon passes it to :meth:`adopt`. None when the session is not one
        the host keeps (a local PTY, exited) -- the caller ends it instead.
        """
        pty = self.pty
        if self.exited or pty is None or not callable(getattr(pty, "detach", None)):
            return None
        Session._attach_drop(self)
        pending = tuple(self._deferred_deliveries)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._detaching = True
        # The sampler goes first: a detached RemotePty answers isalive()
        # False, and a sampler tick while the reader is joined below would
        # file the still-running program as exited (its liveness poll).
        sampler = getattr(self, "_sampler", None)
        if sampler is not None:
            sampler.cancel()
        pty.detach()
        reader = self._reader
        if reader is not None:
            await asyncio.to_thread(reader.join, timeout)
            if reader.is_alive():
                log.warning("session %r: reader did not stop in %.0fs; its log may "
                            "repeat some output after the restart", self.sdef.name, timeout)
        self._feeder.close()
        try:
            self._log.close()
        except OSError:
            pass
        self.detached_pty = {
            "sid": pty.sid, "pid": pty.pid, "seq": pty.seq,
            "modes": self.screen.modes(), "argv": list(self.argv),
        }
        return self.detached_pty

    def pty_record(self) -> Optional[dict]:
        """What :meth:`SessionManager.persist` keeps about this session's
        PTY host session: the detach record once detached; before that the
        sid and pid alone, so a daemon that dies without detaching still
        lets the next one find the session (without a ``seq``)."""
        detached = self.detached_pty
        if detached is not None:
            return detached
        if self.adopting is not None:
            return dict(self.adopting)
        pty = self.pty
        sid = getattr(pty, "sid", None)
        if self.exited or sid is None or not callable(getattr(pty, "detach", None)):
            return None
        return {"sid": sid, "pid": pty.pid, "argv": list(self.argv)}

    def _attach(self, pty) -> None:
        self.pty = pty
        self.pid = self.pty.pid
        self._apply_cpu_priority()

        # A dedicated *daemon* thread, NOT the loop's default executor: at
        # daemon exit asyncio joins executor threads, and a reader stuck in a
        # blocking ConPTY read would hold the whole process (and its singleton
        # lock) hostage. A daemon thread can never block interpreter exit.
        self._reader = threading.Thread(
            target=self._read_pump, name=f"pty-read-{self.sdef.name}", daemon=True
        )
        self._reader.start()
        self._sampler = self._loop.create_task(self._sample_loop())

    # ------------------------------------------------------------------ #
    # output pipeline (reader thread -> loop)
    # ------------------------------------------------------------------ #
    def _read_pump(self) -> None:  # runs on the reader thread
        try:
            while True:
                chunk = self.pty.read()
                if not chunk:
                    break
                # The transcript is written here, on this thread, before the
                # loop hears of the chunk: disk I/O per chunk was 90% of what
                # the loop did per callback, and the loop is the one resource
                # every session shares. ``self._log`` is this thread's alone
                # until EOF (``_finish`` closes it after ``_on_eof``, which is
                # posted below, after the last write).
                self._append_log(chunk)
                self._post_output(chunk)
            self._loop.call_soon_threadsafe(self._on_eof)
        except RuntimeError:
            pass  # event loop already closed (daemon teardown)

    def _post_output(self, chunk: bytes) -> None:  # runs on the reader thread
        """Hand ``chunk`` to the loop, unless the loop is already behind by
        :data:`INBOUND_MAX` bytes of this session's output -- then it is
        logged only, and the owner is told once per episode."""
        with self._inflight_lock:
            over = self._inflight >= INBOUND_MAX
            if over:
                self.inbound_dropped_bytes += len(chunk)
                first = not self._inbound_overflowing
                self._inbound_overflowing = True
            else:
                self._inflight += len(chunk)
        if over:
            if first:
                self._loop.call_soon_threadsafe(self._on_input_overflow)
            return
        self._loop.call_soon_threadsafe(self._on_output, chunk)

    def _on_input_overflow(self) -> None:
        """The loop fell :data:`INBOUND_MAX` behind this session's output."""
        log.warning(
            "session %r writes faster than the loop takes it: output is being "
            "logged but not rendered or broadcast until the loop catches up "
            "(inbound cap %d)",
            self.sdef.name, INBOUND_MAX,
        )
        try:
            self.notify(
                "output arrives faster than the daemon can take it; the screen "
                "is skipping ahead (the log has everything)",
                ttl=30, level="warn",
            )
        except Exception:  # a notice must never break the output path
            log.debug("inbound overflow notice for %r failed", self.sdef.name, exc_info=True)

    def _on_render_overflow(self, dropped: int) -> None:
        """The render queue hit its cap and shed its oldest bytes.

        Once per overflow episode (see ``ScreenFeeder.submit``). The
        transcript on disk is complete; only the live grid skipped ahead.
        Logged at WARNING so the outage trail names the session, and shown
        to whoever is watching it — the person at the terminal is the one
        who would otherwise wonder why the screen jumped.
        """
        log.warning(
            "session %r writes faster than it renders: dropped %d unrendered "
            "bytes (queue cap %d); the transcript log is unaffected",
            self.sdef.name, dropped, self._feeder._max_pending,
        )
        try:
            self.notify(
                f"output arrives faster than it can be rendered; {dropped} "
                "bytes skipped on screen (the log has them)",
                ttl=30, level="warn",
            )
        except Exception:  # a notice must never break the output path
            log.debug("overflow notice for %r failed", self.sdef.name, exc_info=True)

    def _on_output(self, chunk: bytes) -> None:
        with self._inflight_lock:
            self._inflight = max(0, self._inflight - len(chunk))
            # Half-way back is the hysteresis: one more post is not a new
            # episode, but the reader must not flap on every byte either.
            if self._inbound_overflowing and self._inflight <= INBOUND_MAX // 2:
                self._inbound_overflowing = False
        if self.exited:
            return
        # Progress sequences are for the daemon, not for any screen: taken
        # out here, before the renderer and the viewers see the chunk -- and
        # before the output clocks below, so a publish alone never reads as
        # output: it must not move busy/idle, idle_since or STARTING (an
        # unattended pi judges idle from ``_last_output_mono`` alone).
        chunk, bodies = self._progress_filter.feed(chunk)
        if bodies and self.on_progress is not None:
            for body in bodies:
                try:
                    self.on_progress(self, body)
                except Exception:  # a bad publish must never break output
                    log.debug("progress from %r dropped", self.sdef.name, exc_info=True)
        if not chunk:
            return
        self._saw_output = True
        self.last_output_at = _utcnow()
        now = time.monotonic()
        if now > self._repaint_until:
            self._last_output_mono = now
        # Queued, not rendered here: pyte is CPU-bound and this runs on the
        # event loop, where a flooding session used to stall accept() (see
        # ScreenFeeder). Logging and the viewer broadcast stay inline — both
        # are cheap, and attached terminals must not lag behind the PTY.
        prev_alt = self.screen.alt_screen
        prev_mouse = self.screen.mouse_tracking
        self._feeder.submit(chunk)
        # ScreenFeeder.submit runs the mode tracker synchronously — only the
        # render is deferred — so alt_screen is already current right here.
        new_alt = self.screen.alt_screen
        new_mouse = self.screen.mouse_tracking
        # The transcript was already written by the reader thread
        # (``_read_pump``); nothing touches ``self._log`` on the loop.
        # The compaction notice rides the same stream the log does; scanning
        # here (and nowhere shown to the user) is what lets the dashboard
        # label a compacting session without asking the screen to.
        self._compacting.feed(chunk)
        self._activity.feed(chunk)
        self._broadcast(("data", chunk))
        if new_alt != prev_alt:
            # The program entered or left the alternate screen. Queued after
            # the data frame that carried the mode change: live viewers learn
            # the new buffer after their xterm has consumed the escape, and a
            # viewer scrolled back into history is unfrozen against this.
            self._broadcast(("buffer", new_alt))
        if new_mouse != prev_mouse:
            # The program took the mouse, or gave it back. Queued after the
            # data frame for the same reason: the viewer's own terminal learns
            # the mode from the bytes, and this frame only tells the *page*
            # whose wheel it is now — which affordance to show, and whether
            # the daemon still owes this socket a scrollback.
            self._broadcast(("mouse", new_mouse))

    def seed_screen_from_log(self) -> None:
        """Give a restored session back the scrollback its predecessor had.

        The daemon's pyte history is the only scrollback the web terminal has
        — the browser's xterm is built with ``scrollback: 0`` because a viewer
        that just attached has nothing in it, so the wheel is served entirely
        by :meth:`ScreenState.repaint_sequence` windowing over this history.
        A restart used to start that history at nothing: the relaunched
        session got a brand-new :class:`ScreenState` and nobody replayed the
        log into it, so the wheel had nothing to scroll while megabytes of it
        sat on disk. (``DeadSession`` has replayed its log all along, which is
        why an *exited* record could be scrolled and a restored one could not.)

        The tail is replayed, the grid it ends on is rolled up into history
        (the program that drew it is gone), and the modes it asserted are
        dropped — see :meth:`ScreenState.forget_modes`. Called before the
        harness is started, so the first bytes of the new program land on a
        blank grid with the old lines behind it.
        """
        data = self._replay_tail()
        if data:
            self._replay_into(self.screen, data)

    async def seed_screen_from_log_async(self) -> None:
        """:meth:`seed_screen_from_log` with the replay off the event loop.

        The replay is pure-Python pyte work, a quarter of a second or more
        per session, and a restart relaunches its sessions one after another
        on the loop -- every socket waited (claunch-7l7b7). Here it is fed
        into a screen of its own on a worker thread and handed over with
        :meth:`ScreenState.adopt`, so the session's screen object, which the
        feeder and every reader hold, is never touched from the thread.

        Until the hand-over the session's grid is the blank one it would be
        left with anyway (the replay rolls its grid into history), so the
        status heuristics read the same thing either way; the readers of the
        history -- a capture, an attaching viewer's repaint -- go through
        :meth:`screen_synced`, which waits for this to finish.
        """
        done = self._seed_done = asyncio.Event()
        try:
            limit = self.screen.history_limit
            cols, rows = self.screen.cols, self.screen.rows
            built = await asyncio.to_thread(
                self._replayed_screen, cols, rows, limit
            )
            if built is not None:
                self.screen.adopt(built)
        finally:
            done.set()

    def _replayed_screen(
        self, cols: int, rows: int, limit: int
    ) -> Optional[ScreenState]:
        data = self._replay_tail()
        if not data:
            return None
        screen = ScreenState(cols, rows, history=self._scrollback)
        screen.set_history_limit(limit)
        self._replay_into(screen, data, yield_gil=True)
        return screen

    def _replay_tail(self) -> bytes:
        path = paths.session_log(self.sdef.name)
        try:
            size = path.stat().st_size
            with open(path, "rb") as fh:
                if size > REPLAY_TAIL_BYTES:
                    fh.seek(size - REPLAY_TAIL_BYTES)
                return fh.read()
        except OSError:
            return b""  # no log (or unreadable): an empty screen is honest enough

    def _replay_into(
        self, screen: ScreenState, data: bytes, *, yield_gil: bool = False
    ) -> None:
        # Slice by slice, like ScreenFeeder: pyte raises on a sequence it
        # parses but cannot dispatch, and one such sequence in the log must
        # cost its slice, not the respawn of the whole session.
        errors = 0
        for at in range(0, len(data), REPLAY_SLICE_BYTES):
            chunk = data[at:at + REPLAY_SLICE_BYTES]
            try:
                screen.feed(chunk)
            except Exception:  # noqa: BLE001 — see above
                errors += 1
                if errors == 1:
                    log.warning("session %s: screen replay error (slice of %d "
                                "bytes dropped)", self.sdef.name, len(chunk),
                                exc_info=True)
            if yield_gil:
                time.sleep(0)  # hand the GIL to the loop between slices
        screen.scroll_grid_into_history()
        screen.forget_modes()

    async def screen_synced(self) -> None:
        """Wait for the grid to catch up with the bytes received so far.

        For the readers that must be exact rather than merely current — a
        capture, the repaint an attaching viewer gets. That includes a
        restored session's replayed scrollback still being built off the
        loop (:meth:`seed_screen_from_log_async`).
        """
        seeding = self._seed_done
        if seeding is not None:
            await seeding.wait()
        await self._render_parked_tail_async()
        await self._feeder.drained()

    @property
    def background_render(self) -> bool:
        """Whether the grid is kept current while nobody is attached: the
        harness declares it (``Harness.background_render``) and the daemon's
        background render budget is not 0 (``daemon.background_render_budget_kib``,
        applied live by :meth:`apply_background_render`). False means the grid
        is parked: output is queued as a bounded tail and rendered when a
        viewer arrives, a capture reads it, or the budget is raised again.
        Every place that trusts line hashes of the grid asks this."""
        feeder = self.__dict__.get("_feeder")  # test doubles skip __init__
        if feeder is None:
            return self.__dict__.get("_harness_background_render", True)
        return feeder.renders_in_background

    @background_render.setter
    def background_render(self, value: bool) -> None:
        self.__dict__["_harness_background_render"] = bool(value)
        feeder = self.__dict__.get("_feeder")
        if feeder is not None:
            feeder.background_render = bool(value)

    def apply_background_render(self, delay: float) -> None:
        """Take a changed ``background_render_delay`` / budget (the shared
        :class:`RenderBudget` was already updated) without a restart: re-pace
        the feeder, and restart the pump if a parked tail can render again.

        Nothing is woken while the budget is off and nobody is attached: the
        pump renders one slice before it checks whether it may keep going, so
        a wake here would render a slice for every session that has output
        pending each time the setting is saved as 0."""
        self._feeder.set_background_delay(delay)
        if self._feeder.renders_in_background or self.is_focused():
            self._feeder.wake()

    def _render_parked_tail(self) -> None:
        """An attached-only harness (``background_render: false``) parks its
        output while nobody is looking; a capture is somebody looking. The
        tail is bounded (BACKGROUND_PENDING_MAX), so this is one short
        synchronous render, not the per-byte cost the flag switches off.

        Synchronous callers only; on the event loop use
        :meth:`_render_parked_tail_async`, which renders the tail on the
        render pool a slice at a time (claunch-0ephi.6).
        """
        if not self.background_render and not self.is_focused():
            self._feeder.drain_now()

    async def _render_parked_tail_async(self) -> None:
        """:meth:`_render_parked_tail` for :meth:`screen_synced` on the loop."""
        if not self.background_render and not self.is_focused():
            await self._feeder.drain_now_async()

    def _append_log(self, chunk: bytes) -> None:
        try:
            if self._log.tell() > LOG_MAX_BYTES:
                self._log.close()
                backup = self._log_path.with_suffix(".log.1")
                if backup.exists():
                    backup.unlink()
                self._log_path.rename(backup)
                self._log = open(self._log_path, "ab")
            self._log.write(chunk)
            self._log.flush()
        except OSError:
            pass

    def append_wal(self, text: str) -> bool:
        """Durably append one block to this session's own transcript.

        The record-before-end act for a session the daemon is about to end:
        the ending must survive the termination, so the block is written
        through an append handle of its own and flushed, and a write that
        could not be made durable is reported as failure — the caller is
        forbidden to end the session behind a record that did not land.

        Opened fresh rather than through the pump's ``self._log`` because the
        callers (the run-event clock's scan) run on a different thread than
        the session's reader task; two threads sharing one buffered file
        object is the interleaving this avoids. ``self._log_path`` is the
        live transcript either way — rotation re-targets it, never renames
        the archive over it.
        """
        if self.exited:
            return False
        try:
            with self._log_path.open("ab") as log:
                log.write(text.encode("utf-8"))
                log.flush()
            return True
        except OSError:
            return False

    def _on_eof(self) -> None:
        if self.exited or self._detaching:
            # A detach ends the reader without the program ending.
            return
        # The drain renders the tail off the loop, so the rest of the finish
        # waits on a task rather than running inside this callback.
        self._loop.create_task(self._finish())

    async def _finish(self) -> None:
        if self.exited:
            # Two paths reach here (reader EOF and the sampler's liveness
            # net); the drain below now yields, so the second one can arrive
            # while the first is still finishing.
            return
        try:
            # The head reaps the child and stamps the exit. It is one of the
            # two halves of a finish (claunch-iufs8.2): the teardown below is
            # separate, so a failure here -- the clock, ``pty.reap``, the
            # attach drop -- no longer skips the log close, the meta record
            # and the exit broadcast with it. Both halves sit inside their own
            # try, and the finally sets the flags whether either half failed
            # (claunch-iufs8: whoever waits on them -- shutdown, the restart
            # guard, archive -- waits without a bound otherwise).
            self._finishing = True
            self.exited = True
            Session._attach_drop(self)
            for task in self._deferred_deliveries:
                task.cancel()
            reap = getattr(self.pty, "reap", None)
            self.exit_code = reap() if reap is not None else self.pty.exit_code()
            self.ended_by_host = bool(getattr(self.pty, "host_ended", False))
            self.exited_at = _utcnow()
            self._status = STATUS_EXITED
        except Exception:  # the teardown must still run
            log.exception("finish head of %r failed", self.sdef.name)
        try:
            await self._teardown_after_exit()
        except Exception:  # a finish that fails must still set the flags below
            log.exception("finish of %r failed", self.sdef.name)
        finally:
            # Only now is the exit over: ``exited`` goes up when the program
            # is gone, but the record, the closed log and the exit hook are
            # this block's. Whoever waits on ``_finished`` (shutdown, and
            # through it the restart guard and archive) must not run until
            # then (claunch-0ephi.6 review).
            self._finished = True
            if self._exit_event is not None:
                self._exit_event.set()

    async def _teardown_after_exit(self) -> None:
        """The second half of a finish: the tail, the record and the hook.

        Split from the head (claunch-iufs8.2) so that a reap or a clock that
        raises no longer skips the teardown. Every step here is guarded on its
        own (claunch-iufs8.2.1): a record write, an exit broadcast or a pty
        close that raises used to skip the steps after it -- including the
        hook that tells the manager the session is gone. A guard logs and
        moves on, because a session whose record or socket is broken still
        has to end.
        """
        # The last words of a session are the ones somebody reads
        # afterwards, so the queue is rendered out rather than dropped
        # with the pump — on the render pool, a slice at a time
        # (claunch-0ephi.6: draining a whole tail inline was one of the
        # event loop's multi-second bursts).
        try:
            await self._feeder.drain_now_async()
        except Exception:
            log.exception("tail drain of %r failed", self.sdef.name)
        try:
            self._feeder.close()
        except Exception:
            log.exception("tail close of %r failed", self.sdef.name)
        if self._sampler:
            try:
                self._sampler.cancel()
            except Exception:
                log.exception("sampler cancel of %r failed", self.sdef.name)
        try:
            self._log.close()
        except OSError:
            pass
        except Exception:
            log.exception("log close of %r failed", self.sdef.name)
        try:
            self._stamp_missing_exit()
        except Exception:
            log.exception("exit stamp of %r failed", self.sdef.name)
        try:
            await self._await_missing_exit_code()
        except Exception:
            log.exception("exit code wait of %r failed", self.sdef.name)
        try:
            self._write_meta()
        except Exception:
            log.exception("meta record of %r failed", self.sdef.name)
        try:
            self._broadcast(("exit", self.exit_code))
        except Exception:
            log.exception("exit broadcast of %r failed", self.sdef.name)
        try:
            self.pty.close()
        except Exception:
            log.exception("pty close of %r failed", self.sdef.name)
        if self.on_exit is not None:
            try:
                self.on_exit(self)
            except Exception:  # a hook must never break the exit itself
                log.exception("on_exit hook for %r failed", self.sdef.name)

    def _stamp_missing_exit(self) -> None:
        """Fill what a failed head step left empty before the record is written.

        ``exit_code`` and ``exited_at`` come from the head; if reap or the
        clock raised there, writing the record as-is would archive a session
        with no exit at all (claunch-iufs8.2). The fallbacks are best-effort
        and stay guarded -- a record with a missing field is still better than
        no record, which is what the head's failure used to cost.
        """
        if self.exited_at is None:
            try:
                self.exited_at = _utcnow()
            except Exception:
                log.exception("exit stamp of %r failed", self.sdef.name)
        if self.exit_code is None:
            code = getattr(self.pty, "exit_code", None)
            if code is not None:
                try:
                    self.exit_code = code()
                except Exception:
                    log.exception("exit code of %r failed", self.sdef.name)
        if self._status != STATUS_EXITED:
            self._status = STATUS_EXITED

    async def _await_missing_exit_code(self) -> None:
        """Poll for an exit code the stamp could not read yet, bounded.

        ``_stamp_missing_exit`` falls back to ``pty.exit_code()``, a bare
        poll. EOF on the master comes a moment before the kernel has a status
        to collect (claunch-0j6gb.1) -- the moment ``reap`` waits out -- so
        right after a reap that raised, that poll can read None for a child
        that is still exiting, and under load it did: meta.json was written
        with no exit code (claunch-hc19g). Wait the reap's own bound
        (``pty_backend.REAP_TIMEOUT``) on the loop, not blocking it. A child
        still not collected after that stays None: an unknown code is
        recorded as unknown rather than as a made-up one.
        """
        if self.exit_code is not None:
            return
        poll = getattr(self.pty, "exit_code", None)
        if poll is None:
            return
        deadline = time.monotonic() + pty_backend.REAP_TIMEOUT
        while True:
            code = poll()
            if code is not None:
                self.exit_code = code
                return
            left = deadline - time.monotonic()
            if left <= 0:
                log.warning("exit code of %r unknown: the child was not collected "
                            "within %.1fs", self.sdef.name, pty_backend.REAP_TIMEOUT)
                return
            await asyncio.sleep(min(0.02, left))

    def _write_meta(self) -> None:
        meta = {
            "name": self.sdef.name,
            "argv": self.argv,
            "created_at": self.created_at,
            "exited_at": self.exited_at,
            "exit_code": self.exit_code,
        }
        try:
            path = paths.session_dir(self.sdef.name).joinpath("meta.json")
            with atomic.scratch(path) as tmp:
                tmp.write_text(json.dumps(meta, indent=2), encoding="utf-8")
                atomic.replace(tmp, path)
        except OSError:
            pass

    # ------------------------------------------------------------------ #
    # idle sampling
    # ------------------------------------------------------------------ #
    async def _sample_loop(self) -> None:
        try:
            while not self.exited:
                await asyncio.sleep(SAMPLE_INTERVAL)
                if self.exited:
                    break
                hashes = self.screen.line_hashes()
                self.tracker.sample(hashes, time.monotonic())
                # Fault messages are read off the bottom of the rendered
                # screen (see :mod:`session_fault`). Only a screen that
                # moved can carry a new one, and the fingerprint is
                # remembered only when the scan was actually allowed to
                # run, so a throttled scan is retried on the next sample.
                # The catalogue match runs on a worker thread
                # (claunch-0ephi.20); the read and the record stay here.
                if hashes != self._fault_hashes and await self._fault.scan(self.screen):
                    self._fault_hashes = hashes
                new = self._compute_status(self.idle_threshold)
                if new != self._status:
                    self._status = new
                    self._broadcast(("state", new))
                # ConPTY can delay reader EOF past child exit; poll liveness
                # as a safety net.
                if not self._detaching and not self.pty.isalive():
                    await self._finish()
                    break
        except asyncio.CancelledError:
            pass

    def _heuristic_status(self, threshold: float) -> str:
        """Quiescence-based status from the idle tracker alone.

        STARTING before any output, IDLE once non-animated content has been
        still past ``threshold``, BUSY otherwise. This is the fallback when no
        positive turn-marker is on screen, and the readiness check for
        delivery (:meth:`_await_readable`): it answers "is the TUI settled",
        not "is a turn in flight" — a freshly started session that has not
        begun a turn is settled even if claude has not painted its footer yet,
        so delivery-to-a-starting-session must not depend on the marker.
        """
        if self.exited:
            return STATUS_EXITED
        if not self._saw_output:
            return STATUS_STARTING
        if not self.background_render and not self.is_focused():
            # The grid is parked (attached-only harness, nobody attached), so
            # its line hashes say nothing. Output timing is the signal: a
            # program that has written nothing for ``threshold`` is settled.
            # Animations while idle would read as busy here; that is the
            # trade the harness declaration makes.
            since = time.monotonic() - self._last_output_mono
            return STATUS_IDLE if since >= threshold else STATUS_BUSY
        idle_for = self.tracker.idle_for(time.monotonic())
        if idle_for is not None and idle_for >= threshold:
            return STATUS_IDLE
        return STATUS_BUSY

    def _claude_turn_in_flight(self) -> bool:
        """True iff the claude *footer* carries a *live* in-turn marker.

        The marker is an ordinary English phrase, so it legitimately appears
        in transcript content — a commit subject, a quoted docstring, this
        very marker's documentation. Only the footer row counts, and the
        footer is the bottom row of claude's TUI (verified on live panes);
        a phrase anywhere above it is content, not a turn, and must never pin
        a genuinely idle session "busy" forever. :meth:`ScreenState.bottom_line`
        reads exactly that row without materializing the whole grid.

        Presence is not enough: a crashed or dead claude leaves that same
        phrase frozen on its last frame. So a footer hit is trusted only
        while the turn's own animation is still moving — see
        :meth:`_turn_marker_fresh`. A stale marker degrades to the heuristic
        like a missing one: never to a false "busy".

        Only meaningful for the claude harness, and only consulted when the
        quiescence heuristic already reads idle — the one case where the
        marker changes the answer. Never let a missing marker alone mean
        busy, and never apply this to a non-claude harness: both fall back to
        :meth:`_heuristic_status`. See :data:`_CLAUDE_TURN_MARKER` for the
        version-fragility caveat (a claude version that moves the footer off
        the bottom row silently degrades to the heuristic — never to a false
        "busy").
        """
        if self.sdef.harness != CLAUDE_HARNESS:
            return False
        if _CLAUDE_TURN_MARKER not in self.screen.bottom_line():
            return False
        return self._turn_marker_fresh()

    def _turn_marker_fresh(self) -> bool:
        """Whether the marker on screen is from a *live* turn, not a fossil.

        A genuine turn animates one row above the footer region: the spinner
        and elapsed-time/token counter spin there. A TUI that died or wedged
        mid-turn leaves the same ``esc to interrupt`` text frozen on its last
        frame — and that frame's marker must NOT keep a dead session reading
        busy forever (see the exited panes that still carry the phrase).

        We must NOT ask "did the footer row change": the footer is static for
        long stretches in a *genuinely idle* session too (a held cflow prompt,
        a context-low notice), so a frozen footer would misread a live,
        awaiting-input session. The discriminating signal is narrower — the
        spinner row at ``rows - 2``, which moves only while a turn is in
        flight. Ask the idle tracker (which timestamps every row's last
        change) whether that row moved within ``TURN_MARKER_FRESH_FOR``; if
        not, the marker is a fossil and the session falls back to the
        heuristic.
        """
        now = time.monotonic()
        spinner_row = self.screen.rows - 2
        if spinner_row < 0:
            return False
        last = self.tracker.last_change_at(spinner_row)
        return last is not None and (now - last) <= TURN_MARKER_FRESH_FOR

    def _compute_status(self, threshold: float) -> str:
        heur = self._heuristic_status(threshold)
        if heur == STATUS_IDLE and self._turn_in_flight():
            return STATUS_BUSY
        return heur

    def _turn_in_flight(self) -> bool:
        return self._activity.busy(TURN_MARKER_FRESH_FOR) or self._claude_turn_in_flight()

    # ------------------------------------------------------------------ #
    # commands
    # ------------------------------------------------------------------ #
    def status(self, threshold: Optional[float] = None) -> str:
        return self._compute_status(self.idle_threshold if threshold is None else threshold)

    def fault(self) -> Optional[dict]:
        """This session's last harness fault, with its ``active`` flag.

        ``None`` when the harness never painted a fault message. An inactive
        record is kept: the rail drops it, but a person asking "what went
        wrong here" still gets the last message and its window.
        """
        return self._fault.view()

    def idle_since(self) -> Optional[float]:
        """Seconds the session has been idle (None when not idle).

        Agrees with :meth:`status`: fresh harness activity or a live footer
        marker prevents an idle duration even when screen content is quiet.
        A parked screen uses output timing, just like the status heuristic.
        """
        if self.status() != STATUS_IDLE:
            return None
        if not self.background_render and not self.is_focused():
            return max(0.0, time.monotonic() - self._last_output_mono)
        idle_for = self.tracker.idle_for(time.monotonic())
        if idle_for is None or idle_for < self.idle_threshold:
            return None
        return idle_for

    async def _deliver(
        self, text: Union[str, Callable[[], str]], *, force: bool = False, wait_for_draft: bool = False,
        before: Optional[Callable[[], Awaitable[None]]] = None,
        stamp: bool = True,
    ) -> Optional[bool]:
        """Put ``text`` in front of the agent running here, as a user message.

        **The** way anything automated hands an agent something to act on —
        cflow nudges, mesh deliveries and policy nudges, a spawned child's
        opening task. Call this rather than assembling the write yourself:
        submitting a message correctly means a paste plus a *separately
        written* Enter (see :meth:`paste`), and every hand-rolled variant of
        that has eventually gotten the chunking wrong and left the message
        typed into the composer but never sent.

        Best-effort by design — every caller is a background sender with
        nothing to tell a user. Returns whether it landed, so a caller that
        must not lose the message (mesh delivery advancing its cursor) can
        hold its position and retry on the next tick. Nothing is stored here.
        A draft refusal writes nothing; a failure during PTY I/O can have
        written part of the message, so callers cannot assume every False
        permits safe replay.

        With ``wait_for_draft``, a pre-write draft refusal returns ``None``
        internally so :meth:`deliver` can retry after releasing its lock.
        An I/O failure returns ``False`` and is never retried: a write may
        have partially succeeded. Public :meth:`deliver` always returns bool.

        A human writing a prompt in this terminal is one of the reasons for
        that ``False`` (see :meth:`await_keyboard_quiet`). The message waits
        for their Enter — seconds away, since they are typing — and the next
        attempt goes in behind it.

        ``force`` is a person at a dashboard pressing "deliver now", and it
        is the one caller whose message must not come back undelivered: the
        hold it overrules is a hold that person can see, and answering them
        with "still waiting" is answering with nothing. It changes two things
        and no others.

        * The keyboard wait shortens to :data:`FORCE_TYPING_GRACE`. The full
          :data:`TYPING_HOLD_TIMEOUT` is right for a background sender with
          nowhere to be and wrong for an HTTP request somebody is watching —
          half a minute of parking is the same non-answer as a refusal.
        * An open composer no longer refuses the delivery. It is still not
          spliced into: the unsent line is **submitted first**, as its own
          message, and the delivery is pasted behind it. Both texts survive,
          in the order they were written, each one whole — which is the part
          of the refusal worth keeping once somebody has said "now".

        What ``force`` does not touch is :meth:`_await_readable`: a TUI that
        cannot yet take input is not a person holding the message back, and
        typing into one delivers nothing at all rather than delivering sooner.

        Every message is stamped with the wall-clock time it actually lands
        (after the readiness/keyboard holds, in the machine's local zone), so
        the receiving agent — and anyone reading its transcript — can tell
        *when* an automated delivery arrived, not just that it did.

        ``before`` runs once the terminal is ready and the composer is clear,
        ahead of the text factory and the paste. The opening of a session
        created with images puts them in the composer there (claunch-jmrmc),
        so the images and the text are submitted as one message.
        """
        try:
            await self._await_readable()
            quiet = await self.await_keyboard_quiet(
                timeout=FORCE_TYPING_GRACE if force else None
            )
            if self.exited:
                return False
            # A composer in bash mode counts as busy even when it is empty:
            # ``!`` opens the mode without entering the query, so an empty
            # composer can be a shell line somebody is part-way through
            # typing, and a paste into it would be run by its Enter
            # (claunch-n8tji.1).
            if not quiet and (
                self.draft_open() or getattr(self, "_bash_mode", False)
            ):
                if not force:
                    # Not a failure to report to anyone: somebody is
                    # mid-sentence at this keyboard. Said out loud all the
                    # same, because from a sender's side "held behind a
                    # human's prompt" and "the TUI never came up" look
                    # identical — both are just an undelivered message — and
                    # only one of them resolves on its own.
                    log.info(
                        "deliver to %r held: an unsent line is in that "
                        "terminal's composer; nothing was typed, and the "
                        "message stays with its sender until the human sends "
                        "or clears it",
                        self.sdef.name,
                    )
                    # Only this pre-write refusal is safe to retry. False
                    # also covers I/O failures that may have written bytes.
                    return None if wait_for_draft else False
                # Forced past it. The line is submitted rather than typed
                # over: a bare CR is the keypress the composer was waiting
                # for, so the human's text reaches the agent as they wrote it
                # and the paste below starts on an empty composer. Clearing
                # the line instead would throw somebody's writing away to
                # make room for a message that can simply follow it.
                if self.draft_open():
                    log.info(
                        "deliver to %r forced past an unsent line: submitting "
                        "that line first, so the delivery follows it instead of "
                        "landing inside it",
                        self.sdef.name,
                    )
                    await self.write_bytes(b"\r")
                    await asyncio.sleep(FORCE_DRAFT_SETTLE)
                    self._draft_open = False
                    self._draft_chars = 0
                    self._draft_head = ""
                    self._draft_uncommitted = False
                    # The submitted line took bash mode with it: it either ran
                    # as a shell command and ended, or was never in it.
                    self._bash_mode = False
                else:
                    # The composer is empty and only the mode holds it: a CR
                    # here is a no-op that leaves the mode exactly where it
                    # was, so the key that ends it is the one to send.
                    await _leave_bash_mode(
                        self,
                        "a forced delivery followed an empty bash-mode line",
                    )
            else:
                # A composer the guard let go of is not an empty composer:
                # DRAFT_GUARD ends the *hold*, it cannot delete what is in the
                # line, and pasting into that line is the splice the refusal
                # above exists to prevent — worse, when the line opens with
                # the harness's bash-mode marker (``!``) the Enter that
                # submits the paste runs the delivery as a shell script
                # (claunch-n8tji). C-u is the keystroke the human would press;
                # the count goes to the log because the only thing this loses
                # is text typed at least DRAFT_GUARD ago.
                stale = int(getattr(self, "_draft_chars", 0) or 0)
                abandoned = stale > 0 and not self.draft_open()
                if abandoned:
                    log.info(
                        "delivery to %r cleared an abandoned composer (%d chars, "
                        "left on screen for longer than DRAFT_GUARD); a paste "
                        "would have been submitted into that line",
                        self.sdef.name,
                        stale,
                    )
                    await self.write_bytes(b"\x15")
                    self._draft_open = False
                    self._draft_chars = 0
                    self._draft_head = ""
                    self._draft_uncommitted = False
                # C-u empties the query; it does not leave bash mode, which
                # is a mode rather than a line and was opened by a ``!`` that
                # never entered the query at all. So the mode is asked about
                # on its own rather than as part of the abandoned-line fix:
                # a line its own writer already emptied with C-u leaves a
                # clean composer that is still in the shell, and the paste
                # runs there exactly the same (claunch-n8tji.1).
                if getattr(self, "_bash_mode", False) or (
                    abandoned and getattr(self, "_draft_head", "") == "!"
                ):
                    await _leave_bash_mode(
                        self,
                        "the abandoned line opened with '!'"
                        if abandoned
                        else "the composer was empty but bash mode was still on",
                    )
            # State-dependent reminders resolve after readiness and draft
            # waits, so a newer user rating can replace or cancel them.
            if before is not None:
                await before()
            if callable(text):
                text = text()
                if not text:
                    return False
            # ``stamp=False`` is the slash-command path (deliver_command): a
            # harness runs a command only when it is the first thing on the
            # submitted line, so nothing may be typed ahead of it.
            await self.paste(f"{delivery_stamp()}\n{text}" if stamp else text, enter=True)
        except Exception as exc:  # noqa: BLE001 — SessionGone, PTY write, ...
            log.debug("deliver to %r failed: %s", self.sdef.name, exc)
            return False
        return True

    def mcp_ready_event(self) -> asyncio.Event:
        """Set once this session's ``claunch mcp`` has announced itself."""
        event = getattr(self, "_mcp_ready", None)
        if event is None:
            event = self._mcp_ready = asyncio.Event()
        return event

    def note_mcp_ready(self) -> None:
        self.mcp_ready_event().set()

    async def deliver(
        self, text: Union[str, Callable[[], str]], *, force: bool = False, wait_for_draft: bool = False,
        before: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> bool:
        """Deliver without interleaving input. A text factory can refresh state
        after the keyboard wait; returning an empty string cancels the send.
        ``before`` is :meth:`_deliver`'s pre-paste step.
        """
        if self.exited or getattr(self, "held_at", None):
            return await _deliver_after_hold(
                self, text, force=force, wait_for_draft=wait_for_draft, before=before
            )
        # The delivery strategy for this block, read from the configuration
        # now (claunch-2ybw3.1). ``attach`` (claunch-2ybw3.7) holds the notice
        # for the next delivery; every other strategy is typed in now and
        # decides what the delivery log records.
        wake = _DELIVERY_WAKE.get()
        started = time.time()
        strategy = Session._resolve_delivery(self, text, wake)
        if strategy is not None and strategy.applied == "attach" and not force:
            return Session._attach_notice(self, text, strategy, wake)
        return await Session._deliver_resolved(self,
            text, strategy, wake, started, force=force,
            wait_for_draft=wait_for_draft, before=before,
        )

    async def deliver_command(self, text: str) -> bool:
        """Type a harness slash command (``/compact``) as the whole line.

        :meth:`deliver` cannot carry one (claunch-iod34): it prefixes the
        :func:`delivery_stamp` line, puts the notices held for this session
        ahead of the text, and an ``attach`` strategy holds the text itself
        for a later delivery -- each of those leaves ``/`` off the start of
        the submitted line, so the harness reads it as a prompt. This path
        skips all three. It keeps the readiness wait, the keyboard wait and
        the composer guard of :meth:`_deliver`, and it refuses (False) rather
        than waits when a line is being typed: the caller tries again later.
        """
        if not text.startswith("/") or "\n" in text or "\r" in text:
            raise ValueError("expected a single-line slash command")
        if self.exited or getattr(self, "held_at", None):
            return False
        await _wait_for_opening(self)
        async with self._delivery_lock:
            result = await self._deliver(text, stamp=False)
        return bool(result)

    def _resolve_delivery(self, text, wake: str):
        try:
            return delivery_strategy.resolve_current(text, wake)
        except Exception:  # noqa: BLE001 - a resolver bug must not stop a delivery
            log.exception("delivery strategy for %r failed", self.sdef.name)
            return None

    async def _deliver_resolved(
        self, text, strategy, wake: str, started: float, *, force: bool = False,
        wait_for_draft: bool = False,
        before: Optional[Callable[[], Awaitable[None]]] = None,
        carried: Optional[list] = None,
    ) -> bool:
        """Type ``text`` in, with the notices held for this session ahead of
        it (``carried``: already taken, the block a deadline flushes)."""
        if carried is None:
            carried = Session._attach_buffer(self).take()
            Session._attach_timer_cancel(self)
        if carried:
            if callable(text):
                factory = text

                def text() -> str:  # noqa: F811 - the carried notices lead
                    body = factory()
                    return notice_attach.compose(carried, body) if body else ""
            else:
                text = notice_attach.compose(carried, text)
        await _wait_for_opening(self)
        while True:
            async with self._delivery_lock:
                result = await self._deliver(
                    text, force=force, wait_for_draft=wait_for_draft, before=before
                )
            if result is not None:
                break
            # Release the lock between safe retries, so an explicit forced
            # delivery can still submit the draft and release this wait.
            await asyncio.sleep(0.2)
        if carried:
            if result:
                notice_attach.settle(carried, True)
            else:
                # Not typed: they wait for the next delivery or their deadline.
                Session._attach_buffer(self).restore(carried)
                Session._attach_timer_arm(self)
        if result and strategy is not None:
            # The log append is a disk write on the delivery path; it runs on
            # a worker so a busy disk does not hold the loop for the whole
            # delivery (claunch-0ephi.17). ``record`` never raises, and the
            # to_thread call keeps this coroutine's context (its ``_CONTEXT``
            # carries the wait/batch counters the row reads).
            await asyncio.to_thread(
                delivery_strategy.record, self.sdef.name, strategy, text=text,
                started=started, wake=wake, attached=carried,
            )
        return result

    # -- attach (claunch-2ybw3.7) -------------------------------------------
    def _attach_buffer(self) -> "notice_attach.AttachBuffer":
        # Lazily: deliver is borrowed by doubles that never ran __init__,
        # which is also why deliver calls these helpers through the class
        # (Session._attach_buffer(self)): a double that copies only
        # deliver/_deliver has none of them as attributes.
        buf = getattr(self, "_attached_notices", None)
        if buf is None:
            buf = self._attached_notices = notice_attach.AttachBuffer()
        return buf

    def attached_notices(self) -> list:
        """What is held for the next delivery (kind, held at, due)."""
        return [{"kind": i.kind, "at": i.at, "due": i.due, "chars": len(i.text)}
                for i in Session._attach_buffer(self).items]

    def _attach_notice(self, text, strategy, wake: str, *,
                       on_done: Optional[Callable[[bool], None]] = None) -> bool:
        """Hold a notice for the next delivery. Always accepted."""
        if callable(text):
            text = text()
            if not text:
                if on_done is not None:
                    on_done(False)
                return False
        Session._attach_buffer(self).hold(text, strategy.kind, strategy.attach_max_delay,
                                   on_done=on_done, wake=wake)
        log.info("notice %s for %r held for its next delivery (at most %gs)",
                 strategy.kind, self.sdef.name, strategy.attach_max_delay)
        Session._attach_timer_arm(self)
        return True

    def _attach_timer_cancel(self) -> None:
        handle = getattr(self, "_attach_timer", None)
        if handle is not None:
            handle.cancel()
        self._attach_timer = None

    def _attach_timer_arm(self) -> None:
        """(Re)arm the flush for the oldest deadline held."""
        Session._attach_timer_cancel(self)
        due = Session._attach_buffer(self).due_at()
        if due is None:
            return
        loop = getattr(self, "_loop", None)
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
        delay = max(0.0, due - time.time())

        def fire() -> None:
            self._attach_timer = None
            task = loop.create_task(Session._attach_flush(self))
            deferred = getattr(self, "_deferred_deliveries", None)
            if deferred is not None:
                deferred.add(task)
                task.add_done_callback(deferred.discard)

        try:
            self._attach_timer = loop.call_later(delay, fire)
        except RuntimeError:  # the loop is closed
            self._attach_timer = None

    async def _attach_flush(self) -> bool:
        """Nothing followed the held notices in time: type them in as one
        block of their own (the record says ``cap_hit``)."""
        if self.exited or getattr(self, "held_at", None):
            return False
        carried = Session._attach_buffer(self).take()
        if not carried:
            return False
        kinds = sorted({i.kind for i in carried})
        res = delivery_strategy.Resolution(
            "notice", ",".join(kinds), "attach", applied="attach")
        started = min(i.at for i in carried)
        with delivery_strategy.delivery_context(cap_hit=True, since=started,
                                                messages=len(carried)):
            return await Session._deliver_resolved(self,
                "", res, carried[0].wake, started, wait_for_draft=True, carried=carried)

    def _attach_drop(self) -> None:
        """The session is going away: what it held will not be typed in."""
        Session._attach_timer_cancel(self)
        notice_attach.settle(Session._attach_buffer(self).take(), False)

    def queue_delivery(
        self, text: Union[str, Callable[[], str]], *,
        on_done: Optional[Callable[[bool], None]] = None,
        before: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> bool:
        """Accept a notification for delivery after an input draft is released.

        Acceptance is not a delivery receipt. Tasks belong to this live
        session, preserve delivery ordering, and are cancelled on exit; they
        are not a durable mailbox across daemon restarts. Waiting in a task
        keeps HTTP handlers and other sessions' clock ticks responsive.

        ``text`` may be a factory, as for :meth:`deliver`: it is called once
        for the queue's preview and again when the terminal is free, and an
        empty string then cancels the send -- a sender whose message went out
        of date while it waited (a QA answer rewritten again) drops it there.
        ``on_done`` receives the outcome of a send this queue accepted
        (False for a failure, a cancelled task or an empty factory). It is
        not called for a message handed to a held session's wake queue.
        ``before`` is :meth:`deliver`'s pre-paste step (a thread message's
        images, claunch-shl2r); a held session's wake queue carries text
        only, so it is dropped there.
        """
        pending = getattr(self, "message_restore_pending", None)
        restoring = bool(pending and pending(self.sdef.name))
        if self.exited or getattr(self, "held_at", None) or restoring:
            enqueue = getattr(self, "queue_on_message", None)
            if callable(text) and enqueue:
                text = text()
            return bool(enqueue and text and (getattr(self, "held_at", None) or restoring)
                        and enqueue(self.sdef.name, text, by=_DELIVERY_WAKE.get()))
        preview = text() if callable(text) else text
        # An attach notice (claunch-2ybw3.7) is held for the next delivery,
        # not queued: ``on_done`` answers when it is actually typed in.
        strategy = Session._resolve_delivery(self, preview, _DELIVERY_WAKE.get())
        if strategy is not None and strategy.applied == "attach":
            if not preview:
                return False
            return Session._attach_notice(self, preview, strategy, _DELIVERY_WAKE.get(),
                                       on_done=on_done)

        # Lazily, and inline rather than through the helper, because this
        # method is also borrowed by doubles that are not Sessions at all:
        # a queue that needs __init__ (or a second method) to have run would
        # make those raise where the real session simply records.
        queue = getattr(self, "_pending_deliveries", None)
        if queue is None:
            queue = []
            self._pending_deliveries = queue
        self._delivery_seq = getattr(self, "_delivery_seq", 0) + 1
        record = {
            "id": self._delivery_seq,
            "at": _utcnow(),
            "chars": len(preview),
            "preview": _delivery_preview(preview),
        }
        queue.append(record)

        reported = False

        def report(delivered: bool) -> None:
            nonlocal reported
            if reported:
                return
            reported = True
            if on_done is not None:
                try:
                    on_done(bool(delivered))
                except Exception:  # noqa: BLE001 -- a sender's bookkeeping
                    log.exception("queued notification callback for %r failed", self.sdef.name)

        def drop_record() -> None:
            # Cancelled, failed or delivered, it is no longer waiting --
            # a queue that only ever grows would be worse than none.
            try:
                queue.remove(record)
            except ValueError:
                pass

        async def send() -> None:
            delivered = False
            try:
                async with self._deferred_delivery_lock:
                    delivered = await self.deliver(text, wait_for_draft=True, before=before)
                log.info(
                    "queued notification to %r %s",
                    self.sdef.name, "delivered" if delivered else "failed",
                )
            finally:
                report(delivered)
                drop_record()

        # The task belongs to this session's loop, which is not necessarily
        # the caller's: ``threads_api`` and ``megathread_api`` reach
        # ``deliver`` through ``asyncio.to_thread``, so the call arrives on a
        # worker thread where ``asyncio.create_task`` raises "no running
        # event loop", the coroutine is never awaited, and the message is
        # never typed in -- silently, because the caller's handler swallows
        # it (claunch-0ccn4.1). Handing the task creation to the loop is what
        # makes a delivery from any thread a delivery.
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        loop = getattr(self, "_loop", None) or running

        def start() -> None:
            """Create the send task on the loop that owns it."""
            task = loop.create_task(send())
            self._deferred_deliveries.add(task)

            def settled(t: asyncio.Task) -> None:
                self._deferred_deliveries.discard(t)
                # A task cancelled before its first step never enters
                # send(), so send()'s finally does not run. The done callback
                # always does: report the outcome and drop the queue record
                # here (claunch-dwde7 review).
                report(False)
                drop_record()

            task.add_done_callback(settled)

        if running is not None and running is loop:
            start()
        elif loop is not None:
            try:
                loop.call_soon_threadsafe(start)
            except RuntimeError:     # the loop is closed; this one cannot go in
                with contextlib.suppress(ValueError):
                    queue.remove(record)
                log.warning(
                    "queued notification to %r dropped: its loop is closed",
                    self.sdef.name,
                )
                return False
        else:
            # Double, or a session built off any loop: nothing can run the send.
            with contextlib.suppress(ValueError):
                queue.remove(record)
            log.warning(
                "queued notification to %r dropped: it has no event loop",
                self.sdef.name,
            )
            return False
        return True

    async def await_input_ready(self) -> None:
        """Public face of :meth:`_await_readable`, for the operator lines a
        session queued while it was exited (``session_input.flush``)."""
        await self._await_readable()

    async def prepare_operator_input(self) -> None:
        """Clear the way for one operator line the way a forced web send
        does: wait out the short typing grace and, if a human's line is still
        in the composer, submit it first rather than typing into it."""
        quiet = await self.await_keyboard_quiet(
            terminal_only=True, timeout=FORCE_TYPING_GRACE
        )
        if not quiet and self.draft_open():
            await self.submit_open_draft()

    async def _await_readable(self) -> None:
        """Block until a starting TUI can actually take a message.

        Quiet is not ready. A just-started Claude Code prints its banner and
        pauses long enough to read as idle, mounts its input a few seconds
        after that, and only finishes loading a few seconds after *that*.
        Written into any of those gaps, a paste and its separately-written
        Enter come back out of one read with the CR folded into the text: the
        message is typed and never sent — the exact failure :meth:`paste`
        splits the writes to avoid, reintroduced by the reader rather than the
        writer. No delay between the two writes can fix it.

        Ready is two things together, and neither alone is enough (both were
        measured against Claude Code):

        * **DECSET 2004 is on.** A program enables bracketed paste when it
          takes over the keyboard, so this is the input existing at all.
        * **...and it has been quiet since.** The mode goes on partway through
          startup, several seconds before the first submit is accepted; the
          burst of work that follows it is what has to finish.

        Latched: once a session has been seen ready it never waits again, so
        this is paid at most once. Only a harness known to set the mode is
        waited on — a shell never does and would stall here forever — and the
        whole wait is bounded from the moment the session was spawned, so a
        harness that never settles delays a message rather than losing it.
        """
        if self._input_ready or self.exited:
            return
        entry = harness_registry.get(self.sdef.harness)
        readiness = entry.input_readiness if entry is not None else "immediate"
        if readiness != "bracketed-paste":
            self._input_ready = True  # not a TUI we know; nothing to wait for
            return
        deadline = self._started_mono + INPUT_READY_TIMEOUT
        quiet_since = None
        while time.monotonic() < deadline and not self.exited:
            # Readiness is quiescence, not "no turn in flight": a starting
            # session that has not begun a turn is settled even before claude
            # paints its footer, so gate on the heuristic, not the marker-augmented
            # status() (which would read busy mid-turn and stall the first
            # delivery until the deadline — see :meth:`_heuristic_status`).
            if self.screen.bracketed_paste and self._heuristic_status(
                self.idle_threshold
            ) == STATUS_IDLE:
                if quiet_since is None:
                    quiet_since = time.monotonic()
                elif time.monotonic() - quiet_since >= INPUT_SETTLE:
                    break
            else:
                quiet_since = None  # still starting; begin the count again
            await asyncio.sleep(0.2)
        self._input_ready = True

    def _complete_keystroke_frame(self, data: bytes, now: float) -> bytes:
        """``data`` minus any escape sequence or character cut off at its end.

        The cut-off bytes are held and read with the next frame's (see
        :func:`_split_incomplete_escape` and :func:`_split_incomplete_utf8`),
        so a sequence split across two frames stays one key and a character
        split across two frames stays one character. A held fragment that
        never finishes is dropped after :data:`DRAFT_PARTIAL_TTL`, so an
        abandoned half cannot swallow the next person's first keystroke.
        """
        pending = getattr(self, "_input_partial", b"")
        if (
            pending
            and now - getattr(self, "_input_partial_at", 0.0) > DRAFT_PARTIAL_TTL
        ):
            pending = b""
        complete, pending = _split_incomplete_escape(pending + data)
        complete, tail = _split_incomplete_utf8(complete)
        if tail:
            pending = tail + pending
        self._input_partial = pending
        self._input_partial_at = now
        return complete

    def _carried_paste(self, now: float) -> bool:
        """Whether the previous keystroke frame left a bracketed paste open.

        A paste start marker with no body yet belongs to the frame that
        follows it (:meth:`draft_edit_from_bytes`), so it is carried the same
        way a cut-off escape sequence is. It is dropped after
        :data:`DRAFT_PARTIAL_TTL` for the same reason: a marker whose body
        never arrives must not make an unrelated later Enter read as a pasted
        line break — the person submitting their line would otherwise leave a
        draft open behind them.
        """
        if not getattr(self, "_input_paste", False):
            return False
        if now - getattr(self, "_input_paste_at", 0.0) > DRAFT_PARTIAL_TTL:
            self._input_paste = False
            self._input_paste_at = 0.0
            return False
        return True

    def note_human_input(
        self,
        *,
        at_terminal: bool = False,
        data: Optional[bytes] = None,
        composing: bool = False,
    ) -> None:
        """Record a human keystroke aimed at this terminal.

        Called by the raw keyboard passthroughs — the WebSocket bridge behind
        the web terminal and ``claunch attach`` (for every keystroke frame
        *and* for the web terminal's ``typing`` marks, which cover the keys
        that produce no bytes yet: an IME composing Hangul, a virtual
        keyboard mid-word), and :meth:`send_keys` — and never by
        :meth:`deliver`: telling the two apart is the whole point.

        ``at_terminal`` says the keystroke came from a terminal a person is
        sitting at (the WebSocket bridge) rather than from ``send-keys``.
        Both count as "a human typed here" for a delivery; only the former
        counts for another ``send-keys``, so a script driving a session line
        by line does not wait TYPING_GUARD behind its own previous line.

        ``data`` is the keystroke itself when the caller has it, and it is
        what moves the draft state: the timing above says *when* somebody
        last touched the keyboard, ``data`` says whether what they touched it
        for is still sitting unsent in the composer (see
        :func:`draft_edit_from_bytes`). ``composing`` is the web terminal's
        equivalent claim for keys that produced no bytes yet — an IME
        mid-syllable is a draft being written even though the wire is quiet.
        A draft it opens is marked *uncommitted*, though: nothing is in the
        composer until the composition's bytes arrive, so a mark that is
        never followed by bytes (a cancelled syllable) lapses on
        :data:`COMPOSING_GUARD` rather than DRAFT_GUARD.
        Both are terminal-only: ``send-keys`` types a line and its Enter
        together, and holding *itself* behind its own text would deadlock.
        """
        now = time.monotonic()
        if data:
            data = self._complete_keystroke_frame(data, now)
            if data and is_terminal_report(data):
                # The emulator answering a query or reporting the mouse/focus:
                # nobody pressed a key, so neither clock moves and no draft
                # opens.
                return
            on_command = getattr(self, "on_command_submitted", None)
            if data and on_command is not None:
                for line in self._submitted_lines.feed(data):
                    on_command(self, line)
        self._last_human_input = now
        if not at_terminal:
            return
        self._last_terminal_input = now
        # ...and the same fact on a clock a person can read. Only here, in
        # the terminal branch: `send-keys` types into this session too, but
        # it is another agent doing it, and a card that answered "you last
        # typed here 20 seconds ago" because a script did would be worse
        # than saying nothing.
        self.last_input_at = _utcnow()
        if composing:
            # A mark only *opens* a draft as uncommitted: one arriving after
            # the commit's own bytes must not downgrade text that is
            # already sitting in the composer.
            if not self._draft_open:
                self._draft_uncommitted = True
            self._draft_open = True
        if data:
            carried_paste = self._carried_paste(now)
            chars_before = int(getattr(self, "_draft_chars", 0) or 0)
            delta, cleared, paste = draft_edit_from_bytes(
                data, in_paste=carried_paste
            )
            self._input_paste = paste
            self._input_paste_at = now if paste else 0.0
            if cleared:
                # The line went away with its submit (or was discarded);
                # only what was typed after it, in this same frame, remains.
                self._draft_chars = max(0, delta)
                # ``!`` when the line that just went away had opened bash
                # mode and the mode did not end with it (C-u): the query is
                # empty, but the next character typed is still a shell
                # command, so the delivery path's "which character opened
                # this line" question keeps that answer.
                self._draft_head = (
                    _first_typed_char(data)
                    if self._draft_chars > 0
                    else ("!" if getattr(self, "_bash_mode", False) else "")
                )
                self._draft_open = self._draft_chars > 0
                self._draft_uncommitted = False
            elif delta:
                if not getattr(self, "_draft_chars", 0) and not getattr(
                    self, "_bash_mode", False
                ):
                    # The composer was empty, so this frame opens the line —
                    # and the character it opens with is the one the delivery
                    # path needs to know (``!`` is bash mode, claunch-n8tji).
                    # Not when the mode is on, though: then the empty composer
                    # is a shell line already (``!`` never entered the query,
                    # so typing ``l`` after it is not a line that opened with
                    # ``l``).
                    self._draft_head = _first_typed_char(data)
                self._draft_chars = max(
                    0, getattr(self, "_draft_chars", 0) + delta
                )
                # A line typed and then erased is an empty composer, and an
                # empty composer is not a draft: it must not hold this
                # session's mail for DRAFT_GUARD (claunch-wzx2r). Bytes settle
                # the question either way — a committed character is a real
                # draft now, a submit/clear closed it.
                self._draft_open = self._draft_chars > 0
                self._draft_uncommitted = False
            # What the frame did to bash mode, which is not the same question
            # as what it did to the line. ``!`` opens the mode without
            # entering the query, so an empty composer can still be in it —
            # and the mode outlives C-u, the key this daemon uses to empty a
            # line, so pasting a delivery behind it runs the message as a
            # shell script instead of handing it to the agent
            # (claunch-n8tji, claunch-n8tji.1). A line that holds text is in
            # the mode exactly when the character that opened it was ``!``;
            # with the line empty only the two keys that really end the mode
            # say so, judged in the order the frame pressed them — see
            # :func:`_frame_ends_bash_mode`. Errs toward "still on": that
            # costs one backspace in an empty composer, while the other
            # error runs a message as a shell script.
            if getattr(self, "_draft_chars", 0) > 0:
                self._bash_mode = getattr(self, "_draft_head", "") == "!"
            elif _frame_ends_bash_mode(
                data, chars=chars_before, in_paste=carried_paste
            ):
                self._bash_mode = False
        if data or composing:
            # claunch-m2v4w: a held draft is diagnosed from this line after
            # the fact. When a session is held over a composer its operator
            # calls empty, the frames that built the held draft have to be
            # readable from the daemon log — without them the next
            # investigation of a false positive reconstructs the model from
            # nothing, as the round that added this line had to.
            name = getattr(getattr(self, "sdef", None), "name", None) or "?"
            log.debug(
                "draft %s: chars=%d open=%s uncommitted=%s "
                "(frame=%r composing=%s)",
                name,
                getattr(self, "_draft_chars", 0),
                self._draft_open,
                self._draft_uncommitted,
                (data or b"")[:32],
                composing,
            )

    def draft_open(self) -> bool:
        """Whether a human has an unsent line in this terminal's composer.

        Capped by DRAFT_GUARD since the last keystroke — not because the
        draft stops existing, but because the *person* may have stopped: one
        character typed before walking away would otherwise hold this
        session's mail forever, and nobody is around for the interleaving to
        harm. Everything short of that is released by the keyboard instead —
        Enter, ``C-c`` — so an actual composer is protected for exactly as
        long as it is being written.

        A draft opened by a composing mark alone gets the shorter
        :data:`COMPOSING_GUARD`: its bytes have not reached the composer, so
        there is nothing to splice into, and the marks stop entirely the
        moment the composition is abandoned rather than submitted.
        """
        if not self._draft_open:
            return False
        guard = (
            COMPOSING_GUARD
            if getattr(self, "_draft_uncommitted", False)
            else DRAFT_GUARD
        )
        if time.monotonic() - self._last_terminal_input >= guard:
            return False
        return True

    def delivery_held(self) -> bool:
        """Whether a person has pinned this session shut.

        Distinct in kind from every other hold in this class, not in degree:
        those are inferred from timing and release themselves, this one was
        chosen and releases when it is un-chosen. Which is also why it is the
        only one worth putting a button on — a guess does not need an
        override, a decision needs a way back.
        """
        return self._delivery_hold

    def set_delivery_hold(self, held: bool) -> bool:
        """Pin this session shut, or let it go again; returns the new state.

        Nothing is dropped either way. Held messages stay in their mesh log
        with the recipient's cursor where it was — exactly as they do while
        the daemon waits out a busy turn — so resuming types in the backlog
        that built up rather than resuming from the next arrival.
        """
        self._delivery_hold = bool(held)
        return self._delivery_hold

    def reminders_paused(self) -> bool:
        """Whether repeating Session reminders are paused for this session."""
        return bool(self.sdef.reminder_paused)

    def set_reminder_pause(self, paused: bool) -> bool:
        """Pause or resume every repeating session reminder source.

        The service owns source clocks and re-arms them when this changes.
        The session owns the durable choice because it must survive process
        replacement and daemon restart with the rest of the definition.
        """
        self.sdef = dataclasses.replace(self.sdef, reminder_paused=bool(paused))
        return self.sdef.reminder_paused

    def keyboard_busy(
        self, guard: Optional[float] = None, *, terminal_only: bool = False
    ) -> bool:
        """Whether a human has typed here within the last ``guard`` seconds.

        A composer mid-edit is invisible to the screen sampler — a thinking
        pause reads exactly like idle — so anything about to type into this
        terminal asks about the keyboard directly. ``terminal_only`` asks
        about keystrokes from an attached terminal alone, leaving out
        ``send-keys`` (see :meth:`note_human_input`).

        Timing alone is not enough, and this is where several rounds of "the
        delivery still spliced into my prompt" ended: ``guard`` is a few
        seconds, and a person writing a paragraph pauses longer than that to
        think, to re-read, to look something up. So an unsent draft counts as
        a busy keyboard too (:meth:`draft_open`) — during those pauses the
        line is still half-written, and that, not the recency of a keypress,
        is what makes a paste destructive.
        """
        if guard is None:
            guard = TYPING_GUARD
        if self.draft_open():
            return True
        last = self._last_terminal_input if terminal_only else self._last_human_input
        if last <= 0:
            return False
        return time.monotonic() - last < guard

    async def await_keyboard_quiet(
        self, *, terminal_only: bool = False, timeout: Optional[float] = None
    ) -> bool:
        """Hold a write while a human is typing into this terminal, and say
        whether the keyboard ever went quiet.

        The idle-gates upstream cannot catch this by watching the screen:
        typing keeps it changing, but the pauses inside composing a message
        outlast the idle threshold, and a paste-plus-Enter injected into one
        submits the human's half-typed line with the delivery folded into it.
        So the last thing before the paste is the question the screen cannot
        answer — has the keyboard itself been quiet for a moment.

        Used by :meth:`deliver` and by the text-carrying forms of the raw
        passthrough (:meth:`send_keys` with text, ``send-keys --paste``):
        those are how one agent hands another a line, and a line typed over
        a human's half-written one is the same corruption whichever door it
        came through.

        The wait is bounded — a caller must not be parked forever — and the
        return says which way it ended: ``True`` the keyboard went quiet,
        ``False`` it never did. That answer is not the decision, though. What
        callers do with a ``False`` depends on :meth:`draft_open`:

        * **a draft is open** — refuse. A message typed into a half-written
          line is not a late delivery, it is a broken one, and it breaks the
          human's prompt along with itself. The sender keeps the message
          (mesh delivery leaves its cursor where it is, and the queued banner
          shows the hold) and it goes in behind their Enter.
        * **no draft** — write anyway, as this has always done. Thirty
          seconds of keys that left nothing in the composer is somebody
          holding a modifier or leaning on an arrow key, and there is no
          half-written line for the paste to land in.

        ``timeout`` shortens the bound for a caller who cannot afford the
        default one (a forced delivery: see :data:`FORCE_TYPING_GRACE`). It
        changes how long the wait is, never what the answer means — a
        ``False`` from a short wait is the same "still typing" as a ``False``
        from a long one, and the decision above stays with the caller.
        """
        deadline = time.monotonic() + (
            TYPING_HOLD_TIMEOUT if timeout is None else timeout
        )
        while not self.exited and time.monotonic() < deadline:
            if not self.keyboard_busy(terminal_only=terminal_only):
                return True
            await asyncio.sleep(0.2)
        return not self.keyboard_busy(terminal_only=terminal_only)

    async def send_keys(
        self,
        args: List[str],
        *,
        literal: bool = False,
        force: bool = False,
    ) -> bytes:
        """Raw keystrokes — the passthrough for a human at a keyboard (the
        web terminal, ``claunch send-keys``). To hand an agent a *message*,
        use :meth:`deliver` instead.

        Text (anything that is not a named key) is held while someone is
        typing at an attached terminal — ``claunch send-keys s "do X" Enter``
        from a script or another agent landing mid-composition splices its
        line into the human's — so it queues behind their keystrokes the way
        a delivery does. Only *terminal* keystrokes hold it (attach, web):
        an earlier ``send-keys`` does not, so a script driving a session line
        by line is not paced to TYPING_GUARD. Bare keys (``Enter``, ``C-c``,
        ``Escape``, arrows) are never held: an interrupt or a submit is
        wanted the instant it was sent, and holding an Enter would separate
        it from the text it was sent for.

        ``force`` is reserved for an operator explicitly pressing the web
        session input. It uses the short forced-delivery grace period and
        submits an open draft before writing the requested line, preserving
        both messages while avoiding the normal 30-second wait.

        A composer in the harness's bash mode is left before the text is
        written and before an unsent line is submitted into (claunch-n8tji.1):
        the mode is opened by a leading ``!`` that never enters the query, so
        an empty composer can still be a shell line, and text typed behind it
        is run by the Enter that follows. The mode is left with a backspace in
        the empty query — the key the human would press — and a line already
        holding a shell command is submitted on ``force`` and refused
        otherwise, the same bargain this path makes for any other unsent line.

        Raises :class:`KeyboardHeld` when the hold runs out with an unsent
        line still in the composer. Refusing is the point: this path has no
        queue to fall back on, so the two available answers are "tell the
        sender it did not go" and "type it into somebody's half-written
        sentence", and only the first leaves both lines intact. The sender
        gets an error it can retry; the person at the keyboard sees nothing,
        which is right.
        """
        if self.exited:
            raise SessionGone(f"session {self.sdef.name!r} has exited")
        has_text = keys_mod.has_text(args, literal=literal)
        if has_text:
            # A text-bearing send-keys call is a message even though it uses
            # the raw keyboard path. During a restore, Codex can paint a quiet
            # frame before its composer is mounted; encoding and writing in
            # that interval observes bracketed-paste as disabled and sends
            # the text plus Enter as one premature write. Use the same
            # harness-declared readiness gate as deliver(), then encode with
            # the terminal modes that are current after startup completes.
            await self._await_readable()
            if self.exited:
                raise SessionGone(f"session {self.sdef.name!r} has exited")
        data = keys_mod.encode_keys(
            args, literal=literal, app_cursor=self.screen.app_cursor_keys
        )
        if has_text:
            quiet = await self.await_keyboard_quiet(
                terminal_only=True,
                timeout=FORCE_TYPING_GRACE if force else None,
            )
            if not quiet and (
                self.draft_open() or getattr(self, "_bash_mode", False)
            ):
                if force:
                    if self.draft_open():
                        await self.submit_open_draft()
                    if getattr(self, "_bash_mode", False):
                        # No line to submit, only the mode: a CR here would
                        # be a no-op and leave it on.
                        await _leave_bash_mode(
                            self,
                            "a forced send-keys followed an empty bash-mode line",
                        )
                else:
                    raise KeyboardHeld(
                        f"session {self.sdef.name!r}: someone is typing there "
                        f"right now — nothing was sent. Retry in a moment, or "
                        f"use 'claunch mesh send' / the deliver API, which keeps "
                        f"the message and types it in when the line is free."
                    )
            if getattr(self, "_bash_mode", False) and getattr(
                self, "_draft_chars", 0
            ) > 0:
                # An unsent line in bash mode is a shell command waiting for
                # its Enter. Text written here would join that command and
                # its Enter would run the whole thing — the delivery path's
                # splice, with a shell as the victim (claunch-n8tji.1).
                # Nothing is typed over it: submit it as its own line when an
                # operator forces the send, and refuse otherwise, so the
                # human's command and the caller's text both survive.
                if force:
                    await self.submit_open_draft()
                else:
                    raise KeyboardHeld(
                        f"session {self.sdef.name!r}: an unsent line is in "
                        f"bash mode in that terminal — nothing was sent, "
                        f"because the text would have run as part of that "
                        f"shell command. Wait for it to be sent or cleared."
                    )
            if self.exited:
                raise SessionGone(f"session {self.sdef.name!r} has exited")
        # Text holds the typing lock from its write to its Enter; a bare key
        # is not held behind someone else's paste, for the reason above.
        held = _typing_lock(self) if has_text else contextlib.nullcontext()
        async with held:
            if has_text and getattr(self, "_bash_mode", False):
                # An empty composer can still be in bash mode: ``!`` opens
                # the mode without entering the query, so C-u — the key that
                # empties a line — leaves it on, and the text below would be
                # run as a shell script by its Enter (claunch-n8tji.1).
                # Leave the mode with the one key that does not also cut off
                # the receiver's turn, then type.
                await _leave_bash_mode(
                    self,
                    "the send-keys text would have run as a shell command",
                )
            self.note_human_input(data=data)
            head, submit = keys_mod.split_submit(data)
            if submit and self.screen.bracketed_paste:
                # Text and its submitting CR in one write is the same trap
                # :meth:`paste` documents: a bracketed-paste TUI reads the chunk
                # as one paste and folds the CR into the text, so the line is
                # typed but never sent. Split it here too — this path is reached
                # by hand ('claunch send-keys ... Enter') where the caller has no
                # way to know the difference.
                await self.write_bytes(head)
                entry = harness_registry.get(self.sdef.harness)
                delay = (
                    entry.paste_enter_delay
                    if entry is not None and entry.paste_enter_delay is not None
                    else PASTE_ENTER_DELAY
                )
                await asyncio.sleep(delay)
                since = time.monotonic()
                await self.write_bytes(submit)
                if entry is not None and entry.submit_strategy == "screen":
                    # Keep the web "type for this session" path and CLI
                    # send-keys aligned with automated delivery: Codex may make
                    # the first Enter a newline after text, so give it a second
                    # paced Enter to submit the resulting draft.
                    await asyncio.sleep(delay)
                    await self.write_bytes(submit)
                    await self._confirm_submit(since, delay)
                return data
            await self.write_bytes(data)
            return data

    async def submit_open_draft(self) -> None:
        """Submit the line sitting unsent in the composer, for an operator
        forcing a send past it.

        The line is submitted rather than typed over: a bare CR is the
        keypress the composer was waiting for, so the human's text reaches
        the agent as they wrote it and what follows starts on an empty
        composer. The CR is generated here, so there is no terminal
        websocket frame to close the tracked draft state for us.
        """
        await self.write_bytes(b"\r")
        self._draft_open = False
        self._draft_chars = 0
        self._draft_head = ""
        self._draft_uncommitted = False
        # The CR submits the line, so it ends bash mode along with it — or
        # runs the shell command the line held and ends it that way.
        self._bash_mode = False
        self._input_paste = False
        self._input_paste_at = 0.0
        await asyncio.sleep(FORCE_DRAFT_SETTLE)

    async def paste(self, text: str, *, enter: bool = False) -> bytes:
        """Inject multiline text as one paste (bracketed when the program
        opted in via DECSET 2004), so newlines don't submit once per line.

        The submitting Enter is a *separate*, delayed write. A bracketed-paste
        TUI (Claude Code and Ink-based prompts generally) treats one read as
        one paste: a CR sitting in the same chunk right after the ``ESC[201~``
        end marker is folded into the pasted text, so the block lands in the
        composer and is never submitted. Landing the CR in its own read is
        what makes it a keypress again.
        """
        if self.exited:
            raise SessionGone(f"session {self.sdef.name!r} has exited")
        data = keys_mod.encode_paste(text, bracketed=self.screen.bracketed_paste)
        entry = harness_registry.get(self.sdef.harness)
        strategy = entry.submit_strategy if entry is not None else "fixed"
        delay = (
            entry.paste_enter_delay
            if entry is not None and entry.paste_enter_delay is not None
            else PASTE_ENTER_DELAY
        )
        before = (
            self.tracker.last_meaningful_change()
            if strategy == "screen" and self.screen.bracketed_paste
            else None
        )
        async with _typing_lock(self):
            await self.write_bytes(data)
            if not enter:
                return data
            if strategy == "screen" and self.screen.bracketed_paste:
                # Codex acknowledges a large paste by rendering its compact
                # placeholder. Waiting for that repaint keeps Enter out of the
                # consumer's own paste-suppression window; a producer-side sleep
                # alone cannot, because ConPTY may batch two separate writes into
                # one read. Bounded fallback keeps an unobservable repaint from
                # losing the message.
                deadline = time.monotonic() + PASTE_RENDER_TIMEOUT
                while time.monotonic() < deadline and not self.exited:
                    changed = self.tracker.last_meaningful_change()
                    if changed is not None and changed != before:
                        break
                    await asyncio.sleep(0.05)
            await asyncio.sleep(delay)
            since = time.monotonic()
            await self.write_bytes(b"\r")
            if strategy == "screen" and self.screen.bracketed_paste:
                # Codex can interpret the first Enter after a pasted delivery as
                # a newline in its composer. A second, separately paced Enter
                # submits that draft; on versions that submit on the first one,
                # the second reaches an empty composer.
                await asyncio.sleep(delay)
                await self.write_bytes(b"\r")
                extra = await self._confirm_submit(since, delay)
                return data + b"\r\r" + b"\r" * extra
            return data + b"\r"

    async def _confirm_submit(self, since: float, delay: float) -> int:
        """Send Enter again until the harness shows a turn, for a
        ``submit_strategy: screen`` harness; return how many were sent.

        Two paced Enters are still not always enough for Codex: both can
        land inside its paste-burst window and become newlines, and the
        message then sits in the composer as a draft. A write succeeding
        says nothing about that, so this waits for the positive signal: an
        idle-to-busy title transition after ``since`` (the first Enter).
        Without it, send one more Enter per :data:`SUBMIT_CONFIRM_TIMEOUT`, at most
        :data:`SUBMIT_RETRIES` times. An Enter on an empty composer does
        nothing in Codex, so a retry after a submit that was merely slow to
        show costs nothing.

        A turn that was running before the input keeps emitting busy frames
        even if the input stays in the composer. Those frames cannot confirm
        this submission. Without a new transition the bounded retries run;
        a successfully steered input may therefore also receive those retries.

        Skipped when the absence of the signal is not evidence: the
        harness has shown no turn yet in this process (no title animation
        to wait for), or a person typed into the session after ``since``
        (another Enter could submit their half-written line).
        """
        activity = getattr(self, "_activity", None)
        if activity is None or not activity.observes_turns:
            return 0
        def person_typed() -> bool:
            return getattr(self, "_last_human_input", 0.0) > since

        extra = 0
        while True:
            deadline = time.monotonic() + SUBMIT_CONFIRM_TIMEOUT
            while time.monotonic() < deadline:
                if self.exited or activity.turn_started_since(since):
                    return extra
                if person_typed():
                    return extra
                await asyncio.sleep(0.05)
            if extra >= SUBMIT_RETRIES:
                log.warning(
                    "session %s: no turn started after %d extra Enter(s); "
                    "the message may still be in the composer",
                    self.sdef.name, extra,
                )
                return extra
            log.info(
                "session %s: no turn started %.1fs after Enter; sending "
                "Enter again", self.sdef.name, SUBMIT_CONFIRM_TIMEOUT,
            )
            await asyncio.sleep(delay)
            # The pacing sleep is a window too: a key typed during it would
            # otherwise be submitted by the Enter written next.
            if self.exited or person_typed() or activity.turn_started_since(since):
                return extra
            await self.write_bytes(b"\r")
            extra += 1

    async def write_bytes(self, data: bytes, writer: object = None) -> None:
        """Write ``data`` into the PTY on behalf of ``writer``.

        ``writer`` says who is typing: a viewer socket passes itself, and the
        paths this class owns (delivery, send-keys, paste) leave it as the
        default. It matters because on Windows the backend decodes as it
        writes and holds a character whose bytes are split between two calls
        until the rest arrives, and that held fragment belongs to the writer
        that sent it. A viewer whose frame ends mid-syllable and a delivery
        that lands before the next frame are two writers, and sharing one
        decoder made the delivery's first bytes the end of the viewer's
        character -- the syllable was lost, and the delivery was prefixed
        with a replacement character. See
        ``claunch-pty-shared-decoder-across-writers-o3cy4``.
        """
        await self._until_adopted()
        if self.exited or self.pty is None:
            raise SessionGone(f"session {self.sdef.name!r} has exited")
        # One writer at a time. A session has several -- each viewer, the
        # delivery queue, send-keys -- and the executor below runs them on
        # different threads, so without this they reach the PTY interleaved.
        async with self._write_lock:
            # PTY writes can block briefly (ConPTY pipe backpressure); keep
            # the event loop responsive by writing from the thread pool.
            await self._loop.run_in_executor(
                None, functools.partial(self.pty.write, data, writer)
            )

    def forget_writer(self, writer: object) -> None:
        """A writer has gone; drop the partial character it never finished.

        Held indefinitely it would be handed to whoever next writes under the
        same key, and it keeps a socket object alive besides.
        """
        if self.pty is not None:
            self.pty.forget_writer(writer)

    def resize(self, cols: int, rows: int) -> None:
        adopting = self.pty is None and getattr(self, "adopting", None) is not None
        if self.exited or (self.pty is None and not adopting):
            raise SessionGone(f"session {self.sdef.name!r} has exited")
        if cols == self.sdef.cols and rows == self.sdef.rows:
            # Same size, nothing changed — and a broadcast here has teeth now:
            # a viewer that scrolled back into history treats a resize frame
            # as "the grid shape changed", unfreezes, and loses its place.
            # The web terminal re-asserts the size on focus regain, so this is
            # not a rare corner; keep the no-op a no-op.
            return
        if self.status() == STATUS_IDLE:
            # A viewer opening the session resizes it, and the program
            # repaints in answer. Neither is the agent working, so an idle
            # session stays idle from where it was: the grid change and the
            # repaint bytes in the next RESIZE_REPAINT_GRACE seconds are taken
            # as the new baseline (claunch-kv2gm -- each look at a gds-job-v2
            # session used to restart its session-idle count). A busy session
            # takes no grace: its output right after a resize is still work.
            until = time.monotonic() + RESIZE_REPAINT_GRACE
            self.tracker.hold(until)
            self._repaint_until = max(self._repaint_until, until)
        if adopting:
            # Owed to the attach; the screen takes the size now, and
            # :meth:`adopt` keeps it when it swaps the built one in.
            self._resize_owed = True
        else:
            self.pty.resize(cols, rows)
        self.screen.resize(cols, rows)
        self.sdef = dataclasses.replace(self.sdef, cols=cols, rows=rows)
        self._broadcast(("resize", (cols, rows)))

    def capture(self, *, history: bool = False) -> List[str]:
        self._render_parked_tail()
        lines = self.screen.render_history() if history else self.screen.render_screen()
        return lines

    async def wait_for(self, state: str, *, timeout: float, threshold: float) -> str:
        """Poll until the session reaches ``state`` (``idle`` or ``exited``).

        Returns the final status; raises :class:`asyncio.TimeoutError` on
        timeout. Waiting for idle also completes if the session exits — the
        caller inspects the returned status.
        """
        deadline = time.monotonic() + timeout
        while True:
            current = self._compute_status(threshold)
            if state == "exited" and current == STATUS_EXITED:
                return current
            if state == "idle" and current in (STATUS_IDLE, STATUS_EXITED):
                return current
            if time.monotonic() >= deadline:
                raise asyncio.TimeoutError()
            await asyncio.sleep(0.2)

    def note_ender(self, by: Optional[dict]) -> None:
        """Record who asked for this ending, unless somebody already did."""
        if by and self.ended_by is None and not self.exited:
            self.ended_by = dict(by)

    def kill(self, *, force: bool = False, by: Optional[dict] = None) -> None:
        if self.exited or not _endable(self):
            return
        if by:
            self.note_ender(by)
        self.kill_requested = True
        _terminate(self, force)

    def pause(self, *, force: bool = False, by: Optional[dict] = None) -> None:
        """Kill, and mark the record as paused rather than killed.

        The marker is written *before* the signal: the exit that follows is
        asynchronous (the reader task sees EOF and calls :meth:`_finish`),
        and a marker written after it could race a viewer reading the fresh
        exited record as a kill. A session that ignores the signal keeps
        running with the marker set, which the rail draws as "pausing" — the
        same window a plain kill has, made visible.
        """
        if self.exited or not _endable(self):
            return
        self.paused_at = _utcnow()
        self.kill(force=force, by=by)

    def hold(self, *, force: bool = False, by: Optional[dict] = None,
             pin: bool = False) -> None:
        """Kill, and mark the record as held (see :attr:`held_at`;
        ``pin`` also sets :attr:`hold_pinned_at`).

        Marker before signal, for the reason :meth:`pause` gives: the exit
        funnel reads it to decide that nothing has ended.
        """
        if self.exited or not _endable(self):
            return
        self.held_at = _utcnow()
        if pin:
            self.hold_pinned_at = self.held_at
        self.kill(force=force, by=by)

    async def shutdown(self, grace: float = 5.0) -> None:
        """Terminate the child and wait briefly; force-kill stragglers.

        Takes no asker: a caller that knows one records it with
        :meth:`note_ender` first (redefine and migrate are relaunches, not
        endings, and have none)."""
        Session._attach_drop(self)
        pending = tuple(self._deferred_deliveries)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if self._finished:
            return
        if not self.exited:
            if not _signallable(self):
                return
            # An asked-for ending like kill(): redefine, migrate, archive and
            # clear --running end sessions through here, not through kill().
            self.kill_requested = True
            _terminate(self, False)
            # Mid-adoption the terminate is owed until the attach: wait for
            # it, so the caller (archive, redefine) gets the session ended,
            # not "still running".
            if self.pty is None:
                await self._until_adopted()
            if self.pty is None:
                return
            deadline = time.monotonic() + grace
            while not self._finished:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                await self._exit_or(min(SHUTDOWN_POLL, left))
            if not self._finished and not self.exited:
                self.pty.terminate(force=True)
                await asyncio.sleep(0.2)
                if not self.exited:
                    await self._finish()
        if self._finishing and not self._finished:
            # The program has ended (the reader saw EOF) but its finish task
            # is still draining the tail off the loop. Close, meta and the
            # exit hook are what a caller means by "the session ended" --
            # archive moves the directory and the restart guard keeps the
            # session's work on that promise -- so wait for the finish to
            # complete, not just for ``exited`` (claunch-0ephi.6 review).
            await self._exit_or(None)

    async def _exit_or(self, timeout: Optional[float]) -> None:
        """Wait until :meth:`_finish` completes, or ``timeout`` seconds.

        Every exit the daemon detects -- reader EOF on any backend, the
        sampler's ``isalive`` net for a late ConPTY EOF, the forced end --
        goes through :meth:`_finish`, which sets the event at the end of its
        work (drain, close, meta, exit hook), so the wait ends with the
        record written rather than up to a poll later (claunch-8x1ir: each
        shutdown of a live session cost one full 0.1 s poll). ``exited`` set
        any other way (tests assign it) does not set the event; the caller's
        loop still re-reads ``exited`` after ``timeout``, which is the poll
        this replaced. ``timeout=None`` waits without a bound.
        """
        event = self._exit_event
        if event is None:
            if timeout is not None:
                await asyncio.sleep(timeout)
            return
        try:
            await asyncio.wait_for(event.wait(), timeout)
        except asyncio.TimeoutError:
            pass
        except RuntimeError:
            # The event is bound to another loop (first waited on there).
            if timeout is not None:
                await asyncio.sleep(timeout)

    # ------------------------------------------------------------------ #
    # subscribers (WebSocket viewers)
    # ------------------------------------------------------------------ #
    def subscribe(self, *, focused: bool = True) -> asyncio.Queue:
        """Register a viewer and return its queue.

        ``focused`` is the viewer's state at the moment it attaches. Non-web
        clients have no focus control frame, and a fresh terminal is what a
        person is looking at, so the default is true. A canvas tile says false:
        it is one of several tiles, and counting it as somebody looking would
        raise this session's scrollback limit for a page that is not reading it
        (contract `claunch-canvas-view-mode-e6w1s` 2.4). Passing the state in
        also keeps a tile's attach from raising the limit and lowering it again
        in the same breath.
        """
        q: asyncio.Queue = asyncio.Queue(maxsize=1024)
        self._subscribers.add(q)
        self.set_viewer_focused(q, focused)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)
        self.set_viewer_focused(q, False)
        self.release_size(q)

    # ------------------------------------------------------------------ #
    # size ownership: whose window the PTY is sized to
    # ------------------------------------------------------------------ #
    def size_owner(self) -> Optional[object]:
        """The viewer whose resizes reach the PTY, or None when nobody holds it."""
        return getattr(self, "_size_owner", None)

    def claim_size(self, viewer: object, *, force: bool = False) -> bool:
        """Make ``viewer`` the one whose resizes reach the PTY; whether it is.

        Every viewer used to size the session to its own window, so two people
        looking at one session from windows of different sizes took the size
        back from each other on every focus and refit, and both screens
        redrew over and over (claunch-tre55). Now one viewer holds the size
        and the others mirror its grid. The claim succeeds when:

        - ``force`` -- an explicit steal (the web header's button, or
          ``claunch attach``, which takes the size as it attaches);
        - nobody holds it, or the holder has gone.

        A holder that is still attached is never displaced without ``force``
        -- focused or not. Window focus is not a signal of who is looking:
        two windows on one desktop blur each other on every click, and a
        claim granted on blur handed the size back and forth on each click,
        the very redraw this exists to stop. A web terminal parked behind
        another session closes its socket (``PARKED_SOCKET_MAX`` is 0 in
        app.js), so it has gone and frees the size by leaving. A change is
        announced to every viewer as a ``size_owner`` event carrying the new
        holder, so each one learns whether it is the holder now.
        """
        owner = self.size_owner()
        if owner is viewer:
            return True
        if not force and owner is not None and owner in self._subscribers:
            return False
        self._size_owner = viewer
        self._broadcast(("size_owner", viewer))
        return True

    def release_size(self, viewer: object) -> None:
        """``viewer`` has gone: if it held the size, nobody does now.

        Announced as a ``size_owner`` event with no holder, so a viewer still
        on screen can claim it with its next resize.
        """
        if self.size_owner() is viewer and viewer is not None:
            self._size_owner = None
            self._broadcast(("size_owner", None))

    def is_focused(self) -> bool:
        """Whether at least one terminal viewer is actively using this session."""
        return bool(self._focused_subscribers)

    def notify(
        self, text: str, *, ttl: Optional[float] = None, level: str = "info"
    ) -> int:
        """Show ``text`` to everyone looking at this session, for ``ttl``
        seconds, without touching the PTY.

        The daemon's door for a message meant for the *person* at a session
        rather than the program in it: it goes out as a ``notice`` control
        frame to every viewer (the web terminal draws it as an element, an
        attach draws it over row 1 -- see ``daemon/notice.py``) and is never
        typed, logged or seen by the child. Returns how many viewers were
        subscribed to receive it -- 0 means nobody was looking, and the
        message is gone; a caller that needs it read later delivers instead.
        """
        from .notice import Notice

        notice = Notice.make(text, ttl=ttl, level=level)
        self._broadcast(("notice", notice))
        return len(self._subscribers)

    def announce_line_sync(self, frame: dict) -> int:
        """Send the shared session line's state (``daemon/line_sync.py``) to
        every viewer. Returns how many were subscribed."""
        self._broadcast(("line_sync", frame))
        return len(self._subscribers)

    def set_viewer_focused(self, viewer: object, focused: bool) -> None:
        """Apply one viewer's focus state to rendering and child scheduling."""
        before = self.is_focused()
        if focused:
            self._focused_subscribers.add(viewer)
        else:
            self._focused_subscribers.discard(viewer)
        if self.is_focused() != before:
            # Full scrollback while someone is looking; the short one when
            # nobody is (see BACKGROUND_HISTORY). Order matters: raise the
            # limit before the pump renders the parked tail into it.
            screen = getattr(self, "screen", None)  # test doubles skip __init__
            if screen is not None:
                screen.set_history_limit(
                    self._scrollback if self.is_focused()
                    else min(self._scrollback, BACKGROUND_HISTORY)
                )
            self._feeder.wake()
            self._apply_cpu_priority()

    def _apply_cpu_priority(self) -> None:
        """Best-effort priority transition for the direct PTY child.

        Windows children inherit their creator's priority class. The daemon
        remains at normal priority and can therefore continue serving every
        session while background harnesses yield CPU time.
        """
        if not self._focused_session_scheduling or self.pid is None:
            return
        background = not self.is_focused()
        if background == self._cpu_background:
            return
        changed = (
            process_priority.set_background(self.pid)
            if background
            else process_priority.set_foreground(self.pid)
        )
        if changed:
            self._cpu_background = background

    def note_visit(self) -> None:
        """Record that a person is (or just was) looking at this session.

        Called by the viewer socket on both edges — when it opens and when it
        closes — because either edge alone tells the wrong story. Stamping
        only the open leaves a tab that has been watched all afternoon
        claiming a visit from this morning; stamping only the close means a
        session being watched right now has never been visited at all. Both,
        plus :meth:`viewers` for the "right now" case, and the reading is
        complete without the daemon having to tick anything.
        """
        self.last_visited_at = _utcnow()
        self._last_visit_mono = time.monotonic()

    def quiet_for(self, now: Optional[float] = None) -> float:
        """Seconds nothing has happened here: no meaningful screen change, no
        human keystroke, no viewer coming or going, counted from this
        incarnation's start. What the idle hold (daemon/hold.py) measures
        against its threshold; monotonic throughout, so a sleeping laptop or
        a clock change cannot make a session look older than it is.
        """
        now = time.monotonic() if now is None else now
        marks = [self._started_mono, self._last_human_input,
                 getattr(self, "_last_visit_mono", 0.0)]
        idle = self.tracker.idle_for(now)
        quiet = now - max(marks)
        if idle is not None:
            quiet = min(quiet, idle)
        return max(0.0, quiet)

    def viewers(self) -> int:
        """How many viewer sockets are attached to this session right now.

        The subscriber set *is* the viewer set: ``subscribe`` has exactly one
        caller, the terminal WebSocket. So this counts eyes on the terminal —
        a browser tab or a ``claunch attach`` — and nothing else.
        """
        return len(self._subscribers)

    def last_activity_at(self) -> Optional[str]:
        """When the screen last changed in a way that was not an animation.

        Derived here rather than stamped in the sampling loop, and that is the
        whole performance story: :meth:`_sample_loop` already asks the tracker
        this question every SAMPLE_INTERVAL, so keeping a wall-clock copy up
        to date would mean formatting a timestamp several times a second for
        every session on the machine, forever, for a line nobody is reading
        most of the time. Instead the tracker's monotonic answer is converted
        the moment somebody actually asks — once per session per poll —
        against the offset between the two clocks.

        ``last_output_at`` cannot stand in for this. It moves on every byte,
        and claude's TUI animates a spinner and an elapsed-time counter while
        it waits for you, so raw output never goes quiet and that stamp reads
        "just now" on a session that has done nothing for an hour. The
        tracker exists precisely to tell those apart.

        ``None`` before the first sample, and after a daemon restart: this is
        read off *this* incarnation's screen history, which a restarted
        session does not have. Empty is the honest answer there.
        """
        mono = self.tracker.last_meaningful_change()
        if mono is None:
            return None
        cached = self._activity_stamp
        if cached is not None and cached[0] == mono:
            # Same change as the last ask: the two clocks drift (NTP slew,
            # WSL clock sync) and the stamp is truncated to seconds, so
            # re-deriving it can step it back a second. Keep the first answer.
            return cached[1]
        ago = max(0.0, time.monotonic() - mono)
        stamp = datetime.fromtimestamp(time.time() - ago, timezone.utc).isoformat(
            timespec="seconds"
        )
        self._activity_stamp = (mono, stamp)
        return stamp

    def _broadcast(self, item: Tuple[str, object]) -> None:
        dead = []
        for q in self._subscribers:
            try:
                q.put_nowait(item)
            except asyncio.QueueFull:
                dead.append(q)  # slow consumer: drop it, it can reattach
        for q in dead:
            self._subscribers.discard(q)
            self.set_viewer_focused(q, False)
            self.release_size(q)

    # ------------------------------------------------------------------ #
    # views
    # ------------------------------------------------------------------ #
    def _delivery_queue(self) -> list:
        """The waiting-delivery list, created on first use (see queue_delivery)."""
        queue = getattr(self, "_pending_deliveries", None)
        if queue is None:
            queue = []
            self._pending_deliveries = queue
        return queue

    def pending_deliveries(self) -> list:
        """Automated messages accepted for this session and not yet typed.

        Oldest first, which is the order they will be written in. Each is a
        preview, not the message: the rail shows that something is waiting
        and roughly what, and the message itself arrives in the terminal.
        """
        return [dict(record) for record in self._delivery_queue()]

    def info(self) -> dict:
        return {
            **self.sdef.to_dict(),
            # Always present (None before the first launch's capture), so a
            # session row has the same keys before and after its snapshot is
            # written by a background launch.
            "settings_snapshot": self.sdef.settings_snapshot,
            # Which key of the profile's pool this session's process is on
            # (see the attribute). Separate from ``key_id``, which is the pin
            # the operator chose: a session can run on a strategy-picked key
            # with no pin at all, and the pin can be set for a launch that has
            # not happened yet.
            "launched_key": self.launched_key,
            "status": self.status(),
            "pid": self.pid,
            "exit_code": self.exit_code,
            "created_at": self.created_at,
            "last_output_at": self.last_output_at,
            # The three "has anyone been here" readings the rail draws: when
            # a person last looked, when a person last typed, and when the
            # session itself last did something visible. Separate facts —
            # a session can be working hard with nobody watching, or watched
            # all day while doing nothing — and the row shows all three
            # rather than collapsing them into one "active" word.
            "last_visited_at": self.last_visited_at,
            "last_input_at": self.last_input_at,
            "last_activity_at": self.last_activity_at(),
            # Seconds the session has been idle by the daemon's own judgement
            # (:meth:`idle_since`), ``None`` while it is busy or starting. Not
            # a stamp: the harness decides what idle means (a parked pi by
            # PTY silence, claude by its screen and turn marker), and
            # ``claunch gate session-idle`` reads this to end a task-less
            # run (gds-job-v2, claunch-fvbz0). Not on the rail poll's list.
            "idle_for": self.idle_since(),
            # How much the screen moved in the last minute (rows, see
            # IdleTracker.moved_rows): the rail grades a busy dot by it, so
            # a turn streaming a reply and one parked on a tool call stop
            # reading as the same yellow. Absent on a DeadSession, which has
            # no screen to have moved.
            "moved_rows": self.tracker.moved_rows(time.monotonic()),
            "viewers": self.viewers(),
            "exited_at": self.exited_at,
            "archived_at": self.archived_at,
            "paused_at": self.paused_at,
            "held_at": self.held_at,
            "hold_pinned_at": self.hold_pinned_at,
            "delayed_at": self.delayed_at,
            "failed_at": self.failed_at,
            "ended_by": self.ended_by,
            # A person's standing "type nothing in here" (:meth:`delivery_held`).
            # On the list poll rather than only on the per-session queued
            # endpoint, because the rail draws one row per session and the
            # question it answers — which of these did I pin shut — is asked
            # of the whole fleet at once.
            "delivery_hold": self.delivery_held(),
            # What has been accepted for this session and is still waiting to
            # be typed into it. On the rail poll for the same reason the hold
            # is: the question is asked of the fleet, not of one session.
            "pending_deliveries": self.pending_deliveries(),
            # Whether the harness is (or just finished) compacting this
            # session's context — see :mod:`compacting`. Live sessions only:
            # a DeadSession has no stream for the notice to ride.
            "compacting": self._compacting.compacting,
            # The last harness fault this session painted — an exhausted
            # plan, a rejected login, an API/network error (see
            # :mod:`session_fault`). ``None`` until one is seen; an expired
            # record stays with ``active: false`` so the row can explain
            # itself after the window closed.
            "fault": self.fault(),
        }


class SessionGone(Exception):
    """Raised when acting on a session whose child already exited."""


class KeyboardHeld(Exception):
    """Raised when a write is refused because a human is typing there.

    The raw passthrough's answer to a hold it cannot wait out
    (:meth:`Session.send_keys`, and the ``/keys`` endpoint behind
    ``claunch send-keys``). Distinct from :class:`SessionGone`: the session is
    perfectly alive and the keys are perfectly valid — they were simply aimed
    at a line somebody else is in the middle of writing.
    """


class DeadSession(_StateNotified):
    """The record of a session that is no longer running.

    Sessions die with the daemon, but their *definitions* outlive it, and so
    does the right to revive them: on restart everything the previous daemon
    did not relaunch — already exited, created ``--no-restore``, or a relaunch
    that failed — comes back as one of these instead of being forgotten, so
    ``claunch respawn`` (and the web UI's resume) still reach it. Archive keeps
    this record; explicit DELETE and ``clear-sessions`` drop it.

    It answers the read-only surface a viewer needs (list, capture, attach to
    read the final screen — replayed from the raw log) and raises
    :class:`SessionGone` for anything that needs a live child.
    """

    exited = _StateField("exited", True)

    def __init__(
        self,
        sdef: SessionDef,
        *,
        exit_code: Optional[int] = None,
        pid: Optional[int] = None,
        created_at: Optional[str] = None,
        last_output_at: Optional[str] = None,
        last_visited_at: Optional[str] = None,
        last_input_at: Optional[str] = None,
        exited_at: Optional[str] = None,
        archived_at: Optional[str] = None,
        paused_at: Optional[str] = None,
        held_at: Optional[str] = None,
        hold_pinned_at: Optional[str] = None,
        delayed_at: Optional[str] = None,
        failed_at: Optional[str] = None,
        swept_at: Optional[str] = None,
        ended_by: Optional[dict] = None,
        scrollback: int = 5000,
        idle_threshold: float = 2.0,
    ) -> None:
        self.sdef = sdef
        self.exit_code = exit_code
        self.pid = pid
        self.created_at = created_at or _utcnow()
        self.last_output_at = last_output_at
        # Carried across the restart with the rest of the record: "when did I
        # last look in on this one" is a question about a session that is
        # mostly worth asking once it has stopped answering for itself.
        self.last_visited_at = last_visited_at
        self.last_input_at = last_input_at
        self.exited_at = exited_at
        self.archived_at = archived_at
        self.paused_at = paused_at
        self.held_at = held_at
        self.hold_pinned_at = hold_pinned_at if held_at else None
        self.delayed_at = delayed_at
        self.failed_at = failed_at
        self.swept_at = swept_at
        self.ended_by = ended_by
        #: A retired record was not ended by the OS in this daemon's lifetime,
        #: whatever its exit code says; see Session.ended_by_os.
        self.ended_by_os = False
        self.idle_threshold = idle_threshold
        self._scrollback = scrollback
        self._screen: Optional[ScreenState] = None

    @property
    def screen(self) -> ScreenState:
        """The session's last screen, rebuilt on first use.

        Replaying a log through pyte is not free, and most records are never
        looked at — so this stays unbuilt until someone captures or attaches.
        A capture handler awaits :meth:`screen_synced` first, which builds it
        on a worker thread (claunch-0ephi.6); this property is the
        synchronous build for callers that cannot await.
        """
        if self._screen is None:
            self._screen = self._build_screen()
        return self._screen

    def _build_screen(self) -> ScreenState:
        screen = ScreenState(
            self.sdef.cols, self.sdef.rows, history=self._scrollback
        )
        self._replay_into(screen)
        return screen

    async def screen_synced(self) -> None:
        """Build the replayed grid off the event loop, before a capture reads it."""
        if self._screen is None:
            self._screen = await asyncio.to_thread(self._build_screen)

    def _replay_into(self, screen: ScreenState) -> None:
        path = paths.session_log(self.sdef.name)
        try:
            size = path.stat().st_size
            with open(path, "rb") as fh:
                if size > REPLAY_TAIL_BYTES:
                    fh.seek(size - REPLAY_TAIL_BYTES)
                data = fh.read()
        except OSError:
            return  # no log (or unreadable): an empty screen is honest enough
        # Slice, like the live feeder: one call over the whole tail is the
        # multi-second render this change exists to keep off the loop
        # (claunch-0ephi.6). Modes are tracked over the whole tail at once —
        # the repaint and the attach handshakes read them.
        screen.track_modes(data)
        for at in range(0, len(data), REPLAY_SLICE_BYTES):
            screen.feed_render(data[at:at + REPLAY_SLICE_BYTES])

    # ------------------------------------------------------------------ #
    # the live surface: nothing to drive any more
    # ------------------------------------------------------------------ #
    def _gone(self) -> SessionGone:
        return SessionGone(
            f"session {self.sdef.name!r} has exited "
            f"(respawn it to get a live terminal back)"
        )

    async def send_keys(self, args: List[str], *, literal: bool = False) -> bytes:
        raise self._gone()

    async def paste(self, text: str, *, enter: bool = False) -> bytes:
        raise self._gone()

    async def deliver(
        self, text: str, *, force: bool = False, wait_for_draft: bool = False,
        before=None,
    ) -> bool:
        return await _deliver_after_hold(
            self, text, force=force, wait_for_draft=wait_for_draft, before=before
        )

    def queue_delivery(self, text: Union[str, Callable[[], str]], *,
                       on_done: Optional[Callable[[bool], None]] = None,
                       before=None) -> bool:
        enqueue = getattr(self, "queue_on_message", None)
        if not (enqueue and self.held_at):
            return False
        if callable(text):
            text = text()
        return bool(text and enqueue(self.sdef.name, text, by=_DELIVERY_WAKE.get()))

    async def write_bytes(self, data: bytes, writer: object = None) -> None:
        raise self._gone()

    def forget_writer(self, writer: object) -> None:
        return None  # there is no PTY left holding anything for it

    def resize(self, cols: int, rows: int) -> None:
        raise self._gone()

    def kill(self, *, force: bool = False, by: Optional[dict] = None) -> None:
        return None

    async def shutdown(self, grace: float = 5.0) -> None:
        return None

    # ------------------------------------------------------------------ #
    # the passive surface: same answers a live session would give
    # ------------------------------------------------------------------ #
    def status(self, threshold: Optional[float] = None) -> str:
        return STATUS_EXITED

    def idle_since(self) -> Optional[float]:
        return None

    def note_human_input(
        self,
        *,
        at_terminal: bool = False,
        data: Optional[bytes] = None,
        composing: bool = False,
    ) -> None:
        return None  # nobody is typing at a terminal that no longer exists

    def draft_open(self) -> bool:
        return False  # and nothing of theirs is left half-written in it

    def keyboard_busy(
        self, guard: Optional[float] = None, *, terminal_only: bool = False
    ) -> bool:
        return False

    def delivery_held(self) -> bool:
        return False  # nothing to hold back from a terminal that is gone

    def set_delivery_hold(self, held: bool) -> bool:
        return False  # and no way to hold it: the answer is always "open"

    def reminders_paused(self) -> bool:
        return False  # no terminal remains for a reminder to reach

    def set_reminder_pause(self, paused: bool) -> bool:
        return False

    def capture(self, *, history: bool = False) -> List[str]:
        return self.screen.render_history() if history else self.screen.render_screen()

    async def wait_for(self, state: str, *, timeout: float, threshold: float) -> str:
        return STATUS_EXITED  # exited satisfies both 'idle' and 'exited'

    def subscribe(self, *, focused: bool = True) -> asyncio.Queue:
        # ``focused`` is accepted so this matches the live session's signature;
        # there is no rendering and no history left for it to change here.
        return asyncio.Queue(maxsize=1)  # nothing will ever be published to it

    def notify(self, text: str, *, ttl=None, level: str = "info") -> int:
        return 0  # no live viewers to show it to

    def announce_line_sync(self, frame: dict) -> int:
        return 0  # no live viewers to show it to

    def unsubscribe(self, q: asyncio.Queue) -> None:
        return None

    def set_viewer_focused(self, viewer: object, focused: bool) -> None:
        return None

    def size_owner(self) -> Optional[object]:
        return None

    def claim_size(self, viewer: object, *, force: bool = False) -> bool:
        # Nothing to contest: there is no PTY left to size, and a resize sent
        # here goes on to be dropped as it always was (resize raises
        # SessionGone), without an answer the viewer never used to get.
        return True

    def release_size(self, viewer: object) -> None:
        return None

    def note_visit(self) -> None:
        # Reading the last screen of a session that is over still counts as
        # looking in on it — that is most of what these records are opened
        # for — so the visit is recorded here exactly as on a live one.
        self.last_visited_at = _utcnow()

    def viewers(self) -> int:
        return 0  # subscribe() hands out a queue nothing publishes to

    def last_activity_at(self) -> Optional[str]:
        return None  # no tracker, no screen history: nothing honest to say

    def info(self) -> dict:
        return {
            **self.sdef.to_dict(),
            "settings_snapshot": self.sdef.settings_snapshot,
            "status": STATUS_EXITED,
            "pid": self.pid,
            "exit_code": self.exit_code,
            "created_at": self.created_at,
            "last_output_at": self.last_output_at,
            "last_visited_at": self.last_visited_at,
            "last_input_at": self.last_input_at,
            "last_activity_at": self.last_activity_at(),
            "viewers": self.viewers(),
            "exited_at": self.exited_at,
            "archived_at": self.archived_at,
            "paused_at": self.paused_at,
            "held_at": self.held_at,
            "hold_pinned_at": self.hold_pinned_at,
            "delayed_at": self.delayed_at,
            "failed_at": self.failed_at,
            "ended_by": self.ended_by,
            "delivery_hold": self.delivery_held(),  # always False; see above
            "pending_deliveries": [],   # nothing is queued for a session that ended
            # A record has no live screen to scan, so a fault it showed while
            # running is gone -- except the one the fault-pause clock stopped
            # it for, which that clock wrote to the session directory.
            "fault": self.fault(),
        }

    def fault(self) -> Optional[dict]:
        """The fault the fault-pause clock stopped this session for, or None.

        A pause kills the process, so the live reading (:mod:`session_fault`,
        taken off the screen) dies with it and this record answered ``None``
        for the days between the pause and its reset -- a session visibly
        stopped with nothing on the dashboard saying why (claunch-9djny.1).
        While the pause is still in force (not unpaused, not archived) and
        the record on disk is that pause's, its fault is answered here in the
        shape a live reading has, with ``source: "pause-record"``.
        """
        # Imported here: fault_pause imports this module for STATUS_IDLE.
        from . import fault_pause

        return fault_pause.paused_fault(self)
