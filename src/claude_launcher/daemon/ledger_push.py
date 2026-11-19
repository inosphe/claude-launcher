"""Tell the dashboard's control sockets that the context ledger changed.

claunch-5cijd.19 (d19-source): the attention path panel (static/attnpanel.js)
re-reads what changed instead of polling. The stores that make up what the
panel draws call :func:`bump` after a write that filed something new:

- ``"events"``: an attention event (:meth:`.attention_log.AttentionLog.append`);
- ``"edges"``: a reference edge (:meth:`.refgraph_store.Graph.add`);
- ``"ledger"``: the context ledger proper -- a touch, a segment, a summary,
  an event citation (:class:`.ctxsum_store.Ledger`).

Every control socket (:func:`.api.h_control_ws`) is registered here while it
is open. A bump is not sent at once: bumps within :data:`DEBOUNCE` seconds
are one frame, so a merge pass that files a thousand rows is one re-read::

    {"type": "ledger", "seq": N, "parts": ["edges", "events"]}

``seq`` grows by one a frame for the life of the daemon; the page drops a
frame whose seq it has already read. A page that does not know the type
ignores it (app.js ``controlMessage`` and the P2P bridge pass any text frame
through unread).

A store is also written outside the daemon (the CLI, tests, a migration):
until :func:`install` has run on an event loop, :func:`bump` does nothing.
A store may be written on a worker thread, so a bump reaches the loop with
``call_soon_threadsafe``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from typing import Any, Optional, Set

log = logging.getLogger(__name__)

#: Bumps this close together (seconds) are sent as one frame.
DEBOUNCE = 0.5
#: The part names a frame may carry.
PARTS = ("events", "edges", "ledger")


class Pusher:
    """The sockets and the pending parts of one daemon."""

    def __init__(self, loop: asyncio.AbstractEventLoop, *, debounce: float = DEBOUNCE) -> None:
        self.loop = loop
        self.debounce = debounce
        self.seq = 0
        self.carriers: Set[Any] = set()
        self._pending: Set[str] = set()
        self._handle: Optional[asyncio.TimerHandle] = None
        self._lock = threading.Lock()

    # any thread ---------------------------------------------------------- #
    def bump(self, part: str) -> None:
        if part not in PARTS:
            raise ValueError(f"unknown ledger part {part!r}")
        with self._lock:
            first = not self._pending
            self._pending.add(part)
        if not first:
            return
        try:
            self.loop.call_soon_threadsafe(self._arm)
        except RuntimeError:          # the loop has closed: nobody to tell
            pass

    # the loop ------------------------------------------------------------ #
    def _arm(self) -> None:
        if self._handle is None:
            self._handle = self.loop.call_later(self.debounce, self._flush)

    def _flush(self) -> None:
        self._handle = None
        with self._lock:
            parts, self._pending = sorted(self._pending), set()
        if not parts:
            return
        self.seq += 1
        frame = json.dumps({"type": "ledger", "seq": self.seq, "parts": parts})
        for carrier in list(self.carriers):
            task = asyncio.ensure_future(carrier.send_soon(frame))
            task.add_done_callback(_quiet)

    def register(self, carrier: Any) -> None:
        self.carriers.add(carrier)

    def unregister(self, carrier: Any) -> None:
        self.carriers.discard(carrier)


def _quiet(task: asyncio.Task) -> None:
    # a socket that closed between the bump and the write: nothing to do
    if not task.cancelled() and task.exception() is not None:
        log.debug("ledger frame not sent: %s", task.exception())


_pusher: Optional[Pusher] = None


def install(loop: Optional[asyncio.AbstractEventLoop] = None, *, debounce: float = DEBOUNCE) -> Pusher:
    """Start telling sockets, on ``loop`` (default: the running one)."""
    global _pusher
    _pusher = Pusher(loop or asyncio.get_running_loop(), debounce=debounce)
    return _pusher


def uninstall() -> None:
    global _pusher
    _pusher = None


def current() -> Optional[Pusher]:
    return _pusher


def bump(part: str) -> None:
    """Note that ``part`` changed. Nothing happens before :func:`install`,
    and a failure here never fails the write that called it."""
    p = _pusher
    if p is None:
        return
    try:
        p.bump(part)
    except ValueError:
        raise
    except Exception:  # noqa: BLE001 -- a notice must not fail a write
        log.debug("ledger bump failed", exc_info=True)
