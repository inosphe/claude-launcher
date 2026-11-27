"""A delivery must not land inside a line a human is still writing.

The keyboard guard used to be a stopwatch: "did anyone press a key in the
last few seconds". Two things fall through a stopwatch, and both of them
were reported from the web terminal as a message spliced into a half-typed
prompt.

* **The thinking pause.** Writing a paragraph is not a continuous stream of
  keystrokes. People stop to read, to look something up, to choose a word —
  regularly for longer than ``TYPING_GUARD``. The composer is still full;
  the stopwatch says the keyboard is free.
* **The long prompt.** Every wait here is bounded, and the bound used to end
  in *type it anyway*: ``TYPING_HOLD_TIMEOUT`` seconds of composing and the
  paste went in regardless. A long prompt therefore did not risk a splice,
  it guaranteed one — which is why short messages "worked fine" and real
  ones did not.

So the guard tracks the composer's *state* as well as the keyboard's
timing: the keys themselves say whether an unsent line exists (a draft is
opened by typing and closed by the human's own Enter, ``C-c`` or ``C-u`` —
never by a timer), and while one is open no automated write may land. The
message is not lost and not stored anywhere new: ``deliver`` returns False
with nothing typed, so the sender keeps it exactly as it was and the next
attempt goes in behind the human's Enter.
"""

from __future__ import annotations

import asyncio
import sys
import time

import pytest

from claude_launcher import store
from claude_launcher.daemon import session as session_mod
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.screen import ScreenState
from claude_launcher.daemon.session import KeyboardHeld

BEARER = {"Authorization": "Bearer sekrit"}


def _fake_session(*, bracketed: bool = True):
    """A stand-in Session wired to the real guard, deliver and passthrough."""
    writes: list = []

    class FakeSession:
        exited = False
        sdef = SessionDef(name="s")
        screen = ScreenState(80, 24)
        idle_threshold = 0.0
        _last_human_input = 0.0
        _last_terminal_input = 0.0
        _draft_open = False
        _draft_uncommitted = False
        paste = session_mod.Session.paste
        deliver = session_mod.Session.deliver
        _deliver = session_mod.Session._deliver
        send_keys = session_mod.Session.send_keys
        submit_open_draft = session_mod.Session.submit_open_draft
        _await_readable = session_mod.Session._await_readable
        await_keyboard_quiet = session_mod.Session.await_keyboard_quiet
        _complete_keystroke_frame = session_mod.Session._complete_keystroke_frame
        _carried_paste = session_mod.Session._carried_paste
        note_human_input = session_mod.Session.note_human_input
        keyboard_busy = session_mod.Session.keyboard_busy
        draft_open = session_mod.Session.draft_open

        def status(self, threshold=None):
            return session_mod.STATUS_IDLE

        async def write_bytes(self, data: bytes) -> None:
            writes.append(data)

    s = FakeSession()
    s._delivery_lock = asyncio.Lock()
    s._started_mono = time.monotonic()
    s._input_ready = True
    if bracketed:
        s.screen.feed(b"\x1b[?2004h")
    return s, writes


# --------------------------------------------------------------------------- #
# what the keys themselves say about the composer
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "data, expected",
    [
        (b"hello", (5, False)),           # plain typing, one per character
        ("한글".encode(), (2, False)),     # ...not one per UTF-8 byte
        (b" ", (1, False)),               # a space is a character too
        (b"\r", (0, True)),               # Enter submits: the composer empties
        (b"\n", (0, True)),
        (b"\x03", (0, True)),             # C-c discards the line
        (b"\x15", (0, True)),             # C-u kills it
        (b"\x1b\r", (1, False)),          # Alt/Shift-Enter: a newline IN the draft
        (b"\\\r", (2, False)),            # ...and its backslash spelling
        (b"\x1b[A", (0, False)),          # an arrow key is not typing
        (b"\x1bOB", (0, False)),          # ...in either encoding
        (b"\x1b", (0, False)),            # a lone Escape decides nothing
        (b"\x7f", (-1, False)),           # backspace removes a character
        (b"\x08", (-1, False)),           # ...in either encoding
        (b"\x1b[3~", (-1, False)),        # Delete forward removes one too
        (b"hi\x7f\x7f", (0, False)),      # typed and erased: nothing left
        (b"\x1b[200~hi\x1b[201~", (2, False)),  # a paste fills the composer
        (b"\x1b[200~a\nb\x1b[201~", (3, False)),  # a paste line break stays in it
        (b"ab\rcd", (2, True)),           # sent, then started again
        (b"ab\r", (0, True)),             # ...and the other way round
        # the terminal's own replies carry printable payloads nobody typed
        (b"\x1b]11;rgb:1e1e/1e1e/1e1e\x1b\\", (0, False)),  # OSC colour reply
        (b"\x1b]10;rgb:ffff/ffff/ffff\x07", (0, False)),     # ...BEL-terminated
        (b"\x1bP>|xterm.js(5.5.0)\x1b\\", (0, False)),       # DCS XTVERSION
        (b"\x1b[M #!", (0, False)),        # X10 mouse press: three raw bytes
        (b"\x1b[<0;12;5M\x1b[<0;12;5m", (0, False)),  # SGR mouse click
        (b"\x1b[I", (0, False)),           # focus in
        (b"\x1b[?62;22c", (0, False)),     # DA1 reply
        (b"\x1b]11;rgb:0/0/0\x07hi", (2, False)),  # a reply, then real typing
        (b"hi\x1b[M #!\r", (0, True)),     # typing, a click, then Enter
    ],
)
def test_draft_edit_is_counted_in_characters(data, expected):
    """``(0, False)`` matters as much as the rest: a key that says nothing
    about the composer must CHANGE nothing. An arrow key pressed inside a
    half-written prompt is still a half-written prompt."""
    delta, cleared, _ = session_mod.draft_edit_from_bytes(data)
    assert (delta, cleared) == expected


