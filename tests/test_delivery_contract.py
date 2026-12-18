"""One way to hand an agent a message, enforced.

Injecting a message into a session looks like a one-liner and is not: the
submitting Enter has to arrive in its own PTY write, or a bracketed-paste TUI
(Claude Code) folds it into the pasted text and the message sits in the
composer forever. That has been re-learned once per hand-rolled sender, so the
knowledge lives in exactly one place -- ``Session.deliver`` -- and these tests
fail the build when a new caller starts assembling its own writes instead.

If a test here fails, the fix is almost never to extend the allowlist: call
``session.deliver(text)`` (in-process) or ``POST /api/sessions/{name}/deliver``
(out-of-process).
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import re
import time
from datetime import datetime
from pathlib import Path

import pytest

from claude_launcher.daemon import keys as keys_mod, session as session_mod
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.idle import IdleTracker
from claude_launcher.daemon.screen import ScreenState

#: The real stamp function, held before any test monkeypatches the module
#: attribute (the autouse ``_fixed_stamp`` pins it for the exact-write tests).
_REAL_STAMP = session_mod.delivery_stamp

SRC = Path(__file__).resolve().parents[1] / "src" / "claude_launcher"

#: Low-level ways to put bytes in a PTY. Everything automated must go through
#: ``Session.deliver`` instead; these stay reachable for the raw keyboard
#: passthrough a human drives (web terminal, ``claunch send-keys``).
RAW_WRITERS = {"paste", "send_keys", "write_bytes"}

#: (module, enclosing function) pairs allowed to call them, each with the
#: reason it is not a message sender.
RAW_WRITER_ALLOWLIST = {
    ("daemon/session.py", "deliver"): "the one message sender",
    ("daemon/session.py", "_deliver"): "the sender implementation under its delivery lock",
    ("daemon/session.py", "paste"): "implements the paste + delayed-CR rule",
    ("daemon/session.py", "send_keys"): "implements the raw keystroke path",
    ("daemon/session.py", "_confirm_submit"): "re-sends the submitting Enter of paste/send_keys while no turn has started",
    ("daemon/session.py", "submit_open_draft"): "the bare CR that submits a human's own unsent line, for an operator forcing past it",
    ("daemon/session.py", "_leave_bash_mode"): "the one backspace that leaves the harness's bash mode, so the message typed next is not run as a shell command — a keypress, not a message (claunch-n8tji.1)",
    ("daemon/api.py", "h_session_keys"): "raw keyboard passthrough over HTTP",
    ("daemon/api.py", "_deliver_pasted_image"): "the image-paste chord a human pressed in the web session line — a keystroke the harness reads its own clipboard with, carrying no message text",
    ("daemon/session_input.py", "type_line"): "the web session line's own keys/paste for a line a human queued while the session was exited, or typed in another daemon's shadow view (daemon/shadow.py, text only, never forced) — the same passthrough as h_session_keys; deliver() would stamp it as an automated message",
    ("daemon/ws.py", "_pump_from_client"): "raw keyboard passthrough over WebSocket (terminal_ws receive loop)",
    ("daemon/ws.py", "_shell_ws"): "raw keystroke passthrough to a raw shell pty — the CLI tab's (cli_ws) or a session's own (session_shell_ws)",
    ("beads_board_migrate.py", "restore_exclude"): "Path.write_bytes of the snapshotted .git/info/exclude bytes back to that file after bd init --stealth -- a file, not a pty",
    ("daemon/vm_api.py", "_materialize"): "Path.write_bytes of a decoded screenshot into the VM shots directory -- a file, not a pty",
    ("daemon/thread_images.py", "write_remote"): "Path.write_bytes of a thread image pulled from another daemon into the guest session's remote-thread-images cache (claunch-kkcy8) -- a file, not a pty",
    ("daemon/shared_reads.py", "_persist"): "Path.write_bytes of a prebuilt dashboard answer into daemon/shared-reads/ so a restart serves it while it rebuilds (claunch-3gb17) -- a file, not a pty",
    ("daemon/clipty.py", "write_bytes"): "SessionShell.write_bytes overrides ShellPty.write_bytes to count the pane's keystrokes as shell activity (claunch-2v5cp) and passes them on via super() -- the same unmanaged shell pty, not an agent message",
    ("daemon/clipty.py", "accept"): "the user accepted a proposed line into a session's own shell — a keystroke-equivalent on an unmanaged pty, not an agent message; there is no Session.deliver here",
}

#: Same rule across the process boundary: the keys endpoint is the passthrough,
#: so an out-of-process sender that posts to it is re-implementing delivery.
KEYS_ENDPOINT_ALLOWLIST = {
    ("daemon/api.py", "build_app"): "declares the route",
    ("cli_sessions.py", "_cmd_send_keys"): "the user-facing send-keys command",
}


def _module_files():
    for path in sorted(SRC.rglob("*.py")):
        yield path.relative_to(SRC).as_posix(), path


#: Both scans below read the same files. One walk fills both offender lists
#: and each test reads its own half: run twice, every one of the 518 modules
#: under ``src/claude_launcher`` was parsed and walked twice, which was most
#: of this file's CPU -- the second test alone went from 7.05-9.26 s to
#: 0.00-0.01 s CPU once the walk moved to the first (PR #1744, claunch-cc1j6).
_SCAN: dict = {}


def _scan():
    """(raw-writer sites, /keys sites) over every module, computed once."""
    if _SCAN:
        return _SCAN["raw"], _SCAN["keys"]
    raw: list = []
    keys: list = []
    for rel, path in _module_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        raw.extend(_raw_writer_offenders(rel, tree))
        for node, scope in _calls_with_scope(tree):
            if (rel, scope) in KEYS_ENDPOINT_ALLOWLIST:
                continue
            for arg in ast.walk(node):
                if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
                    continue
                if "/keys" in arg.value:
                    keys.append(f"{rel}:{node.lineno} in {scope or '<module>'}()")
                    break
    _SCAN["raw"], _SCAN["keys"] = raw, keys
    return raw, keys


def _raw_writer_offenders(rel: str, tree: ast.AST) -> list:
    """The raw-writer calls in one parsed module ``rel`` that sit outside
    RAW_WRITER_ALLOWLIST. Split out of ``_scan`` so the positive control
    below can run the same check on synthetic source."""
    found = []
    for node, scope in _calls_with_scope(tree):
        func = node.func
        if (isinstance(func, ast.Attribute) and func.attr in RAW_WRITERS
                and (rel, scope) not in RAW_WRITER_ALLOWLIST):
            found.append(f"{rel}:{node.lineno} in {scope or '<module>'}() "
                         f"calls .{func.attr}()")
    return found


def _calls_with_scope(tree: ast.AST):
    """Yield (node, enclosing def name or None) for every Call in the tree."""
    scopes = []

    class Walker(ast.NodeVisitor):
        def visit_FunctionDef(self, node):  # noqa: N802
            scopes.append(node.name)
            self.generic_visit(node)
            scopes.pop()

        visit_AsyncFunctionDef = visit_FunctionDef  # noqa: N815

        def visit_Call(self, node):  # noqa: N802
            found.append((node, scopes[-1] if scopes else None))
            self.generic_visit(node)

    found: list = []
    Walker().visit(tree)
    return found


def test_only_deliver_writes_messages_into_a_session():
    offenders, _ = _scan()
    assert not offenders, (
        "these call the raw PTY writers directly; use session.deliver(text) so "
        "the paste/Enter chunking stays in one place:\n  " + "\n  ".join(offenders)
    )


@pytest.mark.parametrize("call", [
    "await s.write_bytes(b'hi')",
    "await s.paste('hi')",
    "await s.send_keys('Enter')",
])
def test_the_raw_writer_scan_still_catches_a_real_pty_write(call):
    """Positive control for the scan above (claunch-c0ce9): a raw PTY write
    in a function the allowlist does not name is reported, and the same call
    inside an allowlisted (module, function) pair is not. Without both
    directions a scan that went blind, or one that stopped honouring the
    allowlist, would still pass ``test_only_deliver_writes_messages_into_a_session``."""
    def tree(fn: str):
        return ast.parse(f"async def {fn}(s):\n    {call}\n")

    offenders = _raw_writer_offenders("daemon/pool_logs.py", tree("_trim"))
    assert len(offenders) == 1
    assert offenders[0].startswith("daemon/pool_logs.py:2 in _trim() calls .")
    assert ("daemon/session.py", "deliver") in RAW_WRITER_ALLOWLIST
    assert _raw_writer_offenders("daemon/session.py", tree("deliver")) == []


def test_no_second_http_path_for_delivering_messages():
    _, offenders = _scan()
    assert not offenders, (
        "these post to the raw /keys passthrough; automated senders must use "
        "POST /api/sessions/{name}/deliver:\n  " + "\n  ".join(sorted(set(offenders)))
    )


@pytest.fixture(autouse=True)
def _fast_readiness(monkeypatch):
    """Delivery waits out INPUT_SETTLE (3 s) before its first paste into a TUI
    that has just taken the keyboard, and PASTE_ENTER_DELAY (0.15 s) before
    the submitting Enter. The waits are not what this module pins -- which
    writes carry a message is -- and each test that does pin a wait sets its
    own value in its body, after this fixture."""
    monkeypatch.setattr(session_mod, "INPUT_SETTLE", 0.0)
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)


@pytest.fixture(autouse=True)
def _fixed_stamp(monkeypatch):
    """Pin the delivery stamp: these tests assert exact PTY writes, and the
    real stamp changes every second. Its format has its own test below."""
    monkeypatch.setattr(session_mod, "delivery_stamp", lambda: "[T]")


def _fake_session(*, bracketed: bool, ready: bool = True):
    """A stand-in Session. ``ready`` is the latch every already-running session
    carries; the readiness tests below clear it to watch it being set."""
    writes: list = []

    class FakeSession:
        exited = False
        sdef = SessionDef(name="s")
        screen = ScreenState(80, 24)
        tracker = IdleTracker()
        idle_threshold = 0.0
        _last_human_input = 0.0
        _last_terminal_input = 0.0
        _draft_open = False
        paste = session_mod.Session.paste
        _confirm_submit = session_mod.Session._confirm_submit
        deliver = session_mod.Session.deliver
        _deliver = session_mod.Session._deliver
        send_keys = session_mod.Session.send_keys
        _await_readable = session_mod.Session._await_readable
        await_keyboard_quiet = session_mod.Session.await_keyboard_quiet
        _complete_keystroke_frame = session_mod.Session._complete_keystroke_frame
        _carried_paste = session_mod.Session._carried_paste
        note_human_input = session_mod.Session.note_human_input
        keyboard_busy = session_mod.Session.keyboard_busy
        draft_open = session_mod.Session.draft_open

        def status(self, threshold=None):
            return session_mod.STATUS_IDLE

        # _await_readable gates on the heuristic, not the marker-augmented
        # status() (so a starting session that has not painted the footer is
        # not stalled): the stub mirrors the idle default for both.
        def _heuristic_status(self, threshold=None):
            return session_mod.STATUS_IDLE

        async def write_bytes(self, data: bytes) -> None:
            writes.append(data)

    s = FakeSession()
    s._delivery_lock = asyncio.Lock()
    s._started_mono = time.monotonic()  # a session that just came up
    s._input_ready = ready
    if bracketed:
        s.screen.feed(b"\x1b[?2004h")
    return s, writes


def test_deliver_sends_the_enter_as_its_own_write(monkeypatch):
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    s, writes = _fake_session(bracketed=True)
    assert asyncio.run(s.deliver("cflow: go")) is True
    assert writes == [b"\x1b[200~[T]\rcflow: go\x1b[201~", b"\r"]


def test_state_dependent_delivery_refreshes_or_cancels_after_wait(monkeypatch):
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    for updated in [7, 10]:
        s, writes = _fake_session(bracketed=True)
        rating = [0]

        async def quiet(**kwargs):
            rating[0] = updated
            return True

        s.await_keyboard_quiet = quiet
        render = lambda: f"score {rating[0]}/10" if rating[0] < 10 else ""
        result = asyncio.run(s.deliver(render))
        assert result is (updated < 10)
        assert writes == ([b"\x1b[200~[T]\rscore 7/10\x1b[201~", b"\r"] if updated < 10 else [])


def test_deliver_serializes_each_message_paste_and_enter(monkeypatch):
    """Concurrent mesh and cflow deliveries cannot interleave their Enter keys."""
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    s, writes = _fake_session(bracketed=True)
    first_paste = asyncio.Event()
    release_first = asyncio.Event()

    async def write_bytes(data: bytes) -> None:
        writes.append(data)
        if len(writes) == 1:
            first_paste.set()
            await release_first.wait()

    s.write_bytes = write_bytes

    async def run() -> None:
        first = asyncio.create_task(s.deliver("mesh: briefing"))
        await asyncio.wait_for(first_paste.wait(), timeout=1)
        second = asyncio.create_task(s.deliver("cflow: start"))
        await asyncio.sleep(0)
        assert writes == [b"\x1b[200~[T]\rmesh: briefing\x1b[201~"]
        release_first.set()
        assert await first is True
        assert await second is True

    asyncio.run(run())
    assert writes == [
        b"\x1b[200~[T]\rmesh: briefing\x1b[201~",
        b"\r",
        b"\x1b[200~[T]\rcflow: start\x1b[201~",
        b"\r",
    ]


def test_a_typed_line_waits_for_the_delivery_enter_and_a_bare_key_does_not(monkeypatch):
    """A session line (send_keys with text) typed while a delivery sits between
    its paste and its Enter goes in after that Enter, not into the pasted line:
    unheld, a peer's ``hello`` was submitted as ``---hello`` behind a join
    briefing (claunch-i8aor). An interrupt is not held behind the paste."""
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    s, writes = _fake_session(bracketed=True)
    first_paste = asyncio.Event()
    release_first = asyncio.Event()

    async def write_bytes(data: bytes) -> None:
        writes.append(data)
        if len(writes) == 1:
            first_paste.set()
            await release_first.wait()

    s.write_bytes = write_bytes

    async def run() -> None:
        delivery = asyncio.create_task(s.deliver("mesh: briefing"))
        await asyncio.wait_for(first_paste.wait(), timeout=1)
        line = asyncio.create_task(s.send_keys(["hello", "Enter"]))
        for _ in range(5):
            await asyncio.sleep(0)
        assert writes == [b"\x1b[200~[T]\rmesh: briefing\x1b[201~"]
        await s.send_keys(["C-c"])
        assert writes[-1] == b"\x03"
        release_first.set()
        assert await delivery is True
        await line

    asyncio.run(run())
    assert writes == [
        b"\x1b[200~[T]\rmesh: briefing\x1b[201~",
        b"\x03",
        b"\r",
        b"hello",
        b"\r",
    ]


def test_codex_waits_for_the_paste_repaint_before_submitting(home, monkeypatch):
    """Codex's strategy does not submit until its TUI consumed the paste."""
    monkeypatch.setattr(session_mod, "PASTE_RENDER_TIMEOUT", 1.0)
    s, writes = _fake_session(bracketed=True)
    s.sdef = SessionDef(name="s", harness="codex")
    rendered = asyncio.Event()

    async def write_bytes(data: bytes) -> None:
        writes.append(data)
        if data != b"\r":
            async def repaint():
                await asyncio.sleep(0.02)
                s.tracker.sample((1,), time.monotonic())
                rendered.set()

            asyncio.create_task(repaint())

    s.write_bytes = write_bytes

    async def run():
        sending = asyncio.create_task(s.deliver("mesh: go"))
        # Bounded: a delivery that dies before writing (it raised inside the
        # task) must fail this test, not hang the run that collects it.
        done, _ = await asyncio.wait(
            {sending, asyncio.ensure_future(rendered.wait())}, timeout=5,
            return_when=asyncio.FIRST_COMPLETED)
        assert done, "the paste was never written"
        if sending in done and not rendered.is_set():
            sending.result()  # raises what the delivery raised
            raise AssertionError("delivery ended before the paste rendered")
        assert writes == [b"\x1b[200~[T]\rmesh: go\x1b[201~"]
        assert await sending is True

    asyncio.run(run())
    assert writes[-2:] == [b"\r", b"\r"]


