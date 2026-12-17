"""One ``bd serve`` child process per board, and the file that names its address.

A board read used to cost a ``bd`` process that opened the whole Dolt store
before it answered anything (measured: 4.45s–27.31s for one ``bd list`` on the
claunch board). ``bd serve`` holds the store open, so the same read over HTTP
is 65ms — but it also has no way to tell anyone where it listens: no pid file,
no lock file, no address file, and ``--addr 127.0.0.1:0`` takes an ephemeral
port that only the process that asked for it can learn (``cmd/bd/serve.go``).

So this module supplies what upstream does not:

**the manager** (:class:`ServeManager`)
    Starts ``bd serve`` as a child of this daemon, in its own process group,
    waits for ``/v0/beads/ready`` to answer 200, and stops it by killing the
    GROUP — ``bd serve`` starts a ``bd db-proxy-child`` of its own, and a
    SIGKILL of the parent leaves that child behind (claunch-qdceu).

**the address file** (``<board>/.beads/bd-serve.addr``)
    One JSON object, written only after the address in it has been dialled and
    answered. The record format, the write order and the reader's rules are
    the definition on ``claunch-dxo7j`` (``DESIGN — bd-serve.addr 정의``); this
    module implements it rather than restating it. The one rule worth naming
    here because it decides a whole branch: **every way of not knowing the
    address answers ``None``** — absent file, unparseable JSON, a missing key,
    a record for another board, a dial that fails. The caller falls back to the
    ``bd`` path, and only the log distinguishes "there is none" from "there is
    one and it is broken".

**the setting**
    ``beads.bd_serve.<board>`` is where the reader looks
    (:func:`claude_launcher.beads_db.bd_serve_url`), and this module's
    :meth:`ServeManager.enabled` is what the operator turns on from Settings.

Two things are deliberately absent. There is no ``ss -ltnp`` fallback: that
answers "who holds this port", not "is that process serving this board", and
the two questions differ exactly where the answer matters. And no dolt port is
written anywhere: ``bd serve`` re-picks its dolt endpoint while starting
(measured, ``port 44655 → 45983``), so a cached one names a dead socket.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import queue
import select
import selectors
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Optional

from .. import beads_db, cli_beads, store

log = logging.getLogger(__name__)

#: The record's name inside a board's ``.beads`` directory.
ADDR_FILE = "bd-serve.addr"

#: The lock the manager holds while it replaces the record. Two managers (a
#: daemon restart racing its predecessor, or two daemons on one board) take
#: this same lock, so they cannot both decide to start a serve.
LOCK_FILE = ADDR_FILE + ".lock"

#: Every key the record must carry. A record missing one is not an address.
REQUIRED_KEYS = ("url", "pid", "pgid", "board", "started_at", "bd_version")

#: The states a :class:`ServeState` can carry. This is a CONTRACT with the
#: settings card: ``beadsServeStateLine`` in ``app.js`` switches on these
#: strings, and a state it does not know falls through to "not served here" —
#: the row stops saying what is happening. So a new state is a card change
#: too, and ``tests/test_beads_bd_serve.py`` pins the set.
SERVE_STATES = ("stopped", "starting", "running", "stopping", "failed")

#: What a readiness dial found. ``slow`` is not a failure: the serve answered,
#: and every read on that board pays the latency — the distinction the gate
#: wording needs (claunch-v9bpb.3) and the one an operator needs to tell a
#: stuck serve from a busy machine.
HEALTH_READY = "ready"
HEALTH_SLOW = "slow"
HEALTH_NOT_ANSWERING = "not-answering"
HEALTH_UNKNOWN = "unknown"

HEALTH_STATES = (HEALTH_READY, HEALTH_SLOW, HEALTH_NOT_ANSWERING, HEALTH_UNKNOWN)

#: A readiness dial slower than this reports ``slow`` rather than ``ready``.
#: Measured on the claunch board 2026-11-21: an idle serve answers in 9.9 ms
#: and the hung one never answered at all; two seconds is far outside the
#: first and short enough that a page polling every few seconds sees it.
SLOW_MS = 2000.0

#: Readiness. ``/healthz`` is LIVENESS only — it answers from the process and
#: stays green while the database is unreachable — so it is never the probe.
READY_PATH = "/v0/beads/ready?limit=1"

#: How long a start may take from spawn to a dialled 200. ``bd serve`` opens
#: the board's store before it binds anything, and on a 1.4GB board that is
#: seconds, not milliseconds.
READY_TIMEOUT = 45.0

#: One dial's own limit. A serve that is starting up accepts nothing yet, so
#: this is short: the outer loop owns the waiting.
DIAL_TIMEOUT = 2.0

#: How long one line-wait may block before the loop looks at the process
#: again. Small enough that a child which died is noticed promptly, large
#: enough that a slow start is not a spin.
POLL = 0.05

#: How long SIGTERM gets before SIGKILL. ``bd`` shuts down gracefully on
#: SIGHUP/SIGINT/SIGTERM, and a graceful stop is what closes the store.
STOP_GRACE = 5.0

#: How long a STOPPED drain keeps reading a child that is still writing.
#: ``close`` is called by a manager that is stopping or has already found the
#: child dead, so a bounded tail is enough: the grace exists so the lines a
#: just-exited child left in the pipe are not lost, and it must end so a stop
#: of a LIVE chatty child still returns.
TAIL_GRACE = 0.5

#: The stderr log this daemon keeps per served board, inside the board's own
#: ``.beads`` directory. It sits beside the address record because both answer
#: a question about the SAME child, and an operator looking at one is looking
#: at the other.
LOG_FILE = "bd-serve.log"

#: How large a board's stderr log may grow before it is rotated. ``bd serve``
#: is chatty while opening a large store, and nothing here trims it: the log
#: is the only record of a child that hung rather than exited, so it is kept,
#: but bounded. One rotation keeps ``bd-serve.log.1``.
LOG_MAX_BYTES = 1024 * 1024

#: The least time between two automatic restarts of one board's serve. A serve
#: that comes back stuck is not made better by restarting it again every few
#: seconds, and each restart reopens the store; the Settings button stays
#: available for an operator who wants one sooner (claunch-5709m).
WEDGE_RESTART_MIN_INTERVAL = 300.0

#: How long the thread dump may take to reach the serve's log after SIGQUIT.
WEDGE_DUMP_WAIT = 2.0

#: A Go dump arrives in several writes. The dump is complete once the log has
#: not grown for this long after the first goroutine line appeared.
WEDGE_DUMP_QUIET = 0.3

#: A thread dump written beside the board, named by UTC time; the newest
#: :data:`WEDGE_DUMP_KEEP` are kept and one dump is cut at
#: :data:`WEDGE_DUMP_MAX_BYTES`.
WEDGE_DUMP_PREFIX = "bd-serve-wedge-"
WEDGE_DUMP_KEEP = 5
WEDGE_DUMP_MAX_BYTES = 256 * 1024

#: How long the ``/proc`` snapshot of a stuck serve may take before the
#: restart goes ahead with whatever was read (claunch-qc7oq). The snapshot is
#: the evidence a SIGQUIT that yields nothing still leaves behind, and it must
#: not hold up the recovery it precedes.
WEDGE_SNAPSHOT_BUDGET = 1.0

#: What the snapshot may contribute to the dump file. The dump as a whole is
#: still cut at :data:`WEDGE_DUMP_MAX_BYTES`.
WEDGE_SNAPSHOT_MAX_BYTES = 64 * 1024

#: What one stderr line may contribute before it is cut. A child that prints a
#: single enormous line must not turn into an enormous write.
LOG_LINE_MAX = 4096


class ServeError(Exception):
    """``bd serve`` could not be started, or the board cannot be served."""


# --------------------------------------------------------------------------- #
# the stderr log and the drain that fills it
# --------------------------------------------------------------------------- #
def log_path(beads_dir: Path) -> Path:
    """Where a board's serve stderr log lives: inside the board's ``.beads``.

    Beside the address record, because both answer a question about the same
    child and an operator looking at one is looking at the other.
    """
    return Path(beads_dir) / LOG_FILE


class ServeDrain:
    """Reads a serve's stderr for as long as the serve runs, into a file.

    **Why this exists.** :func:`_popen_serve` gives the child a ``stderr``
    PIPE so a refused start can be reported in upstream's own words, but a
    pipe holds about 64 KB and whoever writes it blocks once it is full.
    Nothing read it while the child ran, so a ``bd serve`` that printed enough
    to fill the pipe stopped inside ``write()``: a serve that is alive, holds
    the store open, and answers nothing. That is how a landing round lost its
    board reads for about 120 seconds while the process was still listed
    (measured 2026-11-21: a thread in ``anon_pipe_write``, CLOSE-WAIT 408).

    So the pipe is read CONTINUOUSLY, on a thread, for the child's whole life.
    Lines go to :func:`log_path` rather than to memory because the interesting
    case is a serve that did not exit, and a log file outlives this manager.

    ``close`` is idempotent and safe after the child died. The thread is a
    daemon, so a manager that is never closed does not hold the process open.
    """

    def __init__(self, stream, path: Path, *, max_bytes: int = LOG_MAX_BYTES):
        self._stream = stream
        self._path = Path(path)
        self._max_bytes = max_bytes
        self._thread: Optional[threading.Thread] = None
        self._stopped = threading.Event()
        #: When ``close`` was asked for. The pump reads it to bound how long a
        #: stopped drain keeps reading a child that is still writing.
        self._stopped_at = 0.0
        #: The process whose stderr this reads. Set by the manager that owns
        #: both; :meth:`ServeManager._exit_reason` finds the drain by it rather
        #: than by comparing stream identity (two children may share none).
        self.proc = None
        #: Why the reader stopped on an error ("" while it runs or after a
        #: clean stop). See :meth:`_died`.
        self.error = ""
        #: Lines held in memory, newest last, capped. A start that FAILS
        #: reports upstream's sentence from here after the pipe is gone
        #: (:meth:`ServeManager._exit_reason`).
        self.lines: list = []

    def start(self) -> "ServeDrain":
        if self._thread is not None:
            return self
        self._thread = threading.Thread(
            target=self._pump, name="bd-serve-err", daemon=True)
        self._thread.start()
        return self

    def _pump(self) -> None:
        stream = self._stream
        if stream is None:
            return
        try:
            fd = stream.fileno()
        except (OSError, ValueError, AttributeError):
            fd = -1
        if fd < 0 or os.name == "nt":  # pragma: no cover -- Windows: no select on pipes
            # No descriptor to select on (a test double), or Windows, where
            # ``select`` accepts only sockets. Reading the stream directly is
            # what this module did before; on Windows the pipe is drained by
            # ``communicate`` elsewhere, and a start there is short-lived.
            self._drain_text(stream)
            return
        written = 0
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(self._path, "a", encoding="utf-8", errors="replace")
        except OSError:
            handle = None
        # A selector, not ``select.select``: ``select()`` refuses any
        # descriptor numbered FD_SETSIZE (1024) or more with ValueError, and a
        # daemon holding a thousand sockets hands every new child a pipe above
        # that line. The loop then ended on its first turn, nothing read the
        # serve's stderr again, and every board's log stopped growing on the
        # same day -- including the goroutine dump SIGQUIT writes there
        # (claunch-qc7oq). ``DefaultSelector`` is epoll/kqueue/poll, with no
        # such limit.
        sel = None
        try:
            sel = selectors.DefaultSelector()
            sel.register(fd, selectors.EVENT_READ)
        except (OSError, ValueError) as exc:
            self._died(f"cannot watch the pipe (fd {fd}): {exc!r}")
            if sel is not None:
                with contextlib.suppress(Exception):
                    sel.close()
            if handle is not None:
                with contextlib.suppress(OSError, ValueError):
                    handle.close()
            return
        try:
            buf = b""
            while True:
                # A timed wait instead of a blocking read: it returns at least
                # every POLL seconds, so ``stop`` is a flag the loop reads and
                # no thread has to close a file another thread is blocked on
                # (closing an ``io`` object under a blocked read deadlocks).
                try:
                    ready = sel.select(POLL)
                except (OSError, ValueError) as exc:
                    self._died(f"waiting on the pipe (fd {fd}) failed: {exc!r}")
                    break
                if not ready:
                    # NOTHING ARRIVED THIS TURN. Only now may a stop take
                    # effect: a child that exited leaves its last lines in the
                    # pipe, and the caller that closed this drain is usually
                    # the one asking for them (``_exit_reason``). Checking the
                    # flag at the top of the loop instead dropped that last
                    # sentence whenever the close won the race.
                    if self._stopped.is_set():
                        break
                    continue
                if self._stopped.is_set() and (
                        time.monotonic() - self._stopped_at > TAIL_GRACE):
                    # A stopped drain whose child is STILL writing would
                    # otherwise never see an idle turn: ``stop`` asks this
                    # thread to leave, and honouring that within a bounded
                    # time matters more than the last few lines of a killed
                    # child.
                    break
                try:
                    chunk = os.read(fd, 65536)
                except (OSError, ValueError):
                    break
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    handle = self._emit(raw, handle)
                    written += len(raw) + 1
                    if self._max_bytes and written >= self._max_bytes:
                        handle = self._rotate(handle)
                        written = 0
            if buf.strip():
                self._emit(buf, handle)
        except (OSError, ValueError) as exc:
            self._died(f"reading the pipe (fd {fd}) failed: {exc!r}")
        finally:
            with contextlib.suppress(Exception):
                sel.close()
            if handle is not None:
                with contextlib.suppress(OSError, ValueError):
                    handle.close()

    def _died(self, why: str) -> None:
        """Say that this drain stopped reading while its child may still run.

        A drain that ends on an error leaves the child's stderr pipe with no
        reader: the log stops, a SIGQUIT dump is lost, and a child that keeps
        writing blocks once the pipe is full. That ended silently before
        (claunch-qc7oq), so the log that would show it was the one that
        stopped. ``self.error`` keeps the reason for the manager to read.
        """
        self.error = why
        log.warning("bd serve: the stderr drain for %s stopped: %s; the serve's "
                    "stderr has no reader from here on", self._path, why)

    def _emit(self, raw, handle):
        """Record one line and append it to the log; returns the handle."""
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        text = text.rstrip("\r\n")
        if len(text) > LOG_LINE_MAX:
            text = text[:LOG_LINE_MAX] + " ...(truncated)"
        self.lines.append(text)
        if handle is None:
            return None
        try:
            handle.write(text + "\n")
            handle.flush()
        except (OSError, ValueError):
            # The log is a convenience; losing it must not stop the drain,
            # because stopping the drain is what the child blocks on.
            return None
        return handle

    def _drain_text(self, stream) -> None:
        """Non-pipe doubles: read what is available, without blocking."""
        try:
            for line in stream:
                if self._stopped.is_set():
                    break
                self._emit(line, None)
        except (OSError, ValueError):
            pass

    def _rotate(self, handle):
        """Roll the log to ``<name>.1`` and hand back a fresh handle."""
        with contextlib.suppress(OSError, ValueError):
            handle.close()
        try:
            rotated = self._path.with_name(self._path.name + ".1")
            with contextlib.suppress(OSError):
                rotated.unlink()
            self._path.rename(rotated)
        except OSError:
            pass
        try:
            return open(self._path, "a", encoding="utf-8", errors="replace")
        except OSError:
            return None

    def close(self, timeout: float = 2.0) -> bool:
        """Ask the reader to stop and wait for it; ``True`` if it left.

        The loop polls ``select`` every :data:`POLL`, so this is a flag rather
        than closing the pipe under a blocked read — closing an ``io`` object
        another thread is blocked in deadlocks (measured while writing this).
        """
        self._stopped_at = time.monotonic()
        self._stopped.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
        if thread is not None and not thread.is_alive():
            # The loop has left; now it is safe to release the descriptor.
            with contextlib.suppress(Exception):
                self._stream.close()
        return thread is None or not thread.is_alive()

    def said(self, needle: str = "") -> str:
        """The first remembered line containing ``needle`` (any line if blank)."""
        for text in self.lines:
            if not needle or needle in text:
                return text.strip()
        return ""


# --------------------------------------------------------------------------- #
# the address file
# --------------------------------------------------------------------------- #
def addr_path(beads_dir: Path) -> Path:
    """Where a board's address record lives: inside the board's own ``.beads``."""
    return Path(beads_dir) / ADDR_FILE


def dial_ready(url: str, timeout: float = DIAL_TIMEOUT) -> bool:
    """Whether ``url``'s ``/v0/beads/ready`` answers 200 right now.

    The one readiness test this module uses, for the same reason the whole
    feature exists: ``/healthz`` says the PROCESS is alive, and a serve whose
    database went away is exactly the case an operator needs to see.
    """
    target = url.rstrip("/") + READY_PATH
    try:
        with urllib.request.urlopen(target, timeout=timeout) as resp:
            # ``.status`` on http.client's response, ``.getcode()`` on an
            # ``addinfourl`` — read whichever this one has. Not
            # ``getattr(resp, "status", resp.getcode())``: the default is
            # evaluated eagerly and an object with only ``status`` would still
            # be asked for ``getcode``.
            status = getattr(resp, "status", None)
            if status is None:
                status = resp.getcode()
            return int(status) == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def probe(url: str, timeout: float = DIAL_TIMEOUT) -> tuple:
    """``(ready, latency_ms_or_None)`` for ``url``'s readiness route.

    The status row's half of :func:`dial_ready`: the same route and the same
    rule (``/v0/beads/ready``, never ``/healthz``), plus how long it took.
    The latency is what separates "answering" from "answering, but every read
    on this board pays seconds" — measured 2026-11-21, a serve in this state
    answered 200 while an idle one answered in 9.9 ms.
    """
    target = url.rstrip("/") + READY_PATH
    started = time.monotonic()
    try:
        with urllib.request.urlopen(target, timeout=timeout) as resp:
            status = getattr(resp, "status", None)
            if status is None:
                status = resp.getcode()
            elapsed = (time.monotonic() - started) * 1000.0
            return int(status) == 200, round(elapsed, 1)
    except (urllib.error.URLError, OSError, ValueError):
        return False, None


def read_record(
    beads_dir: Path,
    board: str,
    *,
    dial: Optional[Callable[[str], bool]] = None,
) -> Optional[dict]:
    """The address serving ``board``, or ``None``.

    ``None`` is the answer for SIX different situations, and that is the
    definition's rule rather than an oversight: an absent file is the normal
    state of a board with no serve, and one broken board's file must not stop
    the dashboard from drawing the others. The six are told apart in the LOG:

    ``absent``
        nothing to read — no warning, this is the ordinary case.
    ``unreadable`` / ``malformed``
        the file exists and is not a JSON object — warned.
    ``incomplete``
        a required key is missing — warned.
    ``other_board``
        the record names a different board. Serving another board's address is
        the one failure that would silently read the wrong rows, so it is
        refused rather than returned — warned.
    ``not_ready``
        the address does not answer — a stale record. Warning, because "the
        file is there and the serve is gone" is what an operator needs to act
        on, and it looks exactly like success to a caller that only asks.
    """
    path = addr_path(beads_dir)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        log.warning("bd serve: %s exists but cannot be read: %s", path, exc)
        return None
    try:
        doc = json.loads(text)
    except (ValueError, UnicodeDecodeError) as exc:
        log.warning("bd serve: %s is not valid JSON: %s", path, exc)
        return None
    if not isinstance(doc, dict):
        log.warning("bd serve: %s is not a JSON object", path)
        return None
    missing = [k for k in REQUIRED_KEYS if doc.get(k) in (None, "")]
    if missing:
        log.warning(
            "bd serve: %s is missing %s", path, ", ".join(missing))
        return None
    named = str(doc.get("board") or "")
    if named != board:
        log.warning(
            "bd serve: %s names board %r, not %r — refusing to read another "
            "board's address", path, named, board)
        return None
    url = str(doc["url"])
    probe = dial if dial is not None else dial_ready
    if not probe(url):
        log.warning(
            "bd serve: %s records %s (pid %s) but nothing answers there — "
            "the record is stale", path, url, doc.get("pid"))
        return None
    return doc


@contextlib.contextmanager
def _record_lock(beads_dir: Path):
    """Hold the record's flock while it is replaced.

    A LOCK rather than a rename alone: the rename is what keeps a reader from
    seeing half a record, but the lock is what stops two managers from both
    deciding to START a serve for one board. On timeout the caller proceeds
    anyway — one lost update is worse than a command that refuses to run — and
    says so, the same trade ``profile_keys.pool_lock`` makes.
    """
    directory = Path(beads_dir)
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(addr_path(directory)) + ".lock",
                 os.O_CREAT | os.O_RDWR, 0o600)
    held = False
    try:
        try:
            import msvcrt  # type: ignore[import-not-found]
        except ImportError:
            msvcrt = None  # type: ignore[assignment]
        if msvcrt is not None:
            def take() -> None:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

            def drop() -> None:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def take() -> None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def drop() -> None:
                fcntl.flock(fd, fcntl.LOCK_UN)

        deadline = time.monotonic() + 2.0
        while True:
            try:
                take()
                held = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    log.warning(
                        "bd serve: %s.lock is held by another process; "
                        "writing the record without it", addr_path(directory))
                    break
                time.sleep(0.02)
        yield
    finally:
        if held:
            with contextlib.suppress(OSError):
                drop()
        os.close(fd)


def write_record(beads_dir: Path, record: dict) -> Path:
    """Replace the board's address record atomically, under its lock.

    Written to a temporary file in the same directory and moved into place
    with :func:`os.replace`, so a reader sees the old record or the new one
    and never half of either.
    """
    directory = Path(beads_dir)
    target = addr_path(directory)
    with _record_lock(directory):
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(
            json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(str(tmp), str(target))
    return target


def clear_record(beads_dir: Path) -> bool:
    """Drop the board's address record; ``True`` if one was there."""
    target = addr_path(beads_dir)
    try:
        target.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        log.warning("bd serve: cannot remove %s: %s", target, exc)
        return False


