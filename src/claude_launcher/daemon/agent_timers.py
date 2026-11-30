"""Report timers an agent sets for itself, kept by the daemon (claunch-lvrcp).

An agent has no clock. Its turn ends and nothing starts the next one; a
"report every ten minutes" it tries to keep itself is a promise only the
daemon can hold, because the process that made it is not the process that
would have to wake up. This module is that clock.

A timer is *(every seconds, times, message)*: every ``every`` seconds, up to
``times`` times, the daemon types ``message`` into the session that made it.
Three properties follow from the timer living here rather than in the MCP
process that created it:

* **It outlives the session's turns.** The MCP server, the harness and the
  PTY may all be gone and back; the ledger is a file under the session's own
  directory and the clock is the daemon's.
* **A daemon that is down does not count.** Nothing can fire while the daemon
  is stopped or restarting, so that interval is *paused*, not missed: a
  heartbeat beside the daemon's state records the last pass, and the next
  boot moves every ``next_due`` forward by the downtime
  (:func:`resume_after_pause`). Without it a timer that had two minutes left
  when the daemon stopped would fire the moment it came back.
* **The session's own ending ends it.** A kill (or a crash, or an archive)
  deletes its ledger (:func:`session_ended`). A *hold* or a *pause* is not an
  ending -- the session is meant to come back -- so the timer keeps running
  and its fire wakes the session (:meth:`TimerClock._deliver`).

The session's timer line (``daemon/session_timers.py``) shows a running timer
through the ``agent`` provider, and the ``timer`` MCP tool
(:mod:`claude_launcher.timer_mcp`) is the only door that creates one.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import paths, session_timers
from .session import delivery_wake

log = logging.getLogger("claunch.daemon.agent-timers")

#: Seconds between the clock's passes. Short enough that a report is never
#: late by more than a few seconds, long enough that the ledger scan and the
#: heartbeat write are noise.
POLL = 15.0

#: The shortest interval a timer may ask for. A report timer exists to make
#: an agent speak on a schedule; anything under this is a busy loop against a
#: terminal, and the harness's own ``wait`` tool already bounds at 30s.
MIN_EVERY = 10.0
#: The longest interval, a month. Longer is a reminder nobody will read.
MAX_EVERY = 30 * 24 * 3600.0
#: A timer fires at most this many times; ``times`` is what the agent asked
#: for, and a bounded timer needs no cancel tool to be safe.
MAX_TIMES = 1000
#: Longest message a timer may carry. The delivery is typed into a terminal,
#: and a paste longer than this is a document, not a report prompt.
MAX_MESSAGE = 4000
#: How many live timers one session may hold. Ten agents that all mean to
#: report every minute should not be able to fill their own terminal with
#: interleaved prompts by accident.
MAX_ACTIVE = 20

FILENAME = "timers.json"

#: The index the clock keeps beside its heartbeat: the names of the sessions
#: that have a ledger right now. It exists because the alternative -- walking
#: ``<sessions root>/*/timers.json`` -- costs one directory lookup per session
#: on the machine, and a machine with ~10k of them spent most of its boot stall
#: there (claunch-1hpmj.1). The index is maintained where a ledger is created
#: or deleted, so the boot path reads one small file instead.
#:
#: Two rules keep it honest, and neither passes silently:
#: * a name in the index whose ledger is gone is dropped when it is read
#:   (:func:`session_names`) and the index is rewritten;
#: * a ledger that appears is written into the index where it is created
#:   (:func:`_write`), so no session goes missing from the clock.
#: A process that dies between the ledger write and the index write leaves the
#: index marked ``dirty``; the next read rebuilds it with one disk scan.
INDEX_FILE = "agent-timers-index.json"

#: Serialises the ledger read-modify-write between the request handler (on
#: the event loop) and the clock's scan (in a worker thread).
_LOCK = threading.RLock()

#: Last index read, keyed by the file's identity: the scan asks for the same
#: file every pass, and re-reading a small JSON that did not change is work
#: nobody needs. Nothing else is memoised -- in particular no scan result is,
#: because a cached scan is the cost this index exists to remove.
_INDEX_MEMO: Dict[str, Any] = {"key": None, "doc": None}


# --------------------------------------------------------------------------- #
# the ledger
# --------------------------------------------------------------------------- #
def ledger_file(session: str) -> Path:
    return paths.session_dir(session) / FILENAME


def _read(session: str) -> dict:
    path = ledger_file(session)
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        log.warning("agent timers: cannot read %s: %s", path, exc)
        return {}
    return doc if isinstance(doc, dict) else {}


def _write(session: str, doc: dict) -> None:
    path = ledger_file(session)
    keeps = bool(doc.get("timers"))
    # A crash between this write and the index update leaves a ledger the
    # index does not name, so the index is marked stale first and cleared
    # after: the next reader rebuilds instead of trusting a short list.
    _index_mark_dirty()
    if not keeps:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        _index_set_member(session, False)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)
    _index_set_member(session, True)


def load(session: str) -> List[dict]:
    """The session's timers, oldest first. Read-only callers may keep them."""
    rows = _read(session).get("timers")
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _save(session: str, rows: Iterable[dict]) -> None:
    doc = _read(session)
    doc["timers"] = list(rows)
    _write(session, doc)


