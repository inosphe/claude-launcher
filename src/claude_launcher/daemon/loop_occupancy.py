"""What the event loop spends its time on, by category (claunch-c2k7k).

:mod:`daemon.loop_lag` answers *that* the loop stalled and, for stalls of at
least ``LOG_THRESHOLD`` (1.0 s), *which stack* held it. That leaves two gaps
this module fills:

* stalls shorter than the threshold are never written anywhere, and a loop
  busy in many short stretches of 0.2–0.9 s looks idle in the stall log while
  every request still waits behind it;
* the stall log keeps the top stacks of one stall, not a running total per
  category, so "how much of the window did session assembly take" has no
  answer.

So this samples the loop thread continuously at a low interval (default
0.1 s) from a background thread, attributes every sample to the innermost
*project* frame -- the category -- and logs the per-category seconds once per
report window (default 10 minutes).

The handler runs on the loop thread and does the whole per-sample cost: it
walks the interrupted thread's frames (at most ``STACK_DEPTH``), maps each
file to a short name, and appends one category string to a deque. That walk
cannot be deferred -- the next sample is the only honest read of the stack,
and a frame kept for later would describe a call that has since returned --
so it is kept small: the path mapping is cached per file, and the handler runs
no logging, no locks and no allocation beyond the string. Aggregation,
formatting and I/O happen on the background thread.

Signal choice
-------------
This uses ``SIGVTALRM``, deliberately not ``SIGPROF``. ``StallSampler`` in
:mod:`daemon.loop_lag` already installs a ``SIGPROF`` handler on the loop
thread; a process has one handler per signal, so installing a second would
replace it and stall detection would stop with no error. ``SIGVTALRM`` is
unused by the daemon (nothing in ``src/`` calls ``setitimer`` or names it), so
the two samplers coexist. A test pins that coexistence --
``tests/test_loop_occupancy.py``. Within this module only one instance owns
the handler at a time (``_ACTIVE``): a second live one would replace the
first's handler and a later stop would restore the wrong one, which nested
apps in a test process do hit.

What is measured and what is not
--------------------------------
A signal lands about once per interval of wall time, including while the loop
is blocked in the selector: the handler interrupts the syscall and runs when
the interpreter gets control, so the next sample is taken after another
interval. Measured on this host: a 4.0 s window with 0.99 s of loop CPU took
37 samples at a 0.1 s interval, 36 of them in ``selector-wait``. Each sample
therefore stands for one poke period of wall time. Time the loop spends idle
in ``epoll`` is its own row (``selector-wait``); a synchronous blocking call
under project code (a ``subprocess`` wait under ``git``) counts toward that
project frame, which is what "that function held the loop" means.

The rows are not stretched to fill the window. A category's seconds are
``samples * poke_period``, where ``poke_period`` is the measured seconds
between two pokes (``_stop.wait(interval)`` plus wake-up cost, so a little
longer than ``interval``), and the rest of the window is reported as
``unmeasured`` instead of being spread over the categories. Two numbers
separate the reasons a window is not fully covered: ``mean_period_s``
(``window / samples``) is the period the samples imply, and ``lost_samples``
(``pokes - samples``) counts pokes whose signal never landed. Pokes slower
than ``interval`` make ``mean_period_s`` larger with ``lost_samples`` at
zero; a deferred signal makes ``lost_samples`` positive.

The main thread's CPU counters from ``/proc/<pid>/task/<pid>/stat`` are logged
beside the rows as a cross-check: the loop runs on the main thread, so
``window - loop_cpu`` approximates the ``selector-wait`` row. They are not
used to scale the samples.
"""

from __future__ import annotations

import collections
import contextlib
import functools
import logging
import os
import signal
import threading
import time
from typing import Callable, Dict, Optional

log = logging.getLogger("claunch.daemon.loop_occupancy")

