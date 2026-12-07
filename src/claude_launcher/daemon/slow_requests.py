"""One daemon.log line for each HTTP request that took longer than a threshold (claunch-lrt95.4).

aiohttp's access log is off on this daemon (``AppRunner(access_log=None)``):
turning it on would write every poll of every open page. That left no record
of how long any one request took, so a client that reported a 10.2 s session
list right after a restart could not be matched against anything the daemon
wrote (claunch-lrt95.3). This module writes only the requests over
``daemon.slow_request_log_s`` seconds (default 1.0, 0 turns it off), one line
each:

    slow request: GET /api/sessions?state,view 200 10.214s started=12:05:04.123
      thread=worker worker=9.460s/1 queue=0.002s rest=0.752s shared=computed

* the path is the request's own; the query keeps its **key names only**,
  sorted, never a value. No header, body, cookie or token is read.
* ``started`` is the wall-clock time the request reached the middleware, to the
  millisecond, so a client-side probe can be matched to the second. The line's
  own log timestamp is when it ended.
* ``worker``/``queue`` are the run and queue-wait seconds of the jobs this
  request handed to a metered thread pool (``executor_meter`` puts the
  request's :class:`~.executor_meter.RequestWork` on each job it submits);
  the number after ``/`` is how many jobs. ``rest`` is the remainder: time on
  the loop thread and waits outside a metered pool (a subprocess, the
  shared-reads builder, another lock). ``thread`` is ``worker`` when the pool
  share is at least half the request, else ``loop``. With
  ``CLAUNCH_EXECUTOR_METER=0`` nothing is metered and the line says
  ``worker=unmetered thread=unknown`` rather than reporting zero.
* ``shared`` is the shared-reads provenance header the response carries
  (``served``/``joined``/``computed``), ``-`` when it carries none (an unshared
  route, or a delta/304 the route cut from a shared body).

* a request whose handler set ``request["slow_note"]`` (``POST /mcp`` does,
  :func:`~.mcp_endpoint.slow_note`, claunch-lrt95.12) has that text appended
  to its line -- the JSON-RPC method, a ``tools/call``'s tool name (never its
  arguments) and the calling claunch session -- so a slow ``/mcp`` request can
  be attributed to a tool:

    slow request: POST /mcp 200 15.061s started=... shared=- mcp=tools/call:wait[long] session=s7458

Repeats: per route (aiohttp's canonical path, e.g. ``/api/sessions/{name}/meta``)
the first slow request in a :data:`SUMMARY_WINDOW` writes its line at once;
the rest of that window are only counted, and one summary line (count, max,
total, the slowest path) is written when the window ends; when the repeats
carry notes it adds ``by tool:`` with the :data:`SUMMARY_TOOLS` slowest tools'
counts and maxima. A route that is slow
on every poll therefore costs at most two lines a minute.

Not measured, by construction:

* a WebSocket or a streamed response (SSE, a proxied stream) -- its "duration"
  is how long the connection stayed open (:func:`_is_stream`);
* the long-poll routes in :data:`LONG_POLL_ROUTES`, which wait on purpose;
* the shared-reads builder's prebuilds: it calls the handler directly with a
  ``_PrebuildRequest`` and never passes through the middleware.

The threshold is read from the config when the app is built and is changed in
place by ``PUT /api/slow-request-setting``, so a saved value applies to the
running daemon at once.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, Optional

from aiohttp import web

from . import executor_meter
from .shared_reads import PROVENANCE_HEADER

LOG = logging.getLogger("claunch.daemon.slow_requests")

#: ``daemon.slow_request_log_s`` when the config does not set it.
DEFAULT_THRESHOLD = 1.0

#: Seconds over which repeats of one route are folded into one summary line.
SUMMARY_WINDOW = 60.0

#: Routes whose handler waits on purpose until something happens or a timeout
#: passes; their duration is the wait the client asked for, not a cost. Kept
#: short on purpose: every route listed here can be slow without a line.
LONG_POLL_ROUTES = frozenset({
    "/api/window/acquire",       # queues for the test window, wait= seconds
    "/api/window/await",         # waits for a window verdict
    "/api/sessions/{name}/wait",  # waits for a session state (MCP wait)
    "/pool/lease",               # a pool worker's lease long-poll
})

#: Tools (note ``mcp=`` entries) a window summary lists, slowest first.
SUMMARY_TOOLS = 3

#: Distinct tools one window keeps counts for; a further one is folded into ``other``.
MAX_TOOLS = 64

#: Routes with open summary windows kept at most; the oldest is flushed first.
MAX_ROUTES = 256


def query_keys(request: web.BaseRequest) -> str:
    """The query's key names, sorted and de-duplicated; never a value."""
    try:
        keys = sorted(set(request.query.keys()))
    except Exception:  # noqa: BLE001 -- a malformed query must not fail the request
        return "?"
    return ",".join(keys)