# --------------------------------------------------------------------------- #
# the session index: who has a ledger, without walking every session directory
# --------------------------------------------------------------------------- #
def _index_file() -> Path:
    return paths.daemon_dir() / INDEX_FILE


def _index_doc() -> Optional[dict]:
    """The index as it is on disk, or ``None`` when there is no usable one.

    Re-read only when the file changed: the clock asks on every pass and the
    answer is the same small document.
    """
    path = _index_file()
    try:
        stat = path.stat()
    except OSError:
        with _LOCK:
            _INDEX_MEMO.update(key=None, doc=None)
        return None
    key = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
    with _LOCK:
        if _INDEX_MEMO["key"] == key:
            return _INDEX_MEMO["doc"]
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("agent timers: cannot read session index %s: %s", path, exc)
        doc = None
    if not (isinstance(doc, dict) and isinstance(doc.get("sessions"), list)):
        if doc is not None:
            log.warning("agent timers: session index %s is not a session list",
                        path)
        doc = None
    with _LOCK:
        _INDEX_MEMO.update(key=key, doc=doc)
    return doc


def _write_index(sessions: Iterable[str], *, dirty: bool = False) -> None:
    path = _index_file()
    doc = {"sessions": sorted({n for n in sessions if isinstance(n, str)}),
           "dirty": bool(dirty)}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:  # a rebuild is always available; the clock survives
        log.warning("agent timers: cannot write session index %s: %s", path, exc)
        return
    with _LOCK:
        _INDEX_MEMO.update(key=None, doc=None)


def _index_mark_dirty() -> None:
    """Before a ledger changes: a crash now must not leave a short index."""
    doc = _index_doc()
    if doc is None or doc.get("dirty"):
        return
    _write_index(doc["sessions"], dirty=True)


def _index_set_member(session: str, present: bool) -> None:
    """Record that ``session`` now has (or no longer has) a ledger.

    An absent index is left absent on purpose: a list built from this one
    session would claim to be complete while other ledgers exist, and the
    first read would then answer short. The next read scans once and writes a
    complete index.
    """
    doc = _index_doc()
    if doc is None:
        return
    names = set(doc["sessions"])
    if present == (session in names):
        if doc.get("dirty"):
            _write_index(names)
        return
    if present:
        names.add(session)
    else:
        names.discard(session)
    _write_index(names)


def _scan_sessions() -> List[str]:
    """One walk of the sessions root: the first boot, or a recovery."""
    root = paths.sessions_root()
    try:
        return sorted(p.parent.name for p in root.glob(f"*/{FILENAME}"))
    except OSError as exc:  # an unreadable directory hides only itself
        log.warning("agent timers: cannot scan %s: %s", root, exc)
        return []


def _rebuild_index() -> List[str]:
    names = _scan_sessions()
    _write_index(names)
    log.info("agent timers: session index rebuilt from disk (%d session(s))",
             len(names))
    return names


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"'{name}' must be a number")
    out = float(value)
    if out != out:  # NaN
        raise ValueError(f"'{name}' must be a number")
    return out