def test_codex_retries_submit_for_the_raw_session_input(home):
    """The web and CLI send-keys path covers Codex's newline-first Enter."""
    s, writes = _fake_session(bracketed=True)
    s.sdef = SessionDef(name="s", harness="codex")
    asyncio.run(s.send_keys(["message", "Enter"]))

    assert writes == [b"message", b"\r", b"\r"]


#: Codex window titles: a spinner frame while a turn runs, the bare name after.
_CODEX_BUSY_TITLE = "\x1b]0;⠋ s\x07".encode()
_CODEX_IDLE_TITLE = b"\x1b]0;s\x07"


def _codex_with_turns(monkeypatch, *, turn_after_enters):
    """A codex stand-in whose title starts animating once it has received
    ``turn_after_enters`` Enters (None: never)."""
    from claude_launcher.daemon.activity import Detector

    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    monkeypatch.setattr(session_mod, "PASTE_RENDER_TIMEOUT", 0.0)
    monkeypatch.setattr(session_mod, "SUBMIT_CONFIRM_TIMEOUT", 0.1)
    # Codex declares its own pacing (harnesses.yaml: paste_enter_delay 0.2),
    # and that entry overrides PASTE_ENTER_DELAY at both Enter writes. These
    # tests pin which writes arrive, not how they are paced; the tests that do
    # watch the pacing sleep read it back from this same lookup.
    registry = session_mod.harness_registry
    entry = registry.get("codex")
    real_get = registry.get
    monkeypatch.setattr(
        registry, "get",
        lambda name, doc=None: (
            dataclasses.replace(entry, paste_enter_delay=0.0)
            if name == "codex" else real_get(name, doc)),
    )
    s, writes = _fake_session(bracketed=True)
    s.sdef = SessionDef(name="s", harness="codex")
    s._activity = Detector("codex")
    # A turn earlier in this process: the title signal is known to exist.
    s._activity.feed(_CODEX_BUSY_TITLE)
    s._activity.feed(_CODEX_IDLE_TITLE)

    async def write_bytes(data: bytes) -> None:
        writes.append(data)
        enters = sum(1 for w in writes if w == b"\r")
        if turn_after_enters is not None and enters == turn_after_enters:
            s._activity.feed(_CODEX_BUSY_TITLE)

    s.write_bytes = write_bytes
    return s, writes


