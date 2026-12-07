"""How late the daemon's event loop runs its callbacks (claunch-y9ax9).

Every HTTP request, terminal socket and control socket shares one event
loop, so a synchronous stretch anywhere in the daemon (a log walk, a process
spawn, a JSON dump) delays all of them at once. The web page's latency badge
measures a round trip; this says how much of that round trip was the loop
being busy rather than the network, which is the number a fix to the daemon
is judged by.

The measure is the standard one: a task asks to wake every ``interval``
seconds and records how far past the deadline it actually woke. Nothing can
run on the loop while another callback holds it, so the overshoot is the
longest stall that ended in that interval.

That number says *that* the loop stalled, not *what* held it. The holder is
on the loop thread's stack while the stall lasts, and nothing on the loop can
look at it then. :class:`StallSampler` is a plain thread that watches the
wake-ups from outside: once the loop is ``threshold`` seconds past a wake-up
it sends the loop thread ``SIGPROF`` every ``SAMPLE_INTERVAL`` seconds until
the next wake-up, and then writes the stacks it saw, most frequent first, to
daemon.log (claunch-1o4bz: stalls of up to 17s on a free-threaded daemon, the
loop thread at 100% CPU throughout, and no external profiler able to attach
-- ``ptrace_scope=1``, no root). It costs one clock read per
``SAMPLE_INTERVAL`` while the loop is healthy.

The stack is read by the loop thread itself, in the signal handler, which
Python runs on the main thread between bytecodes; the sampler thread never
touches another thread's frames. Reading them from outside
(``sys._current_frames()`` and then ``f_back``) killed the daemon with
SIGSEGV in CPython's ``frame_back_get`` (claunch-1o4bz.2: pid 777252,
2026-11-12; reproduced in a few seconds against an asyncio workload on
3.14.7, with the GIL on and off). Two consequences of the handler route:
the loop must run on the main thread (it does, ``daemon/__main__.py``), and
signals sent while the loop is inside one long C call are delivered when
that call returns -- the stack is still the Python caller of that call, but
the samples of that stretch arrive together and may coalesce.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import gc
import logging
import os
import signal
import threading
import time
from typing import Any, Callable, Deque, List, NamedTuple, Optional, Tuple

#: Seconds between wake-ups. Short enough to catch a stall a person notices
#: (100 ms), cheap enough to be nothing (ten timer callbacks a second).
INTERVAL = 0.1
#: Seconds of history the ``max_ms`` answer covers. The web page asks every
#: 5 seconds; stalls seen on the live daemon came about every 10 seconds, so
#: a window shorter than that would read a busy loop as idle between them.
WINDOW = 30.0
#: Seconds of lateness at or above which a wake-up is written to daemon.log
#: (``daemon.loop_lag_log_s``; 0 turns it off). The page's latency badge shows
#: the last 30 seconds only, so a stall that ended before anyone looked left
#: no evidence (claunch-ny5i3: health probes went unanswered for up to ~10s
#: with nothing recorded).
LOG_THRESHOLD = 1.0

#: Seconds between two reads of the loop thread's stack during a stall. A
#: stall worth sampling is at least ``LOG_THRESHOLD`` long, so 20 reads a
#: second gives 20+ samples per stall, enough to tell the hot frame from a
#: passing one.
SAMPLE_INTERVAL = 0.05
#: Innermost frames kept per sample. The hot function and the handler that
#: called it are near the top; the asyncio/aiohttp machinery below them is
#: the same for every stall.
STACK_DEPTH = 14
#: Distinct stacks written per stall report.
TOP_STACKS = 3
#: Distinct callback names written per ready-queue census line, most
#: frequent first. Eight covers the shapes that matter (task steps of the
#: hottest coroutines, a project ``call_soon``); a longer list is noise in a
#: log line an operator reads during an incident.
TOP_READY = 8
#: Fraction of ``threshold`` at which sampling starts. A stall is only known
#: to be reportable once it reaches the threshold, but by then the samples
#: taken before it are lost; starting at half and dropping the ones that end
#: short doubles the samples of a stall just over the threshold.
SAMPLE_FROM = 0.5

#: ``stat0`` not passed to :meth:`StallSampler._sample_stall` (``None`` is a
#: real reading: no /proc).
_UNREAD: Any = object()

#: Samples kept per stall at most (a stall of minutes would otherwise grow
#: the counter for its whole length); the duration is still measured.
MAX_SAMPLES = 2000
#: Stall reports kept in memory for :meth:`StallSampler.recent`.
RECENT = 20

log = logging.getLogger("claunch.daemon.loop_lag")

_PKG_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _where(filename: str) -> str:
    """A frame's file, short: relative to the package's parent for our own
    code, from ``site-packages/`` on for a dependency, else the base name."""
    if filename.startswith(_PKG_ROOT):
        return os.path.relpath(filename, os.path.dirname(_PKG_ROOT))
    mark = "site-packages" + os.sep
    if mark in filename:
        return filename.split(mark, 1)[1]
    return os.path.basename(filename)


def frame_stack(frame, depth: int = STACK_DEPTH) -> Tuple[str, ...]:
    """``file:line func`` for the ``depth`` innermost frames, innermost first."""
    out: List[str] = []
    while frame is not None and len(out) < depth:
        code = frame.f_code
        out.append(f"{_where(code.co_filename)}:{frame.f_lineno} {code.co_name}")
        frame = frame.f_back
    return tuple(out)


#: The signal the sampler sends the loop thread. SIGPROF: nothing in the
#: daemon uses it, and a process that is not profiling ignores nothing by it.
SAMPLE_SIGNAL = getattr(signal, "SIGPROF", None)


def can_sample() -> Optional[str]:
    """None when this process can sample a stall, else why it cannot.

    Sampling needs the handler route (see the module docstring): a signal to
    send, a way to aim it at one thread, and the loop on the main thread --
    Python runs signal handlers only there."""
    if SAMPLE_SIGNAL is None or not hasattr(signal, "pthread_kill"):
        return "this platform has no SIGPROF/pthread_kill"
    if threading.current_thread() is not threading.main_thread():
        return "the event loop is not on the main thread"
    return None


#: GC collections kept for matching against stalls (claunch-0ephi.24). A
#: stall report sums the ones that overlap it, so the window only has to
#: outlast one stall.
GC_EVENTS = 256
#: Seconds at or above which one collection is itemised on the stall report's
#: ``pause: gc`` line (claunch-lrt95.20): the same threshold as the stall log.
LONG_GC = 1.0


class GcEvent(NamedTuple):
    """One cyclic collection as :class:`GcLog` saw it.

    ``before``/``after`` are ``gc.get_count()`` at the start and stop
    callbacks, as the interpreter reports them. On the free-threaded build
    ``before[0]`` is not the number of allocations since the last
    collection (measured: 3,585 reported against 86,329 allocated) --
    ``collected`` is the exact count of what the collection freed
    (claunch-lrt95.20 MEASURE gc-mitigation). That build does not collect
    by generation: a "generation 0"
    collection traverses every tracked object (claunch-lrt95.20 MEASURE
    gc-generations), so ``generation`` names what was asked for, not how
    much was walked.
    """

    t0: float
    t1: float
    generation: int
    collected: int
    uncollectable: int
    before: Tuple[int, ...] = ()
    after: Tuple[int, ...] = ()
    #: Seconds from the previous collection's end to this one's start (None
    #: for the first one seen); with ``seconds`` it gives GC pause per hour.
    gap: Optional[float] = None
    #: ``gc.get_threshold()`` when this collection started.
    threshold: Tuple[int, ...] = ()

    @property
    def seconds(self) -> float:
        return self.t1 - self.t0

    def describe(self) -> str:
        return (
            "gen %d %.3fs, count %s -> %s, collected %d, uncollectable %d, "
            "%s since previous, threshold %s" % (
                self.generation, self.seconds,
                ",".join(map(str, self.before)) or "?",
                ",".join(map(str, self.after)) or "?",
                self.collected, self.uncollectable,
                "?" if self.gap is None else "%.1fs" % self.gap,
                ",".join(map(str, self.threshold)) or "?",
            )
        )

    def as_dict(self) -> dict:
        return {
            "s": round(self.seconds, 3),
            "generation": self.generation,
            "collected": self.collected,
            "uncollectable": self.uncollectable,
            "count_before": list(self.before),
            "count_after": list(self.after),
            "since_previous_s": None if self.gap is None else round(self.gap, 3),
            "threshold": list(self.threshold),
        }


class GcLog:
    """Times every cyclic GC collection through ``gc.callbacks``.

    The callback reads the clock and ``gc.get_count()``, does integer
    arithmetic and appends to a bounded deque -- nothing that walks the heap:
    a stall report must not be paid for by the loop it measures. On a
    free-threaded build a collection stops every thread, so a long one is a
    whole-process pause -- the shape a stall with one or two stack samples
    has (claunch-0ephi.24).

    It also keeps lifetime totals (:meth:`totals`) so a collection that fell
    outside any reported stall is still counted (claunch-lrt95.20).
    Collections never overlap (the interpreter runs one at a time), so the
    callback's own state needs no lock.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        #: The interpreter's counters, read in the callback; tests replace them.
        self._get_count: Callable[[], Tuple[int, ...]] = gc.get_count
        self._get_threshold: Callable[[], Tuple[int, ...]] = gc.get_threshold
        self._events: Deque[GcEvent] = collections.deque(maxlen=GC_EVENTS)
        self._t0: Optional[float] = None
        self._before: Tuple[int, ...] = ()
        self._threshold: Tuple[int, ...] = ()
        self._prev_end: Optional[float] = None
        self._installed = False
        self._since = time.time()
        self._n = 0
        self._seconds = 0.0
        self._collected = 0
        self._uncollectable = 0
        self._by_gen = [0, 0, 0]
        self._long = 0
        self._max: Optional[GcEvent] = None
        self._max_at: Optional[float] = None
        self._last_long: Optional[GcEvent] = None
        self._last_long_at: Optional[float] = None

    def _callback(self, phase: str, info: dict) -> None:
        if phase == "start":
            self._before = self._get_count()
            self._threshold = self._get_threshold()
            self._t0 = self._clock()
            return
        t1 = self._clock()
        t0, self._t0 = self._t0, None
        if t0 is None:
            return
        event = GcEvent(
            t0, t1,
            int(info.get("generation", -1)), int(info.get("collected", 0)),
            int(info.get("uncollectable", 0)), self._before, self._get_count(),
            None if self._prev_end is None else t0 - self._prev_end,
            self._threshold,
        )
        self._prev_end = t1
        self._events.append(event)
        seconds = t1 - t0
        self._n += 1
        self._seconds += seconds
        self._collected += event.collected
        self._uncollectable += event.uncollectable
        if 0 <= event.generation < len(self._by_gen):
            self._by_gen[event.generation] += 1
        if self._max is None or seconds > self._max.seconds:
            self._max, self._max_at = event, time.time()
        if seconds >= LONG_GC:
            self._long += 1
            self._last_long, self._last_long_at = event, time.time()

    def install(self) -> None:
        if not self._installed:
            gc.callbacks.append(self._callback)
            self._installed = True

    def uninstall(self) -> None:
        if self._installed:
            self._installed = False
            with contextlib.suppress(ValueError):
                gc.callbacks.remove(self._callback)

    def _overlapping(self, start: float, end: float):
        for event in list(self._events):
            lo, hi = max(event.t0, start), min(event.t1, end)
            if hi > lo or (event.t0 >= start and event.t1 <= end):
                yield event, max(0.0, hi - lo)

    def overlap(self, start: float, end: float) -> Tuple[float, int, int]:
        """(seconds, collections, oldest generation) of GC inside [start, end]."""
        seconds, count, oldest = 0.0, 0, -1
        for event, inside in self._overlapping(start, end):
            seconds += inside
            count += 1
            oldest = max(oldest, event.generation)
        return seconds, count, oldest

    def long_ones(
        self, start: float, end: float, at_least: float = LONG_GC
    ) -> List[GcEvent]:
        """The collections overlapping [start, end] that lasted ``at_least``
        seconds or more, whole (not cut to the window), oldest first."""
        return [e for e, _ in self._overlapping(start, end) if e.seconds >= at_least]

    def totals(self) -> dict:
        """Lifetime counts since :class:`GcLog` was made: collections, their
        summed and longest time, what they freed, and the interpreter's
        current ``gc.get_count()``/thresholds. Read from any thread; a
        collection finishing during the read can leave one value a step
        ahead of another."""
        def stamp(at: Optional[float]) -> Optional[str]:
            return None if at is None else time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(at))

        return {
            "since": stamp(self._since),
            "collections": self._n,
            "seconds": round(self._seconds, 3),
            "by_generation": list(self._by_gen),
            "collected": self._collected,
            "uncollectable": self._uncollectable,
            "long_threshold_s": LONG_GC,
            "long": self._long,
            "max": None if self._max is None else dict(
                self._max.as_dict(), at=stamp(self._max_at)),
            "last_long": None if self._last_long is None else dict(
                self._last_long.as_dict(), at=stamp(self._last_long_at)),
            "count_now": list(gc.get_count()),
            "threshold": list(gc.get_threshold()),
        }