# --------------------------------------------------------------------------- #
# the manager
# --------------------------------------------------------------------------- #
@dataclass
class ServeState:
    """What one board's serve is doing, in the shape a view draws.

    ``state`` is one of ``stopped`` (nothing was asked for), ``starting``,
    ``running``, ``failed`` (asked for, and it will not serve) and
    ``stopping``. ``detail`` is the reason a ``failed`` row shows — upstream's
    own words when it has them, because "embedded boards cannot be served" is
    a fact the operator can act on and "failed" is not.
    """

    board: str
    state: str = "stopped"
    url: Optional[str] = None
    pid: Optional[int] = None
    pgid: Optional[int] = None
    detail: str = ""
    started_at: Optional[str] = None
    #: The ANSWER to the serve rather than the manager's opinion of its own
    #: child: ``ready`` / ``slow`` (it answered, and late) / ``not-answering``
    #: / ``unknown`` before anyone dialled. Filled by :func:`status_rows`, so
    #: a caller that wants only the cheap answer never pays a dial.
    health: str = ""
    #: Round trip of the readiness dial in milliseconds, when it answered.
    latency_ms: Optional[float] = None

    def to_dict(self) -> dict:
        state = self.state
        if state not in SERVE_STATES:
            # A typo here is not cosmetic: the card switches on this string and
            # would draw the row as "not served here" forever. Reports the bad
            # value instead of a 500 — this answer is one JSON document for a
            # whole screen, and one broken row must not blank the others.
            #
            # NOTE what this branch does, because it is not free: it draws
            # "I do not know" as "failed". A state added on the server without
            # a matching card change therefore appears to the operator as a
            # FAILURE, and this log line is the only way to tell the two apart.
            # That is deliberate (a wrong `failed` row is rejected loudly at
            # the first report, an invisible row is not) and it is why
            # SERVE_STATES above is pinned by test on both sides.
            log.error("bd serve: board %s reported state %r, not one of %s — "
                      "reporting it as failed; a sixth state needs a card "
                      "change and a SERVE_STATES entry, not a rename",
                      self.board, state, SERVE_STATES)
            state = "failed"
        return {
            "board": self.board,
            "state": state,
            "url": self.url,
            "pid": self.pid,
            "pgid": self.pgid,
            "detail": self.detail,
            "started_at": self.started_at,
            "health": self.health or HEALTH_UNKNOWN,
            "latency_ms": self.latency_ms,
        }


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _bd_version(binary: str) -> str:
    """``bd``'s version string, or ``""`` when it cannot be asked.

    Recorded in the address file so a later reader can notice an upgrade: a
    serve started by 1.3.4 and a ``bd`` now at 1.4 are worth restarting, and
    nothing else in the record says which build is behind the address.
    """
    try:
        out = subprocess.run(
            [binary, "version"], capture_output=True, timeout=10, text=True)
    except (OSError, subprocess.SubprocessError):
        return ""
    text = (out.stdout or out.stderr or "").strip().splitlines()
    if not text:
        return ""
    for word in text[0].split():
        if word[:1].isdigit():
            return word
    return ""