def test_codex_resends_enter_until_a_turn_starts(home, monkeypatch):
    """Both paced Enters became newlines: a third one submits the draft."""
    s, writes = _codex_with_turns(monkeypatch, turn_after_enters=3)
    assert asyncio.run(s.deliver("mesh: go")) is True
    assert writes[1:] == [b"\r", b"\r", b"\r"]


def test_codex_sends_no_extra_enter_once_a_turn_shows(home, monkeypatch):
    s, writes = _codex_with_turns(monkeypatch, turn_after_enters=1)
    assert asyncio.run(s.deliver("mesh: go")) is True
    assert writes[1:] == [b"\r", b"\r"]


def test_codex_extra_enters_are_bounded(home, monkeypatch):
    monkeypatch.setattr(session_mod, "SUBMIT_RETRIES", 2)
    s, writes = _codex_with_turns(monkeypatch, turn_after_enters=None)
    assert asyncio.run(s.deliver("mesh: go")) is True
    assert writes[1:] == [b"\r"] * 4


def test_codex_no_retry_without_an_observed_turn_signal(home, monkeypatch):
    """No title animation seen yet in this process: silence is no evidence."""
    from claude_launcher.daemon.activity import Detector

    s, writes = _codex_with_turns(monkeypatch, turn_after_enters=None)
    s._activity = Detector("codex")
    assert asyncio.run(s.deliver("mesh: go")) is True
    assert writes[1:] == [b"\r", b"\r"]