#: Seconds between two samples of the loop thread. Ten a second is enough to
#: attribute cumulative time to a category; finer would only raise the signal
#: rate on the thread it measures.
INTERVAL = 0.1
#: Seconds between two log lines. Ten minutes matches the window the issue
#: reports in; a shorter window makes the shares noisier without adding value.
REPORT_INTERVAL = 600.0
#: Innermost frames walked per sample before giving up on finding a project
#: frame. The project handler is near the top of a loop stack; deeper is
#: asyncio and the HTTP stack, which say nothing about the category.
STACK_DEPTH = 14
#: Turn the sampler off with this set to 0/off/false/no. Read once at start.
ENV = "CLAUNCH_LOOP_OCCUPANCY"

#: The signal this sampler sends the loop thread. None where the platform has
#: no SIGVTALRM (Windows), and the sampler then stays off.
SAMPLE_SIGNAL = getattr(signal, "SIGVTALRM", None)

_PKG_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: Frames that belong to the loop's own entry or to the stall sampler, not to
#: work. A stack whose only project frames are these is asyncio-internal work
#: and is reported as such instead of as a heavy function.
_IGNORED = {
    ("daemon/__main__.py", "main"),
    ("daemon/__main__.py", "<module>"),
    ("daemon/loop_lag.py", "frame_stack"),
    ("daemon/loop_lag.py", "_where"),
    ("daemon/loop_lag.py", "_on_signal"),
}

_ASYNCIO_BASES = {
    "base_events.py", "events.py", "futures.py", "tasks.py",
    "selector_events.py", "selectors.py", "runners.py", "locks.py",
    "queues.py", "transports.py", "protocols.py", "streams.py",
    "subprocess.py", "unix_events.py", "windows_events.py", "sslproto.py",
    "coroutines.py",
}

_OFF_VALUES = {"0", "off", "false", "no", "none"}

#: The instance that owns the process-wide signal handler. A process has one
#: handler per signal, so a second live sampler would replace the first's and
#: a later stop would restore the wrong one. Nested apps (tests build several)
#: hit exactly that; the second sampler stays off and says so.
_ACTIVE: Optional["LoopOccupancy"] = None


def enabled_from_env() -> bool:
    """On unless ``CLAUNCH_LOOP_OCCUPANCY`` names an off value."""
    return os.environ.get(ENV, "").strip().lower() not in _OFF_VALUES


@functools.lru_cache(maxsize=512)
def _where(filename: str) -> str:
    """A frame's file, short: ``claude_launcher/...`` for our code, the path
    under ``site-packages`` for a dependency, else the base name.

    Cached by filename: this runs inside the signal handler, and the set of
    files the loop executes is small, so the relpath is paid once per file.
    """
    # The answer is always '/'-separated: the categorisers below split on
    # '/', and on Windows a frame's file may carry either separator.
    if filename.startswith(_PKG_ROOT):
        return os.path.relpath(filename, os.path.dirname(_PKG_ROOT)).replace(os.sep, "/")
    path = filename.replace(os.sep, "/")
    mark = "site-packages/"
    if mark in path:
        return path.split(mark, 1)[1]
    # A relative checkout path (``src/claude_launcher/...``) still names the
    # package; keep the part from ``claude_launcher/`` on.
    idx = path.find("claude_launcher/")
    if idx >= 0:
        return path[idx:]
    return os.path.basename(filename)


def category_from_frames(frames) -> str:
    """Category of an innermost-first list of ``path:line func`` strings."""
    work = []
    for entry in frames:
        head, _, func = entry.rpartition(" ")
        path, _, _line = head.rpartition(":")
        if path.startswith("claude_launcher/"):
            mod = path.split("claude_launcher/", 1)[1]
            if (mod, func) in _IGNORED:
                continue
            return f"{mod}:{func}"
        work.append((path, func))
    if not work:
        return "unknown"
    path, func = work[0]
    base = path.rsplit("/", 1)[-1]
    if base in ("selectors.py", "selector_events.py") and any(
        k in func for k in ("select", "poll", "epoll")
    ):
        return "selector-wait"
    if "/" not in path and base in _ASYNCIO_BASES:
        return "scheduling-only"
    if "/" in path:  # a dependency frame, e.g. aiohttp/..., pyte/...
        return "library:" + path.split("/", 1)[0]
    return "scheduling-only"