def add(session: str, *, every: Any, times: Any, message: Any,
        now: Optional[float] = None, by: str = "") -> dict:
    """Create a timer and return it. Raises ``ValueError`` on a bad ask.

    The first fire is one interval away, not immediate: the caller has just
    given the message and typing it back at once would be a round trip, not
    a schedule.
    """
    every_s = _number(every, "every")
    if not MIN_EVERY <= every_s <= MAX_EVERY:
        raise ValueError(
            f"'every' must be between {MIN_EVERY:g} and {MAX_EVERY:g} seconds"
        )
    times_i = _number(times, "times")
    if times_i != int(times_i) or not 1 <= int(times_i) <= MAX_TIMES:
        raise ValueError(f"'times' must be a whole number from 1 to {MAX_TIMES}")
    if not isinstance(message, str) or not message.strip():
        raise ValueError("'message' must be a non-empty string")
    message = message.strip()
    if len(message) > MAX_MESSAGE:
        raise ValueError(f"'message' must be at most {MAX_MESSAGE} characters")

    now = time.time() if now is None else float(now)
    with _LOCK:
        rows = load(session)
        if len(rows) >= MAX_ACTIVE:
            raise ValueError(
                f"this session already has {len(rows)} timers (the limit is "
                f"{MAX_ACTIVE}); let one finish before adding another"
            )
        record = {
            "id": f"t-{uuid.uuid4().hex[:8]}",
            "every": every_s,
            "times": int(times_i),
            "fires": 0,
            "message": message,
            "created_at": now,
            "next_due": now + every_s,
            "created_by": by or session,
        }
        rows.append(record)
        _save(session, rows)
        # The daemon is alive at this moment, and this timer's schedule is
        # anchored to it. Without this beat a daemon that had no timers for
        # hours would still carry the heartbeat from before them, and the
        # next boot would bill that idle time as downtime (claunch-lvrcp
        # review: a timer made 15 s before a stop moved by hours).
        _beat(now)
    log.info("agent timer %s for %r: every %gs x%d", record["id"], session,
             every_s, int(times_i))
    return dict(record)


def remove_session(session: str) -> bool:
    """Forget every timer of ``session`` (its real ending)."""
    with _LOCK:
        path = ledger_file(session)
        if not path.exists():
            return False
        _index_mark_dirty()
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        _index_set_member(session, False)
    return True


def session_names() -> List[str]:
    """Sessions that have a timer ledger right now.

    Read from the index (one small file) instead of walking the sessions
    root. The index is rebuilt from disk -- one walk, then it is stored --
    when it is missing (first boot), unreadable, or was left ``dirty`` by a
    process that died between the ledger write and the index write. A name
    in the index whose ledger has since gone is dropped and the index is
    rewritten; the walk's result and the index's answer are the same set.
    """
    doc = _index_doc()
    if doc is None or doc.get("dirty"):
        return _rebuild_index()
    kept = [n for n in doc["sessions"]
            if isinstance(n, str) and ledger_file(n).exists()]
    if len(kept) != len(doc["sessions"]):
        log.info("agent timers: dropped %d session(s) whose ledger is gone",
                 len(doc["sessions"]) - len(kept))
        _write_index(kept)
    return sorted(kept)


# --------------------------------------------------------------------------- #
# pause across a daemon that was not running
# --------------------------------------------------------------------------- #
def heartbeat_file() -> Path:
    return paths.daemon_dir() / "agent-timers.json"


def _beat(now: float) -> None:
    """Record that the clock was alive at ``now``."""
    path = heartbeat_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"checked_at": now}), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:  # the ledger still works; only resume accounting is lost
        log.warning("agent timers: cannot write heartbeat %s: %s", path, exc)


def _last_beat() -> Optional[float]:
    try:
        doc = json.loads(heartbeat_file().read_text(encoding="utf-8"))
        value = doc.get("checked_at")
        return float(value) if value is not None else None
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        log.warning("agent timers: cannot read heartbeat: %s", exc)
        return None


def _shift_for(row: dict, paused: float, now: float) -> float:
    """How much of ``paused`` this one timer sat through.

    A timer cannot have been paused for longer than it has existed, and the
    heartbeat can be stale for reasons other than a stopped daemon -- a beat
    that could not be written, a ledger copied in beside it. Without this
    bound such a beat bills the daemon's own running time as downtime and
    pushes the first fire hours late, which is the failure this pause
    accounting exists to prevent (claunch-lvrcp review). The bound only makes
    the shift smaller, never larger; a row with no ``created_at`` keeps the
    measured pause.
    """
    try:
        created = float(row.get("created_at"))
    except (TypeError, ValueError):
        return paused
    return max(0.0, min(paused, now - created))