def test_codex_no_retry_after_a_person_types(home, monkeypatch):
    """Another Enter would submit the line a person started meanwhile."""
    s, writes = _codex_with_turns(monkeypatch, turn_after_enters=None)
    original = s.write_bytes

    async def write_bytes(data: bytes) -> None:
        await original(data)
        if sum(1 for w in writes if w == b"\r") == 2:
            s._last_human_input = time.monotonic()

    s.write_bytes = write_bytes
    assert asyncio.run(s.deliver("mesh: go")) is True
    assert writes[1:] == [b"\r", b"\r"]


def test_codex_no_retry_when_a_person_types_during_the_pacing_sleep(
    home, monkeypatch
):
    """The confirm window passed quietly, then a key arrived in the gap
    before the resent Enter: that Enter would submit the person's line."""
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    s, writes = _codex_with_turns(monkeypatch, turn_after_enters=None)
    real_sleep = asyncio.sleep
    entry = session_mod.harness_registry.get("codex")
    pacing = entry.paste_enter_delay

    async def sleep(seconds):
        if seconds == pacing and sum(1 for w in writes if w == b"\r") == 2:
            s._last_human_input = time.monotonic()
        await real_sleep(0)

    monkeypatch.setattr(session_mod.asyncio, "sleep", sleep)
    assert asyncio.run(s.deliver("mesh: go")) is True
    assert writes[1:] == [b"\r", b"\r"]


