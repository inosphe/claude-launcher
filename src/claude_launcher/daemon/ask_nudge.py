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
    ``data["gate"]``) always does; a gate entry is judged by the one place
    that answers that question, ``thread_gates.states_of``, so the nudge and
    the cards cannot grow two answers (claunch-8aw16.1). ``still_waited``
    keeps ``unknown`` -- a run this host cannot read is not evidence that the
    question went away, and going quiet exactly when the daemon is in trouble
    is the one failure a reminder must not have."""
    gate = (row.get("data") or {}).get("gate")
    if not isinstance(gate, dict):
        return True
    return bool(still_waited_gates([gate])[0])


def still_waited_gates(gates: List[dict]) -> List[bool]:
    """Which of ``gates`` a run still waits on, read in ONE batch.

    ``states_of`` reads run status once per ``(cwd, scope)`` pair however many
    entries it is given, so a tick that has several due gate asks costs one
    read per run, not one per ask (claunch-8aw16.2 review). Copies are passed
    because ``states_of`` marks what it is given."""
    copies = [dict(gate) if isinstance(gate, dict) else gate for gate in gates]
    return thread_gates.still_waited(thread_gates.states_of(copies))


def tick(threads: Any, *, now: Optional[float] = None,
         base: float = thread_store.NUDGE_BASE) -> List[Dict[str, Any]]:
    """Send the nudges that are due at ``now`` (default: the wall clock) and
    return what went out: one ``{thread, seq, session, count, at, next_at}``
    per ask. Injected for tests -- the clock is what the acceptance criterion
    pins down (30, 30, 60, 90, 150 minutes).

    Gate entries are judged in one batch, and one whose run no longer waits is
    marked closed on the entry: a settled gate must not come back as a due ask
    on every later tick."""
    when = float(now if now is not None else time.time())
    due = threads.due_asks(when)
    gates = [(row.get("data") or {}).get("gate") for row in due]
    indexes = [i for i, gate in enumerate(gates) if isinstance(gate, dict)]
    waited: Dict[int, bool] = {}
    if indexes:
        answers = still_waited_gates([gates[i] for i in indexes])
        waited = {i: answers[n] for n, i in enumerate(indexes)}
    sent: List[Dict[str, Any]] = []
    for i, row in enumerate(due):
        if i in waited and not waited[i]:
            threads.mark_gate_closed(row["thread"], row["seq"], at=when)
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
