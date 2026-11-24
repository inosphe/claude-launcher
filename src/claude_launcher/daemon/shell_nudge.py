"""Automatic nudges from a session's shell activity (claunch-2v5cp).

The session's ``cli`` pane (``daemon/clipty.py``'s
:class:`~claude_launcher.daemon.clipty.SessionShell`) is the user's terminal
beside the agent's. When something happens there -- the user types, or the
shell writes to its terminal (stdout and stderr share the PTY, so both
arrive as output) -- the agent driving that session does not see it unless
somebody tells it. The pane's nudge button (claunch-742jf) is the manual
half; this module is the automatic one: activity on the shell types the same
``[claunch nudge]`` block into the session's terminal.

Rate: at most one nudge per ``cooldown`` seconds (``daemon.
shell_activity_nudge_cooldown``, 15 by default). The first event after a
quiet period sends at once and opens a cooldown; events inside the cooldown
are held, and when it ends one nudge goes out for all of them (and opens
the next cooldown). Holding is counting: a shell that prints a thousand
chunks in a cooldown still costs the session one block, which names how
many input and output events it stands for.

The clock and the sender are injected so the policy is testable without a
PTY or a session; :class:`ActivityNudger` holds no reference to either.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable, Optional

log = logging.getLogger(__name__)

#: ``daemon.shell_activity_nudge_cooldown`` when the config has no usable value.
DEFAULT_COOLDOWN = 15.0

INPUT = "input"
OUTPUT = "output"


class ActivityNudger:
    """One session shell's nudge schedule.

    ``send(counts)`` is called with ``{"input": n, "output": m}`` -- the
    events the nudge stands for -- whenever a nudge is due. It returns
    whether a nudge was actually handed on (``False``: nothing to say, the
    session could not take it, or the feature is off); a send that said
    nothing does not open a cooldown.

    ``cooldown`` is a number or a callable read at each send, so a config
    change applies without a daemon restart.
    """

    def __init__(
        self,
        send: Callable[[dict], bool],
        *,
        cooldown: "float | Callable[[], float]" = DEFAULT_COOLDOWN,
        clock: Callable[[], float] = time.monotonic,
        call_later: Optional[Callable[[float, Callable[[], None]], object]] = None,
    ) -> None:
        self._send = send
        self._cooldown = cooldown
        self._clock = clock
        self._call_later = call_later
        #: When the current cooldown ends (clock units); ``None`` = no cooldown.
        self._until: Optional[float] = None
        #: Events held for the end of the cooldown.
        self._held = {INPUT: 0, OUTPUT: 0}
        #: The timer handle for the held send, while one is armed.
        self._timer = None
        self.closed = False

    # ------------------------------------------------------------------ #
    def cooldown(self) -> float:
        value = self._cooldown() if callable(self._cooldown) else self._cooldown
        try:
            value = float(value)
        except (TypeError, ValueError):
            return DEFAULT_COOLDOWN
        return value if value >= 0 else DEFAULT_COOLDOWN

    @property
    def held(self) -> dict:
        """The events waiting for the cooldown to end (a copy)."""
        return dict(self._held)

    @property
    def pending(self) -> bool:
        return self._timer is not None

    def event(self, kind: str) -> None:
        """Record one input or output event and send or hold a nudge."""
        if self.closed or kind not in self._held:
            return
        now = self._clock()
        if self._until is not None and now < self._until:
            self._held[kind] += 1
            self._arm(self._until - now)
            return
        self._held[kind] += 1
        self._flush()

    def close(self) -> None:
        """The shell is gone: drop what is held and disarm the timer."""
        self.closed = True
        self._held = {INPUT: 0, OUTPUT: 0}
        self._disarm()

    # ------------------------------------------------------------------ #
    def _arm(self, delay: float) -> None:
        if self._timer is not None:
            return
        later = self._call_later
        if later is None:
            later = asyncio.get_running_loop().call_later
        self._timer = later(max(0.0, delay), self._fire)

    def _disarm(self) -> None:
        timer, self._timer = self._timer, None
        cancel = getattr(timer, "cancel", None)
        if cancel is not None:
            try:
                cancel()
            except Exception:  # noqa: BLE001 -- a spent handle
                pass

    def _fire(self) -> None:
        self._timer = None
        if self.closed:
            return
        now = self._clock()
        if self._until is not None and now < self._until:
            # The clock moved less than the timer did (or the cooldown grew):
            # wait out what is left rather than sending early.
            self._arm(self._until - now)
            return
        self._flush()

    def _flush(self) -> None:
        counts, self._held = self._held, {INPUT: 0, OUTPUT: 0}
        if not any(counts.values()):
            return
        try:
            sent = bool(self._send(counts))
        except Exception:  # noqa: BLE001 -- a nudge must never break the shell
            log.warning("shell activity nudge failed", exc_info=True)
            sent = False
        if sent:
            self._until = self._clock() + self.cooldown()