@pytest.mark.parametrize("raw", [False, True])
def test_codex_existing_turn_does_not_confirm_a_new_submission(home, monkeypatch, raw):
    """An existing spinner keeps running even when both Enters are swallowed."""
    s, writes = _codex_with_turns(monkeypatch, turn_after_enters=None)
    s._activity.feed(_CODEX_BUSY_TITLE)  # busy before the delivery starts
    original = s.write_bytes

    async def write_bytes(data: bytes) -> None:
        await original(data)
        s._activity.feed(_CODEX_BUSY_TITLE)  # the spinner keeps turning

    s.write_bytes = write_bytes
    if raw:
        asyncio.run(s.send_keys(["message", "Enter"]))
    else:
        assert asyncio.run(s.deliver("mesh: go")) is True
    assert writes[1:] == [b"\r"] * 4


def test_codex_retry_stops_after_a_new_turn_starts_and_finishes(home, monkeypatch):
    """A new turn between polls confirms the retry even if already idle again."""
    s, writes = _codex_with_turns(monkeypatch, turn_after_enters=None)
    s._activity.feed(_CODEX_BUSY_TITLE)
    original = s.write_bytes

    async def write_bytes(data: bytes) -> None:
        await original(data)
        if writes.count(b"\r") == 3:
            s._activity.feed(_CODEX_IDLE_TITLE + _CODEX_BUSY_TITLE + _CODEX_IDLE_TITLE)
        else:
            s._activity.feed(_CODEX_BUSY_TITLE)

    s.write_bytes = write_bytes
    assert asyncio.run(s.deliver("mesh: go")) is True
    assert writes[1:] == [b"\r"] * 3


def test_codex_no_retry_when_a_turn_starts_during_the_pacing_sleep(home, monkeypatch):
    s, writes = _codex_with_turns(monkeypatch, turn_after_enters=None)
    real_sleep = asyncio.sleep
    pacing = session_mod.harness_registry.get("codex").paste_enter_delay

    async def sleep(seconds):
        if seconds == pacing and writes.count(b"\r") == 2:
            s._activity.feed(_CODEX_BUSY_TITLE)
        await real_sleep(0)

    monkeypatch.setattr(session_mod.asyncio, "sleep", sleep)
    assert asyncio.run(s.deliver("mesh: go")) is True
    assert writes[1:] == [b"\r"] * 2