@pytest.mark.parametrize(
    "data, in_paste, expected",
    [
        (b"hi", False, False),                    # plain typing opens no paste
        (b"\x1b[200~", False, True),              # a start marker and no body yet
        (b"\x1b[200~hi\x1b[201~", False, False),  # both markers in one frame
        (b"line two\x1b[201~", True, False),      # and the end in the next frame
        (b"line two", True, True),                # body only: still inside it
        (b"\x1b[200~a\x1b[201~b", False, False),  # a paste, then typing after it
    ],
)
def test_the_paste_state_a_frame_ends_in_is_answered_with_the_frame(
    data, in_paste, expected
):
    """claunch-wzx2r.1: the start marker and the pasted text can land in
    different frames. The answer has to say which state the frame ended in,
    and to take the state it started in, or the reading of a frame depends on
    where the terminal happened to cut it."""
    assert session_mod.draft_edit_from_bytes(data, in_paste=in_paste)[2] is expected


def test_typing_then_erasing_every_character_leaves_no_draft():
    """claunch-wzx2r: the composer is empty but the daemon still held this
    session's mail. Backspace used to say "nothing changed", so the "draft
    open" set by the first keystroke outlived the line it was about and
    kept the session held for DRAFT_GUARD (180s) after the last character
    was deleted."""
    s, _ = _fake_session()
    s.note_human_input(at_terminal=True, data=b"hi")
    assert s.draft_open() is True
    s.note_human_input(at_terminal=True, data=b"\x7f")
    assert s.draft_open() is True  # one character left in the line
    s.note_human_input(at_terminal=True, data=b"\x7f")
    assert s.draft_open() is False


def test_erasing_with_home_and_the_delete_key_leaves_no_draft():
    """claunch-m2v4w: the same false positive through the other erase idiom.
    A line erased with Home + Delete (rather than Backspace) read as still
    unsent: ESC[3~ said "nothing changed", so the model kept the characters
    the Delete key had actually removed, and the empty composer held the
    session's mail for DRAFT_GUARD (180s) as a phantom unsent line."""
    s, _ = _fake_session()
    s.note_human_input(at_terminal=True, data=b"hi")
    assert s.draft_open() is True
    s.note_human_input(at_terminal=True, data=b"\x1b[H")  # cursor to the start
    s.note_human_input(at_terminal=True, data=b"\x1b[3~")
    assert s.draft_open() is True  # one character left in the line
    s.note_human_input(at_terminal=True, data=b"\x1b[3~")
    assert s.draft_open() is False


def test_draft_transitions_are_logged_for_diagnosis(caplog):
    """claunch-m2v4w: when the next held draft is reported as a false
    positive, the frames that built it have to be readable from the daemon
    log at debug level — without that line the next investigation
    reconstructs the model from nothing."""
    import logging

    s, _ = _fake_session()
    with caplog.at_level(logging.DEBUG, logger=session_mod.log.name):
        s.note_human_input(at_terminal=True, data=b"hi")
        s.note_human_input(at_terminal=True, data=b"\r")
    lines = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("draft s: chars=2 open=True") for m in lines)
    assert any(m.startswith("draft s: chars=0 open=False") for m in lines)


def test_the_count_is_characters_not_utf8_bytes():
    """Hangul is one character and three bytes. Counting bytes would need
    three backspaces to empty the composer, and the hold that survived the
    first two would be the same false positive in a different costume."""
    s, _ = _fake_session()
    s.note_human_input(at_terminal=True, data="한글".encode())
    assert s.draft_open() is True
    s.note_human_input(at_terminal=True, data=b"\x7f")
    assert s.draft_open() is True
    s.note_human_input(at_terminal=True, data=b"\x7f")
    assert s.draft_open() is False


def test_a_key_that_changes_nothing_leaves_an_open_draft_open():
    """The protection this guard exists for, restated after the counting
    change: arrows, a lone Escape and a mouse report all leave a half-written
    prompt exactly as it was."""
    s, _ = _fake_session()
    s.note_human_input(at_terminal=True, data=b"half a prompt")
    for frame in (b"\x1b[A", b"\x1b", b"\x1b[<0;12;5M", b"\x1b[I"):
        s.note_human_input(at_terminal=True, data=frame)
        assert s.draft_open() is True, frame


def test_an_escape_sequence_split_across_frames_is_still_one_key():
    """claunch-wzx2r, second branch: ``ESC[`` in one frame and the ``A`` that
    ends the arrow in the next. Read frame by frame the ``A`` is just a
    letter, and the daemon opened a draft over a composer nobody had
    touched."""
    s, _ = _fake_session()
    s.note_human_input(at_terminal=True, data=b"\x1b[")
    assert s.draft_open() is False
    s.note_human_input(at_terminal=True, data=b"A")  # the rest of the arrow
    assert s.draft_open() is False


def test_a_character_split_across_frames_is_counted_once():
    """ws.py waits for the rest of a character before it feeds the screen, and
    the keyboard is read the same way: half a Hangul syllable is not a
    character, and it is not two either."""
    s, _ = _fake_session()
    han = "한".encode()
    s.note_human_input(at_terminal=True, data=han[:1])
    s.note_human_input(at_terminal=True, data=han[1:])
    assert s.draft_open() is True
    s.note_human_input(at_terminal=True, data=b"\x7f")
    assert s.draft_open() is False, "one backspace must empty a one-character line"


