"""How long one pass of each periodic task takes (``claunch-egz42``).

The stall tables answer "when did the loop stop". They cannot answer "what
does one tick cost": a task that is always a little slow never trips a stall
threshold. This module keeps that second answer, in-process: two timestamps
per pass -- entry and exit, nothing else -- in a bounded per-task buffer, and
a window summary of count, total, p50 and p99.

Recorded tasks are the four the issue names:

- ``cflow_watch.tick`` (the watch board's delivery pass),
- ``ctxsum.tick`` (the context-summary pass),
- ``sysperf.tick`` (folding one machine reading into the sample),
- ``screen._render`` (one pyte slice; on a free-threaded build this runs on
  the ``screen-render`` worker, on a GIL build on the loop itself --
  ``screen.renders_off_loop()``).

Each is decorated with :func:`measured`. The decoration costs two
``time.monotonic()`` reads per pass; when the recorder is off
(``daemon.periodic_stats`` false) ``begin`` returns ``None`` after one
attribute check and nothing is stored. The recorder itself keeps only the
last :data:`MAX_SAMPLES` passes per task: an older sample is dropped rather
than growing the process, so a window longer than the buffer holds is
answered from what is still there.

Read it with ``GET /api/periodic-tasks`` (the settings toggle is
``GET``/``PUT /api/periodic-tasks-setting``).
"""

from __future__ import annotations

import functools
import inspect
import math
import threading
import time
from collections import deque
from typing import Callable, Deque, Dict, List, Optional, Tuple

#: Task names the recorder knows. Adding one here is what makes it appear in
#: the summary even before its first pass.
CFLOW_WATCH_TICK = "cflow_watch.tick"
CTXSUM_TICK = "ctxsum.tick"
SYSPERF_TICK = "sysperf.tick"
SCREEN_RENDER = "screen._render"

TASKS = (CFLOW_WATCH_TICK, CTXSUM_TICK, SYSPERF_TICK, SCREEN_RENDER)

#: The window the summary reports, in seconds. Ten minutes: long enough for a
#: 30 s cycle to have twenty passes, short enough that a change made now is
#: visible a few minutes later.
WINDOW_S = 600.0

#: Passes kept per task. A 5 s cycle fills this in ~5.7 hours and a per-slice
#: render much faster; the oldest is dropped rather than the recorder
#: growing without bound. The issue's window needs 120 samples of a 5 s task,
#: so this is slack, not a limit on the window.
MAX_SAMPLES = 4096

_Sample = Tuple[float, float]  # (monotonic start, duration seconds)


def _percentile(values: List[float], q: float) -> Optional[float]:
    """Nearest-rank percentile of an already sorted list, or ``None``."""
    if not values:
        return None
    rank = max(0, math.ceil(q * len(values)) - 1)
    return values[min(rank, len(values) - 1)]


class Recorder:
    """Per-task entry/exit timestamps, and the window summary over them."""

    def __init__(self, enabled: bool = True, max_samples: int = MAX_SAMPLES,
                 clock: Callable[[], float] = time.monotonic):
        self.enabled = bool(enabled)
        self.max_samples = max(1, int(max_samples))
        self._clock = clock
        self._lock = threading.Lock()
        self._samples: Dict[str, Deque[_Sample]] = {
            name: deque(maxlen=self.max_samples) for name in TASKS
        }

    def begin(self) -> Optional[float]:
        """The entry timestamp, or ``None`` when recording is off.

        A ``None`` here is what makes :meth:`end` a no-op: the disabled path
        must not read a second clock."""
        if not self.enabled:
            return None
        return self._clock()

    def end(self, name: str, started: Optional[float]) -> None:
        """Close one pass of ``name`` started at ``started``.

        An unknown task name, or a ``started`` of ``None`` (the pass began
        while recording was on and the toggle cleared mid-pass, or recording
        was off), is ignored rather than stored under a name the summary
        would not know."""
        if started is None:
            return
        ended = self._clock()
        duration = ended - started
        if duration < 0:  # a clock that stepped backwards says nothing
            return
        with self._lock:
            buf = self._samples.get(name)
            if buf is None:
                return
            buf.append((started, duration))

    def reset(self) -> None:
        with self._lock:
            for buf in self._samples.values():
                buf.clear()

    def summary(self, window_s: float = WINDOW_S,
                now: Optional[float] = None) -> List[dict]:
        """One row per task: passes inside the window, total, p50/p99 in ms."""
        moment = self._clock() if now is None else now
        floor = moment - max(0.0, float(window_s))
        with self._lock:
            snapshot = {name: list(buf) for name, buf in self._samples.items()}
        rows = []
        for name in TASKS:
            durations = sorted(d for started, d in snapshot.get(name, ())
                               if started >= floor)
            total = sum(durations)
            rows.append({
                "task": name,
                "count": len(durations),
                "total_ms": round(total * 1000.0, 3),
                "p50_ms": _rounded(_percentile(durations, 0.50)),
                "p99_ms": _rounded(_percentile(durations, 0.99)),
                "max_ms": _rounded(durations[-1] if durations else None),
            })
        return rows

    def payload(self, window_s: float = WINDOW_S,
                now: Optional[float] = None) -> dict:
        """The ``GET /api/periodic-tasks`` answer."""
        return {
            "enabled": self.enabled,
            "window_seconds": float(window_s),
            "max_samples": self.max_samples,
            "tasks": self.summary(window_s=window_s, now=now),
        }


def _rounded(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(value * 1000.0, 3)


#: The daemon's recorder. Module-level so the decorators and the API handler
#: read the same buffers; ``create_app`` sets ``enabled`` from the saved
#: ``daemon.periodic_stats`` and ``PUT /api/periodic-tasks-setting`` changes
#: it live.
RECORDER = Recorder()


def enabled() -> bool:
    return RECORDER.enabled


def set_enabled(value: bool) -> None:
    RECORDER.enabled = bool(value)


def begin() -> Optional[float]:
    return RECORDER.begin()


def end(name: str, started: Optional[float]) -> None:
    RECORDER.end(name, started)


def payload(window_s: float = WINDOW_S) -> dict:
    return RECORDER.payload(window_s=window_s)


def measured(name: str) -> Callable:
    """Decorate one periodic pass, sync or async, with an entry and an exit.

    Only the two timestamps: no arguments are copied and nothing is inspected
    while the decorated call runs. A pass that raises is still recorded, so a
    task that fails fast does not disappear from the table.
    """
    def decorate(fn: Callable) -> Callable:
        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def async_wrapper(*args, **kwargs):
                started = begin()
                try:
                    return await fn(*args, **kwargs)
                finally:
                    end(name, started)
            return async_wrapper

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            started = begin()
            try:
                return fn(*args, **kwargs)
            finally:
                end(name, started)
        return wrapper
    return decorate