def category_of_frame(frame, depth: int = STACK_DEPTH) -> str:
    """Category of a live frame, innermost first, walking at most ``depth``."""
    first = None
    cur = frame
    walked = 0
    while cur is not None and walked < depth:
        code = cur.f_code
        where = _where(code.co_filename)
        if where.startswith("claude_launcher/"):
            mod = where.split("claude_launcher/", 1)[1]
            if (mod, code.co_name) not in _IGNORED:
                return f"{mod}:{code.co_name}"
        elif first is None:
            first = f"{where}:{cur.f_lineno} {code.co_name}"
        cur = cur.f_back
        walked += 1
    return category_from_frames([first] if first else [])


def parse_loop_cpu(raw: str, ticks: Optional[int] = None) -> Optional[float]:
    """utime+stime seconds from one ``/proc/<pid>/task/<pid>/stat`` line.

    Field 2 is the command in parentheses and may itself contain spaces and
    ``)``, so the fields are counted from the LAST ``)``: utime is field 14
    and stime field 15, i.e. indexes 11 and 12 after it.
    """
    after = raw[raw.rfind(")") + 2:].split()
    try:
        utime, stime = int(after[11]), int(after[12])
    except (IndexError, ValueError):
        return None
    return (utime + stime) / (ticks if ticks else os.sysconf("SC_CLK_TCK"))


def read_loop_cpu(pid: Optional[int] = None) -> Optional[float]:
    """Main-thread CPU seconds from ``/proc/<pid>/task/<pid>/stat``.

    The event loop runs on the main thread (``daemon/__main__.py``), so the
    main thread's utime+stime is the loop's CPU time. None when the file is
    unavailable (not Linux, gone) -- the report then omits the CPU line
    instead of inventing one.
    """
    pid = pid or os.getpid()
    try:
        with open(f"/proc/{pid}/task/{pid}/stat", "r") as fh:
            raw = fh.read()
    except OSError:
        return None
    return parse_loop_cpu(raw)


def can_collect() -> Optional[str]:
    """None when this process can sample, else why it cannot."""
    if SAMPLE_SIGNAL is None or not hasattr(signal, "pthread_kill"):
        return "this platform has no SIGVTALRM/pthread_kill"
    if threading.current_thread() is not threading.main_thread():
        return "the event loop is not on the main thread"
    return None