class ServeManager:
    """The ``bd serve`` children this daemon owns, one per board.

    Nothing starts on its own: :meth:`start` is called for a board the
    operator turned on (``beads.bd_serve.<board>``), and at boot only for the
    boards whose setting is already there. A board with no entry is served by
    nothing, which is what ``beads.bd_serve`` absent has always meant.

    ``spawn`` and ``dial`` are injected so the manager can be driven in a test
    without a real ``bd``: the shipped values are :class:`subprocess.Popen`
    and :func:`dial_ready`.
    """

    def __init__(
        self,
        *,
        spawn: Optional[Callable[[list, str, dict], subprocess.Popen]] = None,
        dial: Optional[Callable[[str], bool]] = None,
        kill_group: Optional[Callable[[int], bool]] = None,
        binary: Optional[str] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        ready_timeout: float = READY_TIMEOUT,
        send_quit: Optional[Callable[[int], bool]] = None,
        identity: Optional[Callable[[dict, Path], str]] = None,
        snapshot: Optional[Callable[[int, int], str]] = None,
    ) -> None:
        self._spawn = spawn or _popen_serve
        #: ``(pid, pgid) -> the /proc state of a stuck serve's group`` as text,
        #: "" where there is nothing to read. Injected for tests, whose pids
        #: are fake; the shipped value is :func:`_proc_snapshot`
        #: (claunch-qc7oq).
        self._snapshot = snapshot or (lambda pid, pgid: _proc_snapshot(
            pid, pgid, self._binary))
        #: ``(record, beads_dir) -> why the answering serve the record names
        #: is NOT this daemon's to adopt; "" when it is``. Injected for tests,
        #: whose records name fake pids; the shipped value is
        #: :func:`_not_ours_to_adopt` (claunch-szrmi).
        self._identity = identity or (lambda record, beads_dir: _not_ours_to_adopt(
            record, beads_dir, self._binary))
        #: ``pid -> whether SIGQUIT was sent``. Injected for tests; the
        #: shipped value signals only a process whose command line is
        #: ``bd serve``, so a reused pid is never signalled.
        self._send_quit = send_quit or (lambda pid: _send_quit_to_serve(
            pid, self._binary))
        #: boards whose stuck serve is being recovered right now, and when each
        #: board's last recovery began (both under ``self._lock``).
        self._recovering: set = set()
        self._recovered_at: Dict[str, float] = {}
        self._dial = dial or dial_ready
        #: Injected for tests: signalling a REAL group from a test would kill
        #: whatever the record's pid happens to name on the machine running
        #: it. The shipped value is :func:`kill_process_group`.
        self._killpg = kill_group or (lambda pgid: kill_process_group(
            pgid, clock=self._clock, sleep=self._sleep))
        self._binary = binary or cli_beads.BINARY
        self._clock = clock
        self._sleep = sleep
        self._ready_timeout = ready_timeout
        #: board -> the child process this daemon started for it.
        self._procs: Dict[str, subprocess.Popen] = {}
        #: board -> the :class:`ServeDrain` reading that child's stderr. Held
        #: so the pipe is closed on stop and the log's thread does not outlive
        #: the child it belongs to.
        self._drains: Dict[str, ServeDrain] = {}
        #: board -> the ``.beads`` directory its record lives in, kept so a
        #: stop called without a BoardRef still knows where to look.
        self._dirs: Dict[str, Path] = {}
        #: board -> what the last start or stop ended in (including failures
        #: with no process behind them, such as the embedded refusal).
        self._states: Dict[str, ServeState] = {}
        #: board -> its ``.beads`` directory while it is PAUSED, so a resume
        #: started from the board name alone still knows where the board is.
        #: :meth:`_stop` pops ``self._dirs`` (right for a real stop) and a
        #: pause must not lose the one fact resume needs.
        self._paused: Dict[str, Path] = {}
        #: alias board -> the board whose serve it shares. Two registry names
        #: can point at ONE ``.beads`` directory (``claunch`` and the retired
        #: ``claunch-default`` were the case, claunch-58gv7), and that directory has ONE
        #: address file. Spawning a second serve for the alias overwrote the
        #: first one's record, so the first serve had no record anywhere and
        #: a SIGKILLed daemon left it behind for good (claunch-i852j: pid
        #: 2301616 was the one serve of six the next boot could not reap).
        #: The alias now shares the serve instead; this map is what the stop
        #: path reads so it neither kills the shared serve twice nor leaves the
        #: alias reporting a serve that is gone.
        self._aliases: Dict[str, str] = {}
        #: boards whose serve THIS manager adopted in this boot (start's step
        #: 1: a record that dialled). They have no child in ``self._procs``
        #: but they are as much this boot's serve as a spawned one, so an
        #: alias on the same directory shares them too -- spawning instead
        #: overwrote the adopted serve's record (review of 3a5c2414a).
        self._adopted: set = set()
        #: board -> why its answering serve is NOT this daemon's (claunch-szrmi).
        #: The record dialled but the process it names failed the identity
        #: check -- another start time or command line (a reused pid), another
        #: live daemon's child -- or the address is an operator's own serve
        #: (:meth:`adopt`). Such a serve is READ through its address and never
        #: owned: it is not in ``self._adopted``, a stop neither signals its
        #: group nor clears its record, and the stuck-serve recovery never
        #: SIGQUITs it. The mark is looked at again (:meth:`_recheck_external`)
        #: whenever start, stop or recovery reaches the board: a serve that no
        #: longer answers is released, so this daemon serves the board again,
        #: and one that now passes the check (its old daemon has exited) is
        #: adopted.
        self._external: Dict[str, str] = {}
        #: boards whose external serve was released because it stopped
        #: answering, until this daemon serves them again. Their record still
        #: names that dead serve's group, which a stop must not signal: the
        #: number may belong to something else by now.
        self._released: set = set()
        #: board -> monotonic time of its last real use: a local read through
        #: the serve (``touch_url``) or a peer relay call the host answered
        #: through it (``touch``). Set when a serve starts, so a serve nobody
        #: ever read is idle from its start.
        self._last_used: Dict[str, float] = {}
        #: board -> the lock serialising start/ensure for that board. Two
        #: readers that find a serve stopped at the same moment start one
        #: process between them, not two.
        self._board_locks: Dict[str, threading.RLock] = {}
        #: boards the operator stopped from the Settings toggle. ``ensure``
        #: does not start them; ``enabled: true`` clears the mark.
        self._disabled: set = set()
        #: boards stopped by the idle clock (not by an operator or pause), so
        #: the readiness probe can tell "servable, starts on demand" from an
        #: operator's stop.
        self._idle_stopped: set = set()
        self._lock = threading.Lock()

    # -- reading ---------------------------------------------------------- #
    def state(self, board: str) -> ServeState:
        """What ``board``'s serve is doing, as the last start or stop left it.

        A board nobody asked about answers ``stopped`` — the ordinary state of
        a board with no ``beads.bd_serve`` entry — and never an error.
        """
        with self._lock:
            state = self._states.get(board)
            if state is None:
                return ServeState(board=board)
            return ServeState(**state.__dict__)

    def states(self) -> Dict[str, ServeState]:
        with self._lock:
            return {name: ServeState(**st.__dict__)
                    for name, st in self._states.items()}

    # -- use and on-demand start (claunch-k0cs6.1) ------------------------ #
    def _board_lock(self, board: str) -> threading.RLock:
        with self._lock:
            lock = self._board_locks.get(board)
            if lock is None:
                lock = threading.RLock()
                self._board_locks[board] = lock
            return lock

    def touch(self, board: str) -> None:
        """Record a use of ``board``'s serve (a peer relay call named it).

        An alias name counts for the serve it shares, so the idle clock
        watches the primary that owns the process.
        """
        with self._lock:
            name = self._aliases.get(board, board)
            held = set(self._procs) | self._adopted | set(self._external)
            if name in held:
                self._last_used[name] = self._clock()
            elif board in held:
                self._last_used[board] = self._clock()
            else:
                st = self._states.get(name) or self._states.get(board)
                if st is not None and st.state == "running":
                    self._last_used[name] = self._clock()

    def touch_url(self, url: str) -> None:
        """Record a use of whichever serve answers at ``url`` (a local read).

        Matched on the address because the reader holds a root and a URL, not
        the registry name; a shared serve's alias rows carry the same URL.
        """
        key = str(url or "").strip().rstrip("/")
        if not key:
            return
        now = self._clock()
        with self._lock:
            for name, st in self._states.items():
                if (st.state == "running" and st.url
                        and st.url.strip().rstrip("/") == key):
                    self._last_used[self._aliases.get(name, name)] = now
                    self._last_used[name] = now

    def last_used(self, board: str) -> Optional[float]:
        with self._lock:
            return self._last_used.get(self._aliases.get(board, board),
                                       self._last_used.get(board))

    def set_disabled(self, board: str, disabled: bool = True) -> None:
        """Mark ``board`` as explicitly stopped by the operator (or clear it)."""
        with self._lock:
            if disabled:
                self._disabled.add(board)
            else:
                self._disabled.discard(board)

    def idle_stopped(self, board: str) -> bool:
        """Whether ``board`` was stopped by the idle clock and would start on demand."""
        with self._lock:
            if board not in self._idle_stopped:
                return False
            if (board in self._disabled or board in self._paused
                    or board in self._external):
                return False
            st = self._states.get(board)
            # A failed restart stays in ``_idle_stopped`` so ``ensure`` tries
            # again on the next read, but it is not "idle stopped and ready
            # to wake": the readiness probe must not answer ready for it.
            return st is None or st.state == "stopped"

    def ensure(self, board: str, ref: Optional[beads_db.BoardRef] = None) -> ServeState:
        """Start ``board``'s serve on demand if it is not running.

        The idle clock stops an unused serve and drops its address; the next
        reader (a local graph read, or a peer relay call on the host daemon)
        comes here. A running serve is only touched. A board paused for an
        init window, or explicitly stopped by the operator, is left alone —
        the caller falls back to what it did before serves existed.

        Serialised per board, so concurrent readers start one process.
        """
        with self._board_lock(board):
            with self._lock:
                if board in self._paused:
                    paused = self._states.get(board)
                    if paused is not None and paused.state not in ("stopped", "failed"):
                        return ServeState(**paused.__dict__)
                    return ServeState(board=board, state="stopped",
                                      detail="paused for an init window")
                if board in self._disabled:
                    off = self._states.get(board)
                    if off is not None and off.state not in ("stopped", "failed"):
                        return ServeState(**off.__dict__)
                    return ServeState(board=board, state="stopped",
                                      detail="stopped by the operator")
                existing = self._states.get(board)
                external = board in self._external
                running = bool(existing is not None and existing.state == "running"
                               and existing.url and not external)
                if not running and board not in self._idle_stopped:
                    # Not a board the idle clock stopped: a board with no
                    # serve configured at all stays on the ``br`` path. Only
                    # a serve this daemon already had and gave up for idleness
                    # comes back on demand.
                    return (ServeState(**existing.__dict__) if existing is not None
                            else ServeState(
                                board=board, state="stopped",
                                detail="no bd serve configured for this board"))
            if running:
                self.touch(board)
                return ServeState(**existing.__dict__)
            if ref is None:
                beads_dir = self._dirs.get(board)
                if beads_dir is not None:
                    ref = beads_db.BoardRef(
                        name=board, db=str(Path(beads_dir) / "beads.db"),
                        root=str(Path(beads_dir).parent))
                else:
                    with contextlib.suppress(Exception):
                        for row in beads_db.listing():
                            if row.get("board") == board and row.get("db"):
                                ref = beads_db.BoardRef(
                                    name=board, db=row["db"],
                                    root=row.get("root") or "",
                                    workspace=row.get("workspace") or "",
                                    configured=bool(row.get("configured")))
                                break
            if ref is None:
                return ServeState(board=board, state="failed",
                                  detail="no board directory known for this board")
            state = self.start(board, ref)
            if state.state == "running" and state.url:
                with self._lock:
                    self._idle_stopped.discard(board)
                with contextlib.suppress(Exception):
                    beads_db.set_bd_serve(board, state.url)
            return state

    def idle_sweep(self, idle_seconds: float,
                   now: Optional[float] = None) -> list:
        """Stop serves this daemon owns that nothing has used for ``idle_seconds``.

        Only a serve this daemon owns (spawned or adopted) is stopped; an
        operator's own serve (``_external``) and a board paused for an init
        window are left alone. Returns the names stopped.
        """
        if idle_seconds <= 0:
            return []
        now = self._clock() if now is None else now
        with self._lock:
            owned = sorted(
                (set(self._procs) | set(self._adopted))
                - set(self._external) - set(self._paused))
            due = [b for b in owned
                   if now - self._last_used.get(b, now) >= idle_seconds]
        stopped = []
        for board in due:
            with self._board_lock(board):
                with self._lock:
                    if board not in self._procs and board not in self._adopted:
                        continue
                    if board in self._external or board in self._paused:
                        continue
                    if now - self._last_used.get(board, now) < idle_seconds:
                        continue
                    beads_dir = self._dirs.get(board)
                    if beads_dir is not None and is_real_board(beads_dir):
                        # A board a test marked real belongs to the REAL
                        # daemon; stop_all and pause_all skip it for the same
                        # reason (claunch-k4trz).
                        log.info("bd serve: not stopping real board %s", board)
                        continue
                    dependants = [a for a, p in self._aliases.items() if p == board]
                try:
                    self._stop(board, None, keep_setting=False)
                except Exception as exc:            # noqa: BLE001
                    log.warning("bd serve: stopping idle board %s failed: %s",
                                board, exc)
                    continue
                with self._lock:
                    self._idle_stopped.add(board)
                    self._idle_stopped.update(dependants)
                self._remember(ServeState(
                    board=board, state="stopped",
                    detail="stopped after idle; starts on demand"))
                for alias in dependants:
                    self._remember(ServeState(
                        board=alias, state="stopped",
                        detail=f"board {board}'s serve, which it shared, was "
                               f"stopped after idle; starts on demand"))
                stopped.append(board)
        if stopped:
            log.info("bd serve: stopped idle boards: %s", ", ".join(stopped))
        return stopped

    # -- lifecycle -------------------------------------------------------- #
    def start(self, board: str, ref: beads_db.BoardRef) -> ServeState:
        """Start ``board``'s serve and record its address; returns its state.

        The order is the definition's, and every step is there for a failure
        that actually happens:

        1. **Adopt what is already running.** A daemon restart must not orphan
           a serve it started: a record that still dials answers 200, so the
           child is adopted rather than duplicated.
        2. **Spawn in its own process group**, so a later stop kills
           ``bd db-proxy-child`` too.
        3. **Wait for readiness** on ``/v0/beads/ready``.
        4. **Take the address from stdout's first matching line, then dial it
           again.** stdout is not a contract — the wording can change and a
           regex would go quietly stale — so only an address that answers is
           written.
        5. **Record it** under the lock, atomically.

        A failure at any step stops whatever was spawned and answers a
        ``failed`` state whose ``detail`` is upstream's own sentence.
        """
        with self._board_lock(board):
            with self._lock:
                self._disabled.discard(board)
            return self._start(board, ref)

    def _start(self, board: str, ref: beads_db.BoardRef) -> ServeState:
        workspace = Path(ref.db).parent.parent
        beads_dir = Path(ref.db).parent
        with self._lock:
            existing = self._states.get(board)
            external = board in self._external
            if (existing is not None and existing.state == "running"
                    and not external):
                self._last_used[board] = self._clock()
                self._idle_stopped.discard(board)
                return ServeState(**existing.__dict__)
        if external:
            settled = self._recheck_external(board)
            if settled is not None:
                return settled
        with self._lock:
            self._dirs[board] = beads_dir
            self._states[board] = ServeState(
                board=board, state="starting",
                detail=f"starting bd serve for {workspace}")
        # 1. adopt -- only a serve whose process is the one the record names
        # and no other live daemon's child (claunch-szrmi). One that answers
        # but fails the check is read, never owned: no spawn either, because
        # a spawn would overwrite the record of a serve that is still there.
        record = read_record(beads_dir, board, dial=self._dial)
        if record is not None:
            why = self._judge(record, beads_dir)
            if why:
                return self._mark_external(
                    board, str(record["url"]), why,
                    started_at=record.get("started_at"))
            state = ServeState(
                board=board, state="running", url=str(record["url"]),
                pid=int(record["pid"]), pgid=int(record["pgid"]),
                detail="adopted a serve that was already answering",
                started_at=str(record["started_at"]),
            )
            with self._lock:
                self._adopted.add(board)
                self._external.pop(board, None)
                self._released.discard(board)
                self._last_used[board] = self._clock()
                self._idle_stopped.discard(board)
            self._remember(state)
            return state
        if not beads_dir.is_dir():
            return self._fail(board, f"no .beads directory at {beads_dir}")
        # 1b. share: another board name on the SAME directory already has a
        # serve THIS daemon spawned in this boot. Only our own live child
        # qualifies -- an old record left in the directory by a previous
        # daemon is the reaper's, not something to keep alive.
        shared = self._share(board, beads_dir)
        if shared is not None:
            return shared
        # 2-5
        argv = [self._binary, "serve", "--addr", "127.0.0.1:0"]
        try:
            proc = self._spawn(argv, str(workspace), {"BD_NO_ANALYTICS": "1"})
        except OSError as exc:
            return self._fail(board, f"bd serve could not be started: {exc}")
        # The pipe is read from the moment the child exists. A start that
        # fails before the address appears still needs upstream's sentence,
        # and the drain is what keeps the child from blocking on a full pipe
        # while we wait (see ServeDrain).
        drain = self._drain(board, beads_dir, proc)
        try:
            url = self._await_address(proc)
            record = {
                "url": url,
                "pid": proc.pid,
                "pgid": _pgid_of(proc),
                "board": board,
                "started_at": _utc_now(),
                "bd_version": _bd_version(self._binary),
            }
            # The child's kernel start time, so a later boot can tell THIS
            # process from an unrelated one that reused its pid. Optional: a
            # record without it (older daemons, a /proc that cannot be read)
            # is still an address, and the reaper falls back to started_at.
            started = _proc_start(proc.pid)
            if started is not None:
                record["proc_start"] = started
            write_record(beads_dir, record)
        except ServeError as exc:
            self._kill(proc)
            self._close_drain(board)
            return self._fail(board, str(exc))
        except BaseException:
            self._kill(proc)
            self._close_drain(board)
            raise
        with self._lock:
            self._procs[board] = proc
            self._dirs[board] = beads_dir
            self._released.discard(board)
            self._last_used[board] = self._clock()
            self._idle_stopped.discard(board)
        state = ServeState(
            board=board, state="running", url=url, pid=proc.pid,
            pgid=int(record["pgid"]), detail="",
            started_at=record["started_at"],
        )
        self._remember(state)
        log.info("bd serve: board %s ready at %s (pid %s)",
                 board, url, proc.pid)
        return state

    def _share(self, board: str, beads_dir: Path) -> Optional[ServeState]:
        """Adopt another board's serve when both name the same directory.

        The directory is compared by its resolved path, not by name: the
        aliases this guards against are two registry rows whose ``db`` points
        at one ``.beads``. The serve must be one THIS manager holds in this
        boot -- a child it spawned (``self._procs``) or a serve it adopted
        (``self._adopted``) -- still running, and answering. Anything else is
        not ours to share, and the caller spawns as before.
        """
        here = _resolved(beads_dir)
        with self._lock:
            # An external serve (claunch-szrmi) is shared too: an alias owns
            # no process and stops nothing, and spawning instead would
            # overwrite the record of a serve that is still answering.
            held = sorted(set(self._procs) | self._adopted | set(self._external))
            candidates = [
                (other, self._procs.get(other), self._states.get(other))
                for other in held
                if other != board
                and _resolved(self._dirs.get(other)) == here
            ]
        for other, proc, state in candidates:
            if proc is not None and proc.poll() is not None:
                continue
            if state is None or state.state != "running":
                continue
            if not state.url or not self._dial(state.url):
                continue
            shared = ServeState(
                board=board, state="running", url=state.url, pid=state.pid,
                pgid=state.pgid, started_at=state.started_at,
                detail=f"shares board {other}'s serve (same .beads directory)",
            )
            with self._lock:
                self._aliases[board] = other
                self._dirs[board] = beads_dir
                now = self._clock()
                self._last_used[board] = now
                self._last_used[other] = now
                self._idle_stopped.discard(board)
            self._remember(shared)
            log.info("bd serve: board %s shares board %s's serve at %s "
                     "(both name %s)", board, other, state.url, here)
            return shared
        return None

    def stop(self, board: str, ref: Optional[beads_db.BoardRef] = None) -> ServeState:
        """Stop ``board``'s serve by its process GROUP and drop its record.

        The group, not the pid: ``bd serve`` starts a ``bd db-proxy-child``
        and a SIGKILL of the parent leaves the child holding the store
        (claunch-qdceu). The record and the setting are removed only after the
        process is gone — a URL left behind by a failed stop is worse than
        none, because it sends the next reader to a dead socket on every read.
        """
        return self._stop(board, ref, keep_setting=False)

    def stop_all(self) -> list:
        """Stop every serve THIS daemon owns; returns what it stopped.

        Called from the daemon's teardown, and that is the whole reason it
        exists: ``start_new_session`` makes each child its own session leader,
        so nothing about the daemon's death reaches it. Without this call a
        normal ``daemon stop`` leaves every ``bd serve`` running, holding its
        board's store open with nobody to answer to (claunch-k4trz — the
        orphan this round measured).

        **Ownership is the whole input, and it comes from this manager's own
        bookkeeping** — ``start`` records a board in ``self._dirs`` whether it
        spawned the child or adopted one, and nothing else adds to it. That is
        deliberate. A first version took a ``refs`` argument naming the
        registry's boards, and a daemon started under pytest then resolved the
        REAL registry and stopped the live claunch board's serve, clearing its
        address file while it answered 200. A daemon has no business stopping
        a serve it did not start, however confident it is about the registry;
        the orphan case is :func:`reap_orphans`, which asks whether the parent
        is still alive rather than assuming it is gone.
        """
        with self._lock:
            owned = sorted(set(self._procs) | set(self._dirs))
        stopped = []
        for board in owned:
            with self._lock:
                beads_dir = self._dirs.get(board)
            if beads_dir is not None and is_real_board(beads_dir):
                # A board a test marked real belongs to the REAL daemon. Even
                # with a ref in hand, a test must not stop it or clear its
                # address file (claunch-k4trz).
                log.info("bd serve: not stopping real board %s", board)
                continue
            try:
                state = self._stop(board, None, keep_setting=False)
            except Exception as exc:                # noqa: BLE001
                # One board's failure must not leave the others running: the
                # teardown has one budget and this call is what spends it.
                log.warning("bd serve: stopping board %s failed: %s", board, exc)
                continue
            stopped.append(state)
        return stopped

    def _stop(self, board: str, ref: Optional[beads_db.BoardRef],
              *, keep_setting: bool) -> ServeState:
        with self._lock:
            primary = self._aliases.pop(board, None)
            self._last_used.pop(board, None)
            self._idle_stopped.discard(board)
            if primary is not None:
                # An alias owns no process: stopping it must not kill the
                # serve its primary board is still using.
                self._dirs.pop(board, None)
        if primary is not None:
            state = ServeState(
                board=board, state="stopped",
                detail=f"stopped sharing board {primary}'s serve")
            self._remember(state)
            if not keep_setting:
                with contextlib.suppress(Exception):
                    beads_db.clear_bd_serve(board)
            return state
        if board in self._external:
            # Look again first: a serve whose old daemon has exited since is
            # adopted now and stopped like any other (claunch-szrmi).
            self._recheck_external(board)
        with self._lock:
            # A serve that is not ours -- still external, or released because
            # it stopped answering -- is never signalled: its record's pgid
            # names someone else's group, or a group that may be reused.
            foreign = (board in self._external
                       or (board in self._released
                           and board not in self._adopted
                           and board not in self._procs))
            self._external.pop(board, None)
            self._released.discard(board)
            self._states[board] = ServeState(board=board, state="stopping")
            proc = self._procs.pop(board, None)
            self._adopted.discard(board)
            beads_dir = self._dirs.pop(board, None)
            self._last_used.pop(board, None)
            self._idle_stopped.discard(board)
            # The aliases sharing this serve lose it with this stop. They are
            # settled here, once, so a later stop of the alias finds nothing
            # to kill (stop_all walks every name it knew at the start).
            dependants = sorted(a for a, p in self._aliases.items() if p == board)
            for alias in dependants:
                self._aliases.pop(alias, None)
                self._dirs.pop(alias, None)
                self._last_used.pop(alias, None)
                self._idle_stopped.discard(alias)
        for alias in dependants:
            self._remember(ServeState(
                board=alias, state="stopped",
                detail=f"board {board}'s serve, which it shared, was stopped"))
            if not keep_setting:
                with contextlib.suppress(Exception):
                    beads_db.clear_bd_serve(alias)
        if foreign:
            state = ServeState(
                board=board, state="stopped",
                detail="not this daemon's serve: left running, record kept")
            self._remember(state)
            if not keep_setting:
                with contextlib.suppress(Exception):
                    beads_db.clear_bd_serve(board)
            return state
        if beads_dir is None and ref is not None:
            beads_dir = Path(ref.db).parent
        found = False
        if beads_dir is not None:
            # A record names the group even when this daemon did not spawn the
            # serve (it adopted one after a restart, or a previous daemon's
            # child is still there). Read it without dialling: a serve that is
            # up but not ready still has to be stopped.
            record = read_record(beads_dir, board, dial=_always_ready)
            if record is not None:
                found = True
                self._kill_group(int(record.get("pgid") or 0))
        if proc is not None:
            found = True
            self._kill(proc)
        if not found:
            # NOTHING of THIS BOARD's was ours to stop: no child in this
            # manager, and no record on disk naming this board. (A record for
            # another board is already refused by ``read_record``, which is
            # how the real incident reached here.) The record must survive —
            # deleting it would take a LIVE serve's address away from every
            # reader. Measured: a test daemon asked to stop ``claunch-default``
            # found ``claunch``'s record in the same directory, and cleared the
            # file while that serve answered 200 (claunch-k4trz).
            state = ServeState(board=board, state="stopped",
                               detail="nothing was serving this board")
            self._remember(state)
            return state
        self._close_drain(board)
        if beads_dir is not None:
            clear_record(beads_dir)
        state = ServeState(
            board=board, state="stopped", detail="stopped on request")
        self._remember(state)
        # The reader's fallback is "no address", so the setting goes too: a
        # URL pointing at a port nobody listens on costs every read a dial.
        # ``keep_setting`` is :meth:`pause`'s one difference.
        if not keep_setting:
            with contextlib.suppress(Exception):
                beads_db.clear_bd_serve(board)
        return state

    def pause(self, board: str) -> ServeState:
        """Stop ``board``'s serve and KEEP its setting (claunch-7wrri).

        This is :meth:`stop` minus one step: the ``beads.bd_serve.<board>``
        entry stays, because pause is a temporary quiet, not a decision to
        turn the feature off. Resuming is :meth:`start`, whose address the
        setting does not need — an ephemeral port means the new address is
        whatever the new process answers on.

        **The RECORD is cleared, unlike the setting.** A record names a pid
        and a url; after a pause both are dead, and a record pointing at a
        dead process is the stale-record case the reader in this module's
        docstring warns about. So the record goes and only the intent stays.

        The board's directory is remembered under ``self._paused`` so a
        resume that gets nothing but the board name still knows where to
        start it; ``_stop`` pops ``self._dirs``, and that is deliberate for a
        real stop but would strand a resume.
        """
        with self._lock:
            beads_dir = self._dirs.get(board)
        state = self._stop(board, None, keep_setting=True)
        if beads_dir is not None:
            with self._lock:
                self._paused[board] = Path(beads_dir)
        log.info("bd serve: board %s paused (setting kept)", board)
        return state
    def resume(self, board: str, ref: Optional[beads_db.BoardRef] = None) -> ServeState:
        """Start ``board``'s serve again after a :meth:`pause`.

        ``ref`` may be omitted when the manager still knows the board's
        directory from the pause; a caller resuming in a ``finally`` after a
        long init passes it so a directory that moved is still found. The
        fresh address is written back to the setting by the caller that owns
        the HTTP route (``h_beads_serve_set``), and here by
        :class:`DaemonPauser` — the setting must name the live address or
        every read pays a dial to a dead one.
        """
        if ref is None:
            beads_dir = self._paused.get(board) or self._dirs.get(board)
            if beads_dir is None:
                return self._fail(
                    board, "no directory known for this board; cannot resume")
            ref = beads_db.BoardRef(
                name=board, db=str(Path(beads_dir) / "beads.db"),
                root=str(Path(beads_dir).parent))
        state = self.start(board, ref)
        with self._lock:
            self._paused.pop(board, None)
        if state.state == "running" and state.url:
            with contextlib.suppress(Exception):
                beads_db.set_bd_serve(board, state.url)
        return state

    def restart(self, board: str, ref: Optional[beads_db.BoardRef] = None) -> ServeState:
        """Stop ``board``'s serve and start it again; never the daemon.

        The button this exists for is on a card that shows a board whose serve
        is wedged (claunch-k4trz item 2). There was no way to recover one
        short of restarting the daemon, which takes every session down with
        it — a lever far larger than the problem.

        The setting is NOT the gate here. A restarted serve writes its new
        address back (:meth:`resume` does the same), because the old one is a
        dead ephemeral port and keeping it costs every read a dial. A board
        whose ``ref`` is unknown and whose directory the manager forgot is
        ``failed`` with that reason rather than a silent no-op.
        """
        state = self._stop(board, ref, keep_setting=True)
        log.info("bd serve: board %s restarting (was %s)", board, state.state)
        return self.resume(board, ref)

    def recover_wedged(
        self, board: str, ref: beads_db.BoardRef, url: str = "",
    ) -> str:
        """Dump the threads of ``board``'s stuck serve, then restart it.

        Called when a reader found the serve past its read limit (the daemon
        wires :attr:`Board._serve_recover` to this). Answers what it did:
        ``restarted`` / ``failed`` (the restart did not bring a serve up) /
        ``busy`` (a recovery of this board is running) / ``too-soon`` (the
        last one began less than :data:`WEDGE_RESTART_MIN_INTERVAL` ago) /
        ``stale`` (the serve the reader gave up on is no longer this board's
        serve, or this manager runs none for it).

        The dump is taken first because the restart destroys what it shows:
        SIGQUIT makes ``bd`` (Go) write every goroutine's stack to stderr,
        which the drain already keeps in the serve log, and it then exits --
        (a serve adopted after a daemon restart has no drain: it is still
        signalled, because the restart that follows replaces it either way,
        and the dump is then reported as not taken.)
        so :meth:`restart` finds a dead process, which it handles like any
        other stopped one. The dump is the evidence for a report to ``bd``
        about why it stopped accepting connections.
        """
        with self._lock:
            external = board in self._external
            pinned = self._states.get(board)
        if external:
            # Not ours: never SIGQUIT or restart a serve another owner runs
            # (claunch-szrmi). One that stopped answering is released and the
            # board served again; one whose owner has exited is adopted and
            # recovered below like any other.
            if url and pinned is not None and pinned.url and \
                    url.rstrip("/") != pinned.url.rstrip("/"):
                return "stale"
            self._recheck_external(board)
            with self._lock:
                still = board in self._external
                adopted = board in self._adopted
            if still:
                return "stale"
            if not adopted:
                state = self.start(board, ref)
                return "restarted" if state.state == "running" else "failed"
        with self._lock:
            state = self._states.get(board)
            if state is None or state.state != "running" or not state.pid:
                return "stale"
            if url and state.url and url.rstrip("/") != state.url.rstrip("/"):
                return "stale"
            if board in self._recovering:
                return "busy"
            last = self._recovered_at.get(board)
            now = self._clock()
            if last is not None and now - last < WEDGE_RESTART_MIN_INTERVAL:
                return "too-soon"
            self._recovering.add(board)
            self._recovered_at[board] = now
            pid = state.pid
            pgid = state.pgid or pid
        try:
            beads_dir = self._dirs.get(board) or Path(ref.db).parent
            try:
                dump, why = self._dump_threads(beads_dir, pid, pgid)
            except Exception as exc:  # noqa: BLE001 -- the restart comes first
                # The dump is evidence for later; the restart is what the
                # board needs now, so no failure while collecting it may
                # stand in the way (claunch-qc7oq).
                dump, why = None, f"the dump step raised {exc!r}"
            if dump and not why:
                taken = f"thread dump {dump}"
            elif dump:
                taken = f"process snapshot {dump}; thread dump not taken ({why})"
            else:
                taken = f"thread dump not taken ({why})"
            log.warning(
                "bd serve: board %s did not answer within its read limit; "
                "%s; restarting it", board, taken)
            state = self.restart(board, ref)
            return "restarted" if state.state == "running" else "failed"
        finally:
            with self._lock:
                self._recovering.discard(board)

    def _dump_threads(self, beads_dir: Path, pid: int,
                      pgid: int = 0) -> "tuple[Optional[Path], str]":
        """Collect what a stuck serve can still tell, before it is restarted.

        Answers ``(file, why)``: the file written beside the board (``None``
        when nothing was collected) and why there is no goroutine dump in it
        (``""`` when there is). Each way a dump goes missing gets its own
        sentence, because the log line that reports it is the only record of
        which one happened (claunch-qc7oq: six recoveries on one board all
        said "not taken", and nothing told a SIGQUIT that was never sent from
        one that was sent and answered by nothing).

        Two sources, in this order:

        1. **A /proc snapshot of the serve's group** (:func:`_proc_snapshot`)
           -- read FIRST, because SIGQUIT makes Go print and exit, and the
           process the snapshot describes would be gone.
        2. **The goroutine dump** SIGQUIT makes ``bd`` write to stderr, which
           the drain keeps in the serve log.

        Either one alone is still written: a snapshot with no dump says where
        the threads were waiting, and that is what the stall's own issue
        (claunch-dbrdd) has had none of.
        """
        logfile = log_path(beads_dir)
        try:
            snap = self._snapshot(pid, pgid or pid) or ""
        except Exception as exc:  # noqa: BLE001 -- evidence, never a blocker
            snap = f"(process snapshot failed: {exc!r})\n"
        try:
            before = logfile.stat().st_size
        except OSError:
            before = 0
        text, why = "", ""
        try:
            sent = self._send_quit(pid)
        except OSError as exc:
            sent, why = False, f"signalling pid {pid} failed: {exc}"
        if not sent and not why:
            why = _quit_refusal(pid, self._binary)
        if sent:
            now = self._clock()
            deadline = now + WEDGE_DUMP_WAIT
            changed_at = now
            while True:
                seen = _log_tail_since(logfile, before)
                now = self._clock()
                if seen != text:
                    text, changed_at = seen, now
                # Done when the dump has started and then stopped growing (Go
                # exits after writing it), or when the wait is used up.
                if ("goroutine" in text and now - changed_at >= WEDGE_DUMP_QUIET) \
                        or now >= deadline:
                    break
                self._sleep(0.05)
            if not text.strip():
                why = (f"SIGQUIT sent to pid {pid}; nothing reached {logfile} "
                       f"within {WEDGE_DUMP_WAIT:g}s")
            elif "goroutine" not in text:
                why = (f"SIGQUIT sent to pid {pid}; the log grew by "
                       f"{len(text)} chars with no goroutine line")
        body = ""
        if snap.strip():
            body += "# process snapshot (before SIGQUIT)\n" + snap
            if not body.endswith("\n"):
                body += "\n"
        if text.strip():
            body += ("\n# serve log after SIGQUIT\n" if body else "") + text
        if not body.strip():
            return None, why
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target = Path(beads_dir) / f"{WEDGE_DUMP_PREFIX}{stamp}.txt"
        try:
            # ``newline=""``: the text came from ``_log_tail_since`` as the
            # log's own bytes decoded, so it already carries the log's line
            # endings. ``write_text``'s default translation would turn every
            # ``\n`` of an existing ``\r\n`` into another ``\r\n`` on Windows
            # and the dump would hold ``\r\r\n`` (claunch-67um8).
            target.write_text(body[:WEDGE_DUMP_MAX_BYTES], encoding="utf-8",
                              newline="")
            old = sorted(Path(beads_dir).glob(WEDGE_DUMP_PREFIX + "*.txt"))
            for stale in old[:-WEDGE_DUMP_KEEP]:
                with contextlib.suppress(OSError):
                    stale.unlink()
        except OSError as exc:
            log.warning("bd serve: cannot write the thread dump %s: %s", target, exc)
            return None, (why + "; " if why else "") + f"cannot write {target}: {exc}"
        return target, why

    def adopt(
        self, board: str, ref: beads_db.BoardRef, url: Optional[str] = None,
    ) -> ServeState:
        """Report — and remember — a serve this daemon did not start.

        The case is D3's: the operator runs ``bd serve`` themselves and gives
        the address. Nothing is spawned and nothing is written here; the
        address is DIALED, and ``running`` means "it answered just now". A
        serve this daemon cannot see answering is ``failed`` with the address
        in ``detail``, which is the honest answer for a URL typed into a
        settings file.

        ``url`` is the address to test; without it the one already stored is
        used. The caller checks the state before storing a new address, so a
        dead one never reaches the file.
        """
        beads_dir = Path(ref.db).parent
        with self._lock:
            self._dirs[board] = beads_dir
        target = (url or beads_db.bd_serve_url(board) or "").strip()
        if not target:
            state = ServeState(
                board=board, state="stopped", detail="no address is set")
        elif self._dial(target):
            record = read_record(beads_dir, board, dial=lambda _u: True) or {}
            if str(record.get("url") or "") != target:
                # A record for ANOTHER address describes a different serve;
                # its pid must not be attributed to this one.
                record = {}
            state = ServeState(
                board=board, state="running", url=target,
                pid=record.get("pid"), pgid=record.get("pgid"),
                detail="address given in the setting; nothing was started here",
                started_at=record.get("started_at"),
            )
            # An operator's own serve is read, never owned (claunch-szrmi):
            # the stop and the stuck-serve recovery leave it alone. A board
            # whose serve this manager already holds keeps it.
            with self._lock:
                if board not in self._procs and board not in self._adopted:
                    self._external[board] = "address given in the setting"
                self._last_used[board] = self._clock()
                self._idle_stopped.discard(board)
        else:
            state = ServeState(
                board=board, state="failed", url=target,
                detail=f"nothing answers at {target}")
        self._remember(state)
        return state

    # -- external serves (claunch-szrmi) ---------------------------------- #
    def _judge(self, record: dict, beads_dir: Path) -> str:
        """Why the serve ``record`` names is not this daemon's; ``""`` if it is.

        A check that raised is a check that did not pass: "cannot tell" must
        never become ownership, because ownership is what a stop kills.
        """
        try:
            return str(self._identity(record, beads_dir) or "")
        except Exception as exc:                    # noqa: BLE001
            return f"its identity could not be checked: {exc}"

    def _mark_external(self, board: str, url: str, why: str, *,
                       started_at=None) -> ServeState:
        """Record ``board``'s answering serve as somebody else's, read-only."""
        state = ServeState(
            board=board, state="running", url=url, pid=None, pgid=None,
            detail=(f"reading a serve this daemon does not own ({why}); "
                    "it is never stopped or signalled here"),
            started_at=str(started_at) if started_at else None,
        )
        with self._lock:
            self._external[board] = why
            self._adopted.discard(board)
            self._released.discard(board)
        self._remember(state)
        log.warning("bd serve: board %s: %s answers but is not this daemon's "
                    "serve (%s); reading it, not adopting it", board, url, why)
        return state

    def _recheck_external(self, board: str) -> Optional[ServeState]:
        """Look again at ``board``'s external serve; ``None`` once released.

        * It no longer answers: the mark is dropped (``None``) and the caller
          serves the board as usual. Nothing is signalled -- a process that
          does not answer is not ours to kill, and its pid may be reused.
        * It answers and its record now passes the check (the daemon that
          owned it has exited since, e.g. a restart whose old daemon was
          still alive at this one's boot): it is adopted.
        * Otherwise it stays external and its state is returned unchanged.
        """
        with self._lock:
            why = self._external.get(board)
            beads_dir = self._dirs.get(board)
            state = self._states.get(board)
        if why is None:
            return None
        url = (state.url if state is not None else "") or ""
        if not url or not self._dial(url):
            with self._lock:
                self._external.pop(board, None)
                self._released.add(board)
                # Not "running" any more, so the start that follows serves
                # the board instead of answering this stale state.
                self._states[board] = ServeState(
                    board=board, state="stopped",
                    detail=f"the external serve at {url or '?'} stopped answering")
            log.info("bd serve: board %s: the external serve at %s no longer "
                     "answers; serving the board again", board, url or "?")
            return None
        record = (read_record(beads_dir, board, dial=_always_ready)
                  if beads_dir is not None else None)
        if (record is not None and str(record.get("url") or "") == url
                and not self._judge(record, beads_dir)):
            adopted = ServeState(
                board=board, state="running", url=url,
                pid=int(record["pid"]), pgid=int(record["pgid"]),
                detail="adopted a serve that was already answering",
                started_at=str(record["started_at"]),
            )
            with self._lock:
                self._external.pop(board, None)
                self._released.discard(board)
                self._adopted.add(board)
                self._last_used[board] = self._clock()
                self._idle_stopped.discard(board)
            self._remember(adopted)
            log.info("bd serve: board %s: the serve at %s now passes the "
                     "identity check; adopted", board, url)
            return adopted
        with self._lock:
            current = self._states.get(board)
        return ServeState(**(current or state).__dict__)

    # -- internals -------------------------------------------------------- #
    def _await_address(self, proc: subprocess.Popen) -> str:
        """The URL ``proc`` printed, after dialling it and getting a 200.

        stdout is read on a thread: the pipe must keep draining or the child
        blocks on a full buffer while we wait. The FIRST line naming an
        ``http://`` address wins; anything before it (warnings about file
        permissions, the notice about a re-picked dolt port) is logged and
        skipped.
        """
        lines: "queue.Queue[Optional[str]]" = queue.Queue()

        def pump() -> None:
            stream = getattr(proc, "stdout", None)
            if stream is None:
                lines.put(None)
                return
            try:
                for line in stream:
                    lines.put(line)
            except (OSError, ValueError):
                pass
            finally:
                lines.put(None)

        threading.Thread(target=pump, name="bd-serve-out", daemon=True).start()
        deadline = self._clock() + self._ready_timeout
        candidate: Optional[str] = None
        while self._clock() < deadline:
            if candidate is not None and self._dial(candidate):
                # The address is dialled AGAIN even when it came from the
                # line we just read: stdout is not a contract, and a serve
                # that is still opening its store answers nothing yet. A
                # retry each turn is what lets a slow start succeed without a
                # second line to react to.
                return candidate
            if proc.poll() is not None and candidate is None:
                raise ServeError(self._exit_reason(proc))
            try:
                line = lines.get(timeout=POLL)
            except queue.Empty:
                continue
            if line is None:
                if candidate is None:
                    raise ServeError(self._exit_reason(proc))
                break
            text = line.strip()
            if candidate is None:
                found = _address_in(text)
                if found is None:
                    if text:
                        log.debug("bd serve: %s", text)
                    continue
                candidate = found
            self._sleep(0.05)
        if candidate is not None:
            raise ServeError(
                f"bd serve printed {candidate} but it never answered "
                f"{READY_PATH} within {self._ready_timeout:.0f}s")
        raise ServeError(
            f"bd serve did not print an address within "
            f"{self._ready_timeout:.0f}s")

    def _drain(self, board: str, beads_dir: Path,
               proc: subprocess.Popen) -> Optional[ServeDrain]:
        """Start reading ``proc``'s stderr now, and remember the reader.

        ``spawn`` may hand back a double whose ``stderr`` is a plain string
        (a test) rather than a pipe; there is nothing to drain then, and the
        string is left for :meth:`_exit_reason`.
        """
        stream = getattr(proc, "stderr", None)
        if stream is None or isinstance(stream, (str, bytes)):
            return None
        drain = ServeDrain(stream, log_path(beads_dir)).start()
        drain.proc = proc
        with self._lock:
            previous = self._drains.get(board)
            self._drains[board] = drain
        if previous is not None and previous is not drain:
            previous.close()
        return drain

    def _close_drain(self, board: str) -> None:
        with self._lock:
            drain = self._drains.pop(board, None)
        if drain is not None:
            drain.close()

    def _exit_reason(self, proc: subprocess.Popen) -> str:
        """Upstream's own words for a serve that died, or its exit code.

        A board on the embedded Dolt backend exits 1 with
        ``operation "serve" not supported by the embedded-dolt backend``, and
        that sentence is the whole value of the failure: it names the change
        the operator has to make. Reported as-is rather than folded into
        "failed".

        **The lines come from the drain when there is one.** The pipe is read
        continuously now (:class:`ServeDrain`), so reading it here would race
        that thread and usually get nothing — the sentence the operator needs
        has already been consumed.
        """
        code = proc.poll()
        stderr = ""
        drain = None
        with self._lock:
            for candidate in self._drains.values():
                if candidate.proc is proc:
                    drain = candidate
                    break
        if drain is not None:
            # The child has exited, so its pipe reaches EOF and the reader
            # finishes on its own — but this call may arrive first. Wait for
            # it (bounded) rather than reading a list that is still filling.
            drain.close(timeout=max(1.0, POLL * 20))
            said = [text.strip() for text in drain.lines
                    if text.strip().lower().startswith("error:")]
            detail = said[0] if said else ""
            head = (f"bd serve exited ({code})" if code is not None
                    else "bd serve exited")
            return f"{head}: {detail}" if detail else head
        stream = getattr(proc, "stderr", None)
        if isinstance(stream, str):
            # A test double, or a pipe already drained by someone else.
            stderr = stream
        elif stream is not None:
            with contextlib.suppress(OSError, ValueError):
                stderr = (stream.read() or "")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", "replace")
        said = [line.strip() for line in str(stderr).splitlines()
                if line.strip().lower().startswith("error:")]
        detail = said[0] if said else ""
        head = f"bd serve exited ({code})" if code is not None else "bd serve exited"
        return f"{head}: {detail}" if detail else head

    def _kill(self, proc: subprocess.Popen) -> None:
        """Stop one child and, on POSIX, the group it leads.

        The group signal is sent ONLY when the process is its own group's
        leader (``pgid == pid``), which is what ``start_new_session`` makes it.
        Anything else means the number is not ours to signal — a process that
        has already exited frees its pid for reuse, and killing "whatever
        group that pid belongs to now" is how a stop takes out a stranger.
        """
        pgid = _pgid_of(proc)
        if proc.poll() is None and pgid and pgid == proc.pid:
            self._kill_group(pgid)
        if proc.poll() is None:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                proc.kill()
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            proc.wait(timeout=STOP_GRACE)

    def _kill_group(self, pgid: int) -> None:
        """SIGTERM the group, then SIGKILL it if it is still there."""
        self._killpg(pgid)

    def _remember(self, state: ServeState) -> None:
        with self._lock:
            self._states[state.board] = state

    def _fail(self, board: str, detail: str) -> ServeState:
        state = ServeState(board=board, state="failed", detail=detail)
        self._remember(state)
        log.warning("bd serve: board %s failed: %s", board, detail)
        return state