def test_a_multiline_paste_leaves_the_draft_open():
    """A line break inside a bracketed paste is composer content, the same
    reading :class:`_SubmittedLineTracker` already takes: only the Enter
    after the end marker submits."""
    s, _ = _fake_session()
    s.note_human_input(
        at_terminal=True, data=b"\x1b[200~line one\nline two\x1b[201~"
    )
    assert s.draft_open() is True


def test_a_multiline_paste_split_across_frames_leaves_the_draft_open():
    """claunch-wzx2r.1: the same paste, cut by the terminal into the start
    marker and the body. Read frame by frame, the second frame began with a
    newline nobody had opened a paste with, so it was taken for a submit —
    the composer was cleared and the draft closed over a paste still being
    written."""
    s, _ = _fake_session()
    s.note_human_input(at_terminal=True, data=b"\x1b[200~")
    assert s.draft_open() is False, "the marker alone puts nothing in the composer"
    s.note_human_input(at_terminal=True, data=b"\n\x1b[201~")
    assert s.draft_open() is True


def test_a_paste_split_across_frames_counts_its_characters_once():
    """The count has to survive the boundary too, not just the open draft:
    the body of the split paste is one line of text, and one backspace still
    leaves a character behind."""
    s, _ = _fake_session()
    s.note_human_input(at_terminal=True, data=b"\x1b[200~line one")
    s.note_human_input(at_terminal=True, data=b"\nline two\x1b[201~")
    assert s._draft_chars == len(b"line one\nline two".decode())
    s.note_human_input(at_terminal=True, data=b"\x7f")
    assert s.draft_open() is True


def test_an_unfinished_paste_marker_does_not_swallow_a_later_enter(monkeypatch):
    """The other direction, and why the carried marker expires. A start
    marker whose body never arrives must not still be in force when somebody
    presses Enter: that Enter would read as a pasted line break, the draft
    would stay open, and the session's mail would be held over a composer the
    person did submit — the false hold claunch-wzx2r removed, by a new
    route."""
    monkeypatch.setattr(session_mod, "DRAFT_PARTIAL_TTL", 0.05)
    s, _ = _fake_session()
    s.note_human_input(at_terminal=True, data=b"half a prompt")
    s.note_human_input(at_terminal=True, data=b"\x1b[200~")
    time.sleep(0.1)  # longer than the carried fragment's life
    s.note_human_input(at_terminal=True, data=b"\r")
    assert s.draft_open() is False


@pytest.mark.parametrize(
    "data, expected",
    [
        (b"\x1b]11;rgb:0000/0000/0000\x1b\\", True),
        (b"\x1b[M #!\x1b[<35;10;4M", True),
        (b"\x1b[O\x1b[I", True),
        (b"\x1b[24;80R", True),
        (b"\x1b[A", False),               # an arrow is a key a person pressed
        (b"\x1b", False),
        (b"x", False),
        (b"\x1b[<0;1;1Mx", False),
        (b"", False),
    ],
)
def test_terminal_reports_are_told_apart_from_keys(data, expected):
    assert session_mod.is_terminal_report(data) is expected


def test_terminal_reports_neither_open_nor_prolong_a_draft(monkeypatch):
    """claunch-s5tjq: the web terminal sends xterm's own replies and mouse
    reports down the same socket as keys. An OSC colour reply or an X10
    click opened a draft over an empty composer, and every later mouse
    motion or focus report restarted its clock, so thread messages stayed
    held behind a line nobody had typed."""
    monkeypatch.setattr(session_mod, "DRAFT_GUARD", 0.1)
    s, _ = _fake_session()
    s.note_human_input(at_terminal=True, data=b"\x1b]11;rgb:0/0/0\x1b\\")
    s.note_human_input(at_terminal=True, data=b"\x1b[M #!")
    assert s.draft_open() is False
    assert s.keyboard_busy(terminal_only=True) is False
    # a real draft still lapses on its cap while the mouse keeps moving
    s.note_human_input(at_terminal=True, data=b"x")
    assert s.draft_open() is True
    time.sleep(0.06)
    s.note_human_input(at_terminal=True, data=b"\x1b[<35;10;4M")
    time.sleep(0.06)
    assert s.draft_open() is False


def test_submitted_line_tracker_handles_split_input_editing_and_paste():
    tracker = session_mod._SubmittedLineTracker()

    assert tracker.feed(b"/nex\x7fw") == []
    assert tracker.feed(b"\r") == ["/new"]
    assert tracker.feed(b"/new named chat\r") == ["/new named chat"]
    # A newline inside bracketed paste remains composer content. Only the
    # separate Enter after the end marker submits the multiline value.
    assert tracker.feed(b"\x1b[200~/new\nnot-a-command\x1b[201~") == []
    assert tracker.feed(b"\r") == ["/new\nnot-a-command"]
    # CRLF is one submission, not an empty second line.
    assert tracker.feed(b"next\r\n") == ["next"]


def test_a_thinking_pause_does_not_open_the_terminal_to_a_delivery(monkeypatch):
    """The first of the two holes, exactly as reported: type, pause longer
    than the stopwatch, and the line is still sitting there unsent."""
    monkeypatch.setattr(session_mod, "TYPING_GUARD", 0.05)
    s, _ = _fake_session()
    s.note_human_input(at_terminal=True, data=b"webui ")
    time.sleep(0.1)  # longer than the guard: a pause to think
    assert s.draft_open() is True
    assert s.keyboard_busy() is True
    # ...and their Enter is what ends it, not the clock
    s.note_human_input(at_terminal=True, data=b"\r")
    assert s.draft_open() is False
    assert s.keyboard_busy(terminal_only=True) is True  # still recent, though