def proc_stat() -> Optional[Tuple[int, int]]:
    """(major page faults, RSS bytes) of this process, or None off Linux.

    Read on the sampler thread, never the loop. Major faults that rise across
    a stall mean pages came back from disk -- memory pressure or swap
    (claunch-0ephi.24).
    """
    try:
        with open("/proc/self/stat", "rb") as f:
            raw = f.read().decode("ascii", "replace")
    except OSError:
        return None
    # Field 2 (comm) may hold spaces; everything after its ')' is fixed.
    fields = raw.rpartition(")")[2].split()
    try:
        return int(fields[9]), int(fields[21]) * _PAGE_SIZE
    except (IndexError, ValueError):
        return None


try:
    _PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")
except (AttributeError, ValueError, OSError):
    _PAGE_SIZE = 4096


class StallSampler:
    """Read the loop thread's stack while the loop is stalled.

    ``beat()`` is called on the loop at every wake-up; a background thread
    compares the time since the last one with ``threshold``. During a stall
    it signals the loop thread, whose handler records its own stack into
    ``_pending``; the thread drains that when the stall ends. The background
    thread never reads a frame (claunch-1o4bz.2).

    ``start``/``stop`` install and restore the handler, so they must run on
    the main thread (the loop calls them).
    """

    def __init__(
        self,
        *,
        threshold: float,
        interval: float,
        sample_interval: float = SAMPLE_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
        poke: Optional[Callable[[], None]] = None,
    ) -> None:
        self.threshold = threshold
        #: The wake-up interval of the loop task; a beat is due this long
        #: after the previous one, and only the overshoot counts as stall.
        self.interval = interval
        self.sample_interval = sample_interval
        self._clock = clock
        #: Asks the loop thread for one sample; tests replace it.
        self._poke = poke if poke is not None else self._signal_loop
        self._beat = clock()
        self._loop_ident: Optional[int] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._recent: Deque[dict] = collections.deque(maxlen=RECENT)
        #: Stacks the handler recorded, waiting for the sampler thread.
        self._pending: Deque[Tuple[str, ...]] = collections.deque()
        #: Set by the sampler thread for the length of one stall; a signal
        #: that lands after it (sent just before the loop woke) is dropped.
        self._collecting = False
        self._previous_handler: object = None
        self._installed = False
        self.gc_log = GcLog(clock)
        #: Reads (major faults, RSS) at a stall's start and end; tests replace it.
        self._proc_stat = proc_stat

    def beat(self) -> None:
        self._beat = self._clock()

    def _on_signal(self, signum, frame) -> None:
        # Runs on the loop thread: the frame is this thread's own, so walking
        # it is the same as any traceback. No logging, no locks -- the handler
        # interrupts arbitrary code.
        if self._collecting and frame is not None:
            self._pending.append(frame_stack(frame))

    def _signal_loop(self) -> None:
        signal.pthread_kill(self._loop_ident, SAMPLE_SIGNAL)

    def start(self, loop_ident: int) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        if not self._installed:
            self._previous_handler = signal.signal(SAMPLE_SIGNAL, self._on_signal)
            # SA_RESTART: a system call the signal lands in resumes instead of
            # failing with EINTR (Python retries most anyway, PEP 475).
            signal.siginterrupt(SAMPLE_SIGNAL, False)
            self._installed = True
        self.gc_log.install()
        self._loop_ident = loop_ident
        self._beat = self._clock()
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="loop-stall-sampler", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=2.0)
        self._collecting = False
        self.gc_log.uninstall()
        if self._installed:
            self._installed = False
            with contextlib.suppress(ValueError, TypeError, OSError):
                signal.signal(SAMPLE_SIGNAL, self._previous_handler)

    def recent(self) -> List[dict]:
        return list(self._recent)

    def _late(self, beat: float) -> float:
        return self._clock() - beat - self.interval

    def _run(self) -> None:
        # A whole-process pause that starts while the loop is healthy freezes
        # this thread in the wait below, not in _sample_stall's: how late this
        # wait came back, and the /proc reading taken before it, are the
        # pause's own values. Measured after the stall was noticed they read
        # as "this thread on time, no faults" -- the opposite answer.
        stat = self._proc_stat()
        while True:
            asleep = self._clock()
            if self._stop.wait(self.sample_interval):
                return
            late = max(0.0, self._clock() - asleep - self.sample_interval)
            beat = self._beat
            if self._late(beat) >= self.threshold * SAMPLE_FROM:
                self._sample_stall(beat, thread_lag=late, stat0=stat)
            stat = self._proc_stat()

    def _sample_stall(
        self, beat: float, thread_lag: float = 0.0, stat0: Any = _UNREAD,
    ) -> None:
        """Sample one stall from ``beat`` until the loop beats again.

        ``thread_lag`` is how late this thread's wake-up that noticed the
        stall came back; ``stat0`` the (major faults, RSS) reading taken
        before that wake-up. Without one it is read here.
        """
        counts: "collections.Counter[Tuple[str, ...]]" = collections.Counter()
        self._pending.clear()
        if stat0 is _UNREAD:
            stat0 = self._proc_stat()
        self._collecting = True
        pokes = 0
        # This thread is the one that is not the loop: how late its own
        # wake-ups come tells a whole-process pause (both late) from the loop
        # alone being held (this thread on time) -- claunch-1o4bz.3.
        try:
            while self._beat == beat and not self._stop.is_set():
                if pokes < MAX_SAMPLES:
                    self._poke()
                    pokes += 1
                asleep = self._clock()
                self._stop.wait(self.sample_interval)
                thread_lag = max(
                    thread_lag, self._clock() - asleep - self.sample_interval
                )
        finally:
            self._collecting = False
        stat1 = self._proc_stat()
        # popleft, not iteration: a handler that read _collecting just before
        # it went False may still append, and iterating a deque that grows
        # raises.
        samples = 0
        while True:
            try:
                stack = self._pending.popleft()
            except IndexError:
                break
            counts[stack] += 1
            samples += 1
        if self._stop.is_set() and self._beat == beat:
            return
        # The wake-up that ended the stall is the true end; reading the clock
        # here is at most one sample_interval later.
        stalled = self._beat - beat - self.interval
        if stalled < self.threshold:
            return  # sampled from half the threshold, ended short of it
        gc_s, gc_n, gc_gen = self.gc_log.overlap(beat + self.interval, self._beat)
        gc_long = self.gc_log.long_ones(beat + self.interval, self._beat)
        faults = rss = None
        if stat0 is not None and stat1 is not None:
            faults, rss = stat1[0] - stat0[0], stat1[1] - stat0[1]
        self.report(
            stalled, samples, counts,
            gc=(gc_s, gc_n, gc_gen), thread_lag=thread_lag,
            majflt=faults, rss_delta=rss, gc_long=gc_long,
        )

    def report(
        self,
        stalled: float,
        samples: int,
        counts: "collections.Counter[Tuple[str, ...]]",
        *,
        gc: Optional[Tuple[float, int, int]] = None,
        thread_lag: Optional[float] = None,
        majflt: Optional[int] = None,
        rss_delta: Optional[int] = None,
        gc_long: Optional[List[GcEvent]] = None,
    ) -> dict:
        top = counts.most_common(TOP_STACKS)
        entry = {
            "at": time.strftime("%H:%M:%S"),
            "stalled_s": round(stalled, 3),
            "samples": samples,
            "stacks": [{"count": n, "frames": list(st)} for st, n in top],
        }
        # Three values that tell the candidates for a whole-process pause
        # apart (claunch-0ephi.24): GC time inside the stall, how late the
        # sampler thread itself woke, and the major faults / RSS change across
        # the sampled part (from half the threshold to the end).
        if gc is not None:
            entry["gc_s"] = round(gc[0], 3)
            entry["gc_collections"] = gc[1]
            entry["gc_oldest_gen"] = gc[2]
        if gc_long:
            # Each collection of LONG_GC or more, whole: what it was asked
            # to collect, the young count that set it off and what is left
            # after, and what it freed (claunch-lrt95.20).
            entry["gc_long"] = [e.as_dict() for e in gc_long]
        if thread_lag is not None:
            entry["thread_lag_s"] = round(thread_lag, 3)
        if majflt is not None:
            entry["majflt"] = majflt
            entry["rss_delta_mb"] = round((rss_delta or 0) / 1048576, 1)
        self._recent.append(entry)
        lines = [
            "event loop stall stacks: %.3fs, %d sample(s) of the loop thread, "
            "%d distinct" % (stalled, samples, len(counts))
        ]
        extra = []
        if gc is not None:
            part = ("gc %.3fs in %d collection(s), oldest gen %d"
                    % (gc[0], gc[1], gc[2]))
            if gc_long:
                part += " [" + "; ".join(e.describe() for e in gc_long) + "]"
            extra.append(part)
        if thread_lag is not None:
            extra.append("sampler thread late %.3fs" % thread_lag)
        if majflt is not None:
            extra.append("majflt +%d, rss %+.1f MB"
                         % (majflt, (rss_delta or 0) / 1048576))
        if extra:
            lines.append("  pause: " + "; ".join(extra))
        for st, n in top:
            share = 100.0 * n / samples if samples else 0.0
            lines.append("  %d/%d (%.0f%%), innermost first:" % (n, samples, share))
            lines.extend("    " + f for f in st)
        log.warning("\n".join(lines))
        return entry


