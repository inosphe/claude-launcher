"""Section timings for the two reads the dashboard polls (claunch-igq4t).

``GET /api/sessions`` and ``GET /api/beads`` assemble thousands of rows per
request, and the question that kept coming back was which stage spends the
time. The stall sampler and a flame graph answer what runs on the loop, but
not how one request's seconds divide between the stages it awaits -- the
assembly runs in a worker, and a capture cannot say which of the three
thousand rows paid for what.

This module is that division and nothing else. A caller asks
:func:`profiler` once per request; the answer is a :class:`Profiler` when
``CLAUNCH_LIST_PROFILE`` is set to something other than ``0``, and a
:class:`_Off` whose every method is a no-op otherwise. Call sites wrap a
stage with :meth:`Profiler.span` or time it with :meth:`Profiler.start` /
:meth:`Profiler.stop` and report it with :meth:`Profiler.add`; at the end of
the request the caller logs :meth:`Profiler.line`, which is one line naming
each section in milliseconds.

The counters are wall time observed by the calling code, so an ``await``
section includes time the request waited for its worker, and a stage that
runs rows in a loop reports the sum its iterations took. That is the
question being asked -- which part of one request's wall clock is this --
so no attempt is made to subtract waits.
"""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from typing import Dict, Optional

#: Any value but empty or ``0`` turns the timings on. Read per request, so a
#: daemon started before the operator set it still answers with timings after
#: the next request -- the variable only has to reach the daemon's own
#: environment for a restart to be worth anything, and reading it per request
#: costs a dict lookup.
ENV = "CLAUNCH_LIST_PROFILE"


class _Off:
    """The profiler when nobody asked for one: same calls, no work."""

    enabled = False

    def start(self) -> int:
        return 0

    def stop(self, started: int) -> float:
        return 0.0

    def add(self, name: str, seconds: float) -> None:
        return None

    def count(self, name: str, n: int = 1) -> None:
        return None

    @contextmanager
    def span(self, name: str):
        yield

    def line(self) -> str:
        return ""


class Profiler:
    """Wall time per named section, for one request."""

    enabled = True

    def __init__(self) -> None:
        self._seconds: Dict[str, float] = {}
        self._counts: Dict[str, int] = {}
        self._began = time.perf_counter()

    def start(self) -> int:
        return time.perf_counter_ns()

    def stop(self, started: int) -> float:
        return (time.perf_counter_ns() - started) / 1e9

    def add(self, name: str, seconds: float) -> None:
        self._seconds[name] = self._seconds.get(name, 0.0) + seconds

    def count(self, name: str, n: int = 1) -> None:
        self._counts[name] = self._counts.get(name, 0) + n

    @contextmanager
    def span(self, name: str):
        started = time.perf_counter_ns()
        try:
            yield
        finally:
            self.add(name, (time.perf_counter_ns() - started) / 1e9)

    def line(self) -> str:
        """One line: every counted name, largest first, then the counts."""
        rows = " ".join(
            f"{name}={seconds:.3f}s"
            for name, seconds in sorted(self._seconds.items(),
                                        key=lambda kv: -kv[1])
        )
        counts = " ".join(
            f"{name}={n}" for name, n in sorted(self._counts.items())
        )
        total = time.perf_counter() - self._began
        parts = [f"total={total:.3f}s"]
        if rows:
            parts.append(rows)
        if counts:
            parts.append(counts)
        return " ".join(parts)


_OFF = _Off()


def _on() -> bool:
    return os.environ.get(ENV, "").strip() not in ("", "0")


def profiler() -> object:
    """A :class:`Profiler` when ``CLAUNCH_LIST_PROFILE`` is on, else a no-op."""
    return Profiler() if _on() else _OFF


def log_line(kind: str, prof: object, detail: str = "") -> Optional[str]:
    """The line a caller logs, or ``None`` when no profiler is on."""
    if not getattr(prof, "enabled", False):
        return None
    tail = f" {detail}" if detail else ""
    return f"{kind} profile{tail}: {prof.line()}"
