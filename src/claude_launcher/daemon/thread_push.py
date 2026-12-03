"""Tell the dashboard's control sockets that a thread has a new message.

claunch-b3038: the threads pane (static/threads-pane.js) polls every
``POLL_MS`` and each poll is a full HTTP round trip, so a reply showed up
seconds after it was stored. The store now says when a write that stored
messages has committed (``threads.store.listen``); this module turns that
into one frame per thread on every control socket (:func:`.api.h_control_ws`)
allowed to see it::

    {"type": "thread", "id": "th-…", "seq": N}

The frame carries the thread id and its new seq only, never the text: the
page reads the thread through the route it always used, which is where the
content and its rules live. ``seq`` is the thread's last stored seq; several
writes to one thread before the loop runs are one frame with the latest.

Who hears a thread. A control socket is opened with the daemon's one token or
the dashboard's login cookie (``api.build_auth_middleware``), the same
credential that reads any thread over ``GET /api/threads/{id}`` -- that route
applies no per-session rule (``threads_api.h_read`` -> ``ThreadStore.read``,
which serves every ``reader``). So a socket that declares no session (the
dashboard, a person's shell) hears every thread. A socket whose upgrade
declares a session (``X-Claunch-Actor: agent:<s>`` or ``X-Claunch-Session``,
``actors.for_request``) hears only the threads that session owns or is a
guest of; nothing about another session's threads reaches it.

Until :func:`install` has run on a loop nothing listens, and the store's
writes (the CLI, tests) tell nobody.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from typing import Any, Dict, Optional

from ..threads import store as thread_store
from . import actors

log = logging.getLogger(__name__)


def viewer_of(request: Any) -> Optional[str]:
    """The session a control socket's upgrade declared, or None for the
    person (who sees every thread)."""
    name = actors.name_of(actors.for_request(request))
    return None if name == actors.USER else name


def may_see(viewer: Optional[str], owner: str, guests: tuple) -> bool:
    return viewer is None or viewer == owner or viewer in guests


class Pusher:
    """The sockets and the pending thread seqs of one daemon."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        #: carrier -> the session it may see for, None for everything
        self.carriers: Dict[Any, Optional[str]] = {}
        self._pending: Dict[str, tuple] = {}
        self._lock = threading.Lock()

    # any thread ---------------------------------------------------------- #
    def posted(self, tid: str, seq: int, owner: str, guests: tuple) -> None:
        with self._lock:
            first = not self._pending
            held = self._pending.get(tid)
            if held is None or held[0] < seq:
                self._pending[tid] = (int(seq), str(owner or ""), tuple(guests or ()))
        if not first:
            return
        try:
            self.loop.call_soon_threadsafe(self._flush)
        except RuntimeError:          # the loop has closed: nobody to tell
            pass

    # the loop ------------------------------------------------------------ #
    def _flush(self) -> None:
        with self._lock:
            pending, self._pending = self._pending, {}
        for tid, (seq, owner, guests) in pending.items():
            frame = json.dumps({"type": "thread", "id": tid, "seq": seq})
            for carrier, viewer in list(self.carriers.items()):
                if not may_see(viewer, owner, guests):
                    continue
                task = asyncio.ensure_future(carrier.send_soon(frame))
                task.add_done_callback(_quiet)

    def register(self, carrier: Any, viewer: Optional[str] = None) -> None:
        self.carriers[carrier] = viewer

    def unregister(self, carrier: Any) -> None:
        self.carriers.pop(carrier, None)


def _quiet(task: asyncio.Task) -> None:
    # a socket that closed between the write and the frame: nothing to do
    if not task.cancelled() and task.exception() is not None:
        log.debug("thread frame not sent: %s", task.exception())


_pusher: Optional[Pusher] = None


def install(loop: Optional[asyncio.AbstractEventLoop] = None) -> Pusher:
    """Start telling sockets, on ``loop`` (default: the running one)."""
    global _pusher
    _pusher = Pusher(loop or asyncio.get_running_loop())
    thread_store.listen(_pusher.posted)
    return _pusher


def uninstall() -> None:
    global _pusher
    _pusher = None
    thread_store.listen(None)


def current() -> Optional[Pusher]:
    return _pusher