#: Seconds between idle passes for the bd serve idle clock.
IDLE_INTERVAL = 60.0


def idle_threshold_seconds(cfg: Optional[dict] = None) -> float:
    """The configured idle threshold for bd serves in seconds; 0 means off."""
    cfg = store.daemon_config() if cfg is None else cfg
    try:
        minutes = float(cfg.get("bd_serve_idle_minutes") or 0)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, minutes * 60.0)


class IdleClock:
    """Runs :meth:`ServeManager.idle_sweep` every :data:`IDLE_INTERVAL` seconds.

    The threshold is read from ``daemon.bd_serve_idle_minutes`` on every
    pass, like :class:`daemon.hold.HoldClock`, so an operator's change applies
    without a restart; 0 turns the idle stop off.
    """

    def __init__(
        self,
        manager: ServeManager,
        *,
        interval: float = IDLE_INTERVAL,
        config: Callable[[], dict] = store.daemon_config,
    ) -> None:
        self.manager = manager
        self.interval = interval
        self.config = config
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

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            try:
                threshold = idle_threshold_seconds(self.config())
                if threshold <= 0:
                    continue
                await asyncio.to_thread(
                    self.manager.idle_sweep, threshold, time.monotonic())
            except Exception:  # noqa: BLE001 -- the clock outlives a bad pass
                log.exception("bd serve idle pass failed")


