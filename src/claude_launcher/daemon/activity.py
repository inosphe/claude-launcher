"""Live harness activity from terminal control messages, before rendering.

Claude and Codex animate their OSC window title while a turn runs. Pi's
packaged extension emits an OSC heartbeat from its agent lifecycle instead.
Neither depends on the screen geometry or on a viewer being attached. Only
fresh positive signals override quiescence; stale/unknown signals fall back
to the screen heuristic. Log replay must never feed this detector.
"""

from __future__ import annotations

import re
import time

_OSC = re.compile(rb"\x1b\]([^\x07\x1b]*)(?:\x07|\x1b\\)")
_TITLE_SPINNERS = {"claude": "◐◑", "codex": "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"}
_PI_PREFIX = b"777;claunch;activity;"
_MAX_PENDING = 2048
#: How long a turn must run, in seconds, to count as work (claunch-trh9f.5,
#: user decision m-bfe7a74b). A reply to a daemon notice takes a few seconds;
#: the resume nudge counts only the end of a turn at least this long.
LONG_TURN = 180.0


class Detector:
    def __init__(self, harness: str) -> None:
        self.harness = harness
        self._pending = b""
        self._last_busy: float | None = None
        # The last busy frame ever seen. Unlike ``_last_busy`` an idle title
        # never clears it, so a turn that started and finished between two
        # polls still answers :meth:`busy_seen_since`.
        self._busy_seen: float | None = None
        # Keep the idle -> busy edge separately from continuing spinner
        # frames. A running turn is not evidence that a new input was sent.
        self._turn_started: float | None = None
        # When the latest turn of at least LONG_TURN seconds ended (its last
        # busy frame), monotonic. Short turns after it do not move it
        # (claunch-trh9f.5, :meth:`last_long_turn_end`).
        self._long_turn_end: float | None = None

    def _note_idle(self) -> None:
        self._close_turn()
        self._last_busy = None

    def _close_turn(self) -> None:
        if (self._last_busy is not None and self._turn_started is not None
                and self._last_busy - self._turn_started >= LONG_TURN):
            self._long_turn_end = self._last_busy

    def _note_busy(self) -> None:
        now = time.monotonic()
        if self._last_busy is None:
            self._turn_started = now
        self._last_busy = self._busy_seen = now

    def feed(self, chunk: bytes) -> None:
        if (self.harness not in _TITLE_SPINNERS and self.harness != "pi") or not chunk:
            return
        data = self._pending + chunk
        end = 0
        for match in _OSC.finditer(data):
            end = match.end()
            payload = match[1]
            if self.harness == "pi":
                if payload == _PI_PREFIX + b"busy":
                    self._note_busy()
                elif payload == _PI_PREFIX + b"idle":
                    self._note_idle()
            elif payload.startswith((b"0;", b"2;")):
                title = payload[2:].decode("utf-8", "replace")
                busy = len(title) >= 2 and title[0] in _TITLE_SPINNERS[self.harness] and title[1] == " "
                if busy:
                    self._note_busy()
                else:
                    self._note_idle()
        # Retain only an unfinished escape, never an already-consumed title:
        # unrelated output must not refresh a previously observed busy signal.
        start = data.rfind(b"\x1b]", end)
        pending = data[start:] if start >= end else (b"\x1b" if data.endswith(b"\x1b") else b"")
        self._pending = pending if len(pending) <= _MAX_PENDING else b""

    def busy(self, fresh_for: float) -> bool:
        return self._last_busy is not None and time.monotonic() - self._last_busy <= fresh_for

    @property
    def observes_turns(self) -> bool:
        """Whether this harness has shown a turn signal in this process at
        least once — the condition for reading its absence as evidence."""
        return self._busy_seen is not None

    def busy_seen_since(self, at: float) -> bool:
        """Whether a busy frame arrived at or after monotonic time ``at``."""
        return self._busy_seen is not None and self._busy_seen >= at

    def turn_started_since(self, at: float) -> bool:
        """Whether an idle -> busy transition was observed after ``at``.

        Retained through idle, so a short turn between polls still counts.
        Repeated busy frames from the same turn never advance this timestamp.
        """
        return self._turn_started is not None and self._turn_started >= at

    def last_long_turn_end(self) -> float | None:
        """Monotonic time the latest turn of at least :data:`LONG_TURN`
        seconds ended (its last busy frame); a turn still running that is
        already that long counts up to its latest frame. ``None`` when this
        process saw no such turn.

        The resume nudge reads it across a restart (claunch-trh9f.5): only a
        stretch of continuous work counts as activity a restart could have
        cut off. Short turns after a long one -- replies to daemon notices --
        leave the long one's end in place.
        """
        self._close_turn()
        return self._long_turn_end
