"""Nudges for an ask that keeps waiting: the person is told again.

A session's ``thread_ask`` sits in the threads pane until the user answers it.
An ask that stays unanswered for a day is one the person simply did not see,
and nothing in the dashboard would say so twice. This clock re-announces it on
a fibonacci schedule (claunch-8aw16.2): the base is 30 minutes and the gap
between two nudges is ``base x fib(n)`` -- 30, 30, 60, 90, 150 ... minutes --
capped by the person's decision (6 hours, ``threads.store.NUDGE_MAX``).

Where the schedule lives: on the ask entry itself (``data["nudge"]``), not in
this process. A daemon restart therefore keeps every schedule, and the stop
button (:meth:`ThreadStore.stop_nudge`) survives it the same way -- that is
the whole point of putting it there.

What this clock does per tick: read the asks whose ``next_at`` has come, drop
the ones the person no longer waits on (a run gate entry whose run moved past
it -- the run is the authority, exactly as ``thread_gates.annotate`` reads
it), and stamp the rest with the next firing. The stamp *is* the nudge: the
dashboard draws a notice card from the ask's ``nudge.count`` in the threads
rail (app.js, ``threadNudgeSync``), the way a session's thread reply already
puts up a card, so a nudge lands in the notification history and the bell
without a second delivery path.

The interval arithmetic reuses cflow2's fibonacci pacing (``_fib`` /
``paced_seconds``, claunch-az237.15) rather than a second copy of the
sequence.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, List, Optional

from ..cflow2 import runtime as cflow_runtime
from ..threads import store as thread_store
from . import thread_gates

log = logging.getLogger(__name__)

#: How often the clock looks for due asks. A nudge is minutes apart, so a
#: minute of slack matters to nobody; the store query is cheap.
POLL = 60.0
#: An ask with a stop recorded is skipped by the store, and an ask posted
#: before this feature has no schedule block: the store dates it from its own
#: message time, so the cards that waited longest are the first nudged.
PACE = {"strategy": "fibonacci", "max": thread_store.NUDGE_MAX}


def interval(base: float, step: int) -> float:
    """Seconds to wait after the ``step``-th nudge (1-based): ``base x
    fib(step)``, never above the cap. Step 0 is the wait before the first
    nudge (``base``)."""
    return cflow_runtime.paced_seconds(base, PACE, int(step))


def next_at(base: float, step: int, *, now: float) -> float:
    """When the nudge after the ``step``-th one is due."""
    return float(now) + interval(base, max(1, int(step) + 1))


def gate_open(row: dict) -> bool:
    """Whether a gate entry still waits on the person. A plain ask (no
    ``data["gate"]``) always does; a gate entry is judged by its run, the same
    way ``thread_gates.annotate`` marks a card (claunch-1kd6q).

    A run that cannot be read is **still waited on** (claunch-8aw16.1's rule,
    ``thread_gates.states_of``: an unreadable run is ``unknown``, and
    ``still_waited`` keeps it). Reading it as closed would silence the nudge
    exactly when the daemon is in trouble -- and a nudge is the one message
    that should survive that. Only a run that says it is no longer live, or
    no longer lists this gate, closes it."""
    gate = (row.get("data") or {}).get("gate")
    if not isinstance(gate, dict):
        return True
    scope = gate.get("scope") or ""
    cwd = gate.get("cwd") or ""
    if not (scope and cwd):
        return True
    try:
        payload = cflow_runtime.status(cwd=cwd, scope=scope, tick=False)
    except Exception:  # noqa: BLE001 -- an unreadable run is not a closed gate
        return True
    if not payload:
        return True
    if payload.get("status") not in cflow_runtime.LIVE_STATUSES:
        return False
    if gate.get("kind") == thread_gates.KIND_ASK:
        return gate.get("ask") in {a.get("ask") for a in payload.get("asks") or []}
    return gate.get("instance") in {c.get("instance") for c in payload.get("choices") or []}


def tick(threads: Any, *, now: Optional[float] = None,
         base: float = thread_store.NUDGE_BASE) -> List[Dict[str, Any]]:
    """Send the nudges that are due at ``now`` (default: the wall clock) and
    return what went out: one ``{thread, seq, session, count, at, next_at}``
    per ask. Injected for tests -- the clock is what the acceptance criterion
    pins down (30, 30, 60, 90, 150 minutes)."""
    when = float(now if now is not None else time.time())
    sent: List[Dict[str, Any]] = []
    for row in threads.due_asks(when):
        if not gate_open(row):
            continue
        nudge = (row.get("data") or {}).get("nudge") or {}
        count = int(nudge.get("count") or 0) + 1
        upcoming = next_at(base, count, now=when)
        if not threads.stamp_nudge(row["thread"], row["seq"], count=count,
                                   last_at=when, next_at=upcoming):
            continue   # answered or withdrawn while we were reading it
        sent.append({"thread": row["thread"], "seq": row["seq"],
                     "session": row.get("session"), "count": count,
                     "at": when, "next_at": upcoming})
    return sent


class Clock:
    """The daemon's half: a thread that calls :func:`tick` every ``poll``."""

    def __init__(self, threads: Any, *, poll: float = POLL,
                 clock=time.time) -> None:
        self._threads = threads
        self._poll = float(poll)
        self._clock = clock
        self._task: Optional[asyncio.Task] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def start(self) -> None:
        if self._task is not None:
            return
        self._loop = asyncio.get_running_loop()
        self._task = self._loop.create_task(self._run())

    async def shutdown(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass

    async def _run(self) -> None:
        while True:
            try:
                await asyncio.to_thread(tick, self._threads, now=self._clock())
            except Exception:  # noqa: BLE001 -- the next tick tries again
                log.exception("ask nudge: the tick failed")
            await asyncio.sleep(self._poll)


def install(app) -> None:
    """The clock, started and stopped with the app. Needs ``app["threads"]``
    (installed by daemon/threads_api.py, which runs before this)."""
    clock = Clock(app["threads"])
    app["ask_nudge_clock"] = clock

    async def _start(_app) -> None:
        clock.start()

    async def _stop(_app) -> None:
        await clock.shutdown()

    app.on_startup.append(_start)
    app.on_shutdown.append(_stop)