def kill_process_group(
    pgid: int,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    grace: float = STOP_GRACE,
) -> bool:
    """Stop process group ``pgid``: SIGTERM, wait, then SIGKILL; ``True`` if
    the group is gone afterwards.

    **The group, not the pid.** ``bd serve`` starts a ``bd db-proxy-child``,
    and a SIGKILL of the parent leaves that child holding the store open
    (claunch-qdceu measured exactly this). The costly failure is not the
    leftover process but the NEXT start: it finds the store locked by a child
    nothing names.

    SIGTERM first: ``bd`` closes its store on it, while a SIGKILL leaves a
    Dolt journal for the next start to replay.

    ``False`` means the group outlived both signals — the caller reports it
    rather than pretending the stop worked.
    """
    if pgid <= 0:
        return True
    if os.name == "nt":  # pragma: no cover -- Windows only
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pgid)],
                capture_output=True, timeout=grace + 5)
        return True
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 1.0)):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return True
        except OSError as exc:
            log.warning("bd serve: cannot signal group %s: %s", pgid, exc)
            return False
        deadline = clock() + wait
        while clock() < deadline:
            if not _group_alive(pgid):
                return True
            sleep(0.05)
    return not _group_alive(pgid)


def _send_quit_to_serve(pid: int, binary: str) -> bool:
    """SIGQUIT ``pid`` when it is ``<binary> serve``; ``False`` when it is not
    (or cannot be read, or the platform has no SIGQUIT), so nothing else's pid
    is ever signalled."""
    sig = getattr(signal, "SIGQUIT", None)
    if sig is None or pid <= 0:
        return False
    argv = _proc_cmdline(pid)
    if not argv or not _is_bd_serve(argv, binary):
        return False
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        return False
    return True