def test_codex_send_keys_resends_enter_until_a_turn_starts(home, monkeypatch):
    s, writes = _codex_with_turns(monkeypatch, turn_after_enters=3)
    asyncio.run(s.send_keys(["message", "Enter"]))
    assert writes == [b"message", b"\r", b"\r", b"\r"]


def test_deliver_reports_failure_instead_of_raising(monkeypatch):
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    s, _ = _fake_session(bracketed=True)

    async def boom(data: bytes) -> None:
        raise session_mod.SessionGone("gone")

    s.write_bytes = boom
    # Callers hold their position on a False; a raised exception would take
    # down whatever background loop was doing the sending.
    assert asyncio.run(s.deliver("cflow: go")) is False


def test_send_keys_splits_a_trailing_enter_for_a_paste_aware_tui(monkeypatch):
    """Even the raw path cannot produce the typed-but-unsent symptom: a human
    running 'claunch send-keys s1 hello Enter' against Claude Code gets the
    same two writes."""
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    s, writes = _fake_session(bracketed=True)
    asyncio.run(s.send_keys(["hello", "Enter"]))
    assert writes == [b"hello", b"\r"]


def test_send_keys_waits_for_a_resuming_codex_to_take_the_keyboard(
    home, monkeypatch
):
    """A text-bearing raw send observes the same Codex readiness contract.

    Before DECSET 2004, send_keys would encode ``hello`` plus Enter as one
    write and race ``codex resume``. Once the TUI is ready, the current screen
    mode also makes the Enter a separate write.
    """
    monkeypatch.setattr(session_mod, "INPUT_SETTLE", 0.0)
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    s, writes = _fake_session(bracketed=False, ready=False)
    s.sdef = SessionDef(name="s", harness="codex")

    async def run():
        sending = asyncio.create_task(s.send_keys(["hello", "Enter"]))
        await asyncio.sleep(0.1)
        assert writes == [], "wrote text while codex resume was still loading"
        s.screen.feed(b"\x1b[?2004h")
        await asyncio.wait_for(sending, timeout=5)

    asyncio.run(run())
    assert writes == [b"hello", b"\r", b"\r"]


def test_send_keys_keeps_a_bare_control_key_immediate_during_codex_resume(
    home, monkeypatch
):
    """Interrupts and submits remain raw controls without a readiness wait."""
    s, writes = _fake_session(bracketed=False, ready=False)
    s.sdef = SessionDef(name="s", harness="codex")

    asyncio.run(asyncio.wait_for(s.send_keys(["C-c"]), timeout=1))

    assert writes == [b"\x03"]
    assert s._input_ready is False


def test_send_keys_leaves_a_plain_program_alone(monkeypatch):
    """A program that never asked for bracketed paste (a shell, a REPL) reads
    line-buffered input and does not care -- don't add latency for it."""
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    s, writes = _fake_session(bracketed=False)
    asyncio.run(s.send_keys(["hello", "Enter"]))
    assert writes == [b"hello\r"]


@pytest.mark.parametrize(
    "data,expected",
    [
        (b"hello\r", (b"hello", b"\r")),
        (b"hello\n", (b"hello", b"\n")),
        (b"\r", (b"\r", b"")),          # a bare Enter is already its own write
        (b"", (b"", b"")),
        (b"hello", (b"hello", b"")),
    ],
)
def test_split_submit(data, expected):
    assert keys_mod.split_submit(data) == expected


# --------------------------------------------------------------------------- #
# the other half of the rule: two writes are only two *reads* if the program is
# reading. A harness that has gone quiet may not be there yet.
# --------------------------------------------------------------------------- #
def test_deliver_waits_for_a_booting_tui_to_take_the_keyboard(monkeypatch):
    """Quiet is not ready.

    A just-started Claude Code prints its banner and pauses long enough to read
    as idle well before its input exists. Written into that gap, the paste and
    its separately-written CR sit in one buffer and come out of one read --
    which folds the CR into the text and leaves the message typed but never
    sent, the exact symptom the split was introduced to prevent.
    """
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    monkeypatch.setattr(session_mod, "INPUT_SETTLE", 0.0)
    s, writes = _fake_session(bracketed=False, ready=False)

    async def run():
        sending = asyncio.ensure_future(s.deliver("cflow: go"))
        await asyncio.sleep(0.3)
        assert writes == [], "wrote into a terminal that was not reading"
        s.screen.feed(b"\x1b[?2004h")  # the TUI takes the keyboard
        assert await asyncio.wait_for(sending, timeout=5) is True

    asyncio.run(run())
    assert writes == [b"\x1b[200~[T]\rcflow: go\x1b[201~", b"\r"]