class LoopLag:
    def __init__(
        self,
        *,
        interval: float = INTERVAL,
        window: float = WINDOW,
        clock: Callable[[], float] = time.monotonic,
        log_threshold: float = LOG_THRESHOLD,
        sample_stalls: bool = True,
    ) -> None:
        self.log_threshold = log_threshold
        #: Reads the loop thread's stack during a stall the log will report;
        #: off with the log (threshold 0) or ``sample_stalls=False``.
        self.sampler: Optional[StallSampler] = (
            StallSampler(threshold=log_threshold, interval=interval)
            if sample_stalls and log_threshold > 0
            else None
        )
        self.interval = interval
        self.window = window
        self._clock = clock
        #: (when the wake-up happened, how late it was in seconds)
        self._samples: Deque[Tuple[float, float]] = collections.deque()
        self._task: Optional[asyncio.Task] = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(
                self._run(), name="loop-lag"
            )
            if self.sampler is not None:
                why_not = can_sample()
                if why_not is not None:
                    log.info("event loop stall sampler off: %s", why_not)
                    self.sampler = None
                else:
                    self.sampler.start(threading.get_ident())

    async def stop(self) -> None:
        if self.sampler is not None:
            self.sampler.stop()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                # The measuring task died on its own error. Stopping it is
                # all the caller asked for; raising here failed the daemon's
                # shutdown hook and with it the restart (claunch-5men0).
                log.exception("loop-lag task failed")

    async def _run(self) -> None:
        while True:
            due = self._clock() + self.interval
            await asyncio.sleep(self.interval)
            now = self._clock()
            if self.sampler is not None:
                self.sampler.beat()
            self.record(now, max(0.0, now - due))

    def _ready_census(self, loop) -> List[Tuple[str, int]]:
        """What the ready queue holds right now, most frequent first.

        ``len(loop._ready)`` says how long the loop's next pass will be but
        not whose callbacks make it that long, so a stall log naming only the
        count cannot say who queues them (claunch-47edk). Every entry is an
        :class:`asyncio.Handle` whose ``_callback`` is one of three shapes:

        * a bound method -- the ``task_step`` of an asyncio Task, whose
          ``__self__`` is the Task (``__self__.get_coro().__qualname__``
          names the coroutine the task runs; Future callbacks use this too);
        * a plain function -- a ``loop.call_soon(fn)`` from project code;
        * anything else (a functools.partial, a C-level callback) -- named by
          its type instead, so nothing is silently dropped.

        Cost is one attribute read per entry: measured 0.10 us per callback
        over 400 entries on this host. It runs only while a stall is being
        reported (``record`` past the threshold) or when a test drives it,
        never per loop pass -- the census walking 2,600 entries costs about
        0.3 ms, and a census per pass would be the very bookkeeping
        scheduling-only already charges for.
        """
        seen: dict = {}
        try:
            entries = list(loop._ready)
        except (AttributeError, TypeError):
            return []
        except RuntimeError:
            # ``deque mutated during iteration``: another thread queued a
            # callback (``call_soon_threadsafe``) while the copy ran. On the
            # free-threaded build nothing holds that thread off, and this
            # raised out of the restart's teardown and left the daemon down
            # with no successor (claunch-5men0). The census is a diagnostic;
            # a missed one costs one log line.
            return []
        for handle in entries:
            try:
                callback = handle._callback
            except AttributeError:
                name = "?"
            else:
                owner = getattr(callback, "__self__", None)
                coro = None
                if owner is not None:
                    getter = getattr(owner, "get_coro", None)
                    if getter is not None:
                        try:
                            coro = getter()
                        except (AttributeError, RuntimeError):
                            coro = None
                if coro is not None:
                    name = getattr(coro, "__qualname__", None) or type(coro).__name__
                else:
                    name = getattr(callback, "__qualname__", None) or type(
                        callback).__name__
            seen[name] = seen.get(name, 0) + 1
        return sorted(seen.items(), key=lambda item: (-item[1], item[0]))

    def record(self, now: float, late: float) -> None:
        if self.log_threshold > 0 and late >= self.log_threshold:
            log.warning(
                "event loop stalled: woke %.3fs late (threshold %.3fs, "
                "interval %.3fs, at %s)",
                late,
                self.log_threshold,
                self.interval,
                time.strftime("%H:%M:%S"),
            )
            # These are the queue sizes at the first wake-up after the stall,
            # not counts captured during it. Some event-loop implementations
            # do not expose asyncio's internal queues.
            try:
                loop = asyncio.get_running_loop()
                scheduled = len(loop._scheduled)
                ready = len(loop._ready)
            except (RuntimeError, AttributeError, TypeError):
                pass
            else:
                log.warning("event loop queues after stall: scheduled=%d ready=%d",
                            scheduled, ready)
                census = self._ready_census(loop)
                if census:
                    # The count is the loop's next pass; the census is who
                    # makes it that long (claunch-47edk). Both are read at
                    # the same wake-up, so they describe the same pass.
                    log.warning(
                        "event loop ready queue holds: %s",
                        ", ".join(f"{name}={count}" for name, count in census[:TOP_READY]),
                    )
        self._samples.append((now, late))
        horizon = now - self.window
        while self._samples and self._samples[0][0] < horizon:
            self._samples.popleft()

    def gc_totals(self) -> Optional[dict]:
        """:meth:`GcLog.totals` of the stall sampler, or None when the
        sampler is off (it owns the GC callback)."""
        return None if self.sampler is None else self.sampler.gc_log.totals()

    def snapshot(self) -> dict:
        """``lag_ms``: the last wake-up's delay. ``max_ms``: the worst in the
        last ``window_s`` seconds. Both None before the first wake-up."""
        if not self._samples:
            return {"lag_ms": None, "max_ms": None, "window_s": self.window}
        return {
            "lag_ms": round(self._samples[-1][1] * 1000, 1),
            "max_ms": round(max(late for _, late in self._samples) * 1000, 1),
            "window_s": self.window,
        }