def _quit_refusal(pid: int, binary: str) -> str:
    """Why :func:`_send_quit_to_serve` did not signal ``pid``, in one line.

    The line names what was read, so a log that says the signal was refused
    also says what the pid turned out to be (claunch-qc7oq).
    """
    if getattr(signal, "SIGQUIT", None) is None:
        return "SIGQUIT not sent: this platform has no SIGQUIT"
    if pid <= 0:
        return f"SIGQUIT not sent: no pid ({pid})"
    argv = _proc_cmdline(pid)
    if not argv:
        return f"SIGQUIT not sent: pid {pid} has no readable command line (gone?)"
    if not _is_bd_serve(argv, binary):
        return (f"SIGQUIT not sent: pid {pid} is not '{os.path.basename(binary)} "
                f"serve' (cmdline {' '.join(argv)[:300]!r})")
    return f"SIGQUIT not sent to pid {pid}"


def _proc_snapshot(pid: int, pgid: int, binary: str, *,
                   budget: float = WEDGE_SNAPSHOT_BUDGET,
                   clock: Callable[[], float] = time.monotonic) -> str:
    """What ``/proc`` says about a stuck serve's process group, as text.

    For each process of group ``pgid`` (the serve and its ``bd
    db-proxy-child``): its command line, the signal masks from ``status``
    (whether ``bd`` catches SIGQUIT itself is one of the questions a missing
    dump raises), and per thread its state and the kernel function it waits
    in (``wchan``); then the TCP states of the sockets it holds. Every read
    is world-readable for a process of the same user; nothing here needs
    root, signals anything, or writes.

    Bounded twice: it stops reading after ``budget`` seconds and keeps at most
    :data:`WEDGE_SNAPSHOT_MAX_BYTES`. "" where there is no ``/proc`` (Windows,
    macOS) or the pid is not the serve -- a pid reused by something else is
    not described (claunch-qc7oq).
    """
    if not os.path.isdir("/proc"):
        return ""
    argv = _proc_cmdline(pid)
    if not argv or not _looks_like_serve(argv, binary):
        return ""
    deadline = clock() + budget
    out: list = []
    size = 0

    def put(line: str) -> bool:
        nonlocal size
        if size >= WEDGE_SNAPSHOT_MAX_BYTES:
            return False
        out.append(line)
        size += len(line) + 1
        return True

    members = [pid]
    for other in _proc_pids():
        if clock() >= deadline:
            put("(snapshot budget used up while listing the group)")
            break
        if other == pid:
            continue
        stat = _proc_stat(other)
        if stat is not None and stat[1] == pgid:
            members.append(other)
    put(f"group {pgid}: pids {' '.join(str(m) for m in members)}")
    inodes: Dict[str, int] = {}
    for member in members:
        if clock() >= deadline:
            put("(snapshot budget used up)")
            break
        cmd = _proc_cmdline(member) or []
        put(f"\npid {member}: {' '.join(cmd)[:300]}")
        status = _read_small(f"/proc/{member}/status")
        for line in status.splitlines():
            if line.split(":", 1)[0] in ("State", "Threads", "SigBlk", "SigIgn",
                                         "SigCgt", "VmRSS"):
                put("  " + line.strip())
        try:
            tids = sorted(int(t) for t in os.listdir(f"/proc/{member}/task")
                          if t.isdigit())
        except OSError:
            tids = []
        for tid in tids:
            if clock() >= deadline:
                put("  (snapshot budget used up in the thread list)")
                break
            stat = _read_small(f"/proc/{member}/task/{tid}/stat")
            state = stat[stat.rindex(")") + 2:].split(" ", 1)[0] if ")" in stat else "?"
            wchan = _read_small(f"/proc/{member}/task/{tid}/wchan").strip() or "-"
            if not put(f"  thread {tid}: state {state} wchan {wchan}"):
                break
        try:
            fds = os.listdir(f"/proc/{member}/fd")
        except OSError:
            fds = []
        put(f"  fds {len(fds)}")
        for fd in fds:
            try:
                target = os.readlink(f"/proc/{member}/fd/{fd}")
            except OSError:
                continue
            if target.startswith("socket:["):
                inodes[target[8:-1]] = member
    if inodes and clock() < deadline:
        states: Dict[str, int] = {}
        for table in ("tcp", "tcp6"):
            for line in _read_small(f"/proc/{pid}/net/{table}").splitlines()[1:]:
                parts = line.split()
                if len(parts) > 9 and parts[9] in inodes:
                    name = _TCP_STATES.get(parts[3], parts[3])
                    states[name] = states.get(name, 0) + 1
        put("\ntcp sockets held: " + (", ".join(
            f"{k} {v}" for k, v in sorted(states.items())) or "none"))
    text = "\n".join(out) + "\n"
    return text[:WEDGE_SNAPSHOT_MAX_BYTES]


#: ``/proc/net/tcp`` state codes, by their kernel names.
_TCP_STATES = {
    "01": "ESTABLISHED", "02": "SYN_SENT", "03": "SYN_RECV", "04": "FIN_WAIT1",
    "05": "FIN_WAIT2", "06": "TIME_WAIT", "07": "CLOSE", "08": "CLOSE_WAIT",
    "09": "LAST_ACK", "0A": "LISTEN", "0B": "CLOSING",
}


def _read_small(path: str, limit: int = 16384) -> str:
    """At most ``limit`` bytes of a ``/proc`` file as text; "" if unread."""
    try:
        with open(path, "rb") as fh:
            return fh.read(limit).decode("utf-8", "replace")
    except OSError:
        return ""


def _looks_like_serve(argv, binary: str) -> bool:
    """Whether ``argv`` is a ``bd serve`` worth describing: what
    :func:`_is_bd_serve` accepts, or any argument named after the binary
    followed somewhere by ``serve`` (a wrapper such as ``node .../bd.js
    serve``). Looser than the signal check on purpose -- reading /proc
    changes nothing, signalling does."""
    if _is_bd_serve(argv, binary):
        return True
    name = os.path.basename(binary)
    names = [os.path.basename(a) for a in argv]
    return "serve" in argv and any(
        n == name or n.startswith(name + ".") for n in names)


def _log_tail_since(path: Path, offset: int) -> str:
    """The text of ``path`` from byte ``offset`` on; the whole file when it is
    shorter than ``offset`` (the drain rotated it meanwhile)."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            fh.seek(offset if size >= offset else 0)
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _group_alive(pgid: int) -> bool:
    """Whether any process in group ``pgid`` is still RUNNING.

    A ZOMBIE does not count. ``os.killpg(pgid, 0)`` says a zombie is there —
    it is a process until its parent reaps it — and a stop that waited for
    that would report failure for a kill that worked. The manager reaps what
    it spawned (``proc.wait``), and for an ADOPTED serve nobody here can, so
    this reads the state instead of inferring it from the pid being gone.
    """
    if not os.path.isdir("/proc"):
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, OSError):
            return False
        return True
    try:
        entries = os.listdir("/proc")
    except OSError:
        return True
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", encoding="utf-8") as handle:
                stat_line = handle.read()
        except OSError:
            continue
        # ``pid (comm) state ppid pgrp ...`` — comm may hold spaces and
        # parentheses, so split after the LAST ')'.
        try:
            fields = stat_line.rsplit(")", 1)[1].split()
            state, pgrp = fields[0], int(fields[2])
        except (IndexError, ValueError):
            continue
        if pgrp == pgid and state != "Z":
            return True
    return False


def _always_ready(_url: str) -> bool:
    """A dial that answers yes, for the STOP path only.

    Stopping must not depend on the serve still being ready: a serve that is
    up but whose database went away is exactly the one an operator turns off,
    and refusing to read its record would leave the process running with no
    way to name its group.
    """
    return True


def _address_in(text: str) -> Optional[str]:
    """The ``http://host:port`` a ``bd serve`` line announces, if any."""
    marker = "http://"
    start = text.find(marker)
    if start < 0:
        return None
    rest = text[start:]
    end = len(rest)
    for stop in (" ", "\t", "\n", ",", ")"):
        found = rest.find(stop)
        if 0 <= found < end:
            end = found
    url = rest[:end].rstrip("/")
    return url if url.count(":") >= 2 else None


def _pgid_of(proc: subprocess.Popen) -> int:
    """The process group ``proc`` leads (its own pid, since it was started
    with ``start_new_session``), or 0 when it cannot be read."""
    if os.name == "nt":  # pragma: no cover -- no process groups to read
        return proc.pid
    try:
        return os.getpgid(proc.pid)
    except (OSError, AttributeError):
        return 0


def _popen_serve(argv: list, cwd: str, extra_env: dict) -> subprocess.Popen:
    """Start ``bd serve`` as a CHILD OF ITS OWN GROUP.

    ``start_new_session`` (POSIX) and ``CREATE_NEW_PROCESS_GROUP`` (Windows)
    are what make a group kill possible: ``bd serve`` starts a
    ``bd db-proxy-child``, and killing the parent alone leaves that child
    holding the store open.

    ``bd`` is run with its stdout/stderr piped — the address is on stdout —
    and with stdin closed, so it can never wait on a terminal.

    **Both pipes must be read for the child's whole life.** Whoever writes a
    pipe blocks once its buffer fills (about 64 KB). stdout is read by
    :meth:`ServeManager._await_address` only until the address appears, and
    stderr by :meth:`ServeManager._drain` for as long as the child runs; a
    child whose stderr nobody reads stops inside ``write()`` and answers
    nothing (claunch-k4trz).
    """
    env = dict(os.environ)
    env.update(extra_env or {})
    kwargs: dict = {
        "cwd": cwd,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "bufsize": 1,
        "env": env,
    }
    if os.name == "nt":  # pragma: no cover -- Windows only
        kwargs["creationflags"] = getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(argv, **kwargs)


# --------------------------------------------------------------------------- #
# boot
# --------------------------------------------------------------------------- #
class ServePauser:
    """The daemon's :class:`~claude_launcher.beads_gate.Pauser`.

    Pauses every board this daemon is configured to serve and has running —
    the ones it spawned AND the ones it adopted, because an adopted serve
    holds the same gate and this daemon is what knows about it. A board whose
    serve already failed or stopped is left out of the token: resuming it
    would start something the operator is not using.

    ``drain`` is optional and is the second half of the livelock fix
    (claunch-7wrri addendum): the daemon's own board calls are stopped from
    starting while the window is open. It is a
    :class:`~claude_launcher.beads_gate.BoardDrain`, driven from a thread by
    ``asyncio.run_coroutine_threadsafe`` against the loop that owns it.
    """

    def __init__(self, manager: ServeManager, *,
                 boards: Optional[Callable[[], List[beads_db.BoardRef]]] = None,
                 drain: Optional["object"] = None,
                 loop=None) -> None:
        self._manager = manager
        #: ``() -> refs`` naming the boards to consider; injected so a test
        #: never reads the real settings file.
        self._boards = boards or self._configured
        self._drain = drain
        self._loop = loop
        #: What :meth:`pause_all` got from draining the daemon's own reads
        #: (``True`` when nothing was in flight, ``False`` on timeout). Read
        #: by the caller that builds the init window's output.
        self.drained: Optional[bool] = None

    @staticmethod
    def _configured() -> List[beads_db.BoardRef]:
        refs: List[beads_db.BoardRef] = []
        for row in beads_db.listing():
            if not row.get("db"):
                continue
            refs.append(beads_db.BoardRef(
                name=row["board"], db=row["db"], root=row["root"],
                workspace=row.get("workspace", ""),
                configured=bool(row.get("configured")),
            ))
        return refs

    def pause_all(self, token=None):
        """Pause every running serve and close the drain; a PARTIAL pause is
        undone here before the error leaves.

        ``token`` is filled in place when given -- the caller holds it across
        the window, so the boards stopped before a raise are reachable even
        though the raise carries nothing.

        ``run_init`` now calls this inside its ``try``, so a failure is
        resumed -- but only from a token it was handed. Nothing was handed
        back when the raise happened, so this method is the one place that
        knows which serves it stopped before the failure. Rolling them back
        here is what makes the promise true on that path; leaving it to the
        caller would need the token delivered by a raise.
        """
        from .. import beads_gate

        paused = token if token is not None else beads_gate.Paused()
        try:
            for ref in self._boards():
                board = ref.name
                if is_real_board(Path(ref.db).parent):
                    # The gate init pauses the serves so its sweep can run.
                    # A test daemon walking the registry must not pause a REAL
                    # board on behalf of a sweep that is not touching it —
                    # the same rule ``stop_all`` follows, in a second place
                    # that reaches ``pause`` (claunch-k4trz).
                    log.info("bd serve: not pausing real board %s", board)
                    continue
                url = beads_db.bd_serve_url(board)
                if not url:
                    continue
                state = self._manager.state(board)
                if state.state not in ("running", "starting"):
                    continue
                # Recorded BEFORE the pause: if ``pause`` raises halfway, this
                # board is on the list and the rollback below tries it too.
                paused.boards.append(board)
                paused.urls[board] = url
                self._manager.pause(board)
            if self._drain is not None:
                self.drained = self._await(self._drain.close())
                if not self.drained:
                    paused.why = (
                        "some board reads were still running when the window "
                        "opened; the retry covers them")
        except BaseException:
            log.warning(
                "bd serve: pausing for an init failed after stopping %s; "
                "starting them again", ", ".join(paused.boards) or "nothing")
            with contextlib.suppress(Exception):
                self.resume(paused)
            raise
        return paused

    def resume(self, token) -> None:
        try:
            for board in token.boards:
                self._manager.resume(board)
        finally:
            if self._drain is not None:
                self._drain.reopen()

    def _await(self, coro) -> bool:
        """Run ``coro`` on the daemon's loop from this (a worker) thread."""
        import asyncio

        if self._loop is None:
            return asyncio.run(coro)
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result()