def test_an_abandoned_draft_stops_holding_the_session_eventually(monkeypatch):
    """The cap, and the only thing it is for. A draft closes on a keypress,
    so one typed character and a walk to lunch would otherwise hold this
    session's mail forever — and with nobody at the keyboard there is
    nothing left to protect."""
    monkeypatch.setattr(session_mod, "DRAFT_GUARD", 0.1)
    s, _ = _fake_session()
    s.note_human_input(at_terminal=True, data=b"x")
    assert s.draft_open() is True
    time.sleep(0.15)
    assert s.draft_open() is False


def test_an_abandoned_composition_stops_holding_soon(monkeypatch):
    """The leak this guard is for: an IME syllable cancelled in the web
    terminal's textarea sends no closing bytes — no Enter, no C-c — so the
    draft the mark opened would hold this session's mail for the full
    DRAFT_GUARD over a composer that is, in fact, empty. Nothing has
    reached it, so the hold lapses on the short guard instead."""
    monkeypatch.setattr(session_mod, "DRAFT_GUARD", 100.0)
    monkeypatch.setattr(session_mod, "COMPOSING_GUARD", 0.1)
    s, _ = _fake_session()
    s.note_human_input(at_terminal=True, composing=True)
    assert s.draft_open() is True
    time.sleep(0.15)
    assert s.draft_open() is False


def test_committed_bytes_make_the_draft_a_real_one(monkeypatch):
    """A composition that does commit lands in the composer as bytes, and
    from then on it is an ordinary draft — held for DRAFT_GUARD, released
    by the human's own Enter, not by a timer."""
    monkeypatch.setattr(session_mod, "DRAFT_GUARD", 0.2)
    monkeypatch.setattr(session_mod, "COMPOSING_GUARD", 0.05)
    s, _ = _fake_session()
    s.note_human_input(at_terminal=True, composing=True)
    s.note_human_input(at_terminal=True, data="한".encode())
    time.sleep(0.1)  # past COMPOSING_GUARD, still inside DRAFT_GUARD
    assert s.draft_open() is True
    time.sleep(0.15)  # and then it does lapse
    assert s.draft_open() is False


def test_a_live_composition_still_holds_the_delivery():
    """While marks keep arriving — every keypress inside the syllable —
    the hold stands: the commit lands after the mark, and a delivery in
    that gap is the splice the marks exist to prevent."""
    s, _ = _fake_session()
    s.note_human_input(at_terminal=True, composing=True)
    assert s.draft_open() is True
    assert s.keyboard_busy(terminal_only=True) is True


def test_send_keys_does_not_open_a_draft_of_its_own():
    """``send-keys`` types a line and its Enter together. If its own text
    opened a draft, the next automated line would wait behind a composer
    nobody is sitting at — and a script driving a session would deadlock
    against itself."""
    s, _ = _fake_session()
    asyncio.run(s.send_keys(["hello"]))
    assert s.draft_open() is False


# --------------------------------------------------------------------------- #
# the rule: no automated write into a half-written line
# --------------------------------------------------------------------------- #
def test_deliver_refuses_rather_than_splicing_into_an_unsent_line(monkeypatch):
    """The second hole. The hold is bounded — it must be, a background sender
    cannot be parked forever — but running out of patience is not a licence
    to type into somebody's sentence. Nothing is written, nothing is stored,
    and False hands the message back to the sender it came from."""
    monkeypatch.setattr(session_mod, "TYPING_HOLD_TIMEOUT", 0.2)
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    s, writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"a long prompt in progress")

    assert asyncio.run(s.deliver("mesh: hello")) is False
    assert writes == [], "pasted into a line the human had not sent"


def test_an_abandoned_composer_is_cleared_rather_than_typed_into(monkeypatch):
    """The hold lapsing does not empty the composer.

    ``DRAFT_GUARD`` stops the *hold* after a while; the text somebody typed
    is still sitting in the line. Pasting over it splices the delivery into
    a line nobody is writing, and the Enter that submits the paste carries
    that line with it — which is what turned a nudge into a shell script:
    the abandoned line was ``!``, the harness's bash-mode marker, so the
    submitting Enter ran the pasted block as a command (claunch-n8tji).

    So the stale line is discarded with ``C-u`` first. Clearing it loses
    text typed at least ``DRAFT_GUARD`` ago; submitting it would run it.

    ``C-u`` alone is not enough for this line, and that is the second half
    of the bug: the ``!`` opened a *mode*, and a mode is not a line — the
    ``!`` never entered the query, so emptying the query leaves the mode
    on and the paste below is still run as a shell script (s954-rev2's
    review of claunch-n8tji). A backspace in the emptied query is the key
    that closes it, and it is the only one of the three that does not also
    cut off the session's own turn.
    """
    monkeypatch.setattr(session_mod, "DRAFT_GUARD", 0.1)
    # Past DRAFT_GUARD the keystroke is also past TYPING_GUARD in practice
    # (180 s vs 5 s); left at 5 s, deliver() would wait it out here.
    monkeypatch.setattr(session_mod, "TYPING_GUARD", 0.1)
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    monkeypatch.setattr(session_mod, "delivery_stamp", lambda: "[T]")
    s, writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"!")
    assert s.draft_open() is True
    time.sleep(0.15)
    assert s.draft_open() is False, "the hold should have lapsed by now"
    assert s._draft_chars == 1, "but the line is still in the composer"

    assert asyncio.run(s.deliver("mesh: hello")) is True
    # C-u empties the composer, the backspace leaves bash mode, and only
    # then is the message pasted and sent.
    assert writes == [
        b"\x15",
        b"\x7f",
        b"\x1b[200~[T]\rmesh: hello\x1b[201~",
        b"\r",
    ]
    assert s._draft_chars == 0
    assert s.draft_open() is False