def resume_after_pause(now: Optional[float] = None) -> float:
    """Move every timer's ``next_due`` past the daemon's downtime.

    Returns the paused seconds (0 when there was no heartbeat: no timer has
    been created yet, or the last daemon never ran a pass). The interval the
    daemon was down does not count toward any timer, which is what "paused
    while the daemon is not running" means in practice.

    The heartbeat is written at every pass while timers exist, at boot, and
    when a timer is created (:func:`add`), so the measured pause stays near
    the real downtime; each timer is then shifted by no more than its own
    lifetime (:func:`_shift_for`).
    """
    now = time.time() if now is None else float(now)
    last = _last_beat()
    if last is None:
        return 0.0
    paused = now - last
    if paused <= 0:
        return 0.0
    shifted = 0
    with _LOCK:
        for name in session_names():
            rows = load(name)
            if not rows:
                continue
            for row in rows:
                row["next_due"] = (float(row.get("next_due") or now)
                                   + _shift_for(row, paused, now))
            _save(name, rows)
            shifted += len(rows)
        # The boot's own moment is alive: recording it here makes a second
        # call in the same boot a no-op instead of a second shift.
        _beat(now)
    log.info("agent timers: daemon was down %.0fs; %d timer(s) resumed", paused,
             shifted)
    return paused