def status_rows(
    manager: ServeManager,
    rows,
    *,
    dial: Optional[Callable[[str], tuple]] = None,
) -> list:
    """One status row per board: what its serve is doing AND whether it answers.

    The manager alone cannot answer this. It knows what it spawned; a serve
    that is alive and wedged looks exactly like a healthy one from there —
    that is the whole defect this round exists for. So the rows carry the
    answer as well as the intent, and the answer comes from a readiness dial.

    ``dial`` is injected for the same reason the manager's is: a test must not
    open a socket. The shipped value is :func:`probe`.

    A board that is not served here, or whose serve never got as far as an
    address, keeps ``health: unknown`` rather than inventing one: "nothing was
    tried" and "we tried and it failed" are different rows.
    """
    probe_fn = dial or probe
    out = []
    for row in rows or []:
        board = row.get("board") if isinstance(row, dict) else getattr(row, "board", "")
        if not board:
            continue
        state = manager.state(board).to_dict()
        url = state.get("url") or ""
        if state["state"] in ("running", "starting") and url:
            ready, latency = probe_fn(url)
            if ready:
                state["health"] = (HEALTH_SLOW if latency is not None
                                   and latency >= SLOW_MS else HEALTH_READY)
                state["latency_ms"] = latency
            else:
                state["health"] = HEALTH_NOT_ANSWERING
        out.append(state)
    return out


def serve_if_servable(manager: ServeManager, ref: beads_db.BoardRef) -> Optional[ServeState]:
    """Start ``ref``'s serve if its storage mode allows one; record the address.

    The one rule, in one place, for every caller that ADDS a board: boot
    (:func:`bootstrap`) and the settings page's setup route. A board that is
    not server-mode is left alone — an embedded board has no serve to give —
    and ``None`` says so.

    Returns the state, or ``None`` when nothing was started.
    """
    beads_dir = Path(ref.db).parent
    if not servable(beads_dir):
        return None
    with contextlib.suppress(Exception):
        state = manager.start(ref.name, ref)
        if state.state == "running" and state.url:
            with contextlib.suppress(Exception):
                beads_db.set_bd_serve(ref.name, state.url)
        return state
    return None


def reap_orphans(
    board_root: Optional[Path] = None,
    *,
    kill_group: Optional[Callable[[int], bool]] = None,
    binary: Optional[str] = None,
) -> list:
    """Stop the serves a DEAD daemon left behind, and drop their records.

    :meth:`ServeManager.stop_all` covers every shutdown that goes through the
    daemon's own teardown. It cannot cover the one that does not: a daemon
    killed with SIGKILL never runs a teardown, and its children — session
    leaders by construction — keep their boards' stores open forever. Nothing
    else notices, because the record on disk still names a pid and a live
    process, so the next daemon's :meth:`ServeManager.start` adopts it.

    **How an orphan is told apart from somebody else's serve.** The child is
    a session leader (``pgid == pid``), and its parent was the daemon that
    spawned it. When that daemon dies the child is re-parented — to init on a
    plain system, but just as often to a *subreaper* (measured: ``ppid = 276``
    on this machine's test tree), so "is the parent 1?" recognises nothing
    while reading as if it does. The question asked instead is whether the
    parent is still a live daemon (:func:`_is_a_daemon`). A serve a LIVE
    daemon owns has that daemon as its parent and is left alone — which is the
    case that matters: two daemons on one machine, only one of them died.

    Only records discovered here are touched. A board served by an operator's
    own ``bd serve`` (the ``addr`` route) has a record too, but its process is
    not a session leader this module created, so it does not qualify.

    **Whose serve it is, beyond the parent.** The record is matched to the
    process before anything is signalled (:func:`_not_the_recorded_serve`):
    the process group, the kernel start time against the record's
    ``proc_start`` (or, for an older record, against ``started_at``) so a
    reused pid is never mistaken for the serve, the command line
    (``<bd> serve``), and the working directory when it can be read. A check
    that cannot be read refuses.

    ``kill_group`` is injected for the same reason the manager's is: a test
    must never signal a pid it read off the machine.
    """
    from .. import beads_db

    killer = kill_group or kill_process_group
    binary = binary or cli_beads.BINARY
    reaped = []
    try:
        rows = beads_db.listing(board_root)
    except Exception as exc:                        # noqa: BLE001
        log.warning("bd serve: cannot read the board registry to reap: %s", exc)
        return reaped
    # One address file per DIRECTORY, whatever the registry calls it: two
    # names on one ``.beads`` are one record, and the record may name either
    # of them (claunch-i852j).
    dirs: Dict[str, dict] = {}
    for row in rows:
        db = row.get("db")
        if not db or row.get("transport") == "remote":
            continue
        beads_dir = Path(db).parent
        key = _resolved(beads_dir)
        entry = dirs.setdefault(key, {"dir": beads_dir, "boards": set()})
        entry["boards"].add(str(row.get("board") or ""))
        # The retired alias (claunch-58gv7). An older daemon could have written
        # this directory's record under ``claunch-default`` while that name was
        # pinned to the same store; the listing no longer has a row for it, so
        # without this the record would be refused as another board's and a
        # SIGKILLed daemon's serve would never be reaped. The identity checks
        # below (group, start time, command line, cwd) still decide.
        entry["boards"].add(beads_db.RETIRED_DEFAULT_BOARD)
    for key in sorted(dirs):
        beads_dir = dirs[key]["dir"]
        boards = dirs[key]["boards"]
        if is_real_board(beads_dir):
            # A real board's serve belongs to the real daemon. A test daemon
            # must not even look at it, let alone signal it.
            continue
        try:
            record = _record_naming(beads_dir, boards)
        except Exception as exc:                    # noqa: BLE001
            log.warning("bd serve: cannot read %s's record: %s", beads_dir, exc)
            continue
        if record is None:
            continue
        try:
            pgid = int(record.get("pgid") or 0)
            pid = int(record.get("pid") or 0)
        except (TypeError, ValueError):
            continue
        if pgid <= 0 or pid <= 0 or not _is_orphan_leader(pid, pgid):
            continue
        try:
            why = _not_the_recorded_serve(record, beads_dir, binary)
        except Exception as exc:                    # noqa: BLE001
            # A check that FAILED is a check that did not pass: this except
            # must never turn an unreadable answer into a kill.
            why = f"its identity could not be checked: {exc}"
        if why:
            log.info("bd serve: not reaping pid %s for board %s: %s",
                     pid, record.get("board"), why)
            continue
        killer(pgid)
        with contextlib.suppress(OSError):
            clear_record(beads_dir)
        log.info("bd serve: reaped an orphaned serve for board %s (pid %s)",
                 record.get("board"), pid)
        reaped.append({"board": record.get("board"), "pid": pid, "pgid": pgid})
    return reaped


def _resolved(path) -> str:
    """``path`` resolved for comparison; ``""`` for ``None``."""
    if path is None:
        return ""
    try:
        return os.path.normcase(str(Path(path).resolve()))
    except (OSError, RuntimeError):
        return os.path.normcase(os.path.abspath(str(path)))


def _record_naming(beads_dir: Path, boards) -> Optional[dict]:
    """The directory's record when it names one of ``boards``, else ``None``.

    :func:`read_record` asks about one board; the reaper asks about the
    directory, whose single record may name any of the registry's aliases for
    it. A record naming a board that is NOT registered at this directory is
    still refused -- that is a copied directory, and its pid is not ours.
    """
    for board in sorted(b for b in boards if b):
        with contextlib.suppress(Exception):
            record = read_record(beads_dir, board, dial=_always_ready)
            if record is not None:
                return record
    return None


def _proc_stat(pid: int) -> Optional[tuple]:
    """``(ppid, pgrp, starttime)`` from ``/proc/<pid>/stat``; ``None`` if unread."""
    if os.name == "nt":                             # pragma: no cover
        return None
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            data = fh.read().decode("utf-8", "replace")
        rest = data[data.rindex(")") + 1:].split()
        # fields after the name: state(0) ppid(1) pgrp(2) ... starttime(19)
        return int(rest[1]), int(rest[2]), int(rest[19])
    except (OSError, ValueError, IndexError):
        return None


def _proc_start(pid: int) -> Optional[int]:
    """``pid``'s start time in clock ticks since boot; ``None`` if unread."""
    stat = _proc_stat(pid)
    return None if stat is None else stat[2]