def test_an_abandoned_line_that_did_not_open_bash_mode_gets_no_extra_key(
    monkeypatch,
):
    """The mode-exit key is for the line that needs it.

    ``!`` opens bash mode; an ordinary abandoned line does not. Sending a
    backspace there would be a keystroke nobody asked for in a harness whose
    composer is already empty, so the head of the line decides.
    """
    monkeypatch.setattr(session_mod, "DRAFT_GUARD", 0.1)
    # Past DRAFT_GUARD the keystroke is also past TYPING_GUARD in practice
    # (180 s vs 5 s); left at 5 s, deliver() would wait it out here.
    monkeypatch.setattr(session_mod, "TYPING_GUARD", 0.1)
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    monkeypatch.setattr(session_mod, "delivery_stamp", lambda: "[T]")
    s, writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"an old thought")
    time.sleep(0.15)
    assert s.draft_open() is False

    assert asyncio.run(s.deliver("mesh: hello")) is True
    assert writes == [b"\x15", b"\x1b[200~[T]\rmesh: hello\x1b[201~", b"\r"]
    assert s._draft_head == ""


def test_a_live_draft_is_still_refused_rather_than_cleared(monkeypatch):
    """Clearing is only for a line the human has left. One they are still
    writing is refused, as before — nothing is discarded behind their back."""
    monkeypatch.setattr(session_mod, "TYPING_HOLD_TIMEOUT", 0.2)
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    s, writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"!")

    assert asyncio.run(s.deliver("mesh: hello")) is False
    assert writes == [], "cleared a line the human was still writing"
    assert s._draft_chars == 1


def test_the_delivery_lands_the_moment_the_human_sends_their_own_line(
    monkeypatch,
):
    """And the wait really is theirs to end: no timer, no window, just their
    Enter. This is what makes refusing safe — the delay is 'until they send
    the prompt they are typing', which is where the message wanted to go
    anyway."""
    monkeypatch.setattr(session_mod, "TYPING_GUARD", 0.0)
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    monkeypatch.setattr(session_mod, "delivery_stamp", lambda: "[T]")
    s, writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"my own prompt")

    async def run():
        sending = asyncio.ensure_future(s.deliver("mesh: hello"))
        await asyncio.sleep(0.3)
        assert writes == []
        s.note_human_input(at_terminal=True, data=b"\r")  # they hit Enter
        assert await asyncio.wait_for(sending, timeout=5) is True

    asyncio.run(run())
    assert writes == [b"\x1b[200~[T]\rmesh: hello\x1b[201~", b"\r"]


# --------------------------------------------------------------------------- #
# ...and the one exception to it: a person who says "deliver now"
# --------------------------------------------------------------------------- #
def test_a_forced_delivery_submits_the_unsent_line_instead_of_refusing(
    monkeypatch,
):
    """The refusal above is right for a background sender and wrong for the
    only sender that is a human pressing a button: it answers "still waiting"
    to somebody who is watching, which is the same as answering nothing.

    So ``force`` delivers — and still does not splice. The unsent line is
    SUBMITTED first, as its own bare CR, and the paste lands on the composer
    that clears behind it. Both texts survive whole, in the order they were
    written, which is the part of the refusal worth keeping.
    """
    monkeypatch.setattr(session_mod, "FORCE_TYPING_GRACE", 0.05)
    monkeypatch.setattr(session_mod, "FORCE_DRAFT_SETTLE", 0.0)
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    monkeypatch.setattr(session_mod, "delivery_stamp", lambda: "[T]")
    s, writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"a long prompt in progress")

    assert s.draft_open() is True
    assert asyncio.run(s.deliver("mesh: hello", force=True)) is True
    # Their Enter first — the line goes to the agent as they wrote it — then
    # the delivery as a separate message. Never one write containing both.
    assert writes == [
        b"\r",
        b"\x1b[200~[T]\rmesh: hello\x1b[201~",
        b"\r",
    ]


def test_a_forced_delivery_does_not_park_for_the_background_sender_s_timeout(
    monkeypatch,
):
    """The wait shortens as well as ending differently. ``force`` is reached
    through an HTTP request somebody is holding open, and the ordinary
    ``TYPING_HOLD_TIMEOUT`` would spend half a minute of it before doing what
    it was always going to do."""
    monkeypatch.setattr(session_mod, "TYPING_HOLD_TIMEOUT", 30.0)
    monkeypatch.setattr(session_mod, "FORCE_TYPING_GRACE", 0.05)
    monkeypatch.setattr(session_mod, "FORCE_DRAFT_SETTLE", 0.0)
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    monkeypatch.setattr(session_mod, "delivery_stamp", lambda: "[T]")
    s, writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"still typing")

    started = time.monotonic()
    assert asyncio.run(s.deliver("mesh: hello", force=True)) is True
    assert time.monotonic() - started < 5.0, (
        "a forced delivery waited out the background sender's hold"
    )
    assert writes[0] == b"\r"