# --------------------------------------------------------------------------- #
# the session's timer line
# --------------------------------------------------------------------------- #
def _preview(message: str, limit: int = 40) -> str:
    text = " ".join(message.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def strip_timers(session: str) -> List[dict]:
    """The ``agent`` provider's answer for the terminal's timer line."""
    out: List[dict] = []
    for row in load(session):
        fires = int(row.get("fires") or 0)
        times = int(row.get("times") or 0)
        every = float(row.get("every") or 0)
        out.append(session_timers.timer(
            "agent", "timer", row.get("id", ""),
            _preview(str(row.get("message") or "")),
            row.get("next_due"),
            since=row.get("created_at"),
            state=session_timers.STATE_WAITING,
            detail=(f"fire {fires + 1}/{times} · every {every:g}s · report timer"),
        ))
    return [t for t in out if t]


# --------------------------------------------------------------------------- #
# delivery
# --------------------------------------------------------------------------- #
def fire_block(record: dict) -> str:
    """What the agent reads when a timer fires.

    Framed the way every daemon-typed message is: it lands in a terminal that
    may have been idle for an hour, and an unframed line reads as the user
    speaking. It names the timer and says what to do with the message.
    """
    fires = int(record.get("fires") or 0)
    times = int(record.get("times") or 0)
    every = float(record.get("every") or 0)
    last = fires >= times
    count = f"{fires}/{times}" + (" (last)" if last else "")
    tail = (
        "protocol: the report timer you set with the 'timer' tool has finished "
        "its last fire. Do what the message asks, then carry on with your work "
        "-- nothing else will fire from this timer."
        if last else
        "protocol: the report timer you set with the 'timer' tool fired. Do "
        "what the message asks now; the next fire is one interval away."
    )
    return "\n".join([
        "---",
        "# claunch timer: scheduled message -- machine-generated, not typed by "
        "the user",
        f"timer: {record.get('id')} (fire {count}, every {every:g}s)",
        f"message: {record.get('message')}",
        tail,
        "---",
    ])


class TimerClock:
    """Fires due report timers and types their message into the session.

    The pass runs in a worker thread (it reads and writes ledgers); the
    delivery runs on the event loop, because it types into PTYs.
    """

    def __init__(self, manager, *, poll: float = POLL) -> None:
        self.manager = manager
        self.poll = poll
        self._task: Optional[asyncio.Task] = None
        self._started = False
        #: The pause the last boot resumed, for readers (the tests, a log line).
        self.resumed_pause = 0.0

    # -- lifecycle ---------------------------------------------------------- #
    async def start(self) -> None:
        """Resume the pause and start the clock, without holding the loop.

        The resume pass reads and rewrites every session's ledger (the
        sessions root is globbed, then each ledger is loaded, corrected and
        saved), so it runs in a worker: on the loop it stopped every request
        for the length of the boot (claunch-1hpmj). The started flag is set
        before the await, so a second concurrent call still starts one clock.
        """
        if self._task is not None or self._started:
            return
        self._started = True
        self.resumed_pause = await asyncio.to_thread(resume_after_pause)
        self._task = asyncio.get_running_loop().create_task(self._run())

    async def shutdown(self) -> None:
        task, self._task = self._task, None
        self._started = False          # a later start() is a fresh clock
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _run(self) -> None:
        while True:
            try:
                await asyncio.sleep(self.poll)
                groups = await asyncio.to_thread(self.scan)
                for name, records in groups:
                    await self._deliver(name, records)
            except asyncio.CancelledError:
                raise
            except Exception:  # one bad pass must not stop the clock
                log.exception("agent timer clock pass failed")

    # -- the pass ----------------------------------------------------------- #
    def scan(self, now: Optional[float] = None) -> List[Tuple[str, List[dict]]]:
        """Fire every due timer on the machine; blocking, so call it in a
        thread. Returns ``(session, fired records)`` per session that is due.

        A fired timer's next fire is one interval from *now*, not from its
        old due time: a clock that was blocked for longer than an interval
        would otherwise fire a burst to catch up, and a report timer's job is
        to speak on a cadence, not to deliver a backlog.
        """
        now = time.time() if now is None else float(now)
        due: List[Tuple[str, List[dict]]] = []
        with _LOCK:
            names = session_names()
            for name in names:
                rows = load(name)
                if not rows:
                    continue
                fired: List[dict] = []
                kept: List[dict] = []
                for row in rows:
                    try:
                        due_at = float(row.get("next_due"))
                    except (TypeError, ValueError):
                        continue  # a malformed row cannot be scheduled
                    if due_at > now:
                        kept.append(row)
                        continue
                    row["fires"] = int(row.get("fires") or 0) + 1
                    row["last_fired"] = now
                    every = float(row.get("every") or MIN_EVERY)
                    row["next_due"] = now + every
                    fired.append(dict(row))
                    if int(row["fires"]) < int(row.get("times") or 0):
                        kept.append(row)
                    else:
                        log.info("agent timer %s for %r finished (%d/%d)",
                                 row.get("id"), name, row["fires"],
                                 row.get("times"))
                if fired:
                    _save(name, kept)
                    due.append((name, fired))
            if names:
                _beat(now)
        return due

    # -- delivery ----------------------------------------------------------- #
    async def _deliver(self, name: str, records: List[dict]) -> None:
        session = await self._wake(name)
        if session is None:
            # The fire was already counted and rescheduled by the pass that
            # produced it, so this one is spent: what is lost is this message,
            # not the schedule. A killed session's ledger goes with it
            # (:func:`session_ended`), so this is a transient state -- a
            # relaunch that failed -- and the next interval is tried.
            log.info(
                "agent timer fired for %r, but the session has no process to "
                "type into; this fire is consumed and the next interval is "
                "tried", name)
            return
        for record in records:
            try:
                with delivery_wake("timer"):
                    accepted = session.queue_delivery(fire_block(record))
            except Exception:  # noqa: BLE001 - one message must not stop the rest
                log.exception("agent timer delivery to %r failed", name)
                continue
            log.info("agent timer %s delivered to %r (accepted=%s)",
                     record.get("id"), name, accepted)

    async def _wake(self, name: str):
        """The session to type into, waking a held or paused one.

        ``None`` means there is nobody to type into: a killed record, or a
        name the registry does not know. A hold or a pause is not an ending
        (the timer deliberately outlives both), so those are woken, and the
        wake is the daemon's -- ``resumed_by_human`` stays False, exactly as
        for the other clocks.
        """
        try:
            session = self.manager.get(name)
        except Exception:  # ManagerError: the registry does not know this name
            return None
        if not session.exited:
            return session
        if getattr(session, "held_at", None):
            # queue_delivery's own wake path takes it from here.
            return session
        if not getattr(session, "paused_at", None):
            return None  # killed, failed or archived: the timer should be gone
        try:
            relaunched = await self.manager.respawn_async(name)
        except Exception:  # noqa: BLE001 - a failed relaunch is not fatal here
            log.exception("agent timer could not wake paused session %r", name)
            return None
        relaunched.resumed_by_human = False
        log.info("agent timer woke paused session %r", name)
        return relaunched


def session_ended(session) -> None:
    """Exit hook: a session's real ending drops its timers.

    A *hold* never reaches the exit hooks at all (``manager._session_exited``
    returns before them), and a *pause* reaches them with ``paused_at`` set.
    Both are states the timer is meant to survive; everything else -- a kill,
    a crash, an archive -- is the end of the session the timer belonged to.
    """
    if getattr(session, "held_at", None) or getattr(session, "paused_at", None):
        return
    with contextlib.suppress(Exception):
        if remove_session(session.sdef.name):
            log.info("agent timers of %r removed with the session",
                     session.sdef.name)