def route_key(request: web.BaseRequest) -> str:
    """The route a request matched (its canonical path), else its own path."""
    try:
        resource = request.match_info.route.resource
    except AttributeError:
        resource = None
    canonical = getattr(resource, "canonical", None) if resource is not None else None
    return canonical or request.path


def _is_stream(response) -> bool:
    """A WebSocket or a streamed body: its duration is the connection's life."""
    if isinstance(response, web.WebSocketResponse):
        return True
    return isinstance(response, web.StreamResponse) and not isinstance(response, web.Response)


def _clock_text(wall: float) -> str:
    lt = time.localtime(wall)
    return "%s.%03d" % (time.strftime("%H:%M:%S", lt), int((wall % 1) * 1000))


@dataclass
class _Window:
    started: float  # monotonic
    count: int = 0
    max_s: float = 0.0
    total_s: float = 0.0
    max_path: str = ""
    scheduled: bool = False
    #: tool key -> [count, max seconds], from the notes of the window's requests
    tools: Dict[str, list] = field(default_factory=dict)


class SlowRequests:
    """The threshold, the per-route summary windows, and the line format."""

    def __init__(self, threshold: float = DEFAULT_THRESHOLD, *,
                 window: float = SUMMARY_WINDOW,
                 clock: Callable[[], float] = time.monotonic,
                 log: logging.Logger = LOG) -> None:
        self.threshold = float(threshold)
        self.window = float(window)
        self._clock = clock
        self._log = log
        self._windows: Dict[str, _Window] = {}

    @property
    def enabled(self) -> bool:
        return self.threshold > 0

    # -- the decision -----------------------------------------------------
    def observe(self, *, method: str, route: str, path: str, query: str, status: int,
                started_wall: float, seconds: float,
                work: Optional[executor_meter.RequestWork], metered: bool,
                shared: str, note: str = "") -> None:
        """Write the line for one finished request if it was slow."""
        if not self.enabled or seconds < self.threshold:
            return
        key = f"{method} {route}"
        now = self._clock()
        win = self._windows.get(key)
        if win is not None and now - win.started < self.window:
            win.count += 1
            win.total_s += seconds
            if seconds > win.max_s:
                win.max_s, win.max_path = seconds, path
            self._count_tool(win, note, seconds)
            if not win.scheduled:
                win.scheduled = self._schedule(key, win.started + self.window - now)
            return
        if win is not None:
            self.flush(key)
        if len(self._windows) >= MAX_ROUTES:
            self.flush(next(iter(self._windows)))
        self._windows[key] = _Window(started=now)
        self._log.warning("%s", self.line(
            method=method, path=path, query=query, status=status,
            started_wall=started_wall, seconds=seconds, work=work, metered=metered,
            shared=shared, note=note))

    def line(self, *, method: str, path: str, query: str, status: int, started_wall: float,
             seconds: float, work: Optional[executor_meter.RequestWork], metered: bool,
             shared: str, note: str = "") -> str:
        target = f"{path}?{query}" if query else path
        if metered:
            run_s, queue_s, jobs = work.totals() if work is not None else (0.0, 0.0, 0)
            pooled = run_s + queue_s
            thread = "worker" if pooled * 2 >= seconds else "loop"
            split = "worker=%.3fs/%d queue=%.3fs rest=%.3fs" % (
                run_s, jobs, queue_s, max(0.0, seconds - pooled))
        else:
            thread, split = "unknown", "worker=unmetered"
        text = "slow request: %s %s %d %.3fs started=%s thread=%s %s shared=%s" % (
            method, target, status, seconds, _clock_text(started_wall), thread, split,
            shared or "-")
        return f"{text} {note}" if note else text

    # -- per-tool counts of a window (claunch-lrt95.12) --------------------
    @staticmethod
    def _tool_key(note: str) -> str:
        """The ``mcp=`` entry of a note without its session: the window's per-tool key."""
        return next((w for w in note.split() if w.startswith("mcp=")), "")[4:]

    def _count_tool(self, win: _Window, note: str, seconds: float) -> None:
        tool = self._tool_key(note)
        if not tool:
            return
        if tool not in win.tools and len(win.tools) >= MAX_TOOLS:
            tool = "other"
        entry = win.tools.setdefault(tool, [0, 0.0])
        entry[0] += 1
        entry[1] = max(entry[1], seconds)

    @staticmethod
    def _by_tool(win: _Window) -> str:
        if not win.tools:
            return ""
        top = sorted(win.tools.items(), key=lambda kv: kv[1][1], reverse=True)[:SUMMARY_TOOLS]
        return " by tool: " + ", ".join("%s x%d max %.3fs" % (name, n, m) for name, (n, m) in top)

    # -- summaries --------------------------------------------------------
    def _schedule(self, key: str, delay: float) -> bool:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False  # flushed by the next slow request of this route instead
        loop.call_later(max(0.0, delay), self.flush, key)
        return True

    def flush(self, key: str) -> None:
        """End ``key``'s window, writing its summary when it counted repeats."""
        win = self._windows.pop(key, None)
        if win is None or win.count == 0:
            return
        self._log.warning(
            "slow requests: %s %d more in %.0fs after the line above, max %.3fs (%s), "
            "total %.3fs%s", key, win.count, self.window, win.max_s, win.max_path, win.total_s,
            self._by_tool(win))

    def flush_all(self) -> None:
        for key in list(self._windows):
            self.flush(key)


