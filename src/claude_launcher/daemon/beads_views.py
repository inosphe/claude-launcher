"""Read models computed off the request path (claunch-z0lu6).

``/api/beads/connection`` did every board's work inside the request: the
listing, then one ``bd`` round trip per board (:func:`_beads_fill_row`).
Measured on the live daemon with five boards: **20.9 s and 10.8 s**, against
the dashboard's 30 s ``API_TIMEOUT_MS``. The tab drew ``AbortError`` — the
browser had given up while the daemon was still forking ``bd``.

A :class:`CachedView` turns that into a value and a time:

* a reader is answered **at once**, from the last value, however old;
* the computation runs in its own task, so no request waits for it;
* **one** computation runs at a time — a reader arriving while one is going
  joins the answer it will produce instead of starting a second;
* :meth:`CachedView.invalidate` is what a write calls, so a change the
  operator just made is not drawn back as the old value;
* the answer carries ``computed_at``, ``age``, ``computing`` and ``stale``, so
  the screen can say "calculating" and ask again rather than pretend.

**What is NOT here:** the cell is one value, so a route may only read it.
Mutating a cached row would leak one route's fields into the other's answer;
the callers copy the rows they hand out.

**What invalidates** is the caller's decision, and only the writes whose
effect the view shows. A rule nobody calls is a cache that never drops; a
rule called by everything is a computation per keystroke.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, Optional

log = logging.getLogger(__name__)

#: Seconds a computed value is served before the next read starts another
#: computation. Under the tab's poll, so an open screen sees a value at most
#: this much older than a fresh one -- and a write never waits for it, because
#: :meth:`CachedView.invalidate` drops it outright.
FRESH_FOR = 5.0


def _utc_now() -> str:
    """The moment, in the shape the screen formats (ISO 8601, UTC)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class CachedView:
    """One computed value plus the bookkeeping a reader needs to judge it.

    ``compute`` is an async callable with no arguments (the view is built per
    app, so the app's collaborators are carried by a closure). Whatever it
    returns is the value; an exception is recorded as ``error`` and leaves the
    previous value in place — a recompute that broke must not blank a screen
    that was showing something true a second ago.
    """

    def __init__(
        self,
        name: str,
        compute: Callable[[], Awaitable[Any]],
        *,
        clock: Callable[[], float] = time.monotonic,
        fresh_for: float = FRESH_FOR,
    ) -> None:
        self.name = name
        self._compute = compute
        self._clock = clock
        self.fresh_for = fresh_for
        self._value: Any = None
        self._computed_at = ""
        self._done_at: Optional[float] = None
        #: The generation the stored value was computed under. A write bumps
        #: the generation, so a value that arrives after it is already known
        #: to be old and the next read computes again -- that is what makes
        #: "invalidate while a computation is running" correct rather than a
        #: lost update.
        self._value_generation = -1
        self._generation = 0
        self._task: Optional[asyncio.Task] = None
        self._error = ""
        self._error_at = ""

    # -- state ------------------------------------------------------------ #
    @property
    def task(self) -> Optional[asyncio.Task]:
        """The computation in flight, if any (tests wait on this)."""
        return self._task

    @property
    def computing(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def stale(self) -> bool:
        """Whether the value on hand is no longer one this view would serve
        as current: there is none, a write dropped it, or it aged out."""
        if self._value is None or self._done_at is None:
            return True
        if self._value_generation != self._generation:
            return True
        return (self._clock() - self._done_at) > self.fresh_for

    def snapshot(self) -> dict:
        """What a reader is told, without starting anything.

        Split from :meth:`ensure` so a route reads as two sentences -- "start
        a computation if one is owed, then answer with what is here" -- and a
        test can ask either question alone.
        """
        age = None if self._done_at is None else round(self._clock() - self._done_at, 1)
        return {
            "value": self._value,
            "computed_at": self._computed_at,
            "age": age,
            "computing": self.computing,
            "stale": self.stale,
            "error": self._error,
            "error_at": self._error_at,
        }

    # -- lifecycle -------------------------------------------------------- #
    def ensure(self) -> None:
        """Start a computation if the value is stale and none is running.

        Called from a route, so there is a running loop. Never awaited: the
        reader is answered from :meth:`snapshot` in the same breath, which is
        the whole point — the first answer after a start is ``computing``.
        """
        if self.computing or not self.stale:
            return
        self._task = asyncio.ensure_future(self._run())

    def invalidate(self) -> None:
        """Drop the value: a write changed what this view shows.

        The value is CLEARED rather than merely marked old. The issue says so
        in as many words — "낡은 값을 쓰기 직후에 보여 주지 않는다" — and the
        difference is visible: a write followed by a read must answer "no rows
        yet, computing", not the rows from before the write under a "refreshing"
        label. A screen that kept them would show the operator their own save
        as if it had not taken.
        """
        self._generation += 1
        self._value = None
        self._computed_at = ""
        self._done_at = None
        self._error = ""
        self._error_at = ""

    def refresh(self) -> None:
        """``invalidate`` and start the recomputation now.

        The issue asks for both after a write: the next read must not show the
        old value, and it must not have to wait for a full ``fresh_for`` for
        the new one to appear.
        """
        self.invalidate()
        self.ensure()

    async def settle(self) -> None:
        """Wait for the computation in flight, if there is one.

        For tests and for the run's own verification. A route must NOT call
        this: waiting here is the behaviour this module exists to remove.
        """
        task = self._task
        if task is not None and not task.done():
            await asyncio.wait([task])

    def cancel(self) -> None:
        """Stop a computation in flight — the app is going away."""
        if self.computing:
            assert self._task is not None
            self._task.cancel()

    async def _run(self) -> None:
        generation = self._generation
        try:
            value = await self._compute()
        except asyncio.CancelledError:
            raise
        except Exception as exc:      # noqa: BLE001 -- a read model must not die
            # The previous value stays: it was true a moment ago, and a screen
            # that blanks on a transient failure is worse than a stale one that
            # says it is stale. ``error`` rides the answer either way.
            log.warning("%s: recompute failed: %s", self.name, exc)
            self._error = str(exc)
            self._error_at = _utc_now()
            return
        self._value = value
        self._value_generation = generation
        self._computed_at = _utc_now()
        self._done_at = self._clock()
        self._error = ""
        self._error_at = ""


def views(app) -> Dict[str, CachedView]:
    """This app's views, built on first ask.

    A daemon that never opens Settings ▸ Beads pays nothing; ``build_app``'s
    argument list does not grow a parameter every surface threads.
    """
    built = app.get("beads_views")
    if built is None:
        built = {}
        app["beads_views"] = built
    return built


async def cancelled(app) -> None:
    """Stop every computation — registered as ``on_cleanup``.

    A pending task outliving its loop is a "Task was destroyed but it is
    pending" warning and, worse, a ``bd`` child nobody waits for.

    ``async`` because aiohttp awaits every ``on_cleanup`` receiver
    unconditionally: a plain function returns ``None`` and the signal send
    fails with ``'NoneType' object can't be awaited`` (measured — every test
    in this file failed on that, not on the cache).
    """
    for view in (app.get("beads_views") or {}).values():
        view.cancel()