def test_a_forced_delivery_with_a_quiet_keyboard_writes_nothing_extra(
    monkeypatch,
):
    """No draft, no stray CR. The submitted line exists to clear a composer
    that has something in it; sending one into an empty composer would put a
    blank message in somebody's transcript every time the button is used on
    an idle session."""
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    monkeypatch.setattr(session_mod, "delivery_stamp", lambda: "[T]")
    s, writes = _fake_session()

    assert s.draft_open() is False
    assert asyncio.run(s.deliver("mesh: hello", force=True)) is True
    assert writes == [b"\x1b[200~[T]\rmesh: hello\x1b[201~", b"\r"]


def test_keys_that_leave_no_draft_still_get_the_old_bounded_hold(monkeypatch):
    """The refusal is scoped to a half-written line, not to a busy keyboard.
    Thirty seconds of arrows and modifiers leaves the composer empty, there
    is nothing for the paste to land in, and the bound goes on meaning what
    it always meant: delayed, then delivered."""
    monkeypatch.setattr(session_mod, "TYPING_HOLD_TIMEOUT", 0.2)
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    monkeypatch.setattr(session_mod, "delivery_stamp", lambda: "[T]")
    s, writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"\x1b[A")  # an arrow, not a line

    assert asyncio.run(s.deliver("mesh: hello")) is True
    assert writes == [b"\x1b[200~[T]\rmesh: hello\x1b[201~", b"\r"]


def test_send_keys_text_is_refused_rather_than_spliced(monkeypatch):
    """The path the report actually named. There is no queue behind this
    door — the sender is a person or an agent running ``claunch send-keys``
    — so the honest answer is an error it can retry, not a line typed
    through somebody's prompt."""
    monkeypatch.setattr(session_mod, "TYPING_HOLD_TIMEOUT", 0.2)
    s, writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"half a prompt")

    with pytest.raises(KeyboardHeld):
        asyncio.run(s.send_keys(["do X", "Enter"]))
    assert writes == []


def test_forced_send_keys_submits_open_draft_and_sends_prompt(monkeypatch):
    """The operator's explicit web send preserves an open prompt and is
    bounded by the short forced grace instead of the background 30s hold."""
    monkeypatch.setattr(session_mod, "FORCE_TYPING_GRACE", 0.01)
    monkeypatch.setattr(session_mod, "FORCE_DRAFT_SETTLE", 0.0)
    s, writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"half a prompt")

    asyncio.run(s.send_keys(["do X", "Enter"], force=True))

    assert writes == [b"\r", b"do X", b"\r"]
    assert s.draft_open() is False


@pytest.mark.parametrize("args", [["Enter"], ["C-c"], ["Escape"], ["Up"]])
def test_bare_keys_still_go_through_an_open_draft(monkeypatch, args):
    """Unchanged, and deliberately: an interrupt is wanted the instant it was
    sent, and it carries no text to splice. ``C-c`` reaching a session whose
    operator is mid-sentence is the whole reason someone reaches for it."""
    monkeypatch.setattr(session_mod, "TYPING_HOLD_TIMEOUT", 30.0)
    s, writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"half a prompt")

    asyncio.run(asyncio.wait_for(s.send_keys(args), timeout=1))
    assert len(writes) == 1


# --------------------------------------------------------------------------- #
# bash mode: a mode, not a line, so it survives the line being emptied
# --------------------------------------------------------------------------- #
def test_c_u_empties_the_query_and_keeps_bash_mode():
    """The fact the whole state field exists for.

    ``!`` opens Claude Code's bash mode and never enters the query, so the
    composer is empty and still a shell. ``C-u`` empties the query; the mode
    stays on, and the next Enter runs whatever follows (claunch-n8tji.1). The
    character count cannot carry this — it is back to zero — so the mode is
    tracked on its own.
    """
    s, _writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"!")
    assert s._bash_mode is True
    assert s._draft_chars == 1

    s.note_human_input(at_terminal=True, data=b"\x15")
    assert s._draft_chars == 0
    assert s.draft_open() is False
    assert s._bash_mode is True, "C-u does not leave bash mode"


def test_submitting_or_erasing_the_line_leaves_bash_mode():
    """The two keys that do end it. A submit runs the command and the mode
    goes with the line; a backspace in the empty query is the key this
    daemon sends to leave the mode, so a human pressing it has left too."""
    s, _writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"!ls")
    assert s._bash_mode is True

    s.note_human_input(at_terminal=True, data=b"\r")
    assert s._bash_mode is False, "a submitted shell command left the mode"

    s.note_human_input(at_terminal=True, data=b"!")
    # The first backspace deletes the line's only character; the mode is
    # still on and the query is empty only after it. The second one lands on
    # that empty query and is the key that leaves the mode.
    s.note_human_input(at_terminal=True, data=b"\x7f")
    assert s._bash_mode is True, "deleting a character is not the exit key"
    s.note_human_input(at_terminal=True, data=b"\x7f")
    assert s._bash_mode is False, "the exit key was pressed"


def test_delete_forward_on_an_empty_shell_line_does_not_end_the_mode():
    """Backspace and Delete subtract a character alike, but only on a line
    that has one. On the empty query a backspace leaves the mode and Delete
    does nothing, so treating the two as one would send the next message
    into the shell (claunch-n8tji.1)."""
    s, _writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"!")
    s.note_human_input(at_terminal=True, data=b"\x15")

    s.note_human_input(at_terminal=True, data=b"\x1b[3~")
    assert s._bash_mode is True

    s.note_human_input(at_terminal=True, data=b"\x7f")
    assert s._bash_mode is False