def test_deliver_waits_out_the_startup_that_follows_the_keyboard(monkeypatch):
    """...and taking the keyboard is not ready either.

    Claude Code enables bracketed paste partway through startup and keeps
    loading for several seconds after; a submit sent in there is dropped even
    though the paste before it lands and renders. So the mode has to be on AND
    the session quiet since, which is what marks the end of it.
    """
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    monkeypatch.setattr(session_mod, "INPUT_SETTLE", 0.5)
    s, writes = _fake_session(bracketed=True, ready=False)
    busy = {"now": True}
    s._heuristic_status = lambda threshold=None: (
        session_mod.STATUS_BUSY if busy["now"] else session_mod.STATUS_IDLE
    )

    async def run():
        sending = asyncio.ensure_future(s.deliver("cflow: go"))
        await asyncio.sleep(0.3)
        assert writes == [], "wrote into a harness that was still starting"
        busy["now"] = False
        assert await asyncio.wait_for(sending, timeout=5) is True

    asyncio.run(run())
    assert writes == [b"\x1b[200~[T]\rcflow: go\x1b[201~", b"\r"]
    assert s._input_ready is True  # latched: the next message pays nothing


def test_codex_uses_the_declared_tui_readiness_gate(home, monkeypatch):
    monkeypatch.setattr(session_mod, "INPUT_SETTLE", 0.0)
    s, writes = _fake_session(bracketed=False, ready=False)
    s.sdef = SessionDef(name="s", harness="codex")

    async def run():
        waiting = asyncio.create_task(s._await_readable())
        await asyncio.sleep(0.1)
        assert not waiting.done()
        s.screen.feed(b"\x1b[?2004h")
        await asyncio.wait_for(waiting, timeout=5)

    asyncio.run(run())
    assert writes == []
    assert s._input_ready is True


def test_force_does_not_drop_the_readiness_wait(monkeypatch):
    """"Deliver now" overrules the holds a person can see and this one only
    looks like one. A TUI that has not mounted its input is not somebody
    keeping the message out; writing into it does not deliver the message
    sooner, it delivers the typed-but-never-sent one this whole module
    exists to prevent. So force waits here exactly as an ordinary delivery
    does — and the wait ends by itself."""
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    monkeypatch.setattr(session_mod, "INPUT_SETTLE", 0.0)
    s, writes = _fake_session(bracketed=False, ready=False)

    async def run():
        sending = asyncio.ensure_future(s.deliver("mesh: hello", force=True))
        await asyncio.sleep(0.3)
        assert writes == [], "forced a paste into a terminal that was not reading"
        s.screen.feed(b"\x1b[?2004h")  # the TUI takes the keyboard
        assert await asyncio.wait_for(sending, timeout=5) is True

    asyncio.run(run())
    assert writes == [b"\x1b[200~[T]\rmesh: hello\x1b[201~", b"\r"]


def test_deliver_does_not_wait_on_a_harness_that_never_sets_the_mode():
    """A shell or a REPL never enables bracketed paste, so waiting for it would
    be waiting forever. Only the harness known to be an Ink TUI is held back."""
    s, writes = _fake_session(bracketed=False, ready=False)
    s.sdef = SessionDef(name="s", harness="py")
    assert asyncio.run(s.deliver("echo hi")) is True
    assert writes == [b"[T]\recho hi", b"\r"]


def test_deliver_gives_up_waiting_once_the_session_is_no_longer_young():
    """The wait is bounded from the moment the session was spawned: a harness
    that never settles delays a message rather than losing it."""
    s, writes = _fake_session(bracketed=False, ready=False)
    s._started_mono = time.monotonic() - session_mod.INPUT_READY_TIMEOUT - 1
    assert asyncio.run(s.deliver("cflow: go")) is True
    assert writes == [b"[T]\rcflow: go", b"\r"]


# --------------------------------------------------------------------------- #
# ...and the program is not the only party reading the terminal: a HUMAN may be
# mid-keystroke. Typing keeps the screen changing, but the thinking pauses
# inside composing a message outlast the idle threshold — a paste-plus-Enter
# injected into one submits the half-typed line with the delivery folded in.
# --------------------------------------------------------------------------- #
def test_deliver_holds_while_a_human_is_typing(monkeypatch):
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    s, writes = _fake_session(bracketed=True)
    s.note_human_input()  # a keystroke just landed in this terminal

    async def run():
        sending = asyncio.ensure_future(s.deliver("mesh: hello"))
        await asyncio.sleep(0.3)
        assert writes == [], "pasted into a message a human was composing"
        # the keyboard goes quiet: age the mark past the guard window
        s._last_human_input = time.monotonic() - session_mod.TYPING_GUARD
        assert await asyncio.wait_for(sending, timeout=5) is True

    asyncio.run(run())
    assert writes == [b"\x1b[200~[T]\rmesh: hello\x1b[201~", b"\r"]