def build_middleware():
    """The outermost middleware: time each request and hand it to ``app['slow_requests']``."""

    @web.middleware
    async def slow_request_middleware(request: web.Request, handler):
        slow: Optional[SlowRequests] = request.app.get("slow_requests")
        if slow is None or not slow.enabled:
            return await handler(request)
        started_wall = time.time()
        t0 = time.perf_counter()
        work = executor_meter.RequestWork()
        token = executor_meter.REQUEST_WORK.set(work)
        status = 500
        response = None
        try:
            response = await handler(request)
            status = getattr(response, "status", 0)
            return response
        except web.HTTPException as exc:
            status = exc.status
            raise
        finally:
            executor_meter.REQUEST_WORK.reset(token)
            seconds = time.perf_counter() - t0
            try:
                route = route_key(request)
                if (seconds >= slow.threshold and not _is_stream(response)
                        and route not in LONG_POLL_ROUTES):
                    shared = ""
                    if response is not None:
                        shared = response.headers.get(PROVENANCE_HEADER, "")
                    slow.observe(
                        method=request.method, route=route, path=request.path,
                        query=query_keys(request), status=status,
                        started_wall=started_wall, seconds=seconds, work=work,
                        metered=bool(executor_meter.meters()), shared=shared,
                        note=str(request.get("slow_note") or ""))
            except Exception:  # noqa: BLE001 -- diagnosis must not fail a request
                LOG.debug("could not log a slow request", exc_info=True)

    return slow_request_middleware