def test_a_frame_that_types_then_erases_leaves_the_mode_on(monkeypatch):
    """Order inside one keystroke frame is the whole judgement.

    ``b"l\\x7f"`` ends with an empty composer, but its backspace deleted a
    character — that is not the key that leaves bash mode, which only works
    on an already empty query. Reading the frame's net count instead of its
    order said "the mode ended" and the next message went into the shell
    (s1249-rev's review of claunch-n8tji.1).
    """
    monkeypatch.setattr(session_mod, "TYPING_GUARD", 0.0)
    monkeypatch.setattr(session_mod, "TYPING_HOLD_TIMEOUT", 0.05)
    s, writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"!")
    s.note_human_input(at_terminal=True, data=b"\x15")  # the human clears it
    assert s._bash_mode is True

    s.note_human_input(at_terminal=True, data=b"l\x7f")
    assert s._draft_chars == 0
    assert s._bash_mode is True, "deleting a character is not the exit key"

    asyncio.run(s.send_keys(["do X"]))
    assert writes == [b"\x7f", b"do X"]


def test_a_pasted_line_erased_in_the_same_frame_leaves_the_mode_on():
    """The same ordering, with a bracketed paste in front of it: the paste
    fills the shell line, two backspaces empty it again, and the composer is
    still a shell."""
    s, _writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"!")
    s.note_human_input(at_terminal=True, data=b"\x15")

    s.note_human_input(
        at_terminal=True, data=b"\x1b[200~ls\x1b[201~\x7f\x7f"
    )
    assert s._draft_chars == 0
    assert s._bash_mode is True


def test_a_submit_on_an_empty_shell_query_leaves_the_mode_on():
    """Enter on an empty bash line runs nothing, so it ends nothing. Reading
    it as an exit would type the next message into the shell."""
    s, _writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"!")
    s.note_human_input(at_terminal=True, data=b"\x15")

    s.note_human_input(at_terminal=True, data=b"\r")
    assert s._bash_mode is True


def test_ordinary_lines_never_set_bash_mode():
    """The mode key is for the line that needs it. An abandoned ordinary line
    must not have a backspace typed into its empty composer."""
    s, _writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"an old thought")
    assert s._bash_mode is False
    s.note_human_input(at_terminal=True, data=b"\x15")
    assert s._bash_mode is False


def test_send_keys_leaves_bash_mode_before_typing(monkeypatch):
    """The gap this round closes.

    ``send_keys`` guarded on the open draft alone, so it asked "is there text
    in the composer" — and after ``C-u`` there is none, while the composer is
    still a shell. The text went in behind the mode and ran as a script on
    its Enter. Now the mode is left first, with the one key that does not
    also cut off the receiver's turn.
    """
    monkeypatch.setattr(session_mod, "TYPING_GUARD", 0.0)
    monkeypatch.setattr(session_mod, "TYPING_HOLD_TIMEOUT", 0.05)
    s, writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"!ls")
    s.note_human_input(at_terminal=True, data=b"\x15")  # the human clears it
    assert s._bash_mode is True

    asyncio.run(s.send_keys(["do X"]))

    assert writes == [b"\x7f", b"do X"]
    assert s._bash_mode is False, "the exit key is sent once per mode"


def test_send_keys_writes_no_extra_key_when_the_mode_is_off(monkeypatch):
    """The other half of the byte pin: a composer that was never in bash mode
    gets its text and nothing else."""
    monkeypatch.setattr(session_mod, "TYPING_GUARD", 0.0)
    monkeypatch.setattr(session_mod, "TYPING_HOLD_TIMEOUT", 0.05)
    s, writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"a thought")
    s.note_human_input(at_terminal=True, data=b"\x15")

    asyncio.run(s.send_keys(["do X"]))

    assert writes == [b"do X"]


def test_send_keys_refuses_an_unsent_shell_command(monkeypatch):
    """Text already in the shell line is someone's command. A backspace would
    delete its last character and any text this path wrote would join it, so
    the send is refused: the sender retries, the human's line stays whole."""
    monkeypatch.setattr(session_mod, "TYPING_GUARD", 0.0)
    monkeypatch.setattr(session_mod, "TYPING_HOLD_TIMEOUT", 0.05)
    s, writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"!rm -rf build")
    assert s._bash_mode is True

    with pytest.raises(KeyboardHeld):
        asyncio.run(s.send_keys(["do X"]))
    assert writes == []
    assert s._bash_mode is True, "a refusal writes nothing at all"


def test_a_delivery_after_c_u_leaves_the_mode_it_left_on(monkeypatch):
    """``deliver`` had the same hole as ``send_keys``, one branch narrower:
    the abandoned-line fix was gated on a non-zero character count, and C-u
    leaves zero. The mode is asked about on its own now."""
    monkeypatch.setattr(session_mod, "TYPING_GUARD", 0.0)
    monkeypatch.setattr(session_mod, "TYPING_HOLD_TIMEOUT", 0.05)
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    monkeypatch.setattr(session_mod, "delivery_stamp", lambda: "[T]")
    s, writes = _fake_session()
    s.note_human_input(at_terminal=True, data=b"!")
    s.note_human_input(at_terminal=True, data=b"\x15")
    assert s.draft_open() is False
    assert s._bash_mode is True

    assert asyncio.run(s.deliver("mesh: hello")) is True

    assert writes == [b"\x7f", b"\x1b[200~[T]\rmesh: hello\x1b[201~", b"\r"]