def test_deliver_gives_up_the_typing_hold_rather_than_losing_the_message(
    monkeypatch,
):
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    monkeypatch.setattr(session_mod, "TYPING_HOLD_TIMEOUT", 0.2)
    s, writes = _fake_session(bracketed=True)
    s.note_human_input()
    assert asyncio.run(s.deliver("mesh: hello")) is True
    assert writes == [b"\x1b[200~[T]\rmesh: hello\x1b[201~", b"\r"]


# --------------------------------------------------------------------------- #
# every delivered message is dated: the stamp line deliver() prefixes carries
# the machine-local wall clock, so a transcript shows WHEN a reminder or mesh
# message landed, not just that it did.
# --------------------------------------------------------------------------- #
def test_delivery_stamp_is_local_wall_clock_with_offset():
    stamp = _REAL_STAMP()
    m = re.fullmatch(
        r"\[claunch delivered \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} "
        r"([+-]\d{4})\]",
        stamp,
    )
    assert m, f"unexpected stamp format: {stamp!r}"
    assert m.group(1) == datetime.now().astimezone().strftime("%z")


# --------------------------------------------------------------------------- #
# The raw passthrough is also how one agent hands another a line ('claunch
# send-keys child "do X" Enter'), and that line splicing itself into a human's
# half-written one at the web terminal is the same corruption a delivery
# causes. So TEXT queues behind the keyboard like a delivery does; bare keys
# (an interrupt, a submit) never do.
# --------------------------------------------------------------------------- #
def test_send_keys_with_text_holds_while_a_human_is_typing(monkeypatch):
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    s, writes = _fake_session(bracketed=True)
    s.note_human_input(at_terminal=True)  # a keystroke just landed from attach/web

    async def run():
        sending = asyncio.ensure_future(s.send_keys(["do X", "Enter"]))
        await asyncio.sleep(0.3)
        assert writes == [], "typed into a line a human was composing"
        s._last_terminal_input = time.monotonic() - session_mod.TYPING_GUARD
        await asyncio.wait_for(sending, timeout=5)

    asyncio.run(run())
    assert writes == [b"do X", b"\r"]
    # ...and having typed, it is itself the keyboard the next sender waits on
    assert s.keyboard_busy() is True


def test_send_keys_hold_is_bounded_like_a_delivery(monkeypatch):
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    monkeypatch.setattr(session_mod, "TYPING_HOLD_TIMEOUT", 0.2)
    s, writes = _fake_session(bracketed=False)
    s.note_human_input(at_terminal=True)
    asyncio.run(s.send_keys(["do X", "Enter"]))
    assert writes == [b"do X\r"]


@pytest.mark.parametrize("args", [["Enter"], ["C-c"], ["Escape"], ["Up"]])
def test_send_keys_bare_keys_are_never_held(monkeypatch, args):
    monkeypatch.setattr(session_mod, "TYPING_HOLD_TIMEOUT", 30.0)
    s, writes = _fake_session(bracketed=True)
    s.note_human_input(at_terminal=True)  # keyboard busy right now

    async def run():
        await asyncio.wait_for(s.send_keys(args), timeout=1)

    asyncio.run(run())
    assert len(writes) == 1


def test_send_keys_does_not_wait_behind_an_earlier_send_keys(monkeypatch):
    """A script driving a session line by line ('send-keys ... Enter' twice
    in a row) is not paced to TYPING_GUARD: send-keys counts as a human for
    a *delivery* (below) but not for the next send-keys."""
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    s, writes = _fake_session(bracketed=False)

    async def run():
        await s.send_keys(["one", "Enter"])
        assert s.keyboard_busy() is True   # a delivery would wait now...
        await asyncio.wait_for(s.send_keys(["two", "Enter"]), timeout=1)  # ...this does not

    asyncio.run(run())
    assert writes == [b"one\r", b"two\r"]


def test_send_keys_counts_as_human_typing(monkeypatch):
    """The raw passthrough IS the human ('claunch send-keys'; attach and web
    keystrokes are marked by the WebSocket handler): every keystroke restarts
    the quiet window a delivery must see before it may type."""
    monkeypatch.setattr(session_mod, "PASTE_ENTER_DELAY", 0.0)
    s, _ = _fake_session(bracketed=False)
    assert s.keyboard_busy() is False
    asyncio.run(s.send_keys(["h"]))
    assert s.keyboard_busy() is True