def _boot_time() -> Optional[float]:
    """The kernel's boot time (epoch seconds) from ``/proc/stat``."""
    try:
        with open("/proc/stat", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("btime "):
                    return float(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def _proc_cmdline(pid: int) -> Optional[list]:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    return [a for a in raw.decode("utf-8", "replace").split("\0") if a]


def _proc_cwd(pid: int) -> Optional[str]:
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return None


#: How far the process may have started AFTER the record's ``started_at`` and
#: still be the recorded serve (legacy records without ``proc_start``). The
#: record is written after the serve answered, so a genuine serve started
#: BEFORE it; the slack absorbs clock granularity (started_at is whole
#: seconds) and nothing more.
LEGACY_START_SLACK = 2.0


def _not_the_recorded_serve(record: dict, beads_dir: Path, binary: str) -> str:
    """Why the process the record names is NOT the serve it recorded; ``""``
    when every check passes.

    Every check that cannot be read answers a reason, so "cannot tell" never
    reaches the kill (claunch-i852j). The one exception is the working
    directory: measured on this machine, a sandboxed session reads another
    tree's ``/proc/<pid>/stat`` and ``cmdline`` but gets EACCES on ``cwd``,
    and refusing on that would stop the boot reap that works today. A cwd
    that IS readable and names another workspace refuses.
    """
    pid = int(record["pid"])
    stat = _proc_stat(pid)
    if stat is None:
        return "its /proc stat cannot be read"
    _ppid, pgrp, start_ticks = stat
    if pgrp != int(record["pgid"]):
        return f"its process group is {pgrp}, the record says {record['pgid']}"
    recorded = record.get("proc_start")
    if recorded not in (None, ""):
        try:
            if int(recorded) != start_ticks:
                return (f"it started at tick {start_ticks}, the record's serve "
                        f"at {recorded} (pid reused)")
        except (TypeError, ValueError):
            return f"the record's proc_start {recorded!r} is not a number"
    else:
        boot = _boot_time()
        try:
            ticks = os.sysconf("SC_CLK_TCK")
        except (ValueError, OSError, AttributeError):
            ticks = 0
        try:
            written = datetime.strptime(
                str(record["started_at"]), "%Y-%m-%dT%H:%M:%SZ"
            ).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            return f"the record's started_at {record['started_at']!r} cannot be read"
        if boot is None or not ticks:
            return "the process start time cannot be computed"
        began = boot + start_ticks / ticks
        if began > written + LEGACY_START_SLACK:
            return (f"it started {began - written:.0f}s after the record was "
                    f"written (pid reused)")
    argv = _proc_cmdline(pid)
    if not argv:
        return "its command line cannot be read"
    name = os.path.basename(binary)
    if not _is_bd_serve(argv, binary):
        return f"it is not `{name} serve`: {' '.join(argv)[:120]}"
    cwd = _proc_cwd(pid)
    if cwd is not None and _resolved(cwd) != _resolved(Path(beads_dir).parent):
        return f"it runs in {cwd}, not the board's workspace {Path(beads_dir).parent}"
    return ""


def _not_ours_to_adopt(record: dict, beads_dir: Path, binary: str) -> str:
    """Why :meth:`ServeManager.start` must not adopt the answering serve
    ``record`` names; ``""`` when it may (claunch-szrmi).

    Two questions, in order. Is the process the one the record wrote
    (:func:`_not_the_recorded_serve`: group, kernel start time, ``<bd> serve``,
    workspace)? And is it not another LIVE daemon's child? The second is the
    reaper's own test (:func:`_is_orphan_leader`) read the other way: a serve
    whose parent is a live claunch daemon other than this process belongs to
    that daemon, and adopting it would make this daemon's stop kill it. After
    a SIGKILLed restart the old daemon is gone, so its serves are orphans and
    pass. A parent that cannot be read does not refuse: the identity check
    already passed, and refusing on an unreadable ``/proc`` would turn every
    serve of this daemon's previous life into an external one.

    A platform with no ``/proc`` (Windows) cannot answer either question, and
    there the adopt stays as it was before this check: refusing would make
    every serve of this daemon's previous life external, and with no reaper
    on that platform nothing would ever stop it. The limit is the old one --
    on Windows an answering recorded serve is adopted unchecked.
    """
    if not _identity_readable():
        return ""
    why = _not_the_recorded_serve(record, beads_dir, binary)
    if why:
        return why
    ppid = _parent_ppid(int(record["pid"]))
    if ppid is not None and ppid != os.getpid() and _is_a_daemon(ppid):
        return f"its parent {ppid} is another live claunch daemon"
    return ""


def _identity_readable() -> bool:
    """Whether this platform has the ``/proc`` reads :func:`_not_ours_to_adopt`
    needs; a function so a test can stand in for the other platform."""
    return os.name != "nt"


def _parent_ppid(pid: int) -> Optional[int]:
    """``pid``'s parent pid from ``/proc``; ``None`` when it cannot be read."""
    if os.name == "nt":                             # pragma: no cover
        return None
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            data = fh.read().decode("utf-8", "replace")
    except OSError:
        return None
    # The command name is parenthesised and may contain spaces or ')'.
    try:
        rest = data[data.rindex(")") + 1:].split()
        return int(rest[1])
    except (ValueError, IndexError):
        return None


def _is_a_daemon(pid: int) -> bool:
    """Whether ``pid`` is a live claunch daemon — the thing that owns serves.

    Read from ``/proc/<pid>/cmdline`` rather than from bookkeeping: the child
    was spawned by whichever daemon ran ``bootstrap``, and that daemon's
    command line is the only durable record of it. An argv that names this
    package's ``daemon`` module is a daemon; anything else (a shell, a test
    runner, a subreaper) is not, and a serve parented by one of those has
    lost the daemon that started it.
    """
    if os.name == "nt":                             # pragma: no cover
        return False
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            raw = fh.read()
    except OSError:
        return False
    argv = [a for a in raw.decode("utf-8", "replace").split("\0") if a]
    joined = " ".join(argv)
    return "claude_launcher.daemon" in joined


def _is_orphan_leader(pid: int, pgid: int) -> bool:
    """Whether ``pid`` is a session leader whose spawning daemon is gone.

    ``False`` on any platform or read that cannot answer: "cannot tell" must
    never become "kill it". Windows has no ``/proc`` and no equivalent that is
    worth the risk, so the reaper is POSIX-only — the same shape as
    :func:`kill_process_group`, which also reports Windows success without a
    group signal.

    **The parent being ``1`` is not the test.** Measured on this machine, an
    orphan is re-parented to a *subreaper* (pid 276, the test runner's own
    tree), so a reaper that asked "is my parent init?" recognised nothing and
    would have reaped nothing while looking correct. The question that
    actually answers it is whether the parent is still a live daemon; when the
    spawner was this very process (an in-process daemon under pytest) the
    answer is yes and the child is left alone.
    """
    if os.name == "nt":                             # pragma: no cover
        return False
    if pid != pgid:
        # Not the leader of its own group: this module never spawned it, so
        # it is an operator's own `bd serve` and not ours to stop.
        return False
    ppid = _parent_ppid(pid)
    if ppid is None:
        return False
    if ppid == os.getpid():
        # Ours, spawned moments ago by the bootstrap doing this check.
        return False
    return not _is_a_daemon(ppid)


def _is_bd_serve(argv, binary: str) -> bool:
    """Whether ``argv`` is ``<binary> serve ...``: the binary itself, or the
    binary as a script run through its shebang (``<interpreter> <bd> serve``).
    The same reading :func:`_not_the_recorded_serve` uses."""
    name = os.path.basename(binary)
    return any(
        len(argv) > i + 1 and os.path.basename(argv[i]) == name
        and argv[i + 1] == "serve"
        for i in (0, 1)
    )


def _recorded_pids(board_root: Optional[Path] = None) -> set:
    """Every pid an address file of a registered local board names.

    Read straight from the file, without the board-name and readiness checks
    of :func:`read_record`: a stale record or one naming another board still
    says the pid was a serve somebody recorded, and the question here is only
    whether a record exists.
    """
    from .. import beads_db

    pids = set()
    for row in beads_db.listing(board_root):
        db = row.get("db")
        if not db or row.get("transport") == "remote":
            continue
        with contextlib.suppress(Exception):
            doc = json.loads(addr_path(Path(db).parent).read_text(encoding="utf-8"))
            pids.add(int(doc["pid"]))
    return pids


def _started_at_text(start_ticks: int) -> str:
    """A process start time (clock ticks since boot) as UTC ISO text, or
    ``tick <n>`` when the boot time or the tick rate cannot be read."""
    boot = _boot_time()
    try:
        hz = os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError, AttributeError):
        hz = 0
    if boot is None or not hz:
        return f"tick {start_ticks}"
    began = datetime.fromtimestamp(boot + start_ticks / hz, tz=timezone.utc)
    return began.strftime("%Y-%m-%dT%H:%M:%SZ")


def _proc_pids() -> list:
    """Every numeric entry of ``/proc``; empty where there is no ``/proc``."""
    try:
        return [int(e) for e in os.listdir("/proc") if e.isdigit()]
    except OSError:
        return []


def warn_unrecorded_serves(
    board_root: Optional[Path] = None,
    *,
    binary: Optional[str] = None,
    pids: Optional[Callable[[], list]] = None,
    own_pid: Optional[int] = None,
    known=(),
) -> list:
    """Log every ``bd serve`` that no address file records and no live daemon
    parents; signal none of them (claunch-4d3qx.1).

    :func:`reap_orphans` only knows serves from their records, so a serve
    without one -- a test's fake or real serve that outlived its pytest, an
    operator's own, the loser of a record overwrite -- is never looked at.
    This scan reports those, with the pid, the kernel start time and the
    command line, so the line alone tells a test's serve (its mark,
    ``tests/_proc_tree.SERVE_MARK``) from anyone else's. Killing them stays
    out: with no record there is nothing to check the process against, and
    the rule of :func:`reap_orphans` is that "cannot tell" never becomes a
    kill.

    A process is reported when all three hold: its command line is
    ``<bd> serve``, no registered board's address file names its pid, and
    its parent is neither this process (an in-process daemon's own child)
    nor a live claunch daemon (:func:`_is_a_daemon`). A read that fails
    leaves the process out. ``known`` adds pids to the recorded ones (the
    serves :func:`reap_orphans` has just signalled and unrecorded). ``pids``
    and ``own_pid`` are injected so a test decides which processes are looked
    at and who counts as the owner.
    """
    if os.name == "nt":                             # pragma: no cover
        return []
    binary = binary or cli_beads.BINARY
    own = os.getpid() if own_pid is None else own_pid
    try:
        recorded = _recorded_pids(board_root) | set(known)
    except Exception as exc:                        # noqa: BLE001
        # Without the records every serve would read as unrecorded.
        log.warning("bd serve: cannot read the board registry to look for "
                    "unrecorded serves: %s", exc)
        return []
    found = []
    for pid in (pids or _proc_pids)():
        if pid in recorded:
            continue
        argv = _proc_cmdline(pid)
        if not argv or not _is_bd_serve(argv, binary):
            continue
        stat = _proc_stat(pid)
        if stat is None:
            continue
        ppid, _pgrp, start_ticks = stat
        if ppid == own or _is_a_daemon(ppid):
            continue
        started = _started_at_text(start_ticks)
        cmdline = " ".join(argv)
        log.warning(
            "bd serve: unrecorded serve pid %s (started %s, parent %s), no "
            "address file names it and no daemon parents it; not stopped: %s",
            pid, started, ppid, cmdline[:400])
        found.append({"pid": pid, "ppid": ppid, "started": started,
                      "cmdline": cmdline})
    return found


def _board_mode(beads_dir: Path) -> str:
    """This board's storage mode, read the one way claunch reads it.

    :func:`beads_service.board_board_mode` is the canon (``metadata.json``'s
    ``dolt_mode`` plus ``config.yaml``'s ``dolt.shared-server``), and it
    already has its own rules for a half-written board. Nothing here second-
    guesses it: a board it cannot describe answers embedded, and this module
    then does not serve it, which is right — an embedded board has no
    ``bd serve`` to give.
    """
    from .. import beads_service

    try:
        return beads_service.board_board_mode(Path(beads_dir))
    except Exception:                               # noqa: BLE001
        # A board that cannot be read is not served. Failing here would stop
        # the rest of the boot, and one board's metadata is not the daemon's
        # business.
        return ""


def _answers(url: str) -> bool:
    """Whether anything answers ``url``'s readiness route — an OBSERVATION.

    Separated from :func:`dial_ready` only in name, so the call site reads as
    what it decides: "is somebody already serving this, whom I must not
    touch?" (D3's operator-run serve), not "may I use this address now?".
    """
    return dial_ready(url)


#: Boards a TEST must not serve. A daemon started under pytest resolves this
#: machine's real board registry (``beads_db.listing`` walks the registered
#: workspaces), and a real board is ``dolt_mode: server`` — so the boot's
#: retroactive serve starts a real ``bd serve`` on a real 1.4GB store, writes
#: that board's ``bd-serve.addr``, and leaves the child behind when the test
#: daemon goes away (measured: two orphaned children, one overwriting the
#: claunch board's address file — claunch-k4trz).
#:
#: The home has had exactly this protection for longer (``config.guard_home``
#: plus ``CLAUNCH_TEST_REAL_HOMES``): a test that resolves the developer's
#: real home raises instead of writing there. This is that same rule for
#: boards, which the home guard could not reach because a board lives in a
#: repository, not under the launcher home.
#:
#: The value is an ``os.pathsep`` list of ``.beads`` directories (or any
#: directory containing one). A trial daemon that finds a board under one of
#: them does not serve it and says why on the board's state. **Nothing in
#: production sets it** — an unset variable means "serve everything", which
#: is what the daemon has always done.
REAL_BOARDS_ENV = "CLAUNCH_TEST_REAL_BOARDS"


def real_board_dirs() -> tuple:
    """The board directories a test marked as this machine's real ones."""
    raw = os.environ.get(REAL_BOARDS_ENV, "")
    return tuple(
        os.path.normcase(os.path.abspath(p)) for p in raw.split(os.pathsep) if p
    )


def is_real_board(beads_dir) -> bool:
    """Whether ``beads_dir`` is one a test said it must not touch.

    Answered about the ``.beads`` directory itself and about the row above it,
    because the guard's list may name either the board directory or the
    workspace root it sits in — a registry row carries ``db``, whose parent is
    the ``.beads`` directory, while a caller holding a workspace root would
    name that.
    """
    real = real_board_dirs()
    if not real:
        return False
    here = os.path.normcase(os.path.abspath(Path(beads_dir)))
    candidates = {here, os.path.normcase(os.path.abspath(Path(beads_dir).parent))}
    return bool(candidates & set(real))


def servable(beads_dir: Path) -> bool:
    """Whether this board is one a serve can answer for: server mode only.

    ``mismatch`` is deliberately NOT served: its two files disagree about
    what ``bd`` will do, and starting a serve against a board in that state
    buys an error per read instead of an answer. The migration is what
    resolves it, and the status row says so.

    A board :func:`is_real_board` calls real is NOT served even when its mode
    allows one: under pytest, serving it is the defect (claunch-k4trz), not
    the feature.
    """
    if is_real_board(beads_dir):
        return False
    return _board_mode(beads_dir) == "server"


def bootstrap(manager: ServeManager, board_root: Optional[Path] = None) -> None:
    """Serve every board that CAN be served, and stop serving the rest.

    Called at daemon boot and on board registration. **The old
    ``beads.bd_serve.<board>`` switch is gone as a gate**: whether a board is
    served is now a fact about the board (server storage mode), not a setting
    someone turned on. That is the user's decision in claunch-k4trz item 2/3,
    and it is what turns "the dashboard is slow on this board" into something
    the daemon fixes by itself.

    The stored values are NOT simply ignored, because one of them means
    something this function cannot recompute: a serve the operator runs
    THEMSELVES and handed over as an address (the ``addr`` route). Those are
    kept and adopted; every other entry is dropped once the board it named is
    running under its own mode. Dropping them is the migration, and it is
    logged per board so the change is visible in the daemon log.

    A failure is recorded on the board's state, never raised: one board's
    error must not stop the daemon from booting.
    """
    refs = {ref["board"]: ref for ref in beads_db.listing(board_root)}
    # A previous daemon that was SIGKILLed runs no teardown, so its children
    # are still there holding their stores. Sweep them BEFORE anything is
    # adopted: an adopted record would otherwise keep the orphan alive under
    # a new owner that never stops it (claunch-k4trz).
    reaped = []
    with contextlib.suppress(Exception):
        reaped = reap_orphans(board_root, binary=manager._binary)
    # What the reaper cannot see: serves with no record at all. Reported,
    # never signalled (claunch-4d3qx.1). The reaper has just cleared the
    # records of the serves it signalled, and a SIGKILLed process is still in
    # /proc until it is collected, so those pids are passed as known.
    with contextlib.suppress(Exception):
        warn_unrecorded_serves(board_root, binary=manager._binary,
                               known={r["pid"] for r in reaped})
    with contextlib.suppress(Exception):
        stored = beads_db.bd_serve_all()
    if not isinstance(stored, dict):
        stored = {}

    for board in sorted(refs):
        row = refs[board]
        if not row.get("db"):
            continue
        if row.get("transport") == "remote":
            # Another machine's board: a serve here would read this machine's
            # copy of the path, not the board.
            continue
        beads_dir = Path(row["db"]).parent
        if is_real_board(beads_dir):
            # This process is a test (the variable is only ever set by one) and
            # the board is the machine's real one. Say so where the status row
            # reads it, instead of letting ``servable`` answer a bare "no" —
            # "not served because the mode forbids it" and "not served because
            # a test must not touch it" are different facts, and only the
            # second one is a guard doing its job (claunch-k4trz).
            manager._remember(ServeState(
                board=board, state="stopped",
                detail=f"not served: {REAL_BOARDS_ENV} marks this board as a "
                       f"real one (a test must not serve it)"))
            log.info("bd serve: %s not served — it is a real board under pytest",
                     board)
            continue
        ref = beads_db.BoardRef(
            name=row["board"], db=row["db"], root=row["root"],
            workspace=row.get("workspace", ""),
            configured=bool(row.get("configured")),
        )
        by_mode = servable(beads_dir)
        previous = str(stored.get(board) or "").strip()
        if by_mode:
            state = serve_if_servable(manager, ref)
            # THE READER GOES BY THE SETTING (``beads_db.bd_serve_url``), so a
            # serve that is running and NOT written there is a child nobody
            # reads. ``serve_if_servable`` writes it on every boot, not only
            # when an old value is being replaced: a board that had no entry
            # at all (the common case, since the switch is gone) needs one too.
            if state is not None and state.state == "running" and previous \
                    and previous != (state.url or ""):
                log.info(
                    "bd serve: migrated board %s from stored %s to its own "
                    "serve at %s", board, previous, state.url)
            elif state is not None and state.state == "running" and not previous:
                log.info(
                    "bd serve: board %s is server-mode, so it is now served at "
                    "%s (no setting was needed to ask for it)", board, state.url)
            continue
        if previous:
            # Is anything actually answering there? D3's path is "the operator
            # runs the serve themselves and gives the address", and that is a
            # board this daemon must not touch — a `bd serve` the daemon did
            # not spawn holds the store just as well. So the entry is kept
            # while it ANSWERS, and dropped only when it points at nothing:
            # a dead address costs every read of that board a dial, which is
            # the same rule `_stop` follows.
            if _answers(previous):
                log.info(
                    "bd serve: board %s is not server-mode but %s answers; "
                    "leaving the operator's serve alone", board, previous)
                continue
            with contextlib.suppress(Exception):
                beads_db.clear_bd_serve(board)
            log.info(
                "bd serve: dropped the stored entry for %s (%s) at %s — the "
                "board is not server-mode and nothing answered there, so the "
                "entry is the removed switch's leftover",
                board, _board_mode(beads_dir) or "unreadable", previous)
    # An entry for a board that is not in the registry at all cannot be
    # migrated (there is nothing to start it for) and cannot be kept: it names
    # a board that is gone. Reported, not silently dropped.
    for board in sorted(stored):
        if board not in refs:
            log.warning(
                "bd serve: stored entry for %r names no board on this machine; "
                "leaving it alone", board)


__all__ = [
    "ADDR_FILE", "LOCK_FILE", "READY_PATH", "REAL_BOARDS_ENV", "REQUIRED_KEYS",
    "IDLE_INTERVAL", "IdleClock", "ServeError",
    "ServeManager", "ServePauser", "ServeState", "addr_path", "bootstrap",
    "clear_record", "dial_ready", "idle_threshold_seconds", "is_real_board",
    "kill_process_group",
    "probe", "read_record", "reap_orphans", "real_board_dirs",
    "servable", "serve_if_servable", "status_rows", "warn_unrecorded_serves",
    "write_record",
]
