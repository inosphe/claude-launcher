"""Continue a session the provider answered with 529 Overloaded (claunch-qot08).

A harness that gets ``API Error: 529`` from a third-party provider (the
OpenDesign gateway among them) stops at its prompt after its own retries and
waits for a person to type something. The fault scanner already reads that
screen as kind ``overloaded`` (:mod:`session_fault`); this clock acts on it:
it types ``<N>th continue (<reason>)`` into the idle session so the harness
tries the request again, and spaces those messages with an exponential
backoff so a provider that stays degraded is not hammered.

Who gets a message, measured on the live object every pass:

* ``overload_continue`` is on in the daemon config;
* not exited, not held, not being ended;
* idle -- a busy screen is a session already working;
* its fault reading is of kind ``overloaded`` and not cleared. The kind's
  window (300 s) ends long before the later messages are due, and a stopped
  harness repaints nothing, so the scanner never re-reads the screen; the
  reading stays ``overloaded`` with ``active`` false. It is cleared only when a
  changed screen no longer shows the 529 line -- the session moved on.

The n-th message waits ``initial * factor ** (n - 1)`` seconds, capped at
``overload_continue_cap``. Counting starts when the session is first seen
under the fault and ends when no overloaded reading has been seen for
``overload_continue_reset`` seconds (default :data:`RESET_QUIET`): the session
got a response, so the next 529 is a new episode and starts at the 1st
message. The counter and the next due time are
kept in :data:`RECORD` in the session directory, so a restart neither starts
the count over nor sends at once -- but the scanner's own record lives in
memory, so after a restart a session is picked up again only when its screen
next changes and shows the 529 line.

``overload_continue_max`` messages (0 = no limit) are sent for one run; after
that the clock leaves the session for a person.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import Callable, Dict, List, Optional

from .. import store
from . import paths
from .session import STATUS_IDLE

log = logging.getLogger(__name__)

#: Seconds between passes. Backoff steps are 30 s or more.
INTERVAL = 15.0

#: The fault kind this clock acts on.
KIND = "overloaded"

#: File in the session directory holding the counter across restarts.
RECORD = "overload-continue.json"

#: Default of ``overload_continue_reset``: seconds without an overloaded
#: reading after which the count starts over.
RESET_QUIET = 60.0

DEFAULTS = {
    "overload_continue": True,
    "overload_continue_initial": 30.0,
    "overload_continue_factor": 2.0,
    "overload_continue_cap": 1800.0,
    "overload_continue_max": 20,
    "overload_continue_reset": RESET_QUIET,
}


def _number(cfg: dict, key: str, floor: float) -> float:
    try:
        value = float(cfg.get(key, DEFAULTS[key]))
    except (TypeError, ValueError):
        return float(DEFAULTS[key])
    if value != value or value < floor:
        return float(DEFAULTS[key]) if value != value else floor
    return value


def enabled(cfg: Optional[dict] = None) -> bool:
    cfg = store.daemon_config() if cfg is None else cfg
    return bool(cfg.get("overload_continue", DEFAULTS["overload_continue"]))


def ordinal(n: int) -> str:
    """``1st``, ``2nd``, ``3rd``, ``4th`` ... ``11th``, ``21st``."""
    if 10 <= n % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def delay_before(n: int, cfg: Optional[dict] = None) -> float:
    """Seconds to wait before the ``n``-th message (n >= 1), backoff capped."""
    cfg = store.daemon_config() if cfg is None else cfg
    initial = _number(cfg, "overload_continue_initial", 1.0)
    factor = _number(cfg, "overload_continue_factor", 1.0)
    cap = max(initial, _number(cfg, "overload_continue_cap", 1.0))
    return min(initial * factor ** max(0, n - 1), cap)


def message(n: int, reading: Optional[dict] = None) -> str:
    """The text typed for the ``n``-th continue: ``3rd continue (reason)``."""
    code = str((reading or {}).get("code") or "529")
    return f"{ordinal(n)} continue (API Error {code}: provider overloaded, retrying)"


def read_record(name: str) -> Optional[dict]:
    try:
        data = json.loads((paths.session_dir(name) / RECORD).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_record(name: str, state: dict) -> None:
    try:
        target = paths.session_dir(name) / RECORD
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(state), encoding="utf-8")
    except OSError:
        log.warning("overload continue: could not record %r", name, exc_info=True)


def clear_record(name: str) -> None:
    with contextlib.suppress(OSError):
        (paths.session_dir(name) / RECORD).unlink()


def _reading(session) -> Optional[dict]:
    try:
        record = session.fault()
    except Exception:  # noqa: BLE001 -- a broken reading continues nothing
        return None
    if not record or record.get("kind") != KIND:
        return None
    if record.get("cleared"):
        return None
    return record


def _candidate(session) -> bool:
    if getattr(session, "exited", False) or getattr(session, "kill_requested", False):
        return False
    if getattr(session, "held_at", None):
        return False
    try:
        return session.status() == STATUS_IDLE
    except Exception:  # noqa: BLE001
        return False


def sweep(
    manager,
    states: Dict[str, dict],
    cfg: Optional[dict] = None,
    *,
    now: Optional[float] = None,
) -> List[str]:
    """Type the due continue message into every faulted idle session.

    ``states`` maps a session to ``{"count", "due", "seen"}``: messages sent
    in this run, when the next is due, and when an overloaded reading was
    last seen. It is filled from :data:`RECORD` the first time a session is
    met. Returns the names that were sent a message.
    """
    cfg = store.daemon_config() if cfg is None else cfg
    now = time.time() if now is None else now
    limit = int(_number(cfg, "overload_continue_max", 0))
    reset = _number(cfg, "overload_continue_reset", 0.0)
    sent: List[str] = []
    for session in list(manager.list()):
        name = session.sdef.name
        try:
            state = states.get(name)
            if state is None:
                state = read_record(name)
                if state is not None:
                    states[name] = state
            reading = _reading(session)
            if reading is None:
                if state is not None and now - float(state.get("seen", now)) > reset:
                    del states[name]
                    clear_record(name)
                continue
            if not _candidate(session):
                if state is not None:
                    state["seen"] = now
                continue
            if state is None or float(state.get("seen", 0.0)) + reset < now:
                state = {"count": 0, "due": now + delay_before(1, cfg), "seen": now}
                states[name] = state
                write_record(name, state)
                continue
            state["seen"] = now
            if now < float(state["due"]):
                continue
            count = int(state["count"]) + 1
            if limit and count > limit:
                continue
            if not session.queue_delivery(message(count, reading)):
                continue
            state["count"] = count
            state["due"] = now + delay_before(count + 1, cfg)
            write_record(name, state)
            sent.append(name)
            log.info("overload continue: %s #%d, next in %.0fs", name, count,
                     state["due"] - now)
        except Exception:  # noqa: BLE001 -- one session must not stop the pass
            log.exception("overload continue for %r failed", name)
    return sent


TIMER_SOURCE = "fault"
TIMER_KIND = "continue"


def timer(session, cfg: Optional[dict] = None, now: Optional[float] = None) -> Optional[dict]:
    """The timer-line chip for ``session``'s next continue message, or None.

    Shown while the session reads an overloaded fault that is not cleared and
    the clock holds a counter for it (:data:`RECORD`): the label carries the
    number of messages sent so far, the countdown runs to the next one.
    """
    from . import session_timers

    cfg = store.daemon_config() if cfg is None else cfg
    if not enabled(cfg):
        return None
    if _reading(session) is None:
        return None
    name = session.sdef.name
    state = read_record(name)
    if not state:
        return None
    try:
        count = int(state.get("count", 0))
        due = float(state["due"])
    except (KeyError, TypeError, ValueError):
        return None
    limit = int(_number(cfg, "overload_continue_max", 0))
    sent = f"{count}/{limit}" if limit else str(count)
    since = due - delay_before(count + 1, cfg)
    return session_timers.timer(
        TIMER_SOURCE, TIMER_KIND, f"overload-continue-{count}",
        f"529 retry {sent} sent", due, since=since,
        detail=(
            f"provider overloaded (529): {ordinal(count + 1)} continue is typed "
            f"when this runs out; {count} sent so far, the count starts over "
            f"after {_number(cfg, 'overload_continue_reset', 0.0):g}s without a 529"
        ),
    )


class OverloadContinueClock:
    """Runs :func:`sweep` every :data:`INTERVAL` seconds while enabled."""

    def __init__(
        self,
        manager,
        *,
        interval: float = INTERVAL,
        config: Callable[[], dict] = store.daemon_config,
    ) -> None:
        self.manager = manager
        self.interval = interval
        self.config = config
        self.states: Dict[str, dict] = {}
        self._task: Optional[asyncio.Task] = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.ensure_future(self._run())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def pass_once(self) -> List[str]:
        cfg = self.config()
        if not enabled(cfg):
            return []
        return sweep(self.manager, self.states, cfg)

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            try:
                self.pass_once()
            except Exception:  # noqa: BLE001 -- the clock outlives a bad pass
                log.exception("overload continue pass failed")