class LoopOccupancy:
    """Sample the loop thread continuously and log seconds per category.

    ``start``/``stop`` install and restore the signal handler, so they run on
    the loop (main) thread. A background thread sends the signal; the handler
    walks the frames to the category and records only that string, and the
    thread aggregates and reports.
    """

    def __init__(
        self,
        *,
        interval: float = INTERVAL,
        report_interval: float = REPORT_INTERVAL,
        enabled: bool = True,
        clock: Callable[[], float] = time.monotonic,
        poke: Optional[Callable[[], None]] = None,
        cpu_reader: Callable[[], Optional[float]] = read_loop_cpu,
        executor_window: Optional[Callable[[], Optional[dict]]] = None,
    ) -> None:
        self.interval = interval
        #: The thread pools' rows for the same window (claunch-t7d3w,
        #: ``executor_meter.take_windows``), logged under the loop rows so the
        #: loop's and the pools' time of one window read in one place.
        self._executor_window = executor_window
        self.report_interval = report_interval
        self.enabled = enabled
        self._clock = clock
        self._poke = poke if poke is not None else self._signal_loop
        self._cpu_reader = cpu_reader
        self._loop_ident: Optional[int] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._pending: collections.deque = collections.deque()
        self._counts: collections.Counter = collections.Counter()
        #: Pokes sent in the window and the first/last one's time. Their span
        #: over ``pokes - 1`` is the real sampling period: ``_stop.wait(i)``
        #: plus wake-up cost, always a little longer than ``interval``.
        self._pokes = 0
        self._first_poke: Optional[float] = None
        self._last_poke: Optional[float] = None
        self._previous_handler: object = None
        self._installed = False
        self._collecting = False
        #: True between a start that took the signal and its stop. It is what
        #: makes ``stop`` idempotent: a second stop (or one without a start)
        #: must not report the same window twice -- the daemon's shutdown path
        #: calls it whatever state start left behind.
        self._running = False
        self._window_start = clock()
        self._cpu_start = cpu_reader()
        #: The last report entry, so a test or the daemon can read it back.
        self._last_report: Optional[dict] = None

    # -- sampling -------------------------------------------------------
    def observe(self, frame) -> None:
        """Record one sample of ``frame`` (the handler, or a test)."""
        if frame is not None:
            self._pending.append(category_of_frame(frame))

    def _on_signal(self, signum, frame) -> None:
        # A signal sent just before stop() can land after it cleared the flag;
        # dropping it keeps a stopped sampler from counting into a later start.
        if self._collecting:
            self.observe(frame)

    def _signal_loop(self) -> None:
        signal.pthread_kill(self._loop_ident, SAMPLE_SIGNAL)

    # -- lifecycle ------------------------------------------------------
    def start(self) -> None:
        global _ACTIVE
        if not self.enabled:
            log.info("loop occupancy off (%s=0)", ENV)
            return
        if self._thread is not None and self._thread.is_alive():
            return
        if _ACTIVE is not None and _ACTIVE is not self:
            log.info("loop occupancy off: another sampler already owns the signal")
            return
        why_not = can_collect()
        if why_not is not None:
            log.info("loop occupancy off: %s", why_not)
            return
        if not self._installed:
            self._previous_handler = signal.signal(SAMPLE_SIGNAL, self._on_signal)
            # SA_RESTART: a syscall the signal lands in resumes instead of
            # failing with EINTR (PEP 475 retries most anyway).
            signal.siginterrupt(SAMPLE_SIGNAL, False)
            self._installed = True
        _ACTIVE = self
        self._running = True
        self._loop_ident = threading.get_ident()
        self._collecting = True
        self._counts.clear()
        self._pokes = 0
        self._first_poke = self._last_poke = None
        self._window_start = self._clock()
        self._cpu_start = self._cpu_reader()
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="loop-occupancy", daemon=True
        )
        self._thread.start()

    def stop(self) -> Optional[dict]:
        """Stop sampling and report the window it did not get to log.

        The background thread reports every ``report_interval``; without this
        the samples since its last report -- up to ten minutes of them -- are
        dropped at shutdown. Idempotent: a stop with no start, a second stop,
        or a stop after the thread already ended all leave the run untouched
        and report nothing twice (the daemon's shutdown path reaches this
        whatever start did). Returns the final report, or None when there was
        nothing to report.
        """
        global _ACTIVE
        if not self._running:
            return None
        self._running = False
        self._stop.set()
        self._collecting = False
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=2.0)
        if self._installed:
            self._installed = False
            with contextlib.suppress(ValueError, TypeError, OSError):
                signal.signal(SAMPLE_SIGNAL, self._previous_handler)
        if _ACTIVE is self:
            _ACTIVE = None
        # After the join, so no sample lands between the drain and the write.
        return self.report()

    # -- aggregation ----------------------------------------------------
    def note_poke(self) -> None:
        """Record one poke's time, then send it (the background thread)."""
        now = self._clock()
        if self._first_poke is None:
            self._first_poke = now
        self._last_poke = now
        self._pokes += 1
        self._poke()

    def _measured_period(self) -> float:
        """Real seconds between two pokes in this window, else ``interval``."""
        if self._pokes > 1 and self._first_poke is not None and self._last_poke is not None:
            span = self._last_poke - self._first_poke
            if span > 0:
                return span / (self._pokes - 1)
        return self.interval

    def _run(self) -> None:
        next_report = self._clock() + self.report_interval
        while not self._stop.wait(self.interval):
            self.note_poke()
            if self._clock() >= next_report:
                self.report()
                next_report = self._clock() + self.report_interval

    def report(self) -> Optional[dict]:
        """Drain the samples, log the window, and keep the entry."""
        while self._pending:
            try:
                self._counts[self._pending.popleft()] += 1
            except IndexError:
                break
        now = self._clock()
        window = max(0.0, now - self._window_start)
        cpu_now = self._cpu_reader()
        cpu = (cpu_now - self._cpu_start) if (
            cpu_now is not None and self._cpu_start is not None) else None
        total = sum(self._counts.values())
        rows = self._counts.most_common()
        if window <= 0 or total == 0:
            self._counts.clear()
            self._window_start = now
            self._cpu_start = cpu_now
            self._pokes = 0
            self._first_poke = self._last_poke = None
            return None
        # One sample stands for one measured poke period of wall time; the
        # rows are not stretched to fill the window. The gap between the two
        # has two sources, reported separately: the poke cadence is longer
        # than ``interval`` by wake-up cost (``poke_period_s``, and
        # ``mean_period_s`` = window/samples says what the samples imply), and
        # a poke whose signal never landed is a lost sample (``lost_samples``).
        # What remains is ``unmeasured``. ``loop_cpu`` is logged beside them as
        # a cross-check and never scales them.
        period = self._measured_period()
        pokes = self._pokes
        lost = max(0, pokes - total)
        mean_period = window / total
        scale = period
        covered = total * scale
        unmeasured = max(0.0, window - covered)
        entry = {
            "at": time.strftime("%H:%M:%S"),
            "window_s": round(window, 1),
            "samples": total,
            "pokes": pokes,
            "lost_samples": lost,
            "mean_period_s": round(mean_period, 4),
            "poke_period_s": round(period, 4),
            "covered_s": round(covered, 1),
            "coverage": round(min(1.0, covered / window), 3),
            "unmeasured_s": round(unmeasured, 1),
            "loop_cpu_s": None if cpu is None else round(cpu, 2),
            "loop_cpu_pct": None if cpu is None else round(100.0 * cpu / window, 2),
            "categories": [
                {"category": cat, "samples": n, "seconds": round(n * scale, 2)}
                for cat, n in rows
            ],
        }
        lines = [
            "loop occupancy: window=%.1fs samples=%d pokes=%d mean_period=%.1fms "
            "covered=%.1fs lost=%d%s" % (
                window, total, pokes, 1000.0 * mean_period, covered, lost,
                "" if cpu is None else
                ", loop_cpu=%.2fs (%.1f%%)" % (cpu, 100.0 * cpu / window),
            )
        ]
        for cat, n in rows[:20]:
            lines.append("  %.2fs (%5.1f%%)  %s" % (
                n * scale, 100.0 * n / total, cat))
        if unmeasured > 0.05:
            lines.append("  %.2fs (unmeasured: window - covered)  unmeasured" % unmeasured)
        if self._executor_window is not None:
            from . import executor_meter

            windows = self._executor_window()
            entry["executor"] = windows
            lines.extend(executor_meter.window_lines(windows))
        log.info("\n".join(lines))
        self._last_report = entry
        self._counts.clear()
        self._window_start = now
        self._cpu_start = cpu_now
        self._pokes = 0
        self._first_poke = self._last_poke = None
        return entry

    def recent(self) -> Optional[dict]:
        return self._last_report