# --------------------------------------------------------------------------- #
# and the same answer across the process boundary
# --------------------------------------------------------------------------- #
CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip())\n"
)


def test_the_keys_endpoint_answers_409_while_a_draft_is_open(home, tmp_path,
                                                             monkeypatch):
    """``claunch send-keys`` is the same refusal one process further out: a
    retryable status and a sentence saying nothing was sent, rather than a
    200 for keys that went into someone's prompt."""
    from aiohttp.test_utils import TestClient, TestServer

    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )
    monkeypatch.setattr(session_mod, "TYPING_HOLD_TIMEOUT", 0.2)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200,
                             restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            mgr.create(SessionDef(name="s1", harness="py", cwd=str(tmp_path)))
            session = mgr.get("s1")
            await session.wait_for("idle", timeout=10.0, threshold=0.5)
            session.note_human_input(at_terminal=True, data=b"a prompt")

            resp = await client.post(
                "/api/sessions/s1/keys", json={"keys": ["do X", "Enter"]},
                headers=BEARER,
            )
            assert resp.status == 409
            assert "typing" in (await resp.json())["error"]

            # a paste is text by another name, and gets the same answer
            resp = await client.post(
                "/api/sessions/s1/keys", json={"paste": "do X", "enter": True},
                headers=BEARER,
            )
            assert resp.status == 409

            # their Enter ends it, and the very next attempt is a 200
            session.note_human_input(at_terminal=True, data=b"\r")
            resp = await client.post(
                "/api/sessions/s1/keys", json={"keys": ["do X", "Enter"]},
                headers=BEARER,
            )
            assert resp.status == 200, await resp.text()

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_forced_paste_submits_the_draft_and_is_journalled(home, tmp_path,
                                                            monkeypatch):
    """The web session line sends a multi-line composition as a paste.

    A newline cannot ride the keys path: the daemon writes it to the PTY as a
    raw LF, which the program reads as a submit, so the block would arrive a
    line at a time. So the paste branch has to carry what the keys branch
    carries for the same operator press -- ``force`` (submit the open draft
    first, on the short grace, rather than answering 409 to a deliberate
    send) and ``input_id`` (the durable record a reconnect reads to tell an
    accepted line from one that never went).
    """
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import session_input

    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )
    monkeypatch.setattr(session_mod, "TYPING_HOLD_TIMEOUT", 0.2)
    monkeypatch.setattr(session_mod, "FORCE_TYPING_GRACE", 0.1)
    monkeypatch.setattr(session_mod, "FORCE_DRAFT_SETTLE", 0.0)
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200,
                             restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            mgr.create(SessionDef(name="s1", harness="py", cwd=str(tmp_path)))
            session = mgr.get("s1")
            await session.wait_for("idle", timeout=10.0, threshold=0.5)
            session.note_human_input(at_terminal=True, data=b"half a line")
            assert session.draft_open()

            body = {"paste": "line one\nline two", "enter": True,
                    "force": True, "input_id": "req-1"}
            resp = await client.post("/api/sessions/s1/keys", json=body,
                                     headers=BEARER)
            assert resp.status == 200, await resp.text()
            # the human's line was submitted, not typed over
            assert not session.draft_open()

            entries = [e for e in session_input.read("s1")
                       if e.get("request_id") == "req-1"]
            assert [e["status"] for e in entries] == ["accepted", "sent"], entries
            assert entries[-1]["text"] == "line one\nline two"

            # the same id twice is the same submission, not a second one
            resp = await client.post("/api/sessions/s1/keys", json=body,
                                     headers=BEARER)
            assert resp.status == 200
            assert (await resp.json())["duplicate"] is True

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_an_unforced_paste_still_refuses_a_draft(home, tmp_path, monkeypatch):
    """force is the operator's press, not the paste branch's new default: a
    paste without it keeps the 409 every automated sender relies on."""
    from aiohttp.test_utils import TestClient, TestServer

    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )
    monkeypatch.setattr(session_mod, "TYPING_HOLD_TIMEOUT", 0.2)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200,
                             restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            mgr.create(SessionDef(name="s1", harness="py", cwd=str(tmp_path)))
            session = mgr.get("s1")
            await session.wait_for("idle", timeout=10.0, threshold=0.5)
            session.note_human_input(at_terminal=True, data=b"half a line")

            resp = await client.post(
                "/api/sessions/s1/keys",
                json={"paste": "a\nb", "enter": True}, headers=BEARER,
            )
            assert resp.status == 409
            assert session.draft_open(), "the draft was not submitted"

            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_the_web_terminals_keystrokes_open_and_close_the_draft(home, tmp_path):
    """The socket the report came through. A keystroke frame is not just a
    timestamp — the bytes ride along, because they are the only thing that
    knows whether what the person typed is still sitting in the composer."""
    from aiohttp.test_utils import TestClient, TestServer

    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200,
                             restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            mgr.create(SessionDef(name="s1", harness="py", cwd=str(tmp_path)))
            session = mgr.get("s1")
            await session.wait_for("idle", timeout=10.0, threshold=0.5)
            ws = await client.ws_connect("/api/sessions/s1/ws", headers=BEARER)
            await ws.receive(timeout=10)  # init
            await ws.receive(timeout=10)  # repaint

            await ws.send_bytes("반쯤 쓴 프롬프트".encode())
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not session.draft_open():
                await asyncio.sleep(0.05)
            assert session.draft_open() is True

            await ws.send_bytes(b"\r")   # the human sends their own line
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and session.draft_open():
                await asyncio.sleep(0.05)
            assert session.draft_open() is False

            await ws.close()
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())
